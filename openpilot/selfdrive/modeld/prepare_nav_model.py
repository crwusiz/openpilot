"""Build the N16 navigation model once on an offroad C4 with a powered Chestnut."""

import argparse
from collections.abc import Callable
from contextlib import contextmanager
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import BinaryIO
from urllib.error import URLError
import urllib.request

from openpilot.selfdrive.modeld.helpers import model_path

# afbf2e547 changed only the precompiled model. The ONNX in that git tree is the previous checkpoint.
HF_REVISION = "eed9e515dccd5aa9be969a2d6c57eb469174a97d"
HF_URL = f"https://huggingface.co/commaai/openpilot_driving_models/resolve/{HF_REVISION}/96244b1f-6c4e-4adc-848d-eccd0b44b182/12800/big_driving_supercombo.onnx"
ONNX_CACHE = Path("/data/models/big_nav_driving_supercombo.onnx")
ONNX_URL = f"https://github.com/crwusiz/openpilot/releases/download/nav-model-n16/{ONNX_CACHE.name}"
ONNX_SIZE = 814591107
ONNX_SHA256 = "01effc679eb46d6036ce0302673a87fe2dcfcc95a679daeeb929679e53c3647a"
CHECKPOINT = "2931d3d9-7c90-4988-a6af-654ed71e0af5/56320/96244b1f-6c4e-4adc-848d-eccd0b44b182"
TINYGRAD_DIR = Path(__file__).resolve().parents[3] / "tinygrad_repo"
DEFAULT_OUTPUT = model_path("nav_driving", chestnut=True)
Progress = Callable[[str], None]


def _runtime_digest() -> str:
  # The serialized JIT is tied to its tinygrad sources. Release builds may have no submodule metadata.
  digest = hashlib.sha256()
  for directory in (TINYGRAD_DIR / "tinygrad", TINYGRAD_DIR / "examples/openpilot"):
    for path in sorted(directory.rglob("*.py")):
      digest.update(path.relative_to(TINYGRAD_DIR).as_posix().encode() + b"\x00")
      digest.update(path.read_bytes())
  return digest.hexdigest()


def _sha256(path: Path) -> str:
  with path.open("rb") as f:
    return hashlib.file_digest(f, "sha256").hexdigest()


def _manifest_path(path: Path) -> Path:
  return path.with_suffix(path.suffix + ".json")


def verified_nav_model_path() -> Path:
  """Verify the local build once before loading it in the Chestnut loader thread."""
  path = DEFAULT_OUTPUT
  manifest = json.loads(_manifest_path(path).read_text())
  if not isinstance(manifest, dict) or manifest.get("onnx") != ONNX_SHA256 or manifest.get("tinygrad") != _runtime_digest():
    raise ValueError("N16 model or tinygrad changed, rerun prepare_nav_model")
  if manifest.get("size") != path.stat().st_size or manifest.get("sha256") != _sha256(path):
    raise ValueError("N16 model checksum mismatch")
  return path


def validate_nav_model(jits: dict) -> None:
  # Sequence patterns accept both the compiler's tuples and the JSON arrays in safetensors.
  match jits:
    case {"metadata": {"metadata": {"model_checkpoint": checkpoint}},
          "input_specs": {"nav_map": [[1, 1, 256, 256], "float32", "AMD"],
                          "navigation": [[1, 47], "float32", "AMD"]}} if checkpoint == CHECKPOINT:
      return
  raise ValueError("Unexpected Chestnut N16 model or inputs")


def _check_device() -> None:
  if not Path("/AGNOS").is_file():
    raise RuntimeError("Run this on a C4 with a powered Chestnut")
  from openpilot.common.params import Params
  from openpilot.selfdrive.modeld.helpers import chestnut_compiled, chestnut_present
  if not chestnut_compiled():
    raise RuntimeError("Fetch the stock Chestnut and both big warp models with Git LFS before preparing N16")
  if not Params().get_bool("IsOffroad") or not chestnut_present():
    raise RuntimeError("N16 preparation requires offroad mode and a connected, powered Chestnut")


def _copy_verified(source: BinaryIO, target: Path, progress: Progress | None = None) -> None:
  digest = hashlib.sha256()
  with target.open("wb") as dest:
    while chunk := source.read(1024 * 1024):
      if progress:
        progress("downloading")
      dest.write(chunk)
      digest.update(chunk)
      if dest.tell() > ONNX_SIZE:
        raise ValueError("N16 ONNX exceeds expected size")
    if dest.tell() != ONNX_SIZE or digest.hexdigest() != ONNX_SHA256:
      raise ValueError("N16 ONNX size or SHA256 mismatch")


def _download(url: str, target: Path, progress: Progress | None) -> None:
  if progress:
    progress("downloading")
  with urllib.request.urlopen(url, timeout=60) as source:
    _copy_verified(source, target, progress)


def _get_source(onnx: Path | None, progress: Progress | None = None) -> Path:
  cache = ONNX_CACHE
  if onnx is None and cache.is_file() and cache.stat().st_size == ONNX_SIZE and _sha256(cache) == ONNX_SHA256:
    print(f"Using verified N16 ONNX cache at {cache}", flush=True)
    return cache

  # Stage next to the cache so a failed transfer never replaces a verified model.
  cache.parent.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory(dir=cache.parent, prefix=".nav-") as tmp:
    staged = Path(tmp) / cache.name
    if onnx is not None:
      print("Verifying local N16 ONNX", flush=True)
      with onnx.open("rb") as source:
        _copy_verified(source, staged)
    else:
      print("Downloading and verifying N16 ONNX from GitHub Releases", flush=True)
      try:
        _download(ONNX_URL, staged, progress)
      except (URLError, ConnectionError, TimeoutError, HTTPException, ValueError) as error:
        print(f"GitHub download failed ({error}), retrying from Hugging Face", flush=True)
        _download(HF_URL, staged, progress)
    os.replace(staged, cache)
  return cache


def _compile(source: Path, output: Path, progress: Progress | None = None) -> None:
  env = dict(os.environ, PYTHONPATH=str(TINYGRAD_DIR), DEV="USB+AMD:LLVM", GMMU="0")
  env.setdefault("AM_POWER_LIMIT", "100")
  compiler = TINYGRAD_DIR / "examples/openpilot/compile_onnx.py"
  # The bundled compiler runs changed-input, inference and serialize/reload checks before returning.
  command = [sys.executable, str(compiler), str(source), str(output), "--retargetable", "--benchmark-runs", "1"]
  with subprocess.Popen(command, cwd=output.parent, env=env) as process:
    try:
      while process.poll() is None:
        try:
          process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
          _check_device()
          if progress:
            progress("compiling")
    finally:
      if process.poll() is None:
        process.kill()
    if process.returncode:
      raise subprocess.CalledProcessError(process.returncode, command)


@contextmanager
def _build_lock():
  # The CLI and the manager can be started together. Only one may use the GPU.
  if os.name != "posix":
    yield
    return
  import fcntl
  fd = os.open(DEFAULT_OUTPUT.parent, os.O_RDONLY)
  try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    yield
  finally:
    os.close(fd)


def prepare_nav_model(onnx: Path | None = None, *, progress: Progress | None = None) -> Path:
  _check_device()
  with _build_lock():
    if progress:
      progress("checking")
      try:
        return verified_nav_model_path()
      except (OSError, ValueError):
        pass
    return _build(_get_source(onnx, progress), progress)


def _build(source: Path, progress: Progress | None) -> Path:
  path = DEFAULT_OUTPUT
  with tempfile.TemporaryDirectory(dir=path.parent, prefix=".nav-", suffix=".tmp") as tmp:
    compiled = Path(tmp) / path.name
    runtime = _runtime_digest()
    _check_device()
    if progress:
      progress("compiling")
    print("Compiling N16 on Chestnut. Keep the device offroad and powered.", flush=True)
    _compile(source, compiled, progress)
    if compiled.stat().st_size <= 1024 or runtime != _runtime_digest():
      raise ValueError("Incomplete N16 build or tinygrad changed during compilation")
    manifest = _manifest_path(compiled)
    manifest.write_text(json.dumps({"onnx": ONNX_SHA256, "tinygrad": runtime, "size": compiled.stat().st_size, "sha256": _sha256(compiled)}))
    _check_device()
    if progress:
      progress("installing")
    # A reader between the two replacements will reject a mismatched checksum.
    os.replace(compiled, path)
    os.replace(manifest, _manifest_path(path))
  return path


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--onnx", type=Path, help="Verify and cache a local copy of the pinned N16 ONNX without downloading")
  try:
    print(f"Prepared {prepare_nav_model(parser.parse_args().onnx)}")
  except (OSError, HTTPException, ValueError, RuntimeError, subprocess.CalledProcessError) as e:
    sys.exit(str(e))

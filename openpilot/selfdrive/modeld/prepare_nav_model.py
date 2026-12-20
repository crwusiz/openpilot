"""Build the N16 navigation model once on an offroad C4 with a powered Chestnut."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request

# afbf2e547 changed only the precompiled model. The ONNX in that git tree is the previous checkpoint.
HF_REVISION = "eed9e515dccd5aa9be969a2d6c57eb469174a97d"
ONNX_URL = f"https://huggingface.co/commaai/openpilot_driving_models/resolve/{HF_REVISION}/96244b1f-6c4e-4adc-848d-eccd0b44b182/12800/big_driving_supercombo.onnx"
ONNX_SIZE = 814591107
ONNX_SHA256 = "01effc679eb46d6036ce0302673a87fe2dcfcc95a679daeeb929679e53c3647a"
CHECKPOINT = "2931d3d9-7c90-4988-a6af-654ed71e0af5/56320/96244b1f-6c4e-4adc-848d-eccd0b44b182"
TINYGRAD_DIR = Path(__file__).resolve().parents[3] / "tinygrad_repo"
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "models" / "big_nav_driving_tinygrad.pkl"


def _runtime_digest() -> str:
  # CapturedJit is tied to its tinygrad sources. Release builds may have no submodule metadata.
  digest = hashlib.sha256()
  for directory in (TINYGRAD_DIR / "tinygrad", TINYGRAD_DIR / "examples/openpilot"):
    for path in sorted(directory.rglob("*.py")):
      digest.update(path.relative_to(TINYGRAD_DIR).as_posix().encode() + b"\x00")
      digest.update(path.read_bytes())
  return digest.hexdigest()


def _sha256(path: Path) -> str:
  with path.open("rb") as f:
    return hashlib.file_digest(f, "sha256").hexdigest()


def verified_nav_model_path() -> Path:
  """Verify the local build before unpickling. Call once in the Chestnut loader thread."""
  path = DEFAULT_OUTPUT
  manifest = json.loads(path.with_suffix(".pkl.json").read_text())
  if not isinstance(manifest, dict) or manifest.get("onnx") != ONNX_SHA256 or manifest.get("tinygrad") != _runtime_digest():
    raise ValueError("N16 model or tinygrad changed, rerun prepare_nav_model")
  if manifest.get("size") != path.stat().st_size or manifest.get("sha256") != _sha256(path):
    raise ValueError("N16 model checksum mismatch")
  return path


def validate_nav_model(jits: dict) -> None:
  metadata = jits["metadata"]["metadata"]
  specs = jits["input_specs"]
  if (metadata["model_checkpoint"] != CHECKPOINT or specs.get("nav_map") != ((1, 1, 256, 256), "float32", "AMD")
      or specs.get("navigation") != ((1, 47), "float32", "AMD")):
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


def _get_source(onnx: Path | None, target: Path) -> None:
  digest = hashlib.sha256()
  source = onnx.open("rb") if onnx is not None else urllib.request.urlopen(ONNX_URL, timeout=60)
  with source, target.open("wb") as dest:
    while chunk := source.read(1024 * 1024):
      dest.write(chunk)
      digest.update(chunk)
      if dest.tell() > ONNX_SIZE:
        raise ValueError("N16 ONNX exceeds expected size")
    if dest.tell() != ONNX_SIZE or digest.hexdigest() != ONNX_SHA256:
      raise ValueError("N16 ONNX size or SHA256 mismatch")


def _compile(source: Path, output: Path) -> None:
  env = dict(os.environ, PYTHONPATH=str(TINYGRAD_DIR), DEV="USB+AMD:LLVM", GMMU="0")
  env.setdefault("AM_POWER_LIMIT", "100")
  compiler = TINYGRAD_DIR / "examples/openpilot/compile_onnx.py"
  # The bundled compiler runs changed-input, inference and serialize/reload checks before returning.
  command = [sys.executable, str(compiler), str(source), str(output), "--out-of-band", "--retargetable", "--benchmark-runs", "1"]
  with subprocess.Popen(command, cwd=output.parent, env=env) as process:
    try:
      while process.poll() is None:
        try:
          process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
          _check_device()
    finally:
      if process.poll() is None:
        process.kill()
    if process.returncode:
      raise subprocess.CalledProcessError(process.returncode, command)


def prepare_nav_model(onnx: Path | None = None) -> Path:
  _check_device()
  path = DEFAULT_OUTPUT
  with tempfile.TemporaryDirectory(dir=path.parent, prefix=".nav-", suffix=".tmp") as tmp:
    source, compiled = Path(tmp) / "n16.onnx", Path(tmp) / path.name
    print("Verifying local N16 ONNX" if onnx else "Downloading and verifying N16 ONNX", flush=True)
    _get_source(onnx, source)
    runtime = _runtime_digest()
    _check_device()
    print("Compiling N16 on Chestnut. Keep the device offroad and powered.", flush=True)
    _compile(source, compiled)
    if compiled.stat().st_size <= 1024 or runtime != _runtime_digest():
      raise ValueError("Incomplete N16 build or tinygrad changed during compilation")
    manifest = compiled.with_suffix(".pkl.json")
    manifest.write_text(json.dumps({"onnx": ONNX_SHA256, "tinygrad": runtime, "size": compiled.stat().st_size, "sha256": _sha256(compiled)}))
    _check_device()
    # A reader between the two replacements will reject a mismatched checksum.
    os.replace(compiled, path)
    os.replace(manifest, path.with_suffix(".pkl.json"))
  return path


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--onnx", type=Path, help="Use a local copy of the pinned N16 ONNX instead of downloading")
  try:
    print(f"Prepared {prepare_nav_model(parser.parse_args().onnx)}")
  except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as e:
    sys.exit(str(e))

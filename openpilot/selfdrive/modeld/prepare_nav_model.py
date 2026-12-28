"""Verify the bundled N16 ONNX and compile a local Chestnut artifact at startup."""

import argparse
from collections.abc import Callable
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from openpilot.selfdrive.modeld.helpers import MODELS_DIR, model_path

DEFAULT_SOURCE = MODELS_DIR / "big_nav_driving_supercombo.onnx"
ONNX_SIZE = 814591107
ONNX_SHA256 = "01effc679eb46d6036ce0302673a87fe2dcfcc95a679daeeb929679e53c3647a"
CHECKPOINT = "2931d3d9-7c90-4988-a6af-654ed71e0af5/56320/96244b1f-6c4e-4adc-848d-eccd0b44b182"
CHECKOUT = Path(__file__).resolve().parents[3]
TINYGRAD_DIR = CHECKOUT / "tinygrad_repo"
DEFAULT_OUTPUT = model_path("nav_driving", chestnut=True)
# The checkout may be replaced during an update. Keep one local, same-filesystem pair on C4.
SAVED_OUTPUT = Path("/data/nav_model") / DEFAULT_OUTPUT.name if Path("/AGNOS").is_file() else None
# On the first boot after an overlay swap the previous release may predate the persistent cache.
PREVIOUS_OUTPUT = Path("/data/safe_staging/old_openpilot") / DEFAULT_OUTPUT.relative_to(CHECKOUT) if SAVED_OUTPUT else None
Progress = Callable[[str], None]


def _runtime_digest() -> str:
  # The serialized JIT is tied to its tinygrad sources. Release builds may have no submodule metadata.
  digest = hashlib.sha256()
  for directory in (TINYGRAD_DIR / "tinygrad", TINYGRAD_DIR / "examples/openpilot"):
    for path in sorted(directory.rglob("*.py")):
      digest.update(path.relative_to(TINYGRAD_DIR).as_posix().encode() + b"\x00")
      digest.update(path.read_bytes())
  return digest.hexdigest()


def _sha256(path: Path, progress: Progress | None = None, stage: str = "checking") -> str:
  with path.open("rb") as f:
    if progress is None:
      return hashlib.file_digest(f, "sha256").hexdigest()
    digest = hashlib.sha256()
    while chunk := f.read(4 * 1024**2):
      digest.update(chunk)
      progress(stage)
    return digest.hexdigest()


def _manifest_path(path: Path) -> Path:
  return path.with_suffix(path.suffix + ".json")


def verified_nav_model_path() -> Path:
  """Verify the local build once before loading it on Chestnut."""
  return _verified_path(DEFAULT_OUTPUT)


def _verified_path(path: Path) -> Path:
  manifest = json.loads(_manifest_path(path).read_text())
  if not isinstance(manifest, dict) or manifest.get("onnx") != ONNX_SHA256 or manifest.get("tinygrad") != _runtime_digest():
    raise ValueError("N16 model or tinygrad changed, rerun prepare_nav_model")
  if manifest.get("size") != path.stat().st_size or manifest.get("sha256") != _sha256(path):
    raise ValueError("N16 model checksum mismatch")
  _validate_artifact(path)
  return path


def _link_model(source: Path, target: Path) -> None:
  # Never copy an 800 MB model during boot. Link both files before publishing either one.
  pair = ((source, target), (_manifest_path(source), _manifest_path(target)))
  if any(src.is_symlink() or dst.is_symlink() for src, dst in pair):
    raise ValueError("Unexpected N16 symbolic link")
  target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  missing = [(src, dst) for src, dst in pair if not dst.is_file() or not dst.samefile(src)]
  if missing:
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".nav-", suffix=".tmp") as tmp:
      for src, dst in missing:
        os.link(src, Path(tmp) / dst.name)
      for _, dst in missing:
        os.replace(Path(tmp) / dst.name, dst)


def _save_model(path: Path) -> Path:
  if SAVED_OUTPUT is not None:
    try:
      _link_model(path, SAVED_OUTPUT)
    except (OSError, ValueError) as exc:
      # A filesystem without hard links must not prevent the verified model from loading.
      print(f"[N16] Cannot retain local build ({exc})", flush=True)
  return path


def validate_nav_model(jits: dict) -> None:
  # Sequence patterns accept both the compiler's tuples and the JSON arrays in safetensors.
  match jits:
    case {"metadata": {"metadata": {"model_checkpoint": checkpoint}},
          "input_specs": {"nav_map": [[1, 1, 256, 256], "float32", "AMD"],
                          "navigation": [[1, 47], "float32", "AMD"]}} if checkpoint == CHECKPOINT:
      return
  raise ValueError("Unexpected Chestnut N16 model or inputs")


class InvalidSource(ValueError):
  pass


def verify_source(source: Path, progress: Progress | None = None) -> None:
  if progress:
    progress("source")
  if not source.is_file() or source.stat().st_size != ONNX_SIZE:
    raise InvalidSource(f"Missing or incomplete N16 ONNX at {source}. Check Git LFS (expected {ONNX_SIZE} bytes).")
  if _sha256(source, progress, "source") != ONNX_SHA256:
    raise InvalidSource(f"N16 ONNX checksum mismatch at {source}. Check Git LFS.")


def _validate_artifact(path: Path) -> None:
  # Check the saved JIT's contract before replacing anything. Do not initialize the GPU in this process.
  with path.open("rb") as f:
    size = int.from_bytes(f.read(8), "little")
    if not 0 < size <= min(32 * 1024**2, path.stat().st_size - 8):
      raise ValueError("Invalid N16 safetensors header")
    header = json.loads(f.read(size))
  metadata = header.get("__metadata__") if isinstance(header, dict) else None
  if not isinstance(metadata, dict) or not all(isinstance(metadata.get(k), str) and metadata[k] for k in ("jit", "metadata", "input_specs")):
    raise ValueError("Missing or invalid N16 JIT metadata")
  validate_nav_model({k: json.loads(metadata[k]) for k in ("metadata", "input_specs")})


def _compile(source: Path, output: Path, progress: Progress) -> None:
  env = dict(os.environ, PYTHONPATH=str(TINYGRAD_DIR), DEV="USB+AMD:LLVM", GMMU="0")
  env.setdefault("AM_POWER_LIMIT", "100")
  compiler = TINYGRAD_DIR / "examples/openpilot/compile_onnx.py"
  command = [sys.executable, "-u", str(compiler), str(source), str(output), "--retargetable", "--benchmark-runs", "1"]
  progress("compiling")
  # A pipe can deadlock while the parent polls the device. Keep the compiler's traceback local.
  with tempfile.TemporaryFile(dir=output.parent) as errors, subprocess.Popen(command, cwd=output.parent, env=env, stderr=errors) as process:
    try:
      while process.poll() is None:
        try:
          process.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
          # compile_onnx saves the artifact and then reloads it to check inference.
          progress("testing" if output.is_file() else "compiling")
    finally:
      if process.poll() is None:
        process.kill()
    if process.returncode:
      if output.is_file():
        progress("testing")
      errors.seek(max(0, errors.seek(0, os.SEEK_END) - 8192))
      tail = errors.read().decode(errors="replace")
      print(tail, file=sys.stderr, end="", flush=True)
      raise subprocess.CalledProcessError(process.returncode, command, stderr=tail)


@contextmanager
def _build_lock():
  # Serialize automatic and terminal preparation without leaving a stale lock after a power cut.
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


def prepare_nav_model(onnx: Path | None = None, *, progress: Progress) -> Path:
  """The startup owner supplies a progress callback that can abort before or during a build."""
  with _build_lock():
    progress("checking")
    try:
      cached = verified_nav_model_path()
    except (OSError, ValueError) as exc:
      print(f"[N16] Local artifact unavailable ({exc})", flush=True)
    else:
      print(f"[N16] Reusing verified {cached.name}", flush=True)
      return _save_model(cached)
    for stage, candidate in (("restoring", SAVED_OUTPUT), ("recovering", PREVIOUS_OUTPUT)):
      if candidate is None or not candidate.is_file():
        continue
      progress(stage)
      try:
        _link_model(_verified_path(candidate), DEFAULT_OUTPUT)
      except (OSError, ValueError) as exc:
        print(f"[N16] Cannot restore {candidate} ({exc})", flush=True)
      else:
        print(f"[N16] Restored verified {candidate}", flush=True)
        return _save_model(DEFAULT_OUTPUT)
    source = DEFAULT_SOURCE if onnx is None else onnx.resolve()
    verify_source(source, progress)
    return _save_model(_build(source, progress))


def _build(source: Path, progress: Progress) -> Path:
  path = DEFAULT_OUTPUT
  with tempfile.TemporaryDirectory(dir=path.parent, prefix=".nav-", suffix=".tmp") as tmp:
    compiled = Path(tmp) / path.name
    runtime = _runtime_digest()
    _compile(source, compiled, progress)
    progress("verifying")
    if compiled.stat().st_size <= 1024 or runtime != _runtime_digest():
      raise ValueError("Incomplete N16 build or tinygrad changed during compilation")
    _validate_artifact(compiled)
    digest = _sha256(compiled, progress, "verifying")
    manifest = _manifest_path(compiled)
    manifest.write_text(json.dumps({"onnx": ONNX_SHA256, "tinygrad": runtime, "size": compiled.stat().st_size, "sha256": digest}))
    progress("installing")
    # A reader between the two replacements will reject a mismatched checksum.
    os.replace(compiled, path)
    os.replace(manifest, _manifest_path(path))
  return path


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--onnx", type=Path, help="Use another local copy of the pinned ONNX")
  parser.add_argument("--verify", action="store_true", help="Check the ONNX only, without using Chestnut")
  args = parser.parse_args()
  if args.verify:
    target = args.onnx or DEFAULT_SOURCE
    print(f"[N16] Verifying {target}", flush=True)
    try:
      verify_source(target)
    except (OSError, ValueError) as error:
      sys.exit(str(error))
    print(f"[N16] Verified {ONNX_SIZE} bytes, SHA-256 {ONNX_SHA256}")
  else:
    from openpilot.selfdrive.modeld.navmodeld import prepare_from_terminal
    prepare_from_terminal(args.onnx)

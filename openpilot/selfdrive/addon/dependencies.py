"""Prepare isolated, optional addon dependencies before importing their users.

This module deliberately imports only the standard library. Packages in the
core environment are reused only when their pinned versions also import.
"""

import argparse
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import sysconfig
import tempfile
import time
from types import MappingProxyType


class DependencyError(RuntimeError):
  pass


class DependencyInstallCancelled(DependencyError):
  pass


@dataclass(frozen=True, slots=True)
class RequirementsConfig:
  directory: Path = Path(__file__).resolve().parent
  group_modules: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({
    "dashboard": ("nicegui", "ansi2html"),
    "cluster-render": ("cv2", "PIL"),
    "cluster-usb": ("usb.core", "usb.util", "Crypto.Cipher.DES"),
    "cluster-h264": ("libdatachannel",),
  }))
  marker: str = ".requirements_installed"


REQUIREMENTS = RequirementsConfig()


@dataclass(frozen=True, slots=True)
class ProbeConfig:
  timeout_s: int = 20
  script: str = """
import importlib, importlib.metadata, json, os, sys
pins, modules, root, overlay = json.loads(sys.argv[1])
root = os.path.realpath(root)
sys.path[:] = [p for p in sys.path if not (os.path.realpath(p) == root or os.path.realpath(p).startswith(root + os.sep))]
if overlay:
  sys.path.insert(0, overlay)
for name, version in pins:
  installed = importlib.metadata.version(name)
  if installed != version:
    raise RuntimeError(f'{name}=={version} required, found {installed}')
for name in modules:
  importlib.import_module(name)
"""


PROBE = ProbeConfig()


@dataclass(frozen=True, slots=True)
class InstallerConfig:
  timeout_s: int = 180
  lock_poll_s: float = 0.05
  poll_s: int = 1
  retry_initial_s: int = 30
  retry_max_s: int = 300
  stop_timeout_s: int = 3
  pip_check_timeout_s: int = 10
  http_timeout_s: int = 15
  http_retries: int = 1

  @property
  def lock_timeout_s(self) -> int:
    return self.timeout_s + PROBE.timeout_s + 10


INSTALLER = InstallerConfig()


def default_deps_root():
  override = os.environ.get("ADDON_DEPS_ROOT")
  if override:
    return Path(override).expanduser()
  if Path("/AGNOS").exists():
    return Path("/data/addon_deps")
  cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
  return cache / "openpilot" / "addon_deps" / (sys.implementation.cache_tag or "python")


def groups_for_cluster(transport):
  transport = str(transport or "network").strip().lower()
  if transport == "usb":
    return ("cluster-render", "cluster-usb")
  if transport != "network":
    raise DependencyError(f"Unsupported cluster display transport: {transport!r}")
  return ("cluster-h264",)


def select_groups(params_root="/data/params/d", blocked=None):
  """Read raw Params without loading compiled core modules before the build."""
  blocked = set((os.environ.get("BLOCK", "") if blocked is None else blocked).split(","))
  blocked = {name.strip() for name in blocked}
  params_root = Path(params_root)

  def read(name, default=""):
    try:
      return (params_root / name).read_text(encoding="utf-8").strip() or default
    except FileNotFoundError:
      return default
    except OSError as error:
      raise DependencyError(f"Cannot read addon setting {name}: {error}") from error

  groups = [] if "dashboard" in blocked else ["dashboard"]
  if "cluster" not in blocked and read("ClusterEnable") == "1":
    transport = read("ClusterDisplayTransport", "network")
    groups.extend(groups_for_cluster(transport))
  return tuple(groups)


def _groups(groups):
  result = tuple(dict.fromkeys(groups))
  unknown = set(result) - REQUIREMENTS.group_modules.keys()
  if unknown:
    raise DependencyError(f"Unknown addon dependency groups: {', '.join(sorted(unknown))}")
  return result


def _requirements_path(group: str) -> Path:
  addon = group.partition("-")[0]
  return REQUIREMENTS.directory / addon / f"requirements-{group}.txt"


def _requirements(group):
  path = _requirements_path(group)
  try:
    content = path.read_bytes()
  except OSError as error:
    raise DependencyError(f"Cannot read {path}: {error}") from error
  pins = []
  for line in content.decode("utf-8").splitlines():
    requirement = line.split("#", 1)[0].strip()
    if not requirement:
      continue
    match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", requirement)
    if match is None:
      raise DependencyError(f"Expected an exact package pin in {path}: {requirement!r}")
    pins.append(match.groups())
  if not pins:
    raise DependencyError(f"Empty addon requirements: {path}")
  return path, content, pins


def _python_abi():
  return "|".join((sys.implementation.name, sys.implementation.cache_tag or "", sys.version,
                   sysconfig.get_platform(), sysconfig.get_config_var("SOABI") or ""))


def _fingerprint(content):
  return hashlib.sha256(content + b"\0" + _python_abi().encode()).hexdigest()


def _probe(group, pins, root, overlay=None, *, errors=None):
  payload = json.dumps((pins, REQUIREMENTS.group_modules[group], str(root.resolve()), str(overlay.resolve()) if overlay is not None else None))
  try:
    result = subprocess.run([sys.executable, "-c", PROBE.script, payload], stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, timeout=PROBE.timeout_s, check=False)
    if result.returncode == 0:
      return True
    lines = result.stderr.decode(errors="replace").strip().splitlines()
    reason = lines[-1] if lines else f"probe exited with status {result.returncode}"
  except subprocess.TimeoutExpired:
    reason = f"probe exceeded {PROBE.timeout_s}s"
  except OSError as error:
    reason = str(error)
  if errors is not None:
    errors.append(f"{overlay or 'system'}: {reason}")
  return False


def _ready_location(group, root, *, errors=None):
  _path, content, pins = _requirements(group)
  if _probe(group, pins, root, errors=errors):
    return True, None
  target = root / group
  try:
    valid_marker = (target / REQUIREMENTS.marker).read_text(encoding="ascii") == _fingerprint(content)
  except (OSError, UnicodeError) as error:
    if errors is not None:
      errors.append(f"cannot read cache marker: {error}")
    return False, None
  if not valid_marker:
    if errors is not None:
      errors.append(f"{target}: requirements or Python ABI changed")
  elif _probe(group, pins, root, target, errors=errors):
    return True, target
  return False, None


def groups_ready(groups, *, deps_root=None):
  root = Path(deps_root) if deps_root is not None else default_deps_root()
  return all(_ready_location(group, root)[0] for group in _groups(groups))


def _check_cancelled(cancel_check):
  if cancel_check is not None and cancel_check():
    raise DependencyInstallCancelled("Addon dependency installation postponed until offroad")


@contextmanager
def _group_lock(root, group, cancel_check=None):
  """Use kernel locks so a killed installer cannot leave a stale lock owner."""
  root.mkdir(parents=True, exist_ok=True)
  with (root / f".{group}.lock").open("a+b") as lock:
    if lock.seek(0, os.SEEK_END) == 0:
      lock.write(b"\0")
      lock.flush()
    deadline = time.monotonic() + INSTALLER.lock_timeout_s
    while True:
      _check_cancelled(cancel_check)
      try:
        if os.name == "nt":
          import msvcrt
          lock.seek(0)
          msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
          import fcntl
          fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
      except OSError as error:
        if time.monotonic() >= deadline:
          raise DependencyError(f"Timed out waiting for addon dependency group {group}") from error
        time.sleep(INSTALLER.lock_poll_s)
    try:
      yield
    finally:
      if os.name == "nt":
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
      else:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _stop_installer(process):
  if process.poll() is not None:
    return
  try:
    if os.name == "posix":
      os.killpg(process.pid, signal.SIGTERM)
    else:
      process.terminate()
  except ProcessLookupError:
    return
  try:
    process.wait(timeout=INSTALLER.stop_timeout_s)
  except subprocess.TimeoutExpired:
    if os.name == "posix":
      os.killpg(process.pid, signal.SIGKILL)
    else:
      process.kill()
    process.wait(timeout=INSTALLER.stop_timeout_s)


def _installer_command(requirements, stage):
  try:
    pip_available = subprocess.run([sys.executable, "-m", "pip", "--version"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=INSTALLER.pip_check_timeout_s, check=False).returncode == 0
  except (OSError, subprocess.TimeoutExpired):
    pip_available = False
  flags = ["--no-cache-dir", "--only-binary=:all:", "--target", str(stage), "-r", str(requirements)]
  if pip_available:
    return [sys.executable, "-m", "pip", "install", "--timeout", str(INSTALLER.http_timeout_s), "--retries", str(INSTALLER.http_retries), *flags]
  uv = shutil.which("uv")
  if uv is not None:
    return [uv, "pip", "install", "--python", sys.executable, *flags]
  raise DependencyError(f"Neither pip nor uv is available for {sys.executable}")


def _run_installer(requirements, stage, cancel_check=None):
  _check_cancelled(cancel_check)
  command = _installer_command(requirements, stage)
  environment = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1", TMPDIR=str(stage.parent),
                     UV_HTTP_TIMEOUT=str(INSTALLER.http_timeout_s), UV_HTTP_RETRIES=str(INSTALLER.http_retries))
  process = None
  previous_handler = None

  def interrupted(signum, _frame):
    raise SystemExit(128 + signum)

  try:
    try:
      previous_handler = signal.signal(signal.SIGTERM, interrupted)
    except ValueError:  # Runtime preparation can run in a dashboard worker.
      pass
    _check_cancelled(cancel_check)
    process = subprocess.Popen(command, env=environment, start_new_session=os.name == "posix")
    deadline = time.monotonic() + INSTALLER.timeout_s
    while True:
      _check_cancelled(cancel_check)
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        raise DependencyError(f"Addon dependency installation exceeded {INSTALLER.timeout_s}s")
      try:
        code = process.wait(timeout=min(INSTALLER.poll_s, remaining))
        break
      except subprocess.TimeoutExpired:
        continue
    if code:
      raise DependencyError(f"Addon dependency installer exited with status {code}")
  except OSError as error:
    raise DependencyError(f"Cannot start addon dependency installer: {error}") from error
  finally:
    if process is not None:
      _stop_installer(process)
    if previous_handler is not None:
      signal.signal(signal.SIGTERM, previous_handler)


def _publish(stage, target):
  """Keep the previous complete group until its replacement passes probing."""
  backup = target.with_name(f".{target.name}.previous")
  if backup.exists():
    if target.exists():
      shutil.rmtree(backup)
    else:
      backup.replace(target)
  had_previous = target.exists()
  if had_previous:
    target.replace(backup)
  try:
    stage.replace(target)
  except BaseException:
    if had_previous:
      backup.replace(target)
    raise
  if had_previous:
    shutil.rmtree(backup)


def prepare_groups(groups, *, allow_install=True, deps_root=None, cancel_check=None):
  """Return True when ready; raise DependencyError on a preparation failure."""
  root = Path(deps_root) if deps_root is not None else default_deps_root()
  for group in _groups(groups):
    if _ready_location(group, root)[0]:
      continue
    if not allow_install:
      raise DependencyError(f"Addon dependency group {group} is unavailable; prepare it while offroad")
    try:
      with _group_lock(root, group, cancel_check):
        if _ready_location(group, root)[0]:
          continue
        requirements, content, pins = _requirements(group)
        print(f"[addon dependencies] Installing {group}...", flush=True)
        stage = Path(tempfile.mkdtemp(prefix=f".{group}.staging-", dir=root))
        try:
          _run_installer(requirements, stage, cancel_check)
          _check_cancelled(cancel_check)
          errors = []
          if not _probe(group, pins, root, stage, errors=errors):
            raise DependencyError(f"Installed addon dependency group {group} failed its version/import check ({', '.join(errors)})")
          _check_cancelled(cancel_check)
          (stage / REQUIREMENTS.marker).write_text(_fingerprint(content), encoding="ascii")
          _publish(stage, root / group)
        finally:
          if stage.exists():
            shutil.rmtree(stage)
    except OSError as error:
      raise DependencyError(f"Cannot prepare addon dependency group {group}: {error}") from error
  return True


def activate_groups(groups, *, deps_root=None):
  """Expose only requested groups, leaving manager/core and legacy data alone."""
  root = Path(deps_root) if deps_root is not None else default_deps_root()
  locations = []
  for group in _groups(groups):
    errors = []
    ready, location = _ready_location(group, root, errors=errors)
    if not ready:
      raise DependencyError(f"Addon dependency group {group} is unavailable ({', '.join(errors)})")
    if location is not None:
      locations.append(str(location))
  group_paths = {str(root / group) for group in REQUIREMENTS.group_modules}
  sys.path[:] = [path for path in sys.path if path not in group_paths]
  sys.path[:0] = locations


def retry_activation_offroad(groups, is_offroad):
  """Recover in the addon process without delaying manager or installing onroad."""
  groups = _groups(groups)
  retry_s = INSTALLER.retry_initial_s
  while True:
    if not is_offroad():
      time.sleep(INSTALLER.poll_s)
      continue
    try:
      prepare_groups(groups, cancel_check=lambda: not is_offroad())
      activate_groups(groups)
      print(f"[addon dependencies] Ready: {', '.join(groups)}", flush=True)
      return
    except DependencyInstallCancelled:
      print("[addon dependencies] Installation paused until offroad.", flush=True)
      time.sleep(INSTALLER.poll_s)
    except DependencyError as error:
      print(f"[addon dependencies] {error}. Retrying in {retry_s}s when offroad.", flush=True)
      time.sleep(retry_s)
      retry_s = min(2 * retry_s, INSTALLER.retry_max_s)


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("command", choices=("selected",), nargs="?", default="selected")
  parser.add_argument("--params-root", default="/data/params/d")
  parser.add_argument("--deps-root")
  parser.add_argument("--check", "--check-selected", action="store_true", help="Return 1 if selected groups need preparation")
  args = parser.parse_args(argv)
  try:
    groups = select_groups(args.params_root)
    if args.check:
      return 0 if groups_ready(groups, deps_root=args.deps_root) else 1
    prepare_groups(groups, deps_root=args.deps_root)
    return 0
  except DependencyError as error:
    print(f"[addon dependencies] {error}", file=sys.stderr, flush=True)
    return 1


if __name__ == "__main__":
  sys.exit(main())

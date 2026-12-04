"""Resolve only the current loggerd route for the parked segment-log upload."""
from pathlib import Path
import re
import stat


_ROUTE = re.compile(r"[0-9a-f]{8}--[0-9a-f]{10}")
_SEGMENT = re.compile(r"(?:0|[1-9][0-9]{0,9})")
_LOG_SUFFIXES = (".zst", ".bz2")


def _has_log(segment: Path, basename: str) -> bool:
  for suffix in _LOG_SUFFIXES:
    try:
      info = (segment / (basename + suffix)).lstat()
    except FileNotFoundError:
      continue  # The deleter can remove recorded files while selecting them.
    if stat.S_ISREG(info.st_mode) and info.st_size > 0:
      return True
  return False


def current_route_log_targets(root=None, route=None) -> tuple[tuple[Path, ...], int]:
  """Return chronologically sorted closed segment directories and the active count."""
  if route is None:
    from openpilot.common.params import Params
    route = Params().get("CurrentRoute")
  if not isinstance(route, str) or _ROUTE.fullmatch(route) is None:
    raise ValueError("Current drive route is unavailable")
  if root is None:
    from openpilot.common.hardware.hw import Paths
    root = Paths.log_root()

  targets = []
  active = 0
  try:
    for segment in Path(root).iterdir():
      name, _, number = segment.name.rpartition("--")
      if name != route or _SEGMENT.fullmatch(number) is None:
        continue
      if segment.is_symlink() or not segment.is_dir():
        continue
      if any(segment.glob("*.lock")):
        active += 1
      elif _has_log(segment, "rlog") or _has_log(segment, "qlog"):
        targets.append((int(number), segment))
  except FileNotFoundError:
    pass  # A missing log root has no completed segments.
  return tuple(segment for _, segment in sorted(targets)), active

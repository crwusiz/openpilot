"""Resolve only the current loggerd route for the parked segment-log upload."""
from dataclasses import dataclass
from pathlib import Path
import re
import stat


@dataclass(frozen=True, slots=True)
class RouteLogConfig:
  route_pattern: re.Pattern[str] = re.compile(r"[0-9a-f]{8}--[0-9a-f]{10}")
  segment_pattern: re.Pattern[str] = re.compile(r"(?:0|[1-9][0-9]{0,9})")
  suffixes: tuple[str, ...] = (".zst", ".bz2")
  result_pattern: re.Pattern[str] = re.compile(
    r"^ROUTE_LOG_UPLOAD_RESULT uploaded=([0-9]{1,10}) failed=([0-9]{1,10}) skipped=([0-9]{1,10}) "
    + r"issue=(?P<issue>none|recording|missing|missing_rlog|missing_qlog|changed|transfer) "
    + r"segment=([0-9]{1,10}|unknown) curl=([0-9]{1,3})\r?$", re.MULTILINE)


ROUTE_LOG = RouteLogConfig()


def _has_log(segment: Path, basename: str) -> bool:
  for suffix in ROUTE_LOG.suffixes:
    try:
      info = (segment / (basename + suffix)).lstat()
    except FileNotFoundError:
      continue  # The deleter can remove recorded files while selecting them.
    if stat.S_ISREG(info.st_mode) and info.st_size > 0:
      return True
  return False


def current_route_log_targets(root=None, route=None, *, include_recording=False) -> tuple[tuple[Path, ...], int]:
  """Freeze one drive's paths. The combined uploader waits for recording tails last."""
  if route is None:
    from openpilot.common.params import Params
    route = Params().get("CurrentRoute")
  if not isinstance(route, str) or ROUTE_LOG.route_pattern.fullmatch(route) is None:
    raise ValueError("Current drive route is unavailable")
  if root is None:
    from openpilot.common.hardware.hw import Paths
    root = Paths.log_root()

  targets = []
  active = []
  try:
    for segment in Path(root).iterdir():
      name, _, number = segment.name.rpartition("--")
      if name != route or ROUTE_LOG.segment_pattern.fullmatch(number) is None:
        continue
      if segment.is_symlink() or not segment.is_dir():
        continue
      if any(segment.glob("*.lock")):
        active.append((int(number), segment))
      # The combined job checks every known segment at transfer time. An
      # empty pair must show up as skipped instead of disappearing silently.
      elif include_recording or _has_log(segment, "rlog") or _has_log(segment, "qlog"):
        targets.append((int(number), segment))
  except FileNotFoundError:
    pass  # A missing log root has no completed segments.
  ordered = sorted(targets)
  if include_recording:
    ordered.extend(sorted(active))
  return tuple(segment for _, segment in ordered), len(active)

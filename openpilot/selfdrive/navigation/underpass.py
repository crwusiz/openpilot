"""Confirm an ambiguous display instruction against the phone route and local OSM roads."""
from contextlib import closing
from dataclasses import dataclass

import numpy as np

from openpilot.selfdrive.navigation.offline_download import map_path
from openpilot.selfdrive.navigation.offline_map import SHORTBREAD, ShortbreadTiles, street_lines, valid_metadata
from openpilot.selfdrive.navigation.renderer import VIEW, mercator
from openpilot.selfdrive.navigation.route import TRACKING, cumulative_distance, navdy_points, nearest_segment


@dataclass(frozen=True, slots=True)
class UnderpassConfig:
  # Allow for the approach ramp and distance rounding in a simplified phone route.
  approach_m: int = 450
  overlap_m: int = 60
  sample_m: int = 10
  max_error_m: float = 7.
  max_angle_deg: float = 20.


UNDERPASS = UnderpassConfig()


def _entrance_offset(archive, path: np.ndarray) -> int | None:
  scale = 1 << SHORTBREAD.zoom
  points = mercator(path) * scale
  margin = UNDERPASS.max_error_m * scale / (VIEW.earth_circumference_m * np.cos(np.radians(path[0, 1])))
  low, high = points.min(axis=0) - margin, points.max(axis=0) + margin
  starts, ends, tunnel = [], [], []
  for x, y in np.unique(np.floor(points).astype(int), axis=0):
    tile = archive.get(SHORTBREAD.zoom, int(x), int(y))
    if not tile:
      return None
    for line, _, level in street_lines(tile):
      line = line + (x, y)
      if (line.max(axis=0) < low).any() or (line.min(axis=0) > high).any():
        continue
      starts.append(line[:-1])
      ends.append(line[1:])
      tunnel.extend([level == -1] * (len(line) - 1))
  if not any(tunnel):
    return None

  # Require consecutive matches to the nearest road. Crossing a tunnel or
  # following its surface road is insufficient evidence for an entrance.
  a, b = np.concatenate(starts), np.concatenate(ends)
  underground = np.asarray(tunnel)
  vectors = b - a
  lengths = np.linalg.norm(vectors, axis=1)
  min_cos = np.cos(np.radians(UNDERPASS.max_angle_deg))
  consecutive = 0
  for step, (point, heading) in enumerate(zip(points, np.gradient(points, axis=0), strict=True)):
    # Ignore the road crossing overhead, but keep parallel roads as competing matches.
    aligned = np.abs(vectors @ heading) > lengths * np.linalg.norm(heading) * min_cos
    if not np.any(aligned & underground):
      consecutive = 0
      continue
    i, _, distance = nearest_segment(a[aligned], b[aligned], point)
    consecutive = consecutive + 1 if underground[aligned][i] and distance <= margin else 0
    if (consecutive - 1) * UNDERPASS.sample_m >= UNDERPASS.overlap_m:
      return (step + 1 - consecutive) * UNDERPASS.sample_m
  return None


def underpass_offset(payload: bytes, tail_m: int) -> int | None:
  path = map_path()
  if not path.is_file():
    return None
  route = navdy_points(payload)
  if not np.all(np.abs(route) <= TRACKING.coordinate_limits):
    return None
  distances = cumulative_distance(route)
  # The distance from a maneuver to the destination stays stable as the car moves.
  start = distances[-1] - tail_m
  if start < 0 or tail_m < UNDERPASS.overlap_m:
    return None
  length = min(tail_m, UNDERPASS.approach_m + UNDERPASS.overlap_m)
  samples = start + np.arange(0, length + 1, UNDERPASS.sample_m)
  points = np.column_stack([np.interp(samples, distances, axis) for axis in route.T])
  with closing(ShortbreadTiles(path)) as archive:
    return _entrance_offset(archive, points) if valid_metadata(archive.db) else None

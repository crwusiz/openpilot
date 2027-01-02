"""Display-only current road for the network cluster. Never feed map labels back to naviData."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
import sqlite3

from openpilot.selfdrive.navigation.helpers import GPS, map_position
from openpilot.selfdrive.navigation.route import TRACKING


@dataclass(frozen=True, slots=True)
class RoadConfig:
  interval_s: float = .5
  retry_s: float = 10.
  heading_baseline_m: float = 5.
  handover_m: float = 18.
  max_chars: int = 32


ROAD = RoadConfig()


def road_text(value) -> str:
  if not isinstance(value, str) or len(value) > 128 or not value.isprintable():
    return ""
  name = " ".join(value.split())
  if name.lower() in ("-", "--", "없음", "미상", "도로명 없음", "현재 안내", "다음 안내", "null", "unknown", "none"):
    return ""
  return name[:ROAD.max_chars].rstrip()


def _lookup(longitude, latitude, bearing):
  # Keep imports, SQLite and tile decoding off the input, encoding and rendering paths.
  try:
    from openpilot.selfdrive.navigation.offline_download import map_path
    from openpilot.selfdrive.navigation.offline_map import current_road_name

    return road_text(current_road_name(map_path(), longitude, latitude, bearing))
  except (ImportError, OSError, sqlite3.Error, ValueError, OverflowError):
    return None


class ClusterRoadName:
  def __init__(self):
    self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cluster-road")
    self._pending = None
    self._reset(None)

  def close(self):
    self._worker.shutdown(wait=False, cancel_futures=True)

  def _reset(self, key):
    self._key = key
    self._origin = self._bearing = self._last_fix = None
    self._result, self._stamp = "", 0.
    self._next = 0.
    # An in-flight query can finish after a new route, a GPS outage or phone recovery.
    # Drain it before submitting another job, but never display its result.
    self._requested = None

  @staticmethod
  def _offset(fix, origin):
    lon, lat = origin
    return ((fix.longitude - lon) * math.cos(math.radians(lat)) * TRACKING.meters_per_degree,
            (fix.latitude - lat) * TRACKING.meters_per_degree)

  def _heading(self, fix, vehicle):
    if not vehicle and math.isfinite(fix.bearingDeg) and (fix.speed >= 1. or self._bearing is None):
      self._bearing = fix.bearingDeg
      self._origin = None
    elif self._origin is not None and fix.speed >= 1.:
      east, north = self._offset(fix, self._origin)
      if math.hypot(east, north) >= ROAD.heading_baseline_m:
        self._bearing = math.degrees(math.atan2(east, north)) % 360
        self._origin = None
    if self._origin is None:
      self._origin = fix.longitude, fix.latitude
    return self._bearing

  def update(self, sm, now: float, route) -> str:
    if route is None:
      if self._key is not None:
        self._reset(None)
      return ""

    if (sm.valid['naviData'] and sm.alive['naviData'] and sm['naviData'].active > 0 and sm.logMonoTime['naviData'] > 0
        and 0 <= now - sm.logMonoTime['naviData'] * 1e-9 < GPS.max_age_s):
      name = road_text(sm['naviData'].currentRoadName)
      if name:
        if self._key is not None:
          self._reset(None)
        return name

    position = map_position(sm, now)
    source = position.source
    if not source:
      if self._key is not None:
        self._reset(None)
      return ""
    stamp = sm.logMonoTime[source] * 1e-9
    fix = sm[source]
    key = route, source
    if key != self._key:
      # The vehicle fix has no bearing. On a close handover preserve the last course
      # and its original expiry, without calculating a heading between two receivers.
      nearby = (self._key is not None and route == self._key[0] and self._last_fix is not None
                and 0 <= now - self._stamp < GPS.max_age_s and math.hypot(*self._offset(fix, self._last_fix)) <= ROAD.handover_m)
      previous = self._bearing, self._result, self._stamp
      self._reset(key)
      if nearby:
        self._bearing, self._result, self._stamp = previous
    if self._pending is not None and self._pending.done():
      job, self._pending = self._pending, None
      if self._requested is not None:
        # A failed optional map job must not interrupt the rest of the scene stream.
        result = None if job.cancelled() or job.exception() else job.result()
        self._result, self._stamp = result or "", self._requested
        if result is None:
          self._next = now + ROAD.retry_s
    if self._pending is None and now >= self._next and stamp != self._requested:
      self._last_fix = fix.longitude, fix.latitude
      bearing = self._heading(fix, position.vehicle)
      self._next = now + ROAD.interval_s
      self._requested = stamp
      if bearing is not None:
        self._pending = self._worker.submit(_lookup, fix.longitude, fix.latitude, bearing)
    return self._result if 0 <= now - self._stamp < GPS.max_age_s else ""

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import numpy as np


@dataclass(frozen=True, slots=True)
class GpsConfig:
  max_age_s: float = 2.
  max_accuracy_m: float = 25.
  vehicle_service: str = 'navVehiclePosition'


GPS = GpsConfig()


def readonly_array(values) -> np.ndarray:
  """Keep shared rendering tables on an immutable buffer."""
  data = np.asarray(values, dtype=np.float64)
  return np.frombuffer(data.tobytes(), dtype=data.dtype).reshape(data.shape)


def latest_gps_source(sm) -> str | None:
  """The service with the freshest usable GPS fix, or None."""
  now = time.monotonic()
  sources = [s for s in ('gpsLocation', 'gpsLocationExternal')
             if sm.valid[s] and sm[s].hasFix and 0 <= now - sm.recv_time[s] < GPS.max_age_s]
  return max(sources, key=lambda s: sm.logMonoTime[s]) if sources else None


@dataclass(frozen=True, slots=True)
class MapPosition:
  source: str | None = None
  receiver: str | None = None
  gps_state: str = 'no_gps'

  @property
  def vehicle(self) -> bool:
    return self.source == GPS.vehicle_service


def _recent(sm, key: str, now: float) -> bool:
  # A queued or replayed message cannot become fresh just because SubMaster read it now.
  stamp = sm.logMonoTime[key]
  return stamp > 0 and 0 <= now - sm.recv_time[key] < GPS.max_age_s and 0 <= round(now * 1e9) - stamp < GPS.max_age_s * 1e9


def _valid_position(fix) -> bool:
  return -180. <= fix.longitude <= 180. and -85. <= fix.latitude <= 85. and math.isfinite(fix.speed)


def map_position(sm, now: float) -> MapPosition:
  """Select a position only for the N16 and display renderers. Leave system GNSS and routing alone."""
  receivers = [s for s in ('gpsLocation', 'gpsLocationExternal') if sm.valid[s] and _recent(sm, s, now)]
  receivers.sort(key=lambda s: sm.logMonoTime[s], reverse=True)
  receiver = receivers[0] if receivers else None
  reason = 'no_fix' if receiver else 'no_gps'
  for key in receivers:
    gps = sm[key]
    if not gps.hasFix:
      continue
    if not _valid_position(gps):
      reason = 'invalid_fix'
    elif not 0. <= gps.horizontalAccuracy <= GPS.max_accuracy_m:
      reason = 'poor_accuracy'
    else:
      return MapPosition(key, key, 'ready')
    receiver = key

  key = GPS.vehicle_service
  if sm.valid.get(key) and _recent(sm, key, now):
    fix = sm[key]
    if fix.status == 'ready' and _valid_position(fix) and fix.latitude > 0. and fix.longitude > 0. and fix.speed >= 0.:
      return MapPosition(key, receiver, reason)
  return MapPosition(None, receiver, reason)


# Mapbox steps to the Valhalla classes used to train N16.
@dataclass(frozen=True, slots=True)
class ValhallaConfig:
  command_count: int = 46
  first_turn: int = 7
  max_distance_m: int = 3000
  distance_unit_m: int = 100
  sided_types: Mapping[str, tuple[int, ...]] = field(default_factory=lambda: MappingProxyType({  # (straight, right, left)
    'depart': (1, 2, 3), 'arrive': (4, 5, 6),
    'on ramp': (17, 18, 19), 'off ramp': (20, 20, 21), 'fork': (22, 23, 24),
    'roundabout': (26, 26, 26), 'rotary': (26, 26, 26), 'roundabout turn': (26, 26, 26),
    'exit roundabout': (27, 27, 27), 'exit rotary': (27, 27, 27),
  }))
  turn_types: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({
    'straight': 8, 'slight right': 9, 'right': 10, 'sharp right': 11, 'uturn': 13,
    'sharp left': 14, 'left': 15, 'slight left': 16,
  }))


VALHALLA = ValhallaConfig()


def valhalla_type(maneuver_type: str, modifier: str) -> int | None:
  if maneuver_type in VALHALLA.sided_types:
    straight, right, left = VALHALLA.sided_types[maneuver_type]
    return right if 'right' in modifier else left if 'left' in modifier else straight
  if maneuver_type in ('turn', 'continue', 'new name', 'end of road'):
    return VALHALLA.turn_types.get(modifier)
  return None


def navigation_input(maneuvers: Any, traveled: float) -> np.ndarray:
  navigation = np.zeros(VALHALLA.command_count + 1, dtype=np.float32)
  for maneuver in maneuvers:
    command = valhalla_type(maneuver.type, maneuver.modifier)
    distance = maneuver.distance - traveled
    if command is not None and command >= VALHALLA.first_turn and math.isfinite(distance) and 0 <= distance <= VALHALLA.max_distance_m:
      navigation[command], navigation[-1] = 1, distance / VALHALLA.distance_unit_m
      break
  return navigation

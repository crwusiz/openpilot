"""Navdy wire codes. Do not use display icons to infer a driving instruction."""
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class TbtConfig:
  max_age_s: float = 2.
  route_flag: int = 1 << 63
  session_mask: int = 0x7fffffff
  epoch_bits: int = 32
  naver: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({
    6: "forkRight", 1070: "forkRight", 104: "exitRight", 1067: "exitRight",
    7: "forkLeft", 1061: "forkLeft", 105: "exitLeft", 1058: "exitLeft",
    12: "turnLeft", 1002: "turnLeft", 1008: "unprotectedLeft", 13: "turnRight", 1003: "turnRight",
  }))
  # TMAP's direct nTBTTurnType identifiers have no Naver 1000-series aliases.
  tmap: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({
    12: "turnLeft", 13: "turnRight", 104: "exitRight", 105: "exitLeft", 114: "exitRight", 115: "exitLeft",
  }))


TBT = TbtConfig()


def tbt_route_id(nav) -> int:
  # Reserve the high bit for Navdy. A session has a random ID, an epoch advances on every route boundary.
  if not nav.sessionId or not nav.routeEpoch:
    return 0
  return TBT.route_flag | ((nav.sessionId & TBT.session_mask) << TBT.epoch_bits) | nav.routeEpoch


@dataclass(frozen=True, slots=True)
class Maneuver:
  type: str
  modifier: str
  distance: float


def guidance_age(nav, stamp: int, now: int) -> float:
  if (not nav.connected or not nav.active or not nav.guidanceValid or not nav.guidanceSeq or not tbt_route_id(nav)
      or not 0 < nav.guidanceMonoTime <= stamp <= now or not math.isfinite(nav.guidanceAge) or nav.guidanceAge < 0):
    return math.inf
  return max((now - nav.guidanceMonoTime) * 1e-9, nav.guidanceAge + (now - stamp) * 1e-9)


def tbt_maneuver(nav) -> Maneuver | None:
  if nav.naviType not in (0, 1) or nav.distance <= 0 or (nav.destinationDistance >= 0 and nav.destinationDistance < nav.distance):
    return None
  kind = (TBT.naver if nav.naviType == 1 else TBT.tmap).get(nav.turnType)
  if kind is None or kind == 'unprotectedLeft' or nav.unprotectedLeft:
    return None
  action = 'off ramp' if kind.startswith('exit') else 'fork' if kind.startswith('fork') else 'turn'
  return Maneuver(action, 'left' if kind.endswith('Left') else 'right', float(nav.distance))

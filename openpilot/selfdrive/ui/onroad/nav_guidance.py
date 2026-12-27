"""Display-only directions for the onroad UI. The driving model consumes navInstruction separately."""
import math
import time
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from itertools import pairwise

from openpilot.common.constants import CV
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import cluster_guidance, tbt_symbol
from openpilot.selfdrive.navigation.tbt import guidance_age, tbt_route_id
from openpilot.system.ui.lib.multilang import multilang, tr


@dataclass(frozen=True, slots=True)
class GuidanceConfig:
  max_age_s: float = 2.
  match_distance_m: float = 5.
  title_length: int = 64
  metric_cutoff_m: int = 1000
  imperial_cutoff_m: int = 300


GUIDANCE = GuidanceConfig()


@dataclass(frozen=True, slots=True)
class Turn:
  symbol: str | None
  distance: float


@dataclass(frozen=True, slots=True)
class Guidance:
  current: Turn | None
  following: Turn | None
  title: str
  remaining: float
  seconds: float
  arrival: int = 0


def format_distance(meters: float, metric: bool) -> str:
  if not math.isfinite(meters) or meters < 0:
    return ''
  if metric:
    return f'{round(meters)} m' if meters < GUIDANCE.metric_cutoff_m else f'{meters / 1000:.1f} km'
  return f'{round(meters * CV.METER_TO_FOOT)} ft' if meters < GUIDANCE.imperial_cutoff_m else f'{meters * CV.METER_TO_MILE:.1f} mi'


def trip_summary(guide: Guidance, metric: bool) -> list[tuple[str, str]]:
  fields = []
  if 0 < guide.arrival <= 0xffffffff:
    fields.append((tr("Arrival"), time.strftime('%H:%M', time.localtime(guide.arrival))))
  if math.isfinite(guide.seconds) and guide.seconds >= 0:
    hours, minutes = divmod(max(1, round(guide.seconds / 60)), 60)
    duration = tr("{}h {}m").format(hours, minutes) if hours else tr("{} min").format(minutes)
    fields.append((tr("Time left"), duration))
  if distance := format_distance(guide.remaining, metric):
    fields.append((tr("Distance"), distance))
  return fields


def _phone_symbol(code: int, source: int) -> str | None:
  symbol = tbt_symbol(code, navi_type=source)
  if symbol is None:
    return None
  if symbol == 'P턴':
    return tr("P-turn")
  if symbol == '교량':
    return tr("Bridge")
  if symbol.startswith('경유'):
    return tr("Via {}").format(symbol[-1])
  return symbol if multilang.language == 'ko' else symbol.replace('_ko.png', '_en.png')


def _phone_guidance(nav) -> Guidance:
  turn, following, leg = cluster_guidance(nav.naviType, nav.turnType, nav.distance, nav.nextTurnType, nav.nextDistance,
                                          unprotected_left=nav.unprotectedLeft, next_unprotected_left=nav.nextUnprotectedLeft,
                                          guide_hint=nav.naverGuideHint, next_guide_hint=nav.nextNaverGuideHint)
  # Both phone distances start at the car. Show the second leg only after a usable first point.
  current = second = None
  if turn > 0 and nav.distance >= 0 and (nav.destinationDistance < 0 or nav.distance <= nav.destinationDistance):
    current = Turn(_phone_symbol(turn, nav.naviType), nav.distance)
    if following > 0 and leg >= 0 and (nav.destinationDistance < 0 or nav.nextDistance <= nav.destinationDistance):
      second = Turn(_phone_symbol(following, nav.naviType), leg)
  return Guidance(current, second, 'NAVER' if nav.naviType == 1 else 'TMAP', nav.destinationDistance, nav.remainingSeconds, nav.arrivalTime)


@cache
def _map_icons() -> set[str]:
  return {p.name for p in files('openpilot.selfdrive').joinpath('assets/navigation').iterdir() if p.name.startswith('direction_')}


def _map_symbol(kind: str, modifier: str) -> str | None:
  kind = {'roundabout turn': 'roundabout', 'exit roundabout': 'roundabout', 'exit rotary': 'rotary'}.get(kind, kind)
  if kind not in ('turn', 'continue', 'new name', 'end of road', 'on ramp', 'off ramp', 'merge', 'fork',
                  'roundabout', 'rotary', 'arrive', 'depart', 'notification'):
    return None
  name = '_'.join(filter(None, ('direction', kind, modifier))).replace(' ', '_') + '.png'
  # The bundled straight merge image is empty.
  if name == 'direction_merge_straight.png':
    name = 'direction_turn_straight.png'
  return f'navigation/{name}' if name in _map_icons() else None


def get_guidance(sm, now: int) -> Guidance | None:
  instruction, nav = sm['navInstruction'], sm['naviTbt']
  stamp = sm.logMonoTime['naviTbt']
  if instruction.external:
    if (not sm.valid['naviTbt'] or nav.naviType not in (0, 1) or tbt_route_id(nav) != instruction.routeId
        or guidance_age(nav, stamp, now) >= GUIDANCE.max_age_s):
      return None
    return _phone_guidance(nav)

  # The phone can take over between two 1 Hz navInstruction messages.
  if nav.connected and nav.active and sm.valid['naviTbt'] and 0 < stamp <= now < stamp + GUIDANCE.max_age_s * 1e9:
    return None

  kind, modifier, distance = instruction.maneuverType, instruction.maneuverModifier, instruction.maneuverDistance
  current = following = None
  if kind and math.isfinite(distance):
    current = Turn(_map_symbol(kind, modifier), max(0., distance))
    # A depart step can precede the banner, and the banner can briefly outlive a passed step.
    for first, second in pairwise(instruction.allManeuvers):
      if (first.type == kind and first.modifier == modifier and math.isclose(first.distance, distance, abs_tol=GUIDANCE.match_distance_m)
          and math.isfinite(second.distance) and second.distance >= first.distance):
        following = Turn(_map_symbol(second.type, second.modifier), second.distance - first.distance)
        break
  title = ' '.join((instruction.maneuverPrimaryText or instruction.maneuverSecondaryText)[:GUIDANCE.title_length].split())
  seconds = instruction.timeRemaining
  arrival = int(time.time() + seconds) if math.isfinite(seconds) and seconds >= 0 else 0  # noqa: TID251
  return Guidance(current, following, title, instruction.distanceRemaining, seconds, arrival)

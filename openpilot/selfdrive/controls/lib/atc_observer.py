"""Read-only TBT diagnostics for the cluster and log replay. No control messages or device dependencies."""
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from openpilot.selfdrive.controls.lib.atc_labels import LABEL, REASON as R
from openpilot.selfdrive.controls.lib.atc_checks import CLEARANCE, COMMAND, LANE_LINE, SIGNAL, front_gap_blocked
from openpilot.selfdrive.navigation.tbt import TBT


# Diagnostic windows only. A status update can repeat an earlier guidance fix.
@dataclass(frozen=True, slots=True)
class ObserverConfig:
  services: tuple[str, ...] = ("naviTbt", "carState", "carControl", "modelV2", "radarState")
  publish_timeout_ns: int = 1_500_000_000
  guidance_timeout_s: float = 5.
  car_timeout_ns: int = 100_000_000
  sample_timeout_ns: int = 350_000_000
  lever_hold_ns: int = 1_000_000_000
  phase_reasons: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "signal": R.signal_request, "change": R.change_request, "turn": R.turn_request,
  }))


OBSERVER = ObserverConfig()


@dataclass(frozen=True, slots=True)
class RouteConfig:
  review_distance_m: int = 350
  progress_tolerance_m: float = 15.
  point_tolerance_m: float = 50.
  right_candidates: tuple[str, ...] = ("forkRight", "exitRight")
  maneuvers_by_source: Mapping[int, Mapping[int, str]] = field(default_factory=lambda: MappingProxyType({0: TBT.tmap, 1: TBT.naver}))
  commands: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({
    "turnRight": COMMAND.turn_right, "turnLeft": COMMAND.turn_left,
    "exitRight": COMMAND.exit_right, "forkRight": COMMAND.fork_right,
  }))


ROUTE = RouteConfig()


@dataclass(frozen=True, slots=True)
class EvidenceConfig:
  min_speed_mps: float = 50 / 3.6
  side_gap_m: int = 7
  rear_gap_m: float = 5.
  rear_prediction_s: float = 3.
  max_edge_std: float = 0.5
  min_lane_prob: float = 0.5
  edge_prob_threshold: float = 0.35


EVIDENCE = EvidenceConfig()


@dataclass(frozen=True, slots=True)
class ATCResult:
  state: str
  reasons: tuple[str, ...]
  unknowns: tuple[str, ...] = ()
  point_id: int = 0
  kind: str = "none"
  direction: str = ""
  turn_type: int = 0
  distance_raw: int = -1
  distance: int = -1
  age: float = -1.
  lever: str = ""
  lamp: int = 0
  manual_start: bool = False
  manual_direction: str = ""
  navi_type: int = -1
  publish_age: float = -1.
  point_basis: str = ""
  atc_phase: str = ""

  @property
  def title(self):
    return LABEL.title[self.kind]

  @property
  def status(self):
    return LABEL.status[self.state]

  def hud(self):
    return {"state": self.state, "title": self.title, "status": self.status,
            "reason": (self.reasons or self.unknowns or ("",))[0], "distance": self.distance}


def _enum(value, names):
  # Supports capnp readers, integer fixtures and exported enum names.
  raw = getattr(value, "raw", value)
  return names[raw] if type(raw) is int and 0 <= raw < len(names) else str(raw)


def _point_key(source, turn):
  # Old and current Naver codes can describe the same instruction.
  return (source, TBT.naver.get(turn, turn) if source == 1 else turn)


def _atc_direction(meta):
  return _enum(getattr(meta, "atcDirection", 0), ("none", "left", "right"))


def _atc_phase(model, kind, direction):
  if model is None or kind not in ROUTE.commands:
    return ""
  meta = model.meta
  if _atc_direction(meta) != direction or not (meta.navModel and meta.navMapValid and meta.navCommand == ROUTE.commands[kind]):
    return ""
  desire = _enum(meta.desire, ("none", "turnLeft", "turnRight", "laneChangeLeft", "laneChangeRight"))
  state = _enum(meta.laneChangeState, ("off", "preLaneChange", "laneChangeStarting", "laneChangeFinishing"))
  if state != "off":
    changing_right = state in ("laneChangeStarting", "laneChangeFinishing") and _enum(meta.laneChangeDirection, ("none", "left", "right")) == "right"
    return "change" if kind in ROUTE.right_candidates and desire == "laneChangeRight" and changing_right else ""
  if desire == "none":
    return "signal"
  return "turn" if kind == desire else ""


def _radar_checks(radar, blocks, unknowns):
  if radar is None:
    unknowns.append(R.radar)
    return
  errors = radar.radarErrors
  if errors.canError or errors.wrongConfig or errors.radarFault or errors.radarUnavailableTemporary:
    unknowns.append(R.radar_error)
    return
  for lead in (radar.leadRight, *radar.leadsRight):
    if not lead.present:
      continue
    d, v = lead.dRel, lead.vRel
    if not (math.isfinite(d) and math.isfinite(v)):
      unknowns.append(R.radar_error)
    elif front_gap_blocked(d, v):
      blocks.append(R.front)
    elif d < 0 and max(d, d + v * EVIDENCE.rear_prediction_s) >= -EVIDENCE.rear_gap_m:
      blocks.append(R.rear)


def _model_checks(model, blocks, unknowns):
  if model is None:
    unknowns.append(R.model)
    return
  probs, edges = model.laneLineProbs, model.roadEdgeStds
  if len(probs) < 3 or len(edges) < 2 or not (0 <= probs[2] <= 1 and math.isfinite(edges[1]) and edges[1] >= 0):
    unknowns.append(R.model)
  elif edges[1] < EVIDENCE.max_edge_std or (probs[2] <= EVIDENCE.min_lane_prob and 1. - edges[1] > EVIDENCE.edge_prob_threshold):
    blocks.append(R.edge)
  elif probs[2] <= EVIDENCE.min_lane_prob:
    unknowns.append(R.missing_line)
  elif not model.meta.laneChangeAvailableRight:
    # Existing dashboard hint combines space, BSD hold and lane settings. True
    # cannot prove rear coverage or make an unknown lane boundary traversable.
    unknowns.append(R.space)


class ATCObserver:
  """Keep only scalar observations. The caller owns all messages and the monotonic clock."""

  def __init__(self):
    self.last_ns = 0
    self.travel = 0.
    self.prev_speed = None
    self.car_stamp = 0
    self.last_solid_ns = None
    self.counts = None
    self.changing = False
    self.point_id = 0
    self.point = None
    self.point_basis = ""
    self.last_used = None
    self.next_point = None
    self.route = None
    self.fix = None
    self.anchor = 0.
    self.frozen = False
    self.distance_raw = -1
    self.canceled = ""
    self.manual = False
    self.lever_until_ns = 0

  def _inputs(self, now_ns, car, model):
    # A lamp (including its debounce tail) is never evidence of a new stalk press.
    speed = car.vEgo if car is not None and math.isfinite(car.vEgo) and car.vEgo >= 0 else None
    elapsed = now_ns - self.last_ns
    if speed is not None and self.prev_speed is not None and 0 < elapsed <= OBSERVER.car_timeout_ns:
      self.travel += (speed + self.prev_speed) * 0.5 * elapsed * 1e-9
    self.prev_speed = speed
    self.last_ns = now_ns
    lever = ""
    if car is not None:
      counts = (car.leftBlinkerStalkCount, car.rightBlinkerStalkCount)
      if self.counts is not None:
        left, right = ((new - old) % SIGNAL.counter_modulus == 1 for new, old in zip(counts, self.counts, strict=True))
        lever = "both" if left and right else "left" if left else "right" if right else ""
      self.counts = counts
      if car.rightLaneLine > 0 and car.rightLaneLine % 10 in LANE_LINE.solid_types:
        self.last_solid_ns = now_ns
    else:
      self.counts = None
    start = ""
    if model is not None:
      state = _enum(model.meta.laneChangeState, ("off", "preLaneChange", "laneChangeStarting", "laneChangeFinishing"))
      manual = _atc_direction(model.meta) == "none"
      if manual and state == "laneChangeStarting" and not self.changing:
        start = _enum(model.meta.laneChangeDirection, ("none", "left", "right"))
      self.changing = manual and state in ("laneChangeStarting", "laneChangeFinishing")
    return lever, start if start in ("left", "right") else ""

  def _car_checks(self, car, now_ns, lamp, blocks, unknowns):
    if car is None:
      unknowns.append(R.car)
    else:
      if not car.canValid:
        blocks.append(R.can)
      if _enum(car.gearShifter, ("unknown", "park", "drive")) != "drive":
        blocks.append(R.gear)
      if car.steerFaultTemporary or car.steerFaultPermanent:
        blocks.append(R.steer_fault)
      if lamp == SIGNAL.hazard_lamp or (car.leftBlinker and car.rightBlinker):
        blocks.append(R.hazard)
      elif lamp or car.leftBlinker or car.rightBlinker:
        blocks.append(R.lamp)
      if car.brakePressed:
        blocks.append(R.brake)
      if car.gasPressed:
        blocks.append(R.gas)
      if car.rightBlindspot:
        blocks.append(R.bsd)
      if 0 < car.rightRearLongDist < EVIDENCE.side_gap_m:
        blocks.append(R.rear)
      if 0 < car.rightLongDist < EVIDENCE.side_gap_m:
        blocks.append(R.front)
      if car.steeringPressed:
        blocks.append(R.steering)
      if self.prev_speed is None:
        unknowns.append(R.car)
      elif self.prev_speed < EVIDENCE.min_speed_mps:
        blocks.append(R.speed)
      line = car.rightLaneLine
      if line <= 0:
        unknowns.append(R.missing_line)
      elif line % 10 in LANE_LINE.solid_types:
        blocks.append(R.solid)
      elif line != LANE_LINE.white_dashed:
        blocks.append(R.line)
      elif self.last_solid_ns is not None and now_ns - self.last_solid_ns < CLEARANCE.confirm_ns:
        blocks.append(R.line_hold)

  def _track(self, nav, source, route, stamp, age, speed):
    # A given point's remaining distance to the destination stays roughly
    # constant as the vehicle moves. Both Naver distances start at the car.
    raw, remaining = nav.distance, nav.destinationDistance
    tail = remaining - raw if remaining >= raw else None
    key = _point_key(source, nav.turnType)
    fix = (route, nav.guidanceSeq, nav.guidanceMonoTime) if nav.sessionId else (stamp, raw, nav.turnType)
    if fix != self.fix:
      prev_tail = self.point[1] if self.point else None
      delta = prev_tail - tail if prev_tail is not None and tail is not None else 0
      promoted = (self.next_point is not None and key == self.next_point[0] and tail is not None
                  and abs(self.next_point[1] - tail) < ROUTE.progress_tolerance_m and delta > ROUTE.progress_tolerance_m)
      # A single distance jump or reconnect is not evidence of a new exit.
      passed = 0 <= self.distance_raw <= ROUTE.progress_tolerance_m and delta > ROUTE.point_tolerance_m and raw > self.distance_raw
      changed = self.point is None or self.point[0] != key or promoted or passed
      if changed:
        if self.canceled or self.manual:
          self.last_used = self.point
        self.point_id += 1
        self.canceled = ""
        self.manual = False
        self.lever_until_ns = 0
        self.point = (key, tail)
        self.point_basis = "next" if promoted else "destination" if tail is not None else "code"
        if (self.last_used is not None and self.last_used[0] == key and not (promoted or passed)
            and (tail is None or self.last_used[1] is None or abs(tail - self.last_used[1]) <= ROUTE.point_tolerance_m)):
          self.canceled = R.prior
      elif route != self.route and not self.canceled:
        self.canceled = R.route
      elif raw > self.distance_raw + ROUTE.point_tolerance_m or abs(delta) > ROUTE.point_tolerance_m:
        self.point_basis = "ambiguous"
        self.canceled = self.canceled or R.distance
      elif prev_tail is None and tail is not None:
        self.point = (key, tail)
        self.point_basis = "destination"
      if changed or raw != self.distance_raw or route != self.route:
        self.anchor = self.travel - speed * age
        self.frozen = False
      else:
        # Only a newly received fix can contradict progress. Braking or
        # losing the car sample between fixes must not imply frozen guidance.
        self.frozen |= self.travel - self.anchor > speed * age + ROUTE.progress_tolerance_m
      self.next_point = (_point_key(source, nav.nextTurnType), remaining - nav.nextDistance) if (
        source == 1 and nav.nextTurnType > 0 and raw < nav.nextDistance <= remaining) else None
      self.route, self.fix, self.distance_raw = route, fix, raw
    return max(0, round(raw - (self.travel - self.anchor)))

  def update(self, now_ns: int, messages: Mapping[str, object], stamps: Mapping[str, int], valid: Mapping[str, bool]) -> ATCResult:
    def fresh(service, timeout=OBSERVER.sample_timeout_ns):
      stamp = stamps.get(service, 0)
      if stamp > 0 and 0 <= now_ns - stamp < timeout and valid.get(service, False):
        return messages.get(service)
      return None

    if now_ns < self.last_ns:
      last_id = self.point_id
      self.__init__()
      self.point_id = last_id
      return ATCResult("unknown", (R.clock,))
    car, model, control = fresh("carState", OBSERVER.car_timeout_ns), fresh("modelV2"), fresh("carControl", OBSERVER.car_timeout_ns)
    # Button events belong to one car sample. A later navigation update must
    # not consume the same press again for a different point.
    cancel = False
    if car is not None and stamps["carState"] != self.car_stamp:
      self.car_stamp = stamps["carState"]
      cancel = any(event.pressed and str(event.type) == "cancel" for event in car.buttonEvents)
    lever, start = self._inputs(now_ns, car, model)
    nav = fresh("naviTbt", OBSERVER.publish_timeout_ns)
    stamp = stamps.get("naviTbt", 0)
    if nav is None:
      if not stamp:
        return ATCResult("idle", (R.waiting,))
      return ATCResult("unknown", (R.clock if stamp > now_ns else R.lag,))
    if not nav.connected or not nav.active:
      return ATCResult("idle", (R.disconnected if not nav.connected else R.inactive,))
    publish_age = (now_ns - stamp) * 1e-9
    age = nav.guidanceAge + publish_age
    if not nav.guidanceValid:
      return ATCResult("idle", (R.stale if nav.guidanceAge >= OBSERVER.guidance_timeout_s else R.no_guidance,))
    if not math.isfinite(age) or nav.guidanceAge < 0 or nav.distance < 0:
      return ATCResult("unknown", (R.invalid,))
    if age >= OBSERVER.guidance_timeout_s:
      return ATCResult("unknown", (R.stale,))
    if nav.sessionId:
      if not nav.guidanceMonoTime or not nav.guidanceSeq:
        return ATCResult("unknown", (R.route,))
      if (nav.guidanceMonoTime > stamp or
          (self.route == (nav.sessionId, nav.routeEpoch) and self.fix is not None and nav.guidanceMonoTime < self.fix[2])):
        return ATCResult("unknown", (R.clock,))
      age = max(age, (now_ns - nav.guidanceMonoTime) * 1e-9)
      if age >= OBSERVER.guidance_timeout_s:
        return ATCResult("unknown", (R.stale,))

    source = nav.naviType
    # The observer and navd read the same raw turn codes. A display icon
    # can represent several instructions and must never select a maneuver.
    kind = ROUTE.maneuvers_by_source.get(source, {}).get(nav.turnType, "other")
    if kind == "turnLeft" and nav.unprotectedLeft:
      kind = "unprotectedLeft"
    elif nav.unprotectedLeft and kind != "unprotectedLeft":
      kind = "other"
    direction = "left" if kind.endswith("Left") else "right" if kind.endswith("Right") else ""
    distance = self._track(nav, source, (nav.sessionId, nav.routeEpoch), stamp, age, self.prev_speed or 0.)
    lamp = car.blinkerLamp if car is not None else 0

    def result(state, *reasons, unknowns=(), atc_phase=""):
      return ATCResult(state=state, reasons=tuple(dict.fromkeys(reasons)), unknowns=tuple(dict.fromkeys(unknowns)),
                       point_id=self.point_id, point_basis=self.point_basis, kind=kind, direction=direction,
                       navi_type=source, turn_type=nav.turnType, distance_raw=nav.distance, distance=distance,
                       age=age, publish_age=publish_age, lever=lever, lamp=lamp, manual_start=bool(start), manual_direction=start,
                       atc_phase=atc_phase)

    if kind == "other":
      return result("excluded", R.source if source not in ROUTE.maneuvers_by_source else R.other)
    if distance <= 0:
      return result("excluded", R.passed)
    if kind in ("forkLeft", "exitLeft"):
      return result("excluded", R.left)
    # Report the model's actual request separately from driver actions. An
    # illuminated lamp or matching route alone never establishes ATC ownership.
    phase = _atc_phase(fresh("modelV2", OBSERVER.car_timeout_ns), kind, direction)
    if phase:
      # carState can carry the driver's veto before the next model frame.
      if not self.canceled and car is not None and car.canValid:
        if cancel:
          self.canceled = R.cancel
        elif lever or car.blinkerLever:
          self.canceled = R.lever
        elif car.steeringPressed:
          opposing = car.steeringTorque < 0 if direction == "left" else car.steeringTorque > 0
          self.canceled = R.counter if opposing else R.steering
      if not self.canceled:
        return result("automatic", OBSERVER.phase_reasons[phase], atc_phase=phase)
    if kind not in ROUTE.right_candidates:
      return result("canceled", self.canceled) if self.canceled else result("observe", R.turn)
    if distance > ROUTE.review_distance_m and not (self.canceled or self.manual):
      return result("unknown", R.distance) if self.frozen else result("observe", R.approach)

    blocks, unknowns = [], []
    self._car_checks(car, now_ns, lamp, blocks, unknowns)
    if control is None:
      unknowns.append(R.control)
    else:
      if control.cruiseControl.cancel:
        blocks.append(R.control_cancel)
      if not control.latActive:
        blocks.append(R.lat)

    _radar_checks(fresh("radarState"), blocks, unknowns)
    _model_checks(model, blocks, unknowns)
    # The five observer streams do not establish sensor freshness, rear
    # coverage or route-to-lane match. Absence of a block is not permission.
    unknowns.extend((R.coverage, R.need, R.freshness))
    if not self.canceled and car is not None and car.canValid:
      if cancel:
        self.canceled = R.cancel
      elif lever in ("left", "both"):
        self.canceled = R.lever
      elif (control is not None and control.latActive and not self.changing and not self.manual and
            car.steeringPressed and car.steeringTorque > 0):
        self.canceled = R.counter
    if self.canceled:
      return result("canceled", self.canceled, *blocks, unknowns=unknowns)
    if start:
      self.manual = True
    if self.manual or (model is not None and self.changing):
      return result("manual", R.change if model is not None and self.changing else R.manual, *blocks, unknowns=unknowns)
    if lever == "right":
      self.lever_until_ns = now_ns + OBSERVER.lever_hold_ns
    if car is not None and car.canValid and (now_ns < self.lever_until_ns or car.blinkerLever):
      return result("manual", R.lever, *blocks, unknowns=unknowns)
    if self.frozen:
      return result("unknown", R.distance, *blocks, unknowns=unknowns)
    return result("blocked" if blocks else "unknown", *blocks, unknowns=unknowns)

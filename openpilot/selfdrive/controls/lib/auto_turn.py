"""Route-driven turn and right exit requests, separate from the driver's lane change state machine."""
import math
from types import SimpleNamespace

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.lane_change_availability import LaneChangeAvailability
from openpilot.selfdrive.navigation.model_input import Guidance, fresh

Direction = log.LaneChangeDirection
Desire = log.Desire

TURN = SimpleNamespace(
  right_command=10,
  left_command=15,
  max_speed_mps=35 / 3.6,
  signal_distance_m=45.0,
  request_distance_m=20.0,
  edge_sample_m=5.0,
  min_edge_distance_m=1.0,
  max_edge_distance_m=4.0,
  max_edge_std=0.5,
  max_adjacent_line_prob=0.5,
)

LANE_CHANGE = SimpleNamespace(
  right_exit_commands=(20, 23),
  min_time_to_exit_s=3.0,
  max_time_to_exit_s=12.0,
  max_distance_m=350.0,
  white_dashed_line=10,
  solid_line_type=1,
  solid_line_hold_s=1.0,
  min_duration_s=0.5,
  completion_prob=0.02,
)

TRACKING = SimpleNamespace(
  new_junction_m=50.0,
  tail_tolerance_m=15.0,
  travel_tolerance_m=10.0,
  min_approach_m=2.0,
  min_travel_m=1.0,
  min_speed_mps=0.3,
  max_fix_gap_ns=2_000_000_000,
)

TIMING = SimpleNamespace(
  max_frame_gap_s=0.15,
  max_fix_age_ns=1_500_000_000,
  max_car_age_ns=100_000_000,
  max_radar_age_ns=150_000_000,
  clear_time_s=0.2,
  max_duration_s=8.0,
)

SIGNAL = SimpleNamespace(
  left_lamp=1,
  right_lamp=2,
  timeout_s=2.5,
  min_time_s=1.0,
  max_lamp_gap_s=1.0,
  feedback_hold_s=1.0,
)


def outer_lane(model, left):
  # A missing adjacent lane alone is not evidence of an outer lane.
  index, side = (0, -1) if left else (1, 1)
  if len(model.roadEdges) != 2 or len(model.roadEdgeStds) != 2 or len(model.laneLineProbs) != 4:
    return False
  edge = LaneChangeAvailability._sample_y(model.roadEdges[index], TURN.edge_sample_m)
  return (edge is not None and TURN.min_edge_distance_m < side * edge < TURN.max_edge_distance_m
          and 0. <= model.roadEdgeStds[index] < TURN.max_edge_std
          and 0. <= model.laneLineProbs[0 if left else 3] < TURN.max_adjacent_line_prob)


def clear_side(radar, speed, left):
  errors = radar.radarErrors
  if errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary:
    return False
  leads = (radar.leadLeft, *radar.leadsLeft) if left else (radar.leadRight, *radar.leadsRight)
  return not any(LaneChangeAvailability._lead_is_unsafe(speed, lead) for lead in leads)


class AutoTurn:
  def __init__(self):
    self.direction = Direction.none
    self.desire = Desire.none
    self.point: Guidance | None = None
    self.used = False
    self.approaching = False
    self.last_fix = 0
    self.travel = 0.
    self.last_time = 0.
    self.last_solid = 0.
    self.last_lamp = 0.
    self.first_lamp = 0.
    self.started = 0.
    self.executing = 0.
    self.clear_since = 0.
    self.stalk = None
    self.feedback_until = 0.
    self.canceled = False

  def suppress_guidance(self, cue):
    return (self.canceled and self.point is not None and cue is not None and cue.fix > 0
            and abs(cue.tail - self.point.tail) <= TRACKING.tail_tolerance_m)

  @property
  def owns_signal(self):
    return self.direction != Direction.none or self.last_time < self.feedback_until

  def _stop(self, completed=False):
    if self.direction:
      self.feedback_until = self.last_time + SIGNAL.feedback_hold_s
      self.canceled = not completed
    self.direction = Direction.none
    self.desire = Desire.none
    self.clear_since = self.started = self.executing = self.first_lamp = self.last_lamp = 0.

  def _track(self, cue, elapsed, speed):
    # Both Navdy distances are relative to ego. Their difference identifies one junction
    # across fix repetitions, code aliases and brief route outages.
    point = self.point
    if (point is None or point.tail - cue.tail > TRACKING.new_junction_m
        or (point.route_id != cue.route_id and abs(point.tail - cue.tail) > TRACKING.new_junction_m)):
      self._stop()
      self.point = cue
      self.used = self.approaching = self.canceled = False
      self.last_fix, self.travel = cue.fix, 0.
      return False
    if (point.route_id != cue.route_id or point.command != cue.command or abs(point.tail - cue.tail) > TRACKING.tail_tolerance_m
        or cue.fix < self.last_fix):
      self.used = True
      return False
    if 0 < elapsed <= TIMING.max_frame_gap_s and math.isfinite(speed):
      self.travel += speed * elapsed
    if cue.fix > self.last_fix:
      # Do not count heartbeats, interpolation or implausible jumps as approach evidence.
      delta = point.distance - cue.distance
      if abs(delta - self.travel) > TRACKING.travel_tolerance_m or cue.fix - self.last_fix > TRACKING.max_fix_gap_ns:
        self.approaching = False
        self.point = cue
        self.travel = 0.
        if self.direction:
          self.used = True
      elif delta >= TRACKING.min_approach_m and self.travel >= TRACKING.min_travel_m:
        self.approaching = True
        self.point = cue
        self.travel = 0.
      self.last_fix = cue.fix
    return self.approaching

  def update(self, sm, cue: Guidance | None, model, now_ns: int, lane_change_min: float, *, enabled=True):
    now = now_ns * 1e-9
    cs, cc, sensors = sm['carState'], sm['carControl'], sm['atcSensors']
    speed = cs.vEgo
    counts = (cs.leftBlinkerStalkCount, cs.rightBlinkerStalkCount)
    lever = cs.blinkerLever or (self.stalk is not None and counts != self.stalk)
    self.stalk = counts
    solid_line = cs.rightLaneLine % 10 == LANE_CHANGE.solid_line_type
    if solid_line:
      self.last_solid = now
    if not enabled:
      # Keep the one-request lockout and lamp feedback window across a quick off/on.
      # A pending approach must be established again from new fixes.
      self.last_time = now
      self._stop()
      if not self.used:
        self.point = None
      self.approaching = False
      self.travel = 0.
    if lever and not self.direction:
      self.feedback_until = 0.
    if not enabled:
      return

    override = (lever or cs.steeringPressed
                or cs.brakePressed or cs.gasPressed or cc.cruiseControl.cancel or
                any(event.pressed and str(event.type) == 'cancel' for event in cs.buttonEvents))
    continuous = 0 < now - self.last_time <= TIMING.max_frame_gap_s
    turn = cue is not None and cue.command in (TURN.right_command, TURN.left_command)
    tracked = (cue is not None and (turn or cue.command in LANE_CHANGE.right_exit_commands) and cue.tail >= 0 and cue.fix > 0
               and 0 <= now_ns - cue.fix < TIMING.max_fix_age_ns and cue.distance > 0 and self._track(cue, now - self.last_time, speed))
    self.last_time = now
    if (not continuous or not tracked or model is None or cue is None or
        not all(fresh(sm, s, now_ns, TIMING.max_car_age_ns) for s in ('carState', 'carControl', 'atcSensors')) or
        not fresh(sm, 'radarState', now_ns, TIMING.max_radar_age_ns) or
        not (cc.enabled and cc.latActive and cs.canValid and not cs.canTimeout and str(cs.gearShifter) == 'drive'
             and sensors.rearValid and sensors.signalsValid and math.isfinite(speed) and speed > TRACKING.min_speed_mps)
        or cs.steerFaultTemporary or cs.steerFaultPermanent or cs.vehicleSensorsInvalid
        or cs.steeringDisengage or cs.standstill or cs.lowSpeedAlert or override):
      self._stop()
      return

    left = cue.command == TURN.left_command
    lamp = SIGNAL.left_lamp if left else SIGNAL.right_lamp
    blocked = (sensors.leftBlocked or cs.leftBlindspot) if left else (sensors.rightBlocked or cs.rightBlindspot)
    opposite = cs.rightBlinker if left else cs.leftBlinker
    changing = model.meta.laneChangeState != log.LaneChangeState.off
    if changing and not self.direction:
      self.used = True
    if (blocked or opposite or cs.blinkerLamp not in (0, lamp) or not clear_side(sm['radarState'], speed, left)
        or (turn and speed >= TURN.max_speed_mps) or (not turn and speed < lane_change_min)
        or (not turn and (not sensors.laneValid or solid_line))
        or (not self.direction and (self.used or sensors.signalActive or cs.leftBlinker or cs.rightBlinker or cs.blinkerLamp))):
      self._stop()
      return

    if not self.executing:
      ready = (cue.distance <= TURN.signal_distance_m and outer_lane(model, left)) if turn else (
        LANE_CHANGE.min_time_to_exit_s * speed < cue.distance <= min(LANE_CHANGE.max_distance_m, LANE_CHANGE.max_time_to_exit_s * speed)
        and cs.rightLaneLine == LANE_CHANGE.white_dashed_line and now - self.last_solid >= LANE_CHANGE.solid_line_hold_s
        and model.meta.laneChangeAvailableRight)
      if not ready:
        self._stop()
        return
      self.clear_since = self.clear_since or now
      if now - self.clear_since < TIMING.clear_time_s:
        return
      if not self.direction:
        self.direction = Direction.left if left else Direction.right
        self.started, self.used = now, True

    # Wait for the acknowledged SPAS session and actual lamp feedback. Never treat
    # the software request itself as confirmation, or feed its lamp into manual LC.
    if sensors.signalActive and cs.blinkerLamp == lamp:
      self.first_lamp = self.first_lamp or now
      self.last_lamp = now
    if (now - self.started >= TIMING.max_duration_s or (not self.first_lamp and now - self.started >= SIGNAL.timeout_s)
        or (self.first_lamp and (not sensors.signalActive or now - self.last_lamp >= SIGNAL.max_lamp_gap_s))):
      self._stop()
      return
    if not self.first_lamp or now - self.first_lamp < SIGNAL.min_time_s:
      return
    if turn:
      if cue.distance <= TURN.request_distance_m:
        self.desire = Desire.turnLeft if left else Desire.turnRight
        self.executing = self.executing or now
    elif not self.executing:
      self.desire = Desire.laneChangeRight
      self.executing = now
    elif now - self.executing >= LANE_CHANGE.min_duration_s:
      state = model.meta.desireState
      if len(state) <= Desire.laneChangeRight or not 0. <= state[Desire.laneChangeRight] <= 1.:
        self._stop()
      elif state[Desire.laneChangeRight] < LANE_CHANGE.completion_prob:
        self._stop(completed=True)

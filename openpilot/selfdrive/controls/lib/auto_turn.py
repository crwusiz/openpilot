"""Route-driven turn and right exit requests, separate from the driver's lane change state machine."""
import math
from dataclasses import dataclass

from openpilot.cereal import log
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.controls.lib.atc_checks import CLEARANCE, COMMAND, LANE_LINE, SIGNAL, front_gap_blocked
from openpilot.selfdrive.controls.lib.lane_change_availability import LaneChangeAvailability
from openpilot.selfdrive.controls.lib.turn_side import TurnSide, radar_fault
from openpilot.selfdrive.navigation.model_input import Guidance, fresh

Direction = log.LaneChangeDirection
Desire = log.Desire


@dataclass(frozen=True, slots=True)
class TurnConfig:
  right_command: int = COMMAND.turn_right
  left_command: int = COMMAND.turn_left
  max_speed_mps: float = 35 / 3.6
  target_speed_mps: float = 20 / 3.6
  decel_mps2: float = 1.2
  turn_end_s: float = 6.
  buffer_s: float = 2.
  signal_distance_m: float = 45.0
  request_distance_m: float = 20.0


TURN = TurnConfig()


@dataclass(frozen=True, slots=True)
class LaneChangeConfig:
  right_exit_commands: tuple[int, ...] = (COMMAND.exit_right, COMMAND.fork_right)
  min_time_to_exit_s: float = 3.0
  max_time_to_exit_s: float = 12.0
  max_distance_m: float = 350.0
  min_duration_s: float = 0.5
  completion_prob: float = 0.02


LANE_CHANGE = LaneChangeConfig()


@dataclass(frozen=True, slots=True)
class TrackingConfig:
  new_junction_m: float = 50.0
  tail_tolerance_m: float = 15.0
  travel_tolerance_m: float = 10.0
  min_approach_m: float = 2.0
  min_travel_m: float = 1.0
  min_speed_mps: float = 0.3
  max_fix_gap_ns: int = 2_000_000_000


TRACKING = TrackingConfig()


@dataclass(frozen=True, slots=True)
class TimingConfig:
  max_frame_gap_s: float = 0.15
  max_fix_age_ns: int = 1_500_000_000
  max_car_age_ns: int = 100_000_000
  max_radar_age_ns: int = 150_000_000
  clear_frames: int = 1 + round(CLEARANCE.confirm_ns * 1e-9 / DT_MDL)
  max_duration_s: float = 8.0


TIMING = TimingConfig()


def turn_speed_limit(distance_m: float, delay_distance_m: float = 0.) -> float:
  # carrot-wip update_auto_turn: reserve the turn-end distance and the final
  # approach buffer at turn speed, then work backwards at constant deceleration.
  if not math.isfinite(distance_m) or distance_m <= 0. or not math.isfinite(delay_distance_m) or delay_distance_m < 0.:
    return 0.
  target = TURN.target_speed_mps
  remaining = max(0., distance_m - delay_distance_m - target * (TURN.turn_end_s + TURN.buffer_s))
  return math.sqrt(target**2 + 2. * TURN.decel_mps2 * remaining)


def clear_side(radar, speed, left):
  if radar_fault(radar):
    return False
  leads = (radar.leadLeft, *radar.leadsLeft) if left else (radar.leadRight, *radar.leadsRight)
  # Check the entire target side. The nearest selected lead may be pulling
  # away while another vehicle will close the gap within three seconds.
  return not any(LaneChangeAvailability._lead_is_unsafe(speed, lead) or
                 (lead.present and front_gap_blocked(lead.dRel, lead.vRel)) for lead in leads)


def in_signal_range(cue, speed):
  if cue.command in (TURN.left_command, TURN.right_command):
    return cue.distance <= TURN.signal_distance_m
  return LANE_CHANGE.min_time_to_exit_s * speed < cue.distance <= min(LANE_CHANGE.max_distance_m, LANE_CHANGE.max_time_to_exit_s * speed)


class AutoTurn:
  def __init__(self, longitudinal_delay_s: float = 0.):
    self.longitudinal_delay_s = longitudinal_delay_s
    self.direction = Direction.none
    self.desire = Desire.none
    self.turn_speed = 0.
    self.point: Guidance | None = None
    # A signal may be spent at a junction while its speed cap is still needed.
    self.used = self.vetoed = False
    self.left, self.right = TurnSide(True), TurnSide(False)
    self.approaching = False
    self.last_fix = 0
    self.travel = 0.
    self.last_time = 0.
    self.last_lamp = 0.
    self.first_lamp = 0.
    self.started = 0.
    self.executing = 0.
    self.clear_since = self.clear_frames = self.first_lane_stamp = self.last_lane_stamp = 0
    self.stalk = None
    self.cancel_button_count = None
    self.feedback_until = 0.
    self.canceled = False
    self.override_inputs: dict[str, bool] | None = None
    self.withdraw_desire = False
    self.status = "idle"

  def suppress_guidance(self, cue):
    return (self.canceled and self.point is not None and cue is not None and cue.fix > 0
            and abs(cue.tail - self.point.tail) <= TRACKING.tail_tolerance_m)

  @property
  def owns_signal(self):
    return self.direction != Direction.none or self.last_time < self.feedback_until

  def _stop(self, status="tracking", *, completed=False, lateral_only=False):
    self.status = status
    if self.direction:
      self.feedback_until = self.last_time + SIGNAL.feedback_hold_s
      self.withdraw_desire = not completed and self.desire != Desire.none
      self.canceled = not completed and (not lateral_only or self.withdraw_desire)
      if self.canceled:
        self.turn_speed = 0.
    self.direction = Direction.none
    self.desire = Desire.none
    self.clear_since = self.clear_frames = self.first_lane_stamp = self.last_lane_stamp = 0
    self.started = self.executing = self.first_lamp = self.last_lamp = 0.

  def _track(self, cue, elapsed, speed):
    # Both Navdy distances are relative to ego. Their difference identifies one junction
    # across fix repetitions, code aliases and brief route outages.
    point = self.point
    if (point is None or point.tail - cue.tail > TRACKING.new_junction_m
        or (point.route_id != cue.route_id and abs(point.tail - cue.tail) > TRACKING.new_junction_m)):
      self._stop()
      self.point = cue
      self.used = self.vetoed = self.approaching = self.canceled = False
      self.last_fix, self.travel = cue.fix, 0.
      return False
    if (point.route_id != cue.route_id or point.command != cue.command or abs(point.tail - cue.tail) > TRACKING.tail_tolerance_m
        or cue.fix < self.last_fix):
      self.used = self.vetoed = True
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

  def _preview_turn(self, cs, cc, cue: Guidance) -> float:
    if self.vetoed or self.canceled or not cc.longActive or cs.accFaulted:
      return 0.
    # Guidance already projects the age of the phone fix. Account only for actuator delay here.
    limit = turn_speed_limit(cue.distance, cs.vEgo * self.longitudinal_delay_s)
    return limit if 0. < limit <= max(cs.vEgo, cs.vCruise / 3.6) else 0.

  def update(self, sm, cue: Guidance | None, model, now_ns: int, lane_change_min: float, *, enabled=True):
    self.override_inputs = None
    self.withdraw_desire = False
    was_limiting = self.turn_speed > 0.
    self.turn_speed = 0.
    now = now_ns * 1e-9
    cs, cc, sensors = sm['carState'], sm['carControl'], sm['atcSensors']
    speed = cs.vEgo
    counts = (cs.leftBlinkerStalkCount, cs.rightBlinkerStalkCount)
    lever = cs.blinkerLever or (self.stalk is not None and counts != self.stalk)
    self.stalk = counts
    cancel = self.cancel_button_count is not None and self.cancel_button_count != sensors.cancelButtonCount
    self.cancel_button_count = sensors.cancelButtonCount
    if not enabled:
      # Keep the one-request lockout and lamp feedback window across a quick off/on.
      # A pending approach must be established again from new fixes.
      self.last_time = now
      self._stop("disabled")
      self.left.reset()
      self.right.reset()
      if not self.used:
        self.point = None
      self.approaching = False
      self.travel = 0.
    if lever and not self.direction:
      self.feedback_until = 0.
    if not enabled:
      return

    cancel = cancel or any(event.pressed and str(event.type) == 'cancel' for event in cs.buttonEvents)
    override = lever or cs.steeringPressed or cs.brakePressed or cs.gasPressed or cc.cruiseControl.cancel or cancel
    continuous = 0 < now - self.last_time <= TIMING.max_frame_gap_s
    if not continuous or model is None:
      self.left.reset()
      self.right.reset()
    turn = cue is not None and cue.command in (TURN.right_command, TURN.left_command)
    if model is not None:
      self.left.update_geometry(model)
      self.right.update_geometry(model)
      if (fresh(sm, 'radarState', now_ns, TIMING.max_radar_age_ns) and not radar_fault(sm['radarState'])
          and fresh(sm, 'carState', now_ns, TIMING.max_car_age_ns) and math.isfinite(speed)):
        self.left.update_traffic(sm['radarState'], speed, cs.leftBlindspot)
        self.right.update_traffic(sm['radarState'], speed, cs.rightBlindspot)
    tracked = (cue is not None and (turn or cue.command in LANE_CHANGE.right_exit_commands) and cue.tail >= 0 and cue.fix > 0
               and 0 <= now_ns - cue.fix < TIMING.max_fix_age_ns and cue.distance > 0 and self._track(cue, now - self.last_time, speed))
    self.last_time = now
    # Respect a driver's veto during confirmation even if the live map cue
    # disappears in the same frame. Ordinary traffic blocks remain retryable.
    if (not self.vetoed and self.approaching and self.point is not None and (was_limiting or self.clear_since or in_signal_range(self.point, speed))
        and 0 <= now_ns - self.last_fix < TIMING.max_fix_age_ns and fresh(sm, 'carState', now_ns, TIMING.max_car_age_ns)):
      left = self.point.command == TURN.left_command
      countersteer = cs.steeringPressed and (cs.steeringTorque < 0 if left else cs.steeringTorque > 0)
      if cancel or lever or (cc.latActive and countersteer):
        self.used = self.vetoed = True
    if not continuous or not tracked or model is None or cue is None:
      rerouted = cue is not None and self.point is not None and self.point.route_id != cue.route_id
      self._stop("route_changed" if rerouted else "tracking")
      return
    if (not all(fresh(sm, s, now_ns, TIMING.max_car_age_ns) for s in ('carState', 'carControl', 'atcSensors'))
        or not fresh(sm, 'radarState', now_ns, TIMING.max_radar_age_ns)):
      self._stop("stale")
      return
    if not (cc.enabled and cc.latActive and cs.canValid and not cs.canTimeout and str(cs.gearShifter) == 'drive'):
      self._stop("controls")
      return
    radar = sm['radarState']
    if not sensors.signalsValid or radar_fault(radar):
      self._stop("sensors")
      return
    if (not math.isfinite(speed) or speed <= TRACKING.min_speed_mps or cs.steerFaultTemporary or cs.steerFaultPermanent
        or cs.vehicleSensorsInvalid or cs.steeringDisengage or cs.standstill or cs.lowSpeedAlert or override):
      if self.direction and override:
        # Snapshot the cancellation frame, including stalk/button edges between model samples.
        self.override_inputs = {
          "brake_pressed": cs.brakePressed, "gas_pressed": cs.gasPressed, "steering_pressed": cs.steeringPressed,
          "blinker_stalk": bool(lever), "cancel_button": cancel, "cruise_cancel": cc.cruiseControl.cancel,
        }
      self._stop("override" if override else "vehicle")
      return

    left = cue.command == TURN.left_command
    lamp = SIGNAL.left_lamp if left else SIGNAL.right_lamp
    opposite = cs.rightBlinker if left else cs.leftBlinker
    changing = model.meta.laneChangeState != log.LaneChangeState.off
    if changing and (turn or not self.direction):
      self.used = self.vetoed = True
      self._stop("blocked")
      return
    if opposite or cs.blinkerLamp not in (0, lamp) or (not self.owns_signal and (cs.leftBlinker or cs.rightBlinker or cs.blinkerLamp)):
      self._stop("blocked")
      return

    # Only verified navigation and driver/vehicle eligibility are shared.
    # No side, lane, or automatic lamp state is required for a speed preview.
    if turn:
      self.turn_speed = self._preview_turn(cs, cc, cue)

    if not sensors.rearValid:
      self._stop("sensors", lateral_only=turn)
      return
    if not self.direction and (self.used or sensors.signalActive or cs.leftBlinker or cs.rightBlinker or cs.blinkerLamp):
      self._stop("used" if turn and self.used else "blocked")
      return

    lane_stamp = sensors.laneMonoTime
    if turn:
      side = self.left if left else self.right
      if speed >= TURN.max_speed_mps or not in_signal_range(cue, speed):
        self._stop("approach" if self.turn_speed else "distance", lateral_only=True)
        return
      if not side.geometry_valid or (not self.executing and not side.turn_candidate(cue.distance <= TURN.request_distance_m)):
        self._stop("lane", lateral_only=True)
        return
      reason = side.blocked_reason(radar, sensors.leftBlocked if left else sensors.rightBlocked)
      # Preserve the vehicle's additional rear and secondary-lead veto on live requests.
      if reason or not clear_side(radar, speed, left):
        self._stop(reason or "side_object", lateral_only=True)
        return
    else:
      if (sensors.rightBlocked or cs.rightBlindspot or not clear_side(radar, speed, False)
          or speed < lane_change_min or not sensors.laneValid or not lane_stamp or not 0 <= now_ns - lane_stamp < LANE_LINE.max_age_ns
          or lane_stamp < self.last_lane_stamp or cs.rightLaneLine % 10 in LANE_LINE.solid_types):
        self._stop("blocked")
        return
      if not self.executing:
        ready = cs.rightLaneLine == LANE_LINE.white_dashed and model.meta.laneChangeAvailableRight
        if not ready or not in_signal_range(cue, speed):
          self._stop("lane" if not ready else "distance")
          return

    # Preserve approach and traffic diagnostics even during a persistent SPAS fault.
    if sensors.signalBlock.raw:
      self._stop(f"spas_{sensors.signalBlock}", lateral_only=turn)
      return
    self.last_lane_stamp = lane_stamp
    if not self.executing and not self.direction:
      self.status = "confirming"
      # Require continuous clearance and fresh dashed evidence. A republished
      # camera frame cannot by itself establish a newly opened lane.
      self.clear_since = self.clear_since or now_ns
      self.clear_frames += 1
      self.first_lane_stamp = self.first_lane_stamp or lane_stamp
      if (self.clear_frames < TIMING.clear_frames or now_ns - self.clear_since < CLEARANCE.confirm_ns
          or (not turn and lane_stamp - self.first_lane_stamp < CLEARANCE.confirm_ns)):
        return
      self.direction = Direction.left if left else Direction.right
      self.started, self.used = now, True

    # Wait for SPAS transport confirmation and actual lamp feedback. Never treat
    # the software request itself as confirmation, or feed its lamp into manual LC.
    if sensors.signalActive and cs.blinkerLamp == lamp:
      self.first_lamp = self.first_lamp or now
      self.last_lamp = now
    if (now - self.started >= TIMING.max_duration_s or (not self.first_lamp and now - self.started >= SIGNAL.timeout_s)
        or (self.first_lamp and (not sensors.signalActive or now - self.last_lamp >= SIGNAL.max_lamp_gap_s))):
      self._stop("lamp_timeout" if not self.first_lamp else "timeout", lateral_only=turn)
      return
    self.status = "signal" if self.first_lamp else "wait_lamp"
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
        self._stop("invalid_output")
      elif state[Desire.laneChangeRight] < LANE_CHANGE.completion_prob:
        self._stop("complete", completed=True)
    if self.desire:
      self.status = "turn" if turn else "lane_change"

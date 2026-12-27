from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum
import logging
import time

import numpy as np

from openpilot.common.constants import UnitConverter
from openpilot.common.logging_extra import queued_file_logging


@dataclass(frozen=True, slots=True)
class DebugConfig:
  log_path: str = "/data/log/traffic_debug.log"
  max_bytes: int = 10 * 1024 * 1024
  backup_count: int = 2
  interval_s: float = 0.5


DEBUG = DebugConfig()


@dataclass(frozen=True, slots=True)
class MotionConfig:
  terminal_speed_filter_window: int = 10
  stop_confirm_s: float = 0.2
  go_confirm_s: float = 1.0
  evidence_decay_rate: float = 2.0
  standstill_speed_kph: float = 1.0
  lead_margin_m: float = 3.0
  standstill_stop_distance_m: float = 20.0
  standstill_terminal_speed_ms: float = 10.0
  max_stop_detection_speed_kph: float = 82.0
  stop_distance_speed_bp_ms: tuple[float, ...] = (UnitConverter.kph_to_ms(60.0), UnitConverter.kph_to_ms(80.0))
  stop_distance_thresholds_m: tuple[float, ...] = (120.0, 150.0)
  stop_terminal_speed_ms: float = 3.0
  stop_speed_ratio: float = 0.7
  max_lateral_offset_m: float = 5.0
  go_distance_m: float = 20.0
  go_terminal_speed_ms: float = 5.0
  go_speed_increase_ms: float = 2.0


MOTION = MotionConfig()


@dataclass(frozen=True, slots=True)
class StopDistanceConfig:
  model_position_index: int = 31
  sample_count: int = 8  # 0.4 s at the 20 Hz model rate
  advance_speed_bp_kph: tuple[float, ...] = (0.0, 100.0)
  advance_distance_ratios: tuple[float, ...] = (1.0, 0.7)
  fade_distance_bp_m: tuple[float, ...] = (0.0, 50.0)
  line_buffer_m: float = 1.0
  inactive_distance_m: float = 1000.0


STOP_DISTANCE = StopDistanceConfig()


@dataclass(frozen=True, slots=True)
class StopControlConfig:
  max_entry_steering_angle_deg: float = 50.0
  entry_suppression_s: float = 10.0
  moving_release_min_speed_kph: float = 5.0
  moving_release_confirm_s: float = 1.0
  state_transition_speed_kph: float = 5.0
  initial_prepare_stop_distance_m: float = 5.0
  adjusted_stop_distance_min_m: float = 10.0
  lead_near_stop_margin_m: float = 2.0
  stopped_speed_ms: float = 0.3
  stopped_hold_s: float = 0.5


STOP_CONTROL = StopControlConfig()


@dataclass(frozen=True, slots=True)
class BrakingConfig:
  # Positive deceleration magnitudes, from comfortable to maximum braking.
  soft_decel_mps2: float = 2.2
  max_decel_mps2: float = 4.0
  urgency_bp_mps2: tuple[float, ...] = (4.0, 5.0)
  response_time_s: float = 0.5
  distance_uncertainty_m: float = 5.0
  decel_safety_buffer_mps2: float = 0.2
  mpc_sources: tuple[str, ...] = ("cruise", "e2e")


BRAKING = BrakingConfig()

traffic_log = logging.getLogger("traffic")
traffic_log.setLevel(logging.DEBUG)
traffic_log.propagate = False
traffic_log.addHandler(logging.NullHandler())


def traffic_debug_logging():
  return queued_file_logging(traffic_log, DEBUG.log_path, mode="a", max_bytes=DEBUG.max_bytes, backup_count=DEBUG.backup_count)


class XState(Enum):
  lead = 0
  cruise = 1
  e2eCruise = 2
  e2eStop = 3
  e2ePrepare = 4
  e2eStopped = 5


class TrafficState(Enum):
  """Compatibility state published to longitudinalPlan; inferred from model motion, not signal color."""
  off = 0
  red = 1
  green = 2


class ModelMotion(Enum):
  unknown = 0
  stopping = 1
  starting = 2


@dataclass(frozen=True)
class TrafficStopPlan:
  raw_stop_distance: float
  stop_distance: float
  signal_stop_active: bool


@dataclass(frozen=True)
class TrafficModelObservation:
  valid: bool
  initial_speed_ms: float
  terminal_speed_ms: float
  filtered_terminal_speed_ms: float
  terminal_distance: float
  lateral_offset: float
  stop_evidence: bool
  go_evidence: bool


class _StreamingMovingAverage:
  def __init__(self, window_size: int):
    if window_size <= 0:
      raise ValueError("window_size must be positive")

    self._values: deque[float] = deque(maxlen=window_size)
    self._sum = 0.0

  def reset(self) -> None:
    self._values.clear()
    self._sum = 0.0

  def process(self, value: float) -> float:
    value = float(value)
    if len(self._values) == self._values.maxlen:
      self._sum -= self._values[0]
    self._values.append(value)
    self._sum += value
    return self._sum / len(self._values)


class TrafficMotionDetector:
  """Convert model trajectory endpoints into time-qualified stop/go evidence."""

  def __init__(self, dt: float):
    self.dt = float(dt)
    self._terminal_speed_filter = _StreamingMovingAverage(MOTION.terminal_speed_filter_window)
    self.motion = ModelMotion.unknown
    self.stop_evidence_time = 0.0
    self.go_evidence_time = 0.0

  def reset(self) -> None:
    self._terminal_speed_filter.reset()
    self.motion = ModelMotion.unknown
    self.stop_evidence_time = 0.0
    self.go_evidence_time = 0.0

  @staticmethod
  def _invalid_observation() -> TrafficModelObservation:
    return TrafficModelObservation(False, np.nan, np.nan, np.nan, np.nan, np.nan, False, False)

  def update(self, velocity_ms, v_ego_kph: float, model_x: float, y, lead_distance: float) -> TrafficModelObservation:
    try:
      if len(velocity_ms) == 0 or len(y) == 0:
        return self._invalid_observation()
      initial_speed_ms = float(velocity_ms[0])
      terminal_speed_ms = float(velocity_ms[-1])
      terminal_distance = float(model_x)
      lateral_offset = float(y[-1])
      lead_distance = float(lead_distance)
    except (IndexError, TypeError, ValueError):
      return self._invalid_observation()

    if not all(np.isfinite(value) for value in
               (initial_speed_ms, terminal_speed_ms, terminal_distance, lateral_offset, lead_distance)):
      return self._invalid_observation()

    filtered_terminal_speed_ms = self._terminal_speed_filter.process(terminal_speed_ms)
    is_stopped = v_ego_kph < MOTION.standstill_speed_kph
    stop_before_lead = terminal_distance < lead_distance - MOTION.lead_margin_m

    stop_evidence = False
    if is_stopped:
      stop_evidence = (stop_before_lead and
                       terminal_distance < MOTION.standstill_stop_distance_m and
                       filtered_terminal_speed_ms < MOTION.standstill_terminal_speed_ms)
    elif v_ego_kph < MOTION.max_stop_detection_speed_kph:
      stop_distance_threshold = np.interp(
        initial_speed_ms,
        MOTION.stop_distance_speed_bp_ms,
        MOTION.stop_distance_thresholds_m,
      )
      stop_evidence = (stop_before_lead and
                       terminal_distance < stop_distance_threshold and
                       (filtered_terminal_speed_ms < MOTION.stop_terminal_speed_ms or
                        filtered_terminal_speed_ms < initial_speed_ms * MOTION.stop_speed_ratio) and
                       abs(lateral_offset) < MOTION.max_lateral_offset_m)

    if is_stopped:
      go_speed_evidence = filtered_terminal_speed_ms > MOTION.go_terminal_speed_ms
    else:
      go_speed_evidence = (filtered_terminal_speed_ms > MOTION.go_terminal_speed_ms or
                           filtered_terminal_speed_ms > initial_speed_ms + MOTION.go_speed_increase_ms)
    go_evidence = (not stop_evidence and
                   terminal_distance >= MOTION.go_distance_m and
                   go_speed_evidence)

    observation = TrafficModelObservation(
      True,
      initial_speed_ms,
      terminal_speed_ms,
      filtered_terminal_speed_ms,
      terminal_distance,
      lateral_offset,
      bool(stop_evidence),
      go_evidence,
    )
    self._update_motion(observation)
    return observation

  def _update_motion(self, observation: TrafficModelObservation) -> None:
    if not observation.valid:
      return

    self.stop_evidence_time = self._update_evidence_time(
      self.stop_evidence_time,
      observation.stop_evidence,
      MOTION.stop_confirm_s,
    )
    self.go_evidence_time = self._update_evidence_time(
      self.go_evidence_time,
      observation.go_evidence,
      MOTION.go_confirm_s,
    )

    if self.stop_evidence_time >= MOTION.stop_confirm_s:
      self.motion = ModelMotion.stopping
    elif self.go_evidence_time >= MOTION.go_confirm_s:
      self.motion = ModelMotion.starting
    elif self.stop_evidence_time == 0.0 and self.go_evidence_time == 0.0:
      self.motion = ModelMotion.unknown

  def _update_evidence_time(self, current: float, active: bool, maximum: float) -> float:
    if active:
      return min(maximum, current + self.dt)
    return max(0.0, current - self.dt * MOTION.evidence_decay_rate)


class TrafficStopDistanceTracker:
  """Hold transient near stop-line estimates while accounting for ego motion."""

  def __init__(self, sample_count: int = STOP_DISTANCE.sample_count):
    self._sample_count = max(1, int(sample_count))
    self._world_candidates = deque(maxlen=self._sample_count)
    self._distance_traveled = 0.0

  def reset(self) -> None:
    self._world_candidates.clear()
    self._distance_traveled = 0.0

  def update(self, model_distance: float, ego_distance: float) -> float:
    ego_distance = float(ego_distance)
    if np.isfinite(ego_distance):
      self._distance_traveled += max(0.0, ego_distance)

    model_distance = float(model_distance)
    if np.isfinite(model_distance):
      # Convert every candidate to the same fixed world coordinate. The largest
      # recent candidate rejects a one-frame closer estimate, while a persistent
      # closer line is accepted as soon as the older samples leave the window.
      self._world_candidates.append(self._distance_traveled + max(0.0, model_distance))

    if not self._world_candidates:
      return 0.0
    return max(0.0, max(self._world_candidates) - self._distance_traveled)


def is_traffic_stop_entry_allowed(steering_angle_deg: float) -> bool:
  """Allow steering angle to suppress only entry into a new signal stop."""
  return abs(float(steering_angle_deg)) < STOP_CONTROL.max_entry_steering_angle_deg


def get_traffic_stop_reference_speed(v_ego_kph: float, previous_reference_kph: float | None) -> float:
  """Latch the highest speed seen during a signal stop so its distance advance does not relax."""
  return max(0.0, float(v_ego_kph), float(previous_reference_kph or 0.0))


def get_virtual_traffic_stop_distance(model_distance: float, v_ego_kph: float) -> float:
  """Return the model stop distance with a bounded, near-line-fading advance."""
  model_distance = max(0.0, float(model_distance))
  v_ego_kph = max(0.0, float(v_ego_kph))

  # Advance the virtual line at speed, then fade the correction near the line so
  # the final stopping position remains model-based.
  distance_ratio = float(np.interp(
    v_ego_kph,
    STOP_DISTANCE.advance_speed_bp_kph,
    STOP_DISTANCE.advance_distance_ratios,
  ))
  applied_ratio = float(np.interp(
    model_distance,
    STOP_DISTANCE.fade_distance_bp_m,
    (1.0, distance_ratio),
  ))
  return max(0.0, model_distance * applied_ratio)


def get_traffic_stop_obstacle_distance(stop_distance: float, mpc_stop_distance: float) -> float:
  """Convert an ego stop target to an MPC obstacle while retaining a small stop-line buffer."""
  obstacle_offset = max(0.0, float(mpc_stop_distance) - STOP_DISTANCE.line_buffer_m)
  return max(0.0, float(stop_distance) + obstacle_offset)


def get_traffic_stop_accel_floor(v_ego: float, raw_stop_distance: float, stop_distance: float) -> float:
  """Hold comfortable signal braking until the remaining distance becomes safety-critical."""
  values = (v_ego, raw_stop_distance, stop_distance)
  if not all(np.isfinite(value) for value in values):
    return -BRAKING.max_decel_mps2

  v_ego = max(0.0, float(v_ego))
  available_distance = (
    float(raw_stop_distance)
    - max(0.0, float(stop_distance))
    - v_ego * BRAKING.response_time_s
    - BRAKING.distance_uncertainty_m
  )
  if available_distance <= 0.0:
    return -BRAKING.max_decel_mps2

  buffered_required_decel = v_ego ** 2 / (2.0 * available_distance) + BRAKING.decel_safety_buffer_mps2
  # position.x[-1] is a predicted trajectory endpoint, not a measured stop-line
  # distance. Do not increase braking continuously as that prediction contracts.
  # Keep the comfort floor through the normal margin range, then blend quickly
  # to the full safety limit only when the required decel is genuinely high.
  allowed_decel = np.interp(
    buffered_required_decel,
    BRAKING.urgency_bp_mps2,
    (BRAKING.soft_decel_mps2, BRAKING.max_decel_mps2),
  )
  return -float(allowed_decel)


def should_limit_traffic_stop_accel(signal_stop_active: bool, mpc_source: str) -> bool:
  """Limit signal braking unless a real lead obstacle is the active MPC source."""
  return bool(signal_stop_active) and mpc_source in BRAKING.mpc_sources


class TrafficStopController:
  """Detect traffic-signal stops and produce the virtual MPC stop obstacle."""

  traffic_state: TrafficState
  x_state: XState
  x_stop: float
  signal_stop_latched: bool
  signal_stop_hold: bool
  stopped_hold_time: float
  stop_entry_suppression_time: float
  adjusted_stop_distance: float
  reference_speed_kph: float | None
  moving_release_confirmation_time: float
  _last_debug_log_time: float

  def __init__(self, dt: float):
    self.dt = float(dt)
    self.distance_tracker = TrafficStopDistanceTracker()
    self.motion_detector = TrafficMotionDetector(self.dt)
    self.reset()

  def reset(self) -> None:
    self.distance_tracker.reset()
    self.motion_detector.reset()
    self.traffic_state = TrafficState.off
    self.x_state = XState.cruise
    self.x_stop = 0.0
    self.signal_stop_latched = False
    self.signal_stop_hold = False
    self.stopped_hold_time = 0.0
    self.stop_entry_suppression_time = 0.0
    self.adjusted_stop_distance = 0.0
    self.reference_speed_kph = None
    self.moving_release_confirmation_time = 0.0
    self._last_debug_log_time = 0.0

  def _is_signal_release_confirmed(self, observation: TrafficModelObservation,
                                   v_ego_kph: float, left_blinker: bool) -> bool:
    release_evidence = (
      self.signal_stop_latched and
      observation.valid and
      observation.go_evidence and
      self.motion_detector.motion == ModelMotion.starting and
      not left_blinker
    )
    if not release_evidence:
      self.moving_release_confirmation_time = 0.0
      return False

    if v_ego_kph < STOP_CONTROL.moving_release_min_speed_kph:
      self.moving_release_confirmation_time = 0.0
      return True

    self.moving_release_confirmation_time = min(
      STOP_CONTROL.moving_release_confirm_s,
      self.moving_release_confirmation_time + self.dt,
    )
    return self.moving_release_confirmation_time >= STOP_CONTROL.moving_release_confirm_s

  def _update_signal_stop_latch(self, observation: TrafficModelObservation, v_ego_kph: float,
                                gas_pressed: bool, left_blinker: bool, entry_allowed: bool) -> None:
    release_confirmed = self._is_signal_release_confirmed(observation, v_ego_kph, left_blinker)
    if gas_pressed:
      self.signal_stop_latched = False
      self.moving_release_confirmation_time = 0.0
      self.stop_entry_suppression_time = STOP_CONTROL.entry_suppression_s
    elif (observation.valid and
          self.motion_detector.motion == ModelMotion.stopping and
          self.stop_entry_suppression_time == 0.0 and
          (self.signal_stop_latched or (entry_allowed and observation.stop_evidence))):
      # Motion retains its previous classification while evidence decays. When
      # an entry guard clears, that retained state alone must not start a stop.
      self.signal_stop_latched = True
    elif (observation.valid and
          self.signal_stop_latched and
          release_confirmed):
      self.signal_stop_latched = False
      self.moving_release_confirmation_time = 0.0

  def _update_traffic_state(self, observation: TrafficModelObservation) -> None:
    if self.signal_stop_latched:
      self.traffic_state = TrafficState.red
    elif not observation.valid:
      self.traffic_state = TrafficState.off
    elif self.motion_detector.motion == ModelMotion.stopping:
      self.traffic_state = TrafficState.red
    elif self.motion_detector.motion == ModelMotion.starting:
      self.traffic_state = TrafficState.green
    else:
      self.traffic_state = TrafficState.off

  def _update_x_state(self, lead_present: bool, lead_distance: float,
                      v_ego: float, v_ego_kph: float, gas_pressed: bool) -> float:
    filtered_stop_distance = self.x_stop
    lead_near_stop = (lead_present and
                      lead_distance - filtered_stop_distance < STOP_CONTROL.lead_near_stop_margin_m)

    if self.x_state == XState.e2eStopped:
      self.stopped_hold_time = max(0.0, self.stopped_hold_time - self.dt)
      if gas_pressed:
        self.x_state = XState.e2ePrepare
      elif lead_near_stop:
        self.x_state = XState.lead
      elif self.stopped_hold_time == 0.0 and not self.signal_stop_latched:
        self.x_state = XState.e2ePrepare

    elif self.x_state == XState.e2eStop:
      self.stopped_hold_time = 0.0
      if gas_pressed:
        self.x_state = XState.e2eCruise
      elif lead_near_stop:
        self.x_state = XState.lead
      elif not self.signal_stop_latched:
        self.x_state = XState.e2eCruise
      else:
        reference_speed_kph = get_traffic_stop_reference_speed(v_ego_kph, self.reference_speed_kph)
        self.reference_speed_kph = reference_speed_kph
        stop_distance = get_virtual_traffic_stop_distance(self.x_stop, reference_speed_kph)
        if stop_distance > STOP_CONTROL.adjusted_stop_distance_min_m:
          self.adjusted_stop_distance = stop_distance
        filtered_stop_distance = 0.0
        if v_ego < STOP_CONTROL.stopped_speed_ms:
          self.stopped_hold_time = STOP_CONTROL.stopped_hold_s
          self.x_state = XState.e2eStopped

    elif self.x_state == XState.e2ePrepare:
      if lead_present:
        self.x_state = XState.lead
      elif v_ego_kph < STOP_CONTROL.state_transition_speed_kph and self.signal_stop_latched:
        self.x_state = XState.e2eStop
        self.adjusted_stop_distance = STOP_CONTROL.initial_prepare_stop_distance_m
      elif v_ego_kph > STOP_CONTROL.state_transition_speed_kph:
        self.x_state = XState.e2eCruise

    else:  # XState.lead, XState.cruise, XState.e2eCruise
      if lead_present:
        self.x_state = XState.lead
      elif self.signal_stop_latched:
        self.x_state = XState.e2eStop
        if self.reference_speed_kph is None:
          self.reference_speed_kph = get_traffic_stop_reference_speed(v_ego_kph, None)
          self.adjusted_stop_distance = get_virtual_traffic_stop_distance(self.x_stop, self.reference_speed_kph)
        else:
          # A lead handoff is still the same signal approach. Keep the target
          # already advanced by ego motion, including an exhausted near line.
          self.reference_speed_kph = get_traffic_stop_reference_speed(v_ego_kph, self.reference_speed_kph)
      else:
        self.x_state = XState.e2eCruise

    return filtered_stop_distance

  def _update_stop_plan(self, raw_stop_distance: float, filtered_stop_distance: float,
                        ego_distance: float,
                        v_ego: float, comfort_brake: float) -> TrafficStopPlan:
    self.adjusted_stop_distance = max(0.0, self.adjusted_stop_distance - ego_distance)
    signal_stop_active = self.signal_stop_latched
    if not signal_stop_active:
      self.signal_stop_hold = False
      filtered_stop_distance = STOP_DISTANCE.inactive_distance_m
      self.adjusted_stop_distance = 0.0
      self.reference_speed_kph = None
    else:
      if self.reference_speed_kph is not None or self.adjusted_stop_distance > 0.0:
        filtered_stop_distance = 0.0
      stopped_in_line_buffer = (self.x_state == XState.lead and v_ego < STOP_CONTROL.stopped_speed_ms and
                                filtered_stop_distance + self.adjusted_stop_distance <= STOP_DISTANCE.line_buffer_m)
      if self.x_state == XState.e2eStopped or stopped_in_line_buffer:
        self.signal_stop_hold = True
      if self.signal_stop_hold:
        # Keep the completed stop through lead handoffs until release is confirmed.
        filtered_stop_distance = 0.0
        self.adjusted_stop_distance = 0.0

    stop_distance = filtered_stop_distance + self.adjusted_stop_distance
    stop_distance = max(stop_distance, v_ego ** 2 / (2.0 * float(comfort_brake)))
    return TrafficStopPlan(raw_stop_distance, stop_distance, signal_stop_active)

  def update(self, car_state, model, radar_state, comfort_brake: float) -> TrafficStopPlan:
    previous_state = (self.traffic_state, self.x_state, self.signal_stop_latched, self.motion_detector.motion)
    v_ego = max(0.0, float(car_state.vEgo))
    v_ego_kph = UnitConverter.ms_to_kph(v_ego)
    ego_distance = v_ego * self.dt

    self.x_stop = self.distance_tracker.update(self._get_model_stop_distance(model), ego_distance)
    raw_stop_distance = self.x_stop

    lead_present = bool(radar_state.leadOne.present)
    lead_distance = float(radar_state.leadOne.dRel) if lead_present else STOP_DISTANCE.inactive_distance_m
    if not np.isfinite(lead_distance):
      lead_present = False
      lead_distance = STOP_DISTANCE.inactive_distance_m

    observation = self._update_motion_detector(model, v_ego_kph, lead_distance)
    self.stop_entry_suppression_time = max(0.0, self.stop_entry_suppression_time - self.dt)

    gas_pressed = bool(car_state.gasPressed)
    self._update_signal_stop_latch(
      observation,
      v_ego_kph,
      gas_pressed,
      bool(car_state.leftBlinker),
      is_traffic_stop_entry_allowed(car_state.steeringAngleDeg),
    )
    self._update_traffic_state(observation)
    filtered_stop_distance = self._update_x_state(
      lead_present,
      lead_distance,
      v_ego,
      v_ego_kph,
      gas_pressed,
    )
    plan = self._update_stop_plan(
      raw_stop_distance,
      filtered_stop_distance,
      ego_distance,
      v_ego,
      comfort_brake,
    )
    self._log_debug(
      model,
      car_state,
      observation,
      lead_present,
      lead_distance,
      plan,
      previous_state != (self.traffic_state, self.x_state, self.signal_stop_latched, self.motion_detector.motion),
    )
    return plan

  @staticmethod
  def _get_model_stop_distance(model) -> float:
    try:
      return float(model.position.x[STOP_DISTANCE.model_position_index])
    except (AttributeError, IndexError, TypeError, ValueError):
      return np.nan

  def _update_motion_detector(self, model, v_ego_kph: float, lead_distance: float) -> TrafficModelObservation:
    try:
      position_x = model.position.x
      return self.motion_detector.update(
        model.velocity.x,
        v_ego_kph,
        position_x[-1] if len(position_x) else np.nan,
        model.position.y,
        lead_distance,
      )
    except (AttributeError, IndexError, TypeError, ValueError):
      return self.motion_detector.update([], v_ego_kph, np.nan, [], lead_distance)

  def _log_debug(self, model, car_state, observation: TrafficModelObservation,
                 lead_present: bool, lead_distance: float, plan: TrafficStopPlan,
                 state_changed: bool) -> None:
    now = time.monotonic()
    should_sample = (plan.signal_stop_active or
                     self.motion_detector.stop_evidence_time > 0.0 or
                     self.motion_detector.go_evidence_time > 0.0 or
                     not observation.valid)
    if not state_changed and (not should_sample or now - self._last_debug_log_time < DEBUG.interval_s):
      return

    self._last_debug_log_time = now
    event = "transition" if state_changed else ("invalid" if not observation.valid else "sample")
    log_format = " ".join((
      "event=%s big=%d valid=%d motion=%s traffic=%s x_state=%s latch=%d signal_active=%d hold=%d",
      "v_ego=%.2f initial_v=%.2f terminal_v=%.2f filtered_v=%.2f terminal_x=%.2f lateral_y=%.2f",
      "stop_ev=%d go_ev=%d stop_ev_s=%.2f go_ev_s=%.2f raw_stop=%.2f stop=%.2f adjusted=%.2f",
      "lead=%d lead_d=%.2f gas=%d left_blinker=%d suppress_s=%.2f release_s=%.2f",
      "cruise_enabled=%d brake=%d",
    ))
    traffic_log.debug(
      log_format,
      event,
      int(bool(getattr(model, "big", False))),
      int(observation.valid),
      self.motion_detector.motion.name,
      self.traffic_state.name,
      self.x_state.name,
      int(self.signal_stop_latched),
      int(plan.signal_stop_active),
      int(self.signal_stop_hold),
      max(0.0, float(car_state.vEgo)),
      observation.initial_speed_ms,
      observation.terminal_speed_ms,
      observation.filtered_terminal_speed_ms,
      observation.terminal_distance,
      observation.lateral_offset,
      int(observation.stop_evidence),
      int(observation.go_evidence),
      self.motion_detector.stop_evidence_time,
      self.motion_detector.go_evidence_time,
      plan.raw_stop_distance,
      plan.stop_distance,
      self.adjusted_stop_distance,
      int(lead_present),
      lead_distance,
      int(bool(car_state.gasPressed)),
      int(bool(car_state.leftBlinker)),
      self.stop_entry_suppression_time,
      self.moving_release_confirmation_time,
      int(bool(getattr(getattr(car_state, "cruiseState", None), "enabled", False))),
      int(bool(getattr(car_state, "brakePressed", False))),
    )

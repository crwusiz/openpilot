import math
import logging
import time
from dataclasses import dataclass
import numpy as np
from contextlib import contextmanager

from opendbc.car import structs
from openpilot.common.params import Params
from openpilot.common.constants import UnitConverter
from openpilot.common.logging_extra import queued_file_logging
from openpilot.selfdrive.car.cruise import V_CRUISE_MIN, V_CRUISE_MAX, V_CRUISE_UNSET, V_CRUISE_INITIAL,CRUISE_LONG_PRESS
from opendbc.car.hyundai.values import Buttons
from openpilot.selfdrive.addon.navi_controller import SpeedLimiter
from openpilot.selfdrive.addon.navi_helpers import camera_limit_active


ButtonType = structs.CarState.ButtonEvent.Type
GearShifter = structs.CarState.GearShifter


@dataclass(frozen=True, slots=True)
class DebugConfig:
  log_path: str = "/data/log/cruise_debug.log"
  interval_s: float = 2.0


DEBUG = DebugConfig()


@dataclass(frozen=True, slots=True)
class SpeedLimitConfig:
  no_active: float = 255.
  stock_navi_unlimited: float = 253.0  # Hyundai DBC: 253 unlimited, 254 reserved, 255 invalid
  school_zone_kph: float = 30.0
  school_zone_max_kph: float = 50.0
  release_rise_rate_kph: float = 10.0
  abs_tol: float = 0.05


SPEED_LIMIT = SpeedLimitConfig()


@dataclass(frozen=True, slots=True)
class TimingConfig:
  control_dt_s: float = 0.01  # update_v_cruise runs at 100 Hz
  ignore_limit_ticks: int = 3000  # 30 seconds
  limit_change_ticks: int = 300  # 3 seconds
  available_ticks: int = 300  # 3 seconds


TIMING = TimingConfig()


@dataclass(frozen=True, slots=True)
class ButtonConfig:
  spam_ticks: int = 20
  double_press_ticks: int = 40
  speed_step_clu: float = 1.
  long_step_metric: float = 10.
  long_step_imperial: float = 5.
  adjust_tolerance_clu: float = 0.9


BUTTON = ButtonConfig()


@dataclass(frozen=True, slots=True)
class GasOverrideConfig:
  pressed_ticks: int = 100  # 1 second at 100 Hz
  sync_margin_clu: float = 3.


GAS_OVERRIDE = GasOverrideConfig()


@dataclass(frozen=True, slots=True)
class RoadLimitConfig:
  low_speed_kph: float = 10.0
  high_speed_kph: float = 100.0
  low_speed_ratio: float = 1.30
  high_speed_ratio: float = 1.10


ROAD_LIMIT = RoadLimitConfig()


@dataclass(frozen=True, slots=True)
class LeadDecelConfig:
  entry_relative_speed_ms: float = -1.0
  release_relative_speed_ms: float = -0.5
  entry_ttc_s: float = 22.0
  release_ttc_s: float = 25.0
  distance_buffer_m: float = 5.
  speed_gain: float = 1.2


LEAD_DECEL = LeadDecelConfig()


@dataclass(frozen=True, slots=True)
class CurveConfig:
  min_speed_clu: float = 30.0
  min_confidence: float = 0.01
  strong_reduction_ratio: float = 1.3
  strong_reduction_factor: float = 0.9
  limit_fall_rate_kph: float = 20.0


CURVE = CurveConfig()


@dataclass(frozen=True, slots=True)
class StockCurveConfig:
  model_window_m: float = 15.0
  min_model_ratio: float = 0.25
  control: bool = True
  mpp_control: bool = True
  speed_factor: float = 1.0
  control_end_s: float = 3.0
  min_speed_kph: float = 30.0
  decel_rate_mps2: float = 2.0


STOCK_CURVE = StockCurveConfig()


@dataclass(frozen=True, slots=True)
class SteerDecelConfig:
  start_angle_deg: float = 45.0
  activation_angle_deg: float = 60.0
  end_angle_deg: float = 120.0
  activation_delta_deg: float = 5.0
  min_speed_clu: float = 25.0


STEER_DECEL = SteerDecelConfig()


cruise_log = logging.getLogger("cruise_controller")
cruise_log.setLevel(logging.DEBUG)
cruise_log.propagate = False
cruise_log.addHandler(logging.NullHandler())


@contextmanager
def cruise_debug_logging():
  with queued_file_logging(cruise_log, DEBUG.log_path, mode="w"):
    cruise_log.info("=== Cruise Controller Session Started ===")
    yield


def _road_limit_target_speed(road_limit_speed: float, conv) -> float:
  low = conv.kph_to_clu(ROAD_LIMIT.low_speed_kph)
  high = conv.kph_to_clu(ROAD_LIMIT.high_speed_kph)
  if road_limit_speed <= low:
    ratio = ROAD_LIMIT.low_speed_ratio
  elif road_limit_speed >= high:
    ratio = ROAD_LIMIT.high_speed_ratio
  else:
    slope = (ROAD_LIMIT.high_speed_ratio - ROAD_LIMIT.low_speed_ratio) / (high - low)
    ratio = ROAD_LIMIT.low_speed_ratio + slope * (road_limit_speed - low)
  return road_limit_speed * ratio


def _get_stock_cruise_speed(speed_ms: float, conv) -> float:
  """Return stock SET status markers or convert the speed to cluster units."""
  if speed_ms == 0:
    return V_CRUISE_UNSET
  if speed_ms == -1:
    return -1
  return conv.ms_to_clu(speed_ms)


def _get_stock_road_limit(car_state):
  road_limit = float(car_state.naviLimitSpeed or 0.)
  return road_limit if 0 < road_limit < SPEED_LIMIT.stock_navi_unlimited else 0.


def _get_stock_button_limit(car_state, conv):
  navi_active = bool(getattr(car_state, 'naviActive', False))
  navi_section_active = bool(getattr(car_state, 'naviSectionActive', False))
  navi_speed_kph = float(getattr(car_state, 'naviSpeed', 0.) or 0.)
  navi_speed_clu = conv.kph_to_clu(navi_speed_kph) if 0 < navi_speed_kph < SPEED_LIMIT.no_active else 0.
  camera_active = bool(0 < car_state.speedLimit < SPEED_LIMIT.no_active and car_state.speedLimitDistance > 0)
  school_zone_active = bool(car_state.schoolZoneActive)

  enforcement_active = school_zone_active or camera_active or (
    navi_active and navi_section_active
  )
  if enforcement_active:
    enforcement_speed = navi_speed_clu or float(car_state.speedLimit or 0.)
    if 0 < enforcement_speed < SPEED_LIMIT.no_active:
      return enforcement_speed, True

  return _get_stock_road_limit(car_state), False


def _get_button_limit(speed_limiter, car_state):
  nda_active = bool(speed_limiter.get_active())
  if nda_active:
    navi_data = speed_limiter.naviData
    if navi_data is None:
      return 0., False

    section_limit = float(getattr(navi_data, 'sectionLimitSpeed', 0.) or 0.)
    section_left_dist = float(getattr(navi_data, 'sectionLeftDist', 0.) or 0.)
    if 0 < section_limit < SPEED_LIMIT.no_active and section_left_dist > 0:
      return section_limit, True

    camera_limit = float(getattr(navi_data, 'camLimitSpeed', 0.) or 0.)
    if 0 < camera_limit < SPEED_LIMIT.no_active and camera_limit_active(navi_data):
      return camera_limit, True

    road_limit = float(speed_limiter.get_road_limit_speed() or 0.)
    return (road_limit, False) if 0 < road_limit < SPEED_LIMIT.no_active else (0., False)

  return _get_stock_button_limit(car_state, speed_limiter.conv)


class CruiseButtonHandler:
  def __init__(self):
    self.btn_count = 0
    self.prev_btn = ButtonType.unknown
    self.btn_long_pressed = False
    self.last_btn = ButtonType.unknown
    self.double_pressed_timer = 0

  def update(self, btn_events):
    btn = ButtonType.unknown
    double_pressed = False

    if self.btn_count > 0:
      self.btn_count += 1

    if self.double_pressed_timer > 0:
      self.double_pressed_timer -= 1

    for b in btn_events:
      if b.pressed and self.btn_count == 0 and b.type in [
        ButtonType.accelCruise,
        ButtonType.decelCruise,
        ButtonType.gapAdjustCruise,
        ButtonType.cancel,
        # ButtonType.lfaButton
      ]:
        self.btn_count = 1
        self.prev_btn = b.type
      elif not b.pressed and self.btn_count > 0 and b.type == self.prev_btn:
        if not self.btn_long_pressed:
          btn = b.type

          if self.last_btn == btn and self.double_pressed_timer > 0:
            double_pressed = True
            self.last_btn = ButtonType.unknown
            self.double_pressed_timer = 0
          else:
            self.last_btn = btn
            self.double_pressed_timer = BUTTON.double_press_ticks

        self.btn_long_pressed = False
        self.btn_count = 0

    if self.btn_count > CRUISE_LONG_PRESS:
      self.btn_long_pressed = True
      btn = self.prev_btn
      self.btn_count %= CRUISE_LONG_PRESS
      self.last_btn = ButtonType.unknown

    return btn, self.btn_long_pressed, double_pressed


class CruiseController:
  def __init__(self, car_params, car_interface):
    self.CP = car_params
    self.CI = car_interface

    self.conv = UnitConverter()
    self.btn_handler = CruiseButtonHandler()
    min_set_speed_kph = V_CRUISE_MIN if CruiseStateManager.instance().cruise_state_control else V_CRUISE_INITIAL
    self.min_set_speed_clu = self.conv.kph_to_clu(min_set_speed_kph)
    self.max_set_speed_clu = self.conv.kph_to_clu(V_CRUISE_MAX)

    self.btn = Buttons.NONE
    self.override_speed_clu = 0.
    self.apply_limit_speed_clu = 0.
    self.applied_speed_clu = 0.
    self.requested_speed_clu: float = V_CRUISE_UNSET
    self.requested_speed_clu_last = 0.
    self.lead_decel_active = False
    self.prev_steering_angle = 0.
    self.prev_cruise_enabled = False
    self.cruise_just_enabled = False
    self.gas_override_active = False
    self.limit_speed_updated = False
    self.steer_decel_active = False
    self.steer_decel_entry_speed_ms: float | None = None
    self.v_cruise_kph = V_CRUISE_UNSET
    self.v_cruise_cluster_kph = V_CRUISE_UNSET

    self.gas_pressed_count = 0
    self.ignore_road_limit_temporarily = False
    self.ignore_limit_timer = 0

    self.prev_road_limit_speed = 0.
    self.pending_road_limit_speed = 0.
    self.limit_change_timer = 0
    self.prev_section_active = False
    self.prev_section_limit_speed = 0.
    self.pending_road_restore = False

    self._reset_curve_state()

    self.button_spam_wait_timer = 0
    self.button_spam_count = 0
    self.button_spam_start_speed_clu: int | None = None

    self._debug_last_time = 0.
    self._debug_last_state = None
    cruise_log.info(
      "INIT long=%d pcm=%d state_control=%d metric=%d min_set=%.1f max_set=%.1f",
      self.CP.openpilotLongitudinalControl, self.CP.pcmCruise,
      CruiseStateManager.instance().cruise_state_control, self.conv.is_metric,
      self.min_set_speed_clu, self.max_set_speed_clu,
    )

  def reset(self):
    self.btn = Buttons.NONE
    self.button_spam_wait_timer = 0
    self.button_spam_count = 0
    self.button_spam_start_speed_clu = None
    self.override_speed_clu = 0.
    self.apply_limit_speed_clu = 0.
    self.gas_pressed_count = 0
    self.ignore_road_limit_temporarily = False
    self.ignore_limit_timer = 0
    self._reset_curve_state()
    self.lead_decel_active = False
    self.steer_decel_active = False
    self.steer_decel_entry_speed_ms = None
    self.prev_steering_angle = 0.
    self.pending_road_limit_speed = 0.
    self.limit_change_timer = 0
    self.pending_road_restore = False
    self.cruise_just_enabled = False
    self.gas_override_active = False
    self.limit_speed_updated = False

  def _reset_curve_state(self):
    self._model_path_source = None
    self._model_path_data: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    self.prev_model_mono_time = 0
    self.prev_curve_requested_speed_clu: float | None = None
    self.cached_curve_speed_ms: float | None = None
    self.curve_estimates = None
    self.model_curve_geometry = None
    self.stock_curve_model_curvature = None
    self.stock_curve_rejected = False
    self.stock_curve_validation = "inactive"
    self.stock_curve_model_window = None

  def _finish_button_spam(self):
    self.btn = Buttons.NONE
    self.button_spam_count = 0
    self.button_spam_wait_timer = BUTTON.spam_ticks
    self.button_spam_start_speed_clu = None

  def _reset_section_state(self):
    self.prev_section_active = False
    self.prev_section_limit_speed = 0.
    self.pending_road_restore = False

  def _road_limit_target(self, road_limit_speed: float) -> float:
    return _road_limit_target_speed(road_limit_speed, self.conv)

  def _update_road_limit(self, road_limit_speed: float | None) -> bool:
    """Accept a changed road limit after it stays stable for the debounce period."""
    if road_limit_speed is None:
      self.pending_road_limit_speed = 0.
      self.limit_change_timer = 0
      return False

    if self.prev_road_limit_speed <= 0:
      self.prev_road_limit_speed = road_limit_speed
    elif road_limit_speed != self.prev_road_limit_speed and road_limit_speed == self.pending_road_limit_speed:
      self.limit_change_timer += 1
      if self.limit_change_timer <= TIMING.limit_change_ticks:
        return False
      self.prev_road_limit_speed = road_limit_speed
      self.pending_road_limit_speed = road_limit_speed
      self.limit_change_timer = 0
      return True

    self.pending_road_limit_speed = road_limit_speed
    self.limit_change_timer = 0
    return False

  @staticmethod
  def _same_limit_speed(first: float, second: float) -> bool:
    return math.isclose(float(first), float(second), rel_tol=0.0, abs_tol=SPEED_LIMIT.abs_tol)

  def _set_limit_speed(self, target_speed: float) -> bool:
    if not math.isfinite(target_speed) or target_speed <= 0:
      return False
    target_speed = float(min(max(target_speed, self.min_set_speed_clu), self.max_set_speed_clu))
    if self._same_limit_speed(self.requested_speed_clu, target_speed):
      return False

    self.requested_speed_clu = target_speed
    self.limit_speed_updated = True
    if CruiseStateManager.instance().cruise_state_control:
      CruiseStateManager.instance().speed_ms = self.conv.clu_to_ms(target_speed)
    return True

  @staticmethod
  def _debug_speed(value: float | None) -> str:
    if value == SPEED_LIMIT.no_active:
      return "-"
    return f"{value:.1f}" if value is not None else "-"

  def _update_applied_limit(self, target_speed_clu: float, *, immediate: bool,
                            curve_is_binding: bool, non_curve_limit_clu: float = SPEED_LIMIT.no_active) -> None:
    """Move the applied limit without allowing a noisy curve frame to step the target."""
    target_speed_clu = float(target_speed_clu)
    if immediate and not curve_is_binding:
      self.apply_limit_speed_clu = target_speed_clu
      return

    error = target_speed_clu - self.apply_limit_speed_clu
    if error > 0.0:
      max_step = self.conv.kph_to_clu(SPEED_LIMIT.release_rise_rate_kph) * TIMING.control_dt_s
      self.apply_limit_speed_clu += min(error, max_step)
    elif curve_is_binding:
      max_step = self.conv.kph_to_clu(CURVE.limit_fall_rate_kph) * TIMING.control_dt_s
      self.apply_limit_speed_clu += max(error, -max_step)
    elif error != 0.0:
      kp = np.interp(abs(error), [0, 2, 5, 10], [0.01, 0.05, 0.10, 0.20])
      self.apply_limit_speed_clu += error * kp

    if curve_is_binding:
      # Smoothing a lower curve target must never delay a camera, lead, road,
      # steering or driver-requested limit that also applies this cycle.
      self.apply_limit_speed_clu = min(self.apply_limit_speed_clu, non_curve_limit_clu)

  def _debug_limit_state(self, *, car_state, cluster_speed_clu, requested_speed, nda_active,
                         section_active, section_limit_speed, section_left_dist,
                         camera_event_active, stock_navi_active,
                         stock_navi_section_active, stock_navi_speed_clu,
                         is_school_zone, is_limit_zone,
                         road_limit_speed_nda, road_limit_speed_stock, road_limit_speed,
                         road_limit_applies, road_limit_target_clu, lead,
                         speed_candidates, calculated_max_speed_clu, immediate_reasons,
                         model_curve_speed_clu, stock_navi_curve_speed_clu):
    candidate_names = ("ROAD", "CAMERA", "LEAD", "CURVE", "STEER")
    valid_candidates = [
      (name, max(speed, self.min_set_speed_clu)) for name, speed in zip(candidate_names, speed_candidates, strict=True)
      if 0 < speed < SPEED_LIMIT.no_active
    ]
    if valid_candidates:
      limit_source, limit_speed = min(valid_candidates, key=lambda item: item[1])
      active_source = "REQUESTED" if requested_speed < limit_speed else limit_source
    else:
      active_source = "NONE"

    event_state = (
      bool(nda_active), bool(section_active), round(float(section_limit_speed), 1),
      bool(camera_event_active), bool(stock_navi_active),
      bool(stock_navi_section_active), round(float(stock_navi_speed_clu), 1),
      bool(is_school_zone), bool(is_limit_zone),
      round(float(road_limit_speed or 0.), 1), round(float(self.prev_road_limit_speed), 1),
      round(float(self.pending_road_limit_speed), 1), bool(road_limit_applies),
      bool(self.pending_road_restore), bool(self.ignore_road_limit_temporarily),
      active_source, tuple(immediate_reasons),
      bool(self.steer_decel_active),
      bool(getattr(self, 'stock_curve_rejected', False)),
      getattr(self, 'stock_curve_validation', 'inactive'),
    )
    now = time.monotonic()
    if event_state == self._debug_last_state and now - self._debug_last_time < DEBUG.interval_s:
      return

    self._debug_last_state = event_state
    self._debug_last_time = now
    path_speed, path_confidence, yaw_speed, yaw_confidence = (
      getattr(self, 'curve_estimates', None) or (SPEED_LIMIT.no_active, 0.0, SPEED_LIMIT.no_active, 0.0)
    )
    geometry = getattr(self, 'model_curve_geometry', None)
    model_curvature: float | None = getattr(self, 'stock_curve_model_curvature', None)
    model_window: tuple[float, float] | None = getattr(self, 'stock_curve_model_window', None)
    log_format = " ".join((
      "LIMIT source=%s ego=%.1f requested=%.1f calculated=%.1f applied=%.1f prev_output=%.1f",
      "candidates[road=%s camera=%s lead=%s curve=%s steer=%s]",
      "nav[nda=%d road_nda=%.1f road_stock=%.1f observed=%s accepted=%.1f target=%s pending=%.1f timer=%d/%d applies=%d restore=%d",
      "section=%d limit=%.1f left=%.0f camera=%d stock_event=%d stock_section=%d stock_speed=%.1f zone=%d school=%d]",
      "lead[present=%d dRel=%.1f vRel=%.1f] ignore=%d timer=%d/%d steer_angle=%.1f immediate=%s",
      "curve_detail[model=%s stock=%s steer_entry=%s]",
      "curve_estimates[path=%s path_conf=%.3f yaw=%s yaw_conf=%.3f tail_k=%s tail_x=%s]",
      "stock_curve[distance=%.1f reference=%.1f curvature=%.6f route=%d model_curvature=%s rejected=%d validation=%s model_start=%s model_end=%s]",
    ))
    cruise_log.debug(
      log_format,
      active_source, cluster_speed_clu, requested_speed, calculated_max_speed_clu,
      self.apply_limit_speed_clu, self.applied_speed_clu,
      *(self._debug_speed(speed) for speed in speed_candidates),
      nda_active, road_limit_speed_nda, road_limit_speed_stock, self._debug_speed(road_limit_speed),
      self.prev_road_limit_speed, self._debug_speed(road_limit_target_clu),
      self.pending_road_limit_speed, self.limit_change_timer,
      TIMING.limit_change_ticks, road_limit_applies, self.pending_road_restore,
      section_active, section_limit_speed, section_left_dist, camera_event_active,
      stock_navi_active, stock_navi_section_active, stock_navi_speed_clu,
      is_limit_zone, is_school_zone, lead.present, lead.dRel, lead.vRel,
      self.ignore_road_limit_temporarily, self.ignore_limit_timer, TIMING.ignore_limit_ticks,
      car_state.steeringAngleDeg, ",".join(immediate_reasons) or "smooth",
      self._debug_speed(model_curve_speed_clu), self._debug_speed(stock_navi_curve_speed_clu),
      self._debug_speed(self.conv.ms_to_clu(self.steer_decel_entry_speed_ms)
                        if self.steer_decel_entry_speed_ms is not None else None),
      self._debug_speed(self.conv.ms_to_clu(path_speed) if path_speed != SPEED_LIMIT.no_active else None), path_confidence,
      self._debug_speed(self.conv.ms_to_clu(yaw_speed) if yaw_speed != SPEED_LIMIT.no_active else None), yaw_confidence,
      f"{geometry[0]:.6f}" if geometry is not None else "-",
      f"{geometry[1]:.1f}" if geometry is not None else "-",
      float(getattr(car_state, 'naviCurveDistance', 0.0)), float(getattr(car_state, 'naviCurveSpeed', 0.0)),
      float(getattr(car_state, 'naviCurveCurvature', 0.0)), int(getattr(car_state, 'naviCurveRouteState', 3)),
      f"{model_curvature:.6f}" if model_curvature is not None else "-",
      bool(getattr(self, 'stock_curve_rejected', False)),
      getattr(self, 'stock_curve_validation', 'inactive'),
      f"{model_window[0]:.1f}" if model_window is not None else "-",
      f"{model_window[1]:.1f}" if model_window is not None else "-",
    )

  def _cal_limit_speed(self, car_state, sm, current_speed_ms: float, cluster_speed_clu: float, requested_speed_clu: float,
                       double_pressed: bool = False):
    speed_limiter = SpeedLimiter.instance()
    speed_limiter.recv()
    nda_active = bool(speed_limiter.get_active())
    stock_navi_active = bool(getattr(car_state, 'naviActive', False))
    stock_navi_section_active = bool(getattr(car_state, 'naviSectionActive', False))
    stock_navi_speed_kph = float(getattr(car_state, 'naviSpeed', 0.) or 0.)
    stock_navi_speed_clu = self.conv.kph_to_clu(stock_navi_speed_kph) if 0 < stock_navi_speed_kph < SPEED_LIMIT.no_active else 0.

    if nda_active:
      section_limit_speed, section_left_dist = speed_limiter.get_section_limit_speed()
      section_active = bool(0 < section_limit_speed < SPEED_LIMIT.no_active and section_left_dist > 0)
    else:
      section_limit_speed = stock_navi_speed_clu if stock_navi_section_active else 0.
      section_left_dist = 0.
      section_active = bool(stock_navi_active and stock_navi_section_active and section_limit_speed > 0)
    section_started_or_changed = section_active and (
      not self.prev_section_active or not self._same_limit_speed(section_limit_speed, self.prev_section_limit_speed)
    )
    section_ended = self.prev_section_active and not section_active
    nda_camera_active = bool(nda_active and speed_limiter.get_camera_limit_active())
    stock_camera_active = bool(
      not nda_active and 0 < car_state.speedLimit < SPEED_LIMIT.no_active and car_state.speedLimitDistance > 0
    )
    camera_event_active = nda_camera_active or stock_camera_active or section_active

    road_limit_speed_nda = speed_limiter.get_road_limit_speed()
    if not 0 < road_limit_speed_nda < SPEED_LIMIT.no_active:
      road_limit_speed_nda = 0.
    road_limit_speed_stock = _get_stock_road_limit(car_state)
    is_limit_zone = False
    lead = sm['radarState'].leadOne

    # 1. Camera limit speed. NDA and stock camera sources are mutually exclusive.
    camera_limit_speed_clu = SPEED_LIMIT.no_active
    if nda_active:
      camera_limit_speed, is_limit_zone = speed_limiter.get_max_speed(cluster_speed_clu)
      is_school_zone = speed_limiter.get_in_school_zone()
      camera_limit_speed_clu = section_limit_speed if section_active else camera_limit_speed
    else:
      is_school_zone = car_state.schoolZoneActive
      if section_active:
        camera_limit_speed_clu = section_limit_speed
      elif stock_camera_active:
        camera_limit_speed_clu, is_limit_zone = speed_limiter.get_camera_limit_speed_stock(car_state, cluster_speed_clu)

    # A camera event may be advertised before its deceleration target is available.
    # Keep the school-zone fallback in that gap, since the road limit is suspended.
    camera_target_active = 0 < camera_limit_speed_clu < SPEED_LIMIT.no_active
    if is_school_zone and (not camera_event_active or not camera_target_active):
      school_zone_max_limit = self.conv.kph_to_clu(SPEED_LIMIT.school_zone_max_kph)
      if nda_active and not camera_event_active and (school_zone_limit := speed_limiter.get_school_zone_limit_speed()) > 0:
        school_zone_max_limit = min(school_zone_max_limit, self.conv.kph_to_clu(school_zone_limit))
      if 0 < camera_limit_speed_clu < SPEED_LIMIT.no_active:
        camera_limit_speed_clu = min(camera_limit_speed_clu, school_zone_max_limit)
      elif road_limit_speed_nda > 0 and nda_active:
        camera_limit_speed_clu = min(road_limit_speed_nda, school_zone_max_limit)
      elif stock_navi_speed_clu > 0 and not nda_active:
        camera_limit_speed_clu = min(stock_navi_speed_clu, school_zone_max_limit)
      elif road_limit_speed_stock > 0 and not nda_active:
        camera_limit_speed_clu = min(road_limit_speed_stock, school_zone_max_limit)
      else:
        camera_limit_speed_clu = min(self.conv.kph_to_clu(SPEED_LIMIT.school_zone_kph), school_zone_max_limit)

    # 2. Track the observed road limit even while camera/section/protection-zone
    # targets own the applied speed. This prevents a stale road limit when an
    # enforcement zone ends.
    camera_target_active = 0 < camera_limit_speed_clu < SPEED_LIMIT.no_active
    road_limit_speed = None
    road_limit_applies = False
    if nda_active and road_limit_speed_nda > 0:
      road_limit_speed = road_limit_speed_nda
      road_limit_applies = not camera_target_active and not is_school_zone
    elif not nda_active and road_limit_speed_stock > 0:
      road_limit_speed = road_limit_speed_stock
      road_limit_applies = not camera_target_active and not is_school_zone

    road_limit_changed = self._update_road_limit(road_limit_speed)

    road_limit_ready = road_limit_speed is not None and road_limit_speed == self.prev_road_limit_speed
    road_limit_target_clu = self._road_limit_target(self.prev_road_limit_speed) \
      if road_limit_ready and self.prev_road_limit_speed > 0 else SPEED_LIMIT.no_active

    if section_started_or_changed:
      self._set_limit_speed(section_limit_speed)
      requested_speed_clu = self.requested_speed_clu
      self.pending_road_restore = False
    elif section_ended:
      self.pending_road_restore = True

    self.prev_section_active = section_active
    self.prev_section_limit_speed = section_limit_speed if section_active else 0.

    # A confirmed road limit can be hidden temporarily by an active camera,
    # section, or school-zone target. Remember it so the road target is
    # restored once that restriction releases ownership of the requested SET.
    road_target_suspended = section_active or is_school_zone or camera_target_active
    if road_limit_ready and not road_limit_applies and road_target_suspended:
      self.pending_road_restore = True

    if road_limit_changed and road_limit_applies and not self.ignore_road_limit_temporarily:
      self._set_limit_speed(road_limit_target_clu)
      self.pending_road_restore = False
    elif road_limit_changed:
      self.pending_road_restore = True
    elif self.cruise_just_enabled and road_limit_applies and \
         road_limit_target_clu != SPEED_LIMIT.no_active and not self.ignore_road_limit_temporarily:
      # A confirmed NDA road limit may have been cached while cruise was off.
      # Apply it on the enable edge instead of waiting for another road-limit
      # change (and its 3 second debounce) before synchronizing SET.
      cruise_log.info(
        "NDA_ENABLE_SYNC road=%.1f target=%.1f ego=%.1f",
        road_limit_speed, road_limit_target_clu, cluster_speed_clu,
      )
      self._set_limit_speed(road_limit_target_clu)
      requested_speed_clu = self.requested_speed_clu
      self.pending_road_restore = False

    road_limit_speed_clu = road_limit_target_clu if road_limit_applies else SPEED_LIMIT.no_active
    restore_limit_speed_clu = section_limit_speed if section_active else road_limit_speed_clu

    if self.ignore_road_limit_temporarily:
      self.ignore_limit_timer += 1

      if is_school_zone or double_pressed:
        self.ignore_road_limit_temporarily = False
        self.ignore_limit_timer = 0
      elif self.ignore_limit_timer > TIMING.ignore_limit_ticks:
        self.ignore_road_limit_temporarily = False
        self.ignore_limit_timer = 0

        if restore_limit_speed_clu != SPEED_LIMIT.no_active and \
           not self._same_limit_speed(requested_speed_clu, restore_limit_speed_clu):
          self._set_limit_speed(restore_limit_speed_clu)
          self.pending_road_restore = False
        elif road_limit_ready and restore_limit_speed_clu == SPEED_LIMIT.no_active:
          self.pending_road_restore = True
      else:
        road_limit_speed_clu = SPEED_LIMIT.no_active

    if self.pending_road_restore and road_limit_applies and \
       road_limit_target_clu != SPEED_LIMIT.no_active and not self.ignore_road_limit_temporarily:
      if not self._same_limit_speed(requested_speed_clu, road_limit_target_clu):
        cruise_log.info(
          "ROAD_RESTORE road=%.1f target=%.1f requested=%.1f ego=%.1f",
          road_limit_speed, road_limit_target_clu, requested_speed_clu, cluster_speed_clu,
        )
        self._set_limit_speed(road_limit_target_clu)
      self.pending_road_restore = False

    if self.limit_speed_updated:
      requested_speed_clu = self.requested_speed_clu

    # 3. Lead limit speed
    lead_limit_speed_clu = self._cal_lead_speed(lead, cluster_speed_clu) if self.CP.openpilotLongitudinalControl else SPEED_LIMIT.no_active

    # 4. Curve limit speed
    model_curve_speed_clu = self._cal_curve_speed_adaptive(sm, current_speed_ms, requested_speed_clu)
    stock_navi_curve_speed_clu = self._cal_stock_navi_curve_speed(car_state, sm)
    curve_speeds = [speed for speed in (model_curve_speed_clu, stock_navi_curve_speed_clu)
                    if speed != SPEED_LIMIT.no_active]
    curve_limit_speed_clu = max(
      min(curve_speeds), CURVE.min_speed_clu, self.min_set_speed_clu,
    ) if curve_speeds else SPEED_LIMIT.no_active

    # 5. Steering angle based limit speed
    steer_limit_speed_clu = self._cal_steer_based_speed(current_speed_ms, car_state.steeringAngleDeg)

    speed_candidates = [
      road_limit_speed_clu,
      camera_limit_speed_clu,
      lead_limit_speed_clu,
      curve_limit_speed_clu,
      steer_limit_speed_clu
    ]

    immediate_conditions = (
      ("stock_long", not self.CP.openpilotLongitudinalControl),
      ("initial", self.apply_limit_speed_clu <= 0),
      ("limit_zone", is_limit_zone),
      ("section_change", section_started_or_changed),
      ("cruise_enable", self.cruise_just_enabled),
      ("double_press", double_pressed),
    )
    immediate_reasons = [name for name, active in immediate_conditions if active]

    # A limit below the SET minimum still requires deceleration to that minimum.
    non_curve_limits = (road_limit_speed_clu, camera_limit_speed_clu, lead_limit_speed_clu, steer_limit_speed_clu)
    non_curve_limit_clu = min([requested_speed_clu] + [
      max(speed, self.min_set_speed_clu) for speed in non_curve_limits if 0 < speed < SPEED_LIMIT.no_active
    ])
    has_curve_limit = 0 < curve_limit_speed_clu < SPEED_LIMIT.no_active
    calculated_max_speed_clu = min(non_curve_limit_clu, curve_limit_speed_clu) if has_curve_limit else non_curve_limit_clu
    smooth_curve_limit = (self.CP.openpilotLongitudinalControl and has_curve_limit and
                          curve_limit_speed_clu <= non_curve_limit_clu and curve_limit_speed_clu < requested_speed_clu)
    if smooth_curve_limit and self.apply_limit_speed_clu <= 0:
      # Start curve smoothing at the engagement speed, not zero or the raw
      # curve target. Other active limits still take effect immediately.
      self.apply_limit_speed_clu = min(cluster_speed_clu, non_curve_limit_clu)

    self._update_applied_limit(
      calculated_max_speed_clu,
      immediate=bool(immediate_reasons),
      curve_is_binding=smooth_curve_limit,
      non_curve_limit_clu=non_curve_limit_clu,
    )

    self._debug_limit_state(
      car_state=car_state, cluster_speed_clu=cluster_speed_clu, requested_speed=requested_speed_clu,
      nda_active=nda_active, section_active=section_active, section_limit_speed=section_limit_speed,
      section_left_dist=section_left_dist, camera_event_active=camera_event_active,
      stock_navi_active=stock_navi_active,
      stock_navi_section_active=stock_navi_section_active,
      stock_navi_speed_clu=stock_navi_speed_clu,
      is_school_zone=is_school_zone, is_limit_zone=is_limit_zone,
      road_limit_speed_nda=road_limit_speed_nda, road_limit_speed_stock=road_limit_speed_stock,
      road_limit_speed=road_limit_speed, road_limit_applies=road_limit_applies,
      road_limit_target_clu=road_limit_target_clu, lead=lead, speed_candidates=speed_candidates,
      calculated_max_speed_clu=calculated_max_speed_clu, immediate_reasons=immediate_reasons,
      model_curve_speed_clu=model_curve_speed_clu, stock_navi_curve_speed_clu=stock_navi_curve_speed_clu,
    )

  def _cal_lead_speed(self, lead, cluster_speed_clu: float):
    if not lead.present or not all(math.isfinite(value) for value in (lead.dRel, lead.vRel)) or lead.dRel <= 0:
      self.lead_decel_active = False
      return SPEED_LIMIT.no_active

    # Crossing the distance buffer while closing must not remove the limit.
    distance = max(lead.dRel - LEAD_DECEL.distance_buffer_m, 0.1)
    relative_speed = lead.vRel
    lead_decay_factor = LEAD_DECEL.release_ttc_s if self.lead_decel_active else LEAD_DECEL.entry_ttc_s
    min_relative_speed = LEAD_DECEL.release_relative_speed_ms if self.lead_decel_active else LEAD_DECEL.entry_relative_speed_ms

    # Separate entry/release thresholds prevent radar noise around -1 m/s or
    # the 22 s boundary from alternating between ego speed and unrestricted SET.
    self.lead_decel_active = (
      distance < -relative_speed * lead_decay_factor and
      relative_speed < min_relative_speed
    )

    if not self.lead_decel_active:
      return SPEED_LIMIT.no_active

    time_to_lead = distance / -relative_speed
    deceleration_ms = relative_speed / time_to_lead
    speed_delta_clu = self.conv.ms_to_clu(deceleration_ms) * LEAD_DECEL.speed_gain
    new_speed_clu = cluster_speed_clu + speed_delta_clu
    lead_limit_speed_clu = max(new_speed_clu, self.min_set_speed_clu)

    return lead_limit_speed_clu

  def _cal_stock_navi_curve_speed(self, car_state, sm):
    self.stock_curve_model_curvature = None
    self.stock_curve_rejected = False
    self.stock_curve_validation = "inactive"
    self.stock_curve_model_window = None

    distance = float(getattr(car_state, "naviCurveDistance", 0.0) or 0.0)
    reference_speed = float(getattr(car_state, "naviCurveSpeed", 0.0) or 0.0)
    curvature = float(getattr(car_state, "naviCurveCurvature", 0.0) or 0.0)
    route_active = bool(getattr(car_state, "naviCurveRouteActive", False))
    route_state = int(getattr(car_state, "naviCurveRouteState", 1 if route_active else 3))
    route_allowed = route_active or (STOCK_CURVE.mpp_control and route_state == 0)
    if (not all(math.isfinite(value) for value in (distance, reference_speed, curvature)) or
        not STOCK_CURVE.control or not route_allowed or distance <= 0.0 or
        reference_speed <= 0.0 or abs(curvature) < 1e-7):
      return SPEED_LIMIT.no_active

    self.stock_curve_model_curvature = self._get_stock_curve_model_curvature(sm, distance)
    if (self.stock_curve_model_curvature is not None and
        self.stock_curve_model_curvature < abs(curvature) * STOCK_CURVE.min_model_ratio):
      # A map spot on another branch or a passed ramp must not impose a tight
      # curve cap on a visibly straight path. Require coverage beyond the spot;
      # distant curves and unavailable model data keep navigation preview.
      self.stock_curve_rejected = True
      self.stock_curve_validation = "rejected_model"
      return SPEED_LIMIT.no_active

    target_speed = max(STOCK_CURVE.min_speed_kph, reference_speed * STOCK_CURVE.speed_factor)
    safe_speed = self.conv.kph_to_ms(target_speed)
    decel_distance = max(0.0, distance - safe_speed * STOCK_CURVE.control_end_s)
    preview_speed = self.conv.ms_to_kph(
      math.sqrt(safe_speed ** 2 + 2.0 * STOCK_CURVE.decel_rate_mps2 * decel_distance)
    )
    return self.conv.kph_to_clu(max(target_speed, min(250.0, preview_speed)))

  @staticmethod
  def _calculate_curvature(x_positions, y_positions):
    dy = np.gradient(y_positions, x_positions)
    d2y = np.gradient(dy, x_positions)
    return d2y / (1 + dy ** 2) ** 1.5

  def _get_model_path(self, model):
    # SubMaster keeps the same reader until it receives another model message.
    if model is self._model_path_source:
      return self._model_path_data

    position = model.position
    x_positions = np.fromiter(position.x, dtype=float)
    y_positions = np.fromiter(position.y, dtype=float)
    self._model_path_data = None
    if (len(x_positions) >= 10 and x_positions.shape == y_positions.shape and
        np.all(np.isfinite(x_positions)) and np.all(np.isfinite(y_positions)) and
        np.all(np.diff(x_positions) > 0.01)):
      self._model_path_data = x_positions, y_positions, np.abs(self._calculate_curvature(x_positions, y_positions))
    self._model_path_source = model
    return self._model_path_data

  def _get_stock_curve_model_curvature(self, sm, distance):
    if not sm.all_checks(['modelV2']):
      self.stock_curve_validation = "model_unavailable"
      return None
    path = self._get_model_path(sm['modelV2'])
    if path is None:
      self.stock_curve_validation = "path_invalid"
      return None
    x_positions, _, curvatures = path
    self.stock_curve_model_window = (float(x_positions[1]), float(x_positions[-2]))
    window_start = max(x_positions[1], distance - STOCK_CURVE.model_window_m)
    window_end = distance + STOCK_CURVE.model_window_m
    # Exclude gradient endpoints, but keep comparing the observable forward
    # window as the spot reaches ego. Testing the spot against the first
    # interior sample would restore a rejected map cap for its final frame.
    if x_positions[1] > window_end:
      self.stock_curve_validation = "spot_before_model"
      return None
    if x_positions[-2] < window_end:
      self.stock_curve_validation = "window_beyond_model"
      return None
    first = x_positions.searchsorted(window_start)
    end = x_positions.searchsorted(window_end, side='right')
    if end - first < 3:
      self.stock_curve_validation = "window_sparse"
      return None
    self.stock_curve_validation = "matched_model"
    return float(np.max(curvatures[first:end]))

  def _get_model_based_speed(self, model, current_speed_ms: float, min_curve_speed_ms: float,
                             requested_speed_ms: float):
    self.model_curve_geometry = None
    path = self._get_model_path(model)
    if path is None:
      return SPEED_LIMIT.no_active, 0.0
    x_positions, y_positions, curvatures = path
    curv_segment = curvatures[-10:]
    tail_peak_index = len(curvatures) - len(curv_segment) + int(np.argmax(curv_segment))
    self.model_curve_geometry = (float(curvatures[tail_peak_index]), float(x_positions[tail_peak_index]))
    curv_variance = np.var(curv_segment)
    trajectory_length = np.sum(np.sqrt(np.diff(x_positions) ** 2 + np.diff(y_positions) ** 2))
    confidence = min(1.0, trajectory_length / 100.0) * (1.0 / (1.0 + curv_variance * 1000))

    a_y_max = 2.975 - current_speed_ms * 0.0375
    current_curve_speed_ms = float(np.mean(np.sqrt(a_y_max / np.clip(curv_segment, 1e-4, None)))) * 0.85

    current_model_speed = float(max(current_curve_speed_ms, min_curve_speed_ms)) \
      if math.isfinite(current_curve_speed_ms) and current_curve_speed_ms < requested_speed_ms else SPEED_LIMIT.no_active

    lookahead_distance = current_speed_ms * 5.0
    lookahead_indices = (x_positions <= lookahead_distance) & (x_positions > current_speed_ms * 0.5)

    predictive_speed = SPEED_LIMIT.no_active

    if np.count_nonzero(lookahead_indices) > 5:
      x_ahead = x_positions[lookahead_indices]
      curv_ahead = curvatures[lookahead_indices]

      max_curv_idx = np.argmax(curv_ahead)
      max_future_curv = curv_ahead[max_curv_idx]
      curve_distance = x_ahead[max_curv_idx]

      if max_future_curv > 0.005:
        safe_speed_ms = np.sqrt(a_y_max / max_future_curv) * 0.9

        if safe_speed_ms < requested_speed_ms and curve_distance > 10:
          required_decel = (current_speed_ms ** 2 - safe_speed_ms ** 2) / (2 * curve_distance)
          max_comfortable_decel = 1.8

          if required_decel <= max_comfortable_decel:
            predictive_speed = safe_speed_ms
            confidence = min(1.0, confidence * 1.5)
          else:
            early_speed_ms = current_speed_ms - 3.0
            predictive_speed = max(early_speed_ms, safe_speed_ms)
            confidence = min(1.0, confidence * 1.2)

    if predictive_speed != SPEED_LIMIT.no_active:
      if current_model_speed != SPEED_LIMIT.no_active:
        model_based_speed = min(current_model_speed, predictive_speed)
      else:
        model_based_speed = predictive_speed
    else:
      model_based_speed = current_model_speed

    if model_based_speed != SPEED_LIMIT.no_active:
      model_based_speed = float(max(model_based_speed, min_curve_speed_ms))
      if model_based_speed >= requested_speed_ms:
        model_based_speed = SPEED_LIMIT.no_active

    return model_based_speed, confidence

  def _get_acc_based_speed(self, model, current_speed_ms: float, min_curve_speed_ms: float,
                           requested_speed_ms: float):
    orientation_rate = np.fromiter(model.orientationRate.z, dtype=float)
    velocity = np.fromiter(model.velocity.x, dtype=float)

    if (len(orientation_rate) == 0 or orientation_rate.shape != velocity.shape or
        not np.all(np.isfinite(orientation_rate)) or not np.all(np.isfinite(velocity))):
      return SPEED_LIMIT.no_active, 0.0

    predicted_lat_acc = float(np.max(np.abs(orientation_rate * velocity)))
    acc_based_curvature = predicted_lat_acc / max(current_speed_ms, 1.0) ** 2

    orientation_stability = 1.0 - min(1.0, orientation_rate.std() / (np.abs(orientation_rate).mean() + 1e-6))
    velocity_stability = 1.0 - min(1.0, velocity.std() / (velocity.mean() + 1e-6))

    speed_factor = 1.0 if current_speed_ms < self.conv.clu_to_ms(30.0) else 0.7
    confidence = (orientation_stability + velocity_stability) / 2.0 * speed_factor

    a_y_max = 2.975 - current_speed_ms * 0.0375
    acc_speed_ms = np.sqrt(a_y_max / max(acc_based_curvature, 1e-4)) * 0.85

    acc_based_speed = float(max(acc_speed_ms, min_curve_speed_ms)) \
      if math.isfinite(acc_speed_ms) else SPEED_LIMIT.no_active
    if acc_based_speed >= requested_speed_ms:
      acc_based_speed = SPEED_LIMIT.no_active

    return acc_based_speed, confidence

  def _cal_curve_speed_adaptive(self, sm, current_speed_ms: float, requested_speed_clu: float):
    if not sm.all_checks(['modelV2']):
      self._reset_curve_state()
      return SPEED_LIMIT.no_active

    model_mono_time = sm.logMonoTime['modelV2']

    if model_mono_time != self.prev_model_mono_time or requested_speed_clu != self.prev_curve_requested_speed_clu:
      model = sm['modelV2']
      min_curve_speed_ms = max(self.conv.clu_to_ms(CURVE.min_speed_clu), current_speed_ms * 0.5)
      # A curve still limits acceleration after ego slows below its safe speed.
      # Release the cap when the model permits SET, not merely current speed.
      requested_speed_ms = self.conv.clu_to_ms(requested_speed_clu)
      model_speed, model_confidence = self._get_model_based_speed(
        model, current_speed_ms, min_curve_speed_ms, requested_speed_ms,
      )
      acc_speed, acc_confidence = self._get_acc_based_speed(
        model, current_speed_ms, min_curve_speed_ms, requested_speed_ms,
      )
      self.curve_estimates = (model_speed, model_confidence, acc_speed, acc_confidence)

      base_model_weight = float(np.interp(
        current_speed_ms,
        [self.conv.clu_to_ms(30.0), self.conv.clu_to_ms(60.0), self.conv.clu_to_ms(100.0)],
        [0.3, 0.5, 0.7],
      ))
      estimates: list[tuple[float, float]] = []
      for speed, base_weight, confidence in (
        (model_speed, base_model_weight, model_confidence),
        (acc_speed, 1.0 - base_model_weight, acc_confidence),
      ):
        if speed == SPEED_LIMIT.no_active or not math.isfinite(speed):
          continue
        confidence = min(max(confidence, 0.0), 1.0) if math.isfinite(confidence) else 0.0
        # An ill-conditioned path tail can have almost zero confidence but
        # still predict a tight bend. Do not normalize that trace evidence
        # into a full curve limit when it is the only limiting estimate.
        if confidence < CURVE.min_confidence:
          continue
        estimates.append((float(speed), base_weight * confidence))

      if estimates:
        total_weight = sum(weight for _, weight in estimates)
        calculated_curve_speed_ms = (
          sum(speed * weight for speed, weight in estimates) / total_weight
          if total_weight > 1e-6 else min(speed for speed, _ in estimates)
        )

        speed_reduction_ratio = current_speed_ms / calculated_curve_speed_ms
        if speed_reduction_ratio > CURVE.strong_reduction_ratio:
          calculated_curve_speed_ms *= CURVE.strong_reduction_factor
        self.cached_curve_speed_ms = max(calculated_curve_speed_ms, min_curve_speed_ms)
      else:
        self.cached_curve_speed_ms = None

      self.prev_model_mono_time = model_mono_time
      self.prev_curve_requested_speed_clu = requested_speed_clu

    if self.cached_curve_speed_ms is None:
      return SPEED_LIMIT.no_active

    curve_speed_ms = min(self.cached_curve_speed_ms, self.conv.clu_to_ms(requested_speed_clu))
    return self.conv.ms_to_clu(curve_speed_ms)

  def _cal_steer_based_speed(self, current_speed_ms: float, steering_angle_deg: float):
    abs_steer_angle = abs(steering_angle_deg)

    if abs_steer_angle < STEER_DECEL.start_angle_deg:
      self.steer_decel_active = False
      self.steer_decel_entry_speed_ms = None
      self.prev_steering_angle = abs_steer_angle
      return SPEED_LIMIT.no_active

    angle_delta_deg = abs(abs_steer_angle - self.prev_steering_angle)
    self.prev_steering_angle = abs_steer_angle

    if not self.steer_decel_active:
      should_activate = (
        angle_delta_deg > STEER_DECEL.activation_delta_deg or
        abs_steer_angle > STEER_DECEL.activation_angle_deg
      )
      if not should_activate:
        return SPEED_LIMIT.no_active

      self.steer_decel_active = True
      self.steer_decel_entry_speed_ms = current_speed_ms

    entry_speed_ms = self.steer_decel_entry_speed_ms or current_speed_ms
    speed_multiplier = float(np.interp(
      abs_steer_angle,
      [STEER_DECEL.start_angle_deg, STEER_DECEL.end_angle_deg],
      [0.95, 0.75],
    ))
    target_speed_ms = entry_speed_ms * speed_multiplier
    min_allowed_speed_clu = max(STEER_DECEL.min_speed_clu, self.min_set_speed_clu)
    steer_based_speed_ms = max(target_speed_ms, self.conv.clu_to_ms(min_allowed_speed_clu))
    return self.conv.ms_to_clu(steer_based_speed_ms)

  def _override_speed(self, car_state, cluster_speed_clu: float, requested_speed_clu: float, cruise_btn_pressed: bool):
    syncing = car_state.gasPressed and not cruise_btn_pressed
    sync_margin = GAS_OVERRIDE.sync_margin_clu
    self.gas_override_active = False

    if not self.CP.openpilotLongitudinalControl:
      initial_speed_clu = self.conv.kph_to_clu(V_CRUISE_INITIAL)
      if syncing and cluster_speed_clu + sync_margin > requested_speed_clu:
        set_speed = float(np.clip(cluster_speed_clu + sync_margin, initial_speed_clu, self.max_set_speed_clu))
        requested_speed_clu = round(set_speed)

      self.override_speed_clu = requested_speed_clu
      if self.apply_limit_speed_clu > 0:
        self.override_speed_clu = np.clip(
          self.override_speed_clu, initial_speed_clu, max(initial_speed_clu, self.apply_limit_speed_clu),
        )

    elif car_state.cruiseState.enabled:
      if syncing:
        self.gas_pressed_count += 1
        if self.gas_pressed_count > GAS_OVERRIDE.pressed_ticks:
          previous_set_speed = self.requested_speed_clu
          self.ignore_road_limit_temporarily = True
          self.ignore_limit_timer = 0
          set_speed = float(np.clip(cluster_speed_clu + sync_margin, self.min_set_speed_clu, self.max_set_speed_clu))
          requested_speed_clu = float(np.clip(max(requested_speed_clu, set_speed), self.min_set_speed_clu, self.max_set_speed_clu))
          self.override_speed_clu = requested_speed_clu
          # Accelerator use may raise SET but must not lower it during a slow
          # restart. Keep the temporary control target near ego speed so pedal
          # release ramps back to SET through the normal limit-release filter.
          self.apply_limit_speed_clu = set_speed
          self.gas_override_active = True
          if self.steer_decel_active:
            # An accepted driver override replaces a stale low-speed entry
            # reference, without compounding reductions as the car slows.
            self.steer_decel_entry_speed_ms = max(
              self.steer_decel_entry_speed_ms or 0.0, self.conv.clu_to_ms(cluster_speed_clu),
            )
          if self.gas_pressed_count == GAS_OVERRIDE.pressed_ticks + 1:
            cruise_log.info(
              "GAS_OVERRIDE start ego=%.1f previous_set=%.1f new_set=%.1f override=%.1f ignore_timeout=%d",
              cluster_speed_clu, previous_set_speed, requested_speed_clu, set_speed, TIMING.ignore_limit_ticks,
            )

          if CruiseStateManager.instance().cruise_state_control:
            CruiseStateManager.instance().speed_ms = self.conv.clu_to_ms(requested_speed_clu)
      else:
        if self.gas_pressed_count > GAS_OVERRIDE.pressed_ticks:
          cruise_log.info(
            "GAS_OVERRIDE end ego=%.1f set=%.1f ignore=%d timer=%d/%d",
            cluster_speed_clu, self.requested_speed_clu,
            self.ignore_road_limit_temporarily, self.ignore_limit_timer, TIMING.ignore_limit_ticks,
          )
        self.gas_pressed_count = 0

    return requested_speed_clu

  def _get_button_to_adjust_speed(self, current_set_speed: float) -> int:
    if self.override_speed_clu < self.conv.kph_to_clu(V_CRUISE_INITIAL):
      return Buttons.NONE
    error = self.override_speed_clu - current_set_speed
    if abs(error) < BUTTON.adjust_tolerance_clu:
      return Buttons.NONE

    return Buttons.RES_ACCEL if error > 0 else Buttons.SET_DECEL

  def _initialize_v_cruise(self, car_state):
    initial_speed_clu = self.conv.kph_to_clu(V_CRUISE_INITIAL)

    if any(b.type in (ButtonType.accelCruise, ButtonType.resumeCruise) for b in car_state.buttonEvents) and \
       self.conv.kph_to_clu(V_CRUISE_MIN) <= self.requested_speed_clu_last <= self.max_set_speed_clu:
      self.requested_speed_clu = self.requested_speed_clu_last
    else:
      self.requested_speed_clu = int(round(np.clip(
        self.conv.ms_to_clu(car_state.vEgo), initial_speed_clu, self.max_set_speed_clu,
      )))

    return self.requested_speed_clu

  def update_v_cruise(self, car_state, sm, enabled: bool):
    min_cruise_speed_clu = self.conv.kph_to_clu(V_CRUISE_MIN)
    if min_cruise_speed_clu <= self.requested_speed_clu <= self.max_set_speed_clu:
      self.requested_speed_clu_last = self.requested_speed_clu
    requested_speed_clu = self.requested_speed_clu
    current_speed_ms = car_state.vEgo
    cluster_speed_clu = self.conv.ms_to_clu(car_state.vEgoCluster)

    btn, long_pressed, double_pressed = self.btn_handler.update(car_state.buttonEvents)
    cruise_state = car_state.cruiseState
    cruise_enabled = cruise_state.enabled

    if cruise_enabled:
      if not self.CP.openpilotLongitudinalControl or not self.CP.pcmCruise:
        requested_speed_clu = self._update_cruise_button(
          car_state, requested_speed_clu, btn, long_pressed, double_pressed, enabled,
        )
      else:
        requested_speed_clu = _get_stock_cruise_speed(cruise_state.speed, self.conv)
    else:
      requested_speed_clu = V_CRUISE_UNSET

    if self.prev_cruise_enabled != cruise_enabled:
      self.prev_cruise_enabled = cruise_enabled
      self.cruise_just_enabled = cruise_enabled
      cruise_log.info(
        "CRUISE enabled=%d available=%d stock_set=%.1f ego=%.1f gas=%d brake=%d",
        cruise_enabled, cruise_state.available,
        self.conv.ms_to_clu(cruise_state.speed), cluster_speed_clu, car_state.gasPressed, car_state.brakePressed,
      )
      if cruise_enabled:
        if not self.CP.pcmCruise:
          requested_speed_clu = self._initialize_v_cruise(car_state)
        else:
          requested_speed_clu = _get_stock_cruise_speed(cruise_state.speed, self.conv)

    self.requested_speed_clu = requested_speed_clu
    if cruise_enabled and 0 < requested_speed_clu < V_CRUISE_UNSET:
      requested_speed_clu = float(min(max(requested_speed_clu, min_cruise_speed_clu), self.max_set_speed_clu))
      self.requested_speed_clu = requested_speed_clu

      self.limit_speed_updated = False
      self._cal_limit_speed(car_state, sm, current_speed_ms, cluster_speed_clu, requested_speed_clu, double_pressed)

      if self.limit_speed_updated:
        requested_speed_clu = self.requested_speed_clu

      applied_max_speed_clu = max(self.apply_limit_speed_clu, min_cruise_speed_clu)
      self.applied_speed_clu = float(min(applied_max_speed_clu, max(requested_speed_clu, min_cruise_speed_clu)))
      requested_speed_clu_from_override = self._override_speed(
        car_state, cluster_speed_clu, self.requested_speed_clu, self.CI.CS.cruise_buttons[-1] != Buttons.NONE,
      )

      if requested_speed_clu_from_override != self.requested_speed_clu:
        self.requested_speed_clu = requested_speed_clu_from_override
      requested_speed_clu = requested_speed_clu_from_override

      if self.gas_override_active:
        self.applied_speed_clu = self.apply_limit_speed_clu
      elif CruiseStateManager.instance().cruise_state_control:
        self.applied_speed_clu = min(self.applied_speed_clu, max(self.requested_speed_clu, min_cruise_speed_clu))
    else:
      self.applied_speed_clu = cluster_speed_clu
      self.reset()
      self._reset_section_state()

    self.requested_speed_clu = requested_speed_clu
    self.v_cruise_kph = float(self.conv.clu_to_kph(self.applied_speed_clu))
    self.v_cruise_cluster_kph = float(
      self.requested_speed_clu
      if self.requested_speed_clu in (-1, V_CRUISE_UNSET)
      else self.conv.clu_to_kph(self.requested_speed_clu)
    )
    self.cruise_just_enabled = False
    car_state.ignoreLimitTimer = float(self.ignore_limit_timer)

  def _update_cruise_button(self, car_state, requested_speed_clu: float, btn, long_pressed, double_pressed, enabled) -> float:
    if btn == ButtonType.unknown:
      # The main limit update polls navigation every active control cycle.
      if not enabled:
        return requested_speed_clu
      return min(max(round(requested_speed_clu), self.conv.kph_to_clu(V_CRUISE_MIN)), self.max_set_speed_clu)

    previous_speed = requested_speed_clu
    speed_step = BUTTON.speed_step_clu
    long_speed_step = BUTTON.long_step_metric if self.conv.is_metric else BUTTON.long_step_imperial
    speed_limiter = SpeedLimiter.instance()
    speed_limiter.recv()
    nda_active = bool(speed_limiter.get_active())
    button_limit, enforcement_limit = _get_button_limit(speed_limiter, car_state)
    actual_limit = button_limit if enforcement_limit else (
      self.prev_road_limit_speed if button_limit > 0 and button_limit == self.prev_road_limit_speed else 0.
    )
    is_school_zone = speed_limiter.get_in_school_zone() if nda_active else car_state.schoolZoneActive

    if enabled:
      if btn != Buttons.NONE:
        if double_pressed and btn == ButtonType.accelCruise:
          if actual_limit > 0:
            if enforcement_limit or is_school_zone:
              requested_speed_clu = actual_limit
            else:
              requested_speed_clu = _road_limit_target_speed(actual_limit, self.conv)
        elif double_pressed and btn == ButtonType.decelCruise:
          if actual_limit > 0:
            requested_speed_clu = actual_limit
        elif not long_pressed:
          if btn == ButtonType.accelCruise:
            requested_speed_clu += speed_step
          elif btn == ButtonType.decelCruise:
            requested_speed_clu -= speed_step
        else:
          if btn == ButtonType.accelCruise:
            requested_speed_clu += long_speed_step - requested_speed_clu % long_speed_step
          elif btn == ButtonType.decelCruise:
            requested_speed_clu -= long_speed_step - (-requested_speed_clu) % long_speed_step

      requested_speed_clu = min(max(round(requested_speed_clu), self.conv.kph_to_clu(V_CRUISE_MIN)), self.max_set_speed_clu)

    cruise_log.info(
      "DRIVER_BUTTON type=%s long=%d double=%d enabled=%d set=%.1f->%.1f button_limit=%.1f enforcement=%d school=%d nda=%d",
      getattr(btn, 'name', str(btn)), long_pressed, double_pressed, enabled,
      previous_speed, requested_speed_clu, button_limit, enforcement_limit, is_school_zone, nda_active,
    )

    return requested_speed_clu

  def spam_message(self, car_state, can_sends):
    ascc_enabled = car_state.cruiseState.enabled and 1 < car_state.cruiseState.speed < V_CRUISE_UNSET and not car_state.brakePressed
    btn_pressed = self.CI.CS.cruise_buttons[-1] != Buttons.NONE

    if (self.CP.openpilotLongitudinalControl and CruiseStateManager.instance().cruise_state_control and
        car_state.cruiseState.enabled and not car_state.brakePressed):
      # CruiseStateManager publishes a software SET value, not a stock SCC
      # acknowledgement. It already received the requested speed directly.
      self._finish_button_spam()
      self.override_speed_clu = 0.
      return

    if not self.CP.openpilotLongitudinalControl:
      if not ascc_enabled or btn_pressed:
        self.reset()
        self.button_spam_wait_timer = BUTTON.spam_ticks * 2
        return
    elif btn_pressed:
      self._finish_button_spam()
      self.button_spam_wait_timer = BUTTON.spam_ticks * 2
      return

    if not ascc_enabled:
      if car_state.cruiseState.enabled and not car_state.brakePressed:
        # Non-PCM longitudinal control can have no stock SET value. Stop CAN
        # buttons without erasing the speed limiter's smoothing state.
        self._finish_button_spam()
      else:
        self.reset()
      self.override_speed_clu = 0.
      return

    if self.button_spam_wait_timer > 0:
      self.button_spam_wait_timer -= 1
    elif car_state.vEgo > 0.1:
      current_set_speed_clu = round(self.conv.ms_to_clu(car_state.cruiseState.speed))

      if self.button_spam_count > 0 and current_set_speed_clu != self.button_spam_start_speed_clu:
        cruise_log.debug(
          "BUTTON_SPAM_ACK type=%s speed=%d->%d sent=%d wait=%d",
          getattr(self.btn, 'name', self.btn), self.button_spam_start_speed_clu,
          current_set_speed_clu, self.button_spam_count, BUTTON.spam_ticks,
        )
        self._finish_button_spam()
        return

      if self.button_spam_count > 0 and self._get_button_to_adjust_speed(current_set_speed_clu) != self.btn:
        self._finish_button_spam()
        return

      if self.button_spam_count == 0:
        self.btn = self._get_button_to_adjust_speed(current_set_speed_clu)
        if self.btn != Buttons.NONE:
          self.button_spam_start_speed_clu = current_set_speed_clu
          cruise_log.debug(
            "BUTTON_SPAM type=%s current=%d target=%.1f max=%d wait=%d",
            getattr(self.btn, 'name', self.btn), current_set_speed_clu,
            self.override_speed_clu, BUTTON.spam_ticks, BUTTON.spam_ticks,
          )

      if self.btn != Buttons.NONE:
        can = self.CI.create_buttons(self.btn)
        if can is not None:
          can_sends.append(can)

        self.button_spam_count += 1
        if self.button_spam_count >= BUTTON.spam_ticks:
          self._finish_button_spam()
      elif self.CP.openpilotLongitudinalControl and self.override_speed_clu >= self.conv.kph_to_clu(V_CRUISE_INITIAL):
        self.override_speed_clu = 0.
    elif self.CP.openpilotLongitudinalControl:
      self.override_speed_clu = 0.


class CruiseStateManager:
  def __init__(self):
    self.cruise_state_control = Params().get_bool("CruiseStateControl")

    self.conv = UnitConverter()
    self.btn_handler = CruiseButtonHandler()

    self.available = False
    self.enabled = False
    self.speed_ms = self.conv.kph_to_ms(V_CRUISE_INITIAL)
    self.speed_ms_last = self.speed_ms
    self.prev_brake_pressed = False
    self.prev_main_button = False

    self.available_timer = 0

  @classmethod
  def instance(cls):
    if not hasattr(cls, "_instance"):
      cls._instance = cls()
    return cls._instance

  def _reset_available(self):
    self.available = False
    self.available_timer = TIMING.available_ticks

  def _reset_speed(self, car_state):
    self.enabled = False
    self.speed_ms_last = self.speed_ms
    self.speed_ms = car_state.vEgoCluster

  def update(self, car_state, main_buttons):
    if self.available_timer > 0:
      self.available_timer -= 1
      if self.available_timer == 0:
        self.available = True

    btn, long_pressed, double_pressed = self.btn_handler.update(car_state.buttonEvents)

    if btn != ButtonType.unknown:
      self._button_press(car_state, btn, long_pressed, double_pressed)

    self._main_button_toggle(main_buttons[-1])

    if not self.available:
      self._reset_speed(car_state)

    if not self.prev_brake_pressed and car_state.brakePressed:
      self._reset_speed(car_state)
    self.prev_brake_pressed = car_state.brakePressed

    if car_state.gearShifter == GearShifter.park:
      self._reset_speed(car_state)

    car_state.cruiseState.available = self.available
    car_state.cruiseState.enabled = self.enabled
    car_state.cruiseState.standstill = False
    car_state.cruiseState.speed = float(self.speed_ms)

  def _main_button_toggle(self, current_main_button: bool) -> None:
    if current_main_button != self.prev_main_button and current_main_button:
      self.available = not self.available
    self.prev_main_button = current_main_button

  def _button_press(self, car_state, btn, long_pressed, double_pressed):
    speed_limiter = SpeedLimiter.instance()
    speed_limiter.recv()
    nda_active = bool(speed_limiter.get_active())
    button_limit, enforcement_limit = _get_button_limit(speed_limiter, car_state)
    is_school_zone = speed_limiter.get_in_school_zone() if nda_active else car_state.schoolZoneActive

    min_speed_clu = self.conv.kph_to_clu(V_CRUISE_MIN)
    max_speed_clu = self.conv.kph_to_clu(V_CRUISE_MAX)
    initial_speed_clu = self.conv.kph_to_clu(V_CRUISE_INITIAL)
    v_cruise_delta = BUTTON.long_step_metric if self.conv.is_metric else BUTTON.long_step_imperial
    v_cruise_kph = int(round(self.conv.ms_to_clu(self.speed_ms)))
    cluster_speed_clu = self.conv.ms_to_clu(car_state.vEgoCluster)

    if btn == ButtonType.accelCruise:
      if self.enabled:
        if double_pressed:
          if button_limit > 0:
            if enforcement_limit or is_school_zone:
              v_cruise_kph = button_limit
            else:
              v_cruise_kph = _road_limit_target_speed(button_limit, self.conv)
        elif not long_pressed:
          v_cruise_kph += BUTTON.speed_step_clu
        else:
          v_cruise_kph += (v_cruise_delta - v_cruise_kph % v_cruise_delta)
      elif self.available and not car_state.brakePressed and car_state.gearShifter != GearShifter.park:
        self.enabled = True
        v_cruise_kph = max(np.clip(round(self.conv.ms_to_clu(self.speed_ms_last)), initial_speed_clu, max_speed_clu),
                           round(cluster_speed_clu))

    elif btn == ButtonType.decelCruise:
      if self.enabled:
        if double_pressed:
          if button_limit > 0:
            v_cruise_kph = button_limit
        elif not long_pressed:
          v_cruise_kph -= BUTTON.speed_step_clu
        else:
          v_cruise_kph -= (v_cruise_delta - (-v_cruise_kph) % v_cruise_delta)
      elif self.available and not car_state.brakePressed and car_state.gearShifter != GearShifter.park:
        self.enabled = True
        v_cruise_kph = max(np.clip(round(cluster_speed_clu), min_speed_clu, max_speed_clu), initial_speed_clu)

    elif btn == ButtonType.cancel:
      if long_pressed:
        self._reset_available()
      self._reset_speed(car_state)

    v_cruise_kph = np.clip(round(v_cruise_kph), min_speed_clu, max_speed_clu)
    self.speed_ms = self.conv.clu_to_ms(v_cruise_kph)

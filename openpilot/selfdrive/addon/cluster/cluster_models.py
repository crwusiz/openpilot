from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from collections import deque
from itertools import islice, pairwise
import threading
import time
from types import MappingProxyType

import numpy as np

from openpilot.cereal import log, messaging
from opendbc.car import structs
from openpilot.common.constants import UnitConverter
from openpilot.common.swaglog import cloudlog
from openpilot.common.params import Params
from openpilot.common.transformations.camera import DEVICE_CAMERAS, view_frame_from_device_frame
from openpilot.common.transformations.orientation import rot_from_euler
from openpilot.selfdrive.controls.radard import RADAR_TO_CAMERA
from openpilot.selfdrive.addon.cluster.cluster_health_guard import GUARD, parse_comm_issue
from openpilot.selfdrive.addon.cluster.cluster_modeld_diagnostics import parse_modeld_failure
from openpilot.selfdrive.addon.cluster.cluster_park_weather import ParkWeather, weather_position
from openpilot.selfdrive.addon.cluster.cluster_render_support import CALIBRATION
from openpilot.selfdrive.addon.cluster.cluster_tbt import ClusterRoadName
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import display_guidance
from openpilot.selfdrive.addon.navi_helpers import ROAD_EVENT, camera_limit_active, camera_limit_distance
from openpilot.selfdrive.hud_render_support import is_cruise_speed_set, select_vehicle_speed
from openpilot.selfdrive.navigation.helpers import GPS

GearShifter = structs.CarState.GearShifter


@dataclass(frozen=True, slots=True)
class InputConfig:
  services: tuple[str, ...] = (
    'modelV2', 'carState', 'selfdriveState', 'controlsState', 'carControl', 'carParams', 'deviceState',
    'gpsLocationExternal', 'gpsLocation', 'naviData', 'naviTbt', 'longitudinalPlan', 'extrinsicsCalibration',
    'narrowRoadCameraState', 'radarState', 'deviceMotion', 'managerState', 'errorLogMessage', 'pandaStates',
  )
  render_services: frozenset[str] = frozenset({
    'carState', 'selfdriveState', 'carParams', 'carControl', 'deviceState',
    'narrowRoadCameraState', 'extrinsicsCalibration', 'gpsLocationExternal',
    'naviData', 'longitudinalPlan', 'modelV2', 'radarState',
  })
  poll_interval_s: float = 0.01
  shutdown_timeout_s: float = 1.0
  car_state_fresh_s: float = 0.5


INPUT = InputConfig()


@dataclass(frozen=True, slots=True)
class ModelConfig:
  lane_count: int = 4
  lead_probability: float = 0.5
  max_distance_bars: int = 4


MODEL = ModelConfig()


@dataclass(frozen=True, slots=True)
class DiagnosticsConfig:
  age_services: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    'modelV2': 'model_age_ms', 'deviceMotion': 'device_motion_age_ms', 'carState': 'car_state_age_ms',
    'selfdriveState': 'selfdrive_state_age_ms', 'managerState': 'manager_age_ms',
  }))
  event_capacity: int = 16
  max_alert_chars: int = 160
  model_lag_threshold_pct: int = 2
  manager_processes: frozenset[str] = frozenset({'modeld', 'locationd', 'selfdrived', 'controlsd', 'camerad', 'stream_encoderd', 'plannerd', 'radard'})
  pid_processes: tuple[str, ...] = ('modeld', 'locationd', 'selfdrived')
  panda_tx_interval_s: float = 1.0
  can_counter_fields: tuple[tuple[str, ...], ...] = (
    ('rx', 'totalRxCnt'), ('fwd_attempts', 'totalFwdCnt'), ('tx_fifo', 'totalTxCnt'),
    ('tx_lost', 'totalTxLostCnt'), ('errors', 'totalErrorCnt'), ('core_resets', 'canCoreResetCnt'),
  )


DIAGNOSTICS = DiagnosticsConfig()


def _enum_value(value):
  return int(getattr(value, "raw", value))


def _finite_number(value):
  try:
    number = float(value)
    return number if math.isfinite(number) else None
  except (TypeError, ValueError):
    return None


def _initial_health_data():
  return {
    "model_seen": False,
    "model_drop_perc": None,
    "model_drop_peak_perc": None,
    "model_exec_ms": None,
    "model_lagging_update_total": 0,
    "device_motion_seen": False,
    "device_motion_inputs_ok": None,
    "device_motion_posenet_ok": None,
    "device_motion_input_error_total": 0,
    "device_motion_posenet_error_total": 0,
    "device_state_seen": False,
    "onroad_started": None,
    "car_state_seen": False,
    "device_cpu_max_pct": None,
    "cpu_temp_max_c": None,
    "thermal_status": None,
    "device_memory_pct": None,
    "drive_fault_alert": "",
    "comm_issue_log_total": 0,
    "modeld_pid": None,
    "locationd_pid": None,
    "selfdrived_pid": None,
  }


class ClusterModels:
  def __init__(self, defer_render_updates=False, *, tbt_enabled=None):
    cloudlog.info("Initializing ClusterModels ...")

    self._tbt_enabled = tbt_enabled
    self._tbt_road = ClusterRoadName() if tbt_enabled is not None else None
    self.sm = messaging.SubMaster(list(INPUT.services) + ([GPS.vehicle_service] if self._tbt_road is not None else []))

    self.v_ego = 0.0  # m/s 단위 속도
    self.v_ego_cluster_seen = False
    self.accel = 0.0  # m/s², used for speed color feedback
    self.enabled = False
    self.engageable = False
    self.allow_throttle = True
    self.longitudinal_control = False
    self.pre_enabled_or_overriding = False
    self.lat_active = False
    self.cruise_available = False
    self.reverse = False
    self._parked = None
    self._trip_onroad = None
    self._trip_sample = None
    self._trip_distance_m = 0.0
    self._trip_duration_s = 0.0
    self._weather_position = None
    self._park_weather = ParkWeather(self._last_weather_position)
    self.left_blinker = False
    self.right_blinker = False
    self.left_blindspot = False
    self.right_blindspot = False
    self.brake_pressed = False
    self.gas_pressed = False
    self.autohold_state = 0
    self.steering_pressed = False
    self.steering_angle = 0.0
    self.cruise_speed = 0.0
    self.set_speed = 0.0
    self.is_cruise_set = False
    self.gps_bearing = 0.0
    self.gps_satellites = 0
    self.wifi_strength = 0
    self.tpms = [0.0, 0.0, 0.0, 0.0]
    self.distance_level = 1
    self.traffic_state = 0
    self.nda_state = 0
    self.stock_limit_speed = 0.0
    self.stock_limit_speed_left_dist = 0.0
    self.stock_road_limit_speed = 0.0
    self.stock_section_active = False
    self.nav_limit_speed = 0.0
    self.cam_limit_speed = 0.0
    self.cam_limit_speed_left_dist = 0.0
    self.cam_limit_active = False
    self.section_limit_speed = 0.0
    self.section_left_dist = 0.0
    self.cam_type = 0
    self.speed_camera = False
    self._stock_speed_camera = False
    self._navi_speed_camera = False
    self.school_zone = False
    self._stock_school_zone = False
    self._navi_school_zone = False
    self._navi_last_road_name = ""
    self.speed_bump = False
    self._stock_speed_bump = False
    self._navi_speed_bump = False
    self.ignore_limit_timer = 0.0
    self._state_lock = threading.RLock()
    self._defer_render_updates = defer_render_updates
    self._pending_render_services = set()
    self._health_data = _initial_health_data()
    self._health_received_at = dict.fromkeys(DIAGNOSTICS.age_services)
    self._diagnostic_events = deque(maxlen=DIAGNOSTICS.event_capacity)
    self._manager_snapshot = None
    self._panda_tx_samples = deque(maxlen=16)
    self._panda_tx_start = None
    self._panda_tx_reported_at = -math.inf
    self.conv = UnitConverter()
    self._params = Params()

    try:
      personality = min(max(int(self._params.get("LongitudinalPersonality") or 0), 0), MODEL.max_distance_bars - 1)
      self.distance_level = personality + 1
    except (TypeError, ValueError):
      self.distance_level = 1

    self.model_valid = False
    self.path_x = []
    self.path_y = []
    self.left_lane_x = []
    self.left_lane_y = []
    self.right_lane_x = []
    self.right_lane_y = []
    self.path_z = []
    self.model_frame_id = None
    self.velocity_x = []
    self.acceleration_x = []
    self.lane_lines = []
    self.lane_line_probs = []
    self.road_edges = []
    self.road_edge_stds = []
    self.leads = []
    self.camera_height = CALIBRATION.default_camera_height_m
    self.camera_intrinsics = None
    self.view_from_calib = view_frame_from_device_frame.copy()
    self.device_type = "unknown"
    self.camera_sensor = "unknown"

    self._running = True
    self._thread = threading.Thread(target=self._update_loop, daemon=True)
    self._thread.start()

  def _update_once(self):
    self.sm.update(0)
    self._update_health_data()
    self._update_park_data()
    updated = {service for service in INPUT.render_services if self.sm.updated[service]}
    if self._defer_render_updates:
      # Keep polling/diagnostics at the input rate, but derive display state
      # only when requested. Each service has one latest SubMaster message;
      # this bounded set retains even infrequent calibration/params updates.
      self._pending_render_services.update(updated)
      if 'carState' in updated:
        self.v_ego_cluster_seen |= getattr(self.sm['carState'], 'vEgoCluster', 0.0) != 0.0
      if 'naviData' in updated:
        # Zone enter/exit markers can disappear before the next render.
        self._update_navi_school_zone(self.sm['naviData'])
      self._update_distance_level(updated)
      if 'extrinsicsCalibration' in updated:
        self._update_calibration(self.sm['extrinsicsCalibration'])
    else:
      self._update_render_data(updated)

  @staticmethod
  def _last_weather_position():
    try:
      position = Params().get('LastGPSPosition')
      if position:
        with log.Event.from_bytes(position) as event:
          return weather_position(event.gpsLocationExternal)
    except Exception:
      # The persisted fix may be missing, corrupt or from a different schema.
      return None
    return None

  def _update_park_data(self):
    for service in ('gpsLocation', 'gpsLocationExternal'):
      if self.sm.updated[service] and self.sm.valid[service]:
        position = weather_position(self.sm[service])
        if position is not None:
          self._weather_position = position

    if self.sm.updated['deviceState'] and self.sm.valid['deviceState']:
      onroad = self.sm['deviceState'].started
      if onroad and self._trip_onroad is False:
        self._trip_distance_m = self._trip_duration_s = 0.0
      if not onroad:
        self._trip_sample = None
      self._trip_onroad = onroad

    if not self.sm.updated['carState']:
      return
    if not self.sm.valid['carState']:
      self._parked = None
      self._trip_sample = None
      return

    car_state = self.sm['carState']
    gear = car_state.gearShifter
    self._parked = None if gear == GearShifter.unknown else gear == GearShifter.park
    speed = _finite_number(car_state.vEgo)
    if self._trip_onroad is False or speed is None:
      self._trip_sample = None
      return

    # Sample before render updates are coalesced, so both displays track the
    # same trip and a parked frame cannot accrue distance or time.
    sample_at = self.sm.logMonoTime['carState'] * 1e-9
    if self._trip_sample is not None:
      previous_at, previous_speed = self._trip_sample
      dt = sample_at - previous_at
      if 0 < dt <= INPUT.car_state_fresh_s:
        self._trip_distance_m += (previous_speed + abs(speed)) * 0.5 * dt
        self._trip_duration_s += dt
    self._trip_sample = None if self._parked else (sample_at, abs(speed))

  def _flush_render_updates(self):
    # The caller holds _state_lock, so HUD/path/calibration use one coherent
    # latest input snapshot without queuing old messages or adding a timer.
    if self._pending_render_services:
      self._update_render_data(self._pending_render_services)
      self._pending_render_services.clear()
    elif not self.sm.valid['radarState'] or not self.sm.alive['radarState']:
      self.leads = []

  def _update_render_data(self, updated):
    if not self._defer_render_updates:
      self._update_distance_level(updated)

    if 'carState' in updated:
      car_state = self.sm['carState']
      v_ego_cluster = getattr(car_state, 'vEgoCluster', 0.0)
      self.v_ego, self.v_ego_cluster_seen = select_vehicle_speed(car_state.vEgo, v_ego_cluster, self.v_ego_cluster_seen)
      self.accel = getattr(car_state, 'aEgo', 0.0)
      self.cruise_available = bool(car_state.cruiseState.available)
      self.reverse = car_state.gearShifter == GearShifter.reverse
      self.left_blinker = car_state.leftBlinker
      self.right_blinker = car_state.rightBlinker
      self.left_blindspot = getattr(car_state, 'leftBlindspot', False)
      self.right_blindspot = getattr(car_state, 'rightBlindspot', False)
      self.brake_pressed = car_state.brakePressed
      self.gas_pressed = car_state.gasPressed
      self.autohold_state = getattr(car_state, 'autoHold', 0)
      self.steering_pressed = bool(getattr(car_state, 'steeringPressed', False))
      self.steering_angle = car_state.steeringAngleDeg
      cluster_speed = getattr(car_state, 'vCruiseCluster', 0.0)
      fallback_speed = getattr(self.sm['controlsState'].deprecated, 'vCruise', 0.0)
      self.cruise_speed = cluster_speed if cluster_speed > 0 else fallback_speed
      self.set_speed = getattr(car_state, 'vCruise', self.cruise_speed)
      self.is_cruise_set = is_cruise_speed_set(self.cruise_speed)
      navi_active = bool(getattr(car_state, 'naviActive', False))
      self.stock_section_active = navi_active and bool(getattr(car_state, 'naviSectionActive', False))
      navi_speed_kph = float(getattr(car_state, 'naviSpeed', 0.0) or 0.0)
      navi_speed_clu = self.conv.kph_to_clu(navi_speed_kph) if navi_speed_kph > 0 else 0.0
      stock_camera_active = bool(car_state.speedLimit > 0 and car_state.speedLimitDistance > 0)
      self.stock_limit_speed = navi_speed_clu if navi_active and navi_speed_clu > 0 else float(car_state.speedLimit or 0.0)
      self.stock_limit_speed_left_dist = float(car_state.speedLimitDistance) if stock_camera_active else 0.0
      self._stock_school_zone = bool(car_state.schoolZoneActive)
      self._stock_speed_bump = car_state.speedBumpDistance > 0
      self._stock_speed_camera = bool(
        (stock_camera_active or self.stock_section_active) and
        not self._stock_school_zone and not self._stock_speed_bump
      )
      self._refresh_stock_road_events()
      self.tpms = [car_state.tpms.fl, car_state.tpms.fr, car_state.tpms.rl, car_state.tpms.rr]
      self.stock_road_limit_speed = float(car_state.naviLimitSpeed or 0.0)
      self.ignore_limit_timer = car_state.ignoreLimitTimer

    if 'selfdriveState' in updated:
      selfdrive_state = self.sm['selfdriveState']
      self.enabled = selfdrive_state.enabled
      self.engageable = selfdrive_state.engageable
      self.pre_enabled_or_overriding = selfdrive_state.state in (
        log.SelfdriveState.OpenpilotState.preEnabled,
        log.SelfdriveState.OpenpilotState.overriding,
      )

    if 'carParams' in updated:
      self.longitudinal_control = bool(self.sm['carParams'].openpilotLongitudinalControl)

    if 'carControl' in updated:
      car_control = self.sm['carControl']
      self.lat_active = bool(car_control.latActive)

    if 'deviceState' in updated:
      device_state = self.sm['deviceState']
      self.wifi_strength = _enum_value(device_state.networkStrength)
      self.device_type = str(device_state.deviceType)
      self._update_camera_intrinsics()

    if 'narrowRoadCameraState' in updated:
      self.camera_sensor = str(self.sm['narrowRoadCameraState'].sensor)
      self._update_camera_intrinsics()

    if 'extrinsicsCalibration' in updated and not self._defer_render_updates:
      self._update_calibration(self.sm['extrinsicsCalibration'])

    if 'gpsLocationExternal' in updated:
      gps = self.sm['gpsLocationExternal']
      self.gps_bearing = gps.bearingDeg
      self.gps_satellites = gps.satelliteCount

    if 'naviData' in updated:
      navi_data = self.sm['naviData']
      self.nda_state = getattr(navi_data, 'active', 0)
      self.nav_limit_speed = getattr(navi_data, 'roadLimitSpeed', 0.0)
      self.cam_type = int(getattr(navi_data, 'camType', 0) or 0)
      self.cam_limit_speed = getattr(navi_data, 'camLimitSpeed', 0.0)
      self.cam_limit_speed_left_dist = camera_limit_distance(navi_data)
      self.cam_limit_active = camera_limit_active(navi_data)
      self.section_limit_speed = getattr(navi_data, 'sectionLimitSpeed', 0.0)
      self.section_left_dist = getattr(navi_data, 'sectionLeftDist', 0.0)
      in_camera_zone = self.cam_limit_active
      in_section_zone = self.section_limit_speed > 0 and self.section_left_dist > 0
      self._navi_speed_bump = self.cam_type == ROAD_EVENT.speed_bump and in_camera_zone
      self._navi_speed_camera = (in_camera_zone or in_section_zone) and not self._navi_speed_bump
      self._update_navi_school_zone(navi_data)
      self._refresh_stock_road_events()

    if 'longitudinalPlan' in updated:
      longitudinal_plan = self.sm['longitudinalPlan']
      self.traffic_state = getattr(longitudinal_plan, 'trafficState', 0)
      self.allow_throttle = bool(longitudinal_plan.allowThrottle)

    if 'modelV2' in updated:
      model = self.sm['modelV2']

      position = model.position
      x, y, z = position.x, position.y, position.z
      if 0 < len(x) == len(y) == len(z):
        self.path_x, self.path_y, self.path_z = list(x), list(y), list(z)
        self.model_frame_id = getattr(model, 'frameId', None)
        velocity_x = list(getattr(getattr(model, 'velocity', None), 'x', ()))
        self.velocity_x = velocity_x if len(velocity_x) == len(self.path_x) and all(map(math.isfinite, velocity_x)) else []
        acceleration_x = list(getattr(getattr(model, 'acceleration', None), 'x', ()))[:len(self.path_x)]
        self.acceleration_x = acceleration_x if all(map(math.isfinite, acceleration_x)) else []
        self.model_valid = True
      else:
        self.model_valid = False

      if len(model.laneLines) == MODEL.lane_count:
        self.lane_lines = [
          (list(line.x), list(line.y), list(line.z)) for line in model.laneLines
        ]
        self.lane_line_probs = list(model.laneLineProbs)
        self.left_lane_x, self.left_lane_y, _ = self.lane_lines[1]
        self.right_lane_x, self.right_lane_y, _ = self.lane_lines[2]
      elif self.lane_lines:
        self.lane_lines, self.lane_line_probs = [], []
        self.left_lane_x, self.left_lane_y = [], []
        self.right_lane_x, self.right_lane_y = [], []

      self.road_edges = [
        (list(edge.x), list(edge.y), list(edge.z)) for edge in model.roadEdges
      ]
      self.road_edge_stds = list(model.roadEdgeStds)

    if not self.sm.valid['radarState'] or not self.sm.alive['radarState']:
      self.leads = []
    elif updated.intersection(('modelV2', 'radarState', 'longitudinalPlan')):
      self._update_leads()

  def _update_distance_level(self, updated):
    # Preserve valid bars even if a later message has zero bars. Process each
    # input cycle's personality first, then its valid HUD override, as before.
    if 'selfdriveState' in updated:
      self.distance_level = min(max(_enum_value(self.sm['selfdriveState'].personality) + 1, 1), MODEL.max_distance_bars)
    if 'carControl' in updated:
      distance_bars = int(self.sm['carControl'].hudControl.leadDistanceBars)
      if 1 <= distance_bars <= MODEL.max_distance_bars:
        self.distance_level = distance_bars

  def _update_calibration(self, calib):
    # Partial calibration messages retain their last usable fields, including
    # when several input updates arrive between display requests.
    if len(calib.rpyCalib) == 3:
      self.view_from_calib = view_frame_from_device_frame @ rot_from_euler(calib.rpyCalib)
    if len(calib.height) > 0:
      self.camera_height = float(calib.height[0])

  def _update_health_data(self):
    # Observe the same inputs used by selfdrived without publishing events or
    # changing source messages. Count distinct updates so a stalled renderer
    # cannot miss a short locationd error followed by a healthy message.
    health = self._health_data
    received_at = time.monotonic()
    for service in DIAGNOSTICS.age_services:
      if self.sm.updated.get(service, False):
        self._health_received_at[service] = received_at
    if self.sm.updated.get('carState', False):
      health["car_state_seen"] = True

    if self.sm.updated.get('selfdriveState', False):
      state = self.sm['selfdriveState']
      alert = str(getattr(state, 'alertType', ''))
      fault = alert if alert.split('/', 1)[0] in GUARD.fault_alerts else ''
      if fault != health['drive_fault_alert']:
        health['drive_fault_alert'] = fault
        self._diagnostic_events.append({
          'event': 'drivingAlert', 'alert_type': fault, 'mono': received_at,
          'text1': str(getattr(state, 'alertText1', ''))[:DIAGNOSTICS.max_alert_chars],
          'text2': str(getattr(state, 'alertText2', ''))[:DIAGNOSTICS.max_alert_chars],
        })

    if self.sm.updated.get('errorLogMessage', False):
      event = parse_comm_issue(self.sm['errorLogMessage'])
      if event is not None:
        health['comm_issue_log_total'] += 1
      else:
        event = parse_modeld_failure(self.sm['errorLogMessage'])
      if event is not None:
        event['mono'] = received_at
        self._diagnostic_events.append(event)

    if self.sm.updated.get('pandaStates', False):
      self._update_panda_tx_diagnostics(received_at)

    if self.sm.updated.get('managerState', False):
      selected = []
      for process in self.sm['managerState'].processes:
        name = str(process.name)
        if name in DIAGNOSTICS.manager_processes:
          selected.append((name, int(process.pid), bool(process.running), bool(process.shouldBeRunning), int(process.exitCode)))
          if name in DIAGNOSTICS.pid_processes:
            health[name + '_pid'] = int(process.pid)
      snapshot = tuple(sorted(selected))
      if snapshot != self._manager_snapshot:
        self._manager_snapshot = snapshot
        self._diagnostic_events.append({'event': 'managerProcesses', 'processes': snapshot, 'mono': received_at})

    if self.sm.updated.get('modelV2', False):
      model = self.sm['modelV2']
      health["model_seen"] = True
      dropped = _finite_number(getattr(model, 'frameDropPerc', None))
      executed = _finite_number(getattr(model, 'modelExecutionTime', None))
      health["model_drop_perc"] = dropped
      health["model_exec_ms"] = executed * 1000 if executed is not None else None
      if dropped is not None:
        previous_peak = health["model_drop_peak_perc"]
        health["model_drop_peak_perc"] = max(previous_peak, dropped) if previous_peak is not None else dropped
        if dropped > DIAGNOSTICS.model_lag_threshold_pct:
          health["model_lagging_update_total"] += 1

    if self.sm.updated.get('deviceMotion', False):
      motion = self.sm['deviceMotion']
      health["device_motion_seen"] = True
      for source, field, counter in (
        ('inputsOK', 'device_motion_inputs_ok', 'device_motion_input_error_total'),
        ('posenetOK', 'device_motion_posenet_ok', 'device_motion_posenet_error_total'),
      ):
        value = getattr(motion, source, None)
        health[field] = bool(value) if value is not None else None
        if health[field] is False:
          health[counter] += 1

    if self.sm.updated.get('deviceState', False):
      device = self.sm['deviceState']
      health["device_state_seen"] = True
      started = getattr(device, 'started', None)
      health["onroad_started"] = bool(started) if started is not None else None
      for source, field in (('cpuUsagePercent', 'device_cpu_max_pct'), ('cpuTempC', 'cpu_temp_max_c')):
        values = (_finite_number(value) for value in getattr(device, source, ()))
        health[field] = max((value for value in values if value is not None), default=None)
      health["device_memory_pct"] = _finite_number(getattr(device, 'memoryUsagePercent', None))
      thermal = getattr(device, 'thermalStatus', None)
      health["thermal_status"] = str(thermal) if thermal is not None else None

  def _update_panda_tx_diagnostics(self, now):
    # Compare the C4 Panda's existing health messages; no additional hardware
    # transactions or change to driving/display decisions is needed.
    states = self.sm['pandaStates'] if self.sm.valid['pandaStates'] else ()
    if len(states) != 1 or not _enum_value(states[0].pandaType):
      self._panda_tx_samples.clear()
      self._panda_tx_start = None
      self._panda_tx_reported_at = -math.inf
      return

    panda = states[0]
    can_states = (panda.canState0, panda.canState1, panda.canState2)
    interrupt_load = _finite_number(panda.interruptLoad)
    current = {
      'mono': now,
      'boot_ns': int(self.sm.logMonoTime['pandaStates']),
      'interrupt_load_pct': round(interrupt_load * 100, 1) if interrupt_load is not None else None,
      'sound_output_level': int(panda.soundOutputLevel),
      'identity': (_enum_value(panda.pandaType), _enum_value(panda.harnessStatus)),
      'uptime': int(panda.uptime),
      'overflow': int(panda.txBufferOverflow),
      'controllers': [{name: int(getattr(controller, field)) for name, field in DIAGNOSTICS.can_counter_fields}
                      for controller in can_states],
    }
    previous = self._panda_tx_samples[-1] if self._panda_tx_samples else None
    if (previous is None or previous['identity'] != current['identity'] or previous['uptime'] > current['uptime']
        or previous['overflow'] > current['overflow'] or previous['mono'] >= now
        or (previous['boot_ns'] and previous['boot_ns'] >= current['boot_ns'])
        or any(value < before[name] for before, after in zip(previous['controllers'], current['controllers'], strict=True)
               for name, value in after.items())):
      self._panda_tx_samples.clear()
      self._panda_tx_samples.append(current)
      self._panda_tx_start = None
      self._panda_tx_reported_at = -math.inf
      return

    self._panda_tx_samples.append(current)
    if current['overflow'] > previous['overflow'] and self._panda_tx_start is None:
      self._panda_tx_start = previous
    start = self._panda_tx_start
    if start is None or now - self._panda_tx_reported_at < DIAGNOSTICS.panda_tx_interval_s:
      return

    # Panda publishes counts per FDCAN controller. Orientation can swap bus
    # 0 and 2, so keep the controller index and harness status explicit.
    controllers = []
    for index, (before, after) in enumerate(zip(start['controllers'], current['controllers'], strict=True)):
      controllers.append({'controller': index, 'bus_off': bool(can_states[index].busOff),
                          **{name: value - before[name] for name, value in after.items()}})
    panda_type, harness = current['identity']
    event = {
      'event': 'pandaTxPressure', 'mono': now, 'interval_ms': round((now - start['mono']) * 1000, 1),
      'panda_type': panda_type, 'harness': harness, 'tx_buffer_overflow': current['overflow'],
      'tx_buffer_overflow_delta': current['overflow'] - start['overflow'], 'controllers': controllers,
      'interrupt_load_pct': current['interrupt_load_pct'], 'boot_ns': current['boot_ns'],
      'sound_output_level': current['sound_output_level'],
      'irq1_hz': [int(controller.irq1CallRate) for controller in can_states],
    }
    if now - self._panda_tx_reported_at >= 2 * DIAGNOSTICS.panda_tx_interval_s:
      # The FIFO rate can change well before the first overflow. Keep only
      # pre-overflow deltas, using the publisher clock shared with card.
      history = []
      for before, after in pairwise(self._panda_tx_samples):
        if after['mono'] > start['mono'] or not before['boot_ns'] or start['boot_ns'] - before['boot_ns'] > 1_500_000_000:
          continue
        pairs = list(zip(before['controllers'], after['controllers'], strict=True))
        history.append({'boot_ns': after['boot_ns'], 'interval_ms': round((after['boot_ns'] - before['boot_ns']) / 1e6, 1),
                        'interrupt_load_pct': after['interrupt_load_pct'],
                        'sound_output_level': after['sound_output_level'],
                        **{key: [end[key] - begin[key] for begin, end in pairs] for key in ('rx', 'fwd_attempts', 'tx_fifo')}})
      if history:
        event['before_overflow'] = history
    self._diagnostic_events.append(event)
    self._panda_tx_reported_at = now
    self._panda_tx_start = None

  def get_health_data(self):
    """Snapshot health and consume latched diagnostics without changing inputs."""
    with self._state_lock:
      snapshot = self._health_data.copy()
      # Local receive age remains unknown until the service updates. Reading a
      # stale snapshot must not refresh its age or imply the source is healthy.
      now = time.monotonic()
      for service, label in DIAGNOSTICS.age_services.items():
        received_at = self._health_received_at[service]
        snapshot[label] = max(0.0, (now - received_at) * 1000) if received_at is not None else None
      self._health_data["model_drop_peak_perc"] = self._health_data["model_drop_perc"]
      snapshot['diagnostic_events'] = tuple(self._diagnostic_events)
      self._diagnostic_events.clear()
      return snapshot

  def _update_leads(self):
    plan = self.sm['longitudinalPlan']
    model = self.sm['modelV2']
    if plan.longitudinalPlanSource == log.LongitudinalPlan.LongitudinalPlanSource.e2e and len(model.leadsV3) > 1:
      leads = []
      for lead in islice(model.leadsV3, 2):
        if not len(lead.x) or not len(lead.y) or not len(lead.v):
          leads.append({"present": False})
          continue
        distance = float(lead.x[0])
        leads.append({
          "present": bool(lead.prob > MODEL.lead_probability),
          "d_rel": distance,
          "d_camera": distance,
          "y_rel": float(-lead.y[0]),
          "v_rel": float(lead.v[0] - self.sm['carState'].vEgo),
        })
      self.leads = leads
    else:
      radar_state = self.sm['radarState']
      self.leads = [
        {
          "present": bool(lead.present),
          "d_rel": float(lead.dRel),
          "d_camera": float(lead.dRel + RADAR_TO_CAMERA),
          "y_rel": float(lead.yRel),
          "v_rel": float(lead.vRel),
        }
        for lead in (radar_state.leadOne, radar_state.leadTwo)
      ]

  def _update_camera_intrinsics(self):
    if self.device_type == "unknown":
      self.camera_intrinsics = None
      return
    camera = DEVICE_CAMERAS.get((self.device_type, self.camera_sensor))
    self.camera_intrinsics = camera.narrow_road.intrinsics.copy() if camera is not None else None

  def _update_navi_school_zone(self, navi_data):
    """Keep short school-zone markers between display updates on the same road."""
    cam_type = int(getattr(navi_data, 'camType', 0) or 0)
    # Naver may omit both the road name and the end marker on a highway ramp.
    # Keep an explicit live warning, but never carry the old road's sign onto the highway.
    highway = getattr(navi_data, 'isHighway', False)
    if getattr(navi_data, 'active', 0) <= 0 or (highway and not (cam_type == ROAD_EVENT.school_zone_start and camera_limit_active(navi_data))):
      self._navi_school_zone = False
      self._navi_last_road_name = ""
      self._refresh_school_zone()
      return

    if cam_type == ROAD_EVENT.school_zone_start:
      self._navi_school_zone = True
    elif cam_type == ROAD_EVENT.school_zone_end:
      self._navi_school_zone = False

    current_road_name = str(getattr(navi_data, 'currentRoadName', '') or '')
    if self._navi_school_zone:
      road_changed = bool(
        self._navi_last_road_name and current_road_name and
        current_road_name != self._navi_last_road_name
      )
      new_camera_event = cam_type not in (ROAD_EVENT.school_zone_start, ROAD_EVENT.school_zone_end) and camera_limit_active(navi_data)
      if road_changed or new_camera_event:
        self._navi_school_zone = False

    self._navi_last_road_name = current_road_name
    self._refresh_school_zone()

  def _refresh_school_zone(self):
    # CruiseController uses NDA state exclusively while NDA is active. Mirror
    # that precedence here so a stale stock value cannot replace a
    # speed-bump/camera icon with the school-zone icon.
    self.school_zone = self._navi_school_zone if self.nda_state > 0 else self._stock_school_zone

  def _refresh_speed_bump(self):
    self.speed_bump = self._navi_speed_bump if self.nda_state > 0 else self._stock_speed_bump

  def _refresh_speed_camera(self):
    self.speed_camera = self._navi_speed_camera if self.nda_state > 0 else self._stock_speed_camera

  def _refresh_stock_road_events(self):
    self._refresh_school_zone()
    self._refresh_speed_bump()
    self._refresh_speed_camera()

  def _update_loop(self):
    while self._running:
      try:
        # Publish related car/model/navigation fields as one coherent state.
        # The renderer consumes a matching HUD/path snapshot under this lock.
        with self._state_lock:
          self._update_once()
      except Exception as e:
        cloudlog.error(f"ClusterModels update error: {e}")
      time.sleep(INPUT.poll_interval_s)

  def close(self):
    self._running = False
    if self._thread is not None:
      self._thread.join(timeout=INPUT.shutdown_timeout_s)
    if self._tbt_road is not None:
      self._tbt_road.close()

  def is_valid(self):
    with self._state_lock:
      self._flush_render_updates()
      return self._model_render_valid_unlocked()

  def _model_render_valid_unlocked(self):
    # valid describes the last message; alive expires after 10 expected model
    # periods (0.5s at 20Hz). Keep the cached path/HUD data, but do not display
    # that path during a publisher outage. A fresh valid message restores it.
    return self.model_valid and self.sm.valid['modelV2'] and self.sm.alive['modelV2']

  def get_hud_data(self):
    with self._state_lock:
      self._flush_render_updates()
      return self._get_hud_data_unlocked()

  def _get_hud_data_unlocked(self):
    now = time.monotonic()
    car_state_age = now - self.sm.logMonoTime['carState'] / 1e9
    parked = self._parked if self.sm.alive['carState'] and 0 <= car_state_age <= INPUT.car_state_fresh_s else None
    plan = self.sm['longitudinalPlan'] if self.sm.alive['longitudinalPlan'] and self.sm.valid['longitudinalPlan'] else None
    lead_present = bool(getattr(plan, 'hasLead', False))
    lead_e2e = plan is not None and lead_present and plan.longitudinalPlanSource == log.LongitudinalPlan.LongitudinalPlanSource.e2e
    hud = {
      "v_ego": self.v_ego,
      "accel": self.accel,
      "enabled": self.enabled,
      "engageable": self.engageable,
      "allow_throttle": self.allow_throttle,
      "longitudinal_control": self.longitudinal_control,
      "pre_enabled_or_overriding": self.pre_enabled_or_overriding,
      "lat_active": self.lat_active,
      "cruise_available": self.cruise_available,
      "reverse": self.reverse,
      "parked": parked,
      "_park_car_state_age_ms": car_state_age * 1000 if parked is not None else None,
      "park_weather": self._park_weather.snapshot(self._weather_position) if parked else None,
      "trip_distance_km": self._trip_distance_m / 1000.0,
      "trip_duration_s": self._trip_duration_s,
      "left_blinker": self.left_blinker,
      "right_blinker": self.right_blinker,
      "left_blindspot": self.left_blindspot,
      "right_blindspot": self.right_blindspot,
      "brake_pressed": self.brake_pressed,
      "gas_pressed": self.gas_pressed,
      "autohold_state": self.autohold_state,
      "steering_pressed": self.steering_pressed,
      "steering_angle": self.steering_angle,
      "cruise_speed": self.cruise_speed,
      "set_speed": self.set_speed,
      "is_cruise_set": self.is_cruise_set,
      "gps_bearing": self.gps_bearing,
      "gps_satellites": self.gps_satellites,
      "wifi_strength": self.wifi_strength,
      "tpms": self.tpms,
      "distance_level": self.distance_level,
      "lead_present": lead_present,
      "lead_e2e": lead_e2e,
      "traffic_state": self.traffic_state,
      "nda_state": self.nda_state,
      "stock_limit_speed": self.stock_limit_speed,
      "stock_limit_speed_left_dist": self.stock_limit_speed_left_dist,
      "stock_road_limit_speed": self.stock_road_limit_speed,
      "stock_section_active": self.stock_section_active,
      "nav_limit_speed": self.nav_limit_speed,
      "cam_limit_speed": self.cam_limit_speed,
      "cam_limit_speed_left_dist": self.cam_limit_speed_left_dist,
      "cam_limit_active": self.cam_limit_active,
      "section_limit_speed": self.section_limit_speed,
      "section_left_dist": self.section_left_dist,
      "cam_type": self.cam_type,
      "speed_camera": self.speed_camera,
      "school_zone": self.school_zone,
      "speed_bump": self.speed_bump,
      "ignore_limit_timer": self.ignore_limit_timer,
    }
    if self.sm.logMonoTime['naviTbt']:
      navi_tbt = self.sm['naviTbt']
      turn, next_turn, next_distance = display_guidance(navi_tbt)
      hud.update(
        navdy_connected=self.sm.alive['naviTbt'] and self.sm.valid['naviTbt'] and navi_tbt.connected,
        navdy_active=navi_tbt.active,
        navdy_guidance_valid=navi_tbt.guidanceValid,
        navdy_guidance_seen=navi_tbt.guidanceAge >= 0,
        navdy_navi_type=navi_tbt.naviType,
        navdy_turn_type=turn,
        navdy_distance=navi_tbt.distance,
        navdy_next_turn_type=next_turn,
        navdy_next_distance=next_distance,
        navdy_destination_distance=navi_tbt.destinationDistance,
        navdy_arrival_time=navi_tbt.arrivalTime,
        navdy_route_points=navi_tbt.routePoints,
      )
      if navi_tbt.naviType in (0, 1) and navi_tbt.guidanceValid and navi_tbt.remainingSeconds >= 0:
        hud["navdy_remaining_seconds"] = navi_tbt.remainingSeconds
      if self._tbt_road is not None:
        show = (self._tbt_enabled() and not parked and hud["navdy_connected"] and navi_tbt.active and navi_tbt.guidanceValid
                and navi_tbt.naviType in (0, 1) and navi_tbt.turnType > 0 and navi_tbt.distance >= 0)
        route = (navi_tbt.naviType, navi_tbt.sessionId, navi_tbt.routeEpoch) if show else None
        if road := self._tbt_road.update(self.sm, now, route):
          hud["navdy_current_road"] = road
    return hud

  def get_path_data(self):
    with self._state_lock:
      self._flush_render_updates()
      return self._get_path_data_unlocked()

  def _get_path_data_unlocked(self):
    calib_transform = None
    if self.camera_intrinsics is not None:
      calib_transform = np.asarray(self.camera_intrinsics @ self.view_from_calib, dtype=np.float32)

    path = {
      "path_x": self.path_x,
      "path_y": self.path_y,
      "path_z": self.path_z,
      "model_frame_id": self.model_frame_id,
      "velocity_x": self.velocity_x,
      "acceleration_x": self.acceleration_x,
      "left_lane_x": self.left_lane_x,
      "left_lane_y": self.left_lane_y,
      "right_lane_x": self.right_lane_x,
      "right_lane_y": self.right_lane_y,
      "lane_lines": self.lane_lines,
      "lane_line_probs": self.lane_line_probs,
      "road_edges": self.road_edges,
      "road_edge_stds": self.road_edge_stds,
      "leads": self.leads,
      "camera_height": self.camera_height,
      "calib_transform": calib_transform,
    }
    # Big and Mici still use radar leadOne for path length when the labels
    # are showing the end-to-end model's leads. Send that override only then.
    if self.leads and self.sm['longitudinalPlan'].longitudinalPlanSource == log.LongitudinalPlan.LongitudinalPlanSource.e2e:
      lead = self.sm['radarState'].leadOne
      if lead.present:
        path["radar_lead"] = {"present": True, "d_rel": float(lead.dRel), "d_camera": float(lead.dRel + RADAR_TO_CAMERA),
                              "y_rel": float(lead.yRel)}
    return path

  def get_render_data(self):
    """Return model validity, HUD state, and path data from one update cycle."""
    with self._state_lock:
      self._flush_render_updates()
      return self._model_render_valid_unlocked(), self._get_hud_data_unlocked(), self._get_path_data_unlocked()

  def get_camera_source_size(self):
    """Use the same sensor geometry as calibration without another RGB consumer."""
    with self._state_lock:
      self._flush_render_updates()
      camera = DEVICE_CAMERAS.get((self.device_type, self.camera_sensor))
      return list(camera.narrow_road.size) if camera is not None else None

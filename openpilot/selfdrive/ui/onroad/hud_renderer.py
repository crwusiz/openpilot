import raylib_nb as rl
from dataclasses import dataclass
from openpilot.common.constants import CV
from openpilot.selfdrive.ui.ui_state import ui_state, ChestnutState, UIStatus
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

import math
from datetime import datetime
from openpilot.common.params import Params
from openpilot.selfdrive import hud_render_support
from openpilot.selfdrive.ui.mici.onroad.long_indicator import LongIndicator
from openpilot.selfdrive.ui import Colors, colors_alpha
from openpilot.selfdrive.ui.onroad.icon_indicator import IconIndicator, RotatableIconIndicator, IconIndicatorGroup
from openpilot.selfdrive.addon.navi_helpers import ROAD_EVENT, camera_limit_active, camera_limit_distance


# Constants
CRUISE_DISABLED_CHAR = "--"
BLINKER_DRAW_COUNT = 8
BLINK_PERIOD_MS = 900.0


@dataclass(frozen=True)
class UIConfig:
  header_height: int = 300
  border_size: int = 30
  button_size: int = round(192 * 0.8)
  # set_speed_width_metric: int = 200
  # set_speed_width_imperial: int = 172
  # set_speed_height: int = 204
  icon_size: int = round(144 * 0.8)


@dataclass(frozen=True)
class FontSizes:
  current_speed: int = 176 + 24
  speed_unit: int = 66
  middle: int = 40
  big: int = 70
  info_text: int = 30


class HudRenderer(Widget):
  def __init__(self):
    super().__init__()
    self.params = Params()

    # Basic cruise state
    self.is_cruise_set: bool = False
    self.is_cruise_available: bool = True
    self.set_speed: float = hud_render_support.SET_SPEED_NA
    self.apply_speed: float = 0.0
    self.speed: float = 0.0
    self.v_ego_cluster_seen: bool = False

    # Extended state variables
    self.accel: float = 0.0
    self.brake_pressed: bool = False
    self.accel_pressed: bool = False
    self.autohold_state: int = 0
    self.left_blinker: bool = False
    self.right_blinker: bool = False
    self.left_blind_spot: bool = False
    self.right_blind_spot: bool = False
    self.wifi_state: int = 0
    self.gps_bearing: float = 0.0
    self.gps_vertical_accuracy: float = 0.0
    self.gps_altitude: float = 0.0
    self.gps_horizontal_accuracy: float = 0.0
    self.gps_satellite_count: int = 0
    self.steer_angle: float = 0.0
    self.steer_angle_target: float = 0.0
    self.lat_active: bool = False
    self.long_control: bool = False

    # TPMS
    self.fl: float = 0.0
    self.fr: float = 0.0
    self.rl: float = 0.0
    self.rr: float = 0.0

    # Speed limits and navigation
    self.ignore_limit_timer: float = 0.0
    self.nav_limit_speed: float = 0.0
    self.stock_limit_speed: float = 0.0
    self.road_limit_speed: float = 0.0
    self.cam_limit_speed: float = 0.0
    self.cam_limit_speed_left_dist: float = 0.0
    self.cam_limit_active: bool = False
    self.cam_type: int = 0
    self.section_limit_speed: float = 0.0
    self.section_left_dist: float = 0.0
    self.school_zone_active: bool = False
    self.speed_bump_distance: float = 0.0
    self.nda_state: int = 0
    self.traffic_state: int = 0

    # Steering info
    self.steer_torque: float = 0.0
    self.curvature: float = 0.0
    self.steer_ratio: float = 0.0

    # Blinker animation
    self._blinker_state: tuple[bool, bool] = (False, False)
    self._blink_start_time: float = 0.0

    self.hide_bottom_icons: bool = False

    self._font_medium: rl.Font = gui_app.font(FontWeight.MEDIUM)
    self._font_semi_bold: rl.Font = gui_app.font(FontWeight.SEMI_BOLD)
    self._font_bold: rl.Font = gui_app.font(FontWeight.BOLD)

    # Initialize icon indicators
    self._init_icon_indicators()
    self._long_indicator = LongIndicator(scale=2.0)

    # Load static icons (non-interactive)
    self._load_static_icons()

  def _init_icon_indicators(self) -> None:
    icon_size = UIConfig.icon_size
    background_size = UIConfig.button_size
    bg_color = colors_alpha(rl.BLACK, 166)

    # Upper right indicator group
    self._upper_indicators = IconIndicatorGroup()

    self._chestnut_indicator = IconIndicator("icons_mici/chestnut.png", background_size, icon_size, bg_color)
    self._upper_indicators.add_indicator(self._chestnut_indicator)

    # Direction indicator (rotatable)
    self._compass_indicator = RotatableIconIndicator("icons/compass.png", background_size, icon_size, bg_color)
    self._upper_indicators.add_indicator(self._compass_indicator)

    # GPS indicator
    self._gps_indicator = IconIndicator("icons/gps.png", background_size, icon_size, bg_color)
    self._upper_indicators.add_indicator(self._gps_indicator)

    # WiFi indicator (will change texture based on state)
    self._wifi_indicator = IconIndicator("icons/wifi_strength_full.png", background_size, icon_size, bg_color)
    self._upper_indicators.add_indicator(self._wifi_indicator)

    # Steering wheel indicator (rotatable)
    self._wheel_indicator = RotatableIconIndicator("icons/steer.png", background_size, icon_size, bg_color)

    # Gas press indicator
    self._accel_indicator = IconIndicator("icons/accel_pressed.png", background_size, icon_size, bg_color)
    self._accel_indicator.set_opacity(0.8)
    self._accel_idle_indicator = IconIndicator("icons/accel_pressed_white.png", background_size, icon_size, bg_color)
    self._accel_idle_indicator.set_opacity(0.2)

    # Brake/Autohold indicators
    self._brake_indicator = IconIndicator("icons/brake_pressed.png", background_size, icon_size, bg_color)
    self._brake_indicator.set_opacity(0.8)
    self._brake_idle_indicator = IconIndicator("icons/brake_pressed_white.png", background_size, icon_size, bg_color)
    self._brake_idle_indicator.set_opacity(0.2)
    self._autohold_warning_indicator = IconIndicator("icons/autohold_warning.png", background_size, icon_size, bg_color)
    self._autohold_active_indicator = IconIndicator("icons/autohold_active.png", background_size, icon_size, bg_color)

  def _load_static_icons(self) -> None:
    icon_size = UIConfig.icon_size

    # Steering wheel textures
    self.wheel_img = gui_app.texture("icons/steer.png", icon_size, icon_size)
    self.wheel_green_img = gui_app.texture("icons/steer_green.png", icon_size, icon_size)
    self.wheel_blue_img = gui_app.texture("icons/steer_blue.png", icon_size, icon_size)
    self.wheel_critical_img = gui_app.texture("icons/steer_critical.png", icon_size, icon_size)

    # WiFi textures for state switching
    self.wifi_l_img = gui_app.texture("icons/wifi_strength_low.png", icon_size, icon_size)
    self.wifi_m_img = gui_app.texture("icons/wifi_strength_medium.png", icon_size, icon_size)
    self.wifi_h_img = gui_app.texture("icons/wifi_strength_high.png", icon_size, icon_size)
    self.wifi_f_img = gui_app.texture("icons/wifi_strength_full.png", icon_size, icon_size)

    self.chestnut_img = gui_app.texture("icons_mici/chestnut.png", 96, 71)
    self.chestnut_green_img = gui_app.texture("icons_mici/chestnut_green.png", 96, 71)
    self.chestnut_orange_img = gui_app.texture("icons_mici/chestnut_orange.png", 120, 71)
    self.chestnut_nav_gray_img = gui_app.texture("icons_mici/chestnut_nav_gray.png", 96, 71)
    self.chestnut_nav_green_img = gui_app.texture("icons_mici/chestnut_nav_green.png", 96, 71)
    self.chestnut_nav_orange_img = gui_app.texture("icons_mici/chestnut_nav_orange.png", 120, 71)

    # Turn signals
    self.turnsignal_l_img = gui_app.texture("icons/turnsignal_l.png", icon_size, icon_size)
    self.turnsignal_r_img = gui_app.texture("icons/turnsignal_r.png", icon_size, icon_size)

    # Traffic lights
    self.traffic_off_img = gui_app.texture("icons/traffic_off.png", 77, 154)
    self.traffic_green_img = gui_app.texture("icons/traffic_green.png", 77, 154)
    self.traffic_red_img = gui_app.texture("icons/traffic_red.png", 77, 154)

    # Road signs
    self.sdi_icons = {name: gui_app.texture(path) for name, path in hud_render_support.SDI_ICON_PATHS.items()}

    # TPMS
    self.tpms_img = gui_app.texture("icons/tpms.png", 160, 208)

    # blind spot detect
    self.blind_spot_left_img = gui_app.texture("icons/blind_spot_left.png", 184, 200)
    self.blind_spot_right_img = gui_app.texture("icons/blind_spot_right.png", 184, 200)

  def _update_state(self) -> None:
    sm = ui_state.sm
    if not ui_state.received_since_started("carState"):
      self.is_cruise_set = False
      self.set_speed = hud_render_support.SET_SPEED_NA
      self.speed = 0.0
      self.ignore_limit_timer = 0.0
      self.nda_state = 0
      self.cam_limit_active = False
      self.school_zone_active = False
      self.speed_bump_distance = 0.0
      return

    car_state = sm['carState']
    car_control = sm['carControl']
    car_params = sm['carParams']
    device_state = sm['deviceState']
    gps_location = sm['gpsLocationExternal']
    navi_data = sm['naviData']
    longitudinal_plan = sm['longitudinalPlan']
    live_params = sm['vehicleParameters']
    selfdrive_state = sm['selfdriveState']

    # Cruise speed
    self.apply_speed = car_state.vCruise
    self.set_speed = car_state.vCruiseCluster
    self.is_cruise_set = hud_render_support.is_cruise_speed_set(self.set_speed)
    self.is_cruise_available = self.set_speed != -1

    # Current speed
    v_ego, self.v_ego_cluster_seen = hud_render_support.select_vehicle_speed(
      car_state.vEgo, car_state.vEgoCluster, self.v_ego_cluster_seen,
    )
    speed_conversion = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    self.speed = max(0.0, v_ego * speed_conversion)

    # Extended state
    self.ignore_limit_timer = car_state.ignoreLimitTimer
    self.accel = car_state.aEgo
    self.brake_pressed = car_state.brakePressed
    self.accel_pressed = car_state.gasPressed
    self.left_blinker = car_state.leftBlinker
    self.right_blinker = car_state.rightBlinker
    self.steer_angle = car_state.steeringAngleDeg
    self.left_blind_spot = car_state.leftBlindspot
    self.right_blind_spot = car_state.rightBlindspot

    self.autohold_state = car_state.autoHold
    self.fl = car_state.tpms.fl
    self.fr = car_state.tpms.fr
    self.rl = car_state.tpms.rl
    self.rr = car_state.tpms.rr
    self.nav_limit_speed = car_state.naviLimitSpeed

    self.stock_limit_speed = car_state.speedLimit if hasattr(car_state, 'speedLimit') else 0
    self.school_zone_active = bool(car_state.schoolZoneActive)
    self.speed_bump_distance = car_state.speedBumpDistance

    if device_state:
      self.wifi_state = device_state.networkStrength

    if gps_location:
      self.gps_bearing = gps_location.bearingDeg
      self.gps_vertical_accuracy = gps_location.verticalAccuracy
      self.gps_altitude = gps_location.altitude
      self.gps_horizontal_accuracy = gps_location.horizontalAccuracy
      self.gps_satellite_count = gps_location.satelliteCount

    if car_control:
      self.lat_active = car_control.latActive
      if hasattr(car_control, 'actuators'):
        self.steer_angle_target = car_control.actuators.steeringAngleDeg
        self.curvature = car_control.actuators.curvature if hasattr(car_control.actuators, 'curvature') else 0

    if car_params:
      self.long_control = car_params.openpilotLongitudinalControl

    self.steer_torque = car_state.steeringTorque if hasattr(car_state, 'steeringTorque') else 0

    self.nda_state = navi_data.active if sm.alive['naviData'] and ui_state.received_since_started('naviData') else 0
    self.cam_limit_active = self.nda_state > 0 and camera_limit_active(navi_data)
    if self.nda_state > 0:
      self.cam_type = navi_data.camType
      self.road_limit_speed = navi_data.roadLimitSpeed
      self.cam_limit_speed = navi_data.camLimitSpeed
      self.cam_limit_speed_left_dist = camera_limit_distance(navi_data)
      self.section_limit_speed = navi_data.sectionLimitSpeed
      self.section_left_dist = navi_data.sectionLeftDist

    if longitudinal_plan:
      self.traffic_state = longitudinal_plan.trafficState if hasattr(longitudinal_plan, 'trafficState') else 0

    if live_params:
      self.steer_ratio = live_params.steerRatio if hasattr(live_params, 'steerRatio') else 0

    if selfdrive_state:
      alert_size = selfdrive_state.alertSize if hasattr(selfdrive_state, 'alertSize') else 0
      self.hide_bottom_icons = alert_size != 0

    # Update icon indicator states
    self._update_icon_indicator_states()

  def _update_icon_indicator_states(self) -> None:
    # Upper indicators
    self._compass_indicator.set_rotation(self.gps_bearing)
    self._compass_indicator.set_opacity(0.8 if self.gps_satellite_count > 0 else 0.2)

    self._gps_indicator.set_opacity(0.8 if self.gps_satellite_count > 0 else 0.2)

    # WiFi indicator - update texture based on state
    self._wifi_indicator.set_texture(self._get_wifi_texture())
    self._wifi_indicator.set_opacity(0.8 if self.wifi_state > 0 else 0.2)

    # Bottom indicators
    self._wheel_indicator.set_texture(self._get_wheel_texture())
    self._wheel_indicator.set_rotation(-self.steer_angle)
    self._wheel_indicator.set_opacity(0.8)

    self._autohold_warning_indicator.set_opacity(0.8)
    self._autohold_active_indicator.set_opacity(0.8)

  def _get_wifi_texture(self) -> rl.Texture:
    if self.wifi_state == 1:
      return self.wifi_l_img
    elif self.wifi_state == 2:
      return self.wifi_m_img
    elif self.wifi_state == 3:
      return self.wifi_h_img
    return self.wifi_f_img

  def _get_wheel_texture(self) -> rl.Texture:
    if ui_state.status == UIStatus.BLINKER:
      return self.wheel_critical_img
    elif ui_state.status == UIStatus.STEERING:
      return self.wheel_blue_img
    elif ui_state.status in (UIStatus.ENGAGED, UIStatus.ACTIVE):
      return self.wheel_green_img
    return self.wheel_img

  def _render(self, rect: rl.Rectangle) -> None:
    # Draw the header background
    rl.draw_rectangle_gradient_v(
      int(rect.x),
      int(rect.y),
      int(rect.width),
      UIConfig.header_height,
      colors_alpha(rl.BLACK, 114),
      rl.BLANK,
    )

    if self.is_cruise_available:
      self._draw_set_speed(rect)

    self._draw_current_speed(rect)
    self._draw_upper_info(rect)
    self._draw_upper_icons(rect)

    if not self.hide_bottom_icons:
      self._draw_bottom_info(rect)
      self._draw_bottom_icons(rect)
      self._draw_tpms_distance(rect)

    self._draw_blinkers(rect)
    self._draw_blind_spot_detect(rect)
    self._draw_ignore_limit_timer(rect)

  def _draw_ignore_limit_timer(self, rect: rl.Rectangle) -> None:
    bar_width = int(rect.width * hud_render_support.ignore_limit_ratio(self.ignore_limit_timer))
    if bar_width > 0:
      bar_x = rect.x + (rect.width - bar_width) / 2
      rl.draw_rectangle(int(bar_x), int(rect.y), bar_width, 10, colors_alpha(Colors.ORANGE, 150))

  def _draw_upper_icons(self, rect: rl.Rectangle) -> None:
    chestnut_state = ui_state.chestnut_state
    nav = ui_state.chestnut_nav
    texture, opacity = (self.chestnut_nav_gray_img if nav else self.chestnut_img), 0.2
    if chestnut_state in (ChestnutState.READY, ChestnutState.ACTIVE):
      texture, opacity = (self.chestnut_nav_green_img if nav else self.chestnut_green_img), 0.8
    elif chestnut_state in (ChestnutState.UNCOMPILED, ChestnutState.FAILED):
      texture, opacity = (self.chestnut_nav_orange_img if nav else self.chestnut_orange_img), 0.8
    elif chestnut_state == ChestnutState.LOADING:
      opacity = 0.35 + 0.65 * (0.5 - 0.5 * math.cos(rl.get_time() * 6.0))
    self._chestnut_indicator.set_texture(texture)
    self._chestnut_indicator.set_opacity(opacity)

    icon_size = UIConfig.icon_size
    button_size = UIConfig.button_size
    right_edge = rect.x + rect.width - UIConfig.border_size
    start_x = right_edge - (len(self._upper_indicators) - 0.5) * button_size
    y = rect.y + (icon_size / 2) + (UIConfig.border_size * 2)

    self._upper_indicators.render_horizontal(start_x, y, button_size - icon_size)

  def _draw_bottom_icons(self, rect: rl.Rectangle) -> None:
    icon_size = UIConfig.icon_size
    y = rect.y + rect.height - (UIConfig.border_size * 3) - icon_size / 2

    # Left side indicators (driver monitoring, steering wheel)
    wheel_x = rect.x + (icon_size * 2.2)

    # Render steering wheel indicator first
    self._wheel_indicator.set_rect(rl.Rectangle(
      wheel_x - icon_size / 2,
      y - icon_size / 2 + 20,
      icon_size,
      icon_size
    ))
    self._wheel_indicator.render()

    # Draw steering gradient border on top
    self._draw_steer_gradient_border(wheel_x, y + 20, icon_size, self.steer_angle)

    # Draw steering angle text
    sa_color = self._get_color_for_angle(self.steer_angle)
    sat_color = self._get_color_for_angle(self.steer_angle_target)
    sa_str = f"R {abs(self.steer_angle):.1f} °"
    sat_str = f"T {abs(self.steer_angle_target):.1f} °"
    self._draw_text(wheel_x, y + icon_size / 2 + 50, sa_str, FontSizes.info_text, sa_color)
    self._draw_text(wheel_x, y + icon_size / 2 + 75, sat_str, FontSizes.info_text, sat_color)

    # Right side icons (gas, brake/autohold)
    # Brake/Autohold
    brake_x = rect.x + rect.width - (icon_size * 3.7)
    gas_x = brake_x + UIConfig.button_size

    if self.autohold_state >= 1:
      autohold_indicator = self._autohold_warning_indicator if self.autohold_state > 1 else self._autohold_active_indicator
      autohold_indicator.set_rect(rl.Rectangle(
        brake_x - icon_size / 2,
        y - icon_size / 2,
        icon_size,
        icon_size
      ))
      autohold_indicator.render()
    else:
      brake_indicator = self._brake_indicator if self.brake_pressed else self._brake_idle_indicator
      brake_indicator.set_rect(rl.Rectangle(
        brake_x - icon_size / 2,
        y - icon_size / 2,
        icon_size,
        icon_size
      ))
      brake_indicator.render()

    accel_indicator = self._accel_indicator if self.accel_pressed else self._accel_idle_indicator
    accel_indicator.set_rect(rl.Rectangle(
      gas_x - icon_size / 2,
      y - icon_size / 2,
      icon_size,
      icon_size
    ))
    accel_indicator.render()

  def _draw_set_speed(self, rect: rl.Rectangle) -> None:
    # Determine speed color
    limit_speed = self._get_current_limit_speed()
    max_color = colors_alpha(rl.WHITE, 200)
    speed_color = colors_alpha(rl.WHITE, 200)

    if self.is_cruise_set:
      speed_color = rl.WHITE
      if ui_state.status == UIStatus.ENGAGED:
        max_color = Colors.ENGAGED
      elif ui_state.status == UIStatus.DISENGAGED:
        max_color = Colors.DISENGAGED
      elif ui_state.status == UIStatus.OVERRIDE:
        max_color = Colors.OVERRIDE

      # Color based on speed limit
      if limit_speed > 0 and ui_state.status != UIStatus.DISENGAGED and ui_state.status != UIStatus.OVERRIDE:
        warning = hud_render_support.speed_limit_warning_level(self.set_speed, limit_speed)
        speed_color = (rl.WHITE, Colors.AMBER, Colors.ORANGE, Colors.RED)[warning]

    # Max speed box with background
    max_speed_box_bg = rl.Rectangle(rect.x + 30, rect.y + 45, 170, 170)
    rl.draw_rectangle_rounded(max_speed_box_bg, 0.186, 10, colors_alpha(rl.BLACK, 166))

    max_speed_box = rl.Rectangle(max_speed_box_bg.x + 5, max_speed_box_bg.y + 5, 160, 160)
    rl.draw_rectangle_rounded_lines_ex(max_speed_box, 0.186, 10, 2, colors_alpha(rl.WHITE, 200))

    # MAX text
    max_text = "MAX"
    self._draw_text(
      max_speed_box.x + max_speed_box.width / 2,
      max_speed_box.y + 30,
      max_text,
      FontSizes.middle,
      max_color
    )

    # Keep the speed comparison in km/h and convert only the displayed MAX and SET values.
    speed_unit = 1.0 if ui_state.is_metric else hud_render_support.KM_TO_MILE
    max_speed_text = CRUISE_DISABLED_CHAR if not self.is_cruise_set else str(round(self.set_speed * speed_unit))
    self._draw_text(
      max_speed_box.x + max_speed_box.width / 2,
      max_speed_box.y + 100,
      max_speed_text,
      FontSizes.big,
      speed_color
    )

    # SET speed box with background (only if NDA or stock limit is active)
    if self.nda_state > 0 or self.stock_limit_speed > 0:
      set_speed_box_bg = rl.Rectangle(rect.x + 30, rect.y + 45 + 170, 170, 170)
      rl.draw_rectangle_rounded(set_speed_box_bg, 0.186, 10, colors_alpha(rl.BLACK, 166))

      set_speed_box = rl.Rectangle(set_speed_box_bg.x + 5, set_speed_box_bg.y + 5, 160, 160)
      rl.draw_rectangle_rounded_lines_ex(set_speed_box, 0.186, 10, 2, colors_alpha(rl.WHITE, 200))

      # SET text
      set_text = "SET"
      self._draw_text(
        set_speed_box.x + set_speed_box.width / 2,
        set_speed_box.y + 30,
        set_text,
        FontSizes.middle,
        max_color
      )

      # SET speed value (apply_speed)
      set_speed_text = CRUISE_DISABLED_CHAR if not self.is_cruise_set else str(round(self.apply_speed * speed_unit))
      self._draw_text(
        set_speed_box.x + set_speed_box.width / 2,
        set_speed_box.y + 100,
        set_speed_text,
        FontSizes.big,
        speed_color,
      )

    # Traffic box with background
    traffic_box_bg = rl.Rectangle(rect.x + 200, rect.y + 45, 95, 170)
    rl.draw_rectangle_rounded(traffic_box_bg, 0.35, 10, colors_alpha(rl.BLACK, 166))

    traffic_box = rl.Rectangle(traffic_box_bg.x + 5, traffic_box_bg.y + 5, 85, 160)
    rl.draw_rectangle_rounded_lines_ex(traffic_box, 0.35, 10, 2, colors_alpha(rl.WHITE, 200))

    # Traffic light
    traffic_w = 77
    traffic_h = 154
    traffic_x = traffic_box.x + (traffic_box.width - traffic_w) / 2
    traffic_y = traffic_box.y + (traffic_box.height - traffic_h) / 2
    traffic_center_y = traffic_y + traffic_h / 2

    traffic_index = hud_render_support.traffic_light_index(self.traffic_state)
    traffic = (self.traffic_off_img, self.traffic_red_img, self.traffic_green_img)[traffic_index]

    rl.draw_texture_pro(
      traffic,
      rl.Rectangle(0, 0, traffic_w, traffic_h),
      rl.Rectangle(traffic_x, traffic_y, traffic_w, traffic_h),
      rl.Vector2(0, 0), 0, rl.WHITE
    )

    section_active = self.nda_state > 0 and self.section_limit_speed > 0 and self.section_left_dist > 0

    # Draw speed limit sign
    if limit_speed > 0:
      radius = 60
      outer_radius = radius + 15

      center_x = traffic_x + traffic_w + 20 + outer_radius
      center_y = traffic_y + traffic_h / 2

      # Draw circles for sign
      rl.draw_circle(int(center_x), int(center_y), outer_radius, rl.WHITE)
      rl.draw_circle(int(center_x), int(center_y), outer_radius - 1, Colors.RED)
      rl.draw_circle(int(center_x), int(center_y), radius, rl.WHITE)

      # Draw speed number
      limit_speed_text = str(int(limit_speed))
      self._draw_text(
        center_x,
        center_y,
        limit_speed_text,
        FontSizes.big,
        rl.BLACK
      )

      # Draw distance if available
      left_dist = 0
      if section_active:
        left_dist = self.section_left_dist
      elif self.cam_limit_active:
        left_dist = self.cam_limit_speed_left_dist

      if left_dist > 0:
        text = hud_render_support.format_speed_limit_distance(left_dist)
        self._draw_speed_sign_badge(
          center_x, center_y - outer_radius, outer_radius * 2, text, Colors.RED, self._font_bold,
        )

    # Road sign
    sign_size = 150
    sign_center_x = traffic_x + 250 + sign_size / 2
    sign_y = traffic_center_y - sign_size / 2
    advisory_speed = limit_speed if self.cam_limit_active or section_active else 0
    navi_bump = self.cam_limit_active and self.cam_type == ROAD_EVENT.speed_bump
    icon, label = hud_render_support.sdi_sign(
      speed_bump=self.speed_bump_distance > 0 or navi_bump,
      school_zone=self.school_zone_active or (self.nda_state > 0 and self.cam_type == ROAD_EVENT.school_zone_start),
      speed_camera=section_active or self.cam_limit_active,
      cam_type=self.cam_type, section_active=section_active, limit_speed=advisory_speed,
    )
    if icon:
      texture = self.sdi_icons[icon]
      scale = sign_size / max(texture.width, texture.height)
      width, height = texture.width * scale, texture.height * scale
      rl.draw_texture_pro(
        texture, rl.Rectangle(0, 0, texture.width, texture.height),
        rl.Rectangle(sign_center_x - width / 2, traffic_center_y - height / 2, width, height),
        rl.Vector2(0, 0), 0, rl.WHITE
      )
      if icon in ("speed_camera_limit", "speed_signal_camera"):
        self._draw_text(sign_center_x, sign_y + sign_size * 0.55, str(round(advisory_speed)), FontSizes.big, rl.BLACK)
    if label:
      badge_color = rl.Color(*hud_render_support.SPEED_CAMERA_BADGE_RGB, 255)
      self._draw_speed_sign_badge(sign_center_x, sign_y, sign_size, label, badge_color, gui_app.fallback_font("ko"),
                                  centered=icon is None)

  @staticmethod
  def _draw_speed_sign_badge(center_x: float, top: float, size: float, label: str, color: rl.Color, font: rl.Font,
                             *, centered: bool = False) -> None:
    x, y, width, height = hud_render_support.speed_sign_badge_bounds(center_x, top, size)
    if centered:
      y = top + (size - height) / 2
    rl.draw_rectangle_rounded(rl.Rectangle(x, y, width, height), 0.18, 6, color)

    font_size = round(height * 0.65)
    text_size = measure_text_cached(font, label, font_size)
    max_text_width = width * 0.9
    if text_size.x > max_text_width:
      font_size = max(1, math.floor(font_size * max_text_width / text_size.x))
      text_size = measure_text_cached(font, label, font_size)
    position = rl.Vector2(center_x - text_size.x / 2, y + (height - text_size.y) / 2)
    rl.draw_text_ex(font, label, position, font_size, 0, rl.WHITE)

  def _get_current_limit_speed(self) -> float:
    if self.nda_state > 0:
      if self.section_limit_speed > 0 and self.section_left_dist > 0:
        return self.section_limit_speed
      elif self.cam_limit_active:
        return self.cam_limit_speed
      else:
        return self.road_limit_speed
    elif self.stock_limit_speed > 0:
      return self.stock_limit_speed
    elif self.nav_limit_speed > 0:
      return self.nav_limit_speed
    return 0

  def _draw_current_speed(self, rect: rl.Rectangle) -> None:
    speed_color = rl.Color(*hud_render_support.current_speed_color(self.accel), 255)
    speed_text = str(round(self.speed))
    center_x = rect.x + rect.width / 2

    y_center_speed = 130

    self._draw_text_with_outline(
      center_x,
      y_center_speed,
      speed_text,
      FontSizes.current_speed,
      speed_color,
    )

    y_bottom_speed = y_center_speed + FontSizes.current_speed / 2
    y_padding_gap = 10
    y_center_unit = y_bottom_speed + y_padding_gap

    unit_text = "km/h" if ui_state.is_metric else "mph"
    self._draw_text_with_outline(
      center_x,
      y_center_unit,
      unit_text,
      FontSizes.speed_unit,
      Colors.LIGHT_ORANGE,
    )

  def _draw_upper_info(self, rect: rl.Rectangle) -> None:
    x = rect.x + UIConfig.border_size * 2
    y = rect.y + 20

    # Upper left - Car name
    car_name = self.params.get("CarName") or ""

    self._draw_text_with_background(
      x=x,
      y=y,
      text=car_name,
      font_size=FontSizes.info_text,
      text_color=colors_alpha(rl.WHITE, 200),
      alignment="L"
    )

    # Settings badges
    x = rect.x + 400
    badges = []

    if self.nda_state > 0:
      badges.append("NDA")
    elif self.stock_limit_speed > 0:
      badges.append("Stock")

    if self.params.get_bool("CameraSccEnable"):
      badges.append("CamScc")

    if self.params.get_bool("IsHda2"):
      badges.append("HDA2")

    if self.params.get_bool("AlphaLongitudinalEnabled"):
      badges.append("Long")

    if self.params.get_bool("RadarTrackEnable"):
      badges.append("Radar")

    for badge in badges:
      self._draw_text_with_background(
        x=x,
        y=y,
        text=badge,
        font_size=FontSizes.info_text,
        text_color=Colors.LIME,
        alignment="L"
      )

      badge_width = measure_text_cached(self._font_bold, badge, FontSizes.info_text).x
      x += badge_width + 30

    x = rect.x + rect.width - UIConfig.border_size * 2
    y = rect.y + 20

    # Upper right - GPS info
    if self.gps_satellite_count == 0:
      gps_text = "No GPS Signal"
    else:
      alt_str = "--" if self.gps_vertical_accuracy == 0 or self.gps_vertical_accuracy > 100 else f"{self.gps_altitude:.1f} m"
      acc_str = "--" if self.gps_horizontal_accuracy == 0 or self.gps_horizontal_accuracy > 100 else f"{self.gps_horizontal_accuracy:.1f} m"
      gps_text = f"Alt({alt_str}) Acc({acc_str}) Sat({self.gps_satellite_count})"

    self._draw_text_with_background(
      x=x,
      y=y,
      text=gps_text,
      font_size=FontSizes.info_text,
      text_color=colors_alpha(rl.WHITE, 200),
      alignment="R"
    )

  def _draw_bottom_info(self, rect: rl.Rectangle) -> None:
    # Bottom left - date
    x = rect.x + UIConfig.border_size * 2
    y = rect.y + rect.height - 20
    date_str = datetime.now().strftime("%Y-%m-%d")
    self._draw_text_with_background(
      x=x,
      y=y,
      text=date_str,
      font_size=FontSizes.info_text,
      text_color=colors_alpha(rl.WHITE, 200),
      alignment="L"
    )

    # Steering Angle info
    x = rect.x + 400
    steer_info = f"SteerRatio({self.steer_ratio:.1f}) Torque({abs(self.steer_torque):.1f}) Curvature({abs(self.curvature):.3f})"
    self._draw_text_with_background(
      x=x,
      y=y,
      text=steer_info,
      font_size=FontSizes.info_text,
      text_color=colors_alpha(rl.WHITE, 200),
      alignment="L"
    )

    # Bottom right - version info
    x = rect.x + rect.width - UIConfig.border_size * 2
    version = self.params.get("UpdaterCurrentDescription") or ""
    self._draw_text_with_background(
      x=x,
      y=y,
      text=version,
      font_size=FontSizes.info_text,
      text_color=colors_alpha(rl.WHITE, 200),
      alignment="R"
    )

  def _draw_tpms_distance(self, rect: rl.Rectangle) -> None:
    tpms_w = 160
    tpms_h = 208
    tpms_x = rect.x + rect.width - tpms_w - UIConfig.border_size
    tpms_y = rect.y + rect.height - tpms_h - UIConfig.border_size * 2

    # Draw TPMS background image
    rl.draw_texture_pro(
      self.tpms_img,
      rl.Rectangle(0, 0, tpms_w, tpms_h),
      rl.Rectangle(tpms_x, tpms_y, tpms_w, tpms_h),
      rl.Vector2(0, 0), 0, colors_alpha(rl.WHITE, 200)
    )

    for pressure, x, y in ((self.fl, 28, 43), (self.fr, 136, 43), (self.rl, 28, 158), (self.rr, 136, 158)):
      value, low = hud_render_support.tpms_reading(pressure)
      color = Colors.ORANGE if value == "--" else Colors.RED if low else rl.BLACK
      self._draw_text(tpms_x + x, tpms_y + y, value, FontSizes.info_text, color)

    personality = ui_state.personality_param
    if ui_state.received_since_started('selfdriveState') and ui_state.sm.alive['selfdriveState']:
      personality = ui_state.sm['selfdriveState'].personality.raw
    # The stacked icons extend farther below their origin, so offset it up within the slot above TPMS.
    self._long_indicator.draw(tpms_x + tpms_w / 2, tpms_y - 165, personality + 1,
                              disengaged=float(ui_state.status == UIStatus.DISENGAGED))

  def _get_color_for_angle(self, angle: float) -> rl.Color:
    abs_angle = abs(angle)
    if abs_angle > 360:
      return Colors.DARK_RED
    elif abs_angle > 240:
      return Colors.RED
    elif abs_angle > 120:
      return Colors.ORANGE
    return Colors.LIME

  def _draw_blinkers(self, rect: rl.Rectangle) -> None:
    blinker_state = (self.left_blinker, self.right_blinker)
    current_time = rl.get_time() * 1000  # Convert to ms
    if blinker_state != self._blinker_state:
      self._blinker_state = blinker_state
      self._blink_start_time = current_time

    if not any(blinker_state):
      return

    # Use one elapsed-time phase so hazards sweep outward in sync at any frame rate.
    phase = (current_time - self._blink_start_time) % BLINK_PERIOD_MS
    sweep_duration = BLINK_PERIOD_MS / 2
    if phase >= sweep_duration:
      return
    blink_index = int(phase / sweep_duration * BLINKER_DRAW_COUNT)

    # Draw blinker images
    center_x = rect.x + rect.width / 2
    y = rect.y + (rect.height - 200) / 2
    blinker_width = 200
    blinker_height = 200
    alpha_base = 0.8

    for active, direction, blinker_img in (
      (self.left_blinker, -1, self.turnsignal_l_img),
      (self.right_blinker, 1, self.turnsignal_r_img),
    ):
      if not active:
        continue
      x = center_x - blinker_width if direction == -1 else center_x

      # Fade on both sides of the moving highlight so the arrows sweep instead of filling in.
      for i in range(BLINKER_DRAW_COUNT):
        distance = abs(blink_index - i)
        alpha = alpha_base if distance == 0 else alpha_base / (distance * 2)

        if alpha > 0.05:
          x_pos = x + int(i * blinker_width * 0.6 * direction)
          color = colors_alpha(rl.WHITE, int(alpha * 255))

          rl.draw_texture_pro(
            blinker_img,
            rl.Rectangle(0, 0, blinker_img.width, blinker_img.height),
            rl.Rectangle(x_pos, y, blinker_width, blinker_height),
            rl.Vector2(0, 0), 0, color
          )

  def _draw_blind_spot_detect(self, rect: rl.Rectangle) -> None:
    blinder_w = 184
    blinder_h = 200

    center_y = rect.y + rect.height / 2
    y_pos = center_y - blinder_h / 2

    segment_width = rect.width / 5

    if self.left_blind_spot:
      x_pos = rect.x + segment_width * 1.5 - blinder_w / 2

      rl.draw_texture_pro(
        self.blind_spot_left_img,
        rl.Rectangle(0, 0, blinder_w, blinder_h),
        rl.Rectangle(x_pos, y_pos, blinder_w, blinder_h),
        rl.Vector2(0, 0), 0, rl.WHITE
      )

    if self.right_blind_spot:
      x_pos = rect.x + segment_width * 3.5 - blinder_w / 2

      rl.draw_texture_pro(
        self.blind_spot_right_img,
        rl.Rectangle(0, 0, blinder_w, blinder_h),
        rl.Rectangle(x_pos, y_pos, blinder_w, blinder_h),
        rl.Vector2(0, 0), 0, rl.WHITE
      )

  # ----------------- helper function -----------------
  def _draw_text(self, x: float, y: float, text: str, font_size: int, text_color: rl.Color,
                 alignment: str = "C") -> None:
    text_size = measure_text_cached(self._font_bold, text, font_size)

    if alignment == "L":
      draw_x = x
    elif alignment == "R":
      draw_x = x - text_size.x
    else:  # alignment == "C":
      draw_x = x - text_size.x / 2

    rl.draw_text_ex(
      self._font_bold,
      text,
      rl.Vector2(draw_x, y - text_size.y / 2),
      font_size,
      0,
      text_color
    )

  def _draw_text_with_background(self, x: float, y: float, text: str, font_size: int, text_color: rl.Color,
                                 alignment: str = "C") -> None:
    text_size = measure_text_cached(self._font_bold, text, font_size)
    text_width = text_size.x
    text_height = text_size.y

    padding_x: int = 10
    padding_y: int = 4

    bg_width = text_width + (padding_x * 2)
    bg_height = text_height + (padding_y * 2)

    if alignment == "L":
      bg_x = x - padding_x
    elif alignment == "R":
      bg_x = x - bg_width + padding_x
    else:  # alignment == "C":
      bg_x = x - bg_width / 2

    bg_y = y - (bg_height / 2)

    corner_radius: float = 0.5
    segments: int = 10
    bg_color = colors_alpha(rl.BLACK, 166)
    rl.draw_rectangle_rounded(
      rl.Rectangle(bg_x, bg_y, bg_width, bg_height),
      corner_radius,
      segments,
      bg_color
    )

    self._draw_text(x, y, text, font_size, text_color, alignment)

  def _draw_text_with_outline(self, x: float, y: float, text: str, font_size: int, text_color: rl.Color,
                              alignment: str = "C") -> None:
    text_size = measure_text_cached(self._font_bold, text, font_size)

    if alignment == "L":
      draw_x = x
    elif alignment == "R":
      draw_x = x - text_size.x
    else:  # alignment == "C":
      draw_x = x - text_size.x / 2

    draw_y = y - text_size.y / 2

    outline_thickness: int = 2
    offsets = [
      (-outline_thickness, -outline_thickness),
      (0, -outline_thickness),
      (outline_thickness, -outline_thickness),
      (-outline_thickness, 0),
      (outline_thickness, 0),
      (-outline_thickness, outline_thickness),
      (0, outline_thickness),
      (outline_thickness, outline_thickness),
    ]

    outline_color = colors_alpha(rl.BLACK, 166)
    for offset_x, offset_y in offsets:
      rl.draw_text_ex(
        self._font_bold,
        text,
        rl.Vector2(draw_x + offset_x, draw_y + offset_y),
        font_size,
        0,
        outline_color
      )

    rl.draw_text_ex(
      self._font_bold,
      text,
      rl.Vector2(draw_x, draw_y),
      font_size,
      0,
      text_color
    )

  def _draw_steer_gradient_border(self, center_x: float, center_y: float, icon_size: float, angle: float) -> None:
    if angle == 0:
      return

    border_thickness = 10
    radius = icon_size / 2
    adjusted_radius = radius + border_thickness / 2
    segments = 60
    abs_angle = abs(angle)
    angle_range = min(abs_angle, 360)
    start_angle_deg = 90

    for i in range(segments):
      segment_angle = (angle_range / segments) * i
      next_segment_angle = (angle_range / segments) * (i + 1)
      progress = segment_angle / 360.0

      if progress < 0.33:
        t = progress / 0.33
        color = rl.Color(int(120 + (255 - 120) * t), int(255 - (255 - 149) * t), int(120 - 120 * t), 200)
      elif progress < 0.67:
        t = (progress - 0.33) / 0.34
        color = rl.Color(255, int(149 - (149 - 34) * t), int(0 + (49 - 0) * t), 200)
      else:
        color = colors_alpha(Colors.RED, 200)

      if angle > 0:
        current_angle = start_angle_deg + segment_angle
        next_angle = start_angle_deg + next_segment_angle
      else:
        current_angle = start_angle_deg - segment_angle
        next_angle = start_angle_deg - next_segment_angle

      current_rad = math.radians(current_angle)
      next_rad = math.radians(next_angle)
      start_x = center_x + math.cos(current_rad) * adjusted_radius
      start_y = center_y - math.sin(current_rad) * adjusted_radius
      end_x = center_x + math.cos(next_rad) * adjusted_radius
      end_y = center_y - math.sin(next_rad) * adjusted_radius

      rl.draw_line_ex(rl.Vector2(start_x, start_y), rl.Vector2(end_x, end_y), border_thickness, color)

    if abs_angle > 360:
      extra_angle = abs_angle - 360
      extra_segments = int((extra_angle / 360) * segments)

      for i in range(extra_segments):
        segment_angle = 360 + (extra_angle / extra_segments) * i
        next_segment_angle = 360 + (extra_angle / extra_segments) * (i + 1)

        if angle > 0:
          current_angle = start_angle_deg + segment_angle
          next_angle = start_angle_deg + next_segment_angle
        else:
          current_angle = start_angle_deg - segment_angle
          next_angle = start_angle_deg - next_segment_angle

        current_rad = math.radians(current_angle)
        next_rad = math.radians(next_angle)
        start_x = center_x + math.cos(current_rad) * adjusted_radius
        start_y = center_y - math.sin(current_rad) * adjusted_radius
        end_x = center_x + math.cos(next_rad) * adjusted_radius
        end_y = center_y - math.sin(next_rad) * adjusted_radius

        rl.draw_line_ex(rl.Vector2(start_x, start_y), rl.Vector2(end_x, end_y), border_thickness,
                        colors_alpha(Colors.DARK_RED, 200))

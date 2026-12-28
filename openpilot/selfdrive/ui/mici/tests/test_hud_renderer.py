import unittest
from unittest.mock import Mock, patch

import raylib_nb as rl

from openpilot.common.testing import mutable_stub, stub
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.selfdrive import hud_render_support
from openpilot.selfdrive.ui.mici.onroad import left_column_rect
from openpilot.selfdrive.ui.mici.onroad import hud_renderer as hud
from openpilot.selfdrive.ui.ui_state import ChestnutState, UIState, UIStatus


class FakeSubMaster(dict):
  pass


class TestHudRenderer(unittest.TestCase):
  def setUp(self):
    self.ui_state = mutable_stub(is_metric=False, status=UIStatus.ACTIVE, started=True, engaged=True,
                                 started_frame=0, cluster_enabled=False, cluster_connected=False,
                                 chestnut_state=ChestnutState.ACTIVE, chestnut_nav=False,
                                 received_since_started=lambda service: True)
    state_patch = patch.object(hud, 'ui_state', self.ui_state)
    state_patch.start()
    self.addCleanup(state_patch.stop)
    time_patch = patch.object(rl, 'get_time', return_value=100.0)
    self.clock = time_patch.start()
    self.addCleanup(time_patch.stop)
    translation_patch = patch.object(hud, 'tr', side_effect=lambda text: text)
    translation_patch.start()
    self.addCleanup(translation_patch.stop)
    self.disengaged_weight = 0.0

    self.renderer = hud.HudRenderer.__new__(hud.HudRenderer)
    self.renderer._status = stub(
      weight=lambda status: self.disengaged_weight if status == UIStatus.DISENGAGED else 0.0)
    self.renderer.set_speed = hud_render_support.SET_SPEED_NA
    self.renderer.cruise_speed = 100.0
    self.renderer.apply_speed = 90.0
    self.renderer.v_ego_cluster_seen = False
    self.renderer._set_speed_alpha_filter = FirstOrderFilter(0.0, 0.1, 1 / 60)
    self.renderer._set_speed_alpha = 0.0
    self.renderer._chestnut_alpha_filter = FirstOrderFilter(0.0, 0.1, 1 / 60)
    self.renderer._chestnut = stub(width=48, height=35)
    self.renderer._chestnut_green = stub(width=48, height=35)
    self.renderer._chestnut_orange = stub(width=60, height=35)
    self.renderer._chestnut_nav_gray = stub(width=48, height=35)
    self.renderer._chestnut_nav_green = stub(width=48, height=35)
    self.renderer._chestnut_nav_orange = stub(width=60, height=35)
    self.renderer._wheel = stub(width=50, height=50)
    self.renderer._wheel_blue = stub(width=50, height=50)
    self.renderer._wheel_green = stub(width=50, height=50)
    self.renderer._wheel_critical = stub(width=50, height=50)
    self.renderer._exclamation_point = stub(width=9, height=44)
    self.renderer._wheel_alpha_filter = FirstOrderFilter(0, 0.1, 1 / 60)
    self.renderer._show_wheel_critical = False
    self.renderer._can_draw_top_icons = True
    self.renderer.is_cruise_set = True
    self.renderer.nda_state = 1
    self.renderer.stock_limit_speed = 0.0
    self.renderer._draw_text = Mock()
    self.rect = rl.Rectangle(0, 0, 200, 600)

    self.draws = {}
    for name in ('draw_rectangle_rounded', 'draw_rectangle_rounded_lines_ex', 'draw_texture_ex', 'draw_texture_pro'):
      draw_patch = patch.object(rl, name)
      self.draws[name] = draw_patch.start()
      self.addCleanup(draw_patch.stop)

  def test_imperial_speed_does_not_reconvert_state_every_frame(self):
    car_state = stub(vCruiseCluster=100.0, vCruise=90.0, vEgoCluster=20.0, vEgo=20.0,
                     aEgo=0.5, speedLimit=100.0, ignoreLimitTimer=0.0)
    selfdrive_state = stub(enabled=True)
    self.ui_state.sm = FakeSubMaster(carState=car_state, selfdriveState=selfdrive_state,
                                    naviData=stub(active=1), longitudinalPlan=stub(trafficState=2))
    self.ui_state.sm.recv_frame = {'carState': 1}
    self.renderer._update_state()
    self.assertEqual(self.renderer.set_speed, 100.0)
    self.assertEqual(self.renderer.cruise_speed, 100.0)
    self.assertEqual(self.renderer.apply_speed, 90.0)
    self.clock.return_value = 101.0
    self.renderer._update_state()
    self.assertEqual(self.renderer.set_speed, 100.0)
    self.assertEqual(self.renderer.cruise_speed, 100.0)
    self.assertEqual(self.renderer.apply_speed, 90.0)

  def test_speed_icons_hide_only_while_cluster_is_connected(self):
    self.renderer._set_speed_alpha_filter.x = 1.0
    self.renderer._set_speed_alpha = 1.0
    self.renderer._can_draw_top_icons = False
    for _ in range(60):
      self.renderer._draw_set_speed(self.rect)
    self.assertLess(self.renderer._set_speed_alpha_filter.x, 1e-2)
    self.assertFalse(self.renderer.drawing_top_icons())

    self.renderer._can_draw_top_icons = True
    self.renderer._set_speed_alpha_filter.x = 1.0
    self.renderer._set_speed_alpha = 1.0
    self.ui_state.cluster_enabled = True
    self.renderer._draw_set_speed(self.rect)
    self.assertTrue(self.renderer.drawing_top_icons())

    self.ui_state.cluster_connected = True
    self.renderer._draw_text.reset_mock()
    self.renderer._draw_set_speed(self.rect)
    self.assertLess(self.renderer._set_speed_alpha_filter.x, 1.0)
    self.assertFalse(self.renderer.drawing_top_icons())
    self.renderer._draw_text.assert_not_called()

    self.ui_state.cluster_connected = False
    self.renderer._draw_set_speed(self.rect)
    self.assertTrue(self.renderer.drawing_top_icons())

  def test_wheel_and_traffic_icons_return_on_disconnect(self):
    for name in ("_draw_current_speed", "_draw_borders", "_draw_set_speed", "_draw_ignore_limit_timer", "_draw_model_source",
                 "_draw_traffic_light", "_draw_steering_wheel"):
      setattr(self.renderer, name, Mock())
    self.ui_state.cluster_enabled = True
    self.renderer._render(self.rect)
    self.ui_state.cluster_connected = True
    self.renderer._render(self.rect)
    self.renderer._draw_traffic_light.assert_called_once()
    self.renderer._draw_steering_wheel.assert_called_once()
    self.ui_state.cluster_connected = False
    self.renderer._render(self.rect)
    self.assertEqual(self.renderer._draw_traffic_light.call_count, 2)
    self.assertEqual(self.renderer._draw_steering_wheel.call_count, 2)

  def test_current_speed_and_unit_hide_only_while_cluster_is_connected(self):
    self.renderer.speed = 45.0
    self.renderer.accel = 0.0
    self.renderer._font_bold = object()
    self.renderer._font_medium = object()
    self.ui_state.cluster_enabled = True

    with (patch.object(rl, 'draw_text_ex') as draw_text,
          patch.object(hud, 'measure_text_cached', return_value=rl.Vector2(40, 20))):
      for cluster_connected, expected_text in ((False, ['45', 'mph']), (True, []), (False, ['45', 'mph'])):
        with self.subTest(cluster_connected=cluster_connected):
          self.ui_state.cluster_connected = cluster_connected
          draw_text.reset_mock()
          self.renderer._draw_current_speed(self.rect)
          self.assertEqual([call.args[1] for call in draw_text.call_args_list], expected_text)

  def test_speed_boxes_convert_display_values_and_apply_fade_alpha(self):
    self.renderer._set_speed_alpha_filter.x = 0.5
    self.renderer._draw_set_speed(self.rect)
    texts = self.renderer._draw_text.call_args_list
    self.assertEqual([call.args[2] for call in texts], ['MAX', '62', 'SET', '56'])
    alpha = self.renderer._set_speed_alpha
    self.assertGreater(alpha, 0.0)
    self.assertLess(alpha, 1.0)
    self.assertTrue(all(call.args[4].a == round(255 * alpha) for call in texts))
    for call in self.draws['draw_rectangle_rounded'].call_args_list:
      self.assertEqual(call.args[-1].a, round(100 * alpha))
    for call in self.draws['draw_rectangle_rounded_lines_ex'].call_args_list:
      self.assertEqual(call.args[-1].a, round(200 * alpha))
    self.assertEqual(self.renderer.cruise_speed, 100.0)
    self.assertEqual(self.renderer.apply_speed, 90.0)

  def test_speed_and_chestnut_stay_visible_after_a_few_seconds(self):
    self.renderer._draw_set_speed(self.rect)
    speed_alpha = self.renderer._set_speed_alpha
    self.renderer._draw_model_source(self.rect)
    self.assertIs(self.draws['draw_texture_ex'].call_args.args[0], self.renderer._chestnut_green)
    active_alpha = self.renderer._chestnut_alpha_filter.x
    self.clock.return_value = 104.0
    self.renderer._draw_set_speed(self.rect)
    self.assertGreater(self.renderer._set_speed_alpha, speed_alpha)
    self.renderer._draw_model_source(self.rect)
    self.assertGreater(self.renderer._chestnut_alpha_filter.x, active_alpha)

    self.ui_state.chestnut_state = ChestnutState.FAILED
    self.renderer._draw_model_source(self.rect)
    self.assertIs(self.draws['draw_texture_ex'].call_args.args[0], self.renderer._chestnut_orange)
    self.ui_state.chestnut_state = ChestnutState.LOADING
    self.renderer._draw_model_source(self.rect)
    loading_alpha = self.renderer._chestnut_alpha_filter.x
    self.clock.return_value = 110.0
    self.renderer._draw_model_source(self.rect)
    self.assertGreater(self.renderer._chestnut_alpha_filter.x, loading_alpha)

    self.ui_state.chestnut_state = ChestnutState.DISCONNECTED
    loading_alpha = self.renderer._chestnut_alpha_filter.x
    self.draws['draw_texture_ex'].reset_mock()
    self.renderer._draw_model_source(self.rect)
    self.assertLess(self.renderer._chestnut_alpha_filter.x, loading_alpha)
    self.draws['draw_texture_ex'].assert_not_called()

  def test_chestnut_icon_tracks_the_loaded_model(self):
    state = object.__new__(UIState)
    state.started = True
    state.status = UIStatus.ACTIVE
    state.nav_model_enabled = False
    renderer = self.renderer
    with patch.object(hud, 'ui_state', state):
      for status, prep, active, expected in (
        (ChestnutState.LOADING, 'prepared', None, renderer._chestnut),
        (ChestnutState.LOADING, 'ready', None, renderer._chestnut),
        (ChestnutState.LOADING, 'loading', None, renderer._chestnut_nav_gray),
        (ChestnutState.LOADING, 'ready', True, renderer._chestnut_nav_gray),
        (ChestnutState.ACTIVE, 'ready', True, renderer._chestnut_nav_green),
        (ChestnutState.FAILED, 'ready', False, renderer._chestnut_nav_orange),
        (ChestnutState.FAILED, 'load_failed', False, renderer._chestnut_nav_orange),
        (ChestnutState.ACTIVE, 'load_failed', True, renderer._chestnut_green),
        (ChestnutState.ACTIVE, 'prepared', True, renderer._chestnut_green),
        (ChestnutState.ACTIVE, None, True, renderer._chestnut_green),
      ):
        with self.subTest(status=status, prep=prep, active=active):
          state.chestnut_state, state.nav_model_prep_state, state.chestnut_active = status, prep, active
          renderer._draw_model_source(self.rect)
          self.assertIs(self.draws['draw_texture_ex'].call_args.args[0], expected)
      state.started = False
      state.chestnut_state, state.nav_model_prep_state = ChestnutState.FAILED, 'ready'
      self.assertFalse(state.chestnut_nav)

  def _draw_wheel(self):
    self.ui_state.sm = FakeSubMaster(carState=stub(steeringAngleDeg=15.0))
    self.draws['draw_texture_pro'].reset_mock()
    self.draws['draw_texture_ex'].reset_mock()
    self.renderer._draw_steering_wheel(self.rect)
    self.draws['draw_texture_pro'].assert_called_once()
    return self.draws['draw_texture_pro'].call_args.args

  def test_wheel_centers_beside_driver_monitoring(self):
    texture, _, dest, origin, rotation, tint = self._draw_wheel()
    wheel_rect = left_column_rect(self.rect, 2, column=1)
    self.assertIs(texture, self.renderer._wheel_green)
    self.assertEqual(dest.x, wheel_rect.x + wheel_rect.width / 2)
    self.assertEqual(dest.y, wheel_rect.y + wheel_rect.height / 2)
    self.assertEqual((origin.x, origin.y), (dest.width / 2, dest.height / 2))
    self.assertEqual((dest.width, dest.height), (wheel_rect.width, wheel_rect.height))
    self.assertEqual(rotation, -15.0)
    self.assertGreater(tint.a, 0)

  def test_wheel_texture_and_opacity_follow_local_status(self):
    for status, expected, opacity in ((UIStatus.DISENGAGED, self.renderer._wheel, 0.5),
                                       (UIStatus.ENGAGED, self.renderer._wheel_green, 0.9),
                                       (UIStatus.ACTIVE, self.renderer._wheel_green, 0.9),
                                       (UIStatus.STEERING, self.renderer._wheel_blue, 0.9),
                                       (UIStatus.BLINKER, self.renderer._wheel_critical, 1.0),
                                       (UIStatus.OVERRIDE, self.renderer._wheel, 0.9),
                                       (UIStatus.RED, self.renderer._wheel, 0.9)):
      with self.subTest(status=status):
        self.ui_state.status = status
        self.renderer._wheel_alpha_filter.initialized = False
        texture, *_, tint = self._draw_wheel()
        self.assertIs(texture, expected)
        self.assertEqual((tint.r, tint.g, tint.b, tint.a), (255, 255, 255, int(255 * opacity)))
        if status == UIStatus.BLINKER:
          self.draws['draw_texture_ex'].assert_called_once()
          self.assertIs(self.draws['draw_texture_ex'].call_args.args[0], self.renderer._exclamation_point)
        else:
          self.draws['draw_texture_ex'].assert_not_called()

  def test_steer_required_alert_selects_the_critical_wheel(self):
    self.renderer._show_wheel_critical = True
    for status in (UIStatus.DISENGAGED, UIStatus.RED, UIStatus.ACTIVE):
      with self.subTest(status=status):
        self.ui_state.status = status
        self.assertIs(self._draw_wheel()[0], self.renderer._wheel_critical)
        self.draws['draw_texture_ex'].assert_called_once()
        self.assertIs(self.draws['draw_texture_ex'].call_args.args[0], self.renderer._exclamation_point)

  def test_wheel_starts_straight_before_fresh_car_state(self):
    for started, received in ((False, True), (True, False)):
      with self.subTest(started=started, received=received):
        self.ui_state.started = started
        self.ui_state.received_since_started = Mock(return_value=received)
        self.assertEqual(self._draw_wheel()[-2], 0.0)


if __name__ == '__main__':
  unittest.main()

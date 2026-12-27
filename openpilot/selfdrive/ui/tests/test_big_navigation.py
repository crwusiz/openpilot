import time
import unittest
from dataclasses import dataclass
from unittest.mock import call, patch

import raylib_nb as rl

from openpilot.common.testing import mutable_stub, stub
from openpilot.cereal import log
from openpilot.selfdrive.ui.mici.onroad import navigation as mici
from openpilot.selfdrive.ui.onroad import alert_renderer, augmented_road_view as road, cameraview, hud_renderer, navigation as nav


@dataclass(frozen=True, slots=True)
class ScreenConfig:
  width: int = 2160
  height: int = 1080
  sidebar: int = 300
  now: int = 10_000_000_000


SCREEN = ScreenConfig()


class Messages(dict):
  def __init__(self):
    super().__init__(selfdriveState=log.Event.new_message().init('selfdriveState'))
    self.valid = {'navInstruction': True}
    self.alive = {'naviData': True}
    self.logMonoTime = {'navInstruction': SCREEN.now}
    self.seen = {'narrowRoadCameraState': False}
    self.updated = {'selfdriveState': True, 'extrinsicsCalibration': False}
    self.recv_frame = {'extrinsicsCalibration': 1}


def bounds(rect):
  return rect.x, rect.y, rect.width, rect.height


class TestBigNavigation(unittest.TestCase):
  def setUp(self):
    self.sm = Messages()
    self.state = mutable_stub(sm=self.sm, started=True, navigation_enabled=True, nav_destination_set=False,
                              received_since_started=lambda _: True, add_offroad_transition_callback=lambda _: None)
    for module in (road, cameraview, mici, alert_renderer):
      self.enterContext(patch.object(module, 'ui_state', self.state))
    self.enterContext(patch.object(time, 'monotonic_ns', return_value=SCREEN.now))
    self.enterContext(patch.object(cameraview, 'VisionIpcClient'))
    self.client = self.enterContext(patch.object(mici, 'DisplayMapClient')).return_value
    self.camera = self.enterContext(patch.object(cameraview.CameraView, '_render'))
    self.model = self.enterContext(patch.object(road, 'ModelRenderer')).return_value
    self.hud = self.enterContext(patch.object(road, 'HudRenderer')).return_value
    self.driver = self.enterContext(patch.object(road, 'DriverStateRenderer')).return_value
    self.alert = self.enterContext(patch.object(road, 'AlertRenderer')).return_value
    self.begin = self.enterContext(patch.object(rl, 'begin_scissor_mode'))
    self.end = self.enterContext(patch.object(rl, 'end_scissor_mode'))
    self.push = self.enterContext(patch.object(rl, 'rl_push_matrix'))
    self.pop = self.enterContext(patch.object(rl, 'rl_pop_matrix'))
    self.translate = self.enterContext(patch.object(rl, 'rl_translatef'))
    self.scale = self.enterContext(patch.object(rl, 'rl_scalef'))
    self.view = road.AugmentedRoadView()
    self.addCleanup(self.view.close)
    self.enterContext(patch.object(self.view, '_draw_border'))
    self.panel = self.enterContext(patch.object(self.view._navigation, 'render'))

  def draw(self, sidebar=0):
    self.view._render(rl.Rectangle(sidebar, 0, SCREEN.width - sidebar, SCREEN.height))
    self.assertEqual(self.begin.call_count, self.end.call_count)
    self.assertEqual(self.push.call_count, self.pop.call_count)
    camera = self.camera.call_args.args[0]
    self.model.render.assert_called_with(camera)
    return bounds(camera)

  def test_split_camera_hud_and_panel(self):
    self.assertEqual(self.draw(), (30, 30, 1050, 1020))
    self.assertEqual(bounds(self.panel.call_args.args[0]), (1080, 30, 1050, 1020))
    self.assertEqual(self.begin.call_args_list, [call(30, 30, 1050, 1020), call(1080, 30, 1050, 1020)])
    self.translate.assert_called_once_with(30, 30, 0.)
    self.scale.assert_called_once_with(.5, .5, 1.)
    self.assertEqual(bounds(self.hud.render.call_args.args[0]), (0, 0, 2100, 2040))
    self.driver.render.assert_called_once_with(self.hud.render.call_args.args[0])
    self.alert.render.assert_not_called()
    self.assertEqual(self.draw(SCREEN.sidebar), (330, 30, 900, 1020))
    self.assertEqual(bounds(self.panel.call_args.args[0]), (1230, 30, 900, 1020))
    self.translate.assert_called_with(330, 30, 0.)

  def test_toggle_and_freshness_match_mici(self):
    self.state.navigation_enabled = False
    self.state.nav_destination_set = True
    self.assertEqual(self.draw(), (30, 30, 2100, 1020))
    self.state.navigation_enabled = True
    self.state.nav_destination_set = False
    self.sm.valid['navInstruction'] = False
    self.assertEqual(self.draw()[2], 2100)
    self.sm.valid['navInstruction'] = True
    for offset in (-2_000_000_000, 1):
      self.sm.logMonoTime['navInstruction'] = SCREEN.now + offset
      self.assertEqual(self.draw()[2], 2100)
    self.panel.assert_not_called()
    self.push.assert_not_called()
    self.state.nav_destination_set = True  # Show the waiting panel before a route is ready.
    self.assertEqual(self.draw()[2], 1050)
    self.panel.assert_called_once()

  def test_max_and_set_speeds_survive_split_and_unit_changes(self):
    for service in ('carState', 'carControl', 'carParams', 'deviceState', 'gpsLocationExternal', 'naviData', 'longitudinalPlan', 'vehicleParameters'):
      self.sm[service] = log.Event.new_message().init(service)
    car = self.sm['carState']
    car.vCruiseCluster, car.vCruise, car.speedLimit = 100., 85., 80.
    self.state.status = hud_renderer.UIStatus.ENGAGED
    self.enterContext(patch.object(hud_renderer, 'ui_state', self.state))
    for name in ('Params', 'LongIndicator', 'gui_app'):
      self.enterContext(patch.object(hud_renderer, name))
    for name in ('draw_rectangle_rounded', 'draw_rectangle_rounded_lines_ex', 'draw_circle', 'draw_texture_pro'):
      self.enterContext(patch.object(rl, name))
    self.enterContext(patch.object(hud_renderer.HudRenderer, '_init_icon_indicators'))
    self.enterContext(patch.object(hud_renderer.HudRenderer, '_update_icon_indicator_states'))
    renderer = hud_renderer.HudRenderer()
    text = self.enterContext(patch.object(renderer, '_draw_text'))

    def draw_speeds(rect):
      renderer._update_state()
      renderer._draw_set_speed(rect)
    self.hud.render.side_effect = draw_speeds
    for split, metric, expected in ((True, True, ('100', '85')), (True, False, ('62', '53')), (False, False, ('62', '53'))):
      self.state.navigation_enabled, self.state.is_metric = split, metric
      text.reset_mock()
      self.draw()
      self.assertEqual([c.args[2] for c in text.call_args_list[:4]], ['MAX', expected[0], 'SET', expected[1]])

  def test_alert_takes_precedence_and_split_returns(self):
    self.assertEqual(self.draw()[2], 1050)
    self.panel.reset_mock()
    for size in ('small', 'mid', 'full'):
      self.sm['selfdriveState'].alertSize = size
      self.assertEqual(self.draw()[2], 2100)
      self.alert.render.assert_called_with(self.camera.call_args.args[0])
      self.hud.render.assert_called_with(self.camera.call_args.args[0])
      self.panel.assert_not_called()
    self.sm['selfdriveState'].alertSize = 'none'
    self.assertEqual(self.draw()[2], 1050)
    self.panel.assert_called_once()

  def test_projection_follows_camera_width_and_position(self):
    for x, width in ((30, 2100), (30, 1050), (330, 1050), (330, 900), (30, 2100)):
      rect = rl.Rectangle(x, 30, width, 1020)
      matrix = self.view._calc_frame_matrix(rect)
      self.assertIs(self.view._calc_frame_matrix(rect), matrix)
      point = self.model.set_transform.call_args.args[0] @ road.INF_POINT
      self.assertAlmostEqual(point[0] / point[2], x + width / 2)
      self.assertAlmostEqual(point[1] / point[2], 540)
    self.assertEqual(self.model.set_transform.call_count, 5)

  def test_offroad_and_cleanup(self):
    self.state.started = False
    self.view._render(rl.Rectangle(0, 0, SCREEN.width, SCREEN.height))
    self.camera.assert_not_called()
    self.panel.assert_not_called()
    self.client.poll.assert_not_called()
    self.view.hide_event()
    self.client.close.assert_called_once()

  def test_big_panel_preserves_mici_aspect_and_restores_matrix(self):
    with patch.object(mici.NavigationPanel, '_render') as draw:
      self.view._navigation._render(rl.Rectangle(1230, 30, 900, 1020))
      local = draw.call_args.args[0]
      scale = 900 / mici.PANEL_WIDTH
      self.assertAlmostEqual(local.width, mici.PANEL_WIDTH)
      self.assertAlmostEqual(local.height, 1020 / scale, places=4)
      self.translate.assert_called_once_with(1230, 30, 0.)
      self.scale.assert_called_once_with(scale, scale, 1.)
      self.pop.assert_called_once()

  def test_korean_distance_font_is_reused_and_released(self):
    self.enterContext(patch.object(nav, 'multilang', stub(language='ko')))
    self.enterContext(patch.object(rl, 'set_texture_filter'))
    load = self.enterContext(patch.object(rl, 'load_font_ex'))
    unload = self.enterContext(patch.object(rl, 'unload_font'))
    for value in ('80 m', '2.1 km', '640 ft', '1.9 mi', '09:15'):
      self.view._navigation._value_font(value)
    load.assert_called_once()
    self.assertEqual(load.call_args.args[1], nav.SPLIT.value_size)
    self.view.hide_event()
    unload.assert_called_once_with(load.return_value)

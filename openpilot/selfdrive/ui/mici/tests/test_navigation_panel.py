import time
import unittest
from unittest.mock import patch

import raylib_nb as rl

from openpilot.common.testing import mutable_stub, stub
from openpilot.cereal import log
from openpilot.selfdrive.navigation.tbt import tbt_maneuver, tbt_route_id
from openpilot.selfdrive.ui.mici.onroad import navigation as panel
from openpilot.selfdrive.ui.onroad import nav_guidance as nav

NOW = 10_000_000_000


class Messages(dict):
  def __init__(self):
    super().__init__((s, log.Event.new_message().init(s)) for s in ('navInstruction', 'naviTbt', 'modelV2'))
    self.valid = dict.fromkeys(self, True)
    self.alive = dict.fromkeys(self, True)
    self.logMonoTime = dict.fromkeys(self, NOW)


class TestNavigationPanel(unittest.TestCase):
  def setUp(self):
    self.sm = Messages()
    self.phone = phone = self.sm['naviTbt']
    phone.connected = phone.active = phone.guidanceValid = True
    phone.sessionId = phone.routeEpoch = phone.guidanceSeq = phone.naviType = 1
    phone.guidanceAge, phone.guidanceMonoTime = 0., NOW
    phone.turnType, phone.distance = 104, 30
    phone.nextTurnType, phone.nextDistance = 14, 270
    phone.destinationDistance, phone.remainingSeconds, phone.arrivalTime = 5700, 765, 1800000000
    self.instruction = self.sm['navInstruction']
    self.instruction.external = True
    self.instruction.routeId = tbt_route_id(phone)
    self.enterContext(patch.object(nav, 'multilang', stub(language='ko')))
    self.enterContext(patch.object(nav, 'tr', side_effect=lambda text: text))

  def _guide(self) -> nav.Guidance:
    guide = nav.get_guidance(self.sm, NOW)
    assert guide is not None
    return guide

  def _current(self) -> nav.Turn:
    turn = self._guide().current
    assert turn is not None
    return turn

  def test_phone_uses_leg_distance_and_keeps_display_symbols_out_of_model(self):
    guide = self._guide()
    self.assertEqual(guide.current, nav.Turn('nav_tbt/direction_highway_exit_right.png', 30))
    self.assertEqual(guide.following, nav.Turn('nav_tbt/direction_turn_uturn.png', 240))
    self.phone.turnType, self.phone.unprotectedLeft = 12, True
    self.phone.nextTurnType, self.phone.nextNaverGuideHint = 139, 95
    guide = self._guide()
    assert guide.current is not None and guide.following is not None
    self.assertEqual(guide.current.symbol, 'nav_tbt/direction_turn_unprotected_left_ko.png')
    self.assertEqual(guide.following.symbol, 'nav_tbt/direction_roundabout_exit_9_oclock.png')
    self.assertIsNone(tbt_maneuver(self.phone))
    self.assertFalse(self.instruction.maneuverType)

  def test_mapped_entrance_follows_the_phone_step_without_inserting_a_maneuver(self):
    self.phone.turnType, self.phone.distance = 118, 718
    self.phone.nextTurnType, self.phone.nextDistance = 123, 2401
    self.phone.naverUnderpass = True
    guide = self._guide()
    self.assertEqual(guide.current, nav.Turn('nav_tbt/direction_underpass_entrance_left.png', 718))
    self.assertEqual(guide.following, nav.Turn('nav_tbt/direction_underpass_side_road_right.png', 1683))
    self.assertIsNone(tbt_maneuver(self.phone))
    self.phone.turnType, self.phone.distance = 123, 1672
    self.phone.nextTurnType, self.phone.nextDistance = 13, 1785
    self.phone.naverUnderpass = False
    guide = self._guide()
    self.assertEqual(guide.current, nav.Turn('nav_tbt/direction_underpass_side_road_right.png', 1672))
    self.assertEqual(guide.following, nav.Turn('nav_tbt/direction_turn_right.png', 113))
    self.assertIsNone(tbt_maneuver(self.phone))
    self.assertEqual((self.phone.turnType, self.phone.distance), (123, 1672))

  def test_naver_next_leg_rounding_only_affects_kilometer_labels(self):
    self.assertEqual(nav.format_distance(3249, True), '3.2 km')
    self.assertEqual(nav.format_distance(3248, True, naver_leg=True), '3.2 km')
    self.assertEqual(nav.format_distance(3249, True, naver_leg=True), '3.3 km')
    self.assertEqual(nav.format_distance(3250, True, naver_leg=True), '3.3 km')
    self.assertEqual(nav.format_distance(999, True, naver_leg=True), '999 m')
    self.assertEqual(nav.format_distance(3249, False, naver_leg=True), nav.format_distance(3249, False))

  def test_symbol_depends_on_source(self):
    self.phone.turnType = 117
    self.assertEqual(self._current().symbol, 'nav_tbt/direction_turn_slight_right.png')
    self.phone.naviType = 0
    self.assertEqual(self._current().symbol, 'nav_tbt/direction_keep_right.png')
    self.phone.turnType = 999
    self.assertIsNone(self._current().symbol)

  def test_missing_or_inconsistent_distances(self):
    for distance in (-1, 29, 6000):
      self.phone.nextDistance = distance
      self.assertIsNone(self._guide().following)
    self.phone.destinationDistance = 20
    guide = self._guide()
    self.assertIsNone(guide.current)
    self.assertIsNone(guide.following)
    self.assertEqual(guide.remaining, 20)

  def test_rejects_stale_or_unrelated_guidance(self):
    self.assertIsNone(nav.get_guidance(self.sm, NOW + 2_000_000_000))
    self.assertIsNone(nav.get_guidance(self.sm, NOW - 1))
    self.sm.logMonoTime['naviTbt'] = 0
    self.assertIsNone(nav.get_guidance(self.sm, NOW))
    self.sm.logMonoTime['naviTbt'] = NOW
    self.sm.valid['naviTbt'] = False
    self.assertIsNone(nav.get_guidance(self.sm, NOW))
    self.sm.valid['naviTbt'] = True
    self.phone.routeEpoch += 1
    self.assertIsNone(nav.get_guidance(self.sm, NOW))
    self.instruction.external = False
    self.assertIsNone(nav.get_guidance(self.sm, NOW))

  def test_local_route_matches_banner_before_choosing_following_turn(self):
    self.phone.active = False
    inst = self.instruction
    inst.external, inst.routeId = False, 42
    inst.maneuverType, inst.maneuverModifier, inst.maneuverDistance = 'turn', 'slight left', 65.
    inst.maneuverPrimaryText = 'Main St'
    inst.allManeuvers = [{'type': 'depart', 'distance': 0.}, {'type': 'turn', 'modifier': 'slight left', 'distance': 64.},
                         {'type': 'fork', 'modifier': 'right', 'distance': 464.}]
    guide = self._guide()
    self.assertEqual(guide.title, 'Main St')
    self.assertEqual(guide.current, nav.Turn('navigation/direction_turn_slight_left.png', 65))
    self.assertEqual(guide.following, nav.Turn('navigation/direction_fork_right.png', 400))
    inst.maneuverModifier = 'unknown'
    guide = self._guide()
    assert guide.current is not None
    self.assertIsNone(guide.current.symbol)
    self.assertIsNone(guide.following)
    inst.maneuverType, inst.maneuverModifier = 'invalid', 'right'
    self.assertIsNone(self._current().symbol)

  def test_summary_and_units(self):
    arrival = time.strftime('%H:%M', time.localtime(self.phone.arrivalTime))
    guide = self._guide()
    self.assertEqual(nav.trip_summary(guide, True), [('Arrival', arrival), ('Time left', '13 min'), ('Distance', '5.7 km')])
    self.assertEqual(nav.format_distance(4, True), '4 m')
    self.assertEqual(nav.format_distance(30, False), '98 ft')
    self.assertEqual(nav.format_distance(1609, False), '1.0 mi')
    self.phone.arrivalTime, self.phone.remainingSeconds, self.phone.destinationDistance = 0, -1, -1
    self.assertEqual(nav.trip_summary(self._guide(), False), [])

  def test_korean_banner_font_reused_and_released(self):
    self.enterContext(patch.object(panel, 'DisplayMapClient'))
    self.enterContext(patch.object(panel, 'gui_label'))
    self.enterContext(patch.object(rl, 'set_texture_filter'))
    load = self.enterContext(patch.object(rl, 'load_font_ex'))
    unload = self.enterContext(patch.object(rl, 'unload_font'))
    widget = panel.NavigationPanel()
    rect = rl.Rectangle(0, 0, 180, 24)
    for _ in range(2):
      widget._draw_title(rect, '테헤란로', 18)
    load.assert_called_once()
    self.assertTrue(set(map(ord, '테헤란로.')).issubset(load.call_args.args[2]))
    widget._draw_title(rect, '올림픽대로', 18)
    widget._draw_title(rect, '테헤란로', 18)
    self.assertEqual(load.call_count, 2)
    unload.assert_called_once()
    widget.close()
    self.assertEqual(unload.call_count, 2)

  def test_road_glyph_cache_remains_bounded(self):
    self.enterContext(patch.object(rl, 'set_texture_filter'))
    load = self.enterContext(patch.object(rl, 'load_font_ex'))
    unload = self.enterContext(patch.object(rl, 'unload_font'))
    widget = panel.NavigationPanel()
    for start in range(0, 200, 20):
      widget._title_font(''.join(chr(ord('가') + idx) for idx in range(start, start + 20)), 'guide')
    self.assertTrue(all(call.args[3] <= panel.LAYOUT.max_caption_glyphs for call in load.call_args_list))
    widget.close()
    self.assertEqual(load.call_count, unload.call_count)

  def test_junction_font_does_not_evict_the_road_label(self):
    self.enterContext(patch.object(panel, 'gui_label'))
    self.enterContext(patch.object(rl, 'set_texture_filter'))
    load = self.enterContext(patch.object(rl, 'load_font_ex'))
    unload = self.enterContext(patch.object(rl, 'unload_font'))
    widget = panel.NavigationPanel()
    rect = rl.Rectangle(0, 0, 180, 24)
    for _ in range(3):
      widget._draw_title(rect, '경부고속도로', 18)
      widget._draw_title(rect, '양재IC 49', 15, slot='junction')
    self.assertEqual(load.call_count, 2)
    unload.assert_not_called()
    widget.close()
    self.assertEqual(unload.call_count, 2)

  def test_daylight_ignores_brief_shadows_and_sensor_dropouts(self):
    widget = panel.NavigationPanel()
    self.assertFalse(widget._daylight(-1., 1.))
    self.assertTrue(widget._daylight(80., 2.))
    self.assertTrue(widget._daylight(10., 3.))
    self.assertTrue(widget._daylight(31., 3.5))
    self.assertTrue(widget._daylight(10., 5.))
    self.assertFalse(widget._daylight(10., 7.))
    self.assertFalse(widget._daylight(40., 10.))
    self.assertFalse(widget._daylight(85., 11.))
    self.assertTrue(widget._daylight(85., 13.))
    self.assertTrue(widget._daylight(-1., 18.))
    self.assertFalse((panel.MAP_COLORS[0] == panel.MAP_COLORS[1]).all())

  def test_map_stays_dark_in_sunlight_and_at_night(self):
    for colors in panel.MAP_COLORS:
      # Equal samples in the high and low nibbles give the unblended display color.
      ground, building, park, water, street, route, edge = (
        colors[ink * 17] for ink in (panel.INK.ground, panel.INK.building, panel.INK.green, panel.INK.water,
                                     panel.INK.street, panel.INK.route, panel.INK.route_edge))
      for surface in (ground, building, park, water):
        self.assertLess(surface.mean(), 80)
      self.assertGreater(street.mean(), building.mean() + 50)
      self.assertGreater(route[1], street[1])
      self.assertGreater(route[1], edge[1] + 150)

  def test_map_credit_has_no_backdrop_and_stays_in_lower_right(self):
    self.enterContext(patch.object(rl, 'draw_texture_pro'))
    self.enterContext(patch.object(rl, 'draw_triangle_fan'))
    background = self.enterContext(patch.object(rl, 'draw_rectangle_rec'))
    label = self.enterContext(patch.object(panel, 'gui_label'))
    widget = panel.NavigationPanel()
    widget._texture = rl.Texture()
    for day, width in ((True, panel.PANEL_WIDTH), (False, panel.PANEL_WIDTH - panel.LAYOUT.next_width)):
      widget._day = day
      rect = rl.Rectangle(536 - width, 72, width, 112)
      widget._draw_map(rect)
      area, text, size, color, _, horizontal, vertical = label.call_args.args
      self.assertEqual(text, '© OpenStreetMap')
      self.assertLess(size, 12)
      self.assertTrue(0 < color.a < 255)
      self.assertGreater(color.r, 200)
      self.assertEqual((horizontal, vertical), (panel.TextAlignment.RIGHT, panel.TextAlignmentVertical.BOTTOM))
      self.assertEqual(area.x + area.width, rect.x + rect.width - panel.MAP_CREDIT.right)
      self.assertEqual(area.y + area.height, rect.y + rect.height - panel.MAP_CREDIT.bottom)
    background.assert_not_called()

  def test_credit_expires_five_seconds_after_first_visible_map(self):
    state = mutable_stub(sm=self.sm, is_metric=True, navigation_enabled=True, nav_destination_set=False, nav_model_enabled=False, light_sensor=80.)
    self.enterContext(patch.object(panel, 'ui_state', state))
    clock = self.enterContext(patch.object(time, 'monotonic'))
    self.enterContext(patch.object(time, 'monotonic_ns', return_value=NOW))
    client = self.enterContext(patch.object(panel, 'DisplayMapClient')).return_value
    for name in ('draw_rectangle_rec', 'draw_texture_pro', 'draw_triangle_fan', 'update_texture', 'unload_texture'):
      self.enterContext(patch.object(rl, name))
    label = self.enterContext(patch.object(panel, 'gui_label'))
    widget = panel.NavigationPanel()
    for name in ('_draw_current', '_draw_following', '_draw_trip'):
      self.enterContext(patch.object(widget, name))
    widget._texture = rl.Texture()
    rect = rl.Rectangle(275, 0, panel.PANEL_WIDTH, panel.LAYOUT.height)
    data = bytes(panel.FRAME.pixels)

    def draw(now, ready=True):
      clock.return_value = now
      client.poll.return_value = (self.instruction.routeId if ready else 0, now, data, panel.MapLabels())
      label.reset_mock()
      widget._update_state()
      widget._render(rect)
      self.assertEqual(widget.map_ready, ready)
      return any(call.args[1] == '© OpenStreetMap' for call in label.call_args_list)

    self.assertFalse(draw(0., ready=False))
    self.assertTrue(draw(10.))
    self.assertFalse(draw(13., ready=False))
    self.assertTrue(draw(14.999))
    self.assertFalse(draw(15.))
    self.assertFalse(draw(16., ready=False))
    self.assertFalse(draw(17.))  # Recovering the same map must not restart the timer.

    self.phone.routeEpoch += 1
    self.instruction.routeId = tbt_route_id(self.phone)
    self.assertTrue(draw(20.))
    self.assertFalse(draw(25.))
    state.navigation_enabled = False
    self.assertFalse(widget.update_active())
    state.navigation_enabled = True
    self.assertTrue(widget.update_active())
    self.assertTrue(draw(30.))
    widget.close()
    widget._texture = rl.Texture()
    self.assertTrue(draw(40.))

  def test_model_status_comes_from_model_only(self):
    self.enterContext(patch.object(panel, 'ui_state', stub(sm=self.sm, nav_model_enabled=True)))
    meta = self.sm['modelV2'].meta
    self.assertEqual(panel._model_status(), 'NOO off')
    meta.navModel = True
    self.assertEqual(panel._model_status(), 'N16')
    meta.navMapValid = True
    self.assertEqual(panel._model_status(), 'NOO')
    meta.atcDirection = 'right'
    self.assertEqual(panel._model_status(), 'ATC')
    self.sm.alive['modelV2'] = False
    self.assertEqual(panel._model_status(), 'NOO off')

  def test_offline_frame_changes_only_the_display(self):
    self.enterContext(patch.object(panel, 'ui_state', stub(sm=self.sm, nav_model_enabled=False, light_sensor=50.)))
    self.enterContext(patch.object(time, 'monotonic', return_value=10.))
    self.enterContext(patch.object(time, 'monotonic_ns', return_value=NOW))
    client = self.enterContext(patch.object(panel, 'DisplayMapClient')).return_value
    update = self.enterContext(patch.object(rl, 'update_texture'))
    widget = panel.NavigationPanel()
    widget._texture = rl.Texture()
    data = bytes(panel.FRAME.pixels)
    captions = panel.MapLabels('강남대로', '41')
    client.poll.return_value = self.instruction.routeId, 9., data, captions
    widget._update_state()
    self.assertTrue(widget.map_ready)
    self.assertEqual(widget._labels, captions)
    self.assertFalse(self.sm['modelV2'].meta.navMapValid)
    self.assertEqual(panel._model_status(), '')
    for frame in ((self.instruction.routeId, 9., b'partial', captions), (0, 0., data, panel.MapLabels())):
      client.poll.return_value = frame
      widget._update_state()
      self.assertFalse(widget.map_ready)
    update.assert_called_once()

  def test_map_shares_space_only_when_fresh_and_matching(self):
    state = stub(sm=self.sm, is_metric=True, nav_model_enabled=False)
    self.enterContext(patch.object(panel, 'ui_state', state))
    self.enterContext(patch.object(time, 'monotonic', return_value=10.))
    self.enterContext(patch.object(time, 'monotonic_ns', return_value=NOW))
    self.enterContext(patch.object(rl, 'draw_rectangle_rec'))
    self.sm['modelV2'].meta.navModel = True
    badge = self.enterContext(patch.object(rl, 'draw_rectangle_rounded'))
    widget = panel.NavigationPanel.__new__(panel.NavigationPanel)
    self.enterContext(patch.object(widget, '_value'))
    draws = {name: self.enterContext(patch.object(widget, '_draw_' + name)) for name in ('current', 'following', 'map', 'trip')}
    widget._texture = rl.Texture()
    rect = rl.Rectangle(275, 0, panel.PANEL_WIDTH, 240)
    for route, stamp, visible in ((self.instruction.routeId, 9., True), (1, 9., False), (self.instruction.routeId, 6., False)):
      widget._route_id, widget._frame_time = route, stamp
      draws['map'].reset_mock()
      widget._render(rect)
      self.assertEqual(draws['map'].called, visible)
      next_rect = draws['following'].call_args.args[0]
      status = badge.call_args.args[0]
      if visible:
        map_rect = draws['map'].call_args.args[0]
        self.assertEqual(next_rect.x + next_rect.width, map_rect.x)
        self.assertEqual(map_rect.x + map_rect.width, rect.x + rect.width)
        self.assertGreaterEqual(status.x, map_rect.x)
        self.assertLess(status.x + status.width, map_rect.x + map_rect.width / 2)
      else:
        self.assertEqual(next_rect.width, rect.width)
        self.assertGreater(status.x, rect.x + rect.width / 2)
    self.sm.logMonoTime['navInstruction'] = NOW - 3_000_000_000
    self.assertFalse(widget.routing)

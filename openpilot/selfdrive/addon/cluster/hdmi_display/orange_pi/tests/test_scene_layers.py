from copy import deepcopy
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image

from openpilot.selfdrive.addon.cluster.cluster_renderer import (
  CACHE, ClusterRenderer, ColorBlendWorkspace, TextGlyph,
)
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.camera_frame import YuvCameraFrame
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_scene import H264Scene, source_panel_geometry
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.scene_layers import LayeredRenderer


ASSETS = Path(__file__).resolve().parents[5] / "assets"


def _straight_path(pixels):
  height, width = pixels.shape[:2]
  return Image.frombytes("RGBa", (width, height), pixels.tobytes()).convert("RGBA")


def _state(**updates):
  state = {"source_size": [1344, 760], "model_valid": True, "hud": {"v_ego": 20, "enabled": True, "lat_active": True},
           "path": {"path_x": [], "path_y": [], "path_z": [], "calib_transform": None}, "camera_contrast": 1.08}
  state.update(updates)
  return state


def _driving_state(**updates):
  xs = list(range(5, 81, 5))
  ys = [0.0008 * x * x for x in xs]
  def lane(offset):
    return [xs, [y + offset for y in ys], [1.22] * len(xs)]
  return _state(path={"path_x": xs, "path_y": ys, "path_z": [0.0] * len(xs),
                     "calib_transform": [[672, -910, 0], [380, 0, 910], [1, 0, 0]],
                     "lane_lines": [lane(-3.6), lane(-1.8), lane(1.8), lane(3.6)],
                     "lane_line_probs": [0.5, 0.9, 0.9, 0.5],
                     "road_edges": [lane(-4.2), lane(4.2)], "road_edge_stds": [0.1, 0.2],
                     "leads": [{"present": True, "d_rel": 22, "d_camera": 22, "y_rel": 0.2, "v_rel": -1.5}]}, **updates)


def _changing_hud():
  return {"v_ego": 20.001, "accel": 0.1001, "enabled": True, "lat_active": True,
          "steering_angle": 14.1, "gps_bearing": 42.1, "gps_satellites": 12, "wifi_strength": 3,
          "distance_level": 3, "tpms": [34, 35, 36, 37]}


@pytest.mark.parametrize("height", [480, 720])
def test_mapped_overlay_matches_pil_including_stale_warning_and_retained_frames(height):
  scene = H264Scene(asset_root=ASSETS, height=height)
  try:
    scene.update(_state(hud=_changing_hud()), received_at=10.0)
    first = scene.render_layers(now=10.0)
    assert first.overlay_pixels is not None
    previous = first.overlay.tobytes()
    assert first.overlay_pixels.tobytes() == previous
    assert scene.render_layers(now=10.02).overlay_pixels is first.overlay_pixels
    scene.set_video(np.zeros((72, 128, 3), dtype=np.uint8), received_at=10.55)
    stale = scene.render_layers(now=10.55)
    assert not scene.last_status["state_fresh"] and scene.last_status["camera_drawn"]
    assert stale.overlay_pixels.tobytes() == stale.overlay.tobytes()
    assert first.overlay_pixels.tobytes() == previous
    assert not np.shares_memory(first.overlay_pixels, stale.overlay_pixels)
    assert scene.renderer.overlay_buffer(first.overlay) is None
    scene.renderer._shared_rgba = False
    fallback = scene.render_layers(now=10.56)
    assert fallback.overlay_pixels is None
    assert fallback.overlay.tobytes() == stale.overlay.tobytes()
  finally:
    scene.close()


def _hud_overlay(renderer, hud, *, valid=False):
  models = SimpleNamespace(get_render_data=lambda: (valid, hud, {}))
  return renderer.render_overlay(np.eye(3), models, True)[0]


@pytest.fixture
def prefetch_scene(monkeypatch):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import scene_layers
  monkeypatch.setattr(scene_layers.os, "sched_getaffinity", lambda _pid: set(range(4)), raising=False)
  monkeypatch.setenv("CLUSTER_PARALLEL_PATH", "1")
  monkeypatch.setenv("CLUSTER_HUD_PREFETCH", "1")
  scene = H264Scene(ASSETS)
  scene.set_gpu_camera(True)
  try:
    yield scene
  finally:
    scene.close()


def test_early_hud_matches_owner_including_navigation_and_storage(prefetch_scene):
  scene = prefetch_scene
  renderer = scene.renderer
  worker = renderer._hud_prefetch
  hud = dict(_changing_hud(), navdy_connected=True, navdy_active=True, navdy_guidance_valid=True,
             navdy_turn_type=117, navdy_distance=901, navdy_navi_type=1, navdy_destination_distance=20100)
  previous = _hud_overlay(renderer, _changing_hud())
  retained = previous.tobytes()
  scene.update(_state(hud=hud), received_at=1)
  scene.prepare_hud(1.01)
  worker.future.result(timeout=5)
  assert worker.painter.font_value is not renderer.font_value
  assert worker.painter._tbt_fonts[18] is not renderer._tbt_fonts[18]
  for name in ("config", "_text_cache", "_icon_cache", "_rotated_icon_cache", "_blinker_cache"):
    assert getattr(worker.painter, name) is not getattr(renderer, name)
  scene.prepare_hud(1.02)
  renderer._blink_started_at = 123
  ready = _hud_overlay(renderer, hud)
  assert renderer.last_frame_timings["hud_prepared"] == renderer.last_frame_timings["hud_prepare_jobs"] == 1
  assert renderer._blink_started_at is None
  assert renderer.overlay_buffer(ready).tobytes() == ready.tobytes()
  assert _hud_overlay(renderer, hud) is ready and renderer.last_frame_timings["hud_reused"] == 1
  renderer._hud_cache_key = None
  assert _hud_overlay(renderer, hud).tobytes() == ready.tobytes()
  assert previous.tobytes() == retained
  scene.close()
  assert worker.executor is worker.future is worker.painter is None


@pytest.mark.parametrize("changes", [
  {"v_ego": 500}, {"left_blinker": True}, {"_state_stale": True}, {"brake_pressed": True},
  {"right_blindspot": True}, {"navdy_turn_type": 104}, {"navdy_distance": 488},
])
def test_early_hud_discarded_on_newer_pixels(prefetch_scene, changes):
  renderer = prefetch_scene.renderer
  hud = dict(_changing_hud(), navdy_connected=True, navdy_active=True, navdy_guidance_valid=True,
             navdy_turn_type=117, navdy_distance=901, navdy_navi_type=1)
  _hud_overlay(renderer, _changing_hud())
  renderer.prepare_hud(hud)
  renderer._hud_prefetch.future.result(timeout=5)
  hud.update(changes)
  _hud_overlay(renderer, hud)
  assert renderer.last_frame_timings["hud_prepared"] == 0
  assert renderer._hud_prefetch.future is None


@pytest.mark.parametrize("mapped", [True, False])
@pytest.mark.parametrize("new_panel", [True, False])
def test_prepared_hud_refreshes_latest_instruments_before_publication(prefetch_scene, monkeypatch, mapped, new_panel):
  renderer = prefetch_scene.renderer
  worker = renderer._hud_prefetch
  renderer._shared_rgba = worker.painter._shared_rgba = mapped
  paint = Mock(wraps=worker.painter._draw_hud)
  monkeypatch.setattr(worker.painter, "_draw_hud", paint)
  previous = _hud_overlay(renderer, _changing_hud())
  retained = previous.tobytes()
  hud = dict(_changing_hud(), v_ego=32., ignore_limit_timer=7)
  if new_panel:
    hud["right_blindspot"] = True
  renderer.prepare_hud(hud)
  worker.future.result(timeout=5)
  speed_rows = renderer.content_y + round(renderer.row_h)
  damage = paint.call_args.args[3]
  if mapped and not new_panel:
    assert damage.speed[3] == speed_rows
  else:
    assert damage is None
  hud.update(v_ego=0, accel=-1.5, ignore_limit_timer=0)
  renderer.prepare_hud(hud)
  current = _hud_overlay(renderer, hud)
  assert renderer.last_frame_timings["hud_prepare_jobs"] == renderer.last_frame_timings["hud_prepared"] == 1
  if new_panel:
    assert renderer.overlay_update is None
  else:
    assert renderer.overlay_update == (previous, speed_rows)
  if mapped:
    assert renderer.overlay_buffer(current).tobytes() == current.tobytes()
  renderer._hud_cache_key = None
  assert current.tobytes() == _hud_overlay(renderer, hud).tobytes()
  assert previous.tobytes() == retained


def test_prepared_hud_never_reuses_a_speed_dependent_border(prefetch_scene):
  renderer = prefetch_scene.renderer
  hud = dict(_changing_hud(), enabled=False, lat_active=False, cruise_available=True)
  renderer.prepare_hud(hud)
  renderer._hud_prefetch.future.result(timeout=5)
  stopped = dict(hud, v_ego=0.)
  current = _hud_overlay(renderer, stopped)
  assert renderer.last_frame_timings["hud_prepared"] == 0
  renderer._hud_cache_key = None
  assert current.tobytes() == _hud_overlay(renderer, stopped).tobytes()


@pytest.mark.parametrize("mapped", [True, False])
@pytest.mark.parametrize("reason", ["회전 관찰 전용", ""])
def test_prepared_hud_corrects_only_changed_instruments_and_reports_published_damage(prefetch_scene, mapped, reason):
  renderer = prefetch_scene.renderer
  worker = renderer._hud_prefetch
  renderer._shared_rgba = worker.painter._shared_rgba = mapped
  atc = {"state": "observe", "status": "관찰", "title": "우회전", "distance": 210, "reason": reason}
  hud = dict(_changing_hud(), atc=atc, atc_distance=210, stock_limit_speed=50, stock_limit_speed_left_dist=350,
             left_blindspot=True, right_blindspot=True, navdy_connected=True, navdy_active=True,
             navdy_guidance_valid=True, navdy_turn_type=13, navdy_distance=240, navdy_navi_type=0)
  previous = _hud_overlay(renderer, hud)
  retained = previous.tobytes()
  renderer.prepare_hud(dict(hud, atc=dict(atc, distance=188), atc_distance=188, stock_limit_speed_left_dist=300))
  worker.future.result(timeout=5)
  hud.update(atc=dict(atc, distance=98), atc_distance=98, v_ego=24, stock_limit_speed_left_dist=300)
  current = _hud_overlay(renderer, hud)
  assert renderer.last_frame_timings["hud_prepared"] == 1
  token, bottom, (left, right) = renderer.overlay_update
  assert token is previous and 0 < left <= renderer.left_aux_x < renderer.right_aux_x - 12 < right < current.width
  restored = previous.copy()
  box = left, 0, right, bottom
  restored.paste(current.crop(box), box)
  assert restored.tobytes() == current.tobytes() != retained
  assert previous.tobytes() == retained
  renderer._hud_cache_key = None
  assert current.tobytes() == _hud_overlay(renderer, hud).tobytes()

  # A different reason changes the height of the card. No stale preparation
  # or partial transfer may leave an old warning behind.
  renderer.prepare_hud(dict(hud, atc=dict(atc, distance=55), atc_distance=55))
  worker.future.result(timeout=5)
  hud.update(atc=dict(atc, reason="경로 확인", state="blocked"))
  _hud_overlay(renderer, hud)
  assert renderer.last_frame_timings["hud_prepared"] == 0 and renderer.overlay_update is None


def test_early_hud_skips_invalid_states_and_clock_animation(prefetch_scene):
  scene = prefetch_scene
  worker = scene.renderer._hud_prefetch
  for change in ({"source_size": None}, {"is_metric": False}, {"hud": {"parked": True}}, {"hud": {"right_blinker": True}}):
    scene.update(_state(**change), received_at=1)
    scene.prepare_hud(1.01)
  scene.update(_state(), received_at=1)
  scene.prepare_hud(1.7)
  scene.set_gpu_camera(False)
  scene.prepare_hud(1.01)
  assert worker.submitted == 0


def test_busy_or_failed_hud_worker_never_holds_current_picture(prefetch_scene, monkeypatch):
  renderer = prefetch_scene.renderer
  worker = renderer._hud_prefetch
  started, release = threading.Event(), threading.Event()

  def blocked(*_args, **_kwargs):
    started.set()
    assert release.wait(timeout=5)
    raise RuntimeError("painter failed")

  monkeypatch.setattr(worker.painter, "_draw_hud", blocked)
  renderer.prepare_hud(_changing_hud())
  assert started.wait(timeout=5)
  try:
    for i in range(5):
      renderer.prepare_hud(dict(_changing_hud(), v_ego=i))
    assert worker.submitted == 1
    _hud_overlay(renderer, _changing_hud())
    assert not worker.future.done() and renderer.last_frame_timings["hud_prepared"] == 0
  finally:
    release.set()
  assert isinstance(worker.future.exception(timeout=5), RuntimeError)
  _hud_overlay(renderer, dict(_changing_hud(), v_ego=0))
  assert worker.executor is None
  assert renderer.last_frame_timings["hud_prepared"] == 0


@pytest.mark.parametrize("metric", [False, True])
@pytest.mark.parametrize("angles", [(14.1, 14.4, 42.1, 42.4), (0.0, 0.2, 359.9, -0.2)])
def test_subpixel_hud_inputs_reuse_identical_pixels_without_mutating_source_values(metric, angles):
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  renderer.config.is_metric = metric
  renderer.config.speed_unit = "km/h" if metric else "mph"
  try:
    hud = _changing_hud()
    hud.update(steering_angle=angles[0], gps_bearing=angles[2])
    first = _hud_overlay(renderer, hud)
    latest = {**hud, "v_ego": 20.010, "accel": 0.1005, "steering_angle": angles[1], "gps_bearing": angles[3]}
    saved = deepcopy(latest)
    reused = _hud_overlay(renderer, latest)
    assert reused is first and renderer.last_frame_timings["hud_reused"] == 1
    renderer._hud_cache_key = None  # Force the full actual painter as reference.
    reference = _hud_overlay(renderer, latest)
    assert reused.tobytes() == reference.tobytes()
    assert latest == saved
  finally:
    scene.close()


@pytest.mark.parametrize("update", [
  {"v_ego": 20.6}, {"accel": 0.3}, {"steering_angle": 15.1}, {"gps_bearing": 43.1},
  {"brake_pressed": True}, {"wifi_strength": 4}, {"gps_satellites": 0},
])
def test_every_visible_hud_change_still_repaints_with_reference_pixels(update):
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  try:
    hud = _changing_hud()
    first = _hud_overlay(renderer, hud)
    latest = {**hud, **update}
    changed = _hud_overlay(renderer, latest)
    assert changed is not first and renderer.last_frame_timings["hud_reused"] == 0
    assert changed.tobytes() != first.tobytes()
    renderer._hud_cache_key = None
    assert _hud_overlay(renderer, latest).tobytes() == changed.tobytes()
  finally:
    scene.close()


def test_distance_level_crossfade_updates_the_hud_with_an_unchanged_snapshot():
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  try:
    assert renderer is not None
    baseline = _hud_overlay(renderer, _changing_hud())
    latest = {**_changing_hud(), "distance_level": 4}
    changing = _hud_overlay(renderer, latest)
    next_frame = _hud_overlay(renderer, latest)

    assert baseline.tobytes() != changing.tobytes()
    assert changing.tobytes() != next_frame.tobytes()
    assert renderer.last_frame_timings["hud_reused"] == 0
    assert renderer._long_indicator_alphas[-1] > 0
    update = renderer.overlay_update
    assert update is not None and len(update) == 3
    token, bottom, span = update
    assert token is changing and span == (renderer.right_panel_x, renderer.right_panel_x + renderer.panel_w)
    restored = changing.copy()
    box = span[0], 0, span[1], bottom
    restored.paste(next_frame.crop(box), box)
    assert restored.tobytes() == next_frame.tobytes()
    renderer._panel_cache.clear()
    reference = Image.fromarray(renderer._overlay_camera_base).copy()
    renderer._draw_hud(reference, latest, True)
    assert reference.tobytes() == next_frame.tobytes()
  finally:
    scene.close()


def test_speed_threshold_border_changes_even_when_integer_speed_label_stays_the_same():
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  try:
    hud = {**_changing_hud(), "enabled": False, "lat_active": False, "cruise_available": True, "v_ego": 0.299}
    first = _hud_overlay(renderer, hud)
    changed = _hud_overlay(renderer, {**hud, "v_ego": 0.301})
    assert renderer._current_speed_text(hud) == renderer._current_speed_text({**hud, "v_ego": 0.301})
    assert changed is not first and changed.getpixel((0, 0)) != first.getpixel((0, 0))
  finally:
    scene.close()


def test_hud_cache_does_not_round_path_inputs_or_ignore_unknown_fields(monkeypatch):
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  paths = []

  def path(_path, hud):
    paths.append((hud["v_ego"], hud["steering_angle"]))
    return None, 0.0, 0.0

  monkeypatch.setattr(renderer, "_render_path_layer", path)
  try:
    first_hud = _changing_hud()
    first = _hud_overlay(renderer, first_hud, valid=True)
    latest = {**first_hud, "v_ego": 20.010, "steering_angle": 14.4}
    assert _hud_overlay(renderer, latest, valid=True) is first
    assert paths == [(20.001, 14.1), (20.010, 14.4)]
    assert _hud_overlay(renderer, {**latest, "future_hud_field": 1}) is not first
  finally:
    scene.close()


@pytest.mark.parametrize("height", [480, 720])
def test_repaint_reuses_only_unchanged_tbt_rectangle_and_retains_previous_frames(height):
  scene = H264Scene(ASSETS, height=height)
  renderer = scene.renderer
  try:
    hud = {**_changing_hud(), "navdy_connected": True, "navdy_active": True, "navdy_guidance_valid": True,
           "navdy_turn_type": 1002, "navdy_distance": 1265, "navdy_next_turn_type": 117, "navdy_next_distance": 2340}
    first = _hud_overlay(renderer, hud)
    saved = first.tobytes()
    panel = renderer._tbt_cache_image
    assert panel is not None
    updated = {**hud, "navdy_distance": 1259, "v_ego": 21.5}
    reused = _hud_overlay(renderer, updated)
    assert reused is not first and renderer._tbt_cache_image is panel
    renderer._hud_cache_key = renderer._tbt_cache_key = None
    assert _hud_overlay(renderer, updated).tobytes() == reused.tobytes()
    panel = renderer._tbt_cache_image
    changed = _hud_overlay(renderer, {**updated, "navdy_turn_type": 1003})
    assert renderer._tbt_cache_image is not panel and changed.tobytes() != reused.tobytes()
    hidden = _hud_overlay(renderer, {**updated, "navdy_active": False})
    assert hidden.tobytes() != changed.tobytes() and first.tobytes() == saved
  finally:
    scene.close()
  assert renderer._tbt_cache_image is None


def test_tbt_updates_reuse_only_visually_identical_huds():
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  try:
    hud = {**_changing_hud(), "navdy_connected": True, "navdy_active": True, "navdy_guidance_valid": True,
           "navdy_turn_type": 1002, "navdy_distance": 1265, "navdy_next_turn_type": 117, "navdy_next_distance": 2340,
           "navdy_arrival_time": 1_700_000_000, "navdy_utc_offset_s": 32400, "navdy_destination_distance": 48201}
    first = _hud_overlay(renderer, hud)
    # All three distance labels and the local arrival minute still look the same.
    updated = {**hud, "navdy_distance": 1259, "navdy_next_distance": 2330, "navdy_destination_distance": 48199,
               "navdy_arrival_time": 1_700_000_001, "navdy_route_points": 40, "navdy_guidance_seen": True}
    assert _hud_overlay(renderer, updated) is first
    for change in ({"navdy_distance": 1190}, {"navdy_turn_type": 1003}, {"navdy_next_turn_type": 13},
                   {"navdy_next_distance": 2100}, {"navdy_destination_distance": 47900},
                   {"navdy_arrival_time": 1_700_000_060}, {"navdy_utc_offset_s": 0}, {"navdy_connected": False}):
      changed = _hud_overlay(renderer, {**updated, **change})
      assert changed is not first and changed.tobytes() != first.tobytes()
      first = _hud_overlay(renderer, updated)
    hidden = _hud_overlay(renderer, {**updated, "navdy_guidance_valid": False})
    assert _hud_overlay(renderer, {**updated, "navdy_active": False, "navdy_distance": 50}) is hidden
  finally:
    scene.close()


def test_hud_preparation_keeps_inputs_filters_and_publication_empty():
  scene = H264Scene(ASSETS, clock=lambda: 10)
  renderer = scene.renderer
  try:
    assert scene._snapshot is scene._video is None
    assert scene._state_received_at is scene._video_received_at is None
    assert scene.last_status == {"state_fresh": False, "video_fresh": False, "camera_drawn": False, "model_valid": False}
    assert renderer._last_render_at is renderer._blink_started_at is None
    assert renderer._hud_cache_key is renderer._hud_cache_image is None
    assert renderer._path_worker is renderer._path_executor is renderer._path_frame is None
    assert renderer.last_frame_timings == {}
    assert not renderer._lead_text_cache and not renderer._lead_info[0]
    assert renderer._overlay_base.shape == (480, 1920, 4)
    np.testing.assert_array_equal(renderer._overlay_base[:, :, :3], renderer.base_canvas)
    assert np.all(renderer._overlay_base[:, :, 3] == 255)
    camera = np.s_[renderer.camera_y:renderer.camera_y + renderer.camera_h,
                   renderer.camera_x:renderer.camera_x + renderer.camera_w]
    assert not np.any(renderer._overlay_camera_base[camera])
    assert 0 < len(renderer._text_cache) <= CACHE.text_entries
    assert 0 < renderer._text_cache_bytes <= CACHE.text_bytes
    assert renderer._text_cache_bytes == sum(glyph.byte_size for glyph in renderer._text_cache.values())
  finally:
    scene.close()


def test_first_waiting_hud_uses_prepared_glyphs_and_icons(monkeypatch):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  renderer = scene.renderer
  glyph_keys, icon_keys = set(renderer._text_cache), set(renderer._icon_cache)
  def no_cold_asset(*_args, **_kwargs):
    pytest.fail("the first waiting frame must not rasterize cold glyphs or resize icons")
  from openpilot.selfdrive.addon.cluster import cluster_renderer
  monkeypatch.setattr(cluster_renderer, "TextGlyph", no_cold_asset)
  monkeypatch.setattr(Image.Image, "resize", no_cold_asset)
  try:
    layers = scene.render_layers()
    assert layers.camera is layers.path is None
    assert layers.overlay.size == (1920, 480)
    assert set(renderer._text_cache) == glyph_keys and set(renderer._icon_cache) == icon_keys
    assert renderer._hud_cache_key is renderer._hud_cache_image is None
    assert scene._snapshot is scene._video is None
    assert scene._state_received_at is scene._video_received_at is None
  finally:
    scene.close()


@pytest.mark.parametrize("live", [False, True])
def test_prepared_hud_keeps_cold_reference_pixels_and_first_live_state(live):
  warm = H264Scene(ASSETS, clock=lambda: 10)
  cold = H264Scene(ASSETS, clock=lambda: 10)
  cold.renderer._text_cache.clear()
  cold.renderer._text_cache_bytes = 0
  cold.renderer._icon_cache.clear()
  cold.renderer._rotated_icon_cache.clear()
  try:
    if live:
      hud = {"v_ego": 26.5, "accel": 0.5, "enabled": True, "lat_active": True, "steering_angle": 14.5,
             "cruise_speed": 105, "set_speed": 105, "is_cruise_set": True, "tpms": [34, 35, 36, 37],
             "wifi_strength": 4, "gps_satellites": 12, "gps_bearing": 42, "distance_level": 3}
      for scene in (warm, cold):
        scene.update(_driving_state(hud=hud))
        scene.set_video(np.full((720, 1280, 3), 70, np.uint8))
    actual, reference = warm.render_layers(), cold.render_layers()
    assert actual.overlay.tobytes() == reference.overlay.tobytes()
    assert warm.last_status == cold.last_status
    np.testing.assert_array_equal(warm.renderer._source_to_panel, cold.renderer._source_to_panel)
    if live:
      assert warm.last_status == {"state_fresh": True, "video_fresh": True, "camera_drawn": True, "model_valid": True}
      assert warm._snapshot["hud"]["v_ego"] == 26.5
      np.testing.assert_array_equal(actual.path, reference.path)
      np.testing.assert_array_equal(actual.camera, reference.camera)
  finally:
    warm.close()
    cold.close()


@pytest.mark.parametrize("height,mapped", [(480, True), (480, False), (720, True)])
def test_top_row_update_matches_full_hud_and_does_not_modify_retained_layers(height, mapped):
  scene = H264Scene(ASSETS, height=height, clock=lambda: 10)
  reference = H264Scene(ASSETS, height=height, clock=lambda: 10)
  try:
    renderer = scene.renderer
    renderer._shared_rgba = mapped
    hud = dict(_changing_hud(), navdy_connected=True, navdy_active=True, navdy_guidance_valid=True,
               navdy_turn_type=151, navdy_distance=420, navdy_navi_type=0, left_blindspot=True, right_blindspot=True)
    scene.set_video(np.full((72, 128, 3), 50, np.uint8))
    scene.update(_state(hud=hud))
    previous = scene.render_layers()
    assert previous.overlay_update is None
    speed_rows = renderer.content_y + round(renderer.row_h)
    for changes, rows in (({"ignore_limit_timer": 5}, renderer.border_size),
                          ({"v_ego": 33., "accel": 1.25}, speed_rows),
                          ({"accel": -1.5}, speed_rows),
                          ({"v_ego": 277.5}, speed_rows),
                          ({"v_ego": 1.8, "ignore_limit_timer": 2700}, speed_rows),
                          ({"ignore_limit_timer": 0}, renderer.border_size),
                          ({"navdy_distance": 87}, None), ({"brake_pressed": True}, None),
                          ({"v_ego": 500.}, None), ({"v_ego": 30.}, None)):
      retained = previous.overlay.tobytes()
      hud.update(changes)
      scene.update(_state(hud=hud))
      current = scene.render_layers()
      if rows:
        assert current.overlay_update[0] is previous.overlay_token and current.overlay_update[1] == rows
        assert current.overlay.tobytes()[rows * renderer.target_w * 4:] == retained[rows * renderer.target_w * 4:]
        if "ignore_limit_timer" in changes:
          assert len(current.overlay_update) == 2
        else:
          left, right = current.overlay_update[2]
          assert 0 < left < right < current.overlay.width
          restored = previous.overlay.copy()
          box = left, 0, right, rows
          restored.paste(current.overlay.crop(box), box)
          assert restored.tobytes() == current.overlay.tobytes()
      else:
        assert current.overlay_update is None
      reference.renderer._hud_cache_key = None
      assert current.overlay.tobytes() == _hud_overlay(reference.renderer, hud).tobytes()
      assert previous.overlay.tobytes() == retained
      assert current.overlay_token is not previous.overlay_token
      previous = current
  finally:
    reference.close()
    scene.close()
  assert renderer.overlay_update is None


def test_unchanged_hud_reuses_pixels_while_camera_and_path_keep_updating(monkeypatch):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  draw = Mock(wraps=scene.renderer._draw_hud)
  monkeypatch.setattr(scene.renderer, "_draw_hud", draw)
  try:
    scene.update(_state())
    scene.set_video(np.full((720, 1280, 3), 50, np.uint8))
    first = scene.render_layers()
    retained = first.overlay.tobytes()
    scene.set_video(np.full((720, 1280, 3), 150, np.uint8))
    second = scene.render_layers()
    assert second.camera is not first.camera and not np.array_equal(first.camera, second.camera)
    assert second.overlay is first.overlay and second.overlay_token is first.overlay_token
    scene.update(_driving_state())
    third = scene.render_layers()
    assert third.path is not None and third.overlay is first.overlay
    assert draw.call_count == 1 and scene.last_frame_timings["hud_reused"] == 1
    assert first.overlay.tobytes() == retained
    renderer = scene.renderer
  finally:
    scene.close()
  assert renderer._hud_cache_key is renderer._hud_cache_image is None


def test_driving_overlay_ignores_park_counters_but_keeps_the_latest_trip_and_gps_status():
  scene = H264Scene(ASSETS, clock=lambda: 10)
  try:
    hud = _changing_hud()
    scene.update(_state(hud=hud))
    first = scene.render_layers()
    for seconds in range(1, 5):
      hud.update(trip_duration_s=seconds, trip_distance_km=seconds * 0.02, gps_satellites=seconds)
      scene.update(_state(hud=hud))
      layers = scene.render_layers()
      assert layers.overlay is first.overlay and layers.overlay_pixels is first.overlay_pixels
      assert scene._snapshot["hud"]["trip_duration_s"] == seconds
      assert scene._snapshot["hud"]["trip_distance_km"] == seconds * 0.02
    hud["gps_satellites"] = 0
    scene.update(_state(hud=hud))
    assert scene.render_layers().overlay.tobytes() != first.overlay.tobytes()
  finally:
    scene.close()


def test_driving_overlay_compares_selected_sign_text_and_rounded_set_speed():
  scene = H264Scene(ASSETS, clock=lambda: 10)
  try:
    renderer = scene.renderer
    hud = dict(_changing_hud(), nda_state=1, cam_limit_active=True, cam_limit_speed=80, cam_limit_speed_left_dist=1255,
               stock_limit_speed_left_dist=210, is_cruise_set=True, set_speed=80.1, cruise_speed=83)
    first = _hud_overlay(renderer, hud)
    hud.update(stock_limit_speed_left_dist=201, cam_limit_speed_left_dist=1251, set_speed=80.4)
    assert _hud_overlay(renderer, hud) is first
    for change in ({"cam_limit_speed_left_dist": 1249}, {"set_speed": 80.9}, {"cam_limit_speed_left_dist": 0}):
      hud.update(change)
      new = _hud_overlay(renderer, hud)
      assert new.tobytes() != first.tobytes()
      first = new
  finally:
    scene.close()


@pytest.mark.parametrize("updates", [
  {"is_metric": False}, {"hud": {"v_ego": 28, "enabled": True, "lat_active": True}},
  {"hud": {"v_ego": 20, "enabled": True, "lat_active": True, "steering_angle": 32}},
  {"hud": {"v_ego": 20, "enabled": True, "lat_active": True, "brake_pressed": True}},
  {"hud": {"v_ego": 20, "enabled": True, "lat_active": True, "tpms": [34, 35, 36, 37]}},
])
def test_current_hud_changes_render_immediately_and_match_an_uncached_scene(updates):
  scene, reference = H264Scene(ASSETS, clock=lambda: 10), H264Scene(ASSETS, clock=lambda: 10)
  try:
    pixels = np.zeros((720, 1280, 3), np.uint8)
    scene.set_video(pixels)
    reference.set_video(pixels)
    scene.update(_state())
    first = scene.render_layers()
    original = first.overlay.tobytes()
    scene.update(_state(**updates))
    reference.update(_state(**updates))
    changed, expected = scene.render_layers(), reference.render_layers()
    assert changed.overlay is not first.overlay and scene.last_frame_timings["hud_reused"] == 0
    assert changed.overlay.tobytes() == expected.overlay.tobytes()
    assert first.overlay.tobytes() == original
  finally:
    scene.close()
    reference.close()


def test_hud_cache_preserves_blinker_animation_and_resets_after_turn_off(monkeypatch):
  from openpilot.selfdrive.addon.cluster import cluster_renderer
  now = [10.0]
  monkeypatch.setattr(cluster_renderer, "time", SimpleNamespace(monotonic=lambda: now[0]))
  scene = H264Scene(ASSETS, clock=lambda: now[0])
  active = _state(hud={"v_ego": 20, "enabled": True, "lat_active": True, "left_blinker": True})
  try:
    scene.set_video(np.zeros((720, 1280, 3), np.uint8))
    scene.update(active)
    first = scene.render_layers()
    original = first.overlay.tobytes()
    now[0] += cluster_renderer.BLINKER.sequence_ms * 0.6 / 1000
    animated = scene.render_layers()
    assert animated.overlay is not first.overlay and animated.overlay.tobytes() != original
    assert first.overlay.tobytes() == original
    scene.update(_state())
    scene.render_layers()
    assert scene.renderer._blink_started_at is None
    scene.update(active)
    assert scene.render_layers().overlay.tobytes() == original
  finally:
    scene.close()


@pytest.mark.parametrize("left,right,guidance", [(True, False, False), (False, True, True), (True, True, True)])
def test_blinker_hud_reuses_only_matching_steps_and_matches_full_paint(monkeypatch, left, right, guidance):
  from openpilot.selfdrive.addon.cluster import cluster_renderer
  now = [10.0]
  monkeypatch.setattr(cluster_renderer, "time", SimpleNamespace(monotonic=lambda: now[0]))
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  assert renderer is not None
  hud = dict(_changing_hud(), left_blinker=left, right_blinker=right, left_blindspot=True,
             navdy_connected=guidance, navdy_active=guidance, navdy_guidance_valid=guidance, navdy_turn_type=117, navdy_distance=321)
  try:
    displayed = first = _hud_overlay(renderer, hud)
    original = first.tobytes()
    cycle = cluster_renderer.BLINKER.sequence_ms + cluster_renderer.BLINKER.pause_ms
    for ms in (1, 19, 41, 80, 140, 239, 300, 399, 401, cycle - 1, cycle + 1):
      now[0] = 10 + ms / 1000
      displayed = _hud_overlay(renderer, hud)
      if ms == 1:
        assert displayed is first
      if ms == cycle - 1:
        assert renderer.last_frame_timings["hud_reused"] == 1
      reference = Image.fromarray(renderer._overlay_camera_base).copy()
      renderer._draw_hud(reference, hud, True)
      assert displayed.tobytes() == reference.tobytes()
    assert first.tobytes() == original
    assert displayed.tobytes() == original
    assert _hud_overlay(renderer, {**hud, "right_blindspot": True}) is not displayed
  finally:
    scene.close()


@pytest.mark.parametrize("height", [480, 720])
def test_blinker_strips_preserve_overlapping_pixels_and_follow_navigation(height, monkeypatch):
  from openpilot.selfdrive.addon.cluster import cluster_renderer
  now = [10.0]
  monkeypatch.setattr(cluster_renderer, "time", SimpleNamespace(monotonic=lambda: now[0]))
  scene = H264Scene(ASSETS, height=height)
  renderer = scene.renderer
  assert renderer is not None
  hud = {"left_blinker": True, "right_blinker": True}
  try:
    for width in (renderer._tbt_width, 0, renderer._tbt_width):
      for step in renderer._blinker_steps(hud, width):
        blank = Image.fromarray(renderer._overlay_camera_base).copy()
        expected = blank.copy()
        ClusterRenderer._draw_blinker_step(renderer, expected, step)
        renderer._draw_blinker_step(blank, step)
        assert blank.tobytes() == expected.tobytes()
        reload = Image.fromarray(renderer._overlay_camera_base).copy()
        renderer._draw_blinker_step(reload, step)
        assert reload.tobytes() == expected.tobytes()
        if width:
          assert renderer._blinker_cache[step.name, step.index][0] == step
        left, top, right, bottom = step.bounds()
        warning = Image.fromarray(renderer._overlay_camera_base).copy()
        warning.paste((244, 15, 15, 127), (left, top, right, bottom))
        expected = warning.copy()
        ClusterRenderer._draw_blinker_step(renderer, expected, step)
        renderer._draw_blinker_step(warning, step)
        assert warning.tobytes() == expected.tobytes()
    assert len(renderer._blinker_cache) == 2
  finally:
    scene.close()
  assert not renderer._blinker_cache


def test_blinker_snapshot_is_sampled_once_and_prefetch_cannot_reset_it(prefetch_scene, monkeypatch):
  from openpilot.selfdrive.addon.cluster import cluster_renderer
  renderer = prefetch_scene.renderer
  clock = Mock(side_effect=[10.0, 10.01, 10.45])
  monkeypatch.setattr(cluster_renderer, "time", SimpleNamespace(monotonic=clock))
  active = dict(_changing_hud(), left_blinker=True)
  first = _hud_overlay(renderer, active)
  renderer.prepare_hud(_changing_hud())
  renderer._hud_prefetch.future.result(timeout=5)
  assert renderer._blink_started_at == 10000
  assert _hud_overlay(renderer, active) is first
  paused = _hud_overlay(renderer, active)
  assert paused is not first and renderer.overlay_update is None
  assert clock.call_count == 3
  _hud_overlay(renderer, _changing_hud())
  assert renderer._blink_started_at is None


@pytest.mark.parametrize("elapsed,accepted", [(0.001, True), (0.2, False), (0.45, False)])
def test_blinker_prefetch_requires_same_display_step(prefetch_scene, monkeypatch, elapsed, accepted):
  from openpilot.selfdrive.addon.cluster import cluster_renderer
  now = [10.0]
  monkeypatch.setattr(cluster_renderer, "time", SimpleNamespace(monotonic=lambda: now[0]))
  renderer = prefetch_scene.renderer
  active = dict(_changing_hud(), left_blinker=True, right_blinker=True, navdy_connected=True, navdy_active=True,
                navdy_guidance_valid=True, navdy_turn_type=117, navdy_distance=321)
  renderer.prepare_hud(active)
  assert renderer._blink_started_at is None and renderer._hud_prefetch.future is None
  _hud_overlay(renderer, active)
  now[0] += 0.1
  renderer.prepare_hud(active)
  renderer._hud_prefetch.future.result(timeout=5)
  now[0] += elapsed
  displayed = _hud_overlay(renderer, active)
  assert renderer.last_frame_timings["hud_prepared"] == int(accepted)
  assert renderer._blink_started_at == 10000 and renderer._hud_prefetch.painter._blink_started_at is None
  reference = Image.fromarray(renderer._overlay_camera_base).copy()
  renderer._draw_hud(reference, active, True)
  assert displayed.tobytes() == reference.tobytes()


def test_cached_hud_never_retains_expired_data_or_waiting_labels():
  now = [10.0]
  scene = H264Scene(ASSETS, clock=lambda: now[0])
  try:
    pixels = np.zeros((720, 1280, 3), np.uint8)
    scene.set_video(pixels)
    scene.update(_state())
    first = scene.render_layers()
    original = first.overlay.tobytes()
    assert scene.render_layers().overlay is first.overlay
    now[0] = 10.6
    scene.set_video(pixels)
    stale = scene.render_layers()
    assert not scene.last_status["state_fresh"] and scene.last_status["video_fresh"]
    assert stale.overlay is not first.overlay and stale.overlay.tobytes() != original
    assert first.overlay.tobytes() == original
    scene.update(_state())
    restored = scene.render_layers()
    assert restored.overlay.tobytes() == original
    assert scene.last_status["state_fresh"]
    now[0] = 11.2
    scene.update(_state())
    expired_camera = scene.render_layers()
    assert expired_camera.camera is None and expired_camera.overlay is not restored.overlay
    assert expired_camera.overlay.getpixel((900, 250))[3] == 255
  finally:
    scene.close()


@pytest.mark.parametrize("raw_size,decoded_size", [((1344, 760), (1280, 720)), ((1600, 1200), (960, 720))])
@pytest.mark.parametrize("rotate", [False, True])
def test_gpu_layers_keep_raw_projection_crop_layout_and_software_fallback(raw_size, decoded_size, rotate):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  state = _state(source_size=list(raw_size), rotate_180=rotate)
  width, height = decoded_size
  rgb = np.empty((height, width, 3), dtype=np.uint8)
  rgb[:, :, 0] = np.linspace(50, 200, height).astype(np.uint8)[:, None]
  rgb[:, :, 1] = np.linspace(50, 200, width).astype(np.uint8)[None, :]
  rgb[:, :, 2] = 100
  scene.update(state)
  scene.set_video(rgb)
  expected = np.asarray(scene.render()).astype(int)
  layers = scene.render_layers()
  actual = np.asarray(layers.to_image()).astype(int)
  # Contrast is applied before GPU sampling rather than after CPU sampling.
  # The crop/projection stays identical; interpolation rounding differs <=2.
  assert np.abs(actual - expected).max() <= 2
  _, transform = source_panel_geometry(raw_size, (scene.renderer.camera_w, scene.renderer.camera_h))
  transform[0, 2] += scene.renderer.camera_x
  transform[1, 2] += scene.renderer.camera_y
  np.testing.assert_array_equal(scene.renderer._source_to_panel, transform)
  assert layers.overlay.mode == "RGBA" and layers.rotate_180 == rotate
  assert layers.overlay.getpixel((900, 250))[3] == 0
  np.testing.assert_array_equal(rgb[:, :, 2], 100)


@pytest.mark.parametrize("contrast,rotate", [(1.08, False), (0.75, True)])
def test_decoder_planes_stay_native_through_scene_and_keep_same_frame_on_fallback(monkeypatch, contrast, rotate):
  av = pytest.importorskip("av")
  height, width = 120, 224
  y, x = np.indices((height, width))
  rgb = np.stack((40 + x // 2, 40 + y, 70 + (x + y) // 3), axis=2).astype(np.uint8)
  frame = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format="yuv420p")
  native = YuvCameraFrame.from_frame(frame)
  assert native is not None
  scene = H264Scene(ASSETS, clock=lambda: 10)
  try:
    scene.update(_state(rotate_180=rotate, camera_contrast=contrast))
    scene.set_video(native, take_ownership=True)
    with monkeypatch.context() as no_rgb:
      no_rgb.setattr(YuvCameraFrame, "to_rgb", lambda _frame: pytest.fail("native camera requested RGB pixels"))
      layers = scene.render_layers()
      assert scene.render_layers().camera is layers.camera is native and scene._camera_executor is None
    assert layers.camera_contrast == contrast
    decoded_rgb = frame.to_ndarray(format="rgb24")
    # Drop GPU support with this very frame still retained. Both layer
    # fallback and the non-layered scene must preserve the normal RGB view.
    fallback_pixels = np.asarray(layers.to_image()).astype(int)
    software = np.asarray(scene.render())
    scene.set_video(decoded_rgb, take_ownership=True)
    np.testing.assert_array_equal(scene.render(), software)
    old_layers = np.asarray(scene.render_layers().to_image()).astype(int)
    assert np.abs(fallback_pixels - old_layers).max() <= 2
  finally:
    scene.close()


def test_layer_camera_cache_owns_pixels_and_rebuilds_for_contrast_and_source_changes():
  scene = H264Scene(ASSETS, clock=lambda: 10)
  scene.update(_state())
  source = np.full((720, 1280, 3), 50, np.uint8)
  scene.set_video(source)
  first = scene.render_layers()
  assert scene.render_layers().camera is first.camera
  source.fill(250)
  assert first.camera[0, 0, 0] < 60
  scene.update(_state(camera_contrast=1.5))
  changed = scene.render_layers()
  assert changed.camera is not first.camera
  assert changed.camera[0, 0, 0] < first.camera[0, 0, 0]
  scene.set_video(source)
  assert scene.render_layers().camera[0, 0, 0] == 255
  scene.close()
  assert scene._layer_pixels is None and scene.renderer is None


@pytest.mark.parametrize("contrast", [0.5, 0.75, 1.0, 1.08, 1.5, 2.0])
def test_camera_worker_packs_exact_rgb_contrast_with_opaque_alpha(contrast):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  color = np.array([32, 127, 223], np.uint8)
  source = np.empty((720, 1280, 3), np.uint8)
  source[:] = color
  try:
    scene.update(_state(camera_contrast=contrast))
    scene.set_video(source, take_ownership=True)
    layers = scene.render_layers()
    assert layers.camera.shape[2] == 4 and layers.camera.flags.c_contiguous
    expected = scene._contrast_lut[color]
    assert np.all(layers.camera[:, :, :3] == expected)
    assert np.all(layers.camera[:, :, 3] == 255)
    assert np.all(source == color)
    # Even low contrast must leave the camera opaque in software fallback.
    fallback = layers.to_image()
    x, y, width, height = layers.camera_rect
    assert fallback.getpixel((x + width // 2, y + height // 2)) == tuple(map(int, expected))
    assert scene.render_layers().camera is layers.camera
  finally:
    scene.close()


def test_camera_preparation_overlaps_cpu_hud_work_and_closes_its_only_worker(monkeypatch):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  scene.update(_state())
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  owner = threading.get_ident()
  camera_entered, hud_entered = threading.Event(), threading.Event()
  prepare, render = scene._prepare_camera_layer, scene.renderer.render_overlay

  def camera(*args):
    assert threading.get_ident() != owner
    camera_entered.set()
    assert hud_entered.wait(2), "camera preparation must overlap HUD work"
    return prepare(*args)

  def hud(*args):
    assert threading.get_ident() == owner
    hud_entered.set()
    assert camera_entered.wait(2)
    return render(*args)

  monkeypatch.setattr(scene, "_prepare_camera_layer", camera)
  monkeypatch.setattr(scene.renderer, "render_overlay", hud)
  try:
    assert scene.render_layers().camera is not None
    threads = list(scene._camera_executor._threads)
    assert len(threads) == 1
  finally:
    scene.close()
  assert not any(thread.is_alive() for thread in threads)


def test_expired_video_and_model_never_keep_gpu_camera_or_path_visible(monkeypatch):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  scene.update(_driving_state())
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  draw_path = Mock(wraps=scene.renderer._draw_model_path)
  monkeypatch.setattr(scene.renderer, "_draw_model_path", draw_path)
  assert scene.render_layers().camera is not None
  assert draw_path.call_count == 1
  scene.update(_state(model_age_ms=501), received_at=10.1)
  scene.render_layers(now=10.1)
  assert draw_path.call_count == 1
  scene.update(_state(), received_at=10.6)
  expired = scene.render_layers(now=10.6)
  assert expired.camera is None and not scene.last_status["video_fresh"]
  assert not scene.last_status["model_valid"] and draw_path.call_count == 1
  assert expired.overlay.getpixel((900, 250))[3] == 255
  scene.close()


def test_camera_path_and_hud_overlap_without_queuing_old_frames(monkeypatch):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  scene.renderer._parallel_path = True
  scene.update(_driving_state())
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  owner = threading.get_ident()
  rendezvous = threading.Barrier(3, timeout=3)
  workers = set()
  prepare, path, hud = scene._prepare_camera_layer, scene.renderer._render_path_layer, scene.renderer._draw_hud

  def camera_job(*args):
    workers.add(threading.get_ident())
    rendezvous.wait()
    return prepare(*args)

  def path_job(*args):
    workers.add(threading.get_ident())
    rendezvous.wait()
    return path(*args)

  def hud_job(*args):
    assert threading.get_ident() == owner
    rendezvous.wait()
    return hud(*args)

  monkeypatch.setattr(scene, "_prepare_camera_layer", camera_job)
  monkeypatch.setattr(scene.renderer, "_render_path_layer", path_job)
  monkeypatch.setattr(scene.renderer, "_draw_hud", hud_job)
  try:
    result = scene.render_layers()
    assert result.camera is not None and result.path is not None
    assert len(workers) == 2 and owner not in workers
    assert scene.last_frame_timings["path_wait"] >= 0
    threads = [*scene._camera_executor._threads, *scene.renderer._path_executor._threads]
    assert len(threads) == 2
  finally:
    scene.close()
  assert not any(thread.is_alive() for thread in threads)


@pytest.mark.parametrize("failure", ["hud", "path"])
def test_failed_frame_joins_all_workers_before_returning(monkeypatch, failure):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  scene.renderer._parallel_path = True
  scene.update(_driving_state())
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  rendezvous = threading.Barrier(3, timeout=3)
  camera_done, path_done = threading.Event(), threading.Event()
  prepare = scene._prepare_camera_layer

  def camera_job(*args):
    rendezvous.wait()
    result = prepare(*args)
    camera_done.set()
    return result

  def path_job(*args):
    rendezvous.wait()
    path_done.set()
    if failure == "path":
      raise RuntimeError("path failed")
    return None, 0.0, 0.0

  def hud_job(*args):
    rendezvous.wait()
    if failure == "hud":
      raise RuntimeError("hud failed")

  monkeypatch.setattr(scene, "_prepare_camera_layer", camera_job)
  monkeypatch.setattr(scene.renderer, "_render_path_layer", path_job)
  monkeypatch.setattr(scene.renderer, "_draw_hud", hud_job)
  try:
    with pytest.raises(RuntimeError, match=f"{failure} failed"):
      scene.render_layers()
    assert camera_done.is_set() and path_done.is_set()
  finally:
    scene.close()


@pytest.mark.parametrize("rotate", [False, True])
def test_parallel_layers_match_serial_pixels_filters_and_retained_frames(monkeypatch, rotate):
  import openpilot.selfdrive.addon.cluster.cluster_renderer as common_renderer
  clock = [10.0]
  monkeypatch.setattr(common_renderer.time, "monotonic", lambda: clock[0])
  serial, parallel = [H264Scene(ASSETS, clock=lambda: clock[0]) for _ in range(2)]
  serial.renderer._parallel_path, parallel.renderer._parallel_path = False, True
  retained = []
  try:
    for i in range(8):
      clock[0] += 0.05
      state = _driving_state(rotate_180=rotate, is_metric=i % 2 == 0,
                             model_age_ms=501 if i == 4 else 0)
      state["hud"].update(steering_angle=i * 12.0, v_ego=20 + i, left_blinker=True,
                          left_blindspot=True, gps_satellites=12, wifi_strength=4)
      state["path"]["leads"][0]["d_rel"] += i
      rgb = np.full((720, 1280, 3), 60 + i, np.uint8)
      layers = []
      for scene in (serial, parallel):
        scene.update(state)
        scene.set_video(rgb)
        layers.append(scene.render_layers())
      expected, actual = layers
      np.testing.assert_array_equal(np.asarray(actual.overlay), np.asarray(expected.overlay))
      if expected.path is not None:
        np.testing.assert_array_equal(actual.path, expected.path)
        retained.append((actual.path, actual.path.copy()))
      else:
        assert actual.path is None
      assert parallel.last_status == serial.last_status
      np.testing.assert_array_equal(np.asarray(actual.to_image()), np.asarray(expected.to_image()))
    for original, copy in retained:
      np.testing.assert_array_equal(original, copy)
  finally:
    serial.close()
    parallel.close()


def test_empty_path_skips_large_transparent_canvas_and_worker():
  scene = H264Scene(ASSETS, clock=lambda: 10)
  scene.renderer._parallel_path = True
  try:
    scene.update(_state())
    scene.set_video(np.zeros((720, 1280, 3), np.uint8))
    assert scene.render_layers().path is None
    assert scene.renderer._path_executor is None and scene.renderer._path_frame is None
  finally:
    scene.close()


def test_path_text_uses_an_independent_font_and_cache_while_hud_draws(monkeypatch):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  renderer = scene.renderer
  renderer._parallel_path = True
  scene.update(_driving_state())
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  hud_entered, labels_done = threading.Event(), threading.Event()
  owner = threading.get_ident()
  draw_hud, draw_leads = renderer._draw_hud, renderer._draw_lead_indicator
  prepared_text = dict(renderer._text_cache)

  def hud(*args):
    assert threading.get_ident() == owner
    hud_entered.set()
    assert labels_done.wait(3), "path labels must not need the HUD cache or font"
    return draw_hud(*args)

  def leads(*args):
    assert threading.get_ident() != owner
    assert hud_entered.wait(3)
    result = draw_leads(*args)
    assert renderer._lead_font is not renderer.font_unit
    assert renderer._lead_font.font is not renderer.font_unit.font
    assert renderer._lead_text_cache and dict(renderer._text_cache) == prepared_text
    labels_done.set()
    return result

  monkeypatch.setattr(renderer, "_draw_hud", hud)
  monkeypatch.setattr(renderer, "_draw_lead_indicator", leads)
  try:
    layers = scene.render_layers()
    assert layers.path is not None
    assert scene.last_frame_timings["path_labels"] >= 0
    assert scene.last_frame_timings["hud_cpu"] >= 0
  finally:
    scene.close()
  assert renderer._lead_font is None and not renderer._lead_text_cache


def test_first_live_lead_uses_prepared_private_faces_without_opening_fonts(monkeypatch):
  scene = H264Scene(ASSETS, clock=lambda: 10)
  renderer = scene.renderer
  renderer._parallel_path = True
  root_font, async_font = renderer._lead_font, renderer._path_lead_font
  assert root_font is not None and async_font is not None
  assert len({id(root_font.font), id(async_font.font), id(renderer.font_unit.font)}) == 3
  assert not renderer._lead_text_cache
  monkeypatch.setattr(renderer.font_unit, "font_variant", lambda *_args, **_kwargs:
                      pytest.fail("streaming must not open a new lead font face"))
  try:
    scene.update(_driving_state())
    scene.set_video(np.zeros((720, 1280, 3), np.uint8))
    assert scene.render_layers().path is not None
    assert renderer._lead_font is root_font and renderer._lead_text_cache
    scene.set_gpu_camera(True)
    scene.render_layers()
    painter, worker = renderer._path_painter, renderer._path_worker
    if worker._future is not None:
      worker._future.result(timeout=3)
    scene.render_layers()
    assert painter._lead_font is async_font and painter._lead_text_cache
    assert painter._lead_font.font is not renderer._lead_font.font
  finally:
    scene.close()
  assert renderer._lead_font is renderer._path_lead_font is None


def test_independent_lead_glyphs_keep_existing_pixels_and_bounded_memory():
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  prepared_text = dict(renderer._text_cache)
  try:
    for i in range(100):
      label = f"{i} km/h"
      expected = TextGlyph(label, renderer.font_unit, 2, anchor="ms")
      actual = renderer._lead_glyph(label)
      assert (actual.anchor_x, actual.anchor_y) == (expected.anchor_x, expected.anchor_y)
      np.testing.assert_array_equal(np.asarray(actual.colored((255, 255, 255), (0, 0, 0))),
                                    np.asarray(expected.colored((255, 255, 255), (0, 0, 0))))
    assert len(renderer._lead_text_cache) <= 64 and renderer._lead_text_bytes <= 2 * 1024 * 1024
    assert renderer._lead_text_bytes == sum(glyph.byte_size for glyph in renderer._lead_text_cache.values())
    assert dict(renderer._text_cache) == prepared_text
  finally:
    scene.close()


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("channels", [3, 4])
def test_batched_lane_projection_keeps_original_clipping_order_and_pixels(monkeypatch, seed, channels):
  scene = H264Scene(ASSETS)
  renderer = scene.renderer
  rng = np.random.default_rng(seed)
  state = _driving_state()
  path = state["path"]
  # Different line lengths, near/behind-camera points and off-screen geometry
  # exercise clipping independently for every boundary in the batch.
  xs = [-5, 0, 0.001, *range(1, 131, 4)]
  lines = []
  for i in range(6):
    count = len(xs) - i
    lines.append([xs[:count], (rng.normal(0, 0.2, count) + (i - 3) * 1.8).tolist(),
                  rng.normal(0, 0.12, count).tolist()])
  path.update(lane_lines=[*lines[:4], [[], [], []]], lane_line_probs=[0.5, 0.9, 0, 0.7],
              road_edges=lines[4:], road_edge_stds=[0.1, 1.2])
  renderer._source_to_panel = np.array([[0.95, 0, renderer.camera_x],
                                        [0, 0.96, renderer.camera_y - 140], [0, 0, 1]], np.float32)
  expected = np.zeros((renderer.camera_h, renderer.camera_w, channels), np.uint8)
  actual = expected.copy()
  renderer._color_blender = ColorBlendWorkspace(renderer.camera_w, channels=channels)
  try:
    ClusterRenderer._draw_lane_lines(renderer, expected, path, path["calib_transform"])
    project = Mock(wraps=renderer._project_points)
    monkeypatch.setattr(renderer, "_project_points", project)
    renderer._draw_lane_lines(actual, path, path["calib_transform"])
    np.testing.assert_array_equal(actual, expected)
    assert project.call_count == 1
  finally:
    scene.close()


@pytest.mark.parametrize("cores,override,expected", [(8, None, True), (4, None, True), (2, None, False), (8, "0", False)])
def test_path_parallelism_respects_available_cores_and_opt_out(monkeypatch, cores, override, expected):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import scene_layers
  monkeypatch.setattr(scene_layers.os, "sched_getaffinity", lambda _pid: set(range(cores)), raising=False)
  if override is None:
    monkeypatch.delenv("CLUSTER_PARALLEL_PATH", raising=False)
  else:
    monkeypatch.setenv("CLUSTER_PARALLEL_PATH", override)
  scene = H264Scene(ASSETS)
  assert scene.renderer._parallel_path is expected
  scene.close()


@pytest.mark.parametrize("color,alpha", [((201, 34, 49, 100), 0.6), ((255, 255, 255, 255), 0.7), ((10, 230, 80), 0.4)])
def test_transparent_lane_and_edge_polygons_match_existing_alpha(color, alpha):
  base = np.full((190, 240, 3), 80, np.uint8)
  polygon = np.array([[-20, 180], [20, 5], [170, 35], [230, 150]], dtype=np.int32)
  expected = base.copy()
  ClusterRenderer._fill_polygon_alpha(expected, polygon, color, alpha)
  overlay = np.zeros((190, 240, 4), np.uint8)
  LayeredRenderer._fill_polygon_alpha(overlay, polygon, color, alpha)
  actual = Image.alpha_composite(Image.fromarray(base).convert("RGBA"), _straight_path(overlay)).convert("RGB")
  assert np.abs(np.asarray(actual).astype(int) - expected.astype(int)).max() <= 1
  # Pixels outside a polygon stay transparent rather than hiding the camera.
  assert overlay[0, 239, 3] == 0


def test_overlapping_gradient_path_and_lanes_blend_in_order():
  polygon = np.array([[5, 15], [35, 5], [65, 50], [15, 60]], dtype=np.int32)
  colors = [(13, 248, 122, 102), (114, 255, 92, 89), (114, 255, 92, 0)]
  base = np.full((64, 72, 3), 80, np.uint8)
  expected = base.copy()
  ClusterRenderer._fill_polygon_alpha(expected, polygon, (255, 255, 255), 0.4)
  ClusterRenderer._fill_polygon_gradient(expected, polygon, colors, [0, 0.5, 1])
  overlay = np.zeros((64, 72, 4), np.uint8)
  LayeredRenderer._fill_polygon_alpha(overlay, polygon, (255, 255, 255), 0.4)
  LayeredRenderer._fill_polygon_gradient(overlay, polygon, colors, [0, 0.5, 1])
  actual = Image.alpha_composite(Image.fromarray(base).convert("RGBA"), _straight_path(overlay)).convert("RGB")
  assert np.abs(np.asarray(actual).astype(int) - expected.astype(int)).max() <= 2

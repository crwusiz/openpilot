from copy import deepcopy
from pathlib import Path
import re
import shutil
import subprocess
import sys
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from PIL import Image, ImageChops

from openpilot.common.testing import stub
from openpilot.selfdrive.addon.cluster import cluster_renderer
from openpilot.selfdrive.addon.cluster.cluster_renderer import ICONS, ClusterRenderer
from openpilot.selfdrive.addon.cluster.cluster_render_support import park_pairing_button_bounds
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import scene_layers
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_scene import H264Scene, source_panel_geometry
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.scene_layers import LayeredRenderer
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import TBT


ASSETS = Path(__file__).resolve().parents[5] / "assets"
CLUSTER = Path(__file__).resolve().parents[3]
TRIP_ICONS = {"trip_distance", "trip_duration", "trip_arrival"}


def snapshot(source_size=(1344, 760), **overrides):
  state = {
    "model_valid": True, "hud": {"v_ego": 20.0, "accel": 0.0, "enabled": True, "lat_active": True},
    "path": {"path_x": [], "path_y": [], "path_z": [], "calib_transform": None},
    "source_size": None if source_size is None else list(source_size), "is_metric": True, "rotate_180": False,
  }
  state.update(overrides)
  return state


@pytest.fixture
def scene():
  return H264Scene(ASSETS, clock=lambda: 10.0)


def test_required_assets_keep_original_font_sizes_and_all_hud_icons(scene):
  assert scene.renderer.font_current_speed.size == 92
  assert scene.renderer.font_speed.size == 58
  assert scene.renderer.font_value.size == 42
  assert scene.renderer.font_unit.size == 20
  for name in ("speed", "current_speed", "value", "unit", "current_unit", "small", "label", "warning"):
    assert Path(getattr(scene.renderer, f"font_{name}").path).name == "NotoSansKR-Bold.ttf"
  assert set(scene.renderer.icons) == set(scene.renderer.icon_paths) | TRIP_ICONS
  manifest = Path(__file__).resolve().parents[1] / "receiver_assets.txt"
  assets = manifest.read_text().splitlines()
  assert len(set(assets)) == len(assets)
  assert set(assets) == {
    "assets/fonts/NotoSansKR-Bold.ttf",
    "assets/icons/ioniq5_park.png",
    *(f"assets/{path}" for path in scene.renderer.icon_paths.values()),
  }


def test_tbt_catalog_keeps_named_visual_and_language_variants():
  catalog = ASSETS / "nav_tbt"
  paths = {path.stem: path for path in catalog.glob("direction_*.png")}
  variants = {stem for stem in paths if stem.endswith("_dark")}
  base = paths.keys() - variants
  assert len(base) == 83
  assert len(variants) == 45
  assert {"direction_rotary_exit_12_oclock_dark", "direction_turn_unprotected_left_ko_dark", "direction_turn_unprotected_left_en_dark"} <= variants
  for name in ("turn_unprotected_left", "waypoint", "destination"):
    assert {f"direction_{name}_ko", f"direction_{name}_en"} <= base
  for stem, path in paths.items():
    assert not re.search(r"_(?:day|night|detail|dark_gray)(?:_|$)|_(?:small|alt|\d+x\d+)$", stem)
    with Image.open(path) as icon:
      assert icon.size == (72, 72)
      assert icon.getchannel("A").getbbox(), path.name
      if stem in variants:
        primary_stem = stem.removesuffix("_dark")
        assert primary_stem in base, path.name
        with Image.open(paths[primary_stem]) as primary:
          assert icon.convert("RGBA").tobytes() != primary.convert("RGBA").tobytes(), path.name


def test_cluster_selects_current_korean_icons_and_preserves_converted_codes():
  assert sum(map(len, TBT.codes_by_image.values())) == len(TBT.image_by_code)
  expected = {p.relative_to(ASSETS).as_posix() for p in (ASSETS / "nav_tbt").glob("direction_*.png")
              if not p.stem.endswith(("_en", "_dark")) and p.stem != "direction_service_area_cafe"}
  packaged = {path for path in LayeredRenderer.icon_paths.values() if path.startswith("nav_tbt/")}
  assert len(expected) == 79
  assert expected == packaged == {path for code, path in TBT.image_by_code.items() if code >= 1000}
  for converted, native in ((101, 1066), (104, 1067), (117, 1005), (119, 1056), (121, 1044), (151, 1085)):
    assert TBT.image_by_code[converted] == TBT.image_by_code[native]


def test_carrot_legacy_groups_and_naver_guide_codes_stay_distinct():
  assert [TBT.image_by_code[code] for code in (13, 73, 114, 132)] == [
    "navigation/direction_turn_right.png", "navigation/direction_fork_right.png",
    "navigation/direction_off_ramp_slight_right.png", "navigation/direction_rotary_slight_right.png",
  ]
  assert [TBT.image_by_code[code] for code in (75, 105, 140)] == [
    "navigation/direction_fork_left.png", "navigation/direction_off_ramp_slight_left.png", "navigation/direction_rotary_slight_left.png",
  ]
  assert all(code not in TBT.image_by_code for code in range(51, 56))
  # The same numbers in Carrot's synthetic maneuver table have different meanings.
  assert 1000 not in TBT.image_by_code and 1007 not in TBT.image_by_code
  assert TBT.image_by_code[1001] == "nav_tbt/direction_turn_straight.png"
  assert TBT.image_by_code[1002] == "nav_tbt/direction_turn_left.png"
  assert TBT.image_by_code[1003] == "nav_tbt/direction_turn_right.png"
  assert TBT.image_by_code[1006] == "nav_tbt/direction_turn_uturn.png"


@pytest.mark.parametrize("pedal_state, expected", [
  ({}, []),
  ({"gas_pressed": True}, ["accel_pressed"]),
  ({"brake_pressed": True, "gas_pressed": True}, ["brake_pressed"]),
  ({"autohold_state": 1, "brake_pressed": True}, ["autohold_active"]),
  ({"autohold_state": 2, "gas_pressed": True}, ["autohold_warning"]),
])
def test_cluster_pedal_cell_shows_auto_hold_with_priority(scene, monkeypatch, pedal_state, expected):
  draw_icon = Mock(wraps=scene.renderer._icon)
  monkeypatch.setattr(scene.renderer, "_icon", draw_icon)
  scene.update(snapshot(hud=pedal_state))
  scene.render()
  pedal_icons = {"accel_pressed", "brake_pressed", "autohold_active", "autohold_warning"}
  assert [call.args[1] for call in draw_icon.call_args_list if call.args[1] in pedal_icons] == expected


_CAMERA_BADGE = "icons/speed_camera.png"
_CAMERA_LIMIT = "nav_sdi/speed_camera_limit.png"
_SIGNAL_LIMIT = "nav_sdi/speed_signal_camera.png"
_ROAD_LIMIT = "nav_sdi/roadLlimit_speed.png"


@pytest.mark.parametrize("hud, top_icon, top_text, middle_icon, caption", [
  ({"cam_type": 0}, _SIGNAL_LIMIT, ["60", "280 m"], _CAMERA_BADGE, "신호·과속"),
  ({"cam_type": 1, "cam_limit_speed_left_dist": 377}, _SIGNAL_LIMIT, ["60", "377 m"], _CAMERA_BADGE, "신호·과속"),
  ({"cam_type": 7}, _CAMERA_LIMIT, ["60", "280 m"], _CAMERA_BADGE, "이동식"),
  ({"cam_type": 8, "cam_limit_speed": 110}, _CAMERA_LIMIT, ["110", "280 m"], _CAMERA_BADGE, "박스형"),
  ({"cam_type": 75}, _CAMERA_LIMIT, ["60", "280 m"], _CAMERA_BADGE, "후면"),
  ({"cam_type": 76, "cam_limit_speed_left_dist": -10}, _SIGNAL_LIMIT, ["60"], _CAMERA_BADGE, "후면 신호·과속"),
  ({"cam_type": 0, "section_limit_speed": 80, "section_left_dist": 1500}, _CAMERA_LIMIT, ["80", "1.5 km"], _CAMERA_BADGE, "구간"),
  ({"nda_state": 0, "stock_section_active": True, "stock_limit_speed": 80}, _CAMERA_LIMIT, ["80"], _CAMERA_BADGE, "구간"),
  ({"cam_type": 87, "cam_limit_active": False, "cam_limit_speed": 0}, _ROAD_LIMIT, ["50"], _CAMERA_BADGE, "구간"),
  ({"cam_type": 999}, None, ["60", "280 m"], _CAMERA_BADGE, "단속"),
  ({"nda_state": 0, "cam_type": 0, "stock_limit_speed": 90}, None, ["90"], _CAMERA_BADGE, "과속"),
  ({"nda_state": 0, "stock_limit_speed": 80, "speed_camera": False}, _ROAD_LIMIT, ["80"], None, None),
  ({"cam_type": 0, "cam_limit_active": False, "speed_camera": False}, _ROAD_LIMIT, ["50"], None, None),
  ({"cam_type": 20, "school_zone": True, "cam_limit_speed": 30, "cam_limit_speed_left_dist": 1},
   None, ["30", "1 m"], "nav_sdi/school_zone.png", "어린이보호"),
  ({"cam_type": 21, "cam_limit_active": False}, _ROAD_LIMIT, ["50"], None, None),
  ({"nda_state": 0, "stock_road_limit_speed": 30, "school_zone": True}, _ROAD_LIMIT, ["30"], "nav_sdi/school_zone.png", "어린이보호"),
  ({"cam_type": 22, "speed_bump": True, "school_zone": True}, None, ["60", "280 m"], "nav_sdi/speed_bump.png", "과속방지턱"),
  ({"nda_state": 0, "stock_road_limit_speed": 30, "speed_bump": True}, _ROAD_LIMIT, ["30"], "nav_sdi/speed_bump.png", "과속방지턱"),
])
def test_cluster_sdi_speed_distance_and_category_rows(scene, monkeypatch, hud, top_icon, top_text, middle_icon, caption):
  renderer = scene.renderer
  draw_icon = Mock(wraps=renderer._icon)
  draw_text = Mock(wraps=renderer._centered)
  monkeypatch.setattr(renderer, "_icon", draw_icon)
  monkeypatch.setattr(renderer, "_centered", draw_text)
  scene.update(snapshot(hud={"nda_state": 1, "nav_limit_speed": 50, "cam_limit_active": True,
                             "cam_limit_speed": 60, "cam_limit_speed_left_dist": 280, "speed_camera": True, **hud}))
  scene.render()

  center_x = renderer.left_aux_x + renderer.panel_w / 2
  for row, icon, texts in ((0, top_icon, top_text), (1, middle_icon, [caption] if caption else [])):
    top = renderer.content_y + row * renderer.row_h
    bottom = top + renderer.row_h
    icons = [call.args for call in draw_icon.call_args_list if call.args[2] == center_x and top <= call.args[3] < bottom]
    labels = [call.args for call in draw_text.call_args_list if call.args[1] == center_x and top <= call.args[2] < bottom]
    assert [renderer.icon_paths[args[1]] for args in icons] == ([icon] if icon else [])
    assert [args[3] for args in labels] == texts
    if row == 0 and icon == _ROAD_LIMIT:
      assert labels[0][2] == renderer.row_centers[0]
    if row == 0 and len(labels) == 2:
      assert labels[0][2] < labels[1][2]  # Distance below the speed.
    if row == 1 and icons and labels:
      assert icons[0][3] < labels[0][2]   # Caption below the camera.


def test_camera_distance_updates_between_uses_of_the_same_road_limit(scene):
  renderer = scene.renderer
  cx = int(renderer.left_aux_x + renderer.panel_w / 2)
  cy = int(renderer.row_centers[0])

  def sign(distance, road_limit=80):
    scene.update(snapshot(hud={"nda_state": 1, "nav_limit_speed": road_limit, "cam_type": 7, "cam_limit_speed": 80,
                               "cam_limit_active": distance > 0, "speed_camera": distance > 0, "cam_limit_speed_left_dist": distance}))
    return scene.render().crop((cx - 50, cy - 50, cx + 50, int(renderer.content_y + renderer.row_h)))

  road = sign(0)
  other_road = sign(0, 110)
  # A new road limit changes only the number inside the same face.
  diff = ImageChops.difference(road, other_road)
  left, top, right, bottom = diff.getbbox()
  assert 10 < left < right < 90 and 20 < top < bottom < 78
  far, near = sign(300), sign(100)
  assert far.crop((0, 0, 100, 75)).tobytes() == near.crop((0, 0, 100, 75)).tobytes()
  assert road.crop((0, 0, 100, 75)).tobytes() != near.crop((0, 0, 100, 75)).tobytes()
  assert far.tobytes() != near.tobytes()
  assert sign(0).tobytes() == road.tobytes()


@pytest.mark.parametrize("relative", ["fonts/NotoSansKR-Bold.ttf", "icons/steer_green.png", "icons/wifi_strength_full.png",
                                      "icons_mici/longitudinal/distance_4_green.png"])
@pytest.mark.parametrize("corrupt", [False, True])
def test_incomplete_assets_reject_h264_instead_of_showing_tiny_fonts_or_missing_icons(tmp_path, relative, corrupt):
  assets = tmp_path / "assets"
  for name in ("fonts/NotoSansKR-Bold.ttf", *LayeredRenderer.icon_paths.values()):
    destination = assets / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ASSETS / name, destination)
  path = assets / relative
  if corrupt:
    path.write_bytes(b"broken asset")
  else:
    path.unlink()
  with pytest.raises(RuntimeError, match="Failed to load cluster") as error:
    H264Scene(assets)
  assert path.name in str(error.value)
  assert str(assets) in str(error.value)
  assert "service-account directory permissions" in str(error.value)

  # Once a deployment repairs the bundle, the next connection loads real assets.
  shutil.copyfile(ASSETS / relative, path)
  repaired = H264Scene(assets)
  assert repaired.renderer.font_current_speed.size == 92
  assert set(repaired.renderer.icons) == set(repaired.renderer.icon_paths) | TRIP_ICONS


def test_raw_sensor_crop_matches_existing_even_nv12_geometry():
  crop, transform = source_panel_geometry((1344, 760), (1288, 460))
  assert crop == (0, 140, 1344, 480)
  expected = np.array([[1288 / 1344, 0, 0], [0, 460 / 480, -140 * 460 / 480], [0, 0, 1]], dtype=np.float32)
  np.testing.assert_array_equal(transform, expected)
  crop, transform = source_panel_geometry((1920, 480), (600, 800))
  assert crop == (780, 0, 360, 480)
  assert transform[0, 2] == pytest.approx(-780 * 600 / 360)


@pytest.mark.parametrize("raw_size,decoded_size", [((1344, 760), (1280, 720)), ((1600, 1200), (1280, 720))])
def test_scaled_camera_uses_raw_crop_and_raw_projection(scene, raw_size, decoded_size):
  raw_w, raw_h = raw_size
  raw = np.zeros((raw_h, raw_w, 3), dtype=np.uint8)
  raw[:, :, 0] = np.round(np.linspace(0, 255, raw_h))[:, None]
  raw[:, :, 1] = np.round(np.linspace(0, 255, raw_w))[None, :]
  raw[:, :, 2] = 100
  decoded = cv2.resize(raw, decoded_size, interpolation=cv2.INTER_LINEAR)
  scene.update(snapshot(raw_size))
  scene.set_video(decoded)
  scene.render()

  (x, y, width, height), expected_transform = source_panel_geometry(raw_size, (1288, 460))
  expected = cv2.resize(raw[y:y + height, x:x + width], (1288, 460), interpolation=cv2.INTER_LINEAR)
  cv2.LUT(expected, scene._contrast_lut, dst=expected)
  # Encoding/resizing has its own sampling grid. A smooth source distinguishes
  # the original sensor crop from a crop recalculated at decoded aspect ratio.
  assert np.abs(scene._panel.astype(int) - expected.astype(int)).max() <= 3
  np.testing.assert_array_equal(scene.renderer._source_to_panel, expected_transform + np.array([
    [0, 0, scene.renderer.camera_x], [0, 0, scene.renderer.camera_y], [0, 0, 0],
  ], dtype=np.float32))


def test_scene_retains_the_same_c4_hud_layout_and_pixel_result(scene):
  raw = np.random.default_rng(22).integers(0, 256, (760, 1344, 3), dtype=np.uint8)
  state = snapshot()
  state["hud"].update(steering_angle=12.0, cruise_speed=100.0, set_speed=100.0, is_cruise_set=True,
                      tpms=[35, 36, 35, 36], gps_satellites=12, wifi_strength=4, distance_level=3)
  scene.update(state)
  scene.set_video(raw)
  image = scene.render()

  expected_renderer = ClusterRenderer(scene.config)
  cropped = raw[140:620]
  panel = cv2.resize(cropped, (1288, 460), interpolation=cv2.INTER_LINEAR)
  cv2.LUT(panel, scene._contrast_lut, dst=panel)
  _, transform = source_panel_geometry((1344, 760), (1288, 460))
  transform[0, 2] += expected_renderer.camera_x
  transform[1, 2] += expected_renderer.camera_y
  camera = stub(get_frame=lambda: panel, get_source_to_panel_transform=lambda *_args: transform.copy())
  models = stub(get_render_data=lambda: (True, state["hud"], state["path"]))
  expected = expected_renderer.render(camera, models)

  assert image.mode == "RGB" and image.size == (1920, 480)
  assert "steer_green" in scene.renderer.icons
  np.testing.assert_array_equal(np.asarray(image), np.asarray(expected))


@pytest.mark.parametrize("height", [480, 720])
def test_cached_side_columns_match_fresh_paint_across_hud_changes(height):
  scene = H264Scene(ASSETS, height=height)
  renderer = scene.renderer
  data = dict(snapshot()["hud"], tpms=[33, 34, 35, 36], is_cruise_set=True, cruise_speed=100.0)

  def paint():
    overlay = renderer._new_overlay(True)
    renderer._draw_hud(overlay, data, True)
    return np.asarray(overlay)

  try:
    paint()
    assert len(renderer._panel_cache) == 4
    original = renderer._panel_cache.copy()
    data.update(v_ego=30.0)
    paint()
    assert all(renderer._panel_cache[x] is panel for x, panel in original.items())
    if renderer._hud_prefetch is not None:
      assert renderer._hud_prefetch.painter._panel_cache is not renderer._panel_cache
    for changes in ({"set_speed": 90.0}, {"steering_angle": 45}, {"steering_pressed": True}, {"brake_pressed": True},
                    {"enabled": False}, {"autohold_state": 2}, {"wifi_strength": 4}, {"gps_satellites": 10}, {"gps_bearing": 128},
                    {"traffic_state": 1}, {"stock_limit_speed": 80, "stock_limit_speed_left_dist": 800}, {"stock_limit_speed_left_dist": 650},
                    {"school_zone": True}, {"speed_bump": True}, {"gas_pressed": True, "autohold_state": 0, "brake_pressed": False}):
      data.update(changes)
      cached = paint()
      renderer._panel_cache.clear()
      np.testing.assert_array_equal(cached, paint())
    data["tpms"][0] = 16
    renderer._long_indicator_alphas = (255, 0, 0, 0)
    cached = paint()
    renderer._panel_cache.clear()
    np.testing.assert_array_equal(cached, paint())
  finally:
    scene.close()


def _speed_values(scene, monkeypatch):
  values = []
  original = scene.renderer._centered
  def centered(draw, cx, cy, value, font, *args, **kwargs):
    if font is scene.renderer.font_current_speed:
      values.append(value)
    return original(draw, cx, cy, value, font, *args, **kwargs)
  monkeypatch.setattr(scene.renderer, "_centered", centered)
  return values


def test_metadata_and_video_have_independent_freshness_and_recover(scene, monkeypatch):
  speeds = _speed_values(scene, monkeypatch)
  scene.update(snapshot(), received_at=10.0)
  scene.set_video(np.full((720, 1280, 3), 50, np.uint8), received_at=10.0)
  scene.render(now=10.0)
  assert scene.last_status == {"state_fresh": True, "video_fresh": True, "camera_drawn": True, "model_valid": True}
  assert speeds[-1] == 72

  # New video cannot refresh a metadata timestamp or keep old speed/path alive.
  scene.set_video(np.full((720, 1280, 3), 60, np.uint8), received_at=10.6)
  scene.render(now=10.6)
  assert scene.last_status == {"state_fresh": False, "video_fresh": True, "camera_drawn": True, "model_valid": False}
  assert speeds[-1] == "--"
  scene.update(snapshot(), received_at=10.7)
  scene.render(now=10.7)
  assert scene.last_status["model_valid"] and speeds[-1] == 72

  # New metadata cannot keep a frozen camera image or its path on screen.
  scene.update(snapshot(), received_at=11.2)
  camera = Mock(wraps=scene.renderer._draw_hud)
  monkeypatch.setattr(scene.renderer, "_draw_hud", camera)
  scene.render(now=11.2)
  assert scene.last_status == {"state_fresh": True, "video_fresh": False, "camera_drawn": False, "model_valid": False}
  assert camera.call_args.args[2] is False
  assert speeds[-1] == 72


def test_fresh_park_metadata_renders_opaque_screen_with_or_without_video(scene, monkeypatch):
  dark_background = Image.new("RGB", (1920, 480), (19, 26, 57))
  dark_background.putpixel((0, 0), (255, 0, 0))
  parked_renderer = Mock(return_value=dark_background)
  monkeypatch.setattr(scene.renderer, "render_park", parked_renderer)
  state = snapshot(car_state_age_ms=400.0, rotate_180=True)
  state["hud"].update(parked=True, trip_distance_km=8.2, trip_duration_s=310, park_utc_offset_s=32400,
                      park_weather_code=2, park_weather_temperature_c=16, park_weather_dust_grade=1)
  scene.update(state)
  scene.set_park_upload_status(True, "park_upload_logs", "succeeded", None)
  expected = dark_background.transpose(Image.Transpose.ROTATE_180)
  assert scene.parked_at(10.0)
  assert scene.render(now=10.0).tobytes() != expected.tobytes()
  parked_renderer.assert_not_called()

  scene.set_park_visible(True)
  assert scene.render(now=10.0).tobytes() == expected.tobytes()
  received_hud = parked_renderer.call_args.args[0]
  assert "park_show_segment_upload" not in received_hud
  assert received_hud["park_log_upload_enabled"] and received_hud["park_log_upload_state"] == "succeeded"
  assert received_hud["trip_distance_km"] == 8.2 and received_hud["trip_duration_s"] == 310
  assert received_hud["park_utc_offset_s"] == 32400
  assert received_hud["park_weather"] == {"code": 2, "temperature_c": 16, "max_c": None, "min_c": None, "dust_grade": 1}

  scene.set_park_upload_status(True, "park_upload_logs", "failed", "update_c4")
  scene.render(now=10.0)
  received_hud = parked_renderer.call_args.args[0]
  assert received_hud["park_log_upload_reason"] == "update_c4"

  scene.set_park_upload_status(False, "park_upload_logs", "running", "segment_logs")
  scene.render(now=10.0)
  received_hud = parked_renderer.call_args.args[0]
  assert not received_hud["park_log_upload_enabled"] and received_hud["park_log_upload_state"] == "running"
  assert received_hud["park_log_upload_reason"] == "segment_logs"

  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  layers = scene.render_layers(now=10.05)
  assert layers.camera is None and layers.path is None
  assert layers.overlay.mode == "RGBA" and layers.overlay.getpixel((0, 0))[3] == 255
  assert layers.to_image().tobytes() == expected.tobytes()
  assert scene.render_layers(now=10.06).overlay is layers.overlay
  assert scene.last_status == {"state_fresh": True, "video_fresh": True, "camera_drawn": False, "model_valid": False, "parked": True}

  scene.set_park_visible(False)
  assert scene.render_layers(now=10.07).camera is not None
  assert not scene.last_status.get("parked") and scene.parked_at(10.07)
  scene.set_park_visible(True)

  # A fresh TCP packet alone cannot extend the source carState lifetime.
  assert not scene.parked_at(10.11)
  assert scene.render_layers(now=10.11).camera is not None
  assert not scene.last_status["state_fresh"]
  scene.update(snapshot(hud={"parked": False}, car_state_age_ms=0.0), received_at=10.12)
  assert not scene.parked_at(10.12)
  assert scene.render_layers(now=10.12).camera is not None
  assert scene.last_status["model_valid"]


def test_pi_park_pairing_button_updates_only_its_own_pixels(scene):
  scene.update(snapshot(hud={"parked": True, "trip_distance_km": 11.7, "trip_duration_s": 900}))
  scene.set_park_visible(True)
  idle = scene.render_layers().overlay
  assert scene.render_layers().overlay is idle
  left, top, right, bottom = park_pairing_button_bounds(idle.size)
  # Touch edges and PIL rectangles are inclusive. Crop/getbbox use exclusive ends.
  bounds = (left, top, right + 1, bottom + 1)
  button_images = {idle.crop(bounds).tobytes()}
  for status in ("pending", "open", "error", "paired"):
    scene.park_pairing_status = status
    updated = scene.render_layers().overlay
    difference = ImageChops.difference(idle.convert("RGB"), updated.convert("RGB")).getbbox()
    assert difference and bounds[0] <= difference[0] < difference[2] <= bounds[2]
    assert bounds[1] <= difference[1] < difference[3] <= bounds[3]
    button_images.add(updated.crop(bounds).tobytes())
  assert len(button_images) == 5
  scene.set_park_visible(False)
  driving = scene.render_layers().overlay
  scene.park_pairing_status = "open"
  assert scene.render_layers().overlay.tobytes() == driving.tobytes()


@pytest.mark.parametrize("height,turn,distance,metric,icon,label", [
  (480, 1002, 0, True, "nav_tbt/direction_turn_left.png", "0 m"),
  (720, 1003, 1265, True, "nav_tbt/direction_turn_right.png", "1.3 km"),
  (480, 7, 200, True, "navigation/direction_fork_left.png", "200 m"),
  (480, 117, 750, True, "nav_tbt/direction_turn_slight_right.png", "750 m"),  # Seopyeongtaek IC, 1 o'clock branch
  (480, 104, 6900, True, "nav_tbt/direction_highway_exit_right.png", "6.9 km"),  # Highway exit, OUT shield
  (480, 101, 321, True, "nav_tbt/direction_highway_entrance_right.png", "321 m"),  # Highway entry, IN shield
  (480, 13, 209, True, "navigation/direction_turn_right.png", "209 m"),
  (480, 119, 10737, True, "nav_tbt/direction_underpass_entrance_straight.png", "10.7 km"),  # Dangjin underpass
  (480, 151, 7940, True, "nav_tbt/direction_service_area_dining.png", "7.9 km"),  # Gongju service area
  (480, 1000, 120, True, None, "120 m"),
  (480, 1007, 120, True, None, "120 m"),
  (720, 138, 80, True, "navigation/direction_rotary_sharp_left.png", "80 m"),
  (480, 153, 200, True, "navigation/direction_tollgate.png", "200 m"),
  (720, 154, 300, True, "navigation/direction_tollgate.png", "300 m"),
  (720, 249, 140, True, "navigation/direction_tollgate.png", "140 m"),
  (480, 51, 90, True, None, "90 m"),  # Road notifications do not direct a turn.
  (720, 14, 1609, False, "navigation/direction_turn_uturn.png", "1.0 mi"),
  (480, 1056, 300, True, "nav_tbt/direction_underpass_entrance_straight.png", "300 m"),
  (480, 1064, 30, False, "nav_tbt/direction_underpass_entrance_left.png", "98 ft"),
  (720, 1088, 0, True, "nav_tbt/direction_destination_ko.png", "0 m"),
  (720, 1085, 8900, True, "nav_tbt/direction_service_area_dining.png", "8.9 km"),
  (720, 1121, 1234500, True, "nav_tbt/direction_tollgate.png", "1234.5 km"),
  (480, 1121, 50, True, "nav_tbt/direction_tollgate.png", "50 m"),
  (480, 1999, 30, False, None, "98 ft"),  # An unknown code still carries a distance.
])
def test_navdy_maneuver_and_distance_fit_in_first_camera_column(height, turn, distance, metric, icon, label, monkeypatch):
  scene = H264Scene(ASSETS, width=1920, height=height, clock=lambda: 10.0)
  try:
    renderer = scene.renderer
    centered = Mock(wraps=renderer._centered)
    draw_icon = Mock(wraps=renderer._icon)
    monkeypatch.setattr(renderer, "_centered", centered)
    monkeypatch.setattr(renderer, "_icon", draw_icon)
    state = snapshot(is_metric=metric)
    state["hud"].update(v_ego=50.0, stock_road_limit_speed=80)
    scene.update(state)
    scene.set_video(np.zeros((720, 1280, 3), np.uint8))
    baseline = scene.render_layers().overlay
    centered.reset_mock()
    draw_icon.reset_mock()
    state["hud"].update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True,
                        navdy_turn_type=turn, navdy_distance=distance)
    scene.update(state)
    fresh = scene.render_layers().overlay
    left, top, right, bottom = ImageChops.difference(baseline.convert("RGB"), fresh.convert("RGB")).getbbox()
    panel_left = renderer.camera_x
    panel_right = panel_left + round(1.5 * renderer.panel_w)
    assert (left, top, right, bottom) == (panel_left, renderer.content_y, panel_right, renderer.content_y + renderer.content_h)
    for row_y in renderer.row_centers:
      assert 0 < fresh.getpixel((panel_right - 3, int(row_y)))[3] < 255
    (x, y, _, font), = [call.args[1:5] for call in centered.call_args_list if call.args[3] == label]
    half_width = font.getlength(label) / 2
    assert panel_left + 0.4 * (panel_right - panel_left) < x - half_width < x + half_width < panel_right
    assert renderer.content_y < y < renderer.content_y + renderer.row_h
    drawn = [call.args[1] for call in draw_icon.call_args_list if call.args[1].startswith(("nav_tbt/", "navigation/"))]
    assert drawn == ([] if icon is None else [icon])
    for field in ("navdy_guidance_valid", "navdy_connected", "navdy_active"):
      scene.update({**state, "hud": {**state["hud"], field: False}})
      assert scene.render_layers().overlay.tobytes() == baseline.tobytes()
    state["hud"]["parked"] = True
    scene.update(state)
    scene.set_park_visible(True)
    parked = scene.render_layers().overlay
    state["hud"]["navdy_distance"] = distance + 20
    scene.update(state)
    assert scene.render_layers().overlay is parked
  finally:
    scene.close()


@pytest.mark.parametrize("height", [480, 720])
def test_legacy_status_fields_leave_guidance_and_blind_spot_unchanged(height):
  scene = H264Scene(ASSETS, height=height, clock=lambda: 10.0)
  try:
    hud = {"navdy_connected": True, "navdy_active": True, "navdy_guidance_valid": True, "navdy_turn_type": 1067, "navdy_distance": 250,
           "right_blindspot": True}
    scene.set_video(np.zeros((720, 1280, 3), np.uint8))
    scene.update(snapshot(hud=hud))
    baseline = scene.render_layers().overlay
    legacy = {"atc_state": 3, "atc_kind": 2, "atc_distance": 250, "atc_reason": 7}
    scene.update(snapshot(hud={**hud, **legacy}))
    assert scene.render_layers().overlay.tobytes() == baseline.tobytes()
  finally:
    scene.close()


@pytest.mark.parametrize("height", [480, 720])
def test_navdy_uses_three_camera_rows_and_keeps_connectivity_in_right_panel(height, monkeypatch):
  scene = H264Scene(ASSETS, width=1920, height=height, clock=lambda: 10)
  try:
    renderer = scene.renderer
    centered = Mock(wraps=renderer._centered)
    icons = Mock(wraps=renderer._icon)
    monkeypatch.setattr(renderer, "_centered", centered)
    monkeypatch.setattr(renderer, "_icon", icons)
    state = snapshot()
    hud = state["hud"]
    hud.update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True,
               navdy_turn_type=117, navdy_distance=750, navdy_next_turn_type=119, navdy_next_distance=227,
               navdy_arrival_time=1_700_000_000, navdy_utc_offset_s=32400, navdy_remaining_seconds=3961, navdy_destination_distance=96000,
               wifi_strength=3, gps_satellites=10)
    scene.update(state)
    scene.render_layers()
    drawn = {call.args[1]: call.args[2:5] for call in icons.call_args_list}
    current_x, current_y, current_size = drawn["nav_tbt/direction_turn_slight_right.png"]
    next_x, next_y, next_size = drawn["nav_tbt/direction_underpass_entrance_straight.png"]
    last_cell = renderer.content_y + 2 * renderer.row_h
    assert current_x == next_x and current_size > next_size
    width = round(renderer.panel_w * 1.5)
    assert current_x == renderer.camera_x + width * 0.2
    assert renderer.camera_x <= current_x - current_size / 2 < current_x + current_size / 2 <= renderer.camera_x + width * 0.4
    middle_start = renderer.content_y + renderer.row_h
    middle_split = middle_start + renderer.row_h / 2
    assert renderer.content_y < current_y < middle_start < next_y - next_size / 2 < next_y + next_size / 2 < middle_split
    for name, row_y in zip((ICONS.wifi[3], "gps", "compass"), renderer.row_centers, strict=True):
      x, y, size = drawn[name]
      assert renderer.right_aux_x <= x - size / 2 < x + size / 2 <= renderer.right_aux_x + renderer.panel_w
      assert y == row_y
    labels = {call.args[3]: call.args[1:3] for call in centered.call_args_list}
    assert labels["현재 안내"][1] < current_y < labels["750 m"][1]
    assert labels["다음 안내"][1] < next_y < labels["227 m"][1]
    text_center = renderer.camera_x + width * 0.7
    cell_middle = last_cell + renderer.row_h / 2
    fonts = {call.args[3]: call.args[4] for call in centered.call_args_list}
    for title, value, name, top, bottom in (
      ("현재 안내", "750 m", "nav_tbt/direction_turn_slight_right.png", renderer.content_y, middle_start),
      ("다음 안내", "227 m", "nav_tbt/direction_underpass_entrance_straight.png", middle_start, middle_split),
      ("남은 거리", "96.0 km", "trip_distance", middle_split, last_cell),
      ("남은 시간", "1시간 7분", "trip_duration", last_cell, cell_middle),
      ("도착 시간", "07:13", "trip_arrival", cell_middle, renderer.content_y + renderer.content_h),
    ):
      icon_x, icon_y, size = drawn[name]
      assert icon_x == current_x and top < icon_y - size / 2 < icon_y + size / 2 < bottom
      assert renderer.icons[name].getbbox()
      title_x, title_y = labels[title]
      value_x, value_y = labels[value]
      assert title_x == value_x == text_center
      assert max(fonts[title].getlength(title), fonts[value].getlength(value)) < 0.6 * width
      title_bounds = fonts[title].getbbox(title, anchor="mm")
      value_bounds = fonts[value].getbbox(value, anchor="mm")
      assert top <= int(title_y) + title_bounds[1] < int(title_y) + title_bounds[3] < int(value_y) + value_bounds[1]
      assert int(value_y) + value_bounds[3] <= bottom

    # Later packets may omit a step or just one of the destination fields.
    hud.pop("navdy_remaining_seconds")  # Earlier senders omit this field.
    hud.update(navdy_next_turn_type=0, navdy_arrival_time=0, navdy_destination_distance=750)
    scene.update(state)
    centered.reset_mock()
    icons.reset_mock()
    scene.render_layers()
    texts = [call.args[3] for call in centered.call_args_list]
    assert "750 m" in texts and "0.75 km" in texts and "--:--" in texts
    assert "227 m" not in texts and "07:13" not in texts
    assert any(call.args[1:4] == (*labels["07:13"], "--:--") for call in centered.call_args_list)
    assert any(call.args[1:4] == (*labels["1시간 7분"], "—") for call in centered.call_args_list)
    assert "nav_tbt/direction_underpass_entrance_straight.png" not in [call.args[1] for call in icons.call_args_list]
    hud.update(navdy_arrival_time=1_700_000_000, navdy_destination_distance=-1)
    scene.update(state)
    centered.reset_mock()
    scene.render_layers()
    texts = [call.args[3] for call in centered.call_args_list]
    assert "07:13" in texts and "0.75 km" not in texts
    assert any(call.args[1:4] == (*labels["96.0 km"], "—") for call in centered.call_args_list)
  finally:
    scene.close()


@pytest.mark.parametrize(("turn", "distance", "following", "leg", "total", "expected"), [
  (1064, 394, 1074, 3249, 4443, ("underpass_entrance_left", "394 m", "underpass_side_road_right", "3.3 km", "4.4 km")),
  (1064, 409, 1074, 3250, 4458, ("underpass_entrance_left", "409 m", "underpass_side_road_right", "3.3 km", "4.5 km")),
  (1064, 718, 1074, 1683, 6203, ("underpass_entrance_left", "718 m", "underpass_side_road_right", "1.7 km", "6.2 km")),
  (1074, 3249, 1003, 140, 4049, ("underpass_side_road_right", "3.2 km", "turn_right", "140 m", "4.0 km")),
  (1074, 1672, 1003, 113, 5474, ("underpass_side_road_right", "1.7 km", "turn_right", "113 m", "5.5 km")),
  (1055, 1665, 117, 12847, 38505, ("overpass_entrance_straight", "1.7 km", "turn_slight_right", "12.8 km", "38.5 km")),
  (1041, 406, 1041, 3656, 15866, ("keep_left", "406 m", "keep_left", "3.7 km", "15.9 km")),
  (1041, 1354, 117, 3080, 13159, ("keep_left", "1.4 km", "turn_slight_right", "3.1 km", "13.2 km")),
  (1085, 9166, 117, 43968, 67729, ("service_area_dining", "9.2 km", "turn_slight_right", "44.0 km", "67.7 km")),
  (117, 39232, 117, 229, 53828, ("turn_slight_right", "39.2 km", "turn_slight_right", "229 m", "53.8 km")),
  (117, 10000, 117, 40100, 99949, ("turn_slight_right", "10.0 km", "turn_slight_right", "40.1 km", "99.9 km")),
  (117, 999, 117, 1000, 100500, ("turn_slight_right", "999 m", "turn_slight_right", "1.0 km", "101 km")),
  (1008, 158, 1002, 952, 2356, ("turn_unprotected_left_ko", "158 m", "turn_left", "952 m", "2.4 km")),
])
def test_naver_maneuver_icons_and_distance_precision(scene, turn, distance, following, leg, total, expected):
  data = {"navdy_connected": True, "navdy_active": True, "navdy_guidance_valid": True, "navdy_navi_type": 1,
          "navdy_turn_type": turn, "navdy_distance": distance, "navdy_next_turn_type": following,
          "navdy_next_distance": leg, "navdy_destination_distance": total}
  current, following_icon, _, _, remaining = scene.renderer._tbt_display_value(data)
  assert current == (f"nav_tbt/direction_{expected[0]}.png", expected[1])
  assert following_icon == (f"nav_tbt/direction_{expected[2]}.png", expected[3])
  assert remaining == expected[4]


def test_tmap_icons_switch_on_source_without_subtracting_the_leg_again(scene):
  data = {"navdy_connected": True, "navdy_active": True, "navdy_guidance_valid": True, "navdy_navi_type": 0,
          "navdy_turn_type": 123, "navdy_distance": 1212, "navdy_next_turn_type": 117, "navdy_next_distance": 166}
  current, following, *_ = scene.renderer._tbt_display_value(data)
  assert current == ("nav_tbt/direction_underpass_side_road_right.png", "1.2 km")
  assert following == ("nav_tbt/direction_keep_right.png", "166 m")
  data["navdy_navi_type"] = 1
  assert scene.renderer._tbt_display_value(data)[1] == ("nav_tbt/direction_turn_slight_right.png", "166 m")


@pytest.mark.parametrize("height", [480, 720])
def test_naver_text_symbols_fit_both_steps_without_affecting_unknown_legacy_codes(height, monkeypatch):
  scene = H264Scene(ASSETS, width=1920, height=height, clock=lambda: 10.0)
  try:
    renderer = scene.renderer
    assert renderer is not None
    centered = Mock(wraps=renderer._centered)
    monkeypatch.setattr(renderer, "_centered", centered)
    state = snapshot()
    for current, following in ((1007, 1045), (1045, 1007)):
      state["hud"].update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True, navdy_navi_type=1,
                          navdy_turn_type=current, navdy_distance=120, navdy_next_turn_type=following, navdy_next_distance=650)
      scene.update(state)
      centered.reset_mock()
      scene.render_layers()
      labels = {call.args[3] for call in centered.call_args_list}
      assert {"P턴", "교량", "120 m", "650 m"} <= labels
    assert renderer._tbt_maneuver(1007, 120) == (None, "120 m")
    assert renderer._tbt_maneuver(1999, 120, navi_type=1) == (None, "120 m")
  finally:
    scene.close()


@pytest.mark.parametrize(("seconds", "expected"), [
  (2822, "47분"), (1544, "26분"), (1348, "22분"), (570, "10분"), (569, "9분"),
  (1, "1분"), (0, "0분"), (3570, "1시간 0분"),
])
def test_naver_duration_uses_the_reported_minutes(scene, seconds, expected):
  assert scene.renderer._tbt_duration(seconds, naver=True) == expected


def test_current_junction_replaces_only_the_first_title_and_invalidates_caches(scene, monkeypatch):
  state = snapshot()
  state["hud"].update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True, navdy_navi_type=0,
                      navdy_turn_type=117, navdy_distance=19304, navdy_destination_distance=35010,
                      navdy_next_turn_type=13, navdy_next_distance=2910)
  label = Mock(return_value=("유성JC", float("inf")))
  monkeypatch.setattr(scene_layers, "read_guidance_title", label)
  renderer = scene.renderer
  centered = Mock(wraps=renderer._centered)
  monkeypatch.setattr(renderer, "_centered", centered)
  scene.update(state)
  first = scene.render_layers().overlay
  assert label.call_args.args[0] == (0, 117, 19304, 35010)
  names = {call.args[3] for call in centered.call_args_list}
  assert {"유성JC", "19.3 km", "다음 안내", "2.9 km"} <= names
  assert "현재 안내" not in names and "_tbt_title" not in state["hud"]
  for title in ("아주긴도로이름이계속이어지는시험고속도로진입로", ""):
    label.return_value = title, float("inf")
    renderer._title_refresh = 0.
    centered.reset_mock()
    assert scene.render_layers().overlay is not first
    names = {call.args[3] for call in centered.call_args_list}
    assert "유성JC" not in names
    if title:
      assert any(isinstance(name, str) and name.endswith("…") for name in names)
    else:
      assert "현재 안내" in names


def test_tbt_alternates_by_clock_and_keeps_the_signpost_at_one_km(scene, monkeypatch):
  clock = Mock(return_value=10.)
  monkeypatch.setattr(scene_layers, "time", stub(monotonic=clock))
  title = Mock(return_value=("공주", float("inf")))
  monkeypatch.setattr(scene_layers, "read_guidance_title", title)
  state = snapshot(tbt_current_road="한밭대로")
  state["hud"].update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True, navdy_navi_type=1,
                      navdy_turn_type=1064, navdy_distance=1137, navdy_destination_distance=6622)
  renderer = scene.renderer
  for when, distance, expected in ((10., 1137, "공주 방면"), (14.999, 1103, "공주 방면"), (15., 1102, "한밭대로"),
                                   (19.999, 1040, "한밭대로"), (20., 1038, "공주 방면"), (25., 1001, "한밭대로"),
                                   (25.001, 1000, "공주 방면"), (30., 999, "공주 방면"), (35., 718, "공주 방면")):
    clock.return_value = when
    state["hud"].update(navdy_distance=distance, navdy_destination_distance=distance + 5485)
    scene.update(state)
    hud = scene._snapshot["hud"]
    assert renderer._with_guidance_title(hud)["_tbt_title"] == expected
    assert "_tbt_title" not in state["hud"] and "_tbt_current_road" not in state["hud"]

  # A new far step starts with the new direction. Stop and disconnect reset the timer.
  for field in ("navdy_active", "navdy_connected", "navdy_guidance_valid"):
    title.return_value = "시청", float("inf")
    state["hud"].update(navdy_distance=1564, navdy_destination_distance=5613)
    scene.update(state)
    hud = scene._snapshot["hud"]
    assert renderer._with_guidance_title(hud)["_tbt_title"] == "시청 방면"
    clock.return_value += 5.
    assert renderer._with_guidance_title(hud)["_tbt_title"] == "한밭대로"
    assert "_tbt_title" not in renderer._with_guidance_title({**hud, field: False})


def test_road_fallback_and_visible_hud_key(scene, monkeypatch):
  label = Mock(return_value=("시청", float("inf")))
  monkeypatch.setattr(scene_layers, "read_guidance_title", label)
  state = snapshot(tbt_current_road="한밭대로")
  state["hud"].update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True, navdy_navi_type=1,
                      navdy_turn_type=1064, navdy_distance=394, navdy_destination_distance=4443)
  renderer = scene.renderer
  centered = Mock(wraps=renderer._centered)
  monkeypatch.setattr(renderer, "_centered", centered)
  scene.update(state)
  first = scene.render_layers().overlay
  assert "시청 방면" in {call.args[3] for call in centered.call_args_list}
  state["tbt_current_road"] = "다른도로"
  scene.update(state)
  assert scene.render_layers().overlay is first
  for name, expected in (("시청 방면", "시청 방면"), ("유성JC", "유성JC"), ("다른도로", "다른도로"), ("", "다른도로")):
    label.return_value = name, float("inf")
    renderer._title_refresh = 0.
    assert renderer._with_guidance_title(scene._snapshot["hud"])["_tbt_title"] == expected
  del state["tbt_current_road"]
  scene.update(state)
  assert "_tbt_title" not in renderer._with_guidance_title(scene._snapshot["hud"])
  centered.reset_mock()
  scene.render_layers()
  assert "현재 안내" in {call.args[3] for call in centered.call_args_list}


def test_remaining_time_reuses_hud_until_displayed_minute_changes(scene):
  state = snapshot()
  hud = state["hud"]
  hud.update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True, navdy_turn_type=13,
             navdy_distance=400, navdy_remaining_seconds=119)
  scene.update(state)
  first = scene.render_layers().overlay
  hud["navdy_remaining_seconds"] = 61
  scene.update(state)
  assert scene.render_layers().overlay is first
  hud["navdy_remaining_seconds"] = 60
  scene.update(state)
  second = scene.render_layers().overlay
  assert second is not first
  assert ImageChops.difference(first.convert("RGB"), second.convert("RGB")).getbbox() is not None


@pytest.mark.parametrize("height", [480, 720])
def test_blind_spot_icons_flank_current_speed_with_navigation(height, monkeypatch):
  scene = H264Scene(ASSETS, width=1920, height=height, clock=lambda: 10)
  try:
    renderer = scene.renderer
    icons = Mock(wraps=renderer._icon)
    monkeypatch.setattr(renderer, "_icon", icons)
    state = snapshot()
    hud = state["hud"]
    hud.update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True, navdy_turn_type=117, navdy_distance=750)
    speed_x = renderer.camera_x + renderer.camera_w / 2
    speed_half_width = renderer.font_current_speed.getlength("100") / 2
    for left, right in ((True, True), (False, True), (True, False), (False, False)):
      hud.update(left_blindspot=left, right_blindspot=right, v_ego=100 / 3.6)
      scene.update(state)
      icons.reset_mock()
      scene.render_layers()
      drawn = {call.args[1]: call.args[2:5] for call in icons.call_args_list}
      for side, active in (("left", left), ("right", right)):
        name = f"blind_spot_{side}"
        assert (name in drawn) == active
        if active:
          x, y, (width, _) = drawn[name]
          assert y == renderer.row_centers[0]
          if side == "left":
            assert renderer.camera_x + round(1.5 * renderer.panel_w) <= x - width / 2 < x + width / 2 < speed_x - speed_half_width
          else:
            assert speed_x + speed_half_width < x - width / 2 < x + width / 2 <= renderer.right_aux_x
  finally:
    scene.close()


@pytest.mark.parametrize("height", [480, 720])
def test_blinker_sweep_stays_between_navigation_and_connectivity_columns(height, monkeypatch):
  scene = H264Scene(ASSETS, height=height)
  try:
    renderer = scene.renderer
    now = [10.]
    monkeypatch.setattr(cluster_renderer, "time", stub(monotonic=lambda: now[0]))
    icons = Mock()
    monkeypatch.setattr(renderer, "_icon", icons)
    centre = renderer.camera_x + renderer.camera_w / 2
    seen = {"turnsignal_l": set(), "turnsignal_r": set()}
    for step in range(20):
      now[0] = 10 + step * cluster_renderer.BLINKER.sequence_ms / 20_000
      icons.reset_mock()
      renderer._draw_blinkers(None, {"left_blinker": True, "right_blinker": True}, renderer._tbt_width)
      for call in icons.call_args_list:
        _, name, x, _, (width, _), _ = call.args
        if name == "turnsignal_l":
          assert renderer.camera_x + renderer._tbt_width <= x - width / 2 < x + width / 2 <= centre
        else:
          assert centre <= x - width / 2 < x + width / 2 <= renderer.right_aux_x
        if call.kwargs["opacity"] == 204:
          seen[name].add(x)
    assert all(len(positions) >= 3 for positions in seen.values())
  finally:
    scene.close()


def test_navigation_blends_with_live_camera_in_software_and_layered_output(scene):
  state = snapshot()
  state["hud"].update(navdy_connected=True, navdy_active=True, navdy_guidance_valid=True, navdy_turn_type=117, navdy_distance=750)
  scene.update(state)
  renderer = scene.renderer
  samples = [(renderer.camera_x + round(1.5 * renderer.panel_w) - 4, int(y)) for y in renderer.row_centers]
  previous = None
  for level in (40, 220):
    scene.set_video(np.full((720, 1280, 3), level, np.uint8))
    layered = scene.render_layers().to_image()
    software = scene.render()
    pixels = [layered.getpixel(p) for p in samples]
    assert pixels == [software.getpixel(p) for p in samples]
    if previous is not None:
      assert all(0 < light[0] - dark[0] < 180 for light, dark in zip(pixels, previous, strict=True))
    previous = pixels


def test_source_model_staleness_hides_path_while_hud_keeps_updating(scene):
  scene.update(snapshot(health={"model_age_ms": 501.0}))
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  scene.render()
  assert scene.last_status == {"state_fresh": True, "video_fresh": True, "camera_drawn": True, "model_valid": False}


@pytest.mark.parametrize("location", ["top", "health"])
@pytest.mark.parametrize("field", ["model_age_ms", "car_state_age_ms"])
@pytest.mark.parametrize("age", [None, 501.0])
def test_source_input_staleness_is_not_hidden_by_fresh_network_snapshots(scene, monkeypatch, location, field, age):
  speeds = _speed_values(scene, monkeypatch)
  state = snapshot()
  if location == "top":
    state[field] = age
  else:
    state["health"] = {field: age}
  scene.update(state)
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  scene.render()
  assert scene.last_status["video_fresh"] and not scene.last_status["model_valid"]
  assert scene.last_status["state_fresh"] is (field != "car_state_age_ms")
  assert speeds[-1] == ("--" if field == "car_state_age_ms" else 72)


@pytest.mark.parametrize("field", ["model_age_ms", "car_state_age_ms"])
def test_source_input_age_keeps_advancing_after_its_metadata_arrival(scene, field):
  scene.update(snapshot(**{field: 450.0}))
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  scene.render(now=10.04)
  assert scene.last_status["model_valid"]
  scene.render(now=10.06)
  assert scene.last_status["video_fresh"] and not scene.last_status["model_valid"]
  # Receiving a fresh snapshot with a fresh source age restores both displays.
  scene.update(snapshot(**{field: 10.0}), received_at=10.07)
  scene.render(now=10.07)
  assert scene.last_status["model_valid"] and scene.last_status["state_fresh"]


def test_top_level_source_age_takes_precedence_over_legacy_health(scene):
  scene.update(snapshot(model_age_ms=0.0, health={"model_age_ms": 600.0}))
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  scene.render()
  assert scene.last_status["model_valid"]


def test_sender_camera_contrast_updates_cached_panel_without_a_new_video(scene):
  scene.update(snapshot())
  scene.set_video(np.full((720, 1280, 3), 100, np.uint8))
  scene.render()
  original_panel = scene._panel
  assert original_panel.min() == original_panel.max() == 97
  scene.update(snapshot(camera_contrast=1.0))
  scene.render()
  assert scene._panel is not original_panel
  assert scene._panel.min() == scene._panel.max() == 100
  panel, lut = scene._panel, scene._contrast_lut
  scene.render()
  assert scene._panel is panel and scene._contrast_lut is lut
  scene.update(snapshot(camera_contrast=0.5))
  scene.render()
  assert scene._panel.min() == scene._panel.max() == 113
  scene.update(snapshot(camera_contrast=3.0))
  scene.render()
  assert scene._panel.min() == scene._panel.max() == 97


def test_scene_does_not_render_unknown_raw_geometry(scene):
  scene.update(snapshot(source_size=None))
  scene.set_video(np.zeros((720, 1280, 3), np.uint8))
  scene.render()
  assert scene.last_status["model_valid"] is False
  assert scene._panel is None


def test_scene_owns_input_pixels_and_state_and_caches_only_current_video(scene, monkeypatch):
  speeds = _speed_values(scene, monkeypatch)
  state = snapshot()
  video = np.full((720, 1280, 3), 50, np.uint8)
  scene.update(state)
  scene.set_video(video)
  state["hud"]["v_ego"] = 100.0
  video[:] = 255
  first = scene.render()
  assert speeds[-1] == 72 and scene._panel.max() < 100
  old_panel = scene._panel
  scene.render()
  assert scene._panel is old_panel
  retained = np.asarray(first).copy()

  # Multiple decoder updates may arrive between renders, even at the same
  # fake timestamp. Reusing old buffer identities must never freeze the panel.
  scene.set_video(np.full((720, 1280, 3), 100, np.uint8))
  scene.set_video(np.full((720, 1280, 3), 150, np.uint8))
  second = scene.render()
  assert scene._panel is not old_panel and scene._panel.min() > 100
  np.testing.assert_array_equal(np.asarray(first), retained)
  assert not np.array_equal(np.asarray(first), np.asarray(second))


def test_owned_metadata_matches_copied_scene_and_keeps_invalid_geometry_out(scene):
  state = snapshot()
  state["path"].update(path_x=[10.0, 20.0], path_y=[0.0, 0.0], path_z=[0.0, 0.0],
                       calib_transform=[[0.0, -600.0, 536.0], [-4.0, 0.0, 600.0], [0.0, 0.0, 1.0]])
  scene.set_video(np.full((180, 320, 3), 50, np.uint8), received_at=9.95)
  scene.update(state, received_at=9.9)
  expected = np.asarray(scene.render()).copy()

  owned = deepcopy(state)
  path_x = owned["path"]["path_x"]
  scene.update(owned, received_at=9.9, take_ownership=True)
  assert scene._snapshot["path"]["path_x"] is path_x
  np.testing.assert_array_equal(np.asarray(scene.render()), expected)

  malformed = deepcopy(state)
  malformed["path"]["path_y"].pop()
  with pytest.raises(ValueError, match="axes differ"):
    scene.update(malformed, received_at=9.99, take_ownership=True)
  assert scene._state_received_at == 9.9
  np.testing.assert_array_equal(np.asarray(scene.render()), expected)


@pytest.mark.parametrize("contiguous", [False, True])
def test_scene_can_receive_exclusive_rgb_ownership_without_a_second_frame_copy(scene, contiguous):
  video = np.full((720, 1280, 3), 50, np.uint8)
  if not contiguous:
    video = video[:, ::-1]
  scene.update(snapshot())
  scene.set_video(video, received_at=10.0, take_ownership=True)
  assert scene._video.flags.c_contiguous
  assert np.shares_memory(scene._video, video) is contiguous
  first = scene.render()
  retained = np.asarray(first).copy()
  scene.set_video(np.full((720, 1280, 3), 150, np.uint8), received_at=10.1, take_ownership=True)
  scene.render(now=10.1)
  np.testing.assert_array_equal(np.asarray(first), retained)
  assert scene._video_received_at == 10.1
  assert scene.last_frame_timings["camera_panel"] >= 0


def test_units_and_sender_rotation_match_the_shared_renderer(scene, monkeypatch):
  speeds = _speed_values(scene, monkeypatch)
  scene.set_video(np.full((720, 1280, 3), 80, np.uint8))
  state = snapshot(model_valid=False, is_metric=False)
  scene.update(state)
  image = scene.render()
  assert scene.config.speed_unit == "mph" and speeds[-1] == 45
  state["rotate_180"] = True
  scene.update(state)
  rotated = scene.render()
  np.testing.assert_array_equal(np.asarray(rotated), np.asarray(image.transpose(Image.Transpose.ROTATE_180)))


@pytest.mark.parametrize("bad_state", [
  {"source_size": [0, 760]}, {"source_size": [1344, 9000]},
  {"hud": {"v_ego": float("nan")}}, {"hud": {"tpms": [1, 2]}},
  {"path": {"path_x": [1] * 65}}, {"path": {"calib_transform": [[1, 2], [3, 4]]}},
])
def test_invalid_scene_is_rejected_before_replacing_valid_state(scene, bad_state):
  state = snapshot()
  scene.update(state)
  original = scene._snapshot
  state.update(deepcopy(bad_state))
  with pytest.raises(ValueError):
    scene.update(state)
  assert scene._snapshot is original


def test_renderer_and_scene_run_from_standalone_pi_bundle_without_openpilot(tmp_path):
  for source in (CLUSTER / "cluster_renderer.py", CLUSTER / "cluster_render_support.py",
                 CLUSTER.parents[1] / "model_render_support.py", CLUSTER.parents[1] / "hud_render_support.py",
                 CLUSTER.parents[1] / "color_support.py",
                 CLUSTER / "hdmi_display/orange_pi/h264_scene.py", CLUSTER / "hdmi_display/orange_pi/h264_protocol.py",
                 CLUSTER / "hdmi_display/orange_pi/scene_layers.py", CLUSTER / "hdmi_display/orange_pi/path_worker.py",
                 CLUSTER / "hdmi_display/orange_pi/camera_frame.py", CLUSTER / "hdmi_display/orange_pi/tbt_icons.py",
                 CLUSTER / "hdmi_display/orange_pi/navdy_confirmation.py"):
    shutil.copyfile(source, tmp_path / source.name)
  manifest = Path(__file__).resolve().parents[1] / "receiver_assets.txt"
  shutil.copyfile(manifest, tmp_path / manifest.name)
  for name in manifest.read_text().splitlines():
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ASSETS.parent / name, path)
  code = """
from pathlib import Path
import sys
from unittest.mock import Mock
sys.path.insert(0, sys.argv[1])
sys.modules['openpilot'] = None
sys.modules['raylib_nb'] = None
import numpy as np
import cluster_renderer
import model_render_support
import scene_layers
from h264_scene import H264Scene
from color_support import ClusterColors
assert cluster_renderer.Colors is ClusterColors
assert cluster_renderer.FirstOrderFilter.__module__ == 'cluster_render_support'
assert cluster_renderer.model_render_support is scene_layers.model_render_support is model_render_support
assert issubclass(cluster_renderer.StopPoint, model_render_support.PlannedStopTracker)
assert Path(model_render_support.__file__).parent == Path(sys.argv[1])
assert Path(sys.modules['hud_render_support'].__file__).parent == Path(sys.argv[1])
assert Path(sys.modules['color_support'].__file__).parent == Path(sys.argv[1])
scene=H264Scene(Path(sys.argv[1]) / 'assets', clock=lambda: 10.0)
scene.renderer._icon = Mock(wraps=scene.renderer._icon)
scene.update({'model_valid': False, 'hud': {'enabled': True, 'distance_level': 4, 'lead_present': True, 'lead_e2e': True,
                                         'autohold_state': 2, 'brake_pressed': True}, 'path': {}, 'source_size': [1344, 760]})
scene.set_video(np.zeros((720,1280,3),np.uint8))
image=scene.render()
assert image.size==(1920,480) and image.mode=='RGB'
assert scene.last_status['state_fresh'] and scene.last_status['video_fresh']
assert scene.renderer._long_indicator_alphas[1] == 255
assert scene.renderer._long_indicator_alphas[-2] > 0
drawn_icons = [call.args[1] for call in scene.renderer._icon.call_args_list]
assert 'autohold_warning' in drawn_icons and 'brake_pressed' not in drawn_icons

xs = list(range(5, 81, 5))
path = {'path_x': xs, 'path_y': [0.0] * len(xs), 'path_z': [0.0] * len(xs),
        'calib_transform': [[672, -910, 0], [380, 0, 910], [1, 0, 0]]}
scene.set_gpu_camera(True)
for enabled, alpha in ((False, model_render_support.DISENGAGED_PATH_ALPHA), (True, model_render_support.FALLBACK_PATH_ALPHA)):
    scene.update({'model_valid': True, 'hud': {'enabled': enabled, 'lat_active': enabled},
                  'path': path, 'source_size': [1344, 760]})
    layers = scene.render_layers()
    if layers.path is None:
        scene.renderer._path_worker._future.result(timeout=2)
        layers = scene.render_layers()
    assert scene.last_frame_timings['path_async'] == 1
    assert layers.path is not None and layers.path[:, :, 3].max() == alpha
    # The path layer stores premultiplied white.
    assert np.any(np.all(layers.path == alpha, axis=2))
scene.close()
"""
  result = subprocess.run([sys.executable, "-I", "-c", code, str(tmp_path)],
                          check=False, capture_output=True, text=True, timeout=20)
  assert result.returncode == 0, result.stderr

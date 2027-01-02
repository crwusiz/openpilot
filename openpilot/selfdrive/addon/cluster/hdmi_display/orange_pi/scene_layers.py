"""CPU HUD rasterization and camera layers for the Pi's SDL GPU compositor."""

from dataclasses import dataclass
from collections import OrderedDict
from copy import copy, deepcopy
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import logging
import os
import time
from time import thread_time
from typing import TYPE_CHECKING, NamedTuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

try:
  from openpilot.selfdrive import hud_render_support, model_render_support
  from openpilot.selfdrive.addon.cluster.cluster_renderer import PATH_DRAW, SPEED, ClusterRenderer, ColorBlendWorkspace, TextGlyph
  from openpilot.selfdrive.addon.cluster.cluster_render_support import Colors, colors_alpha
except ImportError:
  import hud_render_support
  import model_render_support
  from cluster_renderer import PATH_DRAW, SPEED, ClusterRenderer, ColorBlendWorkspace, TextGlyph
  from cluster_render_support import Colors, colors_alpha


if TYPE_CHECKING:
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.camera_frame import YuvCameraFrame
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_confirmation import read_guidance_title
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.path_worker import LatestPathWorker, PathRequest
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import TBT, TMAP, naver_km, tbt_symbol
elif __package__:
  from .camera_frame import YuvCameraFrame
  from .navdy_confirmation import read_guidance_title
  from .path_worker import LatestPathWorker, PathRequest
  from .tbt_icons import TBT, TMAP, naver_km, tbt_symbol
else:
  from camera_frame import YuvCameraFrame
  from navdy_confirmation import read_guidance_title
  from path_worker import LatestPathWorker, PathRequest
  from tbt_icons import TBT, TMAP, naver_km, tbt_symbol


@dataclass(frozen=True, slots=True)
class LayerConfig:
  path_max_age_s: float = 0.5
  title_refresh_s: float = 0.2
  title_interval_s: float = 5.
  title_fixed_m: int = 1000
  palette_cache_size: int = 128
  max_lead_text_bytes: int = 2 * 1024 * 1024
  max_lead_text_entries: int = 64
  max_blinker_pixels: int = 56 * 1024


LAYER = LayerConfig()

@lru_cache(maxsize=LAYER.palette_cache_size)
def _gradient_palette(y0, height, image_height, colors, stops):
  """Cache only the eight band positions and inks, never image-sized buffers."""
  band_height = max(1, (height + PATH_DRAW.gradient_bands - 1) // PATH_DRAW.gradient_bands)
  starts = np.arange(0, height, band_height)
  ends = np.minimum(starts + band_height, height)
  positions = 1.0 - (y0 + (starts + ends - 1) * 0.5) / max(image_height - 1, 1)
  color_array = np.asarray(colors, dtype=np.float32)
  inks = np.column_stack([np.interp(positions, stops, color_array[:, channel]) for channel in range(4)])
  # Use Python int's truncation just like the common renderer's scalar path.
  return tuple((int(start), int(end), tuple(map(int, ink)))
               for start, end, ink in zip(starts, ends, inks, strict=True))


def camera_contrast_lut(contrast):
  values = np.arange(256, dtype=np.float32)
  return np.clip((values - 127.5) * contrast + 127.5, 0, 255).astype(np.uint8)


@dataclass
class SceneLayers:
  overlay: Image.Image
  camera: np.ndarray | YuvCameraFrame | None
  camera_rect: tuple
  camera_uv: tuple
  rotate_180: bool = False
  path: np.ndarray | None = None
  # Only producers that never mutate a published HUD may opt into reuse.
  # Other callers can keep supplying mutable PIL images without a token.
  overlay_token: object | None = None
  camera_contrast: float = 1.0
  overlay_pixels: np.ndarray | None = None
  # Exact previous HUD, changed top rows, optional horizontal pixel range.
  overlay_update: tuple[object, int] | tuple[object, int, tuple[int, int]] | None = None

  def to_image(self):
    """Same retained layers on a software-only or failed GPU backend."""
    image = Image.new("RGBA", self.overlay.size, (0, 0, 0, 255))
    if self.camera is not None:
      x, y, width, height = self.camera_rect
      u0, v0, u1, v1 = self.camera_uv
      pixels = self.camera
      if isinstance(pixels, YuvCameraFrame):
        pixels = cv2.LUT(pixels.to_rgb(), camera_contrast_lut(self.camera_contrast))
      source_h, source_w = pixels.shape[:2]
      scale_x, scale_y = (u1 - u0) * source_w / width, (v1 - v0) * source_h / height
      inverse = np.array([[scale_x, 0, u0 * source_w + scale_x * 0.5 - 0.5],
                          [0, scale_y, v0 * source_h + scale_y * 0.5 - 0.5]], dtype=np.float32)
      panel = cv2.warpAffine(pixels, inverse, (width, height),
                             flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
      image.paste(Image.fromarray(panel), (x, y))
    if self.path is not None:
      height, width = self.path.shape[:2]
      path = Image.frombytes("RGBa", (width, height), self.path.tobytes()).convert("RGBA")
      image.alpha_composite(path, self.camera_rect[:2])
    image = Image.alpha_composite(image, self.overlay).convert("RGB")
    return image.transpose(Image.Transpose.ROTATE_180) if self.rotate_180 else image


class _HudKey(NamedTuple):
  has_camera: bool
  metric: bool
  panels: tuple
  indicator_alphas: tuple
  blinker_steps: tuple
  speed: int
  speed_color: tuple
  timer: float | None
  limit_label: str | None


_Box = tuple[int, int, int, int]


class _HudDamage(NamedTuple):
  """Non-overlapping Pillow boxes with exclusive right and bottom edges."""
  speed: _Box | None
  timer: _Box | None
  limit: _Box | None
  indicator: _Box | None

  def texture_update(self, previous):
    # SDL takes a single span starting at row zero. Include all changed
    # instruments, even when a prepared image needed a different correction.
    boxes = [box for box in self if box is not None]
    rows = max(box[3] for box in boxes)
    if self.timer:
      return previous, rows
    return previous, rows, (min(box[0] for box in boxes), max(box[2] for box in boxes))


def _private_font(font, **options):
  if not isinstance(font, ImageFont.FreeTypeFont):
    raise RuntimeError("The layered cluster renderer requires FreeType fonts")
  return font.font_variant(**options)


class _HudPrefetch:
  """One speculative CPU painting. Only the display thread can publish it."""

  def __init__(self, renderer):
    # Layout, original icons and the base canvases are read-only. PIL font
    # faces, mutable raster caches and the target pixels must remain private.
    painter = self.painter = copy(renderer)
    painter.config = copy(renderer.config)
    for name, font in vars(renderer).items():
      if name.startswith("font_"):
        setattr(painter, name, _private_font(font))
    painter._tbt_fonts = {size: _private_font(font) for size, font in renderer._tbt_fonts.items()}
    painter._text_cache, painter._icon_cache, painter._rotated_icon_cache = OrderedDict(), OrderedDict(), OrderedDict()
    painter._panel_cache = {}
    painter._blinker_cache = {}
    painter._text_cache_bytes = 0
    self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cluster-hud")
    self.future = self.key = None
    self.submitted = 0

  def _paint(self, hud, key: _HudKey, base, damage):
    painter = self.painter
    if painter is None:
      raise RuntimeError("Cannot prepare a closed HUD")
    painter.config.is_metric = key.metric
    painter.config.speed_unit = "km/h" if key.metric else "mph"
    painter._long_indicator_alphas = key.indicator_alphas
    image = painter._copy_overlay(base) if base is not None else painter._new_overlay(True)
    painter._draw_hud(image, hud, True, damage if base is not None else None, key.blinker_steps)
    storage, painter._overlay_storage = painter._overlay_storage, None
    return image, storage

  def submit(self, hud, key, base, damage):
    if self.painter is None:
      return
    if self.future is not None:
      if self.key == key or not self.future.done() or self.painter._hud_damage(key, self.key):
        return
      self.take(None)  # Retire an obsolete result before reusing the worker.
    if self.executor is None:
      return
    snapshot, self.key = deepcopy((hud, key))
    try:
      self.future = self.executor.submit(self._paint, snapshot, self.key, base, damage)
      self.submitted += 1
    except RuntimeError as error:
      self._disable(error)

  def take(self, key):
    if self.future is None or not self.future.done() or self.painter is None:
      return None
    future, self.future = self.future, None
    try:
      result = future.result()
      if key == self.key:
        return (*result, None)
      # The worker is finished and this image has never been published.
      # Its new owner can refresh individual instruments without another copy.
      damage = self.painter._hud_damage(key, self.key)
      return (*result, damage) if damage else None
    except Exception as error:
      self._disable(error)
      return None

  def _disable(self, error):
    logging.getLogger("cluster_receiver").warning("[CLUSTER_HUD] prefetch_failed | fallback=owner | error=%s", error)
    self.close()

  def close(self):
    if self.executor is not None:
      self.executor.shutdown(wait=True, cancel_futures=True)
    self.executor = self.future = self.painter = self.key = None


def _trip_icons():
  """Draw the three trip symbols once. The regular icon cache sizes them for the display."""
  icons = {name: Image.new("RGBA", (160, 160)) for name in ("trip_distance", "trip_duration", "trip_arrival")}
  white, blue = (245, 250, 255), (148, 214, 255)

  route = ImageDraw.Draw(icons["trip_distance"])
  route.line((42, 124, 103, 124), fill=white, width=12)
  route.arc((81, 74, 137, 130), -90, 90, fill=white, width=12)
  route.line((51, 80, 109, 80), fill=white, width=12)
  route.arc((23, 30, 79, 86), 90, 270, fill=white, width=12)
  route.line((51, 36, 109, 36), fill=white, width=12)
  route.ellipse((12, 105, 50, 143), outline=blue, width=11)
  route.ellipse((102, 17, 140, 55), fill=blue)

  timer = ImageDraw.Draw(icons["trip_duration"])
  timer.rounded_rectangle((58, 6, 102, 20), radius=6, fill=white)
  timer.line((80, 14, 80, 34), fill=white, width=13)
  timer.line((119, 48, 132, 34), fill=white, width=13)
  timer.ellipse((19, 28, 141, 150), outline=white, width=12)
  timer.pieslice((40, 49, 120, 129), -90, 23, fill=blue)
  timer.ellipse((71, 80, 89, 98), fill=blue)

  clock = ImageDraw.Draw(icons["trip_arrival"])
  clock.ellipse((14, 14, 146, 146), outline=white, width=12)
  clock.line(((80, 40), (80, 80), (111, 98)), fill=blue, width=13, joint="curve")
  return icons


class LayeredRenderer(ClusterRenderer):
  """Keep the common layout/projection; rasterize paths without camera pixels."""

  icon_paths = {
    **ClusterRenderer.icon_paths,
    **{path: path for path in TBT.codes_by_image},
    **{path: path for path in TMAP.codes_by_image},
  }

  def __init__(self, config):
    super().__init__(config)
    self._straight_alpha_hud = True
    # Only the path worker uses these glyphs/font. A separate FreeType face is
    # important: a separate dictionary alone still races on the shared font.
    # Load both private faces before the receiver starts streaming. Opening a
    # font lazily for the first lead can contend with the live video loop.
    # Reserve the async face across worker restarts; it is used only after
    # the previous painter has been joined, never by both painters at once.
    self._lead_font = self._prepare_lead_font()
    self._path_lead_font = self._prepare_lead_font()
    self._lead_text_cache = OrderedDict()
    self._lead_text_bytes = 0
    self._lead_elapsed = 0.0
    self._path_executor = None
    self._path_frame = None
    self._path_worker = self._path_painter = None
    self._path_context = (False, None, None, time.monotonic)
    self._path_signature = None
    self._path_epoch = 0
    self._sync_path = None
    self._async_path_failed = False
    self._hud_cache_key = self._hud_cache_image = None
    self._barrier_sides = ()
    self.overlay_update = None
    self._overlay_storage = None
    self._shared_rgba = self._can_share_rgba()
    self._panel_cache = {}
    self._blinker_cache = {}
    self._tbt_cache_key = self._tbt_cache_image = None
    self._title_key, self._title, self._title_refresh = None, "", 0.
    self._title_cycle, self._title_start = None, 0.
    self.icons.update(_trip_icons())
    # Leave room for the speed readout and a blind spot warning on narrow screens.
    self._tbt_width = min(round(1.5 * self.panel_w), max(1, int(self.camera_w / 2 - self._bsd_speed_clearance - 40)))
    scale = self.panel_w / 152
    self._tbt_fonts = {size: _private_font(self.font_value, size=max(1, round(size * scale)))
                       for size in (10, 12, 15, 18, 21, 24, 28, 32)}
    self._prepare_hud()
    try:
      cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    except OSError:
      cores = os.cpu_count() or 1
    self._parallel_path = cores >= 4 and os.environ.get("CLUSTER_PARALLEL_PATH", "1") != "0"
    self._hud_prefetch = None
    if self._parallel_path and os.environ.get("CLUSTER_HUD_PREFETCH", "1") != "0":
      try:
        self._hud_prefetch = _HudPrefetch(self)
      except (AttributeError, OSError, RuntimeError):
        logging.getLogger("cluster_receiver").exception("[CLUSTER_HUD] prefetch_unavailable | fallback=owner")
    logging.getLogger("cluster_receiver").info(
      "[CLUSTER_SCENE_WORKERS] camera_workers=1 | path_workers=%d | hud_prefetch=%d | gpu=owner | queue=bounded | "
      + "text_cache=isolated | lane_projection=batched",
      int(self._parallel_path), int(self._hud_prefetch is not None))

  def _prepare_hud(self):
    # The first waiting frame used to allocate both large RGBA backgrounds,
    # resize icons and rasterize cold FreeType glyphs after WebRTC started.
    # Do that work while constructing the scene, before its receiver thread
    # can receive video. Retain only the ordinary bounded glyph/icon caches;
    # the disposable warm-up image is never a published HUD or input snapshot.
    self._overlay_base = np.empty((*self.base_canvas.shape[:2], 4), dtype=np.uint8)
    self._overlay_base[:, :, :3] = self.base_canvas
    self._overlay_base[:, :, 3] = 255
    self._overlay_camera_base = self._overlay_base.copy()
    self._overlay_camera_base[self.camera_y:self.camera_y + self.camera_h, self.camera_x:self.camera_x + self.camera_w] = 0
    self._draw_hud(Image.fromarray(self._overlay_base).copy(), {"_state_stale": True}, False)

  def close(self):
    if self._hud_prefetch is not None:
      self._hud_prefetch.close()
      self._hud_prefetch = None
    self._stop_path_pipeline()
    executor, self._path_executor = self._path_executor, None
    if executor is not None:
      executor.shutdown(wait=True, cancel_futures=True)
    self._path_frame = None
    self._lead_text_cache.clear()
    self._panel_cache.clear()
    self._blinker_cache.clear()
    self._lead_text_bytes = 0
    self._lead_font = None
    self._path_lead_font = None
    self._sync_path = None
    self._hud_cache_key = self._hud_cache_image = None
    self.overlay_update = None
    self._overlay_storage = None
    self._tbt_cache_key = self._tbt_cache_image = None
    self._title_key, self._title, self._title_refresh = None, "", 0.
    self._title_cycle, self._title_start = None, 0.

  def configure_path_pipeline(self, asynchronous, received_at, valid_until, clock=time.monotonic):
    enabled = bool(asynchronous) and self._parallel_path and not self._async_path_failed
    if not enabled and self._path_worker is not None:
      self._stop_path_pipeline()
    self._path_context = enabled, received_at, valid_until, clock

  def _stop_path_pipeline(self):
    worker, self._path_worker = self._path_worker, None
    if worker is not None:
      worker.close()
    painter, self._path_painter = self._path_painter, None
    if painter is not None:
      self._lead_vehicles, self._lead_info = painter._lead_vehicles, painter._lead_info
      self._stop_point = painter._stop_point
      self._last_render_at = painter._last_render_at
      painter.close()

  def reset_path_for_park(self):
    self._title_key = self._title_cycle = None
    self._stop_path_pipeline()
    self._sync_path = self._path_signature = None
    self._last_render_at = None

  def _start_path_pipeline(self):
    # Share immutable assets/layout only. Mutable path buffers, fonts, caches,
    # configuration, transform and lead/stop filters belong to one CPU worker.
    painter = copy(self)
    painter.config = copy(self.config)
    painter._hud_prefetch = None
    painter._path_worker = painter._path_painter = painter._path_executor = None
    painter._path_frame = None
    painter._color_blender = ColorBlendWorkspace(self.camera_w)
    painter._source_to_panel = self._source_to_panel.copy()
    painter._lead_vehicles, painter._lead_info = deepcopy((self._lead_vehicles, self._lead_info))
    painter._stop_point = deepcopy(self._stop_point)
    painter._lead_font = self._path_lead_font
    painter._path_lead_font = None
    painter._lead_text_cache = OrderedDict()
    painter._lead_text_bytes = 0
    painter._sync_path = None
    painter._painter_epoch = self._path_epoch
    self._path_painter = painter
    self._path_worker = LatestPathWorker(painter._paint_path_request)
    if self._sync_path is not None:
      self._path_worker.seed(*self._sync_path)
      self._sync_path = None
    # The previous synchronous frame has already joined this idle executor.
    if self._path_executor is not None:
      self._path_executor.shutdown(wait=True, cancel_futures=True)
      self._path_executor = None
    logging.getLogger("cluster_receiver").info(
      "[CLUSTER_PATH_PIPELINE] mode=latest_completed | max_age_ms=%.0f | expiry=source_deadline | "
      + "style=retain_until_ready | workers=1 | queued_frames=0 | sdl=owner", LAYER.path_max_age_s * 1000)

  def _paint_path_request(self, request):
    if request.epoch != self._painter_epoch:
      self._reset_leads()
      self._last_render_at = None
      self._painter_epoch = request.epoch
    self.config.is_metric = request.is_metric
    self.config.speed_unit = "km/h" if request.is_metric else "mph"
    self._source_to_panel = request.transform.copy()
    self._update_filter_intervals(time.monotonic())
    pixels, elapsed, cpu_elapsed = self._render_path_layer(request.path, request.hud)
    return pixels, {"path": elapsed, "path_cpu": cpu_elapsed, "path_labels": self._lead_elapsed}

  def _prepare_lead_font(self):
    font = _private_font(self.font_unit)
    # Warm the numeric/unit glyphs without retaining a second sprite cache.
    TextGlyph("0123456789 km/h mph", font, 2, anchor="ms")
    return font

  def _lead_glyph(self, label):
    glyph = self._lead_text_cache.get(label)
    if glyph is None:
      glyph = TextGlyph(label, self._lead_font, 2, anchor="ms")
      if glyph.byte_size <= LAYER.max_lead_text_bytes:
        self._lead_text_cache[label] = glyph
        self._lead_text_bytes += glyph.byte_size
        while len(self._lead_text_cache) > LAYER.max_lead_text_entries or self._lead_text_bytes > LAYER.max_lead_text_bytes:
          _, old = self._lead_text_cache.popitem(last=False)
          self._lead_text_bytes -= old.byte_size
    else:
      self._lead_text_cache.move_to_end(label)
    return glyph

  def _render_path_layer(self, path, hud):
    started, cpu_started = time.monotonic(), thread_time()
    self._lead_elapsed = 0.0
    if not path.get("path_x") or path.get("calib_transform") is None:
      self._reset_leads()
      return None, time.monotonic() - started, thread_time() - cpu_started
    if self._path_frame is None:
      self._path_frame = np.zeros((*self.base_canvas.shape[:2], 4), dtype=np.uint8)
      self._path_blender = ColorBlendWorkspace(self.camera_w, channels=4)
    region = self._path_frame[self.camera_y:self.camera_y + self.camera_h, self.camera_x:self.camera_x + self.camera_w]
    region[:] = 0
    rgb_blender, self._color_blender = self._color_blender, self._path_blender
    try:
      self._draw_model_path(self._path_frame, path, hud)
    finally:
      self._color_blender = rgb_blender
    # The worker reuses its canvas next frame. Retained GPU/software fallback
    # layers must own their pixels until presentation has finished with them.
    pixels = region.copy() if cv2.countNonZero(cv2.extractChannel(region, 3)) else None
    return pixels, time.monotonic() - started, thread_time() - cpu_started

  def _draw_lane_lines(self, camera_region, path_data, calib_transform):
    # Project all lane/edge boundaries together instead of entering NumPy's
    # small matrix/validation operations twice per line. Keep their original
    # order, clipping, colors and integer raster coordinates.
    max_distance, lead = self._model_draw_distance(path_data), self._path_lead(path_data)
    points, draws = [], []
    groups = ((path_data.get("lane_lines") or [], path_data.get("lane_line_probs") or [], False),
              (path_data.get("road_edges") or [], path_data.get("road_edge_stds") or [], True))
    for lines, confidence, edge in groups:
      for index, line in enumerate(lines):
        if len(line) != 3:
          continue
        alpha = (1.0 - float(confidence[index]) if edge else float(confidence[index])) if index < len(confidence) else 0.0
        if alpha <= 0.0:
          continue
        raw, _ = self._line_points(*line, max_distance, lead)
        if len(raw) < 2:
          continue
        width = model_render_support.ROAD_EDGE_WIDTH if edge else model_render_support.LANE_LINE_WIDTH * alpha
        points.extend((raw + np.array([0.0, -width, 0.0], dtype=np.float32),
                       raw + np.array([0.0, width, 0.0], dtype=np.float32)))
        draws.append((len(raw), colors_alpha(Colors.RED, 100) if edge else Colors.WHITE,
                      float(np.clip(alpha, 0.0, 1.0 if edge else 0.7))))
    if not points:
      return
    pixels, visible = self._project_points(np.concatenate(points), calib_transform, model_render_support.CLIP_MARGIN)
    offset = np.array([self.camera_x, self.camera_y], dtype=np.int32)
    start = 0
    for count, color, alpha in draws:
      middle, end = start + count, start + 2 * count
      valid = visible[start:middle] & visible[middle:end]
      if np.count_nonzero(valid) >= 2:
        polygon = np.vstack((pixels[start:middle][valid], pixels[middle:end][valid][::-1])).astype(np.int32)
        self._fill_polygon_alpha(camera_region, polygon - offset, color, alpha, blender=self._color_blender)
      start = end

  def _poll_path(self, request, now):
    try:
      worker = self._path_worker
      if worker is None:
        raise RuntimeError("Path worker is not running")
      result = worker.poll(request, now)
      # A new or closer vehicle can appear while the previous frame is being
      # painted. Never present an old full-length path over a cut-in.
      if result is not None and result.request.path is not request.path:
        lead = self._path_lead(request.path)
        if lead is not None:
          previous = self._path_lead(result.request.path)
          if previous is None or previous.x - lead.x >= PATH_DRAW.lead_separation_m:
            return None, "incompatible"
      return result, worker.last_reason
    except Exception:
      logging.getLogger("cluster_receiver").exception("[CLUSTER_PATH_PIPELINE] worker failed; fallback=synchronous")
      self._stop_path_pipeline()
      self._async_path_failed = True
      return None, "failed"

  def _paint_column(self, image, x, key, paint, *args):
    # Each side column has a fixed opaque background. Save just its last
    # raster, before borders and timed warnings, separately for each painter.
    if image.mode != "RGBA" or self.panel_w < 150 or self.row_h < 150:
      paint(image, *args)
      return
    cached = self._panel_cache.get(x)
    if cached is not None and cached[0] == key:
      image.paste(cached[1], (x, self.content_y))
      return
    paint(image, *args)
    box = x, self.content_y, x + self.panel_w, self.content_y + self.content_h
    self._panel_cache[x] = key, image.crop(box)

  def _draw_blinker_step(self, image, step):
    # One strip per direction and step. A narrower navigation layout
    # replaces the same slot. Never overwrite other instruments or alerts.
    box = step.bounds()
    left, top, right, bottom = box
    if (image is None or image.mode != "RGBA" or (right - left) * (bottom - top) > LAYER.max_blinker_pixels
        or left < self.camera_x or right > self.camera_x + self.camera_w or top < self.camera_y or bottom > self.camera_y + self.camera_h
        or image.crop(box).getbbox(alpha_only=False) is not None):
      return super()._draw_blinker_step(image, step)
    slot = step.name, step.index
    cached = self._blinker_cache.get(slot)
    if cached is not None and cached[0] == step:
      image.paste(cached[1], (left, top))
      return
    super()._draw_blinker_step(image, step)
    self._blinker_cache[slot] = step, image.crop(box)

  def _draw_left_panel(self, image, draw, data, muted):
    cruise = data.get("cruise_speed")
    key = (cruise, data.get("set_speed", cruise), data.get("is_cruise_set"), data.get("enabled"),
           data.get("steering_pressed"), data.get("brake_pressed"), data.get("left_blinker"), data.get("right_blinker"),
           self._icon_rotation_key(float(data.get("steering_angle") or 0)), self._active_speed_limit(data)[0], self.config.speed_unit)
    self._paint_column(image, self.left_panel_x, key, super()._draw_left_panel, draw, data, muted)

  def _draw_left_aux_panel(self, image, draw, data, white, red):
    limit, remaining = self._active_speed_limit(data)
    label = hud_render_support.format_speed_limit_distance(remaining) if remaining > 0 else None
    key = (limit, label, self._sdi_icons(data, limit), data.get("autohold_state"), data.get("brake_pressed"), data.get("gas_pressed"))
    self._paint_column(image, self.left_aux_x, key, super()._draw_left_aux_panel, draw, data, white, red)

  def _draw_right_aux_panel(self, image, data):
    key = (data.get("wifi_strength"), data.get("gps_satellites", 0) > 0, self._icon_rotation_key(float(data.get("gps_bearing") or 0)))
    self._paint_column(image, self.right_aux_x, key, super()._draw_right_aux_panel, data)

  def _draw_right_panel(self, image, draw, data, red):
    key = (data.get("traffic_state"), self._long_indicator_alphas, tuple(data.get("tpms") or ()))
    self._paint_column(image, self.right_panel_x, key, super()._draw_right_panel, draw, data, red)

  def _tbt_distance(self, distance, *, destination=False, naver=False, following=False):
    if type(distance) is not int or not 0 <= distance < 2**31:
      return
    if self.config.is_metric:
      if distance < 1000:
        return f"{distance / 1000:g} km" if destination else f"{distance} m"
      if naver:
        return naver_km(distance, following=following)
      return f"{distance / 1000:.1f} km"
    miles = distance / 1609.344
    return f"{distance / 0.3048:.0f} ft" if miles < 0.1 else f"{miles:.1f} mi"

  def _tbt_maneuver(self, turn, distance, *, navi_type=-1, following=False):
    label = self._tbt_distance(distance, naver=navi_type == 1, following=following)
    if type(turn) is int and turn > 0 and label is not None:
      return tbt_symbol(turn, navi_type=navi_type), label

  @staticmethod
  def _tbt_duration(seconds, *, naver=False):
    if type(seconds) is not int or seconds < 0:
      return None
    rounding = 30 if naver and seconds >= 60 else 59
    hours, minutes = divmod((seconds + rounding) // 60, 60)
    return f"{hours}시간 {minutes}분" if hours else f"{minutes}분"

  def _with_guidance_title(self, hud):
    # Capture once before HUD cache lookup. The asynchronous painter must draw that same label.
    if not all(hud.get(k) is True for k in ("navdy_connected", "navdy_active", "navdy_guidance_valid")) or hud.get("_state_stale"):
      self._title_key = self._title_cycle = None
      return hud
    key = tuple(hud.get(k) for k in ("navdy_navi_type", "navdy_turn_type", "navdy_distance", "navdy_destination_distance"))
    if any(type(value) is not int for value in key) or key[2] < 0:
      self._title_key = self._title_cycle = None
      return hud
    now = time.monotonic()
    if key != self._title_key or now >= self._title_refresh:
      self._title_key = key
      self._title, expires = read_guidance_title(key, now)
      self._title_refresh = now + LAYER.title_refresh_s
      if self._title:
        self._title_refresh = min(self._title_refresh, expires)
    road = hud.get("_tbt_current_road", "")
    title = self._title
    # Anchor to the point, not the continuously changing distance or HUD frame count.
    # The same sample is used by both the speculative painter and the foreground HUD.
    cycle = None
    if title and road and title.removesuffix(" 방면") != road and key[2] > LAYER.title_fixed_m:
      cycle = key[0], title
    if self._title_cycle != cycle:
      self._title_cycle, self._title_start = cycle, now
    if not title or (cycle and int((now - self._title_start) / LAYER.title_interval_s) % 2):
      title = road
    elif key[0] == 1 and title != road and all("가" <= c <= "힣" for c in title) and not title.endswith(
        ("방면", "로", "길", "분기점", "나들목", "교차로", "거리", "대교", "터널", "차도", "휴게소", "요금소", "졸음쉼터")):
      title += " 방면"
    return {**hud, "_tbt_title": title} if title else hud

  def _tbt_display_value(self, data):
    if not all(data.get(k) is True for k in ("navdy_connected", "navdy_active", "navdy_guidance_valid")):
      return
    navi_type = data.get("navdy_navi_type", -1)
    naver = navi_type == 1
    current = self._tbt_maneuver(data.get("navdy_turn_type"), data.get("navdy_distance"), navi_type=navi_type)
    if current is None:
      return
    following = self._tbt_maneuver(data.get("navdy_next_turn_type"), data.get("navdy_next_distance"), navi_type=navi_type, following=True)
    arrival, offset = data.get("navdy_arrival_time"), data.get("navdy_utc_offset_s")
    clock = None
    if type(arrival) is int and 0 < arrival <= 0xFFFFFFFF:
      local = time.gmtime(arrival + offset) if type(offset) is int and abs(offset) < 86400 else time.localtime(arrival)
      clock = time.strftime("%H:%M", local)
    duration = self._tbt_duration(data.get("navdy_remaining_seconds"), naver=naver)
    distance = self._tbt_distance(data.get("navdy_destination_distance"), destination=True, naver=naver)
    return current, following, clock, duration, distance

  def _tbt_text(self, draw, x, y, text, size, width, color):
    for candidate, font in reversed(self._tbt_fonts.items()):
      if candidate <= size:
        left, _, right, _ = self._text_glyph(text, font, 0).bbox
        if right - left <= width:
          self._centered(draw, x, y, text, font, color)
          return
    # A long road name must not hide the distance or overlap the maneuver icon.
    font = self._tbt_fonts[15]
    for end in range(min(12, len(text) - 1), 0, -1):
      short = text[:end] + "…"
      left, _, right, _ = self._text_glyph(short, font, 0).bbox
      if right - left <= width:
        self._centered(draw, x, y, short, font, color)
        return

  def _draw_navigation_panel(self, image, draw, data):
    guidance = self._tbt_display_value(data)
    self._draw_right_aux_panel(image, data)
    if guidance is None:
      return 0
    current, following, clock, duration, distance = guidance
    title = data.get("_tbt_title") or "현재 안내"
    cache_key = guidance, title
    x, y, w, h = self.camera_x, self.content_y, self._tbt_width, self.row_h
    # Only the RGBA path completely replaces this rectangle. RGB blends with
    # a different camera image each time and must always draw it afresh.
    if image.mode == "RGBA" and cache_key == self._tbt_cache_key:
      image.paste(self._tbt_cache_image, (x, y))
      return w
    accent = (148, 214, 255)
    muted = (190, 206, 220)
    panel, highlight = (17, 30, 45, 164), (22, 55, 82, 178)
    # Blend onto the RGB camera in software and retain straight alpha for the GPU.
    background_draw = ImageDraw.Draw(image, "RGBA") if image.mode == "RGB" else draw
    split = y + round(h)
    background_draw.rectangle((x, y, x + w - 1, split - 1), fill=highlight)
    background_draw.rectangle((x, split, x + w - 1, y + self.content_h - 1), fill=panel)
    cx, text_x = x + 0.20 * w, x + 0.70 * w
    rows = (
      (title, current),
      ("다음 안내", following),
      ("남은 거리", ("trip_distance", distance)),
      ("남은 시간", ("trip_duration", duration)),
      ("도착 시간", ("trip_arrival", clock or "--:--")),
    )
    top = y
    for index, (title, item) in enumerate(rows):
      height = h if index == 0 else h / 2
      if index > 1:
        draw.line((x + w * 0.07, top, x + w * 0.93, top), fill=(95, 120, 138))
      cy = top + height / 2
      size = max(1, round(min(w * 0.36, height * (0.72 if index < 2 else 0.60))))
      text_size = 32 if index == 0 else 24
      icon, label = item or (None, None)
      if icon is None and item is not None:
        # A waypoint pin marks an unclassified instruction without suggesting a turn.
        background = highlight if index == 0 else panel
        r = size * 0.22
        draw.polygon(((cx - r, cy), (cx + r, cy), (cx, cy + 1.5 * r)), fill=muted)
        draw.ellipse((cx - r, cy - 1.5 * r, cx + r, cy + 0.5 * r), fill=muted)
        draw.ellipse((cx - 0.4 * r, cy - 0.9 * r, cx + 0.4 * r, cy - 0.1 * r), fill=background)
      elif icon in TBT.text_symbols:
        self._tbt_text(draw, cx, cy, icon, text_size, w * 0.36, Colors.WHITE)
      elif icon:
        self._icon(image, icon, cx, cy, size)
      title_y, value_y = (0.32, 0.63) if index == 0 else (0.27, 0.68)
      self._tbt_text(draw, text_x, top + height * title_y, title, 21 if index == 0 else 15, w * 0.56, accent)
      self._tbt_text(draw, text_x, top + height * value_y, label or "—", text_size, w * 0.56, Colors.WHITE if label else muted)
      top += height
    if image.mode == "RGBA":
      self._tbt_cache_image = image.crop((x, y, x + w, y + self.content_h))
      self._tbt_cache_key = cache_key
    return w

  def _hud_cache_values(self, hud, guidance):
    # Compare the exact display outputs for continuously changing values.
    # Keep every other field conservative, including future/unknown fields.
    # The path painter and vehicle inputs retain the original unrounded HUD.
    # Bluetooth publishes raw metres and route bookkeeping. The Pi HUD only
    # compares the icons, formatted distances and times shown on screen.
    values = dict(hud)
    # These counters advance at carState frequency. Only the separate Park
    # renderer draws them, and it still receives the complete snapshot.
    values.pop("trip_distance_km", None)
    values.pop("trip_duration_s", None)
    values.pop("_tbt_current_road", None)  # Only the visible title affects the HUD cache.
    values["gps_satellites"] = hud.get("gps_satellites", 0) > 0
    for name in ("navdy_connected", "navdy_active", "navdy_guidance_valid", "navdy_distance", "navdy_navi_type",
                 "navdy_turn_type", "navdy_guidance_seen", "navdy_route_points", "navdy_next_turn_type",
                 "navdy_next_distance", "navdy_arrival_time", "navdy_utc_offset_s", "navdy_remaining_seconds", "navdy_destination_distance"):
      values.pop(name, None)
    # A speed change can also change the entire border. Keep that in the
    # full HUD comparison even when only the top instruments are updated.
    values["v_ego"] = self._get_border_color(hud)
    values.pop("accel", None)
    values.pop("ignore_limit_timer", None)
    for name in ("steering_angle", "gps_bearing"):
      values[name] = self._icon_rotation_key(float(hud.get(name, 0.0) or 0.0))
    # Preserve the raw limit for cruise warning thresholds. Only the selected
    # distance label and signs can change the pixels in the second column.
    limit, remaining = self._active_speed_limit(hud)
    label = hud_render_support.format_speed_limit_distance(remaining) if remaining > 0 else None
    for name in ("stock_limit_speed_left_dist", "cam_limit_speed_left_dist", "section_left_dist"):
      values.pop(name, None)
    values["set_speed"] = self._value(hud.get("set_speed", hud.get("cruise_speed"))) if hud.get("is_cruise_set") else "--"
    return (values, guidance, limit, self._sdi_icons(hud, limit)), label

  @staticmethod
  def _can_share_rgba():
    # Pillow normally maps RGBA as copy-on-write. Probe once because a
    # Pillow build that detaches on draw must use the normal export path.
    try:
      pixels = np.zeros((1, 1, 4), dtype=np.uint8)
      image = Image.fromarray(pixels)
      image.readonly = 0
      ImageDraw.Draw(image).point((0, 0), fill=(1, 2, 3, 4))
      return pixels.tobytes() == b"\x01\x02\x03\x04"
    except (AttributeError, TypeError, ValueError):
      return False

  def _new_overlay(self, has_camera, previous=None):
    # Allocate a private, contiguous RGBA canvas for each changed HUD. SDL can
    # read the same bytes after painting, even if it retains the previous HUD.
    base = self._overlay_camera_base if has_camera else self._overlay_base
    if previous is not None:
      base = self.overlay_buffer(previous)
      if base is None:
        self._overlay_storage = None
        return previous.copy()
    return self._copy_overlay(base)

  def _copy_overlay(self, base):
    self._overlay_storage = None
    if not self._shared_rgba:
      return Image.fromarray(base).copy()
    pixels = base.copy()
    image = Image.fromarray(pixels)
    if image.readonly:
      # Only our fresh, writable array may opt out of copy-on-write.
      image.readonly = 0
      self._overlay_storage = image.im, pixels
    return image

  def overlay_buffer(self, image):
    # Drawing operations that replace the PIL storage take the copy path.
    if self._overlay_storage is not None and self._overlay_storage[0] is image.im:
      return self._overlay_storage[1]
    return None

  def _hud_key(self, hud, has_camera, *, preparing=False):
    if hud.get("_state_stale"):
      return None
    speed = self._current_speed_text(hud)
    if not isinstance(speed, int):
      return None
    guidance = self._tbt_display_value(hud)
    # A burst can span a blink step. Use the same sample for the cache and
    # painting, and never start or reset the animation on speculative work.
    steps = ()
    if not preparing or hud.get("left_blinker") or hud.get("right_blinker"):
      if preparing and self._blink_started_at is None:
        return None
      steps = self._blinker_steps(hud, self._tbt_width if guidance is not None else 0)
    panels, label = self._hud_cache_values(hud, guidance)
    return _HudKey(bool(has_camera), bool(self.config.is_metric), panels, self._long_indicator_alphas, steps,
                   speed, self._current_speed_color(hud), hud.get("ignore_limit_timer"), label)

  def _hud_damage(self, key, old):
    if key is None or old is None or not key.has_camera or not old.has_camera:
      return None
    if key.metric != old.metric or key.panels != old.panels or key.blinker_steps != old.blinker_steps:
      return None
    speed = timer = limit = indicator = None
    if key.timer != old.timer:
      timer = 0, 0, self.target_w, self.border_size
    # The normal three-digit speed and unit occupy the transparent space
    # reserved between the two blind-spot indicators, above the blinkers.
    if key.speed != old.speed or key.speed_color != old.speed_color:
      if self.row_h < 150 or self.camera_w / 2 <= self._tbt_width + self._bsd_speed_clearance or max(key.speed, old.speed) > 999:
        return None
      left, right = self._speed_span()
      speed = left, self.content_y, right, self.content_y + round(self.row_h)
    if key.limit_label != old.limit_label or key.indicator_alphas != old.indicator_alphas:
      if self.panel_w < 150 or self.row_h < 150 or key.blinker_steps:
        return None
      bottom = self.content_y + self.content_h
      if key.limit_label != old.limit_label:
        limit = self.left_aux_x, self.content_y, self.camera_x, bottom
      if key.indicator_alphas != old.indicator_alphas:
        indicator = self.right_panel_x, self.content_y, self.right_panel_x + self.panel_w, bottom
    damage = _HudDamage(speed, timer, limit, indicator)
    return damage if any(damage) else None

  def _speed_span(self):
    cx = self.camera_x + self.camera_w // 2
    half = int(self._bsd_speed_clearance) - 2
    return cx - half, cx + half

  def _draw_hud(self, image, data, has_camera, damage=None, blinker_steps=None):
    if damage is None:
      return super()._draw_hud(image, data, has_camera, blinker_steps=blinker_steps)
    draw = ImageDraw.Draw(image)
    if damage.limit or damage.indicator:
      # Map the read-only background. Restore each opaque column before
      # compositing so fading icons never accumulate on a retained frame.
      base = Image.fromarray(self._overlay_camera_base)
      if damage.limit:
        image.paste(base.crop(damage.limit), damage.limit)
        self._draw_left_aux_panel(image, draw, data, Colors.WHITE, Colors.RED)
      if damage.indicator:
        image.paste(base.crop(damage.indicator), damage.indicator)
        self._draw_right_panel(image, draw, data, Colors.RED)
    if damage.speed:
      image.paste((0, 0, 0, 0), damage.speed)
      self._draw_camera_overlays(draw, data, Colors.WHITE)
    if damage.timer:
      draw.rectangle((0, 0, self.target_w - 1, self.border_size - 1), fill=self._get_border_color(data))
      self._draw_ignore_limit_timer(image, data)

  def prepare_hud(self, hud):
    # Do not advance animations here. The display thread corrects changed
    # instruments or rejects the result on a warning or layout change.
    if self._hud_prefetch is not None and self._parallel_path:
      hud = self._with_guidance_title(hud)
      # Predict only the icon visibility. Publication checks the current projection.
      if self._barrier_sides:
        hud = hud | dict.fromkeys(self._barrier_sides, False)
      key = self._hud_key(hud, True, preparing=True)
      if key is not None and key != self._hud_cache_key:
        # Only share the immutable pixels of a published HUD. The worker
        # takes its own copy before drawing, with no shared PIL surface.
        damage = self._hud_damage(key, self._hud_cache_key)
        base = self.overlay_buffer(self._hud_cache_image) if damage else None
        self._hud_prefetch.submit(hud, key, base, damage)

  def render_overlay(self, transform, models, has_camera):
    started = time.monotonic()
    self._park_active = False
    self._update_filter_intervals(started)
    self._source_to_panel = transform.copy()
    self._source_to_panel[0, 2] += self.camera_x
    self._source_to_panel[1, 2] += self.camera_y
    model_valid, hud, path = models.get_render_data()
    hud = self._with_guidance_title(hud)
    barriers, display_hud = self._prepare_blind_spots(path, hud) if has_camera and model_valid else ({}, hud)
    self._barrier_sides = tuple(barriers)
    self._update_long_indicator(hud, started)
    snapshot_at = time.monotonic()
    # Camera and metadata arrive independently. Reuse a complete immutable HUD
    # while its current values are unchanged, including across path updates.
    # Blinkers animate on the renderer's clock; stale-data text is drawn by the
    # scene after this call. The longitudinal indicator uses its current pixels.
    hud_key = self._hud_key(display_hud, has_camera)
    cacheable = hud_key is not None
    hud_reused = cacheable and self._hud_cache_image is not None and hud_key == self._hud_cache_key
    # SDL damage is relative to the last published image, even if the
    # unpublished worker image only needs a small correction.
    damage = None if hud_reused else self._hud_damage(hud_key, self._hud_cache_key)
    self.overlay_update = damage.texture_update(self._hud_cache_image) if damage else None
    prepared, jobs = None, 0
    if self._hud_prefetch is not None:
      jobs, self._hud_prefetch.submitted = self._hud_prefetch.submitted, 0
      prepared = self._hud_prefetch.take(hud_key if not hud_reused else None)
    if prepared is not None:
      image, self._overlay_storage, damage = prepared
    else:
      image = self._hud_cache_image if hud_reused else self._new_overlay(has_camera, self._hud_cache_image if damage else None)
    copied_at = time.monotonic()
    path_pixels = None
    path_future = None
    path_elapsed = path_cpu = 0.0
    path_age = None
    lead_elapsed = 0.0
    asynchronous, received_at, valid_until, clock = self._path_context
    if not asynchronous and self._path_worker is not None:
      self._stop_path_pipeline()
    lanes_visible = self._get_border_color(hud) != Colors.Border.DISENGAGED
    # Brake/blinker/steering colors do not change lane geometry. Keep the
    # compatible layer until the next style is ready instead of blanking all
    # lanes on every transient input change. Real visibility changes still
    # invalidate immediately, as do units, projection and input freshness.
    key = tuple(self._source_to_panel.ravel()), bool(self.config.is_metric), lanes_visible
    eligible = bool(has_camera and model_valid)
    signature = eligible, key
    invalidated = signature != self._path_signature
    if invalidated:
      self._path_epoch += 1
      self._path_signature = signature
      self._sync_path = None
      if self._path_worker is not None:
        self._path_worker.invalidate()
    received_at = clock() if received_at is None else received_at
    deadline = received_at + LAYER.path_max_age_s if valid_until is None else min(valid_until, received_at + LAYER.path_max_age_s)
    request = PathRequest(path, hud, self._source_to_panel.copy(), bool(self.config.is_metric), key,
                          self._path_epoch, deadline, received_at)
    path_reason = "invalid"
    early_reason = None
    result = new_result = None
    if asynchronous and eligible:
      if self._path_worker is None:
        self._start_path_pipeline()
      # Start the latest path before HUD rasterization. The independent CPU
      # painter can overlap this frame instead of losing the entire HUD time.
      result, path_reason = self._poll_path(request, clock())
      early_reason = path_reason
      if path_reason == "ready":
        new_result = result
      path_elapsed = path_cpu = lead_elapsed = None
    elif eligible:
      if self._parallel_path and path.get("path_x") and path.get("calib_transform") is not None:
        if self._path_executor is None:
          self._path_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cluster-path-layer")
        path_future = self._path_executor.submit(self._render_path_layer, path, hud)
      else:
        path_pixels, path_elapsed, path_cpu = self._render_path_layer(path, hud)
    else:
      self._reset_leads()
      self._lead_elapsed = 0.0
    hud_started = time.monotonic()
    hud_cpu_started = thread_time()
    try:
      if not hud_reused:
        if prepared is None or damage:
          self._draw_hud(image, display_hud, has_camera, damage, hud_key.blinker_steps if hud_key is not None else None)
        self._hud_cache_key = deepcopy(hud_key) if cacheable else None
        self._hud_cache_image = image if cacheable else None
    finally:
      hud_elapsed = time.monotonic() - hud_started
      hud_cpu = thread_time() - hud_cpu_started
      wait_started = time.monotonic()
      # Even a HUD exception must join the path worker before the next frame
      # or session cleanup can change filters, fonts, configuration or buffers.
      if path_future is not None:
        path_pixels, path_elapsed, path_cpu = path_future.result()
      path_wait = time.monotonic() - wait_started if path_future is not None else 0.0
    if asynchronous and eligible:
      # Collect after HUD work so a path that completed during it is usable
      # immediately. The duplicate-input guard prevents this second poll from
      # scheduling the same immutable snapshot again. Neither poll joins.
      if self._path_worker is not None:
        result, path_reason = self._poll_path(request, clock())
        if path_reason == "ready":
          new_result = result
        elif path_reason == "pending" and early_reason in ("expired", "incompatible"):
          # The second poll must not erase why this frame lost its retained
          # path merely because the replacement is now waiting to finish.
          path_reason = early_reason
      if result is not None:
        path_pixels, timings = result.value
        path_age = max(0.0, clock() - result.request.received_at)
        # An early completion becomes "retained" at the second poll. Count
        # its work once in this frame by identity, not only the final reason.
        if result is new_result:
          path_elapsed, path_cpu, lead_elapsed = (timings[name] for name in ("path", "path_cpu", "path_labels"))
    elif not asynchronous:
      lead_elapsed = self._lead_elapsed
      if eligible:
        self._sync_path = request, (path_pixels, {"path": path_elapsed, "path_cpu": path_cpu, "path_labels": lead_elapsed})
    if barriers:
      # The worker can retain an older path. Apply this frame's warnings without
      # mutating that shared layer or waiting for the next path to complete.
      path_pixels = path_pixels.copy() if path_pixels is not None else np.zeros((self.camera_h, self.camera_w, 4), np.uint8)
      self._draw_blind_spot_barriers(path_pixels, barriers)
    self.last_frame_timings = {"camera_copy": copied_at - snapshot_at, "snapshot": snapshot_at - started,
                               "path": path_elapsed, "path_cpu": path_cpu, "hud": hud_elapsed, "hud_cpu": hud_cpu,
                               "hud_reused": int(hud_reused), "hud_prepared": int(prepared is not None), "hud_prepare_jobs": jobs,
                               "path_wait": path_wait, "path_labels": lead_elapsed, "path_age": path_age,
                               "path_async": int(asynchronous), "path_visible": int(path_pixels is not None),
                               "path_ready": int(path_reason in ("ready", "retained")),
                               "path_expected": int(eligible and bool(path.get("path_x"))),
                               "path_pending": int(path_reason == "pending"), "path_expired": int(path_reason == "expired"),
                               "path_incompatible": int(path_reason == "incompatible"),
                               "path_invalid": int(not eligible), "path_reset": int(invalidated)}
    return image, path_pixels

  @staticmethod
  def _fill_polygon_alpha(image, polygon, color, alpha, blender=None):
    if image.shape[2] == 4 and (blender is None or blender._shape[2] != 4):
      blender = ColorBlendWorkspace(image.shape[1], channels=4)
    return ClusterRenderer._fill_polygon_alpha(image, polygon, color, alpha, blender)

  @staticmethod
  def _fill_polygon_gradient(image, polygon, colors, stops, blender=None):
    if image.shape[2] != 4:
      return ClusterRenderer._fill_polygon_gradient(image, polygon, colors, stops, blender)
    if blender is None or blender._shape[2] != 4:
      blender = ColorBlendWorkspace(image.shape[1], channels=4)
    x, y, width, height = cv2.boundingRect(polygon)
    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + width, image.shape[1]), min(y + height, image.shape[0])
    if x0 >= x1 or y0 >= y1:
      return
    roi = image[y0:y1, x0:x1]
    mask = np.zeros(roi.shape[:2], dtype=np.uint8)
    cv2.fillPoly(mask, [polygon - np.array([x0, y0], dtype=np.int32)], 255)
    palette = _gradient_palette(y0, roi.shape[0], image.shape[0], tuple(map(tuple, colors)), tuple(stops))
    for band_y0, band_y1, color in palette:
      band_mask = mask[band_y0:band_y1]
      band_x, mask_y, band_w, band_h = cv2.boundingRect(band_mask)
      if band_w == 0 or band_h == 0:
        continue
      alpha = color[3] / 255.0
      if alpha <= 0.0:
        continue
      band = roi[band_y0 + mask_y:band_y0 + mask_y + band_h, band_x:band_x + band_w]
      band_mask = band_mask[mask_y:mask_y + band_h, band_x:band_x + band_w]
      cv2.copyTo(blender.blend(band, color[:3], alpha), band_mask, band)

  def _draw_lead_indicator(self, camera_region, hud_data):
    if camera_region.shape[2] != 4:
      return super()._draw_lead_indicator(camera_region, hud_data)
    started = time.monotonic()
    offset = np.array([self.camera_x, self.camera_y], dtype=np.float32)
    for lead, info in zip(self._lead_vehicles, self._lead_info, strict=True):
      opacity = lead.fade_filter.x
      if lead.bar.size == 0 or int(255 * opacity) == 0:
        continue
      self._fill_polygon_alpha(camera_region, (lead.bar - offset).astype(np.int32), Colors.RED, opacity, self._color_blender)
      x, y = map(int, lead.bar[[0, 3]].mean(axis=0) - offset)
      speed = max(0.0, float(hud_data.get("v_ego", 0) or 0) + float(info.get("v_rel", 0) or 0))
      metric = getattr(self.config, "is_metric", True)
      labels = (f"{float(info.get('d_rel', 0)):.0f} m", f"{speed * (SPEED.mps_to_kph if metric else SPEED.mps_to_mph):.0f} {'km/h' if metric else 'mph'}")
      for label, baseline in zip(labels, (y - 13, y + 27), strict=True):
        glyph = self._lead_glyph(label)
        sprite = glyph.colored(Colors.WHITE, Colors.BLACK).copy()
        sprite.putalpha(sprite.getchannel("A").point(lambda value, opacity=opacity: round(value * opacity)))
        left, top = x - glyph.anchor_x, baseline - glyph.anchor_y
        x0, y0 = max(0, left), max(0, top)
        x1, y1 = min(camera_region.shape[1], left + sprite.width), min(camera_region.shape[0], top + sprite.height)
        if x1 > x0 and y1 > y0:
          roi = camera_region[y0:y1, x0:x1]
          sprite = sprite.crop((x0 - left, y0 - top, x1 - left, y1 - top))
          mask = sprite.getchannel("A")
          sprite.putalpha(255)
          image = Image.fromarray(roi)
          image.paste(sprite, (0, 0), mask)
          roi[:] = np.asarray(image)
    self._lead_elapsed = time.monotonic() - started

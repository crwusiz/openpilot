"""Compose the existing cluster HUD over locally decoded WebRTC camera frames."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
from pathlib import Path
import threading
import time

import cv2
import numpy as np
from PIL import Image, ImageDraw

try:
  from openpilot.selfdrive.addon.cluster.cluster_render_support import IMAGE, LAYOUT, Colors
except ImportError:
  from cluster_render_support import IMAGE, LAYOUT, Colors

try:
  from .camera_frame import YuvCameraFrame
  from .h264_protocol import SCENE, VIDEO, park_state_deadline, source_input_deadline, validate_scene
  from .scene_layers import LAYER, LayeredRenderer, SceneLayers, camera_contrast_lut
except ImportError:
  from camera_frame import YuvCameraFrame
  from h264_protocol import SCENE, VIDEO, park_state_deadline, source_input_deadline, validate_scene
  from scene_layers import LAYER, LayeredRenderer, SceneLayers, camera_contrast_lut


def source_panel_geometry(source_size, panel_size):
  """Use the same even NV12 crop as ClusterLiveCamera, in raw-camera pixels."""
  width, height = source_size
  target_w, target_h = panel_size
  if width / height < target_w / target_h:
    crop_w, crop_h = width, min(height, int(round(width / (target_w / target_h))))
  else:
    crop_w, crop_h = min(width, int(round(height * target_w / target_h))), height
  crop_w, crop_h = max(2, crop_w & ~1), max(2, crop_h & ~1)
  crop_x = max(0, ((width - crop_w) // 2) & ~1)
  crop_y = max(0, ((height - crop_h) // 2) & ~1)
  scale_x, scale_y = target_w / crop_w, target_h / crop_h
  transform = np.array([
    [scale_x, 0.0, -crop_x * scale_x],
    [0.0, scale_y, -crop_y * scale_y],
    [0.0, 0.0, 1.0],
  ], dtype=np.float32)
  return (crop_x, crop_y, crop_w, crop_h), transform


def _arrival_time(value, clock):
  value = clock() if value is None else float(value)
  if not math.isfinite(value):
    raise ValueError("Arrival time must be finite")
  return value


class _SceneCamera:
  def __init__(self, frame, transform):
    self.frame, self.transform = frame, transform

  def get_frame(self):
    return self.frame

  def get_source_to_panel_transform(self, panel_x=0, panel_y=0):
    transform = self.transform.copy()
    transform[0, 2] += panel_x
    transform[1, 2] += panel_y
    return transform


class _SceneModels:
  def __init__(self, valid, hud, path):
    self.data = valid, hud, path

  def get_render_data(self):
    return self.data


@dataclass(slots=True)
class _SceneSettings:
  width: int
  height: int
  fps: float
  side_panel_width: int
  BASEDIR: Path
  asset_dir: Path
  font_bold: str
  font_regular: str
  border_size: int = LAYOUT.border_px
  require_assets: bool = True
  is_metric: bool = True
  speed_unit: str = "km/h"
  rotate_180: bool = False


class H264Scene:
  """Own one camera frame and one bounded, validated metadata snapshot.

  update() is called only for a newly received metadata message. Decoded camera
  frames have a separate arrival clock; rendering never refreshes either age.
  Wire schema/size validation is performed before update() by the receiver.
  All pygame/SDL operations remain in HdmiDisplay, outside this class.
  """

  def __init__(self, asset_root=None, width=1920, height=480, fps=20, clock=time.monotonic,
               state_timeout=SCENE.state_freshness_s, video_timeout=SCENE.state_freshness_s):
    width, height = int(width), int(height)
    if not 64 <= height <= VIDEO.max_output_height or not 128 <= width <= VIDEO.max_output_width:
      raise ValueError("Unsupported cluster output dimensions")
    borders = 2 * LAYOUT.border_px
    side_panel_width = (height - borders) // LAYOUT.rows
    if width - borders - side_panel_width * LAYOUT.side_columns < 2:
      raise ValueError("Output is too narrow for the cluster panels")
    for timeout in (state_timeout, video_timeout):
      if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Freshness timeouts must be positive and finite")
    asset_root = Path(__file__).resolve().parent / "assets" if asset_root is None else Path(asset_root)
    self.clock = clock
    self.state_timeout, self.video_timeout = state_timeout, video_timeout
    self.config = _SceneSettings(
      width=width, height=height, fps=min(max(float(fps), 1.0), float(VIDEO.max_fps)),
      side_panel_width=side_panel_width, BASEDIR=asset_root.parent, asset_dir=asset_root,
      font_bold=str(asset_root / "fonts" / "NotoSansKR-Bold.ttf"),
      font_regular=str(asset_root / "fonts" / "NotoSansKR-Bold.ttf"),
    )
    self.renderer = LayeredRenderer(self.config)
    self._lock = threading.Lock()
    self._snapshot = None
    self._state_received_at = self._video_received_at = None
    self._video = None
    self._video_generation = 0
    self._panel_key = self._panel = self._panel_transform = None
    self._layer_key = self._layer_pixels = self._layer_uv = None
    self._park_image = self._park_overlay = None
    self._park_visible = False
    self._park_upload_status = (False, None, None, None)
    self.park_pairing_status = ""
    self._camera_executor = None
    self._gpu_camera = False
    self._contrast = IMAGE.camera_contrast
    self._contrast_lut = camera_contrast_lut(self._contrast)
    self.last_frame_timings = {}
    self.last_status = {"state_fresh": False, "video_fresh": False, "camera_drawn": False, "model_valid": False}

  def close(self):
    # A saved receive exception can retain this scene through its traceback
    # until Python collects the cycle. Release the large fonts, renderer
    # caches and camera buffers immediately at the session boundary instead.
    executor, self._camera_executor = self._camera_executor, None
    if executor is not None:
      executor.shutdown(wait=True, cancel_futures=True)
    with self._lock:
      if self.renderer is not None:
        self.renderer.close()
      self.renderer = None
      self._snapshot = self._video = self._panel = self._panel_transform = None
      self._panel_key = self._contrast_lut = None
      self._layer_key = self._layer_pixels = self._layer_uv = None
      self._park_image = self._park_overlay = None

  def set_gpu_camera(self, enabled):
    # Activated only after successful real GPU presentation, not by a request
    # for acceleration or an untested SDL renderer setting.
    self._gpu_camera = bool(enabled)

  def set_park_upload_status(self, enabled, action, state, reason):
    self._park_upload_status = enabled, action, state, reason

  def set_park_visible(self, visible):
    self._park_visible = bool(visible)

  def update(self, snapshot, received_at=None, *, take_ownership=False):
    """Keep a validated snapshot. Transfer only private decoded metadata."""
    validate_scene(snapshot)
    arrival = _arrival_time(received_at, self.clock)
    source_size = snapshot.get("source_size")
    if not take_ownership:
      snapshot = deepcopy(snapshot)
    if road := snapshot.pop("tbt_current_road", ""):
      snapshot["hud"]["_tbt_current_road"] = road
    snapshot["source_size"] = None if source_size is None else tuple(source_size)
    path = snapshot["path"]
    for name in ("path_x", "path_y", "path_z"):
      path.setdefault(name, [])
    calibration = path.get("calib_transform")
    if calibration is not None:
      calibration = np.asarray(calibration, dtype=np.float32)
      if calibration.shape != (3, 3) or not np.isfinite(calibration).all():
        raise ValueError("Camera calibration must be a finite 3x3 matrix")
      path["calib_transform"] = calibration
    with self._lock:
      self._snapshot, self._state_received_at = snapshot, arrival

  def set_video(self, rgb, received_at=None, *, take_ownership=False):
    """Keep the decoder-owned planes or take a private snapshot of RGB pixels."""
    if isinstance(rgb, YuvCameraFrame) and not take_ownership:
      rgb = rgb.to_rgb()
    if not isinstance(rgb, YuvCameraFrame):
      if hasattr(rgb, "to_ndarray"):
        rgb = rgb.to_ndarray(format="rgb24")
      rgb = np.asarray(rgb)
      if rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[2] != 3 or any(
        not 2 <= dimension <= VIDEO.max_decoded_dimension for dimension in rgb.shape[:2]
      ):
        raise ValueError("Decoded video must be a bounded RGB24 frame")
      rgb = np.ascontiguousarray(rgb) if take_ownership else np.array(rgb, copy=True, order="C")
    arrival = _arrival_time(received_at, self.clock)
    with self._lock:
      self._video, self._video_received_at = rgb, arrival
      self._video_generation += 1

  def _update_contrast(self, value):
    contrast = float(value) if type(value) in (float, int) and IMAGE.min_contrast <= value <= IMAGE.max_contrast else IMAGE.camera_contrast
    if self._contrast != contrast:
      self._contrast_lut = camera_contrast_lut(contrast)
      self._contrast = contrast

  def _fresh_car_state(self, snapshot, state_at, now):
    return (state_at is not None and 0 <= now - state_at <= self.state_timeout
            and now <= source_input_deadline(snapshot, "car_state_age_ms", state_at))

  def parked_at(self, now):
    with self._lock:
      snapshot, state_at = self._snapshot, self._state_received_at
    return state_at is not None and state_at <= now <= park_state_deadline(snapshot, state_at, self.state_timeout)

  def prepare_hud(self, now):
    with self._lock:
      snapshot, state_at = self._snapshot, self._state_received_at
    if (self._gpu_camera and snapshot is not None and snapshot.get("source_size") is not None
        and self._fresh_car_state(snapshot, state_at, now) and not snapshot["hud"].get("parked")
        and (snapshot.get("is_metric") is not False) == self.config.is_metric):
      self.renderer.prepare_hud(snapshot["hud"])

  def _camera_panel(self, rgb, source_size, generation):
    key = generation, source_size, self._contrast
    if key != self._panel_key:
      panel_size = self.renderer.camera_w, self.renderer.camera_h
      (crop_x, crop_y, crop_w, crop_h), transform = source_panel_geometry(source_size, panel_size)
      raw_w, raw_h = source_size
      if isinstance(rgb, YuvCameraFrame):
        rgb = rgb.to_rgb()
      decoded_h, decoded_w = rgb.shape[:2]
      if (decoded_w, decoded_h) == source_size:
        panel = cv2.resize(rgb[crop_y:crop_y + crop_h, crop_x:crop_x + crop_w], panel_size,
                           interpolation=cv2.INTER_LINEAR)
      else:
        # H264 encodes a scaled full sensor image. Map the ORIGINAL even crop
        # into that image instead of cropping by the decoded aspect ratio.
        # Pixel-center offsets match OpenCV resize's source sampling convention.
        ratio_x, ratio_y = decoded_w / raw_w, decoded_h / raw_h
        inverse = np.array([
          [crop_w / panel_size[0] * ratio_x, 0.0, (crop_x + crop_w / panel_size[0] * 0.5) * ratio_x - 0.5],
          [0.0, crop_h / panel_size[1] * ratio_y, (crop_y + crop_h / panel_size[1] * 0.5) * ratio_y - 0.5],
        ], dtype=np.float32)
        panel = cv2.warpAffine(rgb, inverse, panel_size, flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                               borderMode=cv2.BORDER_REPLICATE)
      cv2.LUT(panel, self._contrast_lut, dst=panel)
      self._panel, self._panel_transform = panel, transform
      self._panel_key = key
    return self._panel, self._panel_transform

  def _camera_layer(self, rgb, source_size, generation):
    key = generation, source_size, self._contrast
    panel_size = self.renderer.camera_w, self.renderer.camera_h
    (x, y, width, height), transform = source_panel_geometry(source_size, panel_size)
    if key != self._layer_key:
      decoded_h, decoded_w = rgb.shape[:2]
      left, top = x * decoded_w / source_size[0], y * decoded_h / source_size[1]
      right = (x + width) * decoded_w / source_size[0]
      bottom = (y + height) * decoded_h / source_size[1]
      # Keep one extra sampling pixel at the crop edges. SDL's linear filter
      # must see the same neighbouring pixels as warpAffine, not an artificial
      # clamp at a fractional crop boundary. No CPU camera scaling is needed.
      x0, y0 = max(0, math.floor(left) - 1), max(0, math.floor(top) - 1)
      x1, y1 = min(decoded_w, math.ceil(right) + 1), min(decoded_h, math.ceil(bottom) + 1)
      # GLES2 natively accepts RGBA32, not RGB24. Prepare that exact layout on
      # the camera worker instead of SDL converting every camera upload on
      # the presentation thread. Preserve the RGB LUT and opaque alpha even
      # when contrast is below 1.0; no CPU camera scaling or quality change.
      self._layer_pixels = cv2.cvtColor(cv2.LUT(rgb[y0:y1, x0:x1], self._contrast_lut), cv2.COLOR_RGB2RGBA)
      self._layer_uv = ((left - x0) / (x1 - x0), (top - y0) / (y1 - y0),
                        (right - x0) / (x1 - x0), (bottom - y0) / (y1 - y0))
      self._layer_key = key
    return self._layer_pixels, self._layer_uv, transform

  def _prepare_camera_layer(self, rgb, source_size, generation):
    started = time.monotonic()
    return self._camera_layer(rgb, source_size, generation), time.monotonic() - started

  def render(self, now=None):
    return self._render(now, layered=False)

  def render_layers(self, now=None):
    return self._render(now, layered=True)

  def _render(self, now, layered):
    now = _arrival_time(now, self.clock)
    with self._lock:
      if self.renderer is None:
        raise RuntimeError("Cannot render a closed H.264 scene")
      snapshot, state_at = self._snapshot, self._state_received_at
      rgb, video_at = self._video, self._video_received_at
      video_generation = self._video_generation
    video_fresh = video_at is not None and 0 <= now - video_at <= self.video_timeout
    snapshot = {} if snapshot is None else snapshot
    state_fresh = self._fresh_car_state(snapshot, state_at, now)
    self.config.is_metric = snapshot.get("is_metric") is not False
    self.config.speed_unit = "km/h" if self.config.is_metric else "mph"
    self.config.rotate_180 = snapshot.get("rotate_180") is True
    hud = snapshot.get("hud", {}) if state_fresh else {"_state_stale": True}
    if hud.get("parked") is True:
      if self._park_visible:
        return self._render_park(hud, video_fresh, layered)
      # The shared RGB renderer uses the parked flag to switch views for USB.
      hud = {**hud, "parked": False}
    self._park_image = self._park_overlay = None
    self._update_contrast(snapshot.get("camera_contrast", IMAGE.camera_contrast))
    path = snapshot.get("path", {"path_x": [], "path_y": [], "path_z": [], "calib_transform": None})
    model_valid = (state_fresh and video_fresh and snapshot.get("model_valid") is True
                   and now <= source_input_deadline(snapshot, "model_age_ms", state_at))
    path_deadline = now if state_at is None else min(
      state_at + min(self.state_timeout, LAYER.path_max_age_s),
      source_input_deadline(snapshot, "car_state_age_ms", state_at),
      source_input_deadline(snapshot, "model_age_ms", state_at),
    )
    self.renderer.configure_path_pipeline(layered and self._gpu_camera, now if state_at is None else state_at,
                                          path_deadline, self.clock)
    panel_started = time.monotonic()
    pixels, uv = None, (0, 0, 1, 1)
    camera_future = None
    if video_fresh and snapshot.get("source_size") is not None:
      if layered:
        source_size = snapshot["source_size"]
        crop, transform = source_panel_geometry(source_size, (self.renderer.camera_w, self.renderer.camera_h))
        if isinstance(rgb, YuvCameraFrame):
          # The GPU samples the full decoder planes. Keep the same sensor-space
          # crop and projection as the RGB renderer without staging any pixels.
          x, y, width, height = crop
          raw_w, raw_h = source_size
          pixels, uv = rgb, (x / raw_w, y / raw_h, (x + width) / raw_w, (y + height) / raw_h)
        elif self._layer_key != (video_generation, source_size, self._contrast):
          # One CPU-only preparation job overlaps contrast/crop-buffer work
          # with path/HUD rasterization. Every frame joins its job: there is
          # never a queue of camera work or SDL work on this worker.
          if self._camera_executor is None:
            self._camera_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cluster-camera-layer")
          camera_future = self._camera_executor.submit(self._prepare_camera_layer, rgb, source_size, video_generation)
        else:
          pixels, uv, transform = self._camera_layer(rgb, source_size, video_generation)
        panel = True
      else:
        panel, transform = self._camera_panel(rgb, snapshot["source_size"], video_generation)
    else:
      panel, transform = None, np.eye(3, dtype=np.float32)
      model_valid = False
    panel_elapsed = time.monotonic() - panel_started
    models = _SceneModels(model_valid, hud, path)
    path_pixels = None
    if layered:
      try:
        image, path_pixels = self.renderer.render_overlay(transform, models, panel is not None)
      finally:
        if camera_future is not None:
          (pixels, uv, _), panel_elapsed = camera_future.result()
    else:
      image = self.renderer.render(_SceneCamera(panel, transform), models)
    if not state_fresh and panel is not None:
      self.renderer._centered(ImageDraw.Draw(image), self.renderer.camera_x + self.renderer.camera_w / 2,
                              self.renderer.camera_y + self.renderer.camera_h * 0.60,
                              "WAITING FOR LIVE DATA...", self.renderer.font_warning, Colors.RED,
                              stroke_width=2, stroke_fill=Colors.BLACK)
    self.last_frame_timings = dict(self.renderer.last_frame_timings)
    self.last_frame_timings["camera_panel"] = panel_elapsed
    self.last_status = {"state_fresh": state_fresh, "video_fresh": video_fresh, "camera_drawn": panel is not None, "model_valid": bool(model_valid)}
    if layered:
      return SceneLayers(image, pixels, (self.renderer.camera_x, self.renderer.camera_y,
                                        self.renderer.camera_w, self.renderer.camera_h), uv, self.config.rotate_180, path_pixels,
                         overlay_token=image, camera_contrast=self._contrast, overlay_pixels=self.renderer.overlay_buffer(image),
                         overlay_update=self.renderer.overlay_update)
    return image.transpose(Image.Transpose.ROTATE_180) if self.config.rotate_180 else image

  def _render_park(self, hud, video_fresh, layered):
    started = time.monotonic()
    if self._park_image is None:
      self.renderer.reset_path_for_park()
    weather = {key: hud.get(f"park_weather_{key}") for key in SCENE.park_weather_fields}
    upload_enabled, action, state, reason = self._park_upload_status
    image = self.renderer.render_park({**hud, "park_weather": weather if any(v is not None for v in weather.values()) else None,
                                       "park_pairing_status": self.park_pairing_status,
                                       "park_log_upload_enabled": upload_enabled,
                                       "park_log_upload_state": state if action == "park_upload_logs" else None,
                                       "park_log_upload_reason": reason if action == "park_upload_logs" else None})
    if image is not self._park_image:
      self._park_image, self._park_overlay = image, None
    self.last_frame_timings = {"hud": time.monotonic() - started}
    self.last_status = {"state_fresh": True, "video_fresh": video_fresh, "camera_drawn": False, "model_valid": False, "parked": True}
    if layered:
      if self._park_overlay is None:
        self._park_overlay = image.convert("RGBA")
      return SceneLayers(self._park_overlay, None, (0, 0, 0, 0), (0, 0, 1, 1), self.config.rotate_180,
                         overlay_token=self._park_overlay)
    return image.transpose(Image.Transpose.ROTATE_180) if self.config.rotate_180 else image

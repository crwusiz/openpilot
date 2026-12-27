import ctypes
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import ipaddress
import logging
import os
import subprocess
import time

try:
  from .hdmi_profiles import BRIGHTNESS, PROFILE, STARTUP
  from .display_controls import DisplayControls, cluster_font_path
  from .navdy_confirmation import read_pairing_prompt
  from .texture_presenter import TexturePresenter, YuvCameraFrame, YuvPresentationError
  from .touch_status import TouchWorker
except ImportError:
  from hdmi_profiles import BRIGHTNESS, PROFILE, STARTUP
  from display_controls import DisplayControls, cluster_font_path
  from navdy_confirmation import read_pairing_prompt
  from texture_presenter import TexturePresenter, YuvCameraFrame, YuvPresentationError
  from touch_status import TouchWorker


LOG = logging.getLogger("cluster_receiver.hdmi")


@dataclass(frozen=True, slots=True)
class RefreshConfig:
  network_s: float = 2.0
  nmcli_timeout_s: float = 1.0
  fps_window_s: float = 2.0
  panel_s: float = 1.0


REFRESH = RefreshConfig()


def _run_nmcli(*args):
  return subprocess.run(
    ["nmcli", "--terse", "--escape", "no", "--colors", "no", *args],
    check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    timeout=REFRESH.nmcli_timeout_s, env={**os.environ, "LC_ALL": "C"},
  ).stdout


def get_network_status(interface):
  """Read the active network and local IPv4 address without scanning for APs."""
  try:
    details = _run_nmcli("--fields", "GENERAL.STATE,GENERAL.TYPE,IP4.ADDRESS", "device", "show", interface)
    fields = dict(line.split(":", 1) for line in details.splitlines() if ":" in line)
    if fields.get("GENERAL.STATE", "").split(" ", 1)[0] != "100":
      return None
    local_ip = None
    for key, value in fields.items():
      if key.startswith("IP4.ADDRESS") and value:
        address = ipaddress.IPv4Interface(value).ip
        if not (address.is_loopback or address.is_link_local or address.is_unspecified):
          local_ip = str(address)
          break
    if local_ip is None:
      return None
    if fields.get("GENERAL.TYPE") != "wifi":
      return None, local_ip
  except (OSError, subprocess.SubprocessError, ValueError):
    LOG.debug("Unable to read network status for %s", interface, exc_info=True)
    return None

  try:
    access_points = _run_nmcli("--fields", "IN-USE,SSID", "device", "wifi", "list", "ifname", interface, "--rescan", "no")
    for line in access_points.splitlines():
      if line.startswith("*:"):
        return line[2:] or None, local_ip
  except (OSError, subprocess.SubprocessError):
    LOG.debug("Unable to read the SSID for %s", interface, exc_info=True)
  return None, local_ip


def get_sdl_video_drivers(pygame_module):
  """Inspect pygame's linked SDL on Linux without initializing a display."""
  try:
    # Loading a separate system SDL could report different build capabilities
    # from the library actually used by a pygame wheel.
    sdl = ctypes.CDLL(pygame_module.base.__file__)
    sdl.SDL_GetNumVideoDrivers.argtypes = []
    sdl.SDL_GetNumVideoDrivers.restype = ctypes.c_int
    sdl.SDL_GetVideoDriver.argtypes = [ctypes.c_int]
    sdl.SDL_GetVideoDriver.restype = ctypes.c_char_p
    return [sdl.SDL_GetVideoDriver(i).decode() for i in range(sdl.SDL_GetNumVideoDrivers())]
  except (AttributeError, OSError):
    LOG.debug("Unable to inspect pygame's linked SDL", exc_info=True)
    return None


class HdmiDisplay:
  """Fullscreen SDL display for the Orange Pi HDMI panel.

  SDL also owns the event queue, so USB touch controllers exposed as SDL finger
  events remain usable without coupling touch behavior to the frame protocol.
  """

  def __init__(self, width=STARTUP.width, height=STARTUP.height, display_index=0, fullscreen=True,
               show_cursor=False, touch_handler=None, pygame_module=None,
               rotation=STARTUP.rotation, touch_rotation=None, log_touch=False, network_interface="wlan0",
               brightness=BRIGHTNESS.default, renderer_mode="auto", c4_host=None):
    self.size = (max(1, int(width)), max(1, int(height)))
    self.rotation = int(rotation)
    self._touch_rotation_override = touch_rotation
    # Touch coordinates are reported in panel orientation unless overridden for
    # a controller/desktop that has already rotated its input to landscape.
    self.touch_rotation = (-self.rotation) % 360 if touch_rotation is None else int(touch_rotation)
    if self.rotation not in PROFILE.rotations or self.touch_rotation not in PROFILE.rotations:
      raise ValueError("Display and touch rotations must be 0, 90, 180, or 270 degrees")
    self.log_touch = bool(log_touch)
    self.display_index = max(0, int(display_index))
    self.fullscreen = bool(fullscreen)
    self.show_cursor = bool(show_cursor)
    self.touch_handler = touch_handler
    self._pygame = pygame_module
    if renderer_mode not in ("auto", "surface"):
      raise ValueError("HDMI renderer mode must be auto or surface")
    self.renderer_mode = renderer_mode
    self.brightness = brightness
    self.controls = None
    self._presenter = None
    self.screen = None
    self._output_closed = False
    self.connected = False
    self.close_requested = False
    self.last_touch = None
    self.last_frame_timings = {}
    self.last_frame_presented = False
    self._latest_frame = None
    self._latest_layers = None
    self._park_frame_presented = False
    self._overlay_cache = None
    self._waiting_requested = False
    self._waiting_allows_pairing = True
    self._controls_revision = None
    self._menu_surface = None
    self._menu_rotated = None
    self._waiting_frame = None
    self._showing_waiting = False
    self.network_interface = network_interface
    self._network_status = None
    self._waiting_status_key = None
    self._waiting_c4_ip = "검색 중" if c4_host is None else f"{ipaddress.IPv4Address(c4_host)} (설정)"
    self._network_executor = None
    self._network_future = None
    self._network_next_check = 0.0
    self._frame_times = deque(maxlen=128)
    self._c4_host = None
    self._panel_worker = TouchWorker()
    self._panel_executor = None
    self._panel_future = None
    self._panel_next_check = 0.0
    self._pairing_next_check = 0.0
    self._last_panel_job = None

  def set_c4_peer(self, host):
    if host is not None:
      self._c4_host = str(ipaddress.IPv4Address(host))
      self._waiting_c4_ip = self._c4_host
    elif self._c4_host is not None:
      self._waiting_c4_ip = f"{self._c4_host} (마지막 연결)"
    if self.controls is not None:
      self.controls.set_actions_available(host is not None)

  def set_park_touch(self, frame_size=None, rotate_180=False):
    if self.controls is not None:
      self.controls.set_park_touch(frame_size, rotate_180)

  def set_park_available(self, available):
    if self.controls is not None:
      self.controls.set_park_available(available)

  def set_park_presented(self, parked):
    self._park_frame_presented = parked

  @property
  def park_visible(self):
    return self.controls is not None and self.controls.park_visible

  def park_upload_status(self):
    return (False, None, None, None) if self.controls is None else self.controls.park_upload_status()

  @property
  def park_pairing_status(self):
    return self.controls.park_pairing_status if self.controls is not None else ""

  def _display_fps(self, now):
    while self._frame_times and self._frame_times[0] < now - REFRESH.fps_window_s:
      self._frame_times.popleft()
    if len(self._frame_times) < 2 or now - self._frame_times[-1] >= 0.5:
      return 0.0
    return (len(self._frame_times) - 1) / max(self._frame_times[-1] - self._frame_times[0], 0.001)

  def _refresh_panel(self):
    controls = self.controls
    if controls is None:
      return
    now = time.monotonic()
    if self._panel_future is not None and self._panel_future.done():
      try:
        stats, job = self._panel_future.result()
        controls.set_status({**stats, "fps": self._display_fps(now)})
        # A touch may have queued a new action while this older GET was in
        # flight. Its idle/completed reply must not unlock the new action.
        if controls.pending_action is None:
          controls.set_action_status(job)
          identity = (job.get("action"), job.get("state")) if job is not None else None
          if job is not None and identity != self._last_panel_job:
            LOG.info("[CLUSTER_TOUCH_ACTION] action=%s state=%s reason=%s", job.get("action"), job.get("state"), job.get("reason", ""))
            self._last_panel_job = identity
      except Exception:
        LOG.warning("Touch panel status refresh failed", exc_info=True)
        if controls.pending_action is None:
          controls.set_action_status({"action": controls.action_status.get("action"), "state": "failed", "reason": "connection"})
      self._panel_future = None
    if (self._panel_future is None and (controls.menu_visible or controls.action_busy)
        and (now >= self._panel_next_check or controls.pending_action is not None)):
      if self._panel_executor is None:
        self._panel_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cluster-panel")
      self._panel_future = self._panel_executor.submit(self._panel_worker.exchange, self._c4_host, controls.take_action(),
                                                       park_allowed=controls.park_touch_active, check_updates=controls.menu_visible)
      self._panel_next_check = now + REFRESH.panel_s

  @property
  def screen_off(self):
    """Read touch state without calling SDL, including from signaling feedback."""
    return self.controls is not None and self.controls.screen_off

  @property
  def can_present_layers(self):
    return self._presenter is not None and self._presenter.can_present_layers

  @property
  def can_present_yuv(self):
    return self._presenter is not None and self._presenter.can_present_yuv

  @property
  def compositor_backend(self):
    return "pi_gpu_camera" if self._latest_layers is not None else "cpu_scene"

  def apply_profile(self, profile_name):
    """Apply a C4 monitor selection on SDL's owner thread, preserving controls."""
    if not isinstance(profile_name, str) or profile_name not in PROFILE.sizes:
      raise ValueError("Unsupported HDMI display profile")
    profile = PROFILE.sizes[profile_name]
    size = profile["output_width"], profile["output_height"]
    rotation = profile["rotation"]
    touch_rotation = (-rotation) % 360 if self._touch_rotation_override is None else int(self._touch_rotation_override)
    if (self.size, self.rotation, self.touch_rotation) == (size, rotation, touch_rotation) and self.connected:
      return True
    # Rebuild only the native window. Keep brightness, screen-off state, queued
    # actions and background status work attached to the same controls object.
    self._close_output()
    self.size, self.rotation, self.touch_rotation = size, rotation, touch_rotation
    LOG.info("[CLUSTER_HDMI_PROFILE] profile=%s | output=%dx%d | rotation=%d | touch_rotation=%d",
             profile_name, *size, rotation, touch_rotation)
    return self.open()

  def open(self):
    if self.connected:
      return True
    try:
      if self._pygame is None:
        import pygame
        self._pygame = pygame
      pygame = self._pygame
      pygame.display.init()
      if pygame.display.get_driver().lower() == "kmsdrm":
        # KMSDRM uses EGL even for a normal, CPU-blitted pygame Surface. Request
        # GLES explicitly before window creation; embedded drivers may not have
        # a desktop OpenGL window config. The SDL texture renderer must agree.
        os.environ.setdefault("SDL_RENDER_DRIVER", "opengles2")
        for attribute, value in (
          (pygame.GL_CONTEXT_PROFILE_MASK, pygame.GL_CONTEXT_PROFILE_ES),
          (pygame.GL_CONTEXT_MAJOR_VERSION, 2),
          (pygame.GL_CONTEXT_MINOR_VERSION, 0),
          (pygame.GL_DEPTH_SIZE, 0),
          (pygame.GL_STENCIL_SIZE, 0),
        ):
          pygame.display.gl_set_attribute(attribute, value)
        LOG.info("KMSDRM: requesting OpenGL ES 2, SDL_RENDER_DRIVER=%s", os.environ["SDL_RENDER_DRIVER"])
      if self.renderer_mode == "auto":
        try:
          if not hasattr(pygame, "Surface") or not hasattr(pygame, "Rect"):
            raise RuntimeError("SDL texture presentation requires a complete pygame module")
          self._presenter = TexturePresenter(pygame, size=self.size, display_index=self.display_index,
                                             fullscreen=self.fullscreen, rotation=self.rotation)
          self.screen = self._presenter
          LOG.info("[CLUSTER_HDMI_RENDERER] texture: GPU rotation, scaling and brightness")
        except Exception as e:
          LOG.warning("[CLUSTER_HDMI_RENDERER] accelerated texture unavailable; falling back to Surface: %s", e)
      if self._presenter is None:
        self._open_surface()
      pygame.mouse.set_visible(self.show_cursor)
      logical_size = self.screen.get_size()[::-1] if self.rotation in (90, 270) else self.screen.get_size()
      if self.controls is None:
        self.controls = DisplayControls(pygame, logical_size, brightness=self.brightness)
      else:
        self.controls.set_size(logical_size)
      self._controls_revision = self.controls.revision
      self.close_requested = False
      self.connected = True
      self._output_closed = False
      LOG.info("Orange Pi HDMI display ready at %dx%d, frame rotation=%d clockwise, touch correction=%d clockwise",
               *self.screen.get_size(), self.rotation, self.touch_rotation)
      return True
    except Exception as e:
      LOG.exception("Failed to initialize HDMI display: pygame module=%s, SDL_VIDEODRIVER=%s",
                    getattr(self._pygame, "__file__", "unknown"), os.environ.get("SDL_VIDEODRIVER", "auto"))
      if "kmsdrm not available" in str(e).lower():
        drivers = get_sdl_video_drivers(self._pygame)
        if drivers is None:
          LOG.info("Unable to enumerate this pygame's SDL video drivers.")
        else:
          LOG.info("Compiled SDL video drivers: %s", drivers)
          if any(driver.lower() == "kmsdrm" for driver in drivers):
            LOG.info("KMSDRM is compiled in; inspect DRM cards, connected outputs, libraries, and DRM master ownership.")
          else:
            LOG.info("This SDL build has no KMSDRM backend.")
        LOG.info("See README.md: collect the KMSDRM diagnostics before reinstalling packages.")
      elif "gbm" in str(e).lower() or "egl" in str(e).lower():
        LOG.info("GBM/EGL window creation failed after SDL video initialization.")
        LOG.info("Run sudo bash scripts/diagnose.sh --egl to collect GBM/EGL details; see README.md for the X11 fallback.")
      self.close()
      return False

  def open_current_mode(self):
    """Use the active OS mode for startup if the old panel's mode is rejected.

    A successful C4 handshake still applies the manually selected profile.
    This fallback only keeps discovery and the local waiting screen available
    while replacing a panel with a different HDMI mode.
    """
    try:
      if self._pygame is None:
        return False
      self._pygame.display.init()
      sizes = self._pygame.display.get_desktop_sizes()
      width, height = sizes[self.display_index]
      if width <= 0 or height <= 0:
        raise ValueError("Invalid active HDMI output dimensions")
      self.size = int(width), int(height)
      self.rotation = 90 if height > width else 0
      self.touch_rotation = (-self.rotation) % 360 if self._touch_rotation_override is None else int(self._touch_rotation_override)
      LOG.warning("[CLUSTER_HDMI_STARTUP_FALLBACK] output=%dx%d | rotation=%d | waiting_for=dashboard_profile",
                  *self.size, self.rotation)
      return self.open()
    except (AttributeError, IndexError, TypeError, ValueError, RuntimeError):
      LOG.exception("Unable to use the active HDMI output mode")
      self.close()
      return False

  def _open_surface(self):
    pygame = self._pygame
    flags = pygame.DOUBLEBUF | (pygame.FULLSCREEN if self.fullscreen else 0)
    try:
      self.screen = pygame.display.set_mode(self.size, flags, display=self.display_index, vsync=1)
    except TypeError:
      # Compatibility with older distro pygame builds.
      self.screen = pygame.display.set_mode(self.size, flags)
    pygame.display.set_caption("C4 Cluster")
    self.screen.fill((0, 0, 0))
    pygame.display.flip()
    LOG.info("[CLUSTER_HDMI_RENDERER] surface: CPU rotation and brightness")

  def _fallback_to_surface(self, error):
    # Called only from SDL's owner thread. Once switched, no GPU operation is
    # retried on this display connection, including waiting and touch redraws.
    presenter = self._presenter
    self._presenter = None
    self.screen = None
    self._overlay_cache = None
    reason = str(error)
    # A failed update's traceback can retain the Texture wrapper. Release
    # those frames before destroying the renderer and its native window.
    error.__traceback__ = None
    presenter.close()
    LOG.warning("[CLUSTER_HDMI_RENDERER] surface: texture presentation failed; switching to CPU renderer: %s", reason)
    self._open_surface()
    logical_size = self.screen.get_size()[::-1] if self.rotation in (90, 270) else self.screen.get_size()
    self.controls.set_size(logical_size)
    self._controls_revision = None
    self._menu_surface = self._menu_rotated = None

  def pump_events(self, redraw=True):
    pygame = self._pygame
    if pygame is None:
      return False
    if self._output_closed:
      return not self.close_requested
    if self.controls is not None and not self._pairing_view_available():
      self.controls.set_pairing_prompt(None)
    for event in pygame.event.get():
      if event.type == pygame.QUIT or (
        event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE
      ):
        self.close_requested = True
        self.connected = False
        return False
      if event.type in (pygame.FINGERDOWN, pygame.FINGERMOTION, pygame.FINGERUP):
        self._handle_touch(event.type, event.finger_id, event.x, event.y)
      elif event.type in (getattr(pygame, "MOUSEBUTTONDOWN", None), getattr(pygame, "MOUSEBUTTONUP", None),
                          getattr(pygame, "MOUSEMOTION", None)):
        # SDL emits mouse events for finger touches as well. Handling both
        # would turn a single wake gesture into an accidental menu activation.
        if getattr(event, "touch", False) or self.screen is None:
          continue
        mouse_motion = event.type == getattr(pygame, "MOUSEMOTION", None)
        if mouse_motion and not (getattr(event, "buttons", ()) or (0,))[0]:
          continue
        if not mouse_motion and getattr(event, "button", 0) != 1:
          continue
        event_type = (pygame.FINGERMOTION if mouse_motion else pygame.FINGERDOWN
                      if event.type == pygame.MOUSEBUTTONDOWN else pygame.FINGERUP)
        width, height = self.screen.get_size()
        self._handle_touch(event_type, -1, event.pos[0] / width, event.pos[1] / height)
    if self.controls is not None:
      self.controls.update()
      self._refresh_panel()
      self._refresh_pairing_prompt()
    if redraw and self.screen is not None:
      if self._waiting_requested:
        self.show_waiting(allow_pairing=self._waiting_allows_pairing)
      elif self.controls is not None and self._controls_revision != self.controls.revision:
        self._redraw_local()
    return True

  def _pairing_view_available(self):
    return (self._waiting_requested and self._waiting_allows_pairing) or (self._park_frame_presented and self.park_visible)

  def _refresh_pairing_prompt(self):
    if self._pairing_view_available() and not self.controls.screen_off:
      now = time.monotonic()
      if now >= self._pairing_next_check:
        self.controls.set_pairing_prompt(read_pairing_prompt())
        if self.park_visible:
          self.controls.refresh_pairing_window()
        self._pairing_next_check = now + 0.25

  def _handle_touch(self, event_type, finger_id, raw_x, raw_y):
    x, y = raw_x, raw_y
    if self.touch_rotation == 90:
      x, y = 1 - y, x
    elif self.touch_rotation == 180:
      x, y = 1 - x, 1 - y
    elif self.touch_rotation == 270:
      x, y = y, 1 - x
    self.last_touch = {
      "type": event_type,
      "finger_id": finger_id,
      "x": x,
      "y": y,
    }
    if self.log_touch:
      LOG.info("Touch type=%s finger=%s raw=(%.4f, %.4f) cluster=(%.4f, %.4f)",
               event_type, finger_id, raw_x, raw_y, x, y)
    if self.controls is not None:
      # Gear can leave P before the next live frame replaces the Park view.
      view_available = (not self._waiting_requested and (self._latest_frame is not None or self._latest_layers is not None)
                        and (self.park_visible or not self._park_frame_presented))
      if self.controls.pairing_prompt is not None:
        view_available = self._pairing_view_available()
      self.controls.handle_touch(self.last_touch, view_available=view_available)
    if self.touch_handler is not None:
      self.touch_handler(self.last_touch)

  def _redraw_local(self):
    self.last_frame_presented = False
    if self.controls.screen_off:
      self._latest_frame = None
      self._latest_layers = None
      self._draw_black()
    elif self._latest_frame is not None or self._latest_layers is not None:
      if self._presenter is not None:
        try:
          self._presenter.redraw(self.controls)
          self._controls_revision = self.controls.revision
        except YuvPresentationError as error:
          LOG.warning("[CLUSTER_HDMI_CAMERA_UPLOAD] native YUV redraw unavailable: %s", error)
          self._presenter.disable_yuv()
          self._present_retained_frame()
        except Exception as e:
          self._fallback_to_surface(e)
          self._present_retained_frame()
      else:
        self._present_retained_frame()
    else:
      self.show_waiting(allow_pairing=self._waiting_allows_pairing)

  def _draw_black(self):
    self._overlay_cache = None
    if self._presenter is not None:
      try:
        self._presenter.clear()
      except Exception as e:
        self._fallback_to_surface(e)
    if self._presenter is None:
      self.screen.fill((0, 0, 0))
      self._pygame.display.flip()
    self._controls_revision = self.controls.revision

  def send_rgb(self, image):
    """Present the locally composed H.264 camera and HUD image."""
    self.last_frame_presented = False
    self._overlay_cache = None
    if self.close_requested:
      return False
    if not self.connected and not self.open():
      return False
    self._waiting_requested = False
    if not self.pump_events(redraw=False):
      return False
    if self.controls.screen_off:
      self._latest_frame = None
      self._latest_layers = None
      if self._controls_revision != self.controls.revision:
        self._draw_black()
      self.last_frame_timings = dict.fromkeys(("decode", "rotate", "scale", "blit", "flip"), 0.0)
      return True
    try:
      started = time.monotonic()
      if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGB")
      # PIL exports owned immutable bytes. The Surface retains that buffer;
      # frombuffer avoids frombytes' second full-frame allocation and copy.
      # Subsequent PIL/decoder updates cannot mutate this retained snapshot.
      frame = self._pygame.image.frombuffer(image.tobytes(), image.size, image.mode)
      converted_at = time.monotonic()
      if self._presenter is None:
        frame = frame.convert()
      self.last_frame_timings = self._present_frame(frame)
      self.last_frame_timings["rgb_surface"] = converted_at - started
      self.last_frame_timings["decode"] = 0.0
      self._latest_frame = frame
      self._latest_layers = None
      self.last_frame_presented = True
      self._frame_times.append(time.monotonic())
      return True
    except Exception as error:
      LOG.warning("Failed to display H.264 RGB frame: %s", error)
      return False

  def send_layers(self, layers):
    """GPU camera crop/scale and alpha composition on SDL's owning thread."""
    self.last_frame_presented = False
    if self.close_requested:
      return False
    if not self.connected and not self.open():
      return False
    self._waiting_requested = False
    if not self.pump_events(redraw=False):
      return False
    if self.controls.screen_off:
      self._latest_frame = self._latest_layers = None
      self._overlay_cache = None
      if self._controls_revision != self.controls.revision:
        self._draw_black()
      self.last_frame_timings = dict.fromkeys(("decode", "rgb_surface", "convert", "upload", "draw", "flip"), 0.0)
      return True
    try:
      if (self._presenter is None or self._pygame is None or not self.can_present_layers
          or (isinstance(layers.camera, YuvCameraFrame) and not self.can_present_yuv)):
        return self.send_rgb(layers.to_image())
      started = time.monotonic()
      overlay_token = getattr(layers, "overlay_token", None)
      if overlay_token is not None and self._overlay_cache is not None and self._overlay_cache[0] is overlay_token:
        overlay = self._overlay_cache[1]
      else:
        pixels = getattr(layers, "overlay_pixels", None)
        overlay = self._pygame.image.frombuffer(pixels if pixels is not None else layers.overlay.tobytes(), layers.overlay.size, "RGBA")
        self._overlay_cache = (overlay_token, overlay) if overlay_token is not None else None
      camera = None
      path = None
      if isinstance(layers.camera, YuvCameraFrame):
        camera = layers.camera
      elif layers.camera is not None:
        height, width = layers.camera.shape[:2]
        camera_mode = "RGBA" if layers.camera.shape[2] == 4 else "RGB"
        camera = self._pygame.image.frombuffer(layers.camera, (width, height), camera_mode)
      if layers.path is not None:
        height, width = layers.path.shape[:2]
        path = self._pygame.image.frombuffer(layers.path, (width, height), "RGBA")
      converted_at = time.monotonic()
      timings = self._presenter.present_layers(overlay, camera, layers.camera_rect, layers.camera_uv,
                                               self.controls, rotate_180=layers.rotate_180, path_surface=path,
                                               camera_token=layers.camera, path_token=layers.path, overlay_token=overlay_token,
                                               camera_contrast=getattr(layers, "camera_contrast", 1.0),
                                               overlay_update=getattr(layers, "overlay_update", None))
      timings["rgb_surface"] = converted_at - started
      timings["decode"] = 0.0
      self.last_frame_timings = timings
      if self._latest_layers is None:
        LOG.info("[CLUSTER_H264_COMPOSITOR] camera=pi_gpu | composition=pi_gpu | path_hud_raster=pi_cpu | input=%s",
                 "iyuv" if timings.get("camera_yuv") else "rgba")
      self._latest_layers, self._latest_frame = layers, None
      self._showing_waiting = False
      self._controls_revision = self.controls.revision
      self.last_frame_presented = True
      self._frame_times.append(time.monotonic())
      return True
    except YuvPresentationError as error:
      LOG.warning("[CLUSTER_HDMI_CAMERA_UPLOAD] native YUV unavailable; retaining RGB camera layers: %s", error)
      self._presenter.disable_yuv()
      return self.send_rgb(layers.to_image())
    except Exception as error:
      # A missing geometry API or failed layered upload must not blank the
      # display or repeatedly reconnect WebRTC. Retain the existing full-frame
      # presenter and render this very frame in software before proceeding.
      LOG.warning("[CLUSTER_H264_COMPOSITOR] camera=pi_cpu | layered GPU unavailable: %s", error)
      if self._presenter is not None:
        self._presenter.disable_layers()
      return self.send_rgb(layers.to_image())

  def _present_retained_frame(self):
    if self._latest_layers is not None:
      image = self._latest_layers.to_image()
      self._latest_layers = None
      self._latest_frame = self._pygame.image.frombuffer(image.tobytes(), image.size, image.mode)
    return self._present_frame(self._latest_frame)

  def _present_frame(self, frame):
    # Invalidate the status cache before drawing, including a failed page flip.
    self._showing_waiting = False
    if self._presenter is not None:
      try:
        timings = self._presenter.present(frame, self.controls)
        self._controls_revision = self.controls.revision
        return timings
      except Exception as e:
        self._fallback_to_surface(e)
    started = time.monotonic()
    if self.rotation:
      # pygame's positive angles are counterclockwise; our option is clockwise.
      frame = self._pygame.transform.rotate(frame, -self.rotation)
    rotated_at = time.monotonic()
    if frame.get_size() != self.screen.get_size():
      frame = self._pygame.transform.smoothscale(frame, self.screen.get_size())
    scaled_at = time.monotonic()
    self.screen.blit(frame, (0, 0))
    self.controls.apply_dimming(self.screen)
    self._draw_surface_menu()
    blitted_at = time.monotonic()
    self._pygame.display.flip()
    self._controls_revision = self.controls.revision
    return {
      "rotate": rotated_at - started,
      "scale": scaled_at - rotated_at,
      "blit": blitted_at - scaled_at,
      "flip": time.monotonic() - blitted_at,
    }

  def _draw_surface_menu(self):
    menu = self.controls.render_menu()
    if menu is None:
      return
    surface, (x, y) = menu
    width, height = surface.get_size()
    physical_width, physical_height = self.screen.get_size()
    if self._menu_surface is not surface:
      self._menu_surface = surface
      self._menu_rotated = self._pygame.transform.rotate(surface, -self.rotation) if self.rotation else surface
    if self.rotation == 90:
      position = physical_width - y - height, x
    elif self.rotation == 180:
      position = physical_width - x - width, physical_height - y - height
    elif self.rotation == 270:
      position = y, physical_height - x - width
    else:
      position = x, y
    self.screen.blit(self._menu_rotated, position)

  def _make_waiting_frame(self):
    pygame = self._pygame
    pygame.font.init()
    font_path = cluster_font_path()
    width, height = self.screen.get_size()
    if self.rotation in (90, 270):
      width, height = height, width
    frame = pygame.Surface((width, height))
    frame.fill((0, 0, 0))
    scale = min(width / 1920, height / 480)
    network, local_ip = self._network_status or (None, None)
    title_font = pygame.font.Font(font_path, max(1, round(64 * scale)))
    info_font = pygame.font.Font(font_path, max(1, round(32 * scale)))
    title = title_font.render("COMMA 연결 대기 중", True, (240, 240, 240))
    subtitle = info_font.render("네트워크와 클러스터 옵션을 확인하세요", True, (150, 160, 170))
    panel = self.controls.render_network_panel(network, local_ip, self.network_interface, self._waiting_c4_ip)
    blocks = ((title.subsurface(title.get_bounding_rect()), 0), (subtitle.subsurface(subtitle.get_bounding_rect()), round(16 * scale)),
              (panel, round(26 * scale)))
    y = (height - sum(block.get_height() + gap for block, gap in blocks)) // 2
    for block, gap in blocks:
      y += gap
      frame.blit(block, ((width - block.get_width()) // 2, y))
      y += block.get_height()
    return frame

  def _refresh_network_status(self):
    # Run nmcli outside SDL's thread so a slow daemon cannot stall touch events
    # or delay the first live frame. Only the display thread updates the cache.
    if self._network_future is not None and self._network_future.done():
      self._network_status = self._network_future.result()
      self._network_future = None
    now = time.monotonic()
    if self._network_future is None and now >= self._network_next_check:
      if self._network_executor is None:
        self._network_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cluster-network")
      self._network_future = self._network_executor.submit(get_network_status, self.network_interface)
      self._network_next_check = now + REFRESH.network_s

  def show_waiting(self, *, allow_pairing=True):
    """Replace an unavailable C4 image with a local, correctly rotated status."""
    self._overlay_cache = None
    if self.screen is None or self.close_requested:
      return False
    self.last_frame_presented = False
    if not self._waiting_requested:
      self.controls.on_waiting()
    self._waiting_requested = True
    self._waiting_allows_pairing = allow_pairing
    if not allow_pairing:
      self.controls.set_pairing_prompt(None)
    self._latest_frame = None
    self._latest_layers = None
    self._park_frame_presented = False
    if self.controls.screen_off:
      if self._controls_revision != self.controls.revision:
        self._draw_black()
      return True
    self._refresh_network_status()
    self._refresh_pairing_prompt()
    status_key = (self._network_status, self._waiting_c4_ip)
    if self._waiting_frame is None or self._waiting_status_key != status_key:
      self._waiting_frame = self._make_waiting_frame()
      self._waiting_status_key = status_key
      self._showing_waiting = False
    if not self._showing_waiting or self._controls_revision != self.controls.revision:
      self._present_frame(self._waiting_frame)
      self._showing_waiting = True
    return True

  def clear(self):
    """Remove the last driving frame when the connection becomes unavailable."""
    self._overlay_cache = None
    if self.screen is not None:
      if self._presenter is not None:
        self._presenter.clear()
      else:
        self.screen.fill((0, 0, 0))
        self._pygame.display.flip()
      self._showing_waiting = False
    self._latest_frame = None
    self._latest_layers = None
    self._park_frame_presented = False
    self._waiting_requested = False
    self.last_frame_presented = False

  def _close_output(self):
    self.connected = False
    self._output_closed = True
    screen = self.screen
    self.screen = None
    self._waiting_frame = None
    self._showing_waiting = False
    self._latest_frame = None
    self._latest_layers = None
    self._overlay_cache = None
    self._waiting_requested = False
    self._menu_surface = self._menu_rotated = None
    self.last_frame_presented = False
    self._frame_times.clear()
    if self._pygame is None:
      return
    presenter, self._presenter = self._presenter, None
    try:
      if presenter is not None:
        presenter.close()
      elif screen is not None:
        screen.fill((0, 0, 0))
        self._pygame.display.flip()
    except Exception:
      LOG.debug("Unable to clear the previous HDMI output", exc_info=True)
    finally:
      try:
        self._pygame.display.quit()
      except Exception:
        LOG.debug("Unable to close the previous HDMI output", exc_info=True)

  def close(self):
    self._close_output()
    self._network_status = None
    self._waiting_status_key = None
    self._network_future = None
    self._network_next_check = 0.0
    self._panel_future = None
    self._panel_next_check = 0.0
    if self._panel_executor is not None:
      self._panel_executor.shutdown(wait=False, cancel_futures=True)
      self._panel_executor = None
    if self._network_executor is not None:
      self._network_executor.shutdown(wait=False, cancel_futures=True)
      self._network_executor = None

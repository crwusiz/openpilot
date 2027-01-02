"""WebRTC video receiver; SDL remains on the caller's thread."""

# ruff: noqa: UP041 -- asyncio.wait_for uses a distinct TimeoutError on Python 3.10.
import asyncio
from collections import deque
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import math
from pathlib import Path
import socket
import sys
import threading
import time
from time import thread_time
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.control_socket import POLL, watch_wifi_address
elif __package__:
  from .control_socket import POLL, watch_wifi_address
else:
  from control_socket import POLL, watch_wifi_address

if TYPE_CHECKING or __package__:
  from .camera_frame import YuvCameraFrame
  from .h264_jitter import h264_offer_codecs, install_h264_jitter_recovery
  from .hdmi_profiles import PROFILE
  from .h264_protocol import (
    CONTROL, DICTIONARY_ENCODINGS, FEEDBACK, KIND, SCENE, VIDEO, SceneDictionary, decode_payload, decode_state_payload, pack_control,
    park_state_deadline, unpack_control_header,
  )
  from .receiver_resources import RESOURCE_SAMPLE_WORKER, ReceiverResourceSampler, ReceiverUDPSampler, format_receiver_resources
  from .rtp_arrival import GapProbe, MediaEventLoop
  from .touch_status import PiStatus
else:
  from camera_frame import YuvCameraFrame
  from h264_jitter import h264_offer_codecs, install_h264_jitter_recovery
  from hdmi_profiles import PROFILE
  from h264_protocol import (
    CONTROL, DICTIONARY_ENCODINGS, FEEDBACK, KIND, SCENE, VIDEO, SceneDictionary, decode_payload, decode_state_payload, pack_control,
    park_state_deadline, unpack_control_header,
  )
  from receiver_resources import RESOURCE_SAMPLE_WORKER, ReceiverResourceSampler, ReceiverUDPSampler, format_receiver_resources
  from rtp_arrival import GapProbe, MediaEventLoop
  from touch_status import PiStatus


LOG = logging.getLogger("cluster_receiver")


def _boot_seconds():
  # The wall clock can jump after Wi-Fi connects. Linux boot time also
  # includes suspension. Omit the sample when this clock isn't available.
  try:
    return int(time.clock_gettime(time.CLOCK_BOOTTIME))
  except (AttributeError, OSError, ValueError):
    return None


@dataclass(frozen=True, slots=True)
class StreamConfig:
  loaded_at_s: int | None = _boot_seconds()
  negotiation_timeout_s: float = 15.0
  timeout_s: float = 8.0
  peer_close_timeout_s: float = 3.0
  thread_join_timeout_s: float = 4.0
  metadata_grace_video_age_s: float = 1.0
  feedback_interval_s: float = 1.0
  rtp_source_max_age_s: float = 10.0
  loop_heartbeat_s: float = 0.1
  udp_receive_buffer_bytes: int = 1024 * 1024


STREAM = StreamConfig()


@dataclass(frozen=True, slots=True)
class RecoveryConfig:
  interval_s: float = 0.5
  poll_interval_s: float = 0.1
  decode_delay_s: float = 0.35
  decode_grace_s: float = 0.025  # Half a 20 Hz period for a complete picture already sent to the decoder.
  control_stale_s: float = 2.0


RECOVERY = RecoveryConfig()


@dataclass(frozen=True, slots=True)
class PresentationConfig:
  update_wait_s: float = 0.02
  rgb_burst_interval_s: float = 0.025
  rgb_catchup_age_s: float = 0.030
  yuv_catchup_age_s: float = 0.040  # Less than one 20 Hz camera interval.
  yuv_early_limit_s: float = 0.012  # Short P pictures can follow a larger IDR early.
  yuv_gap_s: float = 0.085
  yuv_recovery_age_s: float = 0.090  # At most two camera intervals, including queued slots.
  yuv_recovery_window_s: float = 0.200
  yuv_cost_weight: float = 0.2
  video_stale_s: float = 0.5
  hud_refresh_s: float = 0.1
  park_hud_refresh_s: float = 0.25
  park_hold_s: float = 3.0
  gpu_burst_fps: int = 60
  gpu_camera_grace_s: float = 0.2


PRESENTATION = PresentationConfig()


@dataclass(frozen=True, slots=True)
class DiagnosticsConfig:
  camera_delay_window_s: float = 30.0
  camera_delay_history: int = 600  # 20 Hz for 30 seconds
  pending_times: int = 64
  decoder_warning_prefix: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "aiortc.codecs.h264": "H264Decoder() failed to decode",
    "aiortc.rtcrtpreceiver": "RTCRtpReceiver(video) failed to decode H264 frame:",
  }))
  slow_frame_s: float = 0.25
  slow_frame_log_interval_s: float = 5.0
  stages: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({
    "scene": ("camera_copy", "camera_panel", "snapshot", "path", "path_cpu", "hud", "hud_cpu", "path_wait", "path_labels", "path_age"),
    "hdmi": ("rgb_surface", "convert", "upload", "draw", "flip"),
  }))
  path_counters: tuple[str, ...] = (
    ("path_expected", "path_ready", "path_visible", "path_pending", "path_expired", "path_incompatible", "path_invalid", "path_reset")
  )
  hud_counters: tuple[str, ...] = ("hud_prepare_jobs", "hud_prepared", "hud_reused")


DIAGNOSTICS = DiagnosticsConfig()


def _log_slow_frame(last_logged, started, rendered, displayed, owner_cpu, scene_timings, display_timings, video_at):
  if displayed - started < DIAGNOSTICS.slow_frame_s or (last_logged is not None and displayed - last_logged < DIAGNOSTICS.slow_frame_log_interval_s):
    return last_logged
  stages = []
  for prefix, timings in (("scene", scene_timings), ("hdmi", display_timings)):
    if not isinstance(timings, dict):
      continue
    for name in DIAGNOSTICS.stages[prefix]:
      value = timings.get(name)
      if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 60:
        stages.append(f"{prefix}_{name}_ms={value * 1000:.1f}")
  LOG.warning("[CLUSTER_H264_SLOW_FRAME] render_ms=%.1f | display_ms=%.1f | owner_cpu_ms=%.1f | decoded_video_age_ms=%s%s",
              max(0.0, rendered - started) * 1000, max(0.0, displayed - rendered) * 1000, max(0.0, owner_cpu) * 1000,
              "none" if video_at is None else f"{max(0.0, displayed - video_at) * 1000:.1f}",
              " | " + " | ".join(stages) if stages else "")
  return displayed


def _loop_metrics(stats):
  samples = int(stats["loop_samples"])
  return {"loop_samples": samples,
          "loop_lag_max_ms": stats["loop_lag"] * 1000 if samples else None,
          "loop_wall_ms": stats["loop_wall"] * 1000 if samples else None,
          "loop_cpu_ms": stats["loop_cpu"] * 1000 if samples else None}


def _arrival_metrics(stats):
  return {"decoded_gap_max_ms": stats["decoded_gap"] * 1000 if stats["decoded_intervals"] else None,
          "rgb_gap_max_ms": stats["rgb_gap"] * 1000 if stats["rgb_intervals"] else None,
          "rgb_burst_frames": int(stats["rgb_burst_frames"]), "rgb_intervals": int(stats["rgb_intervals"]),
          "rgb_catchup_dequeued": int(stats["rgb_catchup_dequeued"]),
          "yuv_recovery_dequeued": int(stats["yuv_recovery_dequeued"]),
          "yuv_stale_skipped": int(stats["yuv_stale_skipped"])}


def _camera_interval_metrics(stats):
  return {"camera_intervals": int(stats["camera_intervals"]), "camera_interval_sum_ms": stats["camera_interval_sum"] * 1000,
          "camera_gaps_100ms": int(stats["camera_gaps_100ms"]), "camera_gaps_250ms": int(stats["camera_gaps_250ms"])}


def _rgb_worker_metrics(stats):
  count = stats["rgb_worker_count"]
  if not count:
    return {}
  return {"rgb_dispatch_wait_avg_ms": stats["rgb_dispatch_wait"] * 1000 / count,
          "rgb_worker_avg_ms": stats["rgb_worker"] * 1000 / count,
          "rgb_resume_wait_avg_ms": stats["rgb_resume_wait"] * 1000 / count}


def _make_rgb_converter():
  try:
    import av
    from av import VideoFrame
    from av.video.reformatter import VideoReformatter
  except ImportError:
    LOG.info("[CLUSTER_H264_RGB_BACKEND] backend=frame_to_ndarray")
    return lambda frame: frame.to_ndarray(format="rgb24")

  # One conversion runs at a time on this track. Keep the scaling context
  # across frames so PyAV can reuse it when the format and dimensions match.
  reformatter = VideoReformatter()
  version = getattr(av, "__version__", None)
  LOG.info("[CLUSTER_H264_RGB_BACKEND] backend=cached_reformatter | pyav=%r", version[:32] if isinstance(version, str) else "unknown")

  def convert(frame):
    if isinstance(frame, VideoFrame):
      return reformatter.reformat(frame, format="rgb24").to_ndarray()
    return frame.to_ndarray(format="rgb24")

  return convert


class H264ConfigurationError(RuntimeError):
  retry_delay_s = 5.0


async def _wait_for_io(awaitable, timeout_s, stage):
  if hasattr(asyncio, "timeout"):
    deadline = asyncio.timeout(timeout_s)
    try:
      async with deadline:
        return await awaitable
    except TimeoutError as error:
      if not deadline.expired():
        raise
      raise TimeoutError(f"{stage} timed out after {timeout_s:g} seconds") from error

  # Python 3.10 wait_for can swallow close()'s cancellation when I/O finishes
  # in the same event-loop turn. Wait on the task without forwarding cancellation.
  task = asyncio.ensure_future(awaitable)
  try:
    done, _ = await asyncio.wait((task,), timeout=timeout_s)
    if not done:
      raise TimeoutError(f"{stage} timed out after {timeout_s:g} seconds")
  except (asyncio.CancelledError, TimeoutError):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise
  return task.result()


def configure_udp_receive_buffer(transport, *, phase="endpoint"):
  """Give reference-picture bursts room, within the kernel's existing limit.

  This uses the public asyncio transport socket, not aiortc/ICE internals.
  Only the receiver's dedicated loop calls it; TCP and system settings stay
  untouched. Linux reports twice the requested SO_RCVBUF for bookkeeping.
  """
  sock = transport.get_extra_info("socket")
  if sock is None:
    return
  try:
    before = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    requested = STREAM.udp_receive_buffer_bytes
    kernel_max = None
    linux = sys.platform.startswith("linux")
    if linux:
      try:
        kernel_max = int(Path("/proc/sys/net/core/rmem_max").read_text(encoding="ascii").strip())
        if kernel_max <= 0:
          raise ValueError("Invalid UDP buffer limit")
      except (OSError, ValueError, UnicodeError):
        # Without the cap we cannot know whether setsockopt would shrink an
        # unusually large inherited default. Keep that socket unchanged.
        LOG.info("[CLUSTER_H264_UDP_BUFFER] before=%d | actual=%d | action=keep_default | reason=limit_unavailable | phase=%s",
                 before, before, phase)
        return
      requested = min(requested, kernel_max)
    if before < requested * (2 if linux else 1):
      sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, requested)
    actual = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    LOG.info("[CLUSTER_H264_UDP_BUFFER] before=%d | requested=%d | actual=%d | kernel_max=%s | target=%d | phase=%s",
             before, requested, actual, kernel_max if kernel_max is not None else "n/a", STREAM.udp_receive_buffer_bytes, phase)
  except OSError as error:
    # Buffer tuning must not turn a working ICE socket into a failed session.
    LOG.warning("[CLUSTER_H264_UDP_BUFFER] action=keep_socket | error=%s | phase=%s", error, phase)


class _ReceiverEventLoop(MediaEventLoop):
  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    self.udp_sampler = ReceiverUDPSampler()

  async def create_datagram_endpoint(self, *args, **kwargs):
    transport, protocol = await super().create_datagram_endpoint(*args, **kwargs)
    configure_udp_receive_buffer(transport)
    self.udp_sampler.register(transport)
    return transport, protocol

  def configure_udp_receive_buffers(self):
    # aioice sets its own SO_RCVBUF after create_datagram_endpoint returns.
    # Reapply after public ICE gathering has completed, before sending the
    # offer, rather than relying on callback ordering or its private sockets.
    for transport in self.udp_sampler.active_transports():
      configure_udp_receive_buffer(transport, phase="ice_ready")


def _receiver_event_loop():
  # On Linux this is the same selector implementation as the default loop.
  # Keep customization local to the WebRTC worker, without a global policy.
  loop = _ReceiverEventLoop()
  asyncio.set_event_loop(loop)
  return loop


class _DecoderErrorHandler(logging.Handler):
  """Observe public aiortc decoder warnings for this receiver's lifetime."""

  def __init__(self, receiver):
    super().__init__(level=logging.WARNING)
    self.receiver = receiver

  def emit(self, record):
    prefix = DIAGNOSTICS.decoder_warning_prefix.get(record.name)
    if prefix is None or not record.getMessage().startswith(prefix):
      return
    with self.receiver.condition:
      self.receiver.decoder_errors += 1
    # Decoder warnings originate on aiortc's decode worker. Wake the
    # signaling loop without waiting for the next one-second FPS report.
    self.receiver._wake_recovery()


def validate_hello(hello):
  if hello.get("codec") != "h264" or hello.get("transport") != "webrtc":
    raise ValueError("Unsupported cluster video transport")
  if hello.get("camera") not in ("road", "wideRoad", "driver"):
    raise ValueError("Unsupported cluster video camera")
  for name, maximum in (("width", VIDEO.max_output_width), ("height", VIDEO.max_output_height), ("fps", VIDEO.max_fps)):
    value = hello.get(name)
    if type(value) is not int or not 1 <= value <= maximum:
      raise ValueError(f"Invalid H.264 {name}")
  if hello["width"] * hello["height"] > VIDEO.max_pixels:
    raise ValueError("H.264 scene exceeds pixel budget")
  if "display_profile" in hello:
    profile_name = hello["display_profile"]
    if not isinstance(profile_name, str) or profile_name not in PROFILE.sizes:
      raise ValueError("Unsupported HDMI display profile")
    profile = PROFILE.sizes[profile_name]
    if (hello["width"], hello["height"]) != (profile["width"], profile["height"]):
      raise ValueError("HDMI display profile does not match scene dimensions")


class _CameraDelay:
  """Compare each presentation to the recent minimum on the same media clock."""

  def __init__(self):
    self.decoded: deque[tuple[float, float]] = deque(maxlen=DIAGNOSTICS.pending_times)
    self._minima: deque[tuple[float, float]] = deque(maxlen=DIAGNOSTICS.camera_delay_history)
    self._last_media_s = -math.inf

  def stale(self, received_at: float, now: float) -> bool:
    # Only skip an optional older picture with a known media timestamp.
    # Decoding a late burst does not make those camera exposures recent.
    if not self._minima or now - self._minima[0][0] > DIAGNOSTICS.camera_delay_window_s:
      return False
    for decoded_at, media_s in reversed(self.decoded):
      if decoded_at == received_at:
        return media_s > self._last_media_s and now - media_s - self._minima[0][1] >= PRESENTATION.video_stale_s
      if decoded_at < received_at:
        break
    return False

  def displayed(self, received_at: float, displayed_at: float, *, reset: bool) -> float | None:
    if reset:
      self._minima.clear()
    # Frames replaced before presentation must not enter the baseline.
    while self.decoded and self.decoded[0][0] < received_at:
      self.decoded.popleft()
    if not self.decoded or self.decoded[0][0] != received_at:
      return None
    _, media_s = self.decoded.popleft()
    if media_s <= self._last_media_s:
      self._minima.clear()
    self._last_media_s = media_s
    offset = displayed_at - media_s
    while self._minima and displayed_at - self._minima[0][0] > DIAGNOSTICS.camera_delay_window_s:
      self._minima.popleft()
    while self._minima and self._minima[-1][1] >= offset:
      self._minima.pop()
    self._minima.append((displayed_at, offset))
    return offset - self._minima[0][1]


class H264Receiver:
  """Receive decoded camera pictures and keep a bounded queue for the SDL owner."""

  def __init__(self, sock, hello):
    validate_hello(hello)
    self.sock, self.hello = sock, hello
    self.condition = threading.Condition()
    self.latest_rgb = None
    self._burst_frames = []
    self._yuv_recovery_until = -math.inf
    self._yuv_due_at = -math.inf
    self._presentation_cost = 0.0
    self._presentation_deviation = 0.0
    self.latest_state = None
    self.state_revision = 0
    self.received_frames = self.displayed_frames = self.dropped_frames = 0
    self.displayed_video_frames = 0
    self.metadata_displayed_frames = self.hidden_video_frames = 0
    self.decoded_frames = self.skipped_rgb = 0
    self.decoder_errors = 0
    self.last_video_at = self.last_state_at = None
    self._park_state_deadline = -math.inf
    self._last_nonpark_at = self._nonpark_deadline = -math.inf
    self._park_page_visible = False
    self._camera_view_hidden = False
    self.screen_off = False
    self.gpu_camera = False
    self.gpu_yuv = False
    self.state_compression = None
    self._state_dictionary = None
    self.error = None
    self.done = self.closing = False
    self.loop = self.stop_event = None
    self._main_task = None
    self._tearing_down = self._cancel_requested = False
    self._async_error = None
    self._send_lock = None
    self._rtp_receiver = None
    self._jitter_recovery = None
    self._recovery_event = None
    self._recovered_decoder_errors = 0
    self._last_recovery_at = None
    self._decode_grace_until = -math.inf
    self._idr_deferred = self._idr_avoided = 0
    self._sequence = 0
    self._stats = self._empty_stats()
    self._last_display_at = None
    self._last_camera_display_at = None
    self._camera_stall: tuple[float, float, float] | None = None
    self._camera_delay = _CameraDelay()
    self._last_decoded_at = self._last_rgb_published_at = None
    self._resources = ReceiverResourceSampler(gpu_reader=PiStatus().gpu_usage)
    self._resource_sample = None
    self._resource_worker = RESOURCE_SAMPLE_WORKER
    self._resource_error_logged = False
    self._reduced_feedback_logged = False
    self.thread = threading.Thread(target=self._run_thread, name="cluster-webrtc-receiver", daemon=True)

  def start(self):
    self.thread.start()

  @staticmethod
  def _empty_stats():
    keys = ["render_count", "render", "display", "queue_count", "queue", "convert_count", "convert", "gap", "camera_gap",
            "camera_intervals", "camera_interval_sum", "camera_gaps_100ms", "camera_gaps_250ms", "camera_stalls", "decode_to_display", "state_gap",
            "delay_samples", "delay_sum", "delay_max", "delay_250ms", "delay_500ms",
            "rgb_worker_count", "rgb_dispatch_wait", "rgb_worker", "rgb_resume_wait", "camera_yuv_frames", "camera_rgb_frames", "camera_view_hidden",
            "hdmi_upload_count", "hdmi_upload_bytes", "hdmi_camera_reused", "hdmi_path_reused", "hdmi_overlay_reused", "hdmi_overlay_partial",
            "loop_samples", "loop_lag", "loop_wall", "loop_cpu",
            "decoded_intervals", "decoded_gap", "rgb_intervals", "rgb_gap", "rgb_burst_frames", "rgb_catchup_dequeued",
            "yuv_recovery_dequeued", "yuv_stale_skipped", "pending_replaced"]
    keys.extend(("path_async_frames", *DIAGNOSTICS.path_counters, *DIAGNOSTICS.hud_counters))
    for prefix, names in DIAGNOSTICS.stages.items():
      for name in names:
        keys.extend((f"{prefix}_{name}", f"{prefix}_{name}_count"))
    return dict.fromkeys(keys, 0.0)

  def _run_thread(self):
    decoder_log = logging.getLogger("aiortc")
    decoder_handler = _DecoderErrorHandler(self)
    decoder_log.addHandler(decoder_handler)
    try:
      if hasattr(asyncio, "Runner"):
        with asyncio.Runner(loop_factory=_receiver_event_loop) as runner:
          runner.run(self._run())
      else:
        # Python 3.10 receivers remain functional; Runner is available from
        # 3.11 and the installed Orange Pi uses 3.14.
        LOG.info("[CLUSTER_H264_UDP_BUFFER] action=keep_default | reason=legacy_asyncio")
        asyncio.run(self._run())
    except asyncio.CancelledError:
      pass
    except Exception as error:
      with self.condition:
        if not self.closing:
          self.error = error
    finally:
      asyncio.set_event_loop(None)
      decoder_log.removeHandler(decoder_handler)
      decoder_handler.close()
      with self.condition:
        if self.error is not None and not self.closing:
          now = time.monotonic()
          video_age = "none" if self.last_video_at is None else f"{max(0.0, now - self.last_video_at) * 1000:.1f}"
          state_age = "none" if self.last_state_at is None else f"{max(0.0, now - self.last_state_at) * 1000:.1f}"
          LOG.warning("[CLUSTER_H264_STOP] reason=%s | detail=%r | rx_frames=%d | decoder_errors=%d | "
                      + "video_age_ms=%s | state_age_ms=%s", type(self.error).__name__, str(self.error)[:300],
                      self.received_frames, self.decoder_errors, video_age, state_age)
        self.done = True
        self.condition.notify_all()

  def publish_rgb(self, rgb, received_at=None, convert_elapsed=0.0, *, convert_timing=None):
    self._publish_video(rgb, received_at=received_at, convert_elapsed=convert_elapsed, convert_timing=convert_timing)

  def _can_catch_up(self):
    return self.gpu_camera and not (self.screen_off or self._park_page_visible or self._camera_view_hidden)

  def _reset_catchup_locked(self):
    # A fast close/reopen can happen before the next take_updates call.
    # Only the most recent picture belongs on the newly visible camera.
    self.dropped_frames += len(self._burst_frames)
    self._burst_frames.clear()
    self._yuv_recovery_until = -math.inf
    self._yuv_due_at = -math.inf
    self._presentation_cost = 0.0
    self._presentation_deviation = 0.0

  def _catchup_age(self, now):
    if not self.gpu_yuv:
      return PRESENTATION.rgb_catchup_age_s
    return PRESENTATION.yuv_recovery_age_s if now < self._yuv_recovery_until else PRESENTATION.yuv_catchup_age_s

  def _publish_video(self, pixels, received_at=None, convert_elapsed=None, *, convert_timing=None):
    published_at = time.monotonic()
    received_at = published_at if received_at is None else received_at
    with self.condition:
      if self.closing:
        return
      # Arrival burst timing is distinct from the original decode timestamp
      # retained below for freshness and queue age. Never refresh that clock.
      direct = self.gpu_yuv and convert_elapsed is None and self._can_catch_up()
      previous_due, self._yuv_due_at = self._yuv_due_at, published_at
      if not direct:
        self._yuv_recovery_until = -math.inf
        self._yuv_due_at = -math.inf
      if self._last_rgb_published_at is not None:
        gap = published_at - self._last_rgb_published_at
        # The next batch can arrive after the first recovery window. Three
        # queued planes also qualify once the driving camera is on screen.
        burst = (self._last_camera_display_at is not None and self.latest_rgb is not None and len(self._burst_frames) > 0
                 and gap < PRESENTATION.rgb_burst_interval_s)
        if direct and (gap >= PRESENTATION.yuv_gap_s or burst):
          self._yuv_recovery_until = published_at + PRESENTATION.yuv_recovery_window_s
        elif gap >= PRESENTATION.rgb_burst_interval_s and self.latest_rgb is None:
          self._yuv_recovery_until = -math.inf
          if direct:
            # Only correct short intervals during ordinary delivery. Rebase
            # immediately on a late picture and bleed off 1 ms per frame.
            target = previous_due + 1.0 / self.hello["fps"] - 0.001
            self._yuv_due_at = max(published_at, min(target, received_at + PRESENTATION.yuv_early_limit_s))
        self._stats["rgb_intervals"] += 1
        self._stats["rgb_gap"] = max(self._stats["rgb_gap"], gap)
        self._stats["rgb_burst_frames"] += gap < PRESENTATION.rgb_burst_interval_s
      self._last_rgb_published_at = published_at
      if self.latest_rgb is not None:
        last_decoded_at = self.latest_rgb[1]
        recovering = published_at < self._yuv_recovery_until
        interval = PRESENTATION.yuv_gap_s if recovering else PRESENTATION.rgb_burst_interval_s
        keep_previous = (self._can_catch_up()
                         and 0 < received_at - last_decoded_at < interval
                         and 0 <= published_at - last_decoded_at <= self._catchup_age(published_at))
        capacity = 0
        if keep_previous:
          self._burst_frames.append(self.latest_rgb)
          capacity = 2 if direct else 1
          if direct and recovering:
            capacity = int(PRESENTATION.yuv_recovery_age_s * PRESENTATION.gpu_burst_fps)
        while len(self._burst_frames) > capacity:
          self._burst_frames.pop(0)
          self.dropped_frames += 1
        self.dropped_frames += int(not keep_previous)
      self.latest_rgb = (pixels, received_at)
      self.received_frames += 1
      self.last_video_at = received_at
      if convert_elapsed is not None:
        self._stats["convert_count"] += 1
        self._stats["convert"] += convert_elapsed
      if convert_timing is not None:
        dispatch_wait, worker_elapsed, resume_wait = convert_timing
        self._stats["rgb_worker_count"] += 1
        self._stats["rgb_dispatch_wait"] += dispatch_wait
        self._stats["rgb_worker"] += worker_elapsed
        self._stats["rgb_resume_wait"] += resume_wait
      self.condition.notify_all()

  def record_pending_replacement(self):
    # The owner has already consumed this RGB from latest_rgb, but a newer
    # picture arrived before its display slot. Keep this distinct from the
    # publish-slot replacements counted by dropped_frames.
    with self.condition:
      self._stats["pending_replaced"] += 1

  def set_camera_view_hidden(self, hidden):
    # Track opaque local panels even when no camera or metadata frame arrives.
    # A window containing an open or close is only partly a driving-camera view.
    with self.condition:
      if hidden != self._camera_view_hidden:
        self._camera_view_hidden = hidden
        self._reset_catchup_locked()
        self._stats["camera_view_hidden"] = 1
        self._last_camera_display_at = None

  def record_display(self, render_started, rendered_at, displayed_at, video_received_at=None, presented=True,
                     scene_timings=None, display_timings=None, camera_visible=True, *, parked=False):
    with self.condition:
      self._stats["render_count"] += 1
      self._stats["render"] += max(0.0, rendered_at - render_started)
      self._stats["display"] += max(0.0, displayed_at - rendered_at)
      cost = max(0.0, displayed_at - render_started)
      if self.gpu_yuv and self._presentation_cost:
        # A HUD rebuild can span two refreshes. Predict the following YUV
        # slots from recent flips and recheck the actual age before each one.
        change = cost - self._presentation_cost
        self._presentation_deviation += PRESENTATION.yuv_cost_weight * (abs(change) - self._presentation_deviation)
        self._presentation_cost += PRESENTATION.yuv_cost_weight * change
      else:
        self._presentation_deviation = 0.0
        self._presentation_cost = cost
      for prefix, timings in (("scene", scene_timings), ("hdmi", display_timings)):
        for name in DIAGNOSTICS.stages[prefix]:
          value = timings.get(name) if isinstance(timings, dict) else None
          if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 10:
            self._stats[f"{prefix}_{name}"] += value
            self._stats[f"{prefix}_{name}_count"] += 1
      if isinstance(display_timings, dict):
        uploaded = display_timings.get("upload_bytes")
        if type(uploaded) is int and 0 <= uploaded <= 64 * 1024 * 1024:
          self._stats["hdmi_upload_count"] += 1
          self._stats["hdmi_upload_bytes"] += uploaded
          self._stats["hdmi_camera_reused"] += display_timings.get("camera_upload_skipped") == 1
          self._stats["hdmi_path_reused"] += display_timings.get("path_upload_skipped") == 1
          self._stats["hdmi_overlay_reused"] += display_timings.get("overlay_upload_skipped") == 1
          self._stats["hdmi_overlay_partial"] += display_timings.get("overlay_upload_partial") == 1
      if video_received_at is not None:
        self._stats["queue_count"] += 1
        self._stats["queue"] += max(0.0, render_started - video_received_at)
      if presented:
        camera_visible = camera_visible and not (parked or self._camera_view_hidden)
        if parked:
          # Park deliberately replaces the camera. Keep stale driving gaps
          # measurable but start a new camera interval after leaving Park.
          self._last_camera_display_at = None
          self._stats["camera_view_hidden"] = 1
        elif video_received_at is not None and camera_visible:
          direct_yuv = isinstance(display_timings, dict) and display_timings.get("camera_yuv") == 1
          self._stats["camera_yuv_frames" if direct_yuv else "camera_rgb_frames"] += 1
          self._stats["decode_to_display"] = max(self._stats["decode_to_display"], displayed_at - video_received_at)
          delay = self._camera_delay.displayed(video_received_at, displayed_at, reset=self._last_camera_display_at is None)
          if delay is not None:
            self._stats["delay_samples"] += 1
            self._stats["delay_sum"] += delay
            self._stats["delay_max"] = max(self._stats["delay_max"], delay)
            self._stats["delay_250ms"] += delay >= 0.25
            self._stats["delay_500ms"] += delay >= 0.5
          if self._last_camera_display_at is not None:
            gap = displayed_at - self._last_camera_display_at
            # Count completed intervals between new camera pictures, including
            # gaps that span feedback windows. HUD refreshes do not end a gap.
            self._stats["camera_intervals"] += 1
            self._stats["camera_interval_sum"] += gap
            self._stats["camera_gaps_100ms"] += gap >= 0.1
            self._stats["camera_gaps_250ms"] += gap >= 0.25
            if gap >= 0.5 and gap > self._stats["camera_gap"]:
              self._camera_stall = self._last_camera_display_at, video_received_at, displayed_at
            self._stats["camera_gap"] = max(self._stats["camera_gap"], gap)
            self._stats["camera_stalls"] += gap >= 0.5
          self._last_camera_display_at = displayed_at
        if isinstance(scene_timings, dict):
          for name in DIAGNOSTICS.hud_counters:
            self._stats[name] += scene_timings.get(name, 0)
        if isinstance(scene_timings, dict) and scene_timings.get("path_async") == 1:
          self._stats["path_async_frames"] += 1
          for name in DIAGNOSTICS.path_counters:
            self._stats[name] += scene_timings.get(name) == 1
        self.displayed_frames += 1
        self.displayed_video_frames += video_received_at is not None and camera_visible
        self.metadata_displayed_frames += video_received_at is None
        self.hidden_video_frames += video_received_at is not None and not camera_visible
        if self._last_display_at is not None:
          self._stats["gap"] = max(self._stats["gap"], displayed_at - self._last_display_at)
        self._last_display_at = displayed_at

  def publish_state(self, state, received_at=None):
    received_at = time.monotonic() if received_at is None else received_at
    with self.condition:
      if self.closing:
        return
      self.latest_state = (state, received_at)
      self.state_revision += 1
      if self.last_state_at is not None:
        self._stats["state_gap"] = max(self._stats["state_gap"], received_at - self.last_state_at)
      self.last_state_at = received_at
      previous_deadline = self._park_state_deadline
      self._park_state_deadline = park_state_deadline(state, received_at)
      nonpark_deadline = park_state_deadline(state, received_at, parked=False)
      if received_at <= nonpark_deadline:
        # A subsequent unknown state can replace latest_state before the
        # display reads it. Preserve the fresh gear transition separately.
        self._last_nonpark_at, self._nonpark_deadline = received_at, nonpark_deadline
      wake_recovery = self._park_page_visible and self._park_state_deadline < previous_deadline
      self.condition.notify_all()
    if wake_recovery:
      self._wake_recovery()

  def parked_at(self, now):
    with self.condition:
      return (not self.closing and not self.done and self.error is None and self.last_state_at is not None
              and self.last_state_at <= now <= self._park_state_deadline)

  def set_park_page_visible(self, visible):
    with self.condition:
      if self._park_page_visible == visible:
        return
      self._park_page_visible = visible
      self._reset_catchup_locked()
    if not visible:
      self._wake_recovery()

  def nonpark_since(self, park_at, now):
    with self.condition:
      return park_at < self._last_nonpark_at <= now <= self._nonpark_deadline

  def _wake_recovery(self):
    loop, event = self.loop, self._recovery_event
    if loop is not None and event is not None:
      with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(event.set)

  def take_updates(self, timeout=PRESENTATION.update_wait_s, *, catchup_at=None):
    with self.condition:
      if self.screen_off:
        self._reset_catchup_locked()
      # A burst may reach the owner just before its next 60 Hz slot. Keep
      # those planes together until that slot, without delaying HUD or input.
      scheduled = self.gpu_yuv and self._can_catch_up() and catchup_at is not None and catchup_at < math.inf
      due_at = self._yuv_due_at
      slot = max(catchup_at, due_at) if scheduled else None
      if slot is not None and time.monotonic() >= slot:
        slot = None
      if slot is not None:
        timeout = min(timeout, max(0.0, slot - time.monotonic()))
      # A second picture can cancel the early-frame delay. Wake on the
      # notification and recheck the display slot below, even if it is
      # still in the future, so the next wait uses the shorter deadline.
      self.condition.wait_for(lambda: self.latest_state is not None or self.error is not None or self.done
                              or (self.latest_rgb is not None and (slot is None or self._yuv_due_at < due_at or time.monotonic() >= slot)),
                              timeout=timeout)
      if self.error is not None:
        raise self.error
      state, self.latest_state = self.latest_state, None
      # A new picture can arrive during the wait. Return any state immediately
      # and let the owner use the new camera deadline on its next call.
      if scheduled and time.monotonic() < max(catchup_at, self._yuv_due_at) and not self.done:
        return None, state
      while self._burst_frames:
        remaining = len(self._burst_frames)
        previous = self._burst_frames.pop(0)
        now = time.monotonic()
        # The extra frame is opportunistic. Never postpone the newest
        # picture for it if the remaining display slots cannot fit.
        slot_cost = max(self._presentation_cost, 1 / PRESENTATION.gpu_burst_fps)
        recovering = now < self._yuv_recovery_until
        max_age = self._catchup_age(now)
        if remaining == 1 and recovering:
          # This is the last chance to skip an older picture. Leave room for
          # a variable flip time, up to one refresh, before the newest one.
          slot_cost += min(2 * self._presentation_deviation, 1 / PRESENTATION.gpu_burst_fps)
        fits = ((remaining == 1 and not recovering)
                or (self.gpu_yuv and self.latest_rgb is not None and now - self.latest_rgb[1] + remaining * slot_cost <= max_age))
        if (fits and self._can_catch_up() and (catchup_at is None or now >= catchup_at)
            and 0 <= now - previous[1] <= max_age):
          if self.gpu_yuv and self._last_camera_display_at is not None and self._camera_delay.stale(previous[1], now):
            self._stats["yuv_stale_skipped"] += 1
            self.dropped_frames += 1
            continue
          self._stats["rgb_catchup_dequeued"] += 1
          self._stats["yuv_recovery_dequeued"] += recovering
          return previous, state
        self.dropped_frames += 1
      rgb, self.latest_rgb = self.latest_rgb, None
      return rgb, state

  async def _send_control(self, kind, payload):
    loop, lock = self.loop, self._send_lock
    if loop is None or lock is None:
      raise ConnectionError("H.264 control session is closed")
    async with lock:
      self._sequence = (self._sequence + 1) & 0xFFFFFFFF
      try:
        packet = pack_control(kind, payload, self._sequence)
      except ValueError as exc:
        if kind != KIND.feedback:
          raise
        # Drop optional measurements before writing any bytes. An invalid
        # essential field or an actual socket failure still propagates.
        essential = {key: value for key, value in payload.items() if key in FEEDBACK.essential}
        packet = pack_control(kind, dict(essential, feedback_reduced=1), self._sequence)
        if not self._reduced_feedback_logged:
          self._reduced_feedback_logged = True
          LOG.warning("[CLUSTER_H264_FEEDBACK] reduced=1 | fields=%d | reason=%s", len(payload), exc)
      await _wait_for_io(loop.sock_sendall(self.sock, packet), STREAM.timeout_s, "H.264 control send")

  async def _read_control(self, budget_s=None):
    loop = self.loop
    if loop is None:
      raise ConnectionError("H.264 control session is closed")

    async def read_exact(size):
      data = bytearray()
      while len(data) < size:
        chunk = await loop.sock_recv(self.sock, size - len(data))
        if not chunk:
          raise ConnectionError("C4 closed H.264 control connection")
        data.extend(chunk)
      return bytes(data)

    async def read_packet():
      kind, _sequence, size = unpack_control_header(await read_exact(CONTROL.header.size))
      data = await read_exact(size)
      if kind in (KIND.state, KIND.state_zlib, KIND.state_delta_zlib, KIND.state_packed_zlib):
        if kind == KIND.state_zlib and self.state_compression not in ("zlib", *DICTIONARY_ENCODINGS):
          raise ValueError("Compressed state was not negotiated")
        return KIND.state, decode_state_payload(kind, data, dictionary=self._state_dictionary,
                                                allow_deltas=self.state_compression == SCENE.delta_encoding,
                                                allow_packed=self.state_compression == SCENE.packed_encoding)
      return kind, decode_payload(data)

    # After negotiation the watchdog owns the deadline for completed state
    # packets. Keep reading the same header/body while the camera is live.
    if budget_s is None:
      return await read_packet()
    return await _wait_for_io(read_packet(), budget_s, "H.264 control packet")

  def _fail_async(self, error):
    if not self.closing and self._async_error is None:
      self._async_error = error
      if self.stop_event is not None:
        self.stop_event.set()

  async def _consume_video(self, track):
    ready = asyncio.Event()
    pending = None
    last_direct_seq = 0

    async def receive_decoded():
      nonlocal pending, last_direct_seq
      while not self.closing:
        frame = await track.recv()
        if (not 2 <= frame.width <= VIDEO.max_decoded_dimension or not 2 <= frame.height <= VIDEO.max_decoded_dimension
            or frame.width * frame.height > VIDEO.max_pixels):
          raise ValueError("Decoded H.264 frame exceeds pixel budget")
        decoded_at = time.monotonic()
        media_s = getattr(frame, "time", None)
        with self.condition:
          if isinstance(media_s, float) and math.isfinite(media_s):
            self._camera_delay.decoded.append((decoded_at, media_s))
          self.decoded_frames += 1
          if self._decode_grace_until != -math.inf:
            self._idr_avoided += 1
            self._decode_grace_until = -math.inf
          self.skipped_rgb += pending is not None
          direct_enabled = self.gpu_yuv
          if self._last_decoded_at is not None:
            self._stats["decoded_intervals"] += 1
            self._stats["decoded_gap"] = max(self._stats["decoded_gap"], decoded_at - self._last_decoded_at)
          self._last_decoded_at = decoded_at
        native = YuvCameraFrame.from_frame(frame) if direct_enabled else None
        if native is not None:
          # The wrapper owns the decoded planes until SDL finishes with them.
          # Notify the display now, even if an older RGB conversion is busy.
          last_direct_seq = self.decoded_frames
          pending = None
          ready.clear()
          self._publish_video(native, received_at=decoded_at)
        else:
          pending = frame, decoded_at, self.decoded_frames
          ready.set()
        if self.decoded_frames % 32 == 0:
          await asyncio.sleep(0)

    async def convert_latest():
      nonlocal pending
      convert_rgb = _make_rgb_converter()

      def convert_in_worker(frame):
        worker_started = time.monotonic()
        rgb = convert_rgb(frame)
        return rgb, worker_started, time.monotonic()

      while not self.closing:
        await ready.wait()
        ready.clear()
        if pending is None:
          continue
        frame, decoded_at, sequence = pending
        pending = None
        started = time.monotonic()
        rgb, worker_started, worker_finished = await asyncio.to_thread(convert_in_worker, frame)
        finished = time.monotonic()
        if sequence < last_direct_seq:
          # Publishing this conversion would move the displayed picture and
          # the freshness timestamp backwards across a format/backend switch.
          with self.condition:
            self.skipped_rgb += 1
          continue
        # One conversion is in flight, and the replacement slot stays bounded.
        # Include conversion time in video age instead of refreshing its clock.
        self.publish_rgb(rgb, received_at=decoded_at, convert_elapsed=finished - started,
                         convert_timing=(worker_started - started, worker_finished - worker_started, finished - worker_finished))

    tasks = [asyncio.create_task(receive_decoded()), asyncio.create_task(convert_latest())]
    try:
      done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
      for task in done:
        task.result()
    except asyncio.CancelledError:
      raise
    except Exception as error:
      self._fail_async(ConnectionError(f"WebRTC video stopped: {error}"))
    finally:
      for task in tasks:
        task.cancel()
      await asyncio.gather(*tasks, return_exceptions=True)
      pending = None

  async def _read_states(self):
    arrival = getattr(self.loop, "rtp_arrival", None)
    while True:
      kind, payload = await self._read_control()
      if kind == KIND.state:
        if arrival is not None:
          arrival.state(time.monotonic())
        self.publish_state(payload)
      elif kind == KIND.error:
        raise RuntimeError(f"C4 H.264 error: {str(payload.get('error', payload))[:300]}")
      else:
        raise ValueError(f"Unexpected H.264 control message: {kind}")

  def _latest_rtp_age_ms(self):
    # aiortc observes synchronization sources on the media receiver before
    # jitter-buffer reassembly. Use only their timestamps for diagnostics.
    try:
      get_sources = getattr(self._rtp_receiver, "getSynchronizationSources", None)
      if not callable(get_sources):
        return None
      sources = get_sources()
      # The standalone Pi receiver supports Python 3.10, before datetime.UTC.
      now = datetime.now(timezone.utc)  # noqa: UP017
      latest_age = None
      for source in sources:
        timestamp = getattr(source, "timestamp", None)
        if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
          continue
        age = (now - timestamp).total_seconds()
        if 0 <= age <= STREAM.rtp_source_max_age_s:
          latest_age = age if latest_age is None else min(latest_age, age)
      return None if latest_age is None else latest_age * 1000
    except Exception:
      # Legacy or failed optional statistics must never block a recovery request.
      return None

  def _take_recovery_request(self, now, started=None):
    # Called on the signaling loop by both recovery and regular telemetry.
    # Claim before sending so simultaneous wakes cannot request duplicate IDRs.
    with self.condition:
      if self.closing:
        return None
      if self._last_recovery_at is not None and now < self._last_recovery_at + RECOVERY.interval_s:
        return None
      decoded_at = self._last_decoded_at
      decode_stale = decoded_at is not None and now >= decoded_at + RECOVERY.decode_delay_s
      if ((decoded_at is None or decode_stale) and self.last_state_at is not None
          and now >= self.last_state_at + RECOVERY.control_stale_s):
        # Neither stream is progressing. More IDR requests cannot repair
        # the link and may queue up until the control socket recovers.
        return None
      if self.decoder_errors > self._recovered_decoder_errors:
        reason = "decoder_error"
      elif self._park_page_visible and self.parked_at(now):
        # The opaque Park page can keep rendering from metadata alone.
        return None
      elif decode_stale:
        # A delayed burst may have just released a complete picture while
        # the decoder thread is still working. A packet alone is insufficient.
        # Bound the wait from the original deadline, even with new arrivals.
        picture_at = getattr(self._jitter_recovery, "last_picture_at", None)
        if (picture_at is not None and decoded_at < picture_at <= now
            and getattr(self._jitter_recovery, "waiting_for_idr", True) is False):
          until = min(picture_at, decoded_at + RECOVERY.decode_delay_s) + RECOVERY.decode_grace_s
          if now < until:
            if self._decode_grace_until == -math.inf:
              self._idr_deferred += 1
            self._decode_grace_until = until
            return None
        reason = "video_stale"
      elif decoded_at is None and started is not None and now >= started + PRESENTATION.video_stale_s:
        reason = "video_startup"
      else:
        return None
      self._decode_grace_until = -math.inf
      self._last_recovery_at = now
      self._recovered_decoder_errors = self.decoder_errors
      video_age_ms = None if self.last_video_at is None else max(0.0, now - self.last_video_at) * 1000
      decode_age_ms = None if decoded_at is None else max(0.0, now - decoded_at) * 1000
      payload = {"screen_off": self.screen_off, "keyframe_request": True, "decoder_errors": self.decoder_errors,
                 "recovery_reason": reason, "video_age_ms": video_age_ms}
    if decode_age_ms is not None:
      payload["decode_age_ms"] = decode_age_ms
    rtp_age_ms = self._latest_rtp_age_ms()
    if rtp_age_ms is not None:
      payload["latest_rtp_age_ms"] = rtp_age_ms
    LOG.info("[CLUSTER_H264_RECOVERY_REQUEST] reason=%s | video_age_ms=%s | decoder_errors=%d | decode_age_ms=%s | latest_rtp_age_ms=%s",
             reason, "none" if video_age_ms is None else f"{video_age_ms:.1f}", payload["decoder_errors"],
             "none" if decode_age_ms is None else f"{decode_age_ms:.1f}", "none" if rtp_age_ms is None else f"{rtp_age_ms:.1f}")
    return payload

  async def _recover_video(self):
    event = self._recovery_event
    if event is None:
      return
    started = time.monotonic()
    while not self._tearing_down:
      now = time.monotonic()
      payload = self._take_recovery_request(now, started)
      if payload is not None:
        await self._send_control(KIND.feedback, payload)
        now = time.monotonic()

      # An incomplete access unit can stall decoding without a warning.
      # The current decode deadline can only move later when a frame arrives,
      # so there is no need to wake this task on every successful decode.
      with self.condition:
        if self._park_page_visible and self.parked_at(now):
          # Dismissal, a shorter Park deadline, or a decoder error wakes us early.
          due = self._park_state_deadline
        elif self._last_decoded_at is None:
          # Keep checking for the first decoded frame during startup.
          due = min(started + PRESENTATION.video_stale_s, now + RECOVERY.poll_interval_s)
        else:
          due = max(self._last_decoded_at + RECOVERY.decode_delay_s, self._decode_grace_until)
        if self.decoder_errors > self._recovered_decoder_errors:
          due = now
        if self._last_recovery_at is not None:
          due = max(due, self._last_recovery_at + RECOVERY.interval_s)
      # A past deadline may be blocked by stale control. Recheck without spinning.
      timeout = due - now if due > now else RECOVERY.poll_interval_s
      try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
      except asyncio.TimeoutError:
        pass
      event.clear()

  def _poll_resources(self, *, request=False):
    try:
      completed = self._resource_worker.take(self._resources)
      if completed is not None:
        resources, age = completed
        LOG.info("[CLUSTER_PI_RESOURCE_PERF] sample_age_ms=%.1f | %s", age * 1000, format_receiver_resources(resources))
        self._resource_sample = time.monotonic() - age, resources
      if request:
        self._resource_worker.request(self._resources)
    except Exception as error:
      # Optional diagnostics must not interrupt feedback or retain the RTC
      # executor on shutdown, even when a sensor or formatter misbehaves.
      if not self._resource_error_logged:
        LOG.warning("[CLUSTER_PI_RESOURCE_PERF] unavailable=%s", type(error).__name__)
        self._resource_error_logged = True

  async def _feedback(self):
    previous_at = time.monotonic()
    previous_rx = previous_display = 0
    previous_camera_display = 0
    previous_metadata_display = previous_hidden_video = 0
    previous_decoded = 0
    logged_at, logged_rx, logged_display, logged_dropped = previous_at, 0, 0, 0
    logged_camera_display = 0
    logged_decoder_errors = 0
    logged_decoded = logged_skipped = 0
    logged_stats = self._empty_stats()
    logged_jitter = {}
    logged_udp_drops = 0
    logged_udp_complete = True
    logged_udp_peak = None
    while True:
      await asyncio.sleep(STREAM.feedback_interval_s)
      now = time.monotonic()
      sampler = getattr(self.loop, "udp_sampler", None)
      udp = sampler.sample() if sampler is not None else ReceiverUDPSampler.empty_snapshot()
      delta = udp["udp_drops_delta"]
      if delta is None:
        logged_udp_complete = False
      else:
        logged_udp_drops += delta
      if udp["udp_rmem_bytes"] is not None:
        logged_udp_peak = max(logged_udp_peak or 0, udp["udp_rmem_bytes"])
      with self.condition:
        rx, displayed = self.received_frames, self.displayed_frames
        camera_displayed = self.displayed_video_frames
        metadata_displayed, hidden_video = self.metadata_displayed_frames, self.hidden_video_frames
        decoded, skipped = self.decoded_frames, self.skipped_rgb
        decoder_errors = self.decoder_errors
        video_stale = self.last_video_at is None or now - self.last_video_at >= PRESENTATION.video_stale_s
        stats, self._stats = self._stats, self._empty_stats()
        stall, self._camera_stall = self._camera_stall, None
        stats["camera_view_hidden"] = int(self._camera_view_hidden or stats["camera_view_hidden"])
        payload = {
          "screen_off": self.screen_off,
          "gpu_camera": int(self.gpu_camera),
          "video_fps": (rx - previous_rx) / max(now - previous_at, 0.001),
          "decoded_fps": (decoded - previous_decoded) / max(now - previous_at, 0.001),
          "skipped_rgb": skipped,
          "display_fps": (displayed - previous_display) / max(now - previous_at, 0.001),
          "camera_display_fps": (camera_displayed - previous_camera_display) / max(now - previous_at, 0.001),
          **{name: int(stats[name]) for name in DIAGNOSTICS.hud_counters},
          "camera_yuv_frames": int(stats["camera_yuv_frames"]),
          "camera_rgb_frames": int(stats["camera_rgb_frames"]),
          "camera_view_hidden": stats["camera_view_hidden"],
          "metadata_display_fps": (metadata_displayed - previous_metadata_display) / max(now - previous_at, 0.001),
          "hidden_camera_fps": (hidden_video - previous_hidden_video) / max(now - previous_at, 0.001),
          "park_page_visible": int(self._park_page_visible and not self.screen_off and self.parked_at(now)),
          "decoder_backend": "aiortc_pyav_software",
          "jitter_idr_resyncs": self._jitter_recovery.resyncs if self._jitter_recovery is not None else None,
          "decoder_errors": decoder_errors,
          "keyframe_request": False,
          "dropped_display": self.dropped_frames,
          "pending_replaced_frames": int(stats["pending_replaced"]),
          "render_avg_ms": stats["render"] * 1000 / max(stats["render_count"], 1),
          "display_avg_ms": stats["display"] * 1000 / max(stats["render_count"], 1),
          "queue_wait_avg_ms": stats["queue"] * 1000 / max(stats["queue_count"], 1),
          "rgb_convert_avg_ms": stats["convert"] * 1000 / max(stats["convert_count"], 1),
          "display_gap_max_ms": stats["gap"] * 1000,
          "camera_display_gap_max_ms": stats["camera_gap"] * 1000,
          "camera_stalls_500ms": int(stats["camera_stalls"]),
          "camera_decode_to_display_max_ms": stats["decode_to_display"] * 1000,
          "state_gap_max_ms": stats["state_gap"] * 1000,
          "camera_display_age_ms": (None if self._camera_view_hidden or self._last_camera_display_at is None else
                                    max(0, now - self._last_camera_display_at) * 1000),
          "video_age_ms": None if self.last_video_at is None else max(0, now - self.last_video_at) * 1000,
          "state_age_ms": None if self.last_state_at is None else max(0, now - self.last_state_at) * 1000,
          "video_stale": video_stale,
          "state_stale": self.last_state_at is None or now - self.last_state_at >= 0.5,
          **_rgb_worker_metrics(stats),
          **_loop_metrics(stats),
          **_arrival_metrics(stats),
          **_camera_interval_metrics(stats),
          **udp,
        }
      # Read the packet history on its owner loop, outside the display lock.
      arrival = getattr(self.loop, "rtp_arrival", None)
      if stall is not None and arrival is not None and not (payload["screen_off"] or stats["camera_view_hidden"]):
        payload.update(arrival.camera_gap_metrics(*stall))
      if stats["delay_samples"]:
        payload.update(camera_delay_samples=int(stats["delay_samples"]), camera_extra_delay_sum_ms=stats["delay_sum"] * 1000,
                       camera_extra_delay_max_ms=stats["delay_max"] * 1000, camera_extra_delay_250ms=int(stats["delay_250ms"]),
                       camera_extra_delay_500ms=int(stats["delay_500ms"]))
      if self._resource_sample is not None:
        # Forward once, on the following tick. Sensor reads stay off both
        # the presentation thread and the RTC feedback loop.
        sampled_at, snapshot = self._resource_sample
        self._resource_sample = None
        if 0 <= now - sampled_at <= 5:
          payload["pi_resource_age_ms"] = (now - sampled_at) * 1000
          for name in ("system_cpu_pct", "cpu_pct", "gpu_pct", "wifi_freq_mhz", "wifi_signal_dbm"):
            value = snapshot.get(name)
            if type(value) in (int, float) and -150 <= value <= 100_000:
              payload["pi_" + name] = value
      if self._jitter_recovery is not None:
        jitter = self._jitter_recovery.take_metrics()
        payload.update(jitter)
        for key, value in jitter.items():
          if key not in ("gap_start_pts", "gap_end_pts", "gap_packets", "gap_probe_id", "gap_probe_delay_ms"):
            logged_jitter[key] = max(logged_jitter.get(key, 0), value)
      recovery = self._take_recovery_request(now)
      if recovery is not None:
        payload.update(recovery)
      await self._send_control(KIND.feedback, payload)
      self._poll_resources()
      for key in stats:
        if key in ("gap", "camera_gap", "loop_lag", "decoded_gap", "rgb_gap", "camera_view_hidden", "decode_to_display", "state_gap", "delay_max"):
          logged_stats[key] = max(logged_stats[key], stats[key])
        else:
          logged_stats[key] += stats[key]
      if now - logged_at >= 10.0:
        elapsed = now - logged_at
        stages = "".join(f" | {prefix}_{name}_avg={logged_stats[f'{prefix}_{name}'] * 1000 / count:.1f}ms"
                         for prefix, names in DIAGNOSTICS.stages.items() for name in names
                         if (count := logged_stats[f"{prefix}_{name}_count"]) > 0)
        if logged_stats["path_async_frames"]:
          stages += " | path_async_frames=" + str(int(logged_stats["path_async_frames"]))
          stages += "".join(f" | {name}={int(logged_stats[name])}" for name in DIAGNOSTICS.path_counters)
        stages += "".join(f" | {name}={int(logged_stats[name])}" for name in DIAGNOSTICS.hud_counters)
        stages += f" | camera_display_gap_max={logged_stats['camera_gap'] * 1000:.1f}ms"
        if logged_stats["delay_samples"]:
          stages += (f" | camera_extra_delay_avg_ms={logged_stats['delay_sum'] * 1000 / logged_stats['delay_samples']:.2f}"
                     + f" | camera_extra_delay_max_ms={logged_stats['delay_max'] * 1000:.2f}")
        stages += "".join(f" | {key}={value:.2f}" for key, value in _camera_interval_metrics(logged_stats).items())
        stages += (f" | camera_stalls_500ms={int(logged_stats['camera_stalls'])}"
                   + f" | camera_decode_to_display_max_ms={logged_stats['decode_to_display'] * 1000:.2f}"
                   + f" | state_gap_max_ms={logged_stats['state_gap'] * 1000:.2f}")
        if self._jitter_recovery is not None:
          stages += f" | jitter_idr_resyncs={self._jitter_recovery.resyncs}"
          stages += f" | idr_deferred_total={self._idr_deferred} | idr_avoided_total={self._idr_avoided}"
          stages += "".join(f" | {key}={value:.2f}" for key, value in logged_jitter.items())
        stages += f" | camera_yuv_frames={int(logged_stats['camera_yuv_frames'])} | camera_rgb_frames={int(logged_stats['camera_rgb_frames'])}"
        stages += f" | camera_view_hidden={int(logged_stats['camera_view_hidden'])}"
        stages += f" | pending_replaced_frames={int(logged_stats['pending_replaced'])}"
        if logged_stats["hdmi_upload_count"]:
          stages += (f" | hdmi_upload_kbps={logged_stats['hdmi_upload_bytes'] * 8 / (1000 * elapsed):.1f}"
                     + f" | hdmi_camera_reused={int(logged_stats['hdmi_camera_reused'])}"
                     + f" | hdmi_path_reused={int(logged_stats['hdmi_path_reused'])}"
                     + f" | hdmi_overlay_reused={int(logged_stats['hdmi_overlay_reused'])}"
                     + f" | hdmi_overlay_partial={int(logged_stats['hdmi_overlay_partial'])}")
        stages += "".join(f" | {name}={value:.2f}" if value is not None else f" | {name}=none"
                          for name, value in _loop_metrics(logged_stats).items())
        stages += "".join(f" | {name}={value:.2f}" if value is not None else f" | {name}=none"
                          for name, value in _arrival_metrics(logged_stats).items())
        stages += "".join(f" | {name}={value:.2f}" for name, value in _rgb_worker_metrics(logged_stats).items())
        udp_window = {**udp, "udp_drops_delta": logged_udp_drops if logged_udp_complete else None,
                      "udp_rmem_peak_bytes": logged_udp_peak}
        stages += "".join(f" | {name}={value}" if value is not None else f" | {name}=none"
                          for name, value in udp_window.items())
        LOG.info("[CLUSTER_H264_RX_PERF] rx_fps=%.2f | display_fps=%.2f | dropped_display=%d | "
                 + "render_avg=%.1fms | display_avg=%.1fms | queue_wait_avg=%.1fms | rgb_convert_avg=%.1fms | "
                 + "display_gap_max=%.1fms | video_stale=%d | state_stale=%d | "
                 + "decoder_errors=%d | decoded_fps=%.2f | skipped_rgb=%d | camera_display_fps=%.2f | "
                 + "decoder=aiortc_pyav_software | screen_off=%d | gpu_camera=%d | park_page_visible=%d | mode=webrtc%s",
                 (rx - logged_rx) / elapsed, (displayed - logged_display) / elapsed,
                 payload["dropped_display"] - logged_dropped,
                 logged_stats["render"] * 1000 / max(logged_stats["render_count"], 1),
                 logged_stats["display"] * 1000 / max(logged_stats["render_count"], 1),
                 logged_stats["queue"] * 1000 / max(logged_stats["queue_count"], 1),
                 logged_stats["convert"] * 1000 / max(logged_stats["convert_count"], 1),
                 logged_stats["gap"] * 1000, payload["video_stale"], payload["state_stale"],
                 decoder_errors - logged_decoder_errors, (decoded - logged_decoded) / elapsed,
                 skipped - logged_skipped, (camera_displayed - logged_camera_display) / elapsed,
                 payload["screen_off"], payload["gpu_camera"], payload["park_page_visible"], stages)
        # A process-wide daemon permits one sensor sample, without a queue or
        # an await in this heartbeat. A stuck read cannot stop later feedback,
        # accumulate work across reconnects, or hold default executor shutdown.
        self._poll_resources(request=True)
        logged_at, logged_rx, logged_display, logged_dropped = now, rx, displayed, payload["dropped_display"]
        logged_camera_display = camera_displayed
        logged_decoder_errors = decoder_errors
        logged_decoded, logged_skipped = decoded, skipped
        logged_stats = self._empty_stats()
        logged_jitter.clear()
        logged_udp_drops = 0
        logged_udp_complete = True
        logged_udp_peak = None
      previous_at, previous_rx, previous_display = now, rx, displayed
      previous_camera_display = camera_displayed
      previous_metadata_display, previous_hidden_video = metadata_displayed, hidden_video
      previous_decoded = decoded

  async def _watchdog(self, started):
    # Reuse the existing wakeup rather than adding another polling task.
    # CPU belongs to this RTC thread; wall time also includes sleeps and time
    # waiting for scheduling/GIL. Neither identifies the cause by itself.
    previous_at, previous_cpu = time.monotonic(), thread_time()
    grace_state_at = None
    address_changed = watch_wifi_address(self.sock, self._resources.network_interface)
    next_address_check = started
    while True:
      await asyncio.sleep(STREAM.loop_heartbeat_s)
      now, cpu_now = time.monotonic(), thread_time()
      elapsed, cpu_elapsed = now - previous_at, cpu_now - previous_cpu
      previous_at, previous_cpu = now, cpu_now
      with self.condition:
        if math.isfinite(elapsed) and math.isfinite(cpu_elapsed) and elapsed >= 0 and cpu_elapsed >= 0:
          self._stats["loop_samples"] += 1
          self._stats["loop_lag"] = max(self._stats["loop_lag"], elapsed - STREAM.loop_heartbeat_s)
          self._stats["loop_wall"] += elapsed
          self._stats["loop_cpu"] += cpu_elapsed
        video_at, state_at = self.last_video_at, self.last_state_at
        parked = state_at is not None and state_at <= now <= self._park_state_deadline
      if address_changed is not None and now >= next_address_check and now - max(video_at or started, state_at or started) >= POLL.address_interval_s:
        next_address_check = now + POLL.address_interval_s
        if address_changed():
          raise ConnectionError("Wi-Fi IPv4 changed while video and metadata were stalled")
      if not parked:
        if video_at is None:
          if now - started >= STREAM.negotiation_timeout_s:
            raise TimeoutError("No decoded WebRTC video within 15 seconds")
        elif now - video_at >= STREAM.timeout_s:
          raise TimeoutError("WebRTC video stalled for eight seconds")
      state_age = now - (state_at if state_at is not None else started)
      if state_age >= STREAM.timeout_s:
        # Keep an established video stream for one extra control interval.
        # Stale HUD/path data still expire on their own presentation deadlines.
        video_progress = (state_at is not None and video_at is not None and video_at > state_at
                          and 0 <= now - video_at <= STREAM.metadata_grace_video_age_s)
        if not video_progress or state_age >= 2 * STREAM.timeout_s:
          raise TimeoutError(f"H.264 metadata stalled for {state_age:.1f} seconds")
        if grace_state_at != state_at:
          grace_state_at = state_at
          LOG.warning("[CLUSTER_H264_PI_STATE_GRACE] state_age_ms=%.1f | video_age_ms=%.1f | max_state_age_s=%.1f",
                      state_age * 1000, (now - video_at) * 1000, 2 * STREAM.timeout_s)

  async def _run(self):
    self.loop = asyncio.get_running_loop()
    self._main_task = asyncio.current_task()
    self.stop_event = asyncio.Event()
    self._send_lock = asyncio.Lock()
    self._recovery_event = asyncio.Event()
    if self.decoder_errors:
      self._recovery_event.set()
    if self.closing:
      return
    self.sock.setblocking(False)
    try:
      from aiortc import RTCConfiguration, RTCPeerConnection, RTCRtpSender, RTCSessionDescription
    except ImportError as error:
      detail = "H.264 mode requires Orange Pi aiortc/PyAV dependencies; run the updated Pi installation/update script"
      await self._send_control(KIND.error, {"error": detail})
      raise H264ConfigurationError(detail) from error

    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    probe = None
    tasks = []
    video_tasks = []

    @peer.on("track")
    def on_track(track):
      if track.kind == "video":
        video_tasks.append(asyncio.create_task(self._consume_video(track)))

    @peer.on("connectionstatechange")
    async def on_connection_state():
      LOG.info("[CLUSTER_H264_PEER] state=%s", peer.connectionState)
      if peer.connectionState in ("failed", "closed"):
        self._fail_async(ConnectionError(f"WebRTC connection {peer.connectionState}"))

    try:
      transceiver = peer.addTransceiver("video", direction="recvonly")
      self._rtp_receiver = getattr(transceiver, "receiver", None)
      h264 = h264_offer_codecs(RTCRtpSender.getCapabilities("video").codecs)
      if not h264:
        raise H264ConfigurationError("Pi WebRTC stack has no H.264 constrained baseline decoder (42e01f, mode 1)")
      transceiver.setCodecPreferences(h264)
      self._jitter_recovery = install_h264_jitter_recovery(self._rtp_receiver)
      LOG.info("[CLUSTER_H264_JITTER] aiortc=%s | recovery=%s", getattr(sys.modules["aiortc"], "__version__", "unknown"),
               "complete_idr" if self._jitter_recovery is not None else "native")

      async def negotiate():
        await peer.setLocalDescription(await peer.createOffer())
        configure_buffers = getattr(self.loop, "configure_udp_receive_buffers", None)
        if callable(configure_buffers):
          configure_buffers()
        offer = {"type": "offer", "sdp": peer.localDescription.sdp}
        if self.hello.get("receiver_timing") is True and STREAM.loaded_at_s is not None:
          uptime = _boot_seconds()
          if uptime is not None and uptime >= STREAM.loaded_at_s:
            offer.update(pi_uptime_s=uptime, pi_h264_age_s=uptime - STREAM.loaded_at_s)
        if getattr(self._jitter_recovery, "arrival", None) is not None:
          offer["rtp_gap_probe"] = True
        if self.hello.get("state_path_packed") == SCENE.packed_encoding:
          offer["state_compression"] = SCENE.packed_encoding
        elif self.hello.get("state_path_delta") == SCENE.delta_encoding:
          offer["state_compression"] = SCENE.delta_encoding
        elif self.hello.get("state_dictionary") == SCENE.dictionary_encoding:
          offer["state_compression"] = SCENE.dictionary_encoding
        elif self.hello.get("state_compression") == "zlib":
          offer["state_compression"] = "zlib"
        await self._send_control(KIND.offer, offer)
        while True:
          kind, payload = await self._read_control(STREAM.negotiation_timeout_s)
          if kind == KIND.answer:
            if payload.get("type") != "answer" or not isinstance(payload.get("sdp"), str):
              raise ValueError("Invalid C4 WebRTC answer")
            selected = payload.get("state_compression")
            if selected is not None and offer.get("state_compression") != selected:
              raise ValueError("C4 selected unoffered state compression")
            self.state_compression = selected
            self._state_dictionary = SceneDictionary() if selected in DICTIONARY_ENCODINGS else None
            await peer.setRemoteDescription(RTCSessionDescription(sdp=payload["sdp"], type="answer"))
            return payload.get("rtp_gap_probe") if offer.get("rtp_gap_probe") else None
          if kind == KIND.state:
            self.publish_state(payload)
          elif kind == KIND.error:
            raise RuntimeError(f"C4 H.264 error: {str(payload.get('error', payload))[:300]}")
          else:
            raise ValueError(f"Expected C4 WebRTC answer, got {kind}")

      key = await _wait_for_io(negotiate(), STREAM.negotiation_timeout_s, "H.264 WebRTC negotiation")
      probe = GapProbe.start(self.loop, self.sock, key,
                             lambda: not (self.screen_off or self._camera_view_hidden or self._park_page_visible or self.closing),
                             interface=self._resources.network_interface)
      LOG.info("[CLUSTER_H264_STATE_ENCODING] encoding=%s | negotiated=1 | decoded_limit_bytes=65536",
               self.state_compression or "json")
      LOG.info("[CLUSTER_H264_MODE] WebRTC H.264, decoder=aiortc_pyav_software, TCP=metadata only")
      started = time.monotonic()
      tasks = [asyncio.create_task(self._read_states()), asyncio.create_task(self._feedback()),
               asyncio.create_task(self._recover_video()),
               asyncio.create_task(self._watchdog(started)), asyncio.create_task(self.stop_event.wait())]
      done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
      for task in done:
        task.result()
      if self._async_error is not None and not self.closing:
        raise self._async_error
    finally:
      self._tearing_down = True
      if probe is not None:
        probe.close()
      self._rtp_receiver = None
      if self._jitter_recovery is not None:
        self._jitter_recovery.close()
      self._jitter_recovery = None
      for task in tasks + video_tasks:
        task.cancel()
      await asyncio.gather(*(tasks + video_tasks), return_exceptions=True)
      try:
        await asyncio.wait_for(peer.close(), timeout=STREAM.peer_close_timeout_s)
      except asyncio.TimeoutError:
        LOG.warning("WebRTC peer did not close within three seconds")

  def _cancel_if_running(self, task):
    # Run this check on the RTC loop: EOF may already have entered teardown
    # between close() scheduling cancellation and this callback executing.
    # A late or repeated cancel would interrupt the awaited ICE/peer cleanup.
    if task is not self._main_task or self._tearing_down or self._cancel_requested or task.done():
      return
    cancelling = getattr(task, "cancelling", None)
    if callable(cancelling) and cancelling():
      return
    self._cancel_requested = True
    task.cancel()

  def close(self):
    with self.condition:
      self.closing = True
      self.latest_rgb = None
      self._burst_frames.clear()
      self.condition.notify_all()
    loop, main_task = self.loop, self._main_task
    if loop is not None and main_task is not None:
      try:
        loop.call_soon_threadsafe(self._cancel_if_running, main_task)
      except RuntimeError:
        pass
    try:
      self.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
      pass
    if self.thread.ident is None:
      return
    self.thread.join(timeout=STREAM.thread_join_timeout_s)
    if self.thread.is_alive():
      LOG.warning("WebRTC receiver thread did not stop within four seconds")
    else:
      # A saved exception may keep the receiver reachable until cyclic GC.
      # A completed asyncio task/loop no longer needs to retain its media
      # callbacks, conversion executor or a second copy of that exception.
      self.loop = self._main_task = self.stop_event = None
      self._send_lock = self._recovery_event = self._async_error = None
      with self.condition:
        self.latest_state = None


def receive_h264_session(sock, display, hello, frame_timeout=2.0, max_frames=None):
  validate_hello(hello)
  prepare_started = time.monotonic()
  if hello.get("scene_prepare") is True:
    # Declare cold dependency/font preparation before doing it. Old C4 versions
    # do not advertise this extension and must never receive its new wire kind.
    timeout = sock.gettimeout()
    try:
      sock.settimeout(0.25)
      sock.sendall(pack_control(KIND.prepare, {"phase": "scene"}))
    finally:
      sock.settimeout(timeout)
  LOG.info("[CLUSTER_H264_PREPARE] phase=scene")
  # The caller owns SDL; configure output before creating a scene or starting
  # the WebRTC worker. Old C4 versions leave the current receiver output alone.
  if "display_profile" in hello and not display.apply_profile(hello["display_profile"]):
    raise RuntimeError("Unable to apply HDMI display profile")
  try:
    if TYPE_CHECKING or __package__:
      from .h264_scene import H264Scene
    else:
      from h264_scene import H264Scene
  except ImportError as error:
    detail = "H.264 scene requires Orange Pi Pillow, NumPy and OpenCV dependencies; run pi_update.sh"
    with contextlib.suppress(OSError):
      sock.settimeout(0.25)
      sock.sendall(pack_control(KIND.error, {"error": "h264_scene_dependencies_unavailable", "detail": detail}))
    raise H264ConfigurationError(detail) from error
  try:
    scene = H264Scene(Path(__file__).resolve().parent / "assets", hello["width"], hello["height"], hello["fps"])
  except RuntimeError as error:
    with contextlib.suppress(OSError):
      sock.settimeout(0.25)
      sock.sendall(pack_control(KIND.error, {"error": "h264_scene_unavailable", "detail": str(error)[:1000]}))
    raise H264ConfigurationError(str(error)) from error
  LOG.info("[CLUSTER_H264_PREPARE] phase=ready | elapsed_ms=%.1f", (time.monotonic() - prepare_started) * 1000)
  receiver = H264Receiver(sock, hello)
  if hasattr(receiver, "_resources"):
    receiver._resources.network_interface = getattr(display, "network_interface", None)
  waiting_shown = False
  video_stalled = False
  next_render_at = None
  render_interval = 1.0 / hello["fps"]
  pending_render = False
  pending_state = False
  last_render_started = None
  pending_video_at = None
  pending_camera_on_screen = False
  scene_video_at = scene_state_at = None
  freshness = None
  parked_at = getattr(scene, "parked_at", lambda _now: False)
  latest_parked_at = getattr(receiver, "parked_at", parked_at)
  nonpark_since = getattr(receiver, "nonpark_since", None)
  set_park_page_visible = getattr(receiver, "set_park_page_visible", None)
  set_camera_view_hidden = getattr(receiver, "set_camera_view_hidden", None)
  set_park_available = getattr(display, "set_park_available", None)
  set_park_touch = getattr(display, "set_park_touch", None)
  set_park_presented = getattr(display, "set_park_presented", None)
  set_park_visible = getattr(scene, "set_park_visible", None)
  park_upload_status = getattr(display, "park_upload_status", None)
  set_park_upload_status = getattr(scene, "set_park_upload_status", None)
  park_presented = park_rotate_180 = False
  last_park_state_at = None
  frame_size = hello["width"], hello["height"]
  gpu_policy_logged = False
  slow_frame_logged_at = None

  def sync_camera_visibility():
    controls = getattr(display, "controls", None)
    hidden = (park_presented or bool(getattr(display, "screen_off", False)) or bool(getattr(controls, "menu_visible", False))
              or getattr(controls, "pairing_prompt", None) is not None)
    if set_camera_view_hidden is not None:
      set_camera_view_hidden(hidden)
    return hidden

  def refresh_park_controls(now):
    nonlocal last_park_state_at
    available = parked_at(now) and latest_parked_at(now)
    if available:
      last_park_state_at = scene_state_at
    if last_park_state_at is not None and nonpark_since is not None and nonpark_since(last_park_state_at, now):
      available = False
      last_park_state_at = None
    if set_park_available is not None:
      # Keep the user's current page choice across an unknown gear interval.
      set_park_available(available or last_park_state_at is not None)
    visible = available and getattr(display, "park_visible", False) is True
    if park_presented and not available and getattr(display, "park_visible", False) is True and set_park_presented is not None:
      set_park_presented(False)
    if set_park_page_visible is not None:
      set_park_page_visible(park_presented and visible and not getattr(display, "screen_off", False))
    if set_park_touch is not None:
      if park_presented and visible:
        set_park_touch(frame_size, park_rotate_180)
      else:
        set_park_touch()
    return visible

  def hud_deadline():
    if park_presented and last_render_started is not None:
      # Park has no camera layer. Sample its clock, upload status and HUD at
      # 4 Hz; incoming video must not push the next metadata refresh later.
      return last_render_started + PRESENTATION.park_hud_refresh_s
    due = 0 if last_render_started is None else last_render_started + PRESENTATION.hud_refresh_s
    if getattr(receiver, "gpu_camera", False) and receiver.last_video_at is not None:
      # A short Wi-Fi delivery gap is not a stopped camera. Do not spend its
      # next slot re-composing the previous picture just before the burst.
      due = max(due, receiver.last_video_at + PRESENTATION.gpu_camera_grace_s)
    return due
  try:
    receiver.start()
    while True:
      refresh_park_controls(time.monotonic())
      if not display.pump_events():
        raise KeyboardInterrupt
      view_hidden = sync_camera_visibility()
      with receiver.condition:
        receiver.screen_off = bool(getattr(display, "screen_off", False))
        if receiver.screen_off:
          receiver._last_camera_display_at = receiver._last_display_at = None
      if receiver.screen_off:
        pending_camera_on_screen = False
        if park_presented:
          pending_render = True
          park_presented = False
      timeout = PRESENTATION.update_wait_s
      if (pending_render or pending_state) and next_render_at is not None and not receiver.screen_off:
        due_at = next_render_at
        if not pending_render:
          due_at = max(due_at, hud_deadline())
        timeout = min(timeout, max(0.0, due_at - time.monotonic()))
      catchup_at = next_render_at if pending_video_at is None else math.inf
      rgb, state = receiver.take_updates(timeout=timeout, catchup_at=catchup_at)
      if state is not None:
        # Each wire decode creates a private dict, and take_updates releases
        # the receiver's slot. Transfer it to the scene without a deep copy.
        scene.update(state[0], received_at=state[1], take_ownership=True)
        scene_state_at = state[1]
        if last_park_state_at is not None and scene_state_at <= time.monotonic() <= park_state_deadline(state[0], scene_state_at, parked=False):
          last_park_state_at = None
        pending_state = True
      if rgb is not None:
        scene.set_video(rgb[0], received_at=rgb[1], take_ownership=True)
        scene_video_at = rgb[1]
      now = time.monotonic()
      park_visible = refresh_park_controls(now)
      hold_park = not park_visible and last_park_state_at is not None and getattr(display, "park_visible", False) is True
      if rgb is not None:
        camera_on_screen = not (park_visible or hold_park or view_hidden)
        if pending_camera_on_screen and camera_on_screen:
          receiver.record_pending_replacement()
        pending_video_at = rgb[1]
        pending_camera_on_screen = camera_on_screen
        # Keep the latest RGB ready for a swipe or gear change. Fresh video
        # alone cannot change the pixels on the opaque Park page.
        if not park_visible or not park_presented:
          pending_render = True
      if park_visible:
        pending_camera_on_screen = False
      # Another packet may arrive after take_updates(). Only data already
      # applied to the scene can make the waiting screen safe to dismiss.
      video_age = None if scene_video_at is None else now - scene_video_at
      pairing_status = getattr(display, "park_pairing_status", "") if park_visible else ""
      current_freshness = (video_age is not None and video_age < PRESENTATION.video_stale_s,
                           scene_state_at is not None and now - scene_state_at < 0.5,
                           park_visible, pairing_status)
      if current_freshness != freshness:
        # Clear expired HUD/path even if both incoming streams stop together.
        pending_render = True
        if freshness is not None and park_visible != freshness[2]:
          # A swipe or a fresh gear change can switch views without a camera frame.
          next_render_at = None
        freshness = current_freshness
      camera_timed_out = video_age is not None and video_age >= frame_timeout
      # Keep the live HUD during a camera-only stall. The scene hides expired
      # video and paths and checks HUD source age on every render. For a custom
      # timeout shorter than scene freshness, hide the whole image immediately.
      if hold_park:
        # A metadata gap does not change the gear. Keep the last Park image
        # briefly, then wait for live gear without showing the driving camera.
        full_waiting = not park_presented or now - last_park_state_at >= PRESENTATION.park_hold_s
      else:
        full_waiting = (camera_timed_out and not park_visible
                        and (not current_freshness[1] or video_age <= PRESENTATION.video_stale_s))
      if camera_timed_out and not video_stalled:
        LOG.warning("[CLUSTER_H264_STALE] No decoded video within %.1fs | display=%s",
                    frame_timeout, "connection_waiting" if full_waiting else "camera_waiting")
        video_stalled = True
      if waiting_shown and not full_waiting:
        pending_render = True
      if full_waiting:
        if not waiting_shown:
          if not (display.show_waiting(allow_pairing=False) if hold_park else display.show_waiting()):
            raise RuntimeError("Unable to display WebRTC waiting screen")
          waiting_shown = True
          park_presented = False
      if full_waiting or hold_park:
        pending_render = False
        pending_state = False
        pending_video_at = None
        pending_camera_on_screen = False
      elif (pending_render or (pending_state and now >= hud_deadline())) \
          and (next_render_at is None or now >= next_render_at) and not receiver.screen_off:
        # Metadata and decoded camera pictures arrive on different clocks.
        # Compose healthy video once per new picture, using the newest HUD.
        # Otherwise a metadata-only render can occupy the next camera's slot
        # and repeatedly present its predecessor. A stopped camera still gets
        # HUD refreshes at 100ms intervals; freshness changes bypass that wait.
        render_started = time.monotonic()
        owner_cpu_started = thread_time()
        layered = bool(getattr(display, "can_present_layers", False))
        configure_gpu = getattr(scene, "set_gpu_camera", None)
        if callable(configure_gpu):
          configure_gpu(layered and receiver.gpu_camera)
        if park_upload_status is not None and set_park_upload_status is not None:
          set_park_upload_status(*park_upload_status())
        if set_park_visible is not None:
          set_park_visible(park_visible)
        if park_visible:
          scene.park_pairing_status = pairing_status
        image = scene.render_layers() if layered else scene.render()
        rendered_at = time.monotonic()
        if park_visible and not refresh_park_controls(rendered_at):
          # Discard a Park composition if a newer gear arrived while rendering it.
          continue
        if not (display.send_layers(image) if layered else display.send_rgb(image)):
          raise RuntimeError("Unable to display H.264 cluster frame")
        displayed_at = time.monotonic()
        slow_frame_logged_at = _log_slow_frame(slow_frame_logged_at, render_started, rendered_at, displayed_at,
                                               thread_time() - owner_cpu_started,
                                               getattr(scene, "last_frame_timings", None),
                                               getattr(display, "last_frame_timings", None), pending_video_at)
        with receiver.condition:
          receiver.gpu_camera = getattr(display, "compositor_backend", None) == "pi_gpu_camera"
          receiver.gpu_yuv = receiver.gpu_camera and bool(getattr(display, "can_present_yuv", False))
        presented = bool(getattr(display, "last_frame_presented", True))
        scene_status = getattr(scene, "last_status", {})
        park_presented = presented and scene_status.get("parked", False)
        if presented and set_park_presented is not None:
          set_park_presented(park_presented)
        park_rotate_180 = getattr(getattr(scene, "config", None), "rotate_180", False)
        if set_park_page_visible is not None and park_presented:
          refresh_park_controls(displayed_at)
        # send_layers/send_rgb pump touch events before flipping; use the
        # final overlay state and the camera layer the scene really drew.
        view_hidden = sync_camera_visibility()
        camera_visible = scene_status.get("camera_drawn", scene_status.get("video_fresh", True)) and not view_hidden
        receiver.record_display(render_started, rendered_at, displayed_at, pending_video_at, presented,
                                scene_timings=getattr(scene, "last_frame_timings", None),
                                display_timings=getattr(display, "last_frame_timings", None),
                                camera_visible=camera_visible, parked=park_presented)
        if video_stalled and pending_video_at is not None and presented and camera_visible:
          LOG.info("[CLUSTER_H264_RESUMED] Live WebRTC video received")
          video_stalled = False
        waiting_shown = False
        hud_only = pending_state and not pending_render and pending_video_at is None
        pending_render = False
        pending_state = False
        last_render_started = render_started
        pending_video_at = None
        pending_camera_on_screen = False
        if receiver.gpu_camera:
          # Wi-Fi can deliver several already decoded pictures close together.
          # A 50ms timer discards those pictures even when GPU composition takes
          # only 25ms. Follow real arrivals, bounded by one render at a time and
          # a 60Hz burst ceiling; no repeated camera frames or extra C4 traffic.
          next_render_at = max(render_started + 1.0 / PRESENTATION.gpu_burst_fps, displayed_at)
          if hud_only and receiver.gpu_yuv and not (park_visible or view_hidden):
            # The idle HUD timer can fire just as a delayed batch arrives.
            # Its redraw did not consume a camera slot. Resume as soon as
            # the GPU is free, then pace subsequent pictures as usual.
            next_render_at = displayed_at
          if not gpu_policy_logged:
            LOG.info("[CLUSTER_H264_PRESENT_POLICY] video=decoded_arrival | burst_ceiling_fps=%d | source_target_fps=%d | hud_grace_ms=%.0f",
                     PRESENTATION.gpu_burst_fps, hello["fps"], PRESENTATION.gpu_camera_grace_s * 1000)
            gpu_policy_logged = True
        else:
          # Retain the existing budget for the CPU fallback. An overrun must
          # not throw away another entire source frame interval.
          if next_render_at is None:
            next_render_at = render_started
          next_render_at = max(next_render_at + render_interval, displayed_at)
      elif (state is not None and not pending_render and not park_visible and not view_hidden and not receiver.screen_off
            and getattr(receiver, "gpu_yuv", False) and video_age is not None and 0 <= video_age < PRESENTATION.gpu_camera_grace_s):
        # Metadata won this race. Use a spare core while waiting for the
        # next YUV picture. No extra display, camera copy or GPU submission.
        scene.prepare_hud(now)
      if max_frames is not None and receiver.received_frames >= max_frames:
        return receiver.received_frames
      if receiver.done:
        # The worker can fail after take_updates() has checked its error.
        # Recheck after observing completion so that a reconnect never hides
        # the final control/video error as a successful session return.
        receiver.take_updates(timeout=0)
        return receiver.received_frames
  finally:
    try:
      if set_park_page_visible is not None:
        set_park_page_visible(False)
      if set_park_available is not None:
        set_park_available(False)
      if set_park_touch is not None:
        set_park_touch()
      receiver.close()
    finally:
      scene.close()

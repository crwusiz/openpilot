"""H.264/WebRTC camera plus bounded TCP scene state.

The existing hardware livestream is reused without C4 camera RGB conversion
or cluster composition. The Pi renders the HUD locally.
"""
import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import json
import math
import secrets
import signal
import socket
import struct
import sys
import threading
import time

from openpilot.common.cluster_connection import publish_cluster_connection
from openpilot.selfdrive.addon.cluster.cluster_config import IMAGE, selected_transport
from openpilot.selfdrive.addon.cluster.cluster_health_guard import ClusterHealthGuard
from openpilot.selfdrive.addon.cluster.cluster_logging import flog, record_shutdown_stage
from openpilot.selfdrive.addon.cluster.cluster_runtime_metrics import ClusterRuntimeMetrics
from openpilot.selfdrive.addon.cluster.hdmi_display.network_bitrate import BITRATE, ClusterBitrateController
from openpilot.selfdrive.addon.cluster.hdmi_display.network_status import write_network_status
from openpilot.selfdrive.addon.cluster.hdmi_display.network_wifi import StreamWifiPower
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.control_socket import POLL, watch_wifi_address
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.hdmi_profiles import normalize_hdmi_profile
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.receiver_resources import GapInterfaceSampler
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_protocol import (
  CONTROL, DICTIONARY_ENCODINGS, GAP_PROBE, KIND, SCENE, SceneDictionary,
  decode_payload, discovery_reply, pack_control, pack_scene, unpack_control_header, validate_scene,
)


@dataclass(frozen=True, slots=True)
class StateConfig:
  drain_warn_s: float = BITRATE.video_tcp_pressure_s
  drain_timeout_s: float = 5.0
  drain_grace_s: float = 3.0
  send_buffer_bytes: int = 16 * 1024
  invalid_log_interval_s: float = 5.0
  driving_hz: int = 20
  idle_hz: int = 5


STATE = StateConfig()


@dataclass(frozen=True, slots=True)
class VideoConfig:
  keyframe_request_interval_s: float = 1.0
  probe_history: int = 32
  probe_clock: Callable[[], float] = time.perf_counter  # Same clock as the native RTP write history.
  # Pi requests video_stale recovery after 350ms without a decoded picture.
  receiver_stall_min_ms: int = 350
  receiver_stall_max_ms: int = 2000
  receiver_stall_feedback_ttl_s: float = 0.75
  # Two camera periods at 20 Hz. An older source or RTP packet leaves the
  # decoder feedback ambiguous when deciding whether to lower the shared bitrate.
  decoder_media_max_age_ms: int = 100


VIDEO = VideoConfig()


@dataclass(frozen=True, slots=True)
class SessionConfig:
  control_read_timeout_s: float = 8.0
  control_write_timeout_s: float = 0.25
  handshake_write_timeout_s: int = 2
  initial_offer_timeout_s: float = 30.0
  scene_preparation_timeout_s: float = 90.0
  negotiation_timeout_s: int = 15
  feedback_timeout_s: float = 8.0
  feedback_grace_s: float = 8.0
  control_grace_windows: int = 2
  stream_stop_timeout_s: int = 3
  writer_close_timeout_s: int = 1


SESSION = SessionConfig()


def configure_state_transport(writer):
  # Keep at most one partially written state in asyncio. Large default TCP
  # buffers otherwise turn a short Wi-Fi pause into a queue of old HUD data.
  writer.transport.set_write_buffer_limits(high=0, low=0)
  sock = writer.get_extra_info("socket")
  if sock is not None:
    try:
      sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, STATE.send_buffer_bytes)
    except OSError as error:
      flog(f"[CLUSTER_H264_STATE_WARN] Cannot bound TCP send buffer: {error}")
    # Apply backpressure while old scene bytes are still waiting in Linux's
    # send queue. Bytes already in flight need not wait for an ACK here.
    lowat = getattr(socket, "TCP_NOTSENT_LOWAT", None)
    if lowat is not None:
      try:
        sock.setsockopt(socket.IPPROTO_TCP, lowat, 1)
      except OSError as error:
        flog(f"[CLUSTER_H264_STATE_WARN] TCP_NOTSENT_LOWAT unavailable: {error}")
      else:
        flog("[CLUSTER_H264_STATE] tcp_notsent_lowat=1")


def _state_tcp_info(writer) -> dict[str, int]:
  """Read the scene socket for delivery diagnostics."""
  if sys.platform != "linux" or not hasattr(socket, "TCP_INFO"):
    return {}
  try:
    info = writer.get_extra_info("socket").getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 148)
    # Byte offsets in include/uapi/linux/tcp.h up to tcpi_notsent_bytes.
    # Older kernels can return a shorter prefix of struct tcp_info.
    if len(info) < 104:
      return {}
    offsets = (("unacked", 24), ("last_ack_ms", 56), ("rtt_us", 68), ("retrans_total", 100), ("notsent_bytes", 144))
    return {key: struct.unpack_from("=I", info, offset)[0] for key, offset in offsets if len(info) >= offset + 4}
  except (AttributeError, OSError, TypeError, ValueError, struct.error):
    return {}


def _tcp_fields(info, prefix):
  return "".join(f" | {prefix}_rtt_ms={value / 1000:.2f}" if key == "rtt_us" else f" | {prefix}_{key}={value}"
                 for key, value in info.items())


def _state_tcp_fields(writer):
  return _tcp_fields(_state_tcp_info(writer), "state_tcp")


def next_state_slot(scheduled, started, hz):
  # Keep a stable phase through small scheduler delays. Rebase after a late
  # wakeup or blocked write so missed slots never create a catch-up burst.
  period = 1.0 / max(hz, 1)
  return (scheduled if abs(started - scheduled) < period / 2 else started) + period


async def wait_for_control_progress(task, started, timeout_s, grace_s, progressing, stage, *, address_changed=None):
  since = started
  for window in range(SESSION.control_grace_windows + 1):
    while True:
      remaining = max(0.0, started + timeout_s - time.monotonic())
      delay = min(remaining, POLL.address_interval_s) if address_changed is not None else remaining
      done, _ = await asyncio.wait({task}, timeout=delay)
      if done:
        return task.result()
      if address_changed is not None and address_changed() and (progressing is None or not progressing(since)):
        raise ConnectionError(f"Wi-Fi IPv4 changed during {stage}")
      if delay >= remaining:
        break
    if window == SESSION.control_grace_windows or progressing is None or not progressing(since):
      break
    # Keep one framed operation. A second extension requires new peer progress
    # after this check, even if the last observation is still considered fresh.
    since = time.monotonic()
    timeout_s += grace_s
    flog(f"[CLUSTER_H264_CONTROL_GRACE] stage={stage} | grace_s={grace_s:g} | window={window + 1}")
  raise TimeoutError(f"{stage} stalled for {timeout_s:g} seconds")


async def drain_state(writer, *, on_backpressure=None, peer_progress=None, address_changed=None):
  """Wait on one write without queuing obsolete states or resetting video."""
  started = time.monotonic()
  pending = asyncio.create_task(writer.drain())
  try:
    done, _ = await asyncio.wait({pending}, timeout=STATE.drain_warn_s)
    if not done:
      if on_backpressure is not None:
        on_backpressure(time.monotonic())
      flog(f"[CLUSTER_H264_STATE_BACKPRESSURE] action=keep_video | queued_bytes={writer.transport.get_write_buffer_size()}"
           + _state_tcp_fields(writer))
      await wait_for_control_progress(pending, started, STATE.drain_timeout_s, STATE.drain_grace_s, peer_progress, "Scene TCP write",
                                      address_changed=address_changed)
      flog(f"[CLUSTER_H264_STATE_RECOVERED] wait_ms={(time.monotonic() - started) * 1000:.1f} | next=latest_state"
           + _state_tcp_fields(writer))
    else:
      pending.result()  # Propagate an actual socket failure immediately.
    return time.monotonic() - started
  finally:
    if not pending.done():
      pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)


def publish_status(address):
  try:
    write_network_status(address)
  except OSError as error:
    flog(f"[CLUSTER_NETWORK_WARN] Cannot publish H.264 connection status: {error}")


def camera_clock_ns():
  # Native camera EOF timestamps use CLOCK_BOOTTIME, which includes suspend.
  if hasattr(time, "CLOCK_BOOTTIME"):
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
  return time.monotonic_ns()


def _plain(value, precision=3):
  # Metres at millimetre precision and HUD values at 0.001 are below visible
  # resolution. Avoid transmitting full float64 decimal strings at 20 Hz.
  if isinstance(value, dict):
    return {key: _plain(item, precision) for key, item in value.items()}
  if isinstance(value, (list, tuple)):
    # Model coordinates are homogeneous Python float lists. Round these
    # without repeating all recursive type checks for every point.
    if value and all(type(item) is float for item in value):
      return [round(item, precision) for item in value]
    return [_plain(item, precision) for item in value]
  if hasattr(value, "tolist"):
    return _plain(value.tolist(), precision)
  if isinstance(value, float):
    return round(value, precision)
  return value


def scene_snapshot(config, models, health, degraded=False):
  """Build plain scene data; pack_scene validates it once before transmission."""
  valid, hud, path = models.get_render_data()
  hud = _plain(hud)
  hud.pop("atc", None)  # Do not forward a legacy nested HUD object.
  if not getattr(config, "show_tbt", True) and "navdy_connected" in hud:
    hud = {key: value for key, value in hud.items() if not key.startswith("navdy_")}
  # Keep the HUD wire values numeric for older receivers. They ignore optional top-level metadata.
  current_road = hud.pop("navdy_current_road", "")
  arrival = hud.get("navdy_arrival_time")
  if type(arrival) is int and 0 < arrival <= 0xFFFFFFFF:
    # Use the C4 clock and timezone that produced the ETA.
    remaining = arrival - int(time.time())  # noqa: TID251
    if remaining >= 0:
      # Retain the navigation estimate between updates. Clock subtraction
      # can otherwise oscillate across a minute boundary at the HUD rate.
      hud.setdefault("navdy_remaining_seconds", remaining)
    with contextlib.suppress(OverflowError, OSError, ValueError):
      utc_offset = getattr(time.localtime(arrival), "tm_gmtoff", None)
      if utc_offset is not None:
        hud["navdy_utc_offset_s"] = utc_offset
  weather = hud.pop("park_weather", None)
  parked_age_ms = hud.pop("_park_car_state_age_ms", None)
  # Absence means no current gear observation. A false value confirms a
  # non-P gear; older receivers already accept scenes without the Park field.
  if hud.get("parked") is None:
    hud.pop("parked", None)
  if hud.get("parked") is True:
    utc_offset = getattr(time.localtime(), "tm_gmtoff", None)
    if utc_offset is not None:
      hud["park_utc_offset_s"] = utc_offset
    if weather is not None:
      # Older Pi receivers accept additional scalar HUD fields.
      hud.update({f"park_weather_{key}": weather.get(key) for key in SCENE.park_weather_fields})
  source_size = models.get_camera_source_size()
  scene = {
    "model_valid": bool(valid and not degraded and source_size is not None),
    "hud": hud, "path": {} if degraded else {
      key: _plain(path[key], 6 if key == "calib_transform" else 3) for key in SCENE.path_keys if key in path},
    "source_size": source_size, "is_metric": bool(config.is_metric),
    "rotate_180": bool(config.rotate_180), "camera_contrast": float(config.camera_contrast),
    "model_age_ms": health.get("model_age_ms"),
    "car_state_age_ms": parked_age_ms if parked_age_ms is not None else health.get("car_state_age_ms"),
    "state_created_mono_ns": time.monotonic_ns(),
  }
  if current_road and all(hud.get(k) is True for k in ("navdy_connected", "navdy_active", "navdy_guidance_valid")):
    scene["tbt_current_road"] = current_road
  return scene


def invalid_scene_fallback(scene):
  """Keep current usable HUD fields, never publish rejected model geometry.

  This is a local producer recovery path, entered only after strict packing
  rejected a snapshot. Reuse the wire validator instead of weakening the
  protocol or rescanning normal model geometry. No previous snapshot is used.
  """
  fallback = {"model_valid": False, "hud": {}, "path": {}, "source_size": None,
              "model_age_ms": None, "car_state_age_ms": None}
  dropped = ["path"]
  if not isinstance(scene, dict):
    return fallback, dropped + ["scene"]

  # These are the only other fields produced by scene_snapshot/_states.
  # Check each against an otherwise empty scene so a rejected field cannot
  # remove valid current display options or poison another field's check.
  for key in ("source_size", "is_metric", "rotate_180", "camera_contrast", "state_created_mono_ns",
              "video_frame_id", "video_timestamp_eof", "state_seq", "model_age_ms", "car_state_age_ms"):
    if key not in scene:
      continue
    value = scene[key]
    try:
      if key.endswith("_age_ms") and value is not None and (
          type(value) not in (int, float) or not 0 <= value <= 1e30 or not math.isfinite(value)):
        raise ValueError("Invalid source age")
      if key == "camera_contrast" and (type(value) not in (int, float) or not IMAGE.min_contrast <= value <= IMAGE.max_contrast):
        raise ValueError("Invalid camera contrast")
      if key in ("state_created_mono_ns", "video_frame_id", "video_timestamp_eof", "state_seq") and value is not None and (
          type(value) is not int or not 0 <= value <= 1e30):
        raise ValueError("Invalid source identifier")
      validate_scene({"model_valid": False, "hud": {}, "path": {}, key: value})
    except ValueError:
      dropped.append(key)
    else:
      fallback[key] = value

  hud = scene.get("hud")
  if isinstance(hud, dict):
    for index, (key, value) in enumerate(hud.items()):
      if index >= 96:
        dropped.append("hud.remaining_fields")
        break
      try:
        validate_scene({"model_valid": False, "hud": {key: value}, "path": {}})
      except ValueError:
        # TPMS is one field: omit all four readings rather than inventing
        # replacement tyre pressures for any rejected sample.
        dropped.append("hud." + str(key)[:96])
      else:
        fallback["hud"][key] = value
  else:
    dropped.append("hud")
  return fallback, dropped


async def read_control(reader, budget_s=SESSION.control_read_timeout_s):
  async def read():
    kind, sequence, size = unpack_control_header(await reader.readexactly(CONTROL.header.size))
    return kind, sequence, decode_payload(await reader.readexactly(size), kind=kind)
  return await asyncio.wait_for(read(), budget_s)


def _receiver_timing_fields(offer):
  uptime, age = offer.get("pi_uptime_s"), offer.get("pi_h264_age_s")
  if type(uptime) is int and type(age) is int and 0 <= age <= uptime < 2**32:
    return f" | pi_uptime_s={uptime} | pi_h264_age_s={age}"
  return ""


async def read_initial_offer(reader):
  started = time.monotonic()
  message = await read_control(reader, budget_s=SESSION.initial_offer_timeout_s)
  if message[0] == KIND.prepare:
    if message[2] != {"phase": "scene"}:
      raise ValueError("Invalid H.264 scene preparation declaration")
    remaining = SESSION.scene_preparation_timeout_s - (time.monotonic() - started)
    if remaining <= 0:
      raise TimeoutError("H.264 scene preparation deadline exceeded")
    flog(f"[CLUSTER_H264_PREPARE] phase=scene | remaining_s={remaining:.1f}")
    # A single negotiated declaration can extend cold setup, never a live
    # stream or an indefinitely renewed heartbeat. A second PREPARE is invalid.
    try:
      message = await read_control(reader, budget_s=remaining)
    except TimeoutError as error:
      raise TimeoutError(f"Pi scene preparation exceeded {SESSION.scene_preparation_timeout_s:g} second startup deadline") from error
  return message


async def write_control(writer, kind, payload, sequence=0, budget_s=SESSION.control_write_timeout_s):
  writer.write(pack_control(kind, payload, sequence))
  await asyncio.wait_for(writer.drain(), budget_s)


def create_camera_stream(offer_sdp):
  # Load the native WebRTC binding only when constructing a stream.
  from openpilot.selfdrive.addon.cluster.hdmi_display.network_h264_stream import ClusterH264Stream
  from openpilot.cereal import messaging
  from openpilot.system.webrtc.device.video import LiveStreamVideoStreamTrack

  class CameraTrack(LiveStreamVideoStreamTrack):
    def __init__(self):
      self.video_frames = self.video_bytes = self.resyncs = 0
      self.video_frame_id = self.video_timestamp_eof = None
      self.encoder_queue_age_s = 0.0
      self.last_video_at = None
      self.last_submitted_idr_at = None
      self._source_last_input_at = None
      self._source_last_publish_ns = None
      self._source_window = self._new_source_window()
      self._encode_id = None
      self._ready = False
      self._header = b""
      self._keyframe_at = None
      self._keyframe_requested_ns = None
      self._deferred_keyframe_ns = None
      self.keyframe_requests = self.keyframe_coalesced = self.keyframe_deferred = 0
      self.keyframe_deferred_satisfied = 0
      self._loop = asyncio.get_running_loop()
      self._loop_thread = threading.get_ident()
      self._request_lock = threading.Lock()
      self._request_scheduled = False
      self._stopped = False
      super().__init__("road")

    @staticmethod
    def _new_source_window():
      return {
        "source_input_frames": 0, "source_seq_gaps": 0, "source_stale_frames": 0, "source_idr_wait_frames": 0,
        "source_input_gap_max_ms": None, "source_capture_gap_max_ms": None,
        "source_publish_gap_max_ms": None, "source_publish_to_track_max_ms": None,
        "source_capture_to_publish_max_ms": None,
      }

    def take_source_status_fields(self, now):
      # Report from the state loop so an idle camera recv() cannot hide the
      # gap. Reset window counters without forgetting the arrival baseline.
      window, self._source_window = self._source_window, self._new_source_window()
      window["source_input_age_ms"] = None if self._source_last_input_at is None else (now - self._source_last_input_at) * 1000
      fields = []
      for key, value in window.items():
        if value is None:
          value = "n/a"
        elif isinstance(value, float):
          value = f"{value:.1f}"
        fields.append(f" | {key}={value}")
      return "".join(fields)

    def request_keyframe(self):
      # Native PLI callbacks run outside asyncio. Params.put(block=False)
      # releases the GIL and updates a shared C++ future, so it must not race
      # the loop's feedback, IDR acknowledgement or shutdown writes.
      if threading.get_ident() == self._loop_thread:
        self._request_keyframe_on_loop()
        return
      with self._request_lock:
        if self._stopped or self._request_scheduled:
          return
        self._request_scheduled = True
      try:
        self._loop.call_soon_threadsafe(self._request_keyframe_on_loop)
      except RuntimeError:  # A late native callback after the loop closed.
        with self._request_lock:
          self._request_scheduled = False

    def _request_keyframe_on_loop(self):
      with self._request_lock:
        self._request_scheduled = False
        if self._stopped:
          return
      now = time.monotonic()
      requested_ns = camera_clock_ns()
      if self._keyframe_at is not None and now - self._keyframe_at < VIDEO.keyframe_request_interval_s:
        self.keyframe_coalesced += 1
        # Use the camera EOF clock so a buffered IDR cannot satisfy a newer PLI.
        if self._keyframe_requested_ns is None and self._deferred_keyframe_ns is None:
          self.keyframe_deferred += 1
        self._deferred_keyframe_ns = requested_ns
        return
      if self._deferred_keyframe_ns is not None:
        self._deferred_keyframe_ns = requested_ns
      self._write_keyframe_request(now, requested_ns)

    def _write_keyframe_request(self, now, requested_ns):
      self._keyframe_requested_ns = requested_ns
      self._keyframe_at = now
      self.keyframe_requests += 1
      super().request_keyframe()

    def note_video_submission(self, submitted_idr):
      if submitted_idr:
        self.last_submitted_idr_at = self.last_video_at
      deferred_ns = self._deferred_keyframe_ns
      if deferred_ns is None or self._stopped:
        return
      if submitted_idr and self._packet_eof_ns is not None and deferred_ns < self._packet_eof_ns:
        if self._packet_request_ns is None and self._keyframe_requested_ns is None:
          self.keyframe_deferred_satisfied += 1
        self._deferred_keyframe_ns = None
        return
      if self._packet_request_ns is not None:
        # Without a usable EOF, honor a submitted IDR from a real request.
        # Any PLI received after that write still needs a fresh IDR.
        if submitted_idr and self._packet_eof_ns is None and deferred_ns <= self._packet_request_ns:
          self._deferred_keyframe_ns = None
          return
        self.keyframe_deferred += 1
      now = time.monotonic()
      if self._keyframe_requested_ns is None and (self._keyframe_at is None or now - self._keyframe_at >= VIDEO.keyframe_request_interval_s):
        self._write_keyframe_request(now, camera_clock_ns())

    def request_recovery(self):
      # A decoder/network error at the receiver does not invalidate the
      # encoder's local reference chain. Keep sending until the fresh IDR
      # arrives; only an actual source gap/stale frame gates _ready below.
      self.resyncs += 1
      self.request_keyframe()

    def stop(self):
      with self._request_lock:
        self._stopped = True
      self._deferred_keyframe_ns = None
      super().stop()
      if self._keyframe_requested_ns is not None:
        # The encoder reads this shared flag on every frame. Disconnecting
        # before an IDR arrives must not leave all livestreams forcing IDRs.
        self.params.put("LivestreamRequestKeyframe", False, block=False)
        self._keyframe_requested_ns = None

    def _make_sock(self, camera_type):
      # Encoded P frames form a reference chain; conflate=True would silently
      # discard references when the event loop is delayed.
      return messaging.sub_sock(self.camera_to_sock_mapping[camera_type], conflate=False)

    def _build_frame_data(self, msg):
      data = getattr(msg, msg.which())
      self.video_frame_id = int(data.idx.frameId)
      self.video_timestamp_eof = int(data.idx.timestampEof)
      # VideoEncoder's native MessageBuilder stamps this event with BOOTTIME.
      self._current_publish_ns = getattr(msg, "logMonoTime", None)
      self._current_encode_id = int(data.idx.encodeId)
      self._current_keyframe = bool(data.idx.flags & 0x8)
      if data.header:
        self._header = bytes(data.header)
      return (self._header if self._current_keyframe else b"") + bytes(data.data)

    def _record_source_publish_timing(self, received_ns, previous_eof, encode_gap):
      published_ns = self._current_publish_ns
      captured_ns = self.video_timestamp_eof or 0
      last_publish_ns = self._source_last_publish_ns
      if (type(published_ns) is not int or not 0 < captured_ns <= published_ns <= received_ns
          or (previous_eof and captured_ns < previous_eof)
          or (last_publish_ns is not None and published_ns < last_publish_ns)):
        self._source_last_publish_ns = None
        return
      self._source_last_publish_ns = published_ns
      window = self._source_window
      capture_to_publish_ms = (published_ns - captured_ns) / 1e6
      publish_to_track_ms = (received_ns - published_ns) / 1e6
      window["source_capture_to_publish_max_ms"] = max(window["source_capture_to_publish_max_ms"] or 0.0, capture_to_publish_ms)
      window["source_publish_to_track_max_ms"] = max(window["source_publish_to_track_max_ms"] or 0.0, publish_to_track_ms)
      if last_publish_ns is not None and not encode_gap:
        publish_gap_ms = (published_ns - last_publish_ns) / 1e6
        window["source_publish_gap_max_ms"] = max(window["source_publish_gap_max_ms"] or 0.0, publish_gap_ms)

    async def recv(self):
      while True:
        previous_eof = self.video_timestamp_eof
        packet = await super().recv()
        now = time.monotonic()
        gap = self._encode_id is not None and self._current_encode_id != self._encode_id + 1
        self._encode_id = self._current_encode_id
        captured_ns = self.video_timestamp_eof or 0
        received_ns = camera_clock_ns() if captured_ns else 0
        stale = captured_ns and received_ns - captured_ns > 250_000_000
        published_ns = self._current_publish_ns
        self.encoder_queue_age_s = ((received_ns - published_ns) / 1e9
                                    if type(published_ns) is int and 0 < published_ns <= received_ns else 0.0)
        self._record_source_publish_timing(received_ns, previous_eof, gap)
        window = self._source_window
        window["source_input_frames"] += 1
        window["source_seq_gaps"] += gap
        window["source_stale_frames"] += bool(stale)
        if self._source_last_input_at is not None:
          arrival_gap_ms = (now - self._source_last_input_at) * 1000
          window["source_input_gap_max_ms"] = max(window["source_input_gap_max_ms"] or 0.0, arrival_gap_ms)
        self._source_last_input_at = now
        if previous_eof and captured_ns > previous_eof:
          capture_gap_ms = (captured_ns - previous_eof) / 1e6
          window["source_capture_gap_max_ms"] = max(window["source_capture_gap_max_ms"] or 0.0, capture_gap_ms)
        if gap or stale:
          self._ready = False
          self.resyncs += 1
        if not self._ready:
          if not self._current_keyframe or not self._header or stale:
            # A stale frame can also lack an IDR, but it would be rejected
            # even if it were a keyframe. Count it under staleness only.
            window["source_idr_wait_frames"] += not stale
            if self._keyframe_at is None or now - self._keyframe_at >= VIDEO.keyframe_request_interval_s:
              self.request_keyframe()
            await asyncio.sleep(0)
            continue
          self._ready = True
        self._packet_eof_ns = captured_ns if 0 < captured_ns <= received_ns else None
        self._packet_request_ns = self._keyframe_requested_ns if self._current_keyframe else None
        if self._packet_request_ns is not None:
          # The base track acknowledges each IDR request exactly once.
          # Native submission is checked separately by the sender.
          self._keyframe_requested_ns = None
        self.video_frames += 1
        self.video_bytes += len(bytes(packet))
        self.last_video_at = now
        return packet

  track = CameraTrack()
  try:
    stream = ClusterH264Stream(offer_sdp, track)
  except BaseException:
    track.stop()
    raise
  return stream, track


class H264NetworkServer(asyncio.DatagramProtocol):
  def __init__(self, config, models, stream_factory=create_camera_stream):
    self.config, self.models, self.stream_factory = config, models, stream_factory
    self.server = None
    self.discovery: asyncio.DatagramTransport | None = None
    self._probe_token: bytes | None = None
    self._probe_writer = None
    self._last_probe = None
    self._probe_arrivals: deque[tuple[int, float]] = deque(maxlen=VIDEO.probe_history)
    self._probe_receipts = deque(maxlen=VIDEO.probe_history)
    self._probe_interface = GapInterfaceSampler("wlan0", transmit=True, clock=VIDEO.probe_clock)
    self.clients = set()
    self.active = None
    self.health = {}
    self.degraded = False
    self.screen_off = False
    self.wifi_power: StreamWifiPower | None = None
    self.peer_ip = None
    self.status_updated = 0.0
    self.bitrate = ClusterBitrateController(getattr(config, "params", None))
    self.state_drain_started = None
    self.last_state_drained_at = self.last_display_report_at = None
    self.receiver_stall_at = None
    self.receiver_stall_pending = False
    self._bitrate_sample_requested = asyncio.Event()

  async def start(self):
    publish_cluster_connection("network", False)
    self.server = await asyncio.start_server(self._client, self.config.network_bind_host, self.config.network_port,
                                             limit=128 * 1024)
    listener = next((sock for sock in self.server.sockets if sock.family == socket.AF_INET), None)
    if listener is not None:
      address = listener.getsockname()
      try:
        self.discovery, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: self, local_addr=address, family=socket.AF_INET)
      except OSError as exc:
        flog(f"[CLUSTER_NETWORK_DISCOVERY] UDP unavailable on port {address[1]}, keeping TCP listener: {exc}")
    endpoint = f"{self.config.network_bind_host}:{self.config.network_port}"
    flog(f"[CLUSTER_NETWORK_LISTEN] codec=h264 | transport=webrtc | signaling={endpoint} | discovery_udp={int(self.discovery is not None)}")

  def datagram_received(self, data, addr):
    if self.discovery is None:
      return
    if self.active is not None:
      # Broadcast discovery stays silent while connected. Echo only an
      # exact, session-bound unicast probe from the connected Pi.
      size = len(GAP_PROBE.query)
      if (self._probe_token is not None and addr[0] == self.peer_ip
          and len(data) == size + GAP_PROBE.token_bytes + GAP_PROBE.serial_bytes and data.startswith(GAP_PROBE.query)
          and secrets.compare_digest(data[size:-GAP_PROBE.serial_bytes], self._probe_token)):
        # Delayed queries can arrive together. Record them before the echo
        # rate limit so a suppressed reply is distinguishable from no query.
        serial = int.from_bytes(data[-GAP_PROBE.serial_bytes:], "big")
        received_at = VIDEO.probe_clock()
        self._probe_arrivals.append((serial, received_at))
        now = time.monotonic()
        if self._last_probe is None or now - self._last_probe >= GAP_PROBE.min_interval_s:
          self._last_probe = now
          try:
            self.discovery.sendto(GAP_PROBE.reply + data[size:], addr)
          except OSError:
            submitted = False
          else:
            submitted = True
          # Save the TCP state alongside this exact query. The eventual
          # feedback report may arrive long after both paths have recovered.
          tcp = _state_tcp_info(self._probe_writer) if self._probe_writer is not None else {}
          # The power helper verifies that the active source address belongs
          # to wlan0. Exclude other interfaces and unconfirmed connections.
          wifi = self.wifi_power is not None and self.wifi_power.status in ("already_off", "disabled")
          sample = self._probe_interface.request() if wifi else None
          self._probe_receipts.append((serial, received_at, submitted, tcp, sample))
      return
    reply = discovery_reply(data)
    if reply is not None:
      self.discovery.sendto(reply, addr)

  def _probe_group_fields(self, payload):
    # All three attempts succeeded on the Pi. Their IDs are consecutive even
    # when the RTP pair is reordered or a repeat prevents write matching.
    first, span, gap = payload.get("gap_probe_id"), payload.get("rtp_probe_pi_span_ms"), payload.get("rtp_gap_max_ms")
    if (self._probe_token is None or payload.get("rtp_gap_probe_sent") != 3 or type(first) is not int or not 0 <= first < 2**32
        or type(span) not in (int, float) or type(gap) not in (int, float) or not 200 <= span <= gap <= 10_000):
      return []
    seen = {}
    for serial, stamp in self._probe_arrivals:
      if ((serial - first) & 0xffffffff) < 3:
        seen.setdefault(serial, stamp)
    echoed = {serial for serial, _, submitted, _, _ in self._probe_receipts if submitted and serial in seen}
    fields = [f"rtp_probe_pi_span_ms={span:.2f}", f"rtp_probe_c4_seen={len(seen)}", f"rtp_probe_c4_echoes={len(echoed)}"]
    if len(seen) == 3:
      fields.append(f"rtp_probe_c4_span_ms={(max(seen.values()) - min(seen.values())) * 1000:.2f}")
    return fields

  def _probe_window(self, serial, start, until, tcp, first):
    # Three successful sends in this gap make serial+2 the last query. Only
    # compare counters if it reached this connection before media resumed.
    last_id = (serial + 2) & 0xffffffff
    for probe_id, end, _, end_tcp, sample in self._probe_receipts:
      if probe_id != last_id or not start + 0.1 <= end <= until:
        continue
      fields = ""
      if "retrans_total" in tcp and "retrans_total" in end_tcp:
        delta = (end_tcp["retrans_total"] - tcp["retrans_total"]) & 0xffffffff
        if delta < 2**31:
          fields = f" | rtp_probe_tcp_span_ms={(end - start) * 1000:.2f} | rtp_probe_tcp_retrans_delta={delta}"
      if first is not None and sample is not None:
        changes = self._probe_interface.delta(first, sample, until)
        fields += "".join(f" | rtp_c4_tx_{key}={value}" for key, value in changes.items())
      return fields
    return ""

  def _probe_fields(self, payload, match_writes):
    # C4 write -> Pi reception -> Pi wait -> C4 probe reception. Subtract
    # only the Pi-local wait. No wall clock sync or timely echo is required.
    serial, delay = payload.get("gap_probe_id"), payload.get("gap_probe_delay_ms")
    if type(serial) is not int or type(delay) not in (float, int) or not 0 <= delay <= 10_000:
      return None
    for probe_id, received_at, submitted, tcp, first in self._probe_receipts:
      if serial == probe_id:
        total = match_writes(payload["gap_packets"], end_at=received_at)
        if total is not None and 0 <= total - delay <= 10_000:
          kernel = payload.get("rtp_gap_kernel_ms")
          fields = _tcp_fields(tcp, "rtp_probe_tcp")
          if payload.get("rtp_gap_probe_sent") == 3 and type(kernel) in (int, float) and 0 < kernel <= 10_000:
            # The previous write is a conservative lower bound for the start
            # of the Pi kernel interval on the C4 clock.
            until = received_at + (kernel - total - 5) / 1000
            fields += self._probe_window(serial, received_at, until, tcp, first)
          return (f"rtp_preprobe_path_ms={total - delay:.2f} | rtp_gap_probe_delay_ms={delay:.2f}"
                  + f" | rtp_probe_echo_submitted={int(submitted)}" + fields)
        break
    return None

  async def close(self):
    record_shutdown_stage("network_close_begin")
    server, self.server = self.server, None
    try:
      if self.discovery is not None:
        self.discovery.close()
        self.discovery = None
      if server is not None:
        server.close()
      tasks = list(self.clients)
      for task in tasks:
        task.cancel()
      if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
      # Python 3.12 Server.wait_closed also waits for client transports. Cancel
      # negotiations first; otherwise shutdown would wait their full budget.
      if server is not None:
        await server.wait_closed()
    finally:
      self.bitrate.close()
      publish_status(None)
    record_shutdown_stage("network_close_end")

  def _receiver_stalled(self, now):
    return self.receiver_stall_at is not None and 0 <= now - self.receiver_stall_at <= VIDEO.receiver_stall_feedback_ttl_s

  def _state_hz(self):
    # Speed and projected geometry share this cadence. Congestion is handled
    # by video pacing/bitrate and scene compression, never by decimating them.
    return min(self.config.fps, STATE.idle_hz if self.degraded or self.screen_off else STATE.driving_hz)

  def _shared_stall_active(self, now, rtp_stall, payload):
    # A video_stale request can precede the regular display report by up to
    # one second. Require the same freeze to advance on both clocks, even
    # when the local TCP buffer kept accepting writes during the outage.
    freeze = self.bitrate.delivery_freeze
    if rtp_stall is None or freeze is None or freeze.at != now or not freeze.shared or self.bitrate.disabled:
      return False
    started, video_age_ms = rtp_stall
    elapsed_ms = (now - started) * 1000
    state_age_ms = payload.get("state_age_ms")
    age_delta_ms = freeze.age_ms - video_age_ms
    return (type(state_age_ms) in (int, float) and 450 <= state_age_ms <= 60_000
            and 100 <= elapsed_ms <= 1100 and age_delta_ms >= 100 and abs(age_delta_ms - elapsed_ms) <= 250)

  @staticmethod
  def _protect_keyframes(stream, now):
    protect = getattr(stream, "protect_keyframes_until", None)
    if callable(protect):
      protect(now + BITRATE.shared_gap_window_s)

  def _request_bitrate_sample(self, now):
    # Notify once either the TCP drain threshold or stale Pi feedback arrives
    # second. Their overlap can end before the next regular bitrate sample.
    if (self.state_drain_started is not None and now - self.state_drain_started >= BITRATE.video_tcp_pressure_s
        and self._receiver_stalled(now)):
      self._bitrate_sample_requested.set()

  async def _network_budget(self, writer, stream):
    self.bitrate.reset_connection()
    try:
      loop = asyncio.get_running_loop()
      next_poll = loop.time() + BITRATE.sample_interval_s
      while True:
        if self.bitrate.disabled:
          await asyncio.Future()  # Stay supervised until normal cancellation.
        try:
          async with asyncio.timeout_at(next_poll):
            await self._bitrate_sample_requested.wait()
        except TimeoutError:
          regular_sample = True
        else:
          regular_sample = loop.time() >= next_poll
        self._bitrate_sample_requested.clear()
        report = None
        if regular_sample:
          next_poll = loop.time() + BITRATE.sample_interval_s
          get_reports = getattr(stream, "get_receiver_report_stats", None)
          if callable(get_reports):
            report = get_reports().get("road")

        now = time.monotonic()
        drain_age = None if self.state_drain_started is None else max(0.0, now - self.state_drain_started)
        receiver_stalled = self._receiver_stalled(now)
        queued_bytes = writer.transport.get_write_buffer_size()
        shared_pressure = (receiver_stalled and queued_bytes > 0 and drain_age is not None
                           and drain_age >= BITRATE.video_tcp_pressure_s)
        if not regular_sample and not shared_pressure:
          continue
        get_send_pressure = getattr(stream, "get_send_pressure_age", None)
        send_pressure_age = get_send_pressure(now) if callable(get_send_pressure) else None
        previous_bps = self.bitrate.current
        visible_pressure = self.bitrate.sample(now, report, queued_bytes, drain_age_s=drain_age, send_pressure_age_s=send_pressure_age,
                                               receiver_stalled=receiver_stalled, receiver_stall_observed=self.receiver_stall_pending,
                                               degraded=self.degraded)
        # RTP can keep arriving while missing packets prevent picture assembly.
        # On a confirmed cut for repeated decode stalls, use part of the freed
        # bandwidth for the existing bounded SPS/PPS copy on upcoming IDRs.
        active = not self.degraded and not self.screen_off and not self.bitrate.disabled
        if active and visible_pressure and self.bitrate.recovery_blocked == "decode_stall_rtcp_loss" and self.bitrate.current < previous_bps:
          self._protect_keyframes(stream, now)
        self.receiver_stall_pending = False
    except Exception as error:
      # An auxiliary tuning failure cannot end FIRST_COMPLETED and tear down
      # healthy media. The connection's normal control/video watchdogs remain.
      flog(f"[CLUSTER_H264_BITRATE] action=suspend | reason={type(error).__name__}")
      await asyncio.Future()
    finally:
      # Keep a reduced rate across reconnects instead of immediately refilling
      # the same congested link at 5 Mbps. Fresh reports are required to raise it.
      self.bitrate.reset_connection()

  def _rtcp_peer_progress(self, since, now):
    stamp = self.bitrate.report_at
    return (self.bitrate.report_samples >= 2 and stamp is not None
            and since < stamp <= now and now - stamp <= BITRATE.report_max_age_s)

  def _feedback_peer_progress(self, since):
    now = time.monotonic()
    stamp = self.last_state_drained_at
    return (self._rtcp_peer_progress(since, now) and stamp is not None
            and since < stamp <= now and now - stamp <= BITRATE.report_max_age_s)

  def _state_peer_progress(self, since):
    now = time.monotonic()
    stamp = self.last_display_report_at
    display_progress = stamp is not None and since < stamp <= now and now - stamp <= BITRATE.report_max_age_s
    return display_progress or self._rtcp_peer_progress(since, now)

  async def _read_feedback(self, reader):
    started = time.monotonic()
    packet = asyncio.create_task(read_control(reader, budget_s=None))
    try:
      return await wait_for_control_progress(packet, started, SESSION.feedback_timeout_s, SESSION.feedback_grace_s,
                                             self._feedback_peer_progress, "Pi TCP feedback")
    except BaseException:
      packet.cancel()
      await asyncio.gather(packet, return_exceptions=True)
      raise

  async def _feedback(self, reader, track, stream=None):
    last_keyframe_request = None
    visible_decode_at = None
    rtp_stall = None
    while True:
      kind, _sequence, payload = await self._read_feedback(reader)
      if kind != KIND.feedback:
        raise ValueError("Expected H.264 receiver feedback")
      self.screen_off = payload.get("screen_off") is True
      video_age_ms = payload.get("video_age_ms")
      decoded_fps = payload.get("decoded_fps")
      decode_progress = (type(decoded_fps) in (int, float) and 0 < decoded_fps <= 1e9
                         and type(video_age_ms) in (int, float) and 0 <= video_age_ms < VIDEO.receiver_stall_min_ms)
      if self.screen_off or decode_progress:
        self.receiver_stall_at = None
      hidden_fps = payload.get("hidden_camera_fps")
      camera_fps = payload.get("camera_display_fps")
      if self.wifi_power is not None and (self.screen_off or "camera_display_fps" in payload):
        self.wifi_power.update(not self.screen_off and hidden_fps == 0 and not payload.get("camera_view_hidden")
                               and not payload.get("park_page_visible"))
      if self.screen_off or self.degraded or (type(hidden_fps) in (int, float) and hidden_fps > 0):
        visible_decode_at = None
        rtp_stall = None
        self.bitrate.clear_decode_stalls()
      elif (decode_progress and payload.get("screen_off") is False and type(hidden_fps) in (int, float) and hidden_fps == 0
            and type(camera_fps) in (int, float) and 0 < camera_fps <= 1e9):
        visible_decode_at = time.monotonic()
      # Transport negotiation alone does not confirm the Pi is showing its HUD.
      # Recovery requests can arrive between regular display reports.
      if "display_fps" in payload or self.screen_off:
        display_fps = payload.get("display_fps")
        displaying = (not self.screen_off and type(payload.get("state_stale")) is bool
                      and type(display_fps) in (int, float) and 0 < display_fps <= 1e9)
        # During a slow scene write the Pi can still report live display
        # frames, even though it has already expired its previous HUD state.
        self.last_display_report_at = time.monotonic() if displaying else None
        connected = displaying and not payload["state_stale"]
        publish_cluster_connection("network", connected)
      recovery_requested = payload.get("keyframe_request") is True
      now = time.monotonic()
      recovery_reason = payload.get("recovery_reason")
      fresh_stall = False
      wait_for_rtp = False
      if recovery_requested:
        if recovery_reason == "video_stale":
          # One outage can ask for an IDR every half second. Count a new stall
          # only after the Pi has displayed a fresh camera frame in between.
          if (not self.screen_off and type(video_age_ms) in (int, float)
              and VIDEO.receiver_stall_min_ms <= video_age_ms <= VIDEO.receiver_stall_max_ms):
            self.receiver_stall_at = now
            self.receiver_stall_pending = True
            self._request_bitrate_sample(now)
            fresh_stall = visible_decode_at is not None and 0 <= now - visible_decode_at <= BITRATE.report_max_age_s
          visible_decode_at = None
        # A new IDR adds a large burst while RTP is silent. A recently
        # submitted IDR already covers this gap. Request again when packets
        # resume without decoded pictures, or when the sender has no fresh IDR.
        rtp_age_ms = payload.get("latest_rtp_age_ms")
        idr_at = getattr(track, "last_submitted_idr_at", None)
        rtp_quiet = (recovery_reason == "video_stale" and type(rtp_age_ms) in (int, float)
                     and VIDEO.receiver_stall_min_ms <= rtp_age_ms <= 10_000)
        if not rtp_quiet:
          rtp_stall = None
        wait_for_rtp = (rtp_quiet and type(idr_at) in (int, float) and 0 <= (now - idr_at) * 1000 <= VIDEO.receiver_stall_min_ms)
        if not wait_for_rtp and (last_keyframe_request is None or now - last_keyframe_request >= 0.5):
          resync = getattr(track, "request_recovery", None)
          if callable(resync):
            resync()
            last_keyframe_request = now
            flog("[CLUSTER_H264_RECOVERY] Pi requested a fresh IDR; preserving the live source reference chain.")
      # Only bounded scalar telemetry is accepted; no vehicle messages/params
      # are published from a receiver's input.
      fields = []
      if stream is not None and "gap_start_pts" in payload and "gap_end_pts" in payload:
        pair = stream.gap_submission_times(payload["gap_start_pts"], payload["gap_end_pts"])
        if pair is not None:
          fields.extend((f"rtp_submit_gap_ms={pair[0]:.2f}", f"rtp_submit_call_max_ms={pair[1]:.2f}"))
      match_writes = getattr(stream, "gap_packet_write_ms", None)
      writes = None
      if self.wifi_power is not None:
        fields.append(f"c4_wifi_ps={self.wifi_power.status}")
        if "camera_display_fps" in payload:
          fields.extend(self.wifi_power.radio_fields())
      fields.extend(self._probe_group_fields(payload))
      if "gap_packets" in payload and callable(match_writes):
        edges = payload["gap_packets"]
        elapsed = match_writes(edges)
        if isinstance(elapsed, (float, int)):
          fields.append(f"rtp_gap_write_ms={elapsed:.2f}")
          # Only the native write history can validate both packet identities.
          # Use elapsed time on C4, without comparing clocks across devices.
          step = payload.get("rtp_gap_seq_step")
          if (type(step) is int and 0 < step < 0x8000 and (edges[2] - edges[0]) & 0xffff == step
              and (0 <= elapsed <= BITRATE.shared_gap_write_max_ms if step == 1 else payload.get("camera_stalls_500ms"))):
            age_ms = match_writes(edges, end_at=VIDEO.probe_clock())
            if isinstance(age_ms, (float, int)) and 0 <= age_ms <= 60_000:
              fields.append(f"rtp_gap_write_age_ms={age_ms:.2f}")
              writes = elapsed, age_ms
          # Compare writes at the two gap edges with the sender's rolling peak.
          match_burst = getattr(stream, "gap_packet_burst", None)
          burst = match_burst(payload["gap_packets"]) if callable(match_burst) else None
          if isinstance(burst, tuple):
            fields.append(f"rtp_gap_prev_1ms={burst[0]} | rtp_gap_next_1ms={burst[1]}")
          probe_fields = self._probe_fields(payload, match_writes)
          if probe_fields is not None:
            fields.append(probe_fields)
      if not recovery_requested and not self.degraded and "camera_display_fps" in payload:
        count = self.bitrate.note_delivery_report(now, payload, writes=writes)
        pressure = "video_and_state_stalled" if self._shared_stall_active(now, rtp_stall, payload) else None
        rtp_stall = None
        if count:
          fields.append(f"rtp_shared_gaps={count}")
          # A single confirmed half-second gap below the normal floor is
          # sufficient to protect the next small keyframe headers.
          stalls = payload.get("camera_stalls_500ms")
          if (self.bitrate.current < BITRATE.minimum_bps and type(stalls) in (int, float) and 1 <= stalls <= 120
              and payload["camera_display_gap_max_ms"] >= 500):
            pressure = "shared_gap_low_bandwidth"
        if pressure or count >= 2:
          self._protect_keyframes(stream, now)
        if pressure:
          fields.append(f"state_pressure={pressure}")
        fields.append(f"state_target_hz={self._state_hz()}")
      if recovery_requested and recovery_reason in ("video_stale", "video_startup", "decoder_error"):
        fields.append(f"recovery_reason={recovery_reason}")
        if wait_for_rtp:
          fields.append("idr_action=wait_for_rtp")
        for key, maximum in (("decode_age_ms", 60_000), ("latest_rtp_age_ms", 10_000)):
          value = payload.get(key)
          if type(value) in (float, int) and 0 <= value <= maximum:
            fields.append(f"{key}={value:.2f}")
        # Read the last usable frame time from our track, on the C4 clock.
        track_at = getattr(track, "last_video_at", None)
        if track_at is not None and type(track_at) in (float, int) and 0 <= track_at <= now:
          track_age_ms = (now - track_at) * 1000
          fields.append(f"video_track_age_ms={track_age_ms:.2f}")
          rtp_age_ms = payload.get("latest_rtp_age_ms")
          if (payload.get("screen_off") is False and track_age_ms <= VIDEO.decoder_media_max_age_ms
              and type(rtp_age_ms) in (int, float) and 0 <= rtp_age_ms <= VIDEO.decoder_media_max_age_ms):
            if recovery_reason == "decoder_error":
              self.bitrate.note_decoder_error(now, payload.get("decoder_errors"))
            elif fresh_stall:
              decode_age_ms = payload.get("decode_age_ms")
              if type(decode_age_ms) in (int, float) and VIDEO.receiver_stall_min_ms <= decode_age_ms <= VIDEO.receiver_stall_max_ms:
                self.bitrate.note_decode_stall(now)
          elif (fresh_stall and rtp_quiet and rtp_age_ms <= VIDEO.receiver_stall_max_ms
                and payload.get("screen_off") is False and track_age_ms <= VIDEO.decoder_media_max_age_ms):
            rtp_stall = now, video_age_ms
      # RSSI is the only signed receiver metric.
      signal_dbm = payload.get("pi_wifi_signal_dbm")
      if type(signal_dbm) is int and -150 <= signal_dbm < 0:
        fields.append(f"pi_wifi_signal_dbm={signal_dbm}")
      for key in ("video_fps", "decoded_fps", "skipped_rgb", "display_fps", "camera_display_fps", "metadata_display_fps",
                  "hidden_camera_fps", "park_page_visible", "camera_view_hidden", "gpu_camera", "rgb_convert_avg_ms",
                  "rgb_dispatch_wait_avg_ms", "rgb_worker_avg_ms", "rgb_resume_wait_avg_ms",
                  "rtp_gap_max_ms", "jitter_output_gap_max_ms", "jitter_marker_frames", "jitter_nack_retries", "jitter_nack_suppressed",
                  "jitter_late_discards", "jitter_broken_references",
                  "jitter_drained_frames", "jitter_deadline_releases", "jitter_burst_releases", "jitter_history_releases", "jitter_unrequested_releases",
                  "jitter_idr_nacks", "jitter_newer_idrs", "jitter_slice_nacks", "jitter_slice_fills",
                  "rtp_contiguous_gap_max_ms",
                  "rtp_gap_seq_step", "rtp_gap_kernel_ms", "rtp_gap_kernel_end_s", "rtp_gap_socket_wait_ms", "rtp_gap_dispatch_ms", "rtp_gap_prev_wait_ms",
                  "rtp_gap_tcp_updates", "rtp_gap_tcp_max_ms", "udp_read_batch_max", "udp_rtp_timed", "udp_rtp_seen",
                  "rtp_gap_probe_sent", "rtp_gap_probe_acks", "rtp_gap_probe_min_ms", "rtp_gap_probe_first_ms", "rtp_gap_socket_drops",
                  "rtp_pi_rx_span_ms", "rtp_pi_rx_packets", "rtp_pi_rx_bytes", "rtp_pi_rx_errors", "rtp_pi_rx_dropped",
                  "decoded_gap_max_ms", "rgb_gap_max_ms", "rgb_burst_frames", "rgb_intervals", "rgb_catchup_dequeued",
                  "yuv_recovery_dequeued", "yuv_stale_skipped",
                  "render_avg_ms", "display_avg_ms", "queue_wait_avg_ms", "video_age_ms", "state_age_ms", "display_gap_max_ms",
                  "camera_display_gap_max_ms", "camera_display_age_ms", "camera_yuv_frames", "camera_rgb_frames",
                  "hud_prepare_jobs", "hud_prepared", "hud_reused",
                  "pi_resource_age_ms", "pi_system_cpu_pct", "pi_cpu_pct", "pi_gpu_pct", "pi_wifi_freq_mhz",
                  "camera_intervals", "camera_interval_sum_ms", "camera_gaps_100ms", "camera_gaps_250ms",
                  "camera_stalls_500ms", "camera_decode_to_display_max_ms", "state_gap_max_ms",
                  "camera_gap_rtp_count", "camera_gap_rtp_total_ms", "camera_gap_rtp_max_ms",
                  "camera_gap_rtp_to_decode_ms", "camera_gap_decode_to_display_ms",
                  "camera_delay_samples", "camera_extra_delay_sum_ms", "camera_extra_delay_max_ms", "camera_extra_delay_250ms", "camera_extra_delay_500ms",
                  "loop_lag_max_ms", "loop_wall_ms", "loop_cpu_ms", "loop_samples",
                  "udp_sockets", "udp_drops_total", "udp_drops_delta", "udp_rmem_bytes", "udp_rcvbuf_bytes",
                  "dropped_display", "pending_replaced_frames", "decoder_errors", "jitter_idr_resyncs", "feedback_reduced"):
        value = payload.get(key)
        if key in ("park_page_visible", "camera_view_hidden"):
          if type(value) is int and value in (0, 1):
            fields.append(f"{key}={value}")
        elif type(value) in (float, int) and 0 <= value <= 1e9:
          fields.append(f"{key}={value:.3f}" if key == "rtp_gap_kernel_end_s" else f"{key}={value:.2f}")
      flog("[CLUSTER_H264_PI_PERF] codec=h264 | transport=webrtc | " + " | ".join(fields)
           + f" | screen_off={int(self.screen_off)}")

  def _encode_state(self, frame_id, timestamp_eof, sequence, compression, dictionary):
    """Build one HUD snapshot without holding up the WebRTC send loop."""
    cpu_before = time.thread_time()
    scene = scene_snapshot(self.config, self.models, self.health, self.degraded)
    scene.update(video_frame_id=frame_id, video_timestamp_eof=timestamp_eof, state_seq=sequence)
    rejected = None
    try:
      packet = pack_scene(scene, sequence, compression=compression, dictionary=dictionary)
    except ValueError as error:
      # Keep usable HUD fields from this snapshot even if geometry is invalid.
      fallback, dropped = invalid_scene_fallback(scene)
      packet = pack_scene(fallback, sequence, compression=compression, dictionary=dictionary)
      rejected = str(error)[:160], dropped
    return packet, time.thread_time() - cpu_before, rejected

  async def _states(self, writer, track, stream, compression=None):
    address_changed = watch_wifi_address(writer.get_extra_info("socket"), "wlan0") if self.wifi_power is not None else None
    dictionary = SceneDictionary() if compression in DICTIONARY_ENCODINGS else None
    sequence, total_bytes = 0, 0
    started = time.monotonic()
    last_frames = last_video_bytes = 0
    state_frames = 0
    scheduled = started
    last_write = None
    max_write_gap = 0.0
    state_cpu = state_wall = max_drain_s = 0.0
    invalid_total = invalid_streak = 0
    last_invalid_log = None
    invalid_reported = False
    while True:
      before = time.monotonic()
      # Only one snapshot in flight per connection. The compression dictionary
      # stays ordered and a blocked TCP drain cannot queue more snapshots.
      packet, cpu, rejected = await asyncio.to_thread(self._encode_state, track.video_frame_id, track.video_timestamp_eof,
                                                      sequence, compression, dictionary)
      state_cpu += cpu
      if rejected is not None:
        error, dropped = rejected
        invalid_total += 1
        invalid_streak += 1
        if last_invalid_log is None or before - last_invalid_log >= STATE.invalid_log_interval_s:
          fields = json.dumps(dropped[:8], ensure_ascii=True, separators=(",", ":"))
          flog(f"[CLUSTER_H264_STATE_INVALID] action=omit_path_keep_video | rejected={error}"
               + f" | dropped={fields} | dropped_fields={len(dropped)} | total={invalid_total}")
          last_invalid_log = before
          invalid_reported = True
      else:
        if invalid_streak:
          if invalid_reported:
            flog(f"[CLUSTER_H264_STATE_VALID] invalid_samples={invalid_streak} | total={invalid_total} | action=resume_current_scene")
            invalid_reported = False
          invalid_streak = 0
      writer.write(packet)
      self.state_drain_started = time.monotonic()
      if last_write is not None:
        max_write_gap = max(max_write_gap, self.state_drain_started - last_write)
      last_write = self.state_drain_started
      try:
        drain_s = await drain_state(writer, on_backpressure=self._request_bitrate_sample, peer_progress=self._state_peer_progress,
                                    address_changed=address_changed)
        self.last_state_drained_at = time.monotonic()
        max_drain_s = max(max_drain_s, drain_s)
        if drain_s >= BITRATE.video_tcp_pressure_s and not self.degraded and not self.screen_off:
          self.bitrate.note_state_pressure(self.last_state_drained_at)
      finally:
        self.state_drain_started = None
      sequence = (sequence + 1) & 0xFFFFFFFF
      state_frames += 1
      total_bytes += len(packet)
      state_wall += time.monotonic() - before
      now = time.monotonic()
      hz = self._state_hz()
      if self.peer_ip is not None and now - self.status_updated >= 1.0:
        publish_status(self.peer_ip)
        self.status_updated = now
      if now - started >= 10:
        elapsed = now - started
        video_age = "n/a" if not track.video_timestamp_eof else f"{max(0, camera_clock_ns() - track.video_timestamp_eof) / 1e6:.1f}"
        take_source_status = getattr(track, "take_source_status_fields", None)
        source_details = take_source_status(now) if callable(take_source_status) else ""
        report_details = ""
        get_reports = getattr(stream, "get_receiver_report_stats", None)
        reports = get_reports() if callable(get_reports) else {}
        report = reports.get("road")
        if report is not None:
          report_details = (f" | rtcp_loss_pct={report.fraction_lost * 100 / 256:.2f}"
                            + f" | rtcp_packets_lost={report.packets_lost} | rtcp_jitter_ms={report.jitter / 90:.2f}")
        get_cluster_rtcp = getattr(stream, "get_cluster_rtcp_stats", None)
        cluster_rtcp = get_cluster_rtcp() if callable(get_cluster_rtcp) else None
        if isinstance(cluster_rtcp, dict):
          for name in ("nack_packets", "nack_requested", "nack_distance_ge100", "nack_distance_unavailable",
                       "nack_distance_max", "rtcp_invalid", "rtcp_limited"):
            value = cluster_rtcp.get(name)
            if type(value) is int and 0 <= value <= 1e12:
              report_details += f" | {name if name.startswith('rtcp_') else 'rtcp_' + name}={value}"
            elif value is None and name == "nack_distance_max":
              report_details += " | rtcp_nack_distance_max=none"
        params = getattr(track, "params", None)
        try:
          value = params.get(BITRATE.param) if params is not None else None
          bitrate = str(value) if value else "encoder_default"
          if value and (not bitrate.isdigit() or len(bitrate) > 9):
            bitrate = "unknown"
        except (OSError, RuntimeError, ValueError, TypeError):
          bitrate = "unavailable"
        flog(f"[CLUSTER_H264_PERF] codec=h264 | transport=webrtc | video_fps={(track.video_frames - last_frames) / elapsed:.2f}"
             + f" | video_payload_kbps={(track.video_bytes - last_video_bytes) * 8 / (1000 * elapsed):.1f}"
             + f" | state_fps={state_frames / elapsed:.2f} | state_target_hz={hz} | state_kbps={total_bytes * 8 / (1000 * elapsed):.1f}"
             + f" | state_avg={state_wall * 1000 / state_frames:.1f}ms | state_cpu_avg={state_cpu * 1000 / state_frames:.1f}ms"
             + f" | state_write_gap_max_ms={max_write_gap * 1000:.2f}"
             + f" | state_drain_max_ms={max_drain_s * 1000:.2f}" + _state_tcp_fields(writer)
             + f" | video_source_age_ms={video_age} | resyncs={track.resyncs} | guard={int(self.degraded)}"
             + f" | state_encoding={compression or 'json'}" + source_details
             + f" | encoder_bitrate_setting={bitrate}" + self.bitrate.status_fields(now) + report_details
             + " | encoder=existing_livestream | camera_rgb=0 | cluster_render=0")
        started, last_frames, last_video_bytes = now, track.video_frames, track.video_bytes
        total_bytes = state_frames = 0
        max_write_gap = 0.0
        state_cpu = state_wall = max_drain_s = 0.0
      scheduled = next_state_slot(scheduled, before, hz)
      await asyncio.sleep(max(0.0, scheduled - time.monotonic()))

  async def _client(self, reader, writer):
    task = asyncio.current_task()
    self.clients.add(task)
    stream = track = None
    workers = []
    owns = self.active is None
    phase = "hello"
    try:
      if not owns:
        await write_control(writer, KIND.error, {"error": "h264_cluster_busy"})
        return
      self.active = task
      self.screen_off = False
      self.last_state_drained_at = self.last_display_report_at = None
      configure_state_transport(writer)
      peer = writer.get_extra_info("peername")
      self.peer_ip, self.status_updated = peer[0], time.monotonic()
      publish_status(peer[0])
      flog(f"[CLUSTER_NETWORK_SUCCESS] Orange Pi connected from {peer[0]}:{peer[1]}.")
      await write_control(writer, KIND.hello, {"protocol": CONTROL.version, "codec": "h264", "transport": "webrtc", "camera": "road",
                                        "width": self.config.width, "height": self.config.height, "fps": min(self.config.fps, 20),
                                        "display_profile": self.config.hdmi_profile,
                                        "state_hz": STATE.driving_hz, "state_compression": "zlib", "state_dictionary": SCENE.dictionary_encoding,
                                        "state_path_delta": SCENE.delta_encoding, "state_path_packed": SCENE.packed_encoding, "scene_prepare": True,
                                        "receiver_timing": True}, budget_s=SESSION.handshake_write_timeout_s)
      phase = "offer"
      # The Pi prepares fonts/scene assets and imports its decoder before
      # sending the first offer. Keep this cold-start allowance separate
      # from live control/video watchdogs and later negotiation deadlines.
      kind, _sequence, offer = await read_initial_offer(reader)
      if kind == KIND.error:
        raise RuntimeError(f"Pi H.264 unavailable: {offer.get('error', 'unknown')} | {str(offer.get('detail', ''))[:512]}")
      if kind != KIND.offer or offer.get("type") != "offer" or not isinstance(offer.get("sdp"), str) or not offer["sdp"].startswith("v=0"):
        raise ValueError("Expected a WebRTC H.264 offer")
      compression = offer.get("state_compression")
      if compression not in ("zlib", *DICTIONARY_ENCODINGS):
        compression = None
      phase = "start_stream"
      stream, track = self.stream_factory(offer["sdp"])
      answer = await asyncio.wait_for(stream.start(), SESSION.negotiation_timeout_s)
      phase = "answer"
      response = {"sdp": answer.sdp, "type": answer.type}
      if offer.get("rtp_gap_probe") is True and self.discovery is not None:
        self._probe_token = secrets.token_bytes(GAP_PROBE.token_bytes)
        self._probe_writer = writer
        response["rtp_gap_probe"] = self._probe_token.hex()
      if compression is not None:
        response["state_compression"] = compression
      await write_control(writer, KIND.answer, response, budget_s=SESSION.handshake_write_timeout_s)
      phase = "connect"
      # The connection coroutine schedules the sender. Stay on this task
      # through the rate request so a queued first IDR cannot run ahead of it.
      async with asyncio.timeout(SESSION.negotiation_timeout_s):
        await stream.wait_for_connection()
      self.bitrate.start_stream(time.monotonic())
      self.wifi_power = StreamWifiPower.for_connection(writer)
      start_bps = "external" if self.bitrate.disabled else min(self.bitrate.current, BITRATE.minimum_bps)
      flog("[CLUSTER_H264_CONNECTED] codec=h264 | transport=webrtc | camera=road | compose=pi | ack=telemetry_only"
           + f" | bitrate_start_target_bps={start_bps} | bitrate_ceiling_bps={self.bitrate.ceiling}"
           + f" | bitrate_start_deferred={int(self.bitrate.startup_deferred)}" + _receiver_timing_fields(offer))
      flog(f"[CLUSTER_H264_STATE_ENCODING] encoding={compression or 'json'} | negotiated=1 | decoded_limit_bytes={CONTROL.max_size}")
      workers = [asyncio.create_task(self._states(writer, track, stream, compression=compression), name="scene_state"),
                 asyncio.create_task(self._network_budget(writer, stream), name="network_budget"),
                 asyncio.create_task(self._feedback(reader, track, stream), name="receiver_feedback"),
                 asyncio.create_task(stream.wait_for_disconnection(), name="video_transport")]
      done, _pending = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
      for completed in done:
        phase = completed.get_name()
        completed.result()
        flog(f"[CLUSTER_H264_DISCONNECTED] codec=h264 | phase={phase}")
    except asyncio.CancelledError:
      raise
    except Exception as e:
      flog(f"[CLUSTER_H264_ERROR] codec=h264 | phase={phase} | {type(e).__name__}: {e}")
      with contextlib.suppress(Exception):
        await write_control(writer, KIND.error, {"error": type(e).__name__, "detail": str(e)[:512]})
    finally:
      for worker in workers:
        worker.cancel()
      if owns:
        self._probe_token = self._last_probe = self._probe_writer = None
        self._probe_arrivals.clear()
        self._probe_receipts.clear()
        publish_cluster_connection("network", False)
        if self.wifi_power is not None:
          power, self.wifi_power = self.wifi_power, None
          with contextlib.suppress(Exception, asyncio.CancelledError):
            await power.close()
      if workers:
        await asyncio.gather(*workers, return_exceptions=True)
      try:
        try:
          # Stop/join the native send loop and PLI callbacks before releasing
          # their producer socket or clearing its pending keyframe request.
          if stream is not None:
            record_shutdown_stage("native_stream_stop_begin")
            with contextlib.suppress(Exception, asyncio.CancelledError):
              await asyncio.wait_for(stream.stop(), SESSION.stream_stop_timeout_s)
              record_shutdown_stage("native_stream_stop_end")
        finally:
          if track is not None:
            track.stop()
      finally:
        writer.close()
        try:
          try:
            await asyncio.wait_for(writer.wait_closed(), SESSION.writer_close_timeout_s)
          except (Exception, asyncio.CancelledError):
            # close() can keep a congested transport alive while it flushes.
            # Do not strand it (or Server.wait_closed) after our close budget.
            writer.transport.abort()
        finally:
          if owns:
            self.active = None
            self.peer_ip = None
            self.screen_off = False
            self.receiver_stall_at = None
            self.receiver_stall_pending = False
            self._bitrate_sample_requested.clear()
            publish_status(None)
          self.clients.discard(task)


async def serve_h264(config, models):
  from openpilot.selfdrive.addon.cluster.cluster_policy import enforce_cluster_transport
  server = H264NetworkServer(config, models)
  guard, metrics = ClusterHealthGuard(), ClusterRuntimeMetrics()
  next_tbt_check = 0.0
  try:
    await server.start()
    flog(f"[CLUSTER_MODE] codec=h264 | transport=webrtc | compose=pi | target_camera_fps=20 | metadata_tcp={config.network_port}")
    while True:
      if not enforce_cluster_transport(config.params, config.display_transport):
        break
      if selected_transport(config.params) != config.display_transport:
        flog("[CLUSTER_H264_RESTART] Transport changed; restarting cluster.")
        break
      if normalize_hdmi_profile(config.params.get("ClusterHdmiProfile")) != config.hdmi_profile:
        flog("[CLUSTER_H264_RESTART] HDMI monitor profile changed; restarting cluster.")
        break
      now = time.monotonic()
      if now >= next_tbt_check:
        config.show_tbt = config.params.get("ClusterShowTbt") is not False
        next_tbt_check = now + 1.0
      health = models.get_health_data()
      server.health = health
      changed = guard.update(health, now)
      server.degraded = guard.degraded
      if changed:
        flog(changed)
      for event in health.get("diagnostic_events", ()):
        flog("[CLUSTER_INPUT_DIAG] " + json.dumps(event, ensure_ascii=True, separators=(",", ":")))
      resource = metrics.sample(health)
      if resource is not None:
        flog(resource)
      await asyncio.sleep(0.05)
  finally:
    await server.close()


def run_h264_cluster(config):
  from openpilot.selfdrive.addon.cluster.cluster_models import ClusterModels
  def stop(signum, _frame):
    # A signal can interrupt flog() while its non-reentrant lock is held.
    # Unwind first; logging here would deadlock that same owner thread.
    raise KeyboardInterrupt
  signal.signal(signal.SIGTERM, stop)
  models = ClusterModels(defer_render_updates=True, tbt_enabled=lambda: getattr(config, "show_tbt", True))
  try:
    asyncio.run(serve_h264(config, models))
  except KeyboardInterrupt:
    flog("[CLUSTER_MAIN] H.264 interrupted.")
  finally:
    record_shutdown_stage("models_close_begin")
    models.close()
    record_shutdown_stage("models_close_end")

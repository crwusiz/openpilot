import asyncio
import builtins
import contextlib
from datetime import datetime, timedelta, timezone
import gc
from itertools import pairwise
import logging
from pathlib import Path
import socket
import sys
import threading
import time
import weakref
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import cluster_receiver, h264_receiver
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.control_socket import recv_exact
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_jitter import H264JitterRecovery
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_protocol import (
  CONTROL, KIND, SceneDictionary, decode_payload, pack_control, pack_scene, unpack_control_header,
)
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.receiver_resources import ResourceSampleWorker
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.rtp_arrival import RtpArrival


HELLO_DATA = {"codec": "h264", "transport": "webrtc", "camera": "road", "width": 1920, "height": 480, "fps": 20}


def test_rgb_converter_reuses_context_and_preserves_rgb_pixels(monkeypatch, caplog):
  av = pytest.importorskip("av")
  reformatter_module = pytest.importorskip("av.video.reformatter")
  reformatter = Mock(wraps=reformatter_module.VideoReformatter())
  factory = Mock(return_value=reformatter)
  monkeypatch.setattr(reformatter_module, "VideoReformatter", factory)
  with caplog.at_level(logging.INFO, logger=h264_receiver.LOG.name):
    convert = h264_receiver._make_rgb_converter()
  assert "[CLUSTER_H264_RGB_BACKEND] backend=cached_reformatter" in caplog.text
  random = np.random.default_rng(30)
  formats = [(32, 24, "yuv420p"), (32, 24, "yuv420p"), (48, 26, "nv12"), (32, 24, "yuvj420p")]
  for index, (width, height, pixel_format) in enumerate(formats):
    frame = av.VideoFrame(width, height, pixel_format)
    for plane in frame.planes:
      plane.update(random.integers(0, 256, plane.buffer_size, dtype=np.uint8))
    if hasattr(frame, "color_range"):
      frame.color_range = 1 + index % 2
    np.testing.assert_array_equal(convert(frame), frame.to_ndarray(format="rgb24"))
  factory.assert_called_once_with()
  assert reformatter.reformat.call_count == len(formats)


@pytest.mark.parametrize("legacy_av", [False, True])
def test_rgb_converter_handles_non_av_frames_and_missing_optional_reformatter(monkeypatch, caplog, legacy_av):
  if legacy_av:
    real_import = builtins.__import__

    def legacy_import(name, *args, **kwargs):
      if name == "av.video.reformatter":
        raise ImportError("missing VideoReformatter")
      return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", legacy_import)
  frame = SimpleNamespace(to_ndarray=Mock(return_value="rgb"))
  with caplog.at_level(logging.INFO, logger=h264_receiver.LOG.name):
    assert h264_receiver._make_rgb_converter()(frame) == "rgb"
  if legacy_av:
    assert "[CLUSTER_H264_RGB_BACKEND] backend=frame_to_ndarray" in caplog.text
  frame.to_ndarray.assert_called_once_with(format="rgb24")


def test_slow_frame_keeps_render_and_present_stalls_separate_and_bounds_logs(caplog):
  assert h264_receiver._log_slow_frame(None, 10, 10.01, 10.03, 0.01, None, None, 9.99) is None
  assert not caplog.records
  stamp = h264_receiver._log_slow_frame(None, 10, 11.6, 11.62, 0.03,
                                        {"hud": 1.5, "path_wait": 0.0, "path": None, "unexpected": 50},
                                        {"upload": 0.002, "flip": float("nan")}, 9.99)
  assert stamp == 11.62
  message = caplog.records[-1].getMessage()
  assert "render_ms=1600.0" in message and "display_ms=20.0" in message
  assert "owner_cpu_ms=30.0" in message and "decoded_video_age_ms=1630.0" in message
  assert "scene_hud_ms=1500.0" in message and "hdmi_upload_ms=2.0" in message
  assert "scene_path_ms" not in message and "unexpected" not in message and "flip_ms" not in message
  assert h264_receiver._log_slow_frame(stamp, 12, 12.3, 12.32, 0.02, {}, {}, None) == stamp
  assert len(caplog.records) == 1
  assert h264_receiver._log_slow_frame(stamp, 17, 17.01, 17.5, 0.04, {}, {"upload": 0.49}, None) == 17.5
  assert len(caplog.records) == 2 and "decoded_video_age_ms=none" in caplog.records[-1].getMessage()


@pytest.mark.parametrize("before,kernel_max,requested,actual", [
  (212992, 212992, 212992, 425984),
  (212992, 4 * 1024 * 1024, 1024 * 1024, 2 * 1024 * 1024),
  (2 * 1024 * 1024, 4 * 1024 * 1024, None, 2 * 1024 * 1024),
  (500000, 212992, None, 500000),  # A lowered cap must not shrink the socket.
])
def test_linux_udp_receive_buffer_respects_kernel_cap_and_existing_larger_buffers(monkeypatch, caplog,
                                                                                  before, kernel_max, requested, actual):
  sock = Mock(getsockopt=Mock(side_effect=[before, actual]))
  transport = Mock(get_extra_info=Mock(return_value=sock))
  monkeypatch.setattr(h264_receiver, "sys", SimpleNamespace(platform="linux"))
  monkeypatch.setattr(h264_receiver.Path, "read_text", lambda *_args, **_kwargs: str(kernel_max))
  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    h264_receiver.configure_udp_receive_buffer(transport)
  transport.get_extra_info.assert_called_once_with("socket")
  if requested is None:
    sock.setsockopt.assert_not_called()
  else:
    sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_RCVBUF, requested)
  assert f"before={before}" in caplog.text and f"actual={actual}" in caplog.text
  assert f"kernel_max={kernel_max}" in caplog.text


@pytest.mark.parametrize("limit", [None, "unavailable", "-1", "0"])
def test_unreadable_or_invalid_linux_udp_limit_keeps_socket_usable(monkeypatch, caplog, limit):
  sock = Mock(getsockopt=Mock(return_value=212992))
  transport = Mock(get_extra_info=Mock(return_value=sock))
  monkeypatch.setattr(h264_receiver, "sys", SimpleNamespace(platform="linux"))
  def read(*_args, **_kwargs):
    if limit is None:
      raise OSError("proc unavailable")
    return limit
  monkeypatch.setattr(h264_receiver.Path, "read_text", read)
  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    h264_receiver.configure_udp_receive_buffer(transport)
  sock.setsockopt.assert_not_called()
  assert "action=keep_default" in caplog.text and "reason=limit_unavailable" in caplog.text


@pytest.mark.parametrize("before", [65536, 2 * 1024 * 1024])
def test_non_linux_udp_buffer_uses_platform_reported_size(monkeypatch, before):
  target = h264_receiver.STREAM.udp_receive_buffer_bytes
  sock = Mock(getsockopt=Mock(side_effect=[before, max(before, target)]))
  monkeypatch.setattr(h264_receiver, "sys", SimpleNamespace(platform="win32"))
  h264_receiver.configure_udp_receive_buffer(Mock(get_extra_info=Mock(return_value=sock)))
  if before < target:
    sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_RCVBUF, target)
  else:
    sock.setsockopt.assert_not_called()


def test_udp_buffer_failure_does_not_close_the_transport(monkeypatch, caplog):
  sock = Mock(getsockopt=Mock(return_value=65536), setsockopt=Mock(side_effect=OSError("not permitted")))
  transport = Mock(get_extra_info=Mock(return_value=sock))
  monkeypatch.setattr(h264_receiver, "sys", SimpleNamespace(platform="win32"))
  h264_receiver.configure_udp_receive_buffer(transport)
  transport.close.assert_not_called()
  sock.close.assert_not_called()
  assert "action=keep_socket" in caplog.text and "not permitted" in caplog.text
  h264_receiver.configure_udp_receive_buffer(Mock(get_extra_info=Mock(return_value=None)))


@pytest.mark.skipif(not hasattr(asyncio, "Runner"), reason="Python 3.10 uses the default loop for the receiver")
def test_receiver_loop_tunes_its_udp_only_and_still_delivers_datagrams(caplog):
  control = Mock()
  receiver = h264_receiver.H264Receiver(control, HELLO_DATA)
  loops = []
  async def run():
    loop = asyncio.get_running_loop()
    loops.append(loop)
    received = loop.create_future()
    class Protocol(asyncio.DatagramProtocol):
      def datagram_received(self, data, address):
        received.set_result(data)
    transport, _protocol = await loop.create_datagram_endpoint(Protocol, local_addr=("127.0.0.1", 0))
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
      sender.sendto(b"H264 packet", transport.get_extra_info("sockname"))
      assert await asyncio.wait_for(received, 1.0) == b"H264 packet"
      assert loop.udp_sampler.sample()["udp_sockets"] == 1
    finally:
      sender.close()
      transport.close()
      await asyncio.sleep(0)
      assert loop.udp_sampler.sample()["udp_sockets"] == 0
  receiver._run = run
  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    receiver._run_thread()
  assert receiver.done and receiver.error is None
  assert isinstance(loops[0], h264_receiver._ReceiverEventLoop) and loops[0].is_closed()
  assert "[CLUSTER_H264_UDP_BUFFER]" in caplog.text
  control.getsockopt.assert_not_called()
  control.setsockopt.assert_not_called()
  default = asyncio.new_event_loop()
  try:
    assert not isinstance(default, h264_receiver._ReceiverEventLoop)
  finally:
    default.close()


@pytest.mark.parametrize("before,expected", [(524288, 2097152), (4194304, 4194304)])
def test_ice_ready_buffer_setup_repairs_library_overwrite_and_keeps_larger_socket_buffers(monkeypatch, caplog, before, expected):
  size = [before]
  sock = Mock(getsockopt=lambda *_args: size[0])
  sock.setsockopt.side_effect = lambda _level, _option, requested: size.__setitem__(0, requested * 2)
  transport = Mock(is_closing=Mock(return_value=False), get_extra_info=Mock(return_value=sock))
  closed = Mock(is_closing=Mock(return_value=True))
  loop = h264_receiver._ReceiverEventLoop()
  loop.udp_sampler.register(transport)
  loop.udp_sampler.register(closed)
  monkeypatch.setattr(h264_receiver, "sys", SimpleNamespace(platform="linux"))
  monkeypatch.setattr(h264_receiver.Path, "read_text", lambda *_args, **_kwargs: "1048576")
  try:
    with caplog.at_level(logging.INFO, logger="cluster_receiver"):
      loop.configure_udp_receive_buffers()
    assert size[0] == expected
    assert "phase=ice_ready" in caplog.text and f"actual={expected}" in caplog.text
    if before < expected:
      sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
    else:
      sock.setsockopt.assert_not_called()
    closed.get_extra_info.assert_not_called()
  finally:
    loop.close()


def test_ice_ready_socket_tuning_failure_keeps_connection_and_reports_phase(monkeypatch, caplog):
  sock = Mock(getsockopt=Mock(return_value=262144), setsockopt=Mock(side_effect=OSError("unavailable")))
  transport = Mock(is_closing=Mock(return_value=False), get_extra_info=Mock(return_value=sock))
  loop = h264_receiver._ReceiverEventLoop()
  loop.udp_sampler.register(transport)
  monkeypatch.setattr(h264_receiver, "sys", SimpleNamespace(platform="win32"))
  try:
    loop.configure_udp_receive_buffers()
    assert "action=keep_socket" in caplog.text and "phase=ice_ready" in caplog.text
    transport.close.assert_not_called()
    sock.close.assert_not_called()
  finally:
    loop.close()


def test_legacy_asyncio_still_runs_receiver_without_changing_global_policy(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._run = AsyncMock()
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(run=asyncio.run, set_event_loop=asyncio.set_event_loop,
                                                             CancelledError=asyncio.CancelledError))
  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    receiver._run_thread()
  receiver._run.assert_awaited_once()
  assert receiver.done and receiver.error is None
  assert "reason=legacy_asyncio" in caplog.text


def read_control(sock):
  kind, sequence, size = unpack_control_header(recv_exact(sock, CONTROL.header.size))
  return kind, sequence, decode_payload(recv_exact(sock, size))


def wait_until(predicate):
  deadline = time.monotonic() + 2.0
  while not predicate() and time.monotonic() < deadline:
    time.sleep(0.005)
  assert predicate()


@pytest.fixture
def fake_aiortc(monkeypatch):
  peers = []
  module = ModuleType("aiortc")
  module.RTCConfiguration = lambda **kwargs: SimpleNamespace(**kwargs)
  module.RTCSessionDescription = lambda **kwargs: SimpleNamespace(**kwargs)
  module.RTCRtpSender = SimpleNamespace(getCapabilities=lambda _kind: SimpleNamespace(codecs=[
    SimpleNamespace(mimeType="video/VP8"),
    SimpleNamespace(mimeType="video/H264", parameters={"profile-level-id": "42001f", "packetization-mode": "1"}),
    SimpleNamespace(mimeType="video/H264", parameters={"profile-level-id": "42e01f", "packetization-mode": "1"}),
  ]))

  class Track:
    kind = "video"

    def __init__(self):
      self.frames = 0

    async def recv(self):
      if self.frames:
        await asyncio.Event().wait()
      self.frames += 1
      return SimpleNamespace(width=3, height=2, to_ndarray=lambda **_kwargs: np.full((2, 3, 3), 90, dtype=np.uint8))

  class Peer:
    def __init__(self, configuration):
      assert configuration.iceServers == []
      self.handlers = {}
      self.closed = False
      self.connectionState = "new"
      self.get_sync_sources = Mock(return_value=[])
      peers.append(self)

    def on(self, name):
      def install(callback):
        self.handlers[name] = callback
        return callback
      return install

    def addTransceiver(self, kind, direction):
      assert (kind, direction) == ("video", "recvonly")
      return SimpleNamespace(setCodecPreferences=lambda codecs: setattr(self, "codecs", codecs),
                             receiver=SimpleNamespace(getSynchronizationSources=self.get_sync_sources))

    async def createOffer(self):
      return SimpleNamespace(sdp="v=0\r\na=recvonly\r\n", type="offer")

    async def setLocalDescription(self, description):
      self.localDescription = description

    async def setRemoteDescription(self, description):
      self.remoteDescription = description
      self.handlers["track"](Track())

    async def close(self):
      self.closed = True

  module.RTCPeerConnection = Peer
  monkeypatch.setitem(sys.modules, "aiortc", module)
  return peers


@pytest.mark.parametrize("enabled,uptime", [(False, 60), (True, None), (True, 7), (True, 60)])
def test_webrtc_signaling_metadata_and_feedback_share_control_socket_without_frame_ack(monkeypatch, fake_aiortc, enabled, uptime):
  monkeypatch.setattr(h264_receiver.STREAM, "feedback_interval_s", 0.02)
  monkeypatch.setattr(h264_receiver.STREAM, "loaded_at_s", 18)
  monkeypatch.setattr(h264_receiver, "_boot_seconds", lambda: uptime)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2.0)
  receiver = h264_receiver.H264Receiver(pi_sock, {**HELLO_DATA, "receiver_timing": enabled})
  try:
    receiver.start()
    kind, _sequence, offer = read_control(c4_sock)
    timing = {"pi_uptime_s": 60, "pi_h264_age_s": 42} if enabled and uptime == 60 else {}
    assert kind == KIND.offer and offer == {"type": "offer", "sdp": "v=0\r\na=recvonly\r\n", **timing}
    # State can precede the answer while the encoder is warming up.
    c4_sock.sendall(pack_control(KIND.state, {"state_seq": 7}))
    c4_sock.sendall(pack_control(KIND.answer, {"type": "answer", "sdp": "v=0\r\n"}))
    wait_until(lambda: receiver.received_frames == 1 and receiver.state_revision == 1)
    rgb, state = receiver.take_updates()
    assert np.array_equal(rgb[0], np.full((2, 3, 3), 90, dtype=np.uint8))
    assert state[0] == {"state_seq": 7} and state[1] <= time.monotonic()
    assert receiver.take_updates(timeout=0) == (None, None)
    now = time.monotonic()
    receiver.record_display(now, now + 0.02, now + 0.03, video_received_at=now - 0.04)
    feedbacks = []
    for _ in range(10):
      kind, _sequence, feedback = read_control(c4_sock)
      assert kind == KIND.feedback
      feedbacks.append(feedback)
      if feedback["display_fps"] > 0:
        break
    assert any(item["video_fps"] > 0 for item in feedbacks) and feedback["display_fps"] > 0
    assert feedback["render_avg_ms"] == pytest.approx(20.0)
    assert feedback["display_avg_ms"] == pytest.approx(10.0)
    assert feedback["queue_wait_avg_ms"] == pytest.approx(40.0)
    assert feedback["rgb_convert_avg_ms"] >= 0
    conversion = next(item for item in feedbacks if "rgb_worker_avg_ms" in item)
    assert conversion["rgb_convert_avg_ms"] == pytest.approx(
      conversion["rgb_dispatch_wait_avg_ms"] + conversion["rgb_worker_avg_ms"] + conversion["rgb_resume_wait_avg_ms"])
    assert feedback["camera_display_fps"] > 0
    assert not feedback["video_stale"] and not feedback["state_stale"]
    assert feedback["decoder_backend"] == "aiortc_pyav_software"
    assert feedback["screen_off"] is False
    assert [codec.mimeType for codec in fake_aiortc[0].codecs] == ["video/H264"]
    assert fake_aiortc[0].codecs[0].parameters["profile-level-id"] == "42e01f"
    fake_aiortc[0].get_sync_sources.assert_not_called()
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()
  assert fake_aiortc[0].closed and not receiver.thread.is_alive()


@pytest.mark.skipif(not hasattr(asyncio, "Runner"), reason="Receiver UDP buffer tuning requires asyncio.Runner")
def test_real_aioice_gathering_overwrite_is_repaired_before_receiver_offer(monkeypatch, fake_aiortc, caplog):
  aioice = pytest.importorskip("aioice")
  # Bind only local loopback; gathering has no STUN/TURN or external traffic.
  monkeypatch.setattr(aioice.ice, "get_host_addresses", lambda **_kwargs: ["127.0.0.1"])
  peer_type = sys.modules["aiortc"].RTCPeerConnection
  original_local, original_close = peer_type.setLocalDescription, peer_type.close
  target = h264_receiver.STREAM.udp_receive_buffer_bytes
  multiplier = 2 if sys.platform.startswith("linux") else 1
  if multiplier == 2:
    target = min(target, int(Path("/proc/sys/net/core/rmem_max").read_text(encoding="ascii")))

  async def gather(peer, description):
    await original_local(peer, description)
    peer.ice = aioice.Connection(ice_controlling=False, stun_server=None, turn_server=None, use_ipv6=False)
    await peer.ice.gather_candidates()
    transports = asyncio.get_running_loop().udp_sampler.active_transports()
    assert len(transports) == 1
    peer.gather_socket = transports[0].get_extra_info("socket")
    peer.after_gather_buffer = peer.gather_socket.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)

  async def close(peer):
    if hasattr(peer, "ice"):
      await peer.ice.close()
    await original_close(peer)

  monkeypatch.setattr(peer_type, "setLocalDescription", gather)
  monkeypatch.setattr(peer_type, "close", close)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    with caplog.at_level(logging.INFO, logger="cluster_receiver"):
      receiver.start()
      assert read_control(c4_sock)[0] == KIND.offer
    peer = fake_aiortc[0]
    # The library shrinks the buffer after our endpoint hook. Its public
    # gathering lifecycle has now finished and the offer is not sent until
    # the receiver restores its own bounded request.
    assert peer.after_gather_buffer <= aioice.turn.UDP_SOCKET_BUFFER_SIZE * multiplier
    assert peer.gather_socket.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF) >= target * multiplier
    assert "phase=endpoint" in caplog.text and "phase=ice_ready" in caplog.text
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()
  assert not receiver.thread.is_alive() and fake_aiortc[0].closed


def test_legacy_default_loop_still_negotiates_without_receiver_udp_setup(monkeypatch, fake_aiortc, caplog):
  monkeypatch.delattr(asyncio, "Runner", raising=False)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    with caplog.at_level(logging.INFO, logger="cluster_receiver"):
      receiver.start()
      assert read_control(c4_sock)[0] == KIND.offer
    c4_sock.sendall(pack_control(KIND.answer, {"type": "answer", "sdp": "v=0\r\n"}))
    wait_until(lambda: receiver.received_frames == 1)
    assert "reason=legacy_asyncio" in caplog.text
    assert "phase=ice_ready" not in caplog.text
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()
  assert not receiver.thread.is_alive() and fake_aiortc[0].closed


def test_close_after_control_eof_finishes_peer_cleanup_without_a_second_cancellation(monkeypatch, fake_aiortc):
  peer_type = sys.modules["aiortc"].RTCPeerConnection
  original_close = peer_type.close
  entered, completed = threading.Event(), threading.Event()
  gate, cleanup_calls, cancel_callbacks = [], [], []

  async def finish_peer_close(peer):
    cleanup_calls.append(peer)
    release = asyncio.Event()
    gate.append(release)
    entered.set()
    await release.wait()
    await original_close(peer)
    completed.set()

  monkeypatch.setattr(peer_type, "close", finish_peer_close)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  original_cancel = receiver._cancel_if_running

  def cancel_then_release(task):
    cancel_callbacks.append(task)
    original_cancel(task)
    # Release only after the actual close() cancellation callback ran. The
    # old unconditional cancel propagates into this suspended peer cleanup
    # before it can finish, so this controls the race without timing sleeps.
    gate[0].set()

  monkeypatch.setattr(receiver, "_cancel_if_running", cancel_then_release)
  try:
    receiver.start()
    assert read_control(c4_sock)[0] == KIND.offer
    c4_sock.shutdown(socket.SHUT_RDWR)
    assert entered.wait(timeout=2.0), "Control EOF must start the real peer teardown before local close"
    receiver.close()
    receiver.close()  # Repeated local close must be harmless and bounded.
    assert completed.is_set() and fake_aiortc[0].closed
    assert len(cleanup_calls) == len(cancel_callbacks) == 1
    assert receiver.done and not receiver.thread.is_alive() and receiver.loop is None
  finally:
    if receiver.loop is not None and gate:
      with contextlib.suppress(RuntimeError):
        receiver.loop.call_soon_threadsafe(gate[0].set)
    receiver.close()
    c4_sock.close()
    pi_sock.close()


@pytest.mark.parametrize("already_cancelled", [False, True])
def test_receiver_stop_does_not_issue_repeated_cancellation_for_a_live_task(already_cancelled):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  async def run():
    class CountingTask(asyncio.Task):
      cancel_calls = 0

      def cancel(self, *args, **kwargs):
        self.cancel_calls += 1
        return super().cancel(*args, **kwargs)

    task = CountingTask(asyncio.Event().wait())
    receiver._main_task = task
    await asyncio.sleep(0)
    if already_cancelled:
      task.cancel()
      if not hasattr(task, "cancelling"):
        await asyncio.sleep(0)  # On 3.10 only a completed cancellation is observable.
    receiver._cancel_if_running(task)
    receiver._cancel_if_running(task)
    assert task.cancel_calls == 1
    with pytest.raises(asyncio.CancelledError):
      await task

  asyncio.run(run())


def test_camera_display_count_excludes_metadata_only_stale_and_unpresented_frames():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.record_display(1.0, 1.02, 1.03, video_received_at=0.99)
  receiver.record_display(1.1, 1.12, 1.13)
  receiver.record_display(1.2, 1.22, 1.23, video_received_at=1.19, presented=False)
  receiver.record_display(1.3, 1.32, 1.33, video_received_at=1.29)
  receiver.record_display(2.0, 2.02, 2.03, video_received_at=1.4, camera_visible=False)
  assert receiver.metadata_displayed_frames == 1
  assert receiver.hidden_video_frames == 1
  assert receiver.displayed_frames == 4
  assert receiver.displayed_video_frames == 2
  # Keeping the arrival timestamp preserves queue-age evidence even when the
  # scene hides an expired picture instead of showing it as fresh video.
  assert receiver._stats["queue_count"] == 4
  assert receiver._stats["queue"] == pytest.approx(0.63)


@pytest.mark.parametrize("acknowledged", [False, True])
@pytest.mark.parametrize("compression", ["zlib", "zlib-prev", "zlib-prev-d2"])
def test_compressed_scene_requires_capability_offer_and_answer(fake_aiortc, acknowledged, compression):
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2)
  hello = {**HELLO_DATA, "state_compression": "zlib"}
  dictionary = None
  if compression in ("zlib-prev", "zlib-prev-d2"):
    hello["state_dictionary"] = "zlib-prev"
    dictionary = SceneDictionary()
  if compression == "zlib-prev-d2":
    hello["state_path_delta"] = compression
  receiver = h264_receiver.H264Receiver(pi_sock, hello)
  snapshot = {"model_valid": True, "source_size": [1344, 760], "hud": {"v_ego": 25},
              "path": {"path_x": [1.0, 2.0], "path_y": [0.0, 0.0], "path_z": [0.0, 0.0]}}
  try:
    receiver.start()
    kind, _, offer = read_control(c4_sock)
    assert kind == KIND.offer and offer["state_compression"] == compression
    answer = {"type": "answer", "sdp": "v=0\r\n"}
    if acknowledged:
      answer["state_compression"] = compression
    c4_sock.sendall(pack_control(KIND.answer, answer))
    packet = pack_scene(snapshot, compression=compression, dictionary=dictionary)
    expected = KIND.state_delta_zlib if compression == "zlib-prev-d2" else KIND.state_zlib
    assert unpack_control_header(packet[:CONTROL.header.size])[0] == expected
    c4_sock.sendall(packet)
    if acknowledged:
      wait_until(lambda: receiver.state_revision == 1)
      assert receiver.state_compression == compression
      assert receiver.take_updates(timeout=0)[1][0] == snapshot
      snapshot["hud"]["v_ego"] = 31
      c4_sock.sendall(pack_scene(snapshot, 1, compression=compression, dictionary=dictionary))
      wait_until(lambda: receiver.state_revision == 2)
      assert receiver.take_updates(timeout=0)[1][0] == snapshot
    else:
      wait_until(lambda: receiver.done)
      with pytest.raises(ValueError, match="was not negotiated"):
        receiver.take_updates(timeout=0)
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()


def test_camera_gap_excludes_intervening_hud_refreshes_and_ignores_hidden_or_unpresented_video():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.record_display(1, 1.01, 1.02, video_received_at=1)
  for index in range(1, 21):
    shown = 1.02 + index * 0.1
    receiver.record_display(shown - 0.02, shown - 0.01, shown)
  receiver.record_display(3.1, 3.11, 3.12, video_received_at=3.1)
  assert receiver._stats["camera_gap"] == pytest.approx(2.1)
  assert receiver._stats["gap"] == pytest.approx(0.1)
  receiver.record_display(3.2, 3.21, 3.22, video_received_at=3.2, camera_visible=False)
  receiver.record_display(3.3, 3.31, 3.32, video_received_at=3.3, presented=False)
  assert receiver._last_camera_display_at == pytest.approx(3.12)


def test_camera_gap_restarts_after_presented_park_but_includes_stale_driving_gap():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.record_display(1.0, 1.01, 1.02, video_received_at=1.0)
  receiver.record_display(1.1, 1.11, 1.12, video_received_at=1.1)
  receiver.record_display(2.0, 2.01, 2.02, presented=False, camera_visible=False, parked=True)
  assert receiver._last_camera_display_at == pytest.approx(1.12)

  receiver.record_display(2.1, 2.11, 2.12, video_received_at=2.1, camera_visible=False, parked=True)
  receiver.record_display(12.0, 12.01, 12.02, video_received_at=12.0)
  assert receiver._stats["camera_gap"] == pytest.approx(0.1)

  receiver.record_display(12.5, 12.51, 12.52, video_received_at=12.0, camera_visible=False)
  receiver.record_display(13.0, 13.01, 13.02, video_received_at=13.0)
  assert receiver._stats["camera_gap"] == pytest.approx(1.0)
  assert receiver.displayed_video_frames == 4
  assert receiver.hidden_video_frames == 2


def test_camera_path_counts_only_new_visible_presentations(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick != 1:
      return
    direct = {"camera_yuv": 1}
    receiver.record_display(now, now, now, now, display_timings=direct)
    receiver.record_display(now, now, now, now, display_timings={"camera_yuv": 0})
    receiver.record_display(now, now, now, display_timings=direct)
    receiver.record_display(now, now, now, now, display_timings=direct, camera_visible=False, parked=True)
    receiver.record_display(now, now, now, now, display_timings=direct, presented=False)

  with caplog.at_level(logging.INFO, logger=h264_receiver.LOG.name):
    reports = run_feedback_ticks(monkeypatch, receiver, 10, update)
  assert (reports[0]["camera_yuv_frames"], reports[0]["camera_rgb_frames"], reports[0]["camera_display_fps"]) == (1, 1, 2)
  assert all(report["camera_yuv_frames"] == report["camera_rgb_frames"] == 0 for report in reports[1:])
  assert "camera_yuv_frames=1 | camera_rgb_frames=1" in caplog.text


def test_hidden_view_window_includes_open_close_and_no_frame_intervals(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick in (1, 7, 10):
      receiver.record_display(now, now, now, now)
    if tick == 2:
      receiver.set_camera_view_hidden(True)
    if tick == 4:
      receiver.record_display(now, now, now, now, display_timings={"camera_yuv": 1})
    if tick == 5:
      receiver.set_camera_view_hidden(False)

  reports = run_feedback_ticks(monkeypatch, receiver, 10, update)
  assert [r["camera_view_hidden"] for r in reports] == [0, 1, 1, 1, 1, 0, 0, 0, 0, 0]
  assert reports[3]["camera_display_fps"] == reports[3]["camera_yuv_frames"] == 0
  assert reports[3]["hidden_camera_fps"] == 1
  assert reports[6]["camera_display_gap_max_ms"] == 0
  assert reports[9]["camera_display_gap_max_ms"] == 3000
  assert [r["camera_stalls_500ms"] for r in reports] == [0] * 9 + [1]
  assert [r["camera_intervals"] for r in reports] == [0] * 9 + [1]
  assert reports[-1]["camera_interval_sum_ms"] == pytest.approx(3000)


def test_feedback_counts_short_gaps_between_visible_camera_pictures_only(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick == 1:
      for t in (now - 0.5, now - 0.45, now - 0.25):
        receiver.record_display(t, t, t, t)
      receiver.record_display(now - 0.2, now - 0.2, now - 0.2)
      receiver.record_display(now - 0.1, now - 0.1, now - 0.1, now - 0.1, presented=False)
      receiver.record_display(now, now, now, now)

  with caplog.at_level(logging.INFO):
    first, *rest = run_feedback_ticks(monkeypatch, receiver, 10, update)
  assert first["camera_intervals"] == 3 and first["camera_interval_sum_ms"] == pytest.approx(500)
  assert (first["camera_gaps_100ms"], first["camera_gaps_250ms"], first["camera_stalls_500ms"]) == (2, 1, 0)
  assert all(r["camera_intervals"] == r["camera_interval_sum_ms"] == r["camera_gaps_100ms"] == r["camera_gaps_250ms"] == 0 for r in rest)
  assert "camera_intervals=3.00 | camera_interval_sum_ms=500.00 | camera_gaps_100ms=2.00 | camera_gaps_250ms=1.00" in caplog.text


def test_camera_delay_tracks_displayed_pts_and_resets_on_hidden_view_or_timestamp_jump():
  clock = h264_receiver._CameraDelay()
  clock.decoded.extend([(1.0, 9.9), (1.01, 10.0), (1.7, 10.05), (1.8, 10.5)])
  assert clock.displayed(1.01, 1.05, reset=True) == 0
  assert clock.displayed(1.7, 1.75, reset=False) == pytest.approx(0.65)
  assert clock.displayed(1.8, 1.85, reset=False) == pytest.approx(0.30)
  assert clock.displayed(1.9, 1.95, reset=False) is None
  clock.decoded.extend([(5, 10.6), (12, 0), (48, 1)])
  assert clock.displayed(5, 5.01, reset=True) == 0
  assert clock.displayed(12, 12.01, reset=False) == 0
  assert clock.displayed(48, 48.01, reset=False) == 0


def test_extra_delay_counts_only_new_camera_presentations(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick == 1:
      receiver._camera_delay.decoded.append((0.99, 15.0))
      receiver.record_display(0.99, 1, 1, 0.99)
    elif tick == 2:
      receiver._camera_delay.decoded.extend([(1.59, 15.05), (1.72, 15.10), (1.84, 15.55)])
      receiver.record_display(1.5, 1.5, 1.5)
      receiver.record_display(1.59, 1.6, 1.6, 1.59)
      receiver.record_display(1.72, 1.73, 1.74, 1.72, presented=False)
      receiver.record_display(1.84, 1.85, 1.85, 1.84)

  reports = run_feedback_ticks(monkeypatch, receiver, 3, update)
  assert reports[0]["camera_extra_delay_max_ms"] == 0
  assert reports[1]["camera_delay_samples"] == 2
  assert reports[1]["camera_extra_delay_250ms"] == 2 and reports[1]["camera_extra_delay_500ms"] == 1
  assert reports[1]["camera_extra_delay_sum_ms"] == pytest.approx(850)
  assert reports[1]["camera_extra_delay_max_ms"] == pytest.approx(550)
  assert "camera_delay_samples" not in reports[2]


def test_feedback_matches_longest_completed_camera_stall_to_packet_history(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  timing = RtpArrival()
  receiver.loop = SimpleNamespace(rtp_arrival=timing)

  def update(tick, now):
    if tick == 1:
      timing.packet(SimpleNamespace(sequence_number=1, timestamp=0, ssrc=1), 0.99)
      receiver.record_display(0.99, 1, 1, 0.99)
    if tick == 2:
      timing.packet(SimpleNamespace(sequence_number=2, timestamp=1, ssrc=1), 1.90)
      receiver.record_display(1.91, 1.92, 1.93, None)
      timing.take_metrics()
    if tick == 3:
      timing.packet(SimpleNamespace(sequence_number=3, timestamp=2, ssrc=1), 2.42)
      receiver.record_display(2.45, 2.46, 2.47, 2.44)
      receiver.record_display(2.99, 2.99, 3, 2.98)

  reports = run_feedback_ticks(monkeypatch, receiver, 4, update)
  assert all("camera_gap_rtp_count" not in reports[i] for i in (0, 1, 3))
  assert reports[2]["camera_stalls_500ms"] == 2 and reports[2]["camera_gap_rtp_count"] == 2
  assert reports[2]["camera_gap_rtp_total_ms"] == pytest.approx(1420)
  assert reports[2]["camera_gap_rtp_to_decode_ms"] == pytest.approx(20)
  assert reports[2]["camera_gap_decode_to_display_ms"] == pytest.approx(30)


def test_feedback_counts_completed_stalls_and_separates_state_gaps_from_local_display_delay(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick == 1:
      receiver.publish_state({}, received_at=now)
      receiver.record_display(now - 0.02, now - 0.01, now, now - 0.03)
    if tick == 2:
      receiver.publish_state({}, received_at=now - 0.3)
      receiver.record_display(now - 0.52, now - 0.51, now - 0.5, now - 0.6)
      receiver.record_display(now - 0.4, now - 0.35, now - 0.3, now - 1.2, presented=False)
      receiver.record_display(now - 0.02, now - 0.01, now, now - 0.04)

  with caplog.at_level(logging.INFO):
    reports = run_feedback_ticks(monkeypatch, receiver, 11, update)
  assert reports[1]["state_gap_max_ms"] == pytest.approx(700)
  assert reports[1]["camera_decode_to_display_max_ms"] == pytest.approx(100)
  assert reports[1]["camera_stalls_500ms"] == 2 and reports[1]["camera_display_gap_max_ms"] == 500
  assert reports[2]["state_gap_max_ms"] == reports[2]["camera_decode_to_display_max_ms"] == reports[2]["camera_stalls_500ms"] == 0
  assert "camera_stalls_500ms=2 | camera_decode_to_display_max_ms=100.00 | state_gap_max_ms=700.00" in caplog.text


def test_camera_display_age_tracks_an_ongoing_gap_until_hidden(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick == 2:
      receiver.record_display(now - 0.3, now - 0.2, now - 0.125, now - 0.4)
    if tick == 3:
      receiver.record_display(now, now, now)  # HUD-only redraw during the stall.
    if tick == 5:
      receiver.set_camera_view_hidden(True)
    if tick == 6:
      receiver.set_camera_view_hidden(False)

  reports = run_feedback_ticks(monkeypatch, receiver, 6, update)
  assert [report["camera_display_age_ms"] for report in reports] == [None, 125, 1125, 2125, None, None]
  assert all(report["camera_display_gap_max_ms"] == 0 for report in reports)


def test_touch_controls_and_missing_source_geometry_exclude_camera_pixels(monkeypatch):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  scene = Mock(spec=h264_scene.H264Scene)
  scene.parked_at.return_value = False
  scene.last_frame_timings = {}
  scene.last_status = {}
  display = SimpleNamespace(pump_events=lambda: True, controls=SimpleNamespace(menu_visible=False, pairing_prompt=None))
  now = [1.0]
  counted = []

  def updates(**kwargs):
    tick = receiver.received_frames + 1
    if tick > 4:
      receiver.done = True
      return None, None
    now[0] += 0.2
    scene.last_status = {"video_fresh": True, "camera_drawn": tick != 1}
    receiver.last_video_at = now[0]
    receiver.received_frames = tick
    return ("camera", now[0]), None

  def present(_image):
    tick = receiver.received_frames
    display.controls.menu_visible = tick == 2
    display.controls.pairing_prompt = ("token", "1234") if tick == 3 else None
    return True

  record_display = receiver.record_display

  def record_visible(*args, **kwargs):
    record_display(*args, **kwargs)
    counted.append(receiver.displayed_video_frames)

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_scene, "H264Scene", Mock(return_value=scene))
  monkeypatch.setattr(h264_receiver, "H264Receiver", lambda *_args: receiver)
  monkeypatch.setattr(receiver, "start", lambda: None)
  monkeypatch.setattr(receiver, "close", lambda: None)
  monkeypatch.setattr(receiver, "take_updates", updates)
  monkeypatch.setattr(receiver, "record_display", record_visible)
  display.send_rgb = present
  assert h264_receiver.receive_h264_session(None, display, HELLO_DATA) == 4
  assert counted == [0, 0, 0, 1]
  assert receiver._stats["camera_view_hidden"] == 1


def test_camera_gap_and_gpu_upload_savings_are_logged_per_window(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    receiver.record_display(now - 0.02, now - 0.01, now, video_received_at=now - 0.03 if tick % 3 == 0 else None,
                            display_timings={"upload_bytes": 1000, "path_upload_skipped": 1, "camera_upload_skipped": 0,
                                             "overlay_upload_skipped": tick % 2, "overlay_upload_partial": 1 - tick % 2})

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 20, update)
  assert max(item["camera_display_gap_max_ms"] for item in feedbacks) == pytest.approx(3000)
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage()]
  assert len(messages) == 2
  assert all("camera_display_gap_max=3000.0ms" in message for message in messages)
  assert all("hdmi_upload_kbps=8.0" in message and "hdmi_path_reused=10" in message for message in messages)
  assert all("hdmi_camera_reused=0" in message for message in messages)
  assert all("hdmi_overlay_reused=5" in message and "hdmi_overlay_partial=5" in message for message in messages)


def test_close_cancels_pending_answer_and_closes_peer_without_waiting_for_negotiation_timeout(fake_aiortc):
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    receiver.start()
    assert read_control(c4_sock)[0] == KIND.offer
    started = time.monotonic()
    receiver.close()
    assert time.monotonic() - started < 1.0
    assert receiver.error is None and receiver.done and not receiver.thread.is_alive()
    assert fake_aiortc[0].closed
  finally:
    c4_sock.close()
    pi_sock.close()


@pytest.mark.parametrize("stage", ["send", "packet"])
def test_control_timeout_names_the_failed_stage(monkeypatch, stage):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  monkeypatch.setattr(h264_receiver.STREAM, "timeout_s", 0.01)

  async def pending_io(*_args):
    await asyncio.Event().wait()

  async def run_pending():
    receiver.loop = SimpleNamespace(sock_recv=pending_io, sock_sendall=pending_io)
    receiver._send_lock = asyncio.Lock()
    with pytest.raises(TimeoutError, match=rf"H\.264 control {stage} timed out after 0\.01 seconds"):
      if stage == "send":
        await h264_receiver._wait_for_io(receiver._send_control(KIND.feedback, {}), 1.0, "H.264 WebRTC negotiation")
      else:
        await receiver._read_control(0.01)

  asyncio.run(run_pending())


def test_negotiation_timeout_can_be_retried_by_receiver_main(monkeypatch, fake_aiortc):
  monkeypatch.setattr(h264_receiver.STREAM, "negotiation_timeout_s", 0.05)
  c4_sock, pi_sock = socket.socketpair()
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    receiver.start()
    wait_until(lambda: receiver.done)
    with pytest.raises(TimeoutError, match=r"H\.264 WebRTC negotiation timed out"):
      receiver.take_updates()
    assert fake_aiortc[0].closed
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()


@pytest.mark.parametrize("stalled, expected_seconds, message", [
  ("video", 8, "WebRTC video stalled for eight seconds"),
  ("state", 16, "H.264 metadata stalled"),
  ("first_state", 8, "H.264 metadata stalled"),
  ("stale_video", 8, "H.264 metadata stalled"),
  ("lost_in_grace", 10, "H.264 metadata stalled"),
  ("startup", 15, "No decoded WebRTC video within 15 seconds"),
])
def test_receive_watchdog_detects_actual_stalls_even_when_the_other_stream_keeps_arriving(
  monkeypatch, stalled, expected_seconds, message,
):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  now = [10.0]
  receiver.last_video_at = None if stalled == "startup" else now[0]
  receiver.last_state_at = None if stalled == "first_state" else now[0]

  async def tick(_interval):
    now[0] += 1.0
    assert now[0] <= 10.0 + expected_seconds
    if (stalled in ("state", "first_state") or (stalled == "stale_video" and now[0] <= 14)
        or (stalled == "lost_in_grace" and now[0] <= 18)):
      receiver.publish_rgb("live pixels", received_at=now[0])
    elif stalled in ("video", "startup"):
      receiver.publish_state({"state_seq": int(now[0])}, received_at=now[0])

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(sleep=tick))
  with pytest.raises(TimeoutError, match=message):
    asyncio.run(receiver._watchdog(started=10.0))
  assert now[0] == 10.0 + expected_seconds


@pytest.mark.parametrize("prefix_length", [3, -3])
def test_camera_keeps_partial_state_packet_through_metadata_grace(monkeypatch, caplog, prefix_length):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  now = [10.0]
  receiver.publish_state({"state_seq": 1}, received_at=now[0])
  packet = pack_control(KIND.state, {"state_seq": 2}, 2)

  async def run():
    pending = asyncio.Event()
    resume = asyncio.Event()
    chunks = bytearray(packet[:prefix_length])

    async def recv(_sock, size):
      if not chunks:
        if resume.is_set():
          return b""
        pending.set()
        await resume.wait()
        chunks.extend(packet[prefix_length:])
      data = bytes(chunks[:size])
      del chunks[:size]
      return data

    async def tick(_interval):
      if now[0] == 10.0:
        await pending.wait()
        now[0] += 8.1
        receiver.publish_rgb("live pixels", received_at=now[0] - 0.531)
      else:
        resume.set()
        await asyncio.Event().wait()

    receiver.loop = SimpleNamespace(sock_recv=recv)
    monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": tick}))
    timed_io = AsyncMock(wraps=h264_receiver._wait_for_io)
    monkeypatch.setattr(h264_receiver, "_wait_for_io", timed_io)
    reader = asyncio.create_task(receiver._read_states())
    watchdog = asyncio.create_task(receiver._watchdog(started=10.0))
    try:
      complete, _ = await asyncio.wait([reader, watchdog], timeout=1, return_when=asyncio.FIRST_COMPLETED)
      assert complete == {reader}
      with pytest.raises(ConnectionError, match="C4 closed"):
        reader.result()
      assert receiver.latest_state == ({"state_seq": 2}, now[0])
      timed_io.assert_not_awaited()
      assert "[CLUSTER_H264_PI_STATE_GRACE]" in caplog.text
    finally:
      for task in (reader, watchdog):
        task.cancel()
      await asyncio.gather(reader, watchdog, return_exceptions=True)

  asyncio.run(run())


@pytest.mark.parametrize("live", ["video", "metadata"])
def test_watchdog_only_checks_readdressing_when_both_paths_are_stale(monkeypatch, live):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.last_video_at = receiver.last_state_at = 10.
  now = [10.]
  checks = []

  async def tick(_interval):
    now[0] += 0.25
    assert now[0] < 13
    if now[0] <= 11:
      if live == "video":
        receiver.last_video_at = now[0]
      else:
        receiver.last_state_at = now[0]

  def changed():
    checks.append(now[0])
    return len(checks) == 2

  monkeypatch.setattr(h264_receiver, "watch_wifi_address", lambda *_args: changed)
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(sleep=tick))
  with pytest.raises(ConnectionError, match="IPv4 changed"):
    asyncio.run(receiver._watchdog(started=10.))
  assert checks == [11.5, 12.0]


def test_receive_watchdog_keeps_video_that_recovers_after_more_than_two_seconds(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  now = [10.0]
  receiver.last_video_at = receiver.last_state_at = now[0]

  async def tick(_interval):
    now[0] += 1.0
    receiver.publish_state({"state_seq": int(now[0])}, received_at=now[0])
    # A slow but progressing stream must not be reset by a 2s sender hint.
    if int(now[0] - 10.0) % 3 == 0:
      receiver.publish_rgb("new pixels", received_at=now[0])
    if now[0] == 40.0:
      raise asyncio.CancelledError

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(sleep=tick))
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(receiver._watchdog(started=10.0))
  assert receiver.received_frames == 10


@pytest.mark.parametrize("video_at", [None, 10.0])
def test_receive_watchdog_uses_fresh_park_metadata_until_park_ends(monkeypatch, video_at):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.last_video_at = video_at
  now = [10.0]

  async def tick(_interval):
    now[0] += 1.0
    receiver.publish_state({"hud": {"parked": now[0] < 30.0}, "car_state_age_ms": 10.0}, received_at=now[0])

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(sleep=tick))
  with pytest.raises(TimeoutError, match="WebRTC video"):
    asyncio.run(receiver._watchdog(started=10.0))
  assert now[0] == 30.0


def test_existing_watchdog_records_loop_delay_and_its_own_cpu_separately(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  now, cpu = [10.0], [4.0]
  ticks = iter([(0.1, 0.002), (0.35, 0.03)])

  async def tick(interval):
    assert interval == 0.1
    try:
      wall_elapsed, cpu_elapsed = next(ticks)
    except StopIteration:
      raise asyncio.CancelledError from None
    now[0] += wall_elapsed
    cpu[0] += cpu_elapsed

  unknown = h264_receiver._loop_metrics(receiver._stats)
  assert unknown == {"loop_samples": 0, "loop_lag_max_ms": None, "loop_wall_ms": None, "loop_cpu_ms": None}
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "thread_time", lambda: cpu[0])
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(sleep=tick))
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(receiver._watchdog(started=10.0))
  metrics = h264_receiver._loop_metrics(receiver._stats)
  assert metrics == pytest.approx({"loop_samples": 2, "loop_lag_max_ms": 250, "loop_wall_ms": 450, "loop_cpu_ms": 32})


def test_worker_failure_records_reason_and_stream_ages_without_a_traceback(caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.last_video_at = receiver.last_state_at = time.monotonic() - 2
  receiver.received_frames, receiver.decoder_errors = 123, 4
  receiver._run = AsyncMock(side_effect=ConnectionError("C4 closed H.264 control connection"))
  with caplog.at_level(logging.WARNING, logger="cluster_receiver"):
    receiver._run_thread()
  assert receiver.done and isinstance(receiver.error, ConnectionError)
  message = next(record.getMessage() for record in caplog.records if "CLUSTER_H264_STOP" in record.getMessage())
  assert "reason=ConnectionError" in message and "C4 closed H.264 control connection" in message
  assert "video_age_ms=" in message and "state_age_ms=" in message
  assert "rx_frames=123" in message and "decoder_errors=4" in message


def test_missing_optional_webrtc_dependency_reports_error_to_c4(monkeypatch):
  monkeypatch.setitem(sys.modules, "aiortc", None)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    receiver.start()
    kind, _sequence, payload = read_control(c4_sock)
    assert kind == KIND.error and "aiortc/PyAV dependencies" in payload["error"]
    wait_until(lambda: receiver.done)
    with pytest.raises(RuntimeError, match="aiortc/PyAV dependencies"):
      receiver.take_updates()
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()


def test_missing_scene_dependency_reports_error_and_uses_normal_reconnect_exception(monkeypatch):
  original_import = builtins.__import__

  def without_scene(name, *args, **kwargs):
    if name.split(".")[-1] == "h264_scene":
      raise ImportError("cv2 unavailable")
    return original_import(name, *args, **kwargs)

  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(1.0)
  try:
    monkeypatch.setattr(builtins, "__import__", without_scene)
    with pytest.raises(RuntimeError, match=r"run pi_update\.sh"):
      h264_receiver.receive_h264_session(pi_sock, None, HELLO_DATA)
    kind, _, payload = read_control(c4_sock)
    assert kind == KIND.error and payload["error"] == "h264_scene_dependencies_unavailable"
    assert "NumPy and OpenCV" in payload["detail"]
  finally:
    c4_sock.close()
    pi_sock.close()


def test_scene_asset_failure_reports_detail_before_starting_webrtc(monkeypatch):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  monkeypatch.setattr(h264_scene, "H264Scene", Mock(side_effect=RuntimeError("Required cluster fonts missing: NotoSansKR-Bold.ttf")))
  receiver = Mock()
  monkeypatch.setattr(h264_receiver, "H264Receiver", receiver)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(1.0)
  try:
    with pytest.raises(RuntimeError, match="Required cluster fonts missing"):
      h264_receiver.receive_h264_session(pi_sock, None, HELLO_DATA)
    kind, _, payload = read_control(c4_sock)
    assert kind == KIND.error and payload == {
      "error": "h264_scene_unavailable", "detail": "Required cluster fonts missing: NotoSansKR-Bold.ttf",
    }
    receiver.assert_not_called()
    assert pi_sock.gettimeout() == 0.25
  finally:
    c4_sock.close()
    pi_sock.close()


@pytest.mark.parametrize("advertised", [None, False, "true", True])
def test_scene_preparation_is_declared_before_cold_fonts_only_when_negotiated(monkeypatch, advertised):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(1.0)
  pi_sock.settimeout(1.75)
  receiver = Mock()
  monkeypatch.setattr(h264_receiver, "H264Receiver", receiver)
  hello = {**HELLO_DATA, "scene_prepare": advertised}

  def cold_scene(*_args):
    assert pi_sock.gettimeout() == 1.75  # Declaration must restore socket mode.
    if advertised is True:
      assert read_control(c4_sock) == (KIND.prepare, 0, {"phase": "scene"})
    raise RuntimeError("cold font failure")

  monkeypatch.setattr(h264_scene, "H264Scene", cold_scene)
  try:
    with pytest.raises(h264_receiver.H264ConfigurationError, match="cold font failure"):
      h264_receiver.receive_h264_session(pi_sock, None, hello)
    kind, _, payload = read_control(c4_sock)
    assert kind == KIND.error and payload["error"] == "h264_scene_unavailable"
    receiver.assert_not_called()
  finally:
    c4_sock.close()
    pi_sock.close()


def test_failed_preparation_declaration_does_not_allocate_scene_or_start_webrtc(monkeypatch):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  scene, receiver = Mock(), Mock()
  monkeypatch.setattr(h264_scene, "H264Scene", scene)
  monkeypatch.setattr(h264_receiver, "H264Receiver", receiver)
  sock = Mock(gettimeout=Mock(return_value=1.75), sendall=Mock(side_effect=OSError("closed")))
  with pytest.raises(OSError, match="closed"):
    h264_receiver.receive_h264_session(sock, None, {**HELLO_DATA, "scene_prepare": True})
  assert sock.settimeout.call_args_list[-1].args == (1.75,)
  scene.assert_not_called()
  receiver.assert_not_called()


def test_decoder_warning_counter_is_scoped_to_running_receiver(fake_aiortc):
  decoder_log = logging.getLogger("aiortc")
  original_handlers = decoder_log.handlers[:]
  codec_log = logging.getLogger("aiortc.codecs.h264")
  receiver_log = logging.getLogger("aiortc.rtcrtpreceiver")
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(2.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    receiver.start()
    assert read_control(c4_sock)[0] == KIND.offer
    codec_log.warning("H264Decoder() failed to decode, skipping package: %s", "avcodec_send_packet()")
    receiver_log.warning("RTCRtpReceiver(%s) failed to decode %s frame: %s", "video", "H264", "avcodec_send_packet()")
    receiver_log.warning("RTCRtpReceiver(video) failed to decode VP8 frame: decode failed")
    receiver_log.warning("RTCRtpReceiver(audio) failed to decode opus frame: decode failed")
    codec_log.warning("Unrelated H.264 warning")
    codec_log.info("H264Decoder() failed to decode")
    logging.getLogger("unrelated").warning("failed to decode")
    assert receiver.decoder_errors == 2
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()
  assert decoder_log.handlers == original_handlers
  codec_log.warning("H264Decoder() failed to decode, skipping package")
  receiver_log.warning("RTCRtpReceiver(video) failed to decode H264 frame: decode failed")
  assert receiver.decoder_errors == 2


@pytest.mark.parametrize(("logger_name", "message"), [
  ("aiortc.codecs.h264", "H264Decoder() failed to decode, skipping package"),
  ("aiortc.rtcrtpreceiver", "RTCRtpReceiver(video) failed to decode H264 frame: decode failed"),
])
def test_decoder_warning_requests_idr_before_the_periodic_fps_report(monkeypatch, fake_aiortc, logger_name, message):
  monkeypatch.setattr(h264_receiver.STREAM, "feedback_interval_s", 30.0)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(1.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    receiver.start()
    assert read_control(c4_sock)[0] == KIND.offer
    c4_sock.sendall(pack_control(KIND.answer, {"type": "answer", "sdp": "v=0\r\n"}))
    wait_until(lambda: receiver.received_frames == 1)
    logging.getLogger(logger_name).warning(message)
    kind, _, feedback = read_control(c4_sock)
    assert kind == KIND.feedback and feedback["keyframe_request"] is True
    assert feedback["decoder_errors"] == 1 and feedback["recovery_reason"] == "decoder_error"
    assert "display_fps" not in feedback  # Immediate recovery never resets FPS accounting.
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()


def test_decoder_recovery_coalesces_warning_bursts_and_limits_idr_requests():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.decoder_errors = 1
  sent = [receiver._take_recovery_request(10.0)]
  receiver.decoder_errors += 5
  assert receiver._take_recovery_request(10.1) is None
  assert receiver._take_recovery_request(10.49) is None
  sent.append(receiver._take_recovery_request(10.5))
  assert receiver._take_recovery_request(11.0) is None
  assert [payload["decoder_errors"] for payload in sent] == [1, 6]
  assert all(payload["recovery_reason"] == "decoder_error" for payload in sent)


def test_silent_video_stall_requests_idr_before_the_periodic_fps_report(monkeypatch, fake_aiortc, caplog):
  monkeypatch.setattr(h264_receiver.STREAM, "feedback_interval_s", 30.0)
  c4_sock, pi_sock = socket.socketpair()
  c4_sock.settimeout(1.0)
  receiver = h264_receiver.H264Receiver(pi_sock, HELLO_DATA)
  try:
    with caplog.at_level(logging.INFO, logger="cluster_receiver"):
      receiver.start()
      assert read_control(c4_sock)[0] == KIND.offer
      fake_aiortc[0].get_sync_sources.side_effect = lambda: [SimpleNamespace(timestamp=datetime.now(timezone.utc))]  # noqa: UP017
      c4_sock.sendall(pack_control(KIND.answer, {"type": "answer", "sdp": "v=0\r\n"}))
      wait_until(lambda: receiver.received_frames == 1)
      kind, _, payload = read_control(c4_sock)
    assert kind == KIND.feedback and payload["keyframe_request"] is True
    assert payload["recovery_reason"] == "video_stale" and payload["decoder_errors"] == 0
    assert 350 <= payload["video_age_ms"] < 900
    assert 350 <= payload["decode_age_ms"] < 900 and 0 <= payload["latest_rtp_age_ms"] < 350
    assert "display_fps" not in payload
    assert "reason=video_stale" in caplog.text
    assert "decode_age_ms=" in caplog.text and "latest_rtp_age_ms=" in caplog.text
  finally:
    receiver.close()
    c4_sock.close()
    pi_sock.close()


@pytest.mark.parametrize("failed", [False, True])
def test_recovery_reports_only_latest_bounded_rtp_age(monkeypatch, caplog, failed):
  class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
      return cls(2026, 11, 29, tzinfo=tz)

  monkeypatch.setattr(h264_receiver, "datetime", Clock)
  now = Clock.now(timezone.utc)  # noqa: UP017
  sources = Mock(return_value=[
    SimpleNamespace(timestamp=now - timedelta(milliseconds=200), source=101),
    SimpleNamespace(timestamp=now - timedelta(milliseconds=2), source=102),
    SimpleNamespace(timestamp=now + timedelta(milliseconds=1), source=103),
    SimpleNamespace(timestamp=now.replace(tzinfo=None), source=104),
    SimpleNamespace(timestamp=now - timedelta(seconds=20), source=105),
    SimpleNamespace(timestamp="invalid", source=106),
  ], side_effect=RuntimeError("unavailable") if failed else None)
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._rtp_receiver = SimpleNamespace(getSynchronizationSources=sources)
  receiver._last_decoded_at = receiver.last_video_at = 10.0
  assert receiver._take_recovery_request(10.2) is None
  sources.assert_not_called()
  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    request = receiver._take_recovery_request(10.4)
  sources.assert_called_once()
  assert request["keyframe_request"] and request["decode_age_ms"] == pytest.approx(400)
  assert "source" not in request and "source=" not in caplog.text
  if failed:
    assert "latest_rtp_age_ms" not in request and "latest_rtp_age_ms=none" in caplog.text
  else:
    assert request["latest_rtp_age_ms"] == pytest.approx(2)
    assert "latest_rtp_age_ms=2.0" in caplog.text


@pytest.mark.parametrize("new_frame_at", [None, 10.15])
def test_fast_recovery_checks_the_actual_decode_deadline_and_retry_interval(monkeypatch, new_frame_at):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._recovery_event = asyncio.Event()
  receiver._last_decoded_at = receiver.last_video_at = 10.0
  now, timeouts, requests = [10.08], [], []

  async def wait_for(wait, **options):
    wait.close()
    timeout = options["timeout"]
    timeouts.append(timeout)
    assert len(timeouts) <= 3
    now[0] += timeout
    if len(timeouts) == 1 and new_frame_at is not None:
      receiver._last_decoded_at = receiver.last_video_at = new_frame_at
    raise asyncio.TimeoutError  # noqa: UP041 - emulate asyncio.wait_for on Python 3.10

  async def send(kind, payload):
    assert kind == KIND.feedback and payload["recovery_reason"] == "video_stale"
    requests.append(now[0])
    if len(requests) == 2:
      raise asyncio.CancelledError

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver.asyncio, "wait_for", wait_for)
  monkeypatch.setattr(receiver, "_send_control", send)
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(receiver._recover_video())

  first_request_at = (new_frame_at or 10.0) + h264_receiver.RECOVERY.decode_delay_s
  assert requests == pytest.approx([first_request_at, first_request_at + h264_receiver.RECOVERY.interval_s])
  assert len(timeouts) == (3 if new_frame_at is not None else 2)


@pytest.mark.parametrize("picture_at,waiting", [(None, False), (10.349, True), (10.320, False), (10.370, False)])
def test_packet_without_a_recent_decodable_picture_does_not_defer_recovery(picture_at, waiting):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._last_decoded_at = receiver.last_video_at = 10.0
  receiver._jitter_recovery = SimpleNamespace(last_packet_at=10.349, last_picture_at=picture_at, waiting_for_idr=waiting)
  assert receiver._take_recovery_request(10.35)["recovery_reason"] == "video_stale"
  assert receiver._idr_deferred == 0


def test_decode_grace_uses_original_deadline_and_decoder_error_bypasses_it(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._recovery_event = asyncio.Event()
  receiver._last_decoded_at = receiver.last_video_at = 10.0
  jitter = receiver._jitter_recovery = SimpleNamespace(last_picture_at=10.345, waiting_for_idr=False)
  now, waits = [10.350], []

  async def wait_for(wait, **options):
    wait.close()
    timeout = options["timeout"]
    waits.append(timeout)
    assert len(waits) <= 2
    now[0] += timeout
    jitter.last_picture_at = now[0] - 0.001
    raise asyncio.TimeoutError  # noqa: UP041 - Python 3.10

  async def send(kind, payload):
    assert kind == KIND.feedback and payload["recovery_reason"] == "video_stale"
    assert now[0] == pytest.approx(10.375)
    raise asyncio.CancelledError

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver.asyncio, "wait_for", wait_for)
  monkeypatch.setattr(receiver, "_send_control", send)
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(receiver._recover_video())
  assert waits == pytest.approx([.020, .005])
  assert receiver._idr_deferred == 1 and receiver._idr_avoided == 0
  receiver._last_decoded_at = receiver.last_video_at = 11.0
  jitter.last_picture_at = 11.349
  assert receiver._take_recovery_request(11.35) is None
  receiver.decoder_errors += 1
  assert receiver._take_recovery_request(11.351)["recovery_reason"] == "decoder_error"


def test_decode_resuming_during_grace_does_not_consume_recovery_cooldown(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._last_decoded_at = receiver.last_video_at = 10.0
  receiver._jitter_recovery = SimpleNamespace(last_picture_at=10.349, waiting_for_idr=False)
  assert receiver._take_recovery_request(10.35) is None
  assert receiver._take_recovery_request(10.355) is None
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: 10.360))

  async def receive_one():
    frames = asyncio.Queue()
    frames.put_nowait(SimpleNamespace(width=2, height=2, to_ndarray=lambda **kwargs: 0))
    task = asyncio.create_task(receiver._consume_video(SimpleNamespace(recv=frames.get)))
    try:
      for _ in range(10):
        await asyncio.sleep(0)
        if receiver.decoded_frames:
          break
      assert receiver.decoded_frames == 1
    finally:
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task

  asyncio.run(receive_one())
  assert receiver._idr_deferred == receiver._idr_avoided == 1
  assert receiver._take_recovery_request(10.375) is None
  assert receiver._take_recovery_request(10.711)["recovery_reason"] == "video_stale"


def test_fast_recovery_polls_past_due_deadline_while_control_is_stale(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._recovery_event = asyncio.Event()
  receiver._last_decoded_at = receiver.last_state_at = 10.0
  now, timeouts = [12.1], []

  async def wait_for(wait, **options):
    wait.close()
    timeout = options["timeout"]
    timeouts.append(timeout)
    assert len(timeouts) <= 2 and timeout == pytest.approx(h264_receiver.RECOVERY.poll_interval_s)
    now[0] += timeout
    if len(timeouts) == 2:
      receiver.last_state_at = now[0]
    raise asyncio.TimeoutError  # noqa: UP041 - emulate asyncio.wait_for on Python 3.10

  async def send(kind, payload):
    assert kind == KIND.feedback and payload["recovery_reason"] == "video_stale"
    assert len(timeouts) == 2
    raise asyncio.CancelledError

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver.asyncio, "wait_for", wait_for)
  monkeypatch.setattr(receiver, "_send_control", send)
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(receiver._recover_video())


def test_video_recovery_uses_decode_progress_and_does_not_spam_startup_or_healthy_video():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  assert receiver._take_recovery_request(10.49, started=10.0) is None
  startup = receiver._take_recovery_request(10.5, started=10.0)
  assert startup["recovery_reason"] == "video_startup" and startup["video_age_ms"] is None
  assert receiver._take_recovery_request(10.9, started=10.0) is None
  receiver._last_decoded_at = 10.9
  receiver.publish_rgb("fresh", received_at=10.9)
  assert receiver._take_recovery_request(11.0, started=10.0) is None
  assert receiver._take_recovery_request(11.24, started=10.0) is None
  receiver.screen_off = True
  stale = receiver._take_recovery_request(11.25, started=10.0)
  assert stale["recovery_reason"] == "video_stale" and stale["screen_off"] is True
  assert stale["video_age_ms"] == pytest.approx(350)
  receiver._last_decoded_at = 11.6
  receiver.publish_rgb("recovered", received_at=11.6)
  assert receiver._take_recovery_request(11.9, started=10.0) is None


@pytest.mark.parametrize(("decoded_at", "reason"), [(None, "video_startup"), (9.0, "video_stale")])
def test_fresh_presented_park_suppresses_only_silent_video_recovery(decoded_at, reason):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._last_decoded_at = decoded_at
  state = {"hud": {"parked": True}, "car_state_age_ms": 0}
  receiver.publish_state(state, received_at=10.0)
  receiver.set_park_page_visible(True)
  assert receiver._take_recovery_request(10.2, started=9.0) is None
  receiver.decoder_errors = 1
  assert receiver._take_recovery_request(10.2, started=9.0)["recovery_reason"] == "decoder_error"
  receiver.publish_state(state, received_at=10.7)
  assert receiver._take_recovery_request(10.7, started=9.0) is None

  receiver.set_park_page_visible(False)
  assert receiver.parked_at(10.7)
  assert receiver._take_recovery_request(10.7, started=9.0)["recovery_reason"] == reason


@pytest.mark.parametrize("resume", ["swipe", "gear", "expiry"])
def test_park_recovery_wait_ends_on_dismissal_gear_change_or_freshness_expiry(monkeypatch, resume):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver._last_decoded_at = 9.0
  receiver.publish_state({"hud": {"parked": True}, "car_state_age_ms": 60}, received_at=10.0)
  receiver.set_park_page_visible(True)
  now, waits = [10.0], []

  async def wait_for(wait, **options):
    timeout = options["timeout"]
    waits.append(timeout)
    assert waits == pytest.approx([0.44])
    if resume == "expiry":
      wait.close()
      now[0] += timeout + 0.001
      raise asyncio.TimeoutError  # noqa: UP041 - emulate asyncio.wait_for on Python 3.10
    now[0] += 0.01
    if resume == "swipe":
      receiver.set_park_page_visible(False)
      assert receiver.parked_at(now[0])
    else:
      receiver.publish_state({"hud": {"parked": False}, "car_state_age_ms": 0}, received_at=now[0])
    await asyncio.wait_for(wait, timeout=1.0)

  async def send(kind, payload):
    assert kind == KIND.feedback and payload["recovery_reason"] == "video_stale"
    assert len(waits) == 1
    raise asyncio.CancelledError

  async def recover():
    receiver.loop = asyncio.get_running_loop()
    receiver._recovery_event = asyncio.Event()
    await receiver._recover_video()

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(wait_for=wait_for, TimeoutError=asyncio.TimeoutError))
  monkeypatch.setattr(receiver, "_send_control", send)
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(recover())


def test_decode_recovery_does_not_request_idr_when_only_rgb_is_stale():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.publish_rgb("old RGB", received_at=10.0)
  receiver._last_decoded_at = 10.7

  assert receiver._take_recovery_request(10.8) is None
  payload = receiver._take_recovery_request(11.1)
  assert payload["recovery_reason"] == "video_stale"
  assert payload["video_age_ms"] == pytest.approx(1100)


def test_decode_recovery_pauses_during_total_link_outage_and_resumes_on_state():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.publish_state({}, received_at=10.0)
  receiver._last_decoded_at = 10.0

  assert receiver._take_recovery_request(10.4)["recovery_reason"] == "video_stale"
  receiver.decoder_errors = 1
  assert receiver._take_recovery_request(12.0) is None
  assert receiver._take_recovery_request(15.0) is None
  receiver.publish_state({}, received_at=15.1)
  request = receiver._take_recovery_request(15.1)
  assert request["recovery_reason"] == "decoder_error" and request["decoder_errors"] == 1


def test_decode_error_recovery_still_runs_when_only_control_is_stale():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.publish_state({}, received_at=10.0)
  receiver._last_decoded_at = 13.0
  receiver.decoder_errors = 1

  assert receiver._take_recovery_request(13.1)["recovery_reason"] == "decoder_error"


def test_fast_recovery_and_regular_feedback_share_one_cooldown(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.last_video_at = receiver._last_decoded_at = 0.1
  receiver.decoder_errors = 1
  assert receiver._take_recovery_request(0.9)["recovery_reason"] == "decoder_error"
  feedbacks = run_feedback_ticks(monkeypatch, receiver, 2, lambda *_args: None)
  assert not feedbacks[0]["keyframe_request"]
  assert feedbacks[1]["keyframe_request"] and feedbacks[1]["recovery_reason"] == "video_stale"


def run_feedback_ticks(monkeypatch, receiver, tick_count, update, resource_worker=None):
  now, feedbacks = [0.0], []

  async def sleep(interval):
    assert interval == h264_receiver.STREAM.feedback_interval_s
    now[0] += interval
    if len(feedbacks) >= tick_count:
      raise asyncio.CancelledError
    update(len(feedbacks) + 1, now[0])

  async def send(kind, payload):
    assert kind == KIND.feedback
    feedbacks.append(payload)

  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
  monkeypatch.setattr(receiver, "_send_control", send)
  monkeypatch.setattr(receiver, "_resource_worker", resource_worker if resource_worker is not None else
                      SimpleNamespace(request=Mock(return_value=False), take=Mock(return_value=None)))
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(receiver._feedback())
  return feedbacks


def test_linux_feedback_with_stall_probes_and_resources_fits_old_and_new_peers(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  timing = RtpArrival()
  receiver.loop = SimpleNamespace(rtp_arrival=timing)
  recovery = H264JitterRecovery(SimpleNamespace(capacity=128))
  receiver._jitter_recovery = recovery
  recovery.arrival = timing

  def update(tick, now):
    receiver.last_video_at = receiver.last_state_at = now
    timing.packet(SimpleNamespace(sequence_number=2 * tick, timestamp=tick, ssrc=1), now - 0.75)
    timing.packet(SimpleNamespace(sequence_number=2 * tick + 1, timestamp=tick + 1, ssrc=1), now - 0.1)
    receiver.record_display(now - 0.73, now - 0.72, now - 0.71, now - 0.74)
    receiver.record_display(now - 0.07, now - 0.06, now - 0.05, now - 0.08)
    recovery.gap_timestamps = (tick, tick + 1)
    recovery.packet_gap = recovery.contiguous_gap = 0.65
    # A network stall can make all optional Linux measurements present on
    # the same tick. A desktop replay without ancillary data misses this.
    timing._fields.update(rtp_gap_kernel_ms=650, rtp_gap_kernel_end_s=now - 0.1, rtp_gap_socket_wait_ms=1,
                          rtp_gap_dispatch_ms=1, rtp_gap_prev_wait_ms=2, rtp_gap_socket_drops=0, rtp_gap_probe_sent=3,
                          rtp_gap_probe_acks=2, gap_probe_id=9, gap_probe_delay_ms=130, rtp_probe_pi_span_ms=260,
                          rtp_gap_probe_first_ms=120, rtp_gap_probe_min_ms=30, rtp_pi_rx_span_ms=259,
                          rtp_pi_rx_packets=1, rtp_pi_rx_bytes=40, rtp_pi_rx_errors=0, rtp_pi_rx_dropped=0)
    receiver._stats.update(delay_samples=2, delay_max=0.6, delay_sum=0.6, delay_500ms=1, delay_250ms=1, rgb_worker_count=2)
    receiver._resource_sample = now - 0.1, {"system_cpu_pct": 30, "cpu_pct": 110, "gpu_pct": 12, "wifi_freq_mhz": 2457, "wifi_signal_dbm": -30}

  for seq, report in enumerate(run_feedback_ticks(monkeypatch, receiver, 3, update), 1):
    assert len(report) > CONTROL.max_fields and report["camera_gap_rtp_count"] == 1
    packet = pack_control(KIND.feedback, report, seq)
    data = packet[CONTROL.header.size:]
    assert unpack_control_header(packet[:CONTROL.header.size]) == (KIND.feedback, seq, len(data))
    legacy = decode_payload(data)
    assert len(legacy) <= CONTROL.max_fields and len(legacy["diagnostics"]) <= CONTROL.max_fields
    assert legacy["screen_off"] is False and legacy["keyframe_request"] is False
    assert legacy["rtp_gap_kernel_ms"] == 650 and legacy["camera_stalls_500ms"] == 1
    assert decode_payload(data, kind=KIND.feedback) == report


def test_optional_feedback_error_does_not_end_the_control_session(caplog):
  async def send():
    receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
    receiver.loop = SimpleNamespace(sock_sendall=AsyncMock())
    receiver._send_lock = asyncio.Lock()
    core = {"screen_off": False, "state_stale": False, "decoded_fps": 0, "keyframe_request": True, "recovery_reason": "video_stale"}
    for value in (dict.fromkeys(map(str, range(97)), 0), {"optional": float("nan")}, {"optional": "x" * CONTROL.max_size}):
      await receiver._send_control(KIND.feedback, core | value)
    await receiver._send_control(KIND.feedback, core)
    writes = receiver.loop.sock_sendall.await_args_list
    assert len(writes) == 4
    for seq, item in enumerate(writes, 1):
      wire = item.args[1]
      assert unpack_control_header(wire[:CONTROL.header.size])[:2] == (KIND.feedback, seq)
      payload = decode_payload(wire[CONTROL.header.size:], kind=KIND.feedback)
      assert payload == (dict(core, feedback_reduced=1) if seq < 4 else core)
    with pytest.raises(ValueError):
      await receiver._send_control(KIND.feedback, {"decoded_fps": float("nan")})
    with pytest.raises(ValueError):
      await receiver._send_control(KIND.offer, {"invalid": float("nan")})
    receiver.loop.sock_sendall.side_effect = ConnectionError
    with pytest.raises(ConnectionError):
      await receiver._send_control(KIND.feedback, core)
  asyncio.run(send())
  assert caplog.text.count("[CLUSTER_H264_FEEDBACK]") == 1


def test_feedback_includes_per_tick_jitter_metrics_and_pi_logs_window_peaks(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  stats = {"rtp_gap_max_ms": 55, "jitter_output_gap_max_ms": 60, "jitter_marker_frames": 100, "jitter_nack_retries": 3}
  peak = {**stats, "rtp_gap_max_ms": 450, "jitter_output_gap_max_ms": 590, "jitter_marker_frames": 90}
  receiver._jitter_recovery = SimpleNamespace(resyncs=2, take_metrics=Mock(side_effect=[peak, *([stats] * 19)]))
  with caplog.at_level(logging.INFO):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 20, lambda *_args: None)
  for expected, report in zip((peak, stats), feedbacks[:2], strict=True):
    assert all(report[key] == value for key, value in expected.items())
    assert report["jitter_idr_resyncs"] == 2
  messages = [r.getMessage() for r in caplog.records if "[CLUSTER_H264_RX_PERF]" in r.getMessage()]
  assert "rtp_gap_max_ms=450.00 | jitter_output_gap_max_ms=590.00 | jitter_marker_frames=100.00" in messages[0]
  assert "rtp_gap_max_ms=55.00 | jitter_output_gap_max_ms=60.00" in messages[1]
  assert "idr_deferred_total=0 | idr_avoided_total=0" in messages[0]


def test_keyframe_feedback_only_requests_new_decode_errors_or_existing_video_staleness(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick == 2:
      receiver.decoder_errors = 1
    if tick >= 4:
      receiver.publish_rgb("decoded", received_at=now - (0.5 if tick == 5 else 0.49))
      receiver._last_decoded_at = now - (0.35 if tick == 5 else 0.34)
    if tick == 7:
      receiver.decoder_errors = 3

  feedbacks = run_feedback_ticks(monkeypatch, receiver, 8, update)
  assert [item["keyframe_request"] for item in feedbacks] == [False, True, False, False, True, False, True, False]
  assert [item["decoder_errors"] for item in feedbacks] == [0, 1, 1, 1, 1, 1, 3, 3]
  assert feedbacks[0]["video_stale"] and feedbacks[0]["video_age_ms"] is None
  assert feedbacks[4]["video_age_ms"] == pytest.approx(500.0)
  assert all(type(item["keyframe_request"]) is bool for item in feedbacks)


def test_park_visibility_feedback_and_logs_require_presented_page_and_fresh_gear(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, now):
    if tick <= 11:
      receiver.publish_state({"hud": {"parked": True}, "car_state_age_ms": 0}, received_at=now)
    receiver.set_park_page_visible(tick >= 10)
    receiver.screen_off = tick == 11

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 20, update)
  assert [item["park_page_visible"] for item in feedbacks] == [0] * 9 + [1] + [0] * 10
  assert all(type(item["park_page_visible"]) is int for item in feedbacks)
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage()]
  assert len(messages) == 2 and "park_page_visible=1 |" in messages[0] and "park_page_visible=0 |" in messages[1]


def test_receiver_perf_logs_decode_error_delta_over_each_ten_seconds(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, _now):
    if tick in (2, 11):
      receiver.decoder_errors += 1 if tick == 2 else 2

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 20, update)
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage()]
  assert len(messages) == 2
  assert "decoder_errors=1 |" in messages[0] and "decoder_errors=2 |" in messages[1]
  assert feedbacks[-1]["decoder_errors"] == 3


def test_rgb_arrival_metrics_use_publication_time_without_refreshing_decode_age_or_state(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  clock = [0.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: clock[0]))
  assert h264_receiver._arrival_metrics(receiver._stats) == {
    "decoded_gap_max_ms": None, "rgb_gap_max_ms": None, "rgb_burst_frames": 0, "rgb_intervals": 0, "rgb_catchup_dequeued": 0,
    "yuv_recovery_dequeued": 0, "yuv_stale_skipped": 0,
  }
  receiver.publish_state({"state_seq": 7}, received_at=-1.0)
  receiver.screen_off = True  # Telemetry observes reception independently of presentation.
  for published_at in (0.0, 0.025, 0.049, 0.5, 0.5):
    clock[0] = published_at
    receiver.publish_rgb("pixels", received_at=published_at - 0.1, convert_elapsed=0.1)
  metrics = h264_receiver._arrival_metrics(receiver._stats)
  assert metrics.pop("decoded_gap_max_ms") is None
  assert metrics == pytest.approx({"rgb_gap_max_ms": 451, "rgb_burst_frames": 2, "rgb_intervals": 4,
                                  "rgb_catchup_dequeued": 0, "yuv_recovery_dequeued": 0, "yuv_stale_skipped": 0})
  assert receiver.received_frames == 5 and receiver.dropped_frames == 4
  assert receiver.last_video_at == pytest.approx(0.4) and receiver.last_state_at == -1.0
  assert receiver.take_updates(timeout=0) == (("pixels", 0.4), ({"state_seq": 7}, -1.0))
  # Resetting a feedback window does not reset the inter-publication clock.
  receiver._stats = receiver._empty_stats()
  clock[0] = 0.56
  receiver.publish_rgb("next", received_at=0.46)
  assert h264_receiver._arrival_metrics(receiver._stats)["rgb_gap_max_ms"] == pytest.approx(60)
  assert receiver._stats["rgb_intervals"] == 1 and receiver._stats["rgb_burst_frames"] == 0
  receiver.closing = True
  receiver.publish_rgb("ignored", received_at=0.56)
  assert receiver.received_frames == 6 and receiver._stats["rgb_intervals"] == 1


def test_decoded_arrival_gap_counts_every_reference_picture_before_latest_rgb_conversion(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  clock, arrivals = [0.0], iter((0.0, 0.01, 0.41, 0.42))
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: clock[0]))

  async def recv():
    try:
      clock[0] = next(arrivals)
    except StopIteration:
      await asyncio.Event().wait()
    return SimpleNamespace(width=2, height=2, to_ndarray=lambda **_kwargs: "RGB")

  async def run():
    receiver.stop_event = asyncio.Event()
    task = asyncio.create_task(receiver._consume_video(SimpleNamespace(recv=recv)))
    try:
      for _ in range(200):
        if receiver.received_frames:
          break
        await asyncio.sleep(0.001)
      assert receiver.decoded_frames == 4 and receiver.skipped_rgb == 3
      assert receiver.received_frames == 1 and receiver.latest_rgb == ("RGB", 0.42)
      metrics = h264_receiver._arrival_metrics(receiver._stats)
      assert metrics["decoded_gap_max_ms"] == pytest.approx(400)
      assert metrics["rgb_gap_max_ms"] is None and metrics["rgb_intervals"] == 0
    finally:
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task

  asyncio.run(run())


def test_arrival_feedback_and_ten_second_logs_preserve_maximum_sums_and_unknown_windows(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, _now):
    if tick == 1:
      receiver._stats.update(decoded_intervals=2, decoded_gap=0.4, rgb_intervals=2, rgb_gap=0.3, rgb_burst_frames=1)
    elif tick == 2:
      receiver._stats.update(decoded_intervals=1, decoded_gap=0.05, rgb_intervals=1, rgb_gap=0.01, rgb_burst_frames=1)
    elif tick == 11:
      receiver._stats.update(decoded_intervals=1, decoded_gap=0.05, rgb_intervals=1, rgb_gap=0.05)

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 30, update)
  assert feedbacks[0]["decoded_gap_max_ms"] == 400 and feedbacks[0]["rgb_gap_max_ms"] == 300
  assert feedbacks[1]["rgb_burst_frames"] == 1 and feedbacks[1]["rgb_intervals"] == 1
  assert feedbacks[2]["decoded_gap_max_ms"] is None and feedbacks[2]["rgb_gap_max_ms"] is None
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage()]
  assert len(messages) == 3
  assert "decoded_gap_max_ms=400.00 | rgb_gap_max_ms=300.00 | rgb_burst_frames=2.00 | rgb_intervals=3.00" in messages[0]
  assert "decoded_gap_max_ms=50.00 | rgb_gap_max_ms=50.00 | rgb_burst_frames=0.00 | rgb_intervals=1.00" in messages[1]
  assert "decoded_gap_max_ms=none | rgb_gap_max_ms=none | rgb_burst_frames=0.00 | rgb_intervals=0.00" in messages[2]


def test_loop_feedback_and_ten_second_logs_preserve_maximum_and_unknown_windows(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, _now):
    if tick in (1, 2, 11):
      receiver._stats.update(loop_samples=10, loop_lag=0.25 if tick == 1 else 0.02, loop_wall=1.0, loop_cpu=0.03)

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 20, update)
  assert feedbacks[0]["loop_lag_max_ms"] == 250
  assert feedbacks[1]["loop_lag_max_ms"] == 20
  assert feedbacks[2]["loop_samples"] == 0 and feedbacks[2]["loop_lag_max_ms"] is None
  assert feedbacks[2]["loop_wall_ms"] is None and feedbacks[2]["loop_cpu_ms"] is None
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage()]
  assert "loop_samples=20.00 | loop_lag_max_ms=250.00 | loop_wall_ms=2000.00 | loop_cpu_ms=60.00" in messages[0]
  assert "loop_samples=10.00 | loop_lag_max_ms=20.00 | loop_wall_ms=1000.00 | loop_cpu_ms=30.00" in messages[1]


def test_udp_feedback_and_ten_second_logs_keep_window_delta_peak_and_unknowns(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  snapshots = []
  for tick in range(1, 41):
    snapshot = {"udp_sockets": 1, "udp_drops_total": 100 + tick,
                "udp_drops_delta": None if tick in (1, 21, 22) else 2 if 11 <= tick <= 20 else 0,
                "udp_rmem_bytes": 500 if tick == 11 else 2, "udp_rcvbuf_bytes": 2097152}
    if tick == 21:
      snapshot.update(udp_drops_total=None, udp_rmem_bytes=None, udp_rcvbuf_bytes=None)
    snapshots.append(snapshot)
  sampler = SimpleNamespace(sample=Mock(side_effect=snapshots))
  receiver.loop = SimpleNamespace(udp_sampler=sampler)
  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 40, lambda *_args: None)
  assert all(all(payload[name] == snapshot[name] for name in snapshot) for payload, snapshot in zip(feedbacks, snapshots, strict=True))
  assert all(not payload["keyframe_request"] for payload in feedbacks)
  assert sampler.sample.call_count == 40
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage()]
  assert len(messages) == 4
  assert "udp_drops_delta=none" in messages[0] and "udp_drops_delta=20" in messages[1]
  assert "udp_drops_delta=none" in messages[2] and "udp_drops_delta=0" in messages[3]
  assert "udp_rmem_bytes=2" in messages[1] and "udp_rmem_peak_bytes=500" in messages[1]
  assert "udp_drops_total=120" in messages[1] and "udp_rcvbuf_bytes=2097152" in messages[1]


def test_blocked_sensor_cannot_stop_feedback_reconnect_or_asyncio_executor_shutdown(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  entered, release = threading.Event(), threading.Event()
  threads, feedbacks, failures = [], [], []
  samples_released, sample_threads, now = [], [], [0.0]

  def sample():
    sample_threads.append(threading.get_ident())
    entered.set()
    samples_released.append(release.wait(timeout=10))
    return {}

  def create_thread(**kwargs):
    thread = threading.Thread(**kwargs)
    threads.append(thread)
    return thread

  worker = ResourceSampleWorker(clock=lambda: now[0], thread_factory=create_thread)

  async def tick(_interval):
    if len(feedbacks) >= 35:
      raise asyncio.CancelledError
    now[0] += 1.0
    receiver.publish_rgb("healthy video", received_at=now[0])
    await asyncio.sleep(0.001)

  async def send(kind, payload):
    assert kind == KIND.feedback
    feedbacks.append(payload)

  def run():
    try:
      with pytest.raises(asyncio.CancelledError):
        asyncio.run(receiver._feedback())
    except BaseException as error:
      failures.append(error)

  monkeypatch.setattr(receiver._resources, "sample", sample)
  monkeypatch.setattr(receiver, "_resource_worker", worker)
  monkeypatch.setattr(receiver, "_send_control", send)
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "asyncio", SimpleNamespace(sleep=tick, to_thread=asyncio.to_thread))
  owner = threading.Thread(target=run, daemon=True)
  try:
    owner.start()
    assert entered.wait(2)
    owner.join(2)
    # Even asyncio.run's executor shutdown must finish before the sensor is
    # released. Merely moving its await into another task would fail here.
    assert not owner.is_alive() and not failures
    assert len(feedbacks) == 35 and not samples_released and not release.is_set()
    assert all(not item["video_stale"] for item in feedbacks)
    assert len(threads) == 1 and threads[0].daemon
    assert len(sample_threads) == 1 and sample_threads[0] != owner.ident
    another_session = h264_receiver.H264Receiver(None, HELLO_DATA)
    assert not worker.request(another_session._resources)
    assert worker.take(another_session._resources) is None
  finally:
    release.set()
    owner.join(2)
    for thread in threads:
      thread.join(2)
      assert not thread.is_alive()
  assert not owner.is_alive()
  assert samples_released == [True] and len(sample_threads) == 1
  # The late result cannot be accepted as a current sample after reconnect.
  assert worker.take(receiver._resources) is None


@pytest.mark.parametrize("completed_tick", [11, 16])
def test_resource_results_are_polled_after_feedback_and_old_reads_are_not_logged(monkeypatch, caplog, completed_tick):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  clock, jobs, events = [0.0], [], []

  def create_thread(**kwargs):
    jobs.append(lambda: kwargs["target"](*kwargs["args"]))
    return SimpleNamespace(start=lambda: None)

  worker = ResourceSampleWorker(clock=lambda: clock[0], thread_factory=create_thread)
  monkeypatch.setattr(receiver._resources, "sample", lambda: {"cpu_pct": 20.0, "system_cpu_pct": 12.5, "gpu_pct": 7,
                                                            "wifi_freq_mhz": 5180, "wifi_signal_dbm": -42, "extra": 7})
  formatter = h264_receiver.format_receiver_resources

  def format_sample(snapshot):
    # Completion must be consumed after this tick's feedback has been sent.
    events.append(("sample", clock[0]))
    return formatter(snapshot)

  monkeypatch.setattr(h264_receiver, "format_receiver_resources", format_sample)

  def update(tick, now):
    clock[0] = now
    if tick == 1:
      send = receiver._send_control

      async def observed_send(kind, payload):
        await send(kind, payload)
        events.append(("send", clock[0]))

      receiver._send_control = observed_send
    if tick == completed_tick:
      assert len(jobs) == 1
      jobs[0]()

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    feedbacks = run_feedback_ticks(monkeypatch, receiver, 18, update, resource_worker=worker)
  assert len(feedbacks) == 18
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_PI_RESOURCE_PERF" in record.getMessage()]
  if completed_tick == 11:
    assert len(messages) == 1 and "sample_age_ms=1000.0 | cpu_pct=20.0" in messages[0]
    assert events.index(("sample", 11)) == events.index(("send", 11)) + 1
    assert [p["pi_resource_age_ms"] for p in feedbacks if "pi_resource_age_ms" in p] == [2000.0]
    assert {k: v for k, v in feedbacks[11].items() if k.startswith("pi_")} == {
      "pi_cpu_pct": 20.0, "pi_system_cpu_pct": 12.5, "pi_gpu_pct": 7, "pi_resource_age_ms": 2000,
      "pi_wifi_freq_mhz": 5180, "pi_wifi_signal_dbm": -42,
    }
  else:
    assert not messages and all(kind == "send" for kind, _now in events)
    assert not any("pi_resource_age_ms" in p for p in feedbacks)


@pytest.mark.parametrize("operation", ["take", "request", "format"])
def test_optional_resource_failure_does_not_interrupt_feedback_or_flood_warnings(monkeypatch, caplog, operation):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  worker = SimpleNamespace(take=Mock(return_value=None), request=Mock(return_value=False))
  if operation == "format":
    worker.take.return_value = ({}, 0.1)
    monkeypatch.setattr(h264_receiver, "format_receiver_resources", Mock(side_effect=ValueError("bad diagnostic")))
  else:
    getattr(worker, operation).side_effect = ValueError("bad diagnostic")
  feedbacks = run_feedback_ticks(monkeypatch, receiver, 25, lambda *_args: None, resource_worker=worker)
  assert len(feedbacks) == 25
  messages = [record.getMessage() for record in caplog.records if "unavailable=" in record.getMessage()]
  assert messages == ["[CLUSTER_PI_RESOURCE_PERF] unavailable=ValueError"]


def test_receiver_stage_timings_average_only_present_valid_samples(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, _now):
    receiver.record_display(0.0, 0.02, 0.03,
                            scene_timings={"path": 0.01, "path_wait": 0.003, "path_labels": 0.002,
                                           "hud_cpu": 0.004, "hud": float("nan"), "prepare": -1},
                            display_timings={"rgb_surface": 0.002, "upload": True})
    if tick % 2 == 0:
      receiver.record_display(0.0, 0.02, 0.03, scene_timings={"path": 0.02}, display_timings={})

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    run_feedback_ticks(monkeypatch, receiver, 10, update)
  message = next(record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage())
  assert "scene_path_avg=13.3ms" in message and "hdmi_rgb_surface_avg=2.0ms" in message
  assert "scene_path_wait_avg=3.0ms" in message
  assert "scene_path_labels_avg=2.0ms" in message and "scene_hud_cpu_avg=4.0ms" in message
  assert "scene_hud_avg=" not in message and "scene_prepare_avg=" not in message and "hdmi_upload_avg=" not in message


def test_path_visibility_diagnostics_count_presented_async_frames_and_reset_each_window(monkeypatch, caplog):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  def update(tick, _now):
    reason = "path_visible" if tick <= 5 else "path_pending" if tick <= 7 else "path_expired"
    receiver.record_display(0, 0.01, 0.02, scene_timings={"path_async": 1, "path_expected": 1, reason: 1,
                                                        "path_reset": int(tick == 1)})
    receiver.record_display(0, 0.01, 0.02, presented=False,
                            scene_timings={"path_async": 1, "path_expired": 1})
    receiver.record_display(0, 0.01, 0.02, scene_timings={"path_async": 0, "path_expired": 1})

  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    run_feedback_ticks(monkeypatch, receiver, 20, update)
  messages = [record.getMessage() for record in caplog.records if "CLUSTER_H264_RX_PERF" in record.getMessage()]
  assert len(messages) == 2
  assert "path_async_frames=10" in messages[0] and "path_expected=10" in messages[0]
  assert "path_visible=5" in messages[0] and "path_pending=2" in messages[0] and "path_expired=3" in messages[0]
  assert "path_reset=1" in messages[0]
  assert "path_async_frames=10" in messages[1] and "path_visible=0" in messages[1]
  assert "path_expired=10" in messages[1] and "path_reset=0" in messages[1]


@pytest.mark.parametrize("width,height", [(8192, 480), (4096, 2160)])
def test_decoder_checks_dimensions_before_allocating_rgb(width, height):
  convert = Mock()
  frame = SimpleNamespace(width=width, height=height, to_ndarray=convert)
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)

  async def consume():
    receiver.stop_event = asyncio.Event()
    await receiver._consume_video(SimpleNamespace(recv=AsyncMock(return_value=frame)))
    assert receiver.stop_event.is_set()

  asyncio.run(consume())
  convert.assert_not_called()
  assert isinstance(receiver._async_error, ConnectionError) and "pixel budget" in str(receiver._async_error)


@pytest.mark.parametrize("cancel_during_conversion", [False, True])
def test_rgb_conversion_leaves_signaling_loop_responsive_and_has_only_one_conversion_in_flight(cancel_during_conversion):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  started, release = threading.Event(), threading.Event()
  owner, conversion_threads, received = threading.get_ident(), [], []

  def convert(**kwargs):
    assert kwargs == {"format": "rgb24"}
    conversion_threads.append(threading.get_ident())
    started.set()
    assert release.wait(timeout=2.0)
    return "decoded RGB"

  async def recv():
    received.append(True)
    if len(received) > 1:
      await asyncio.Event().wait()
    return SimpleNamespace(width=2, height=2, to_ndarray=convert)

  async def run():
    receiver.stop_event = asyncio.Event()
    task = asyncio.create_task(receiver._consume_video(SimpleNamespace(recv=recv)))
    try:
      for _ in range(200):
        if started.is_set():
          break
        await asyncio.sleep(0.001)
      assert started.is_set() and conversion_threads == [conversion_threads[0]]
      assert conversion_threads[0] != owner
      # A control callback still runs while RGB is deliberately blocked.
      receiver.publish_state({"state_seq": 7})
      assert receiver.state_revision == 1 and receiver.received_frames == 0
      if cancel_during_conversion:
        receiver.closing = True
        task.cancel()
      release.set()
      if not cancel_during_conversion:
        for _ in range(200):
          if receiver.received_frames:
            break
          await asyncio.sleep(0.001)
        assert receiver.received_frames == 1 and receiver.latest_rgb[0] == "decoded RGB"
    finally:
      release.set()
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task
    if cancel_during_conversion:
      assert receiver.received_frames == 0 and receiver.latest_rgb is None
  asyncio.run(run())


def test_native_frame_bypasses_busy_worker_and_preserves_order_when_gpu_falls_back(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = True
  old, queued, planar, last = (SimpleNamespace(width=8, height=8, index=i) for i in range(4))
  native = object()
  # The first two simulated frames have formats that require RGB.
  wrap = Mock(side_effect=lambda frame: native if frame is planar or frame is last else None)
  monkeypatch.setattr(h264_receiver.YuvCameraFrame, "from_frame", wrap)
  convert = Mock(side_effect=lambda frame: frame.index)
  monkeypatch.setattr(h264_receiver, "_make_rgb_converter", lambda: convert)

  async def run():
    receiver.stop_event = asyncio.Event()
    queue = asyncio.Queue()
    started, resume = asyncio.Event(), asyncio.Event()
    displayed = asyncio.Queue()
    publish = receiver._publish_video

    def observe(pixels, **kwargs):
      publish(pixels, **kwargs)
      displayed.put_nowait(pixels)

    async def run_worker(worker, frame):
      if frame is old:
        started.set()
        await resume.wait()
      return worker(frame)

    monkeypatch.setattr(receiver, "_publish_video", observe)
    monkeypatch.setattr(h264_receiver.asyncio, "to_thread", run_worker)
    task = asyncio.create_task(receiver._consume_video(SimpleNamespace(recv=queue.get)))
    try:
      queue.put_nowait(old)
      await asyncio.wait_for(started.wait(), 2)
      queue.put_nowait(queued)
      queue.put_nowait(planar)
      assert await asyncio.wait_for(displayed.get(), 2) is native
      assert receiver._stats["convert_count"] == 0
      assert receiver.take_updates(timeout=0)[0][0] is native
      # Rendering disabled the direct upload. Only subsequent pictures need
      # worker conversion; the old in-flight picture must never reappear.
      receiver.gpu_yuv = False
      queue.put_nowait(last)
      resume.set()
      assert await asyncio.wait_for(displayed.get(), 2) == last.index
      assert displayed.empty()
      assert [call.args[0].index for call in wrap.call_args_list] == [0, 1, 2]
      assert [call.args[0].index for call in convert.call_args_list] == [0, 3]
      assert receiver.received_frames == 2 and receiver.skipped_rgb == 2
      assert receiver._stats["convert_count"] == 1
    finally:
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task

  asyncio.run(run())


def test_decoded_rgb_replacement_preserves_latest_state_arrival_time():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.publish_state({"state_seq": 3}, received_at=10.0)
  receiver.publish_rgb("old decoded picture", received_at=10.1)
  receiver.publish_rgb("latest decoded picture", received_at=10.2)
  assert receiver.take_updates(timeout=0) == (("latest decoded picture", 10.2), ({"state_seq": 3}, 10.0))
  assert receiver.latest_state is None
  assert receiver.received_frames == 2 and receiver.dropped_frames == 1
  receiver.publish_rgb("next picture", received_at=10.3)
  assert receiver.take_updates(timeout=0) == (("next picture", 10.3), None)
  assert receiver.last_state_at == 10.0


def test_gpu_catchup_keeps_at_most_two_recent_rgb_frames_without_waiting(monkeypatch):
  now = [10.004]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_camera = True
  receiver.publish_rgb("one", received_at=10.0)
  assert receiver.take_updates(timeout=0) == (("one", 10.0), None)

  for number, decoded_at in enumerate((10.05, 10.06, 10.07), 2):
    now[0] = decoded_at + 0.004
    receiver.publish_rgb(number, received_at=decoded_at)
  receiver.publish_state({"state_seq": 1}, received_at=10.072)

  assert receiver.take_updates(timeout=0, catchup_at=10.071) == ((3, 10.06), ({"state_seq": 1}, 10.072))
  assert receiver.take_updates(timeout=0) == ((4, 10.07), None)
  assert receiver.last_video_at == 10.07 and receiver.dropped_frames == 1
  assert receiver._stats["rgb_catchup_dequeued"] == 1


@pytest.mark.parametrize("cost,delay,expected", [
  (0.013, 0.0, [2, 3, 4]), (0.022, 0.0, [3, 4]), (0.010, 0.012, [3, 4]), (0.010, 0.042, [4]),
])
def test_yuv_bursts_use_only_slots_that_fit_before_the_next_source_picture(monkeypatch, cost, delay, expected):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver.record_display(9.9, 9.901, 9.9 + cost)
  for frame in range(5):
    now[0] += 0.001
    receiver._publish_video(frame)
  now[0] += delay
  result = []
  while (video := receiver.take_updates(timeout=0)[0]) is not None:
    result.append(video[0])
    assert video[1] == pytest.approx(10.001 + video[0] * 0.001)
    now[0] += max(cost, 1 / 60)
  assert result == expected
  assert receiver.dropped_frames == 5 - len(expected)
  assert receiver._stats["rgb_catchup_dequeued"] == len(expected) - 1


@pytest.mark.parametrize("slot,ready", [(10.020, True), (10.040, False)])
def test_second_yuv_picture_wakes_early_wait_without_bypassing_display_slot(monkeypatch, slot, ready):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._publish_video("first")
  assert receiver.take_updates(timeout=0)[0] == ("first", 10.0)
  now[0] = 10.032
  receiver._publish_video("early")

  def deliver_during_wait(predicate, timeout):
    assert not predicate() and timeout == pytest.approx(0.012)
    now[0] = 10.035
    receiver._publish_video("next")
    assert predicate()
    return True

  with monkeypatch.context() as patch:
    patch.setattr(receiver.condition, "wait_for", deliver_during_wait)
    video, _ = receiver.take_updates(catchup_at=slot)
  if not ready:
    assert video is None
    now[0] = slot
    video, _ = receiver.take_updates(timeout=0, catchup_at=slot)
  assert video == ("early", 10.032)
  assert receiver.take_updates(timeout=0)[0] == ("next", 10.035)
  assert receiver.dropped_frames == 0


def test_visible_yuv_short_interval_is_smoothed_without_delaying_state_or_recovery(monkeypatch):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True

  def take():
    return receiver.take_updates(timeout=0, catchup_at=now[0] - 0.001)

  receiver._publish_video("first")
  assert take() == (("first", 10.0), None)
  now[0] = 10.032
  receiver._publish_video("early")
  receiver.publish_state({"state_seq": 3}, received_at=now[0])
  assert take() == (None, ({"state_seq": 3}, now[0]))
  assert receiver._yuv_due_at == pytest.approx(10.044)
  now[0] = 10.045
  assert take() == (("early", 10.032), None)
  now[0] = 10.108
  receiver._publish_video("late")
  assert take() == (("late", 10.108), None)
  now[0] = 10.61
  receiver._publish_video("recovered")
  assert take() == (("recovered", 10.61), None)
  now[0] += 0.008
  receiver._publish_video("burst")
  assert take() == (("burst", now[0]), None)
  assert receiver.dropped_frames == 0


@pytest.mark.parametrize("cost,delay,expected", [
  (1 / 60, 0, [1, 2, 3, 4, 5, 6]),
  (0.020, 0, [2, 3, 4, 5, 6]), (0.027, 0, [3, 4, 5, 6]), (0.020, 0.060, [5, 6]),
  (0.020, 0.074, [6]), (0.020, 0.100, [6]),
])
def test_yuv_recovery_limits_backlog_and_reserves_a_slot_for_the_latest_picture(monkeypatch, cost, delay, expected):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver.record_display(9.9, 9.901, 9.9 + cost)
  receiver._publish_video(0)
  for frame in range(1, 7):
    now[0] = 10.2 + frame * 0.001
    receiver._publish_video(frame)
  now[0] += delay
  result = []
  while (video := receiver.take_updates(timeout=0)[0]) is not None:
    result.append(video[0])
    assert video[1] == pytest.approx(10.2 + video[0] * 0.001)
    now[0] += cost
  assert result == expected
  assert receiver.dropped_frames == 7 - len(result)
  assert receiver._stats["yuv_recovery_dequeued"] == len(result) - 1


def test_yuv_following_batch_can_use_recovery_slots_without_another_long_gap(monkeypatch):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._publish_video(0)
  assert receiver.take_updates(timeout=0)[0] == (0, 10.)
  receiver.record_display(10., 10.003, 10.014, 10.)
  for frame in range(1, 5):
    now[0] = 10.05 + frame * 0.002
    receiver._publish_video(frame)
    if frame == 2:
      assert receiver._catchup_age(now[0]) == h264_receiver.PRESENTATION.yuv_catchup_age_s
  for frame in range(1, 5):
    assert receiver.take_updates(timeout=0)[0][0] == frame
    now[0] += 0.017
  assert receiver.dropped_frames == 0 and receiver._stats["yuv_recovery_dequeued"] == 3
  receiver._publish_video(5)
  assert receiver._catchup_age(now[0]) == h264_receiver.PRESENTATION.yuv_catchup_age_s


@pytest.mark.parametrize("pts,expected,skipped", [
  (1.05, 3, 2), (1.48, 1, 0), (None, 1, 0), (0.0, 1, 0),
])
def test_yuv_burst_skips_only_proven_stale_predecessors_and_always_keeps_latest(monkeypatch, pts, expected, skipped):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._camera_delay.decoded.append((10., 1.0))
  receiver.record_display(10., 10.003, 10.015, 10.)
  receiver._last_rgb_published_at = 10.
  for frame in range(1, 4):
    now[0] = 10.75 + frame * 0.001
    if pts is not None:
      receiver._camera_delay.decoded.append((now[0], pts + (frame - 1) * 0.05))
    receiver._publish_video(frame)
  assert receiver.take_updates(timeout=0)[0][0] == expected
  assert receiver.dropped_frames == receiver._stats["yuv_stale_skipped"] == skipped
  if skipped:
    assert receiver.take_updates(timeout=0)[0] is None


def test_yuv_burst_budget_survives_a_single_slow_flip_but_never_retimes_old_video(monkeypatch):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._publish_video(0)
  receiver.take_updates(timeout=0)
  receiver.record_display(10., 10.003, 10.017)
  receiver.record_display(10.1, 10.120, 10.135)
  for frame in range(4):
    now[0] = 10.4 + frame * 0.002
    receiver._publish_video(frame)
  assert receiver.take_updates(timeout=0)[0] == (0, 10.4)
  # A second long flip consumes the actual budget regardless of the estimate.
  now[0] += 0.080
  assert receiver.take_updates(timeout=0)[0] == (3, pytest.approx(10.406))
  assert receiver.dropped_frames == 2
  receiver.set_camera_view_hidden(True)
  assert receiver._presentation_cost == 0


@pytest.mark.parametrize("reset", ["empty", "park", "hidden", "screen_off", "expired", "rgb"])
def test_yuv_recovery_is_temporary_and_only_for_visible_direct_video(monkeypatch, reset):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._publish_video(0)
  receiver.take_updates(timeout=0)
  now[0] += 0.15
  receiver._publish_video(1)
  now[0] += 0.05
  receiver._publish_video(2)
  assert receiver.take_updates(timeout=0)[0][0] == 1
  assert receiver._stats["yuv_recovery_dequeued"] == 1
  if reset == "empty":
    assert receiver.take_updates(timeout=0)[0][0] == 2
  elif reset == "park":
    receiver.set_park_page_visible(True)
    receiver.set_park_page_visible(False)
  elif reset == "hidden":
    receiver.set_camera_view_hidden(True)
    receiver.set_camera_view_hidden(False)
  elif reset == "screen_off":
    receiver.screen_off = True
  elif reset == "expired":
    for i in range(3):
      now[0] += 0.05
      receiver._publish_video(3 + i)
  now[0] += 0.05
  (receiver.publish_rgb if reset == "rgb" else receiver._publish_video)("fresh")
  receiver.screen_off = False
  assert receiver.take_updates(timeout=0)[0][0] == "fresh"
  assert receiver._stats["yuv_recovery_dequeued"] == 1


@pytest.mark.parametrize("toggle", ["set_camera_view_hidden", "set_park_page_visible", "screen_off"])
def test_quick_reopen_displays_only_latest_yuv_picture(monkeypatch, toggle):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._publish_video(0)
  receiver.take_updates(timeout=0)
  for frame in range(1, 6):
    now[0] = 10.2 + frame * 0.001
    receiver._publish_video(frame)
  assert len(receiver._burst_frames) == 4
  if toggle == "screen_off":
    receiver.screen_off = True
  else:
    getattr(receiver, toggle)(True)
    getattr(receiver, toggle)(False)
  assert receiver.take_updates(timeout=0)[0][0] == 5
  assert receiver._catchup_age(now[0]) == h264_receiver.PRESENTATION.yuv_catchup_age_s
  assert receiver.dropped_frames == 4
  assert receiver.take_updates(timeout=0) == (None, None)


def test_exit_yuv_burst_on_hidden_camera_or_new_nonburst_picture(monkeypatch):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  for frame in range(3):
    now[0] += 0.001
    receiver._publish_video(frame)
  receiver.set_camera_view_hidden(True)
  assert receiver.take_updates(timeout=0)[0][0] == 2
  assert receiver.dropped_frames == 2
  receiver.set_camera_view_hidden(False)
  for frame in range(3):
    now[0] += 0.001
    receiver._publish_video(frame)
  now[0] += 0.05
  receiver._publish_video(3)
  assert receiver.take_updates(timeout=0)[0][0] == 3
  assert receiver.dropped_frames == 5 and receiver.take_updates(timeout=0) == (None, None)


@pytest.mark.parametrize("age,expected", [(0.035, "first"), (0.041, "second")])
def test_yuv_burst_expires_before_one_source_interval(monkeypatch, age, expected):
  now = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._publish_video("first")
  now[0] += 0.012
  receiver._publish_video("second")
  now[0] = 10.0 + age
  assert receiver.take_updates(timeout=0)[0][0] == expected
  assert receiver.dropped_frames == int(expected == "second")


def test_yuv_burst_waits_for_existing_slot_without_blocking_state_or_changing_source_timestamps(monkeypatch):
  now = [10.004]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_yuv = receiver.gpu_camera = True
  receiver._publish_video("first", 10.0)
  now[0] = 10.012
  receiver._publish_video("second", 10.011)
  receiver.publish_state({"state_seq": 7})
  assert receiver.take_updates(timeout=0, catchup_at=10.016) == (None, ({"state_seq": 7}, 10.012))
  assert receiver.take_updates(timeout=0, catchup_at=10.016) == (None, None)
  now[0] = 10.016
  assert receiver.take_updates(timeout=0, catchup_at=10.016) == (("first", 10.0), None)
  assert receiver.take_updates(timeout=0) == (("second", 10.011), None)
  assert receiver.dropped_frames == 0


@pytest.mark.parametrize("skip", ["expired", "render_not_due", "pending_picture", "cpu", "screen_off", "outside_burst", "parked", "menu"])
def test_rgb_catchup_uses_latest_when_previous_frame_is_not_eligible(monkeypatch, skip):
  now = [10.004]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  receiver.gpu_camera = skip != "cpu"
  receiver.screen_off = skip == "screen_off"
  receiver.gpu_yuv = skip in ("parked", "menu", "pending_picture")
  receiver._park_page_visible = skip == "parked"
  receiver.set_camera_view_hidden(skip == "menu")
  receiver.publish_rgb("previous", received_at=10.0)
  decoded_at = 10.026 if skip == "outside_burst" else 10.012
  now[0] = decoded_at + 0.004
  receiver.publish_rgb("latest", received_at=decoded_at)
  if skip == "expired":
    now[0] = 10.035
  catchup_at = {"render_not_due": 10.02, "pending_picture": float("inf")}.get(skip)

  assert receiver.take_updates(timeout=0, catchup_at=catchup_at) == (("latest", decoded_at), None)
  assert receiver.dropped_frames == 1
  assert receiver._stats["rgb_catchup_dequeued"] == 0


def test_decoded_burst_converts_only_the_latest_pending_picture_and_keeps_control_responsive():
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  started, release = threading.Event(), threading.Event()
  converted, decoded = [], []

  def frame(index):
    def convert(**_kwargs):
      converted.append(index)
      if index == 0:
        started.set()
        assert release.wait(timeout=2)
      return index
    return SimpleNamespace(width=2, height=2, to_ndarray=convert)

  async def run():
    queued = asyncio.Queue()
    receiver.stop_event = asyncio.Event()

    async def recv():
      index = await queued.get()
      decoded.append(index)
      return frame(index)

    task = asyncio.create_task(receiver._consume_video(SimpleNamespace(recv=recv)))
    try:
      queued.put_nowait(0)
      for _ in range(200):
        if started.is_set():
          break
        await asyncio.sleep(0.001)
      assert started.is_set()
      queued.put_nowait(1)
      queued.put_nowait(2)
      await asyncio.sleep(0.02)
      receiver.publish_state({"state_seq": 9})
      assert receiver.state_revision == 1
      release.set()
      for _ in range(200):
        if receiver.latest_rgb is not None and receiver.latest_rgb[0] == 2:
          break
        await asyncio.sleep(0.001)
      assert decoded == [0, 1, 2]  # All reference pictures were decoded first.
      assert converted == [0, 2]
      assert receiver.latest_rgb[0] == 2
      assert receiver.decoded_frames == 3 and receiver.skipped_rgb == 1
    finally:
      release.set()
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task

  asyncio.run(run())


def test_video_freshness_and_rgb_timing_include_worker_scheduling(monkeypatch):
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  clock = [10.0]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: clock[0]))

  def convert(**_kwargs):
    clock[0] = 10.05
    return "RGB pixels"

  async def run_worker(converter, frame):
    clock[0] = 10.01
    result = converter(frame)
    clock[0] = 10.07
    return result

  monkeypatch.setattr(h264_receiver.asyncio, "to_thread", run_worker)

  async def run():
    receiver.stop_event = asyncio.Event()
    first = True

    async def recv():
      nonlocal first
      if not first:
        await asyncio.Event().wait()
      first = False
      return SimpleNamespace(width=2, height=2, to_ndarray=convert)

    task = asyncio.create_task(receiver._consume_video(SimpleNamespace(recv=recv)))
    try:
      for _ in range(200):
        if receiver.latest_rgb is not None:
          break
        await asyncio.sleep(0.001)
      assert receiver.latest_rgb == ("RGB pixels", 10.0)
      assert receiver._stats["convert"] == pytest.approx(0.07)
      assert h264_receiver._rgb_worker_metrics(receiver._stats) == pytest.approx({
        "rgb_dispatch_wait_avg_ms": 10, "rgb_worker_avg_ms": 40, "rgb_resume_wait_avg_ms": 20,
      })
    finally:
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task

  asyncio.run(run())


@pytest.mark.parametrize("changes", [
  {"codec": "unsupported"}, {"transport": "tcp"}, {"camera": "unknown"}, {"width": 100000},
  {"width": True}, {"fps": 0}, {"width": 4096, "height": 2160},
])
def test_invalid_hello_cannot_start_decoder_or_allocate_a_huge_scene(changes):
  with pytest.raises(ValueError):
    h264_receiver.H264Receiver(None, {**HELLO_DATA, **changes})


def test_receiver_validates_h264_hello_before_starting_video(monkeypatch):
  c4_sock, pi_sock = socket.socketpair()
  display = SimpleNamespace(pump_events=lambda: True)
  called = []
  monkeypatch.setattr(cluster_receiver, "receive_h264_session", lambda sock, screen, hello, timeout, maximum:
                      called.append((sock, screen, hello, timeout, maximum)) or 5)
  try:
    c4_sock.sendall(pack_control(KIND.hello, HELLO_DATA))
    assert cluster_receiver.receive_frames(pi_sock, display, max_frames=5, frame_timeout=0.5) == 5
    assert called == [(pi_sock, display, HELLO_DATA, 0.5, 5)]
  finally:
    c4_sock.close()
    pi_sock.close()


def test_receiver_rejects_non_hello_h264_packet_without_entering_video_mode():
  c4_sock, pi_sock = socket.socketpair()
  try:
    c4_sock.sendall(pack_control(KIND.state, {}))
    with pytest.raises(ValueError, match=r"Expected H\.264 session hello"):
      cluster_receiver.receive_frames(pi_sock, SimpleNamespace(pump_events=lambda: True), frame_timeout=0.5)
  finally:
    c4_sock.close()
    pi_sock.close()


def test_failure_after_taking_updates_is_not_mistaken_for_normal_session_completion(monkeypatch):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  scene = SimpleNamespace(close=Mock())
  error = ConnectionError("receiver failed between the update and completion checks")
  receiver = SimpleNamespace(condition=threading.Condition(), last_video_at=None, last_state_at=None,
                             screen_off=False, done=False, received_frames=0, start=Mock(), close=Mock())

  def take_updates(timeout=0.02, *, catchup_at=None):
    if receiver.done:
      raise error
    receiver.done = True
    return None, None

  receiver.take_updates = take_updates
  monkeypatch.setattr(h264_scene, "H264Scene", lambda *_args: scene)
  monkeypatch.setattr(h264_receiver, "H264Receiver", lambda *_args: receiver)
  display = SimpleNamespace(pump_events=lambda: True, screen_off=True)
  with pytest.raises(ConnectionError, match="between the update and completion checks"):
    h264_receiver.receive_h264_session(None, display, HELLO_DATA)
  receiver.close.assert_called_once()
  scene.close.assert_called_once()


def test_failed_session_releases_renderer_without_waiting_for_cyclic_gc(monkeypatch):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  scene_class = h264_scene.H264Scene
  renderers = []

  def create_scene(*_args):
    scene = scene_class(Path(__file__).resolve().parents[5] / "assets")
    renderers.append(weakref.ref(scene.renderer))
    return scene

  receiver = SimpleNamespace(condition=threading.Condition(), start=Mock(), close=Mock(),
                             take_updates=Mock(side_effect=ConnectionError("C4 reset connection")))
  monkeypatch.setattr(h264_scene, "H264Scene", create_scene)
  monkeypatch.setattr(h264_receiver, "H264Receiver", lambda *_args: receiver)
  retained_error = None
  was_enabled = gc.isenabled()
  gc.disable()
  try:
    try:
      h264_receiver.receive_h264_session(None, SimpleNamespace(pump_events=lambda: True), HELLO_DATA)
    except ConnectionError as error:
      # Keep the traceback and its receive_h264_session frame alive, as the
      # worker's saved exception can do across a rapid reconnect.
      retained_error = error
    assert retained_error is not None and retained_error.__traceback__ is not None
    assert renderers[0]() is None
  finally:
    retained_error = None
    if was_enabled:
      gc.enable()


@pytest.mark.parametrize("layered", [False, True])
@pytest.mark.parametrize("camera_waiting", [False, True])
def test_receive_session_opens_park_from_metadata_and_dismisses_it_without_new_frames(monkeypatch, layered, camera_waiting):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import display_controls, h264_scene

  scene = h264_scene.H264Scene(Path(__file__).resolve().parents[5] / "assets", clock=lambda: 10.0)
  monkeypatch.setattr(h264_scene, "H264Scene", lambda *_args: scene)
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: 10.0))
  state = {"model_valid": False, "hud": {"parked": True}, "path": {}, "car_state_age_ms": 15.0}
  video = (np.zeros((64, 128, 3), np.uint8), 9.8) if camera_waiting else None
  receiver = SimpleNamespace(condition=threading.Condition(), start=Mock(), close=Mock(), done=False,
                             received_frames=0, gpu_camera=False, record_display=Mock())
  updates = iter(((video, (state, 10.0)), (None, None)))

  def take_updates(timeout, **kwargs):
    rgb, metadata = next(updates, (None, None))
    if pump_events.call_count == 2:
      receiver.done = True
    return rgb, metadata

  receiver.take_updates = take_updates
  monkeypatch.setattr(h264_receiver, "H264Receiver", lambda *_args: receiver)
  controls = display_controls.DisplayControls(None)
  sent = Mock(return_value=True)

  def dismiss_park():
    if pump_events.call_count == 2:
      assert controls.park_visible
      assert controls._swipe_park(True)
    return True

  class Display(SimpleNamespace):
    @property
    def park_visible(self):
      return controls.park_visible

  pump_events = Mock(side_effect=dismiss_park)
  display = Display(pump_events=pump_events, can_present_layers=layered,
                    send_layers=sent, send_rgb=sent, show_waiting=Mock(return_value=True),
                    set_park_available=controls.set_park_available, set_park_presented=Mock())

  assert h264_receiver.receive_h264_session(None, display, HELLO_DATA, frame_timeout=0.1) == 0
  assert sent.call_count == (1 if camera_waiting else 2)
  assert display.show_waiting.call_count == int(camera_waiting)
  presented = [call.kwargs["parked"] for call in receiver.record_display.call_args_list]
  assert presented == ([True] if camera_waiting else [True, False])
  assert [call.args[0] for call in display.set_park_presented.call_args_list] == presented
  assert not controls.park_visible


@pytest.mark.parametrize("exit_park", ["swipe", "gear"])
def test_park_uses_metadata_cadence_and_returns_to_latest_rgb(monkeypatch, exit_park):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  now = [10.0]
  scene = h264_scene.H264Scene(Path(__file__).resolve().parents[5] / "assets", clock=lambda: now[0])
  monkeypatch.setattr(h264_scene, "H264Scene", lambda *_args: scene)
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  park = {"model_valid": False, "hud": {"parked": True}, "path": {}, "car_state_age_ms": 0.0}
  receiver = SimpleNamespace(condition=threading.Condition(), start=Mock(), close=Mock(), done=False, received_frames=0,
                             last_video_at=None, gpu_camera=True, record_display=Mock(), record_pending_replacement=Mock(),
                             set_park_page_visible=Mock())
  display = SimpleNamespace(pump_events=lambda: True, can_present_layers=True, compositor_backend="pi_gpu_camera",
                            park_visible=True, park_pairing_status="", park_upload_status=lambda: (
                              True, "park_upload_logs", "running" if now[0] >= 10.1 else "idle", None))
  views = []

  def send_layers(_image):
    views.append((now[0], scene.last_status.get("parked", False), int(scene._video[0, 0, 0]),
                  scene._park_upload_status[2], scene.park_pairing_status))
    return True

  display.send_layers = send_layers
  leave_at = 10.39
  ticks = iter((10.0, 10.05, 10.10, 10.25, 10.30, 10.33, 10.37, leave_at))

  def take_updates(timeout, **_kwargs):
    tick = next(ticks, None)
    if tick is None:
      receiver.done = True
      return None, None
    now[0] = tick
    if tick == leave_at:
      display.park_visible = exit_park != "swipe"
      state = {**park, "hud": {"parked": False}} if exit_park == "gear" else None
      return None, (state, tick) if state else None
    if tick == 10.33:
      display.park_pairing_status = "pairing"
    receiver.received_frames += 1
    receiver.last_video_at = tick
    rgb = np.full((64, 128, 3), receiver.received_frames, dtype=np.uint8)
    return (rgb, tick), None if tick in (10.05, 10.30) else (park, tick)

  receiver.take_updates = take_updates
  monkeypatch.setattr(h264_receiver, "H264Receiver", lambda *_args: receiver)
  assert h264_receiver.receive_h264_session(None, display, HELLO_DATA) == 7
  assert views[:3] == [(10.0, True, 1, "idle", ""), (10.25, True, 4, "running", ""), (10.33, True, 6, "running", "pairing")]
  assert [(t, parked, rgb) for t, parked, rgb, *_ in views[3:]] == [(leave_at, False, 7)]
  for update in receiver.record_display.call_args_list[:3]:
    assert update.args[3] is not None and update.kwargs["parked"] and not update.kwargs["camera_visible"]
  receiver.record_pending_replacement.assert_not_called()
  visibility = [call.args[0] for call in receiver.set_park_page_visible.call_args_list]
  assert [(a, b) for a, b in pairwise(visibility) if a != b] == [(False, True), (True, False)]
  assert visibility[-1] is False


@pytest.mark.parametrize("coalesce_exit", [False, True])
def test_park_metadata_gaps_hold_then_wait_until_valid_gear(monkeypatch, coalesce_exit):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import display_controls, h264_scene

  now = [10.0]
  scene = h264_scene.H264Scene(Path(__file__).resolve().parents[5] / "assets", clock=lambda: now[0])
  receiver = h264_receiver.H264Receiver(None, HELLO_DATA)
  monkeypatch.setattr(h264_scene, "H264Scene", lambda *_args: scene)
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(h264_receiver, "H264Receiver", lambda *_args: receiver)
  receiver.start = receiver.close = Mock()
  controls = display_controls.DisplayControls(None)

  class Display:
    screen_off = can_present_layers = False
    set_park_available = staticmethod(controls.set_park_available)
    set_park_touch = staticmethod(controls.set_park_touch)
    pump_events = staticmethod(lambda: True)
    show_waiting = Mock(return_value=True)

    @property
    def park_visible(self):
      return controls.park_visible

    def send_rgb(self, image):
      shown.append((now[0], scene.last_status.get("parked", False)))
      return True

  park = {"model_valid": False, "hud": {"parked": True}, "path": {}, "car_state_age_ms": 0.0}
  unknown = {**park, "hud": {}}
  drive = {**park, "hud": {"parked": False}}
  # Fresh P, 896ms with no state, unknown gear, queued non-P older than
  # its source validity, expired legacy non-P, a long gap, then fresh P/D.
  steps = iter([(10.0, park, 10.0), (10.896, None, None), (11.0, unknown, 11.0),
                (11.7, {**drive, "car_state_age_ms": 300}, 11.4),
                (12.1, {k: v for k, v in drive.items() if k != "car_state_age_ms"}, 11.55),
                (13.1, None, None), (13.3, park, 13.3), (13.9, None, None), (14.0, drive, 14.0)])
  shown, touch = [], {}
  take = receiver.take_updates

  def step(**_kwargs):
    touch[now[0]] = bool(controls._park_targets)
    sample = next(steps, None)
    if sample is None:
      receiver.done = True
      return None, None
    now[0], state, at = sample
    if state is not None:
      receiver.publish_state(state, received_at=at)
      if coalesce_exit and at == 14.0:
        receiver.publish_state(unknown, received_at=at)
    receiver.publish_rgb(np.zeros((64, 128, 3), dtype=np.uint8), received_at=now[0])
    return take(timeout=0)

  receiver.take_updates = step
  display = Display()
  h264_receiver.receive_h264_session(None, display, HELLO_DATA)
  assert shown == [(10.0, True), (13.3, True), (14.0, False)]
  display.show_waiting.assert_called_once_with(allow_pairing=False)
  assert touch[10.0] and touch[13.3]
  assert not any(touch[t] for t in (10.896, 11.0, 11.7, 12.1, 13.1, 13.9, 14.0))


@pytest.mark.parametrize("gear_change", ["after_touch", "before_touch", "while_rendering"])
def test_park_touch_target_requires_a_presented_park_screen_and_latest_gear(monkeypatch, gear_change):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  now = [10.0]
  scene = h264_scene.H264Scene(Path(__file__).resolve().parents[5] / "assets", clock=lambda: now[0])
  monkeypatch.setattr(h264_scene, "H264Scene", lambda *_args: scene)
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  park = {"model_valid": False, "hud": {"parked": True}, "path": {}, "car_state_age_ms": 15.0, "rotate_180": True}
  statuses = iter((park, {**park, "hud": {"parked": False}}, None, None))
  sent = Mock(return_value=True)

  def latest_parked_at(_now):
    if gear_change == "while_rendering":
      return not scene.last_status.get("parked", False)
    return gear_change != "before_touch" or not sent.call_count

  receiver = SimpleNamespace(condition=threading.Condition(), start=Mock(), close=Mock(), done=False,
                             received_frames=0, gpu_camera=False, record_display=Mock(),
                             parked_at=latest_parked_at)

  def take_updates(timeout, *, catchup_at=None):
    state = next(statuses)
    now[0] += 0.1
    if state is None:
      receiver.done = True
    return None, None if state is None else (state, now[0])

  receiver.take_updates = take_updates
  monkeypatch.setattr(h264_receiver, "H264Receiver", lambda *_args: receiver)
  touch = Mock()
  targets = []

  def pump_events():
    targets.append(touch.call_args.args)
    return True

  display = SimpleNamespace(pump_events=pump_events, can_present_layers=False, send_rgb=sent,
                            show_waiting=Mock(), set_park_touch=touch, park_upload_status=lambda: (True, None, "idle", None),
                            park_visible=True, set_park_available=Mock())
  assert h264_receiver.receive_h264_session(None, display, HELLO_DATA) == 0
  assert sent.call_count == (1 if gear_change == "while_rendering" else 2)
  assert targets == [(), ((1920, 480), True) if gear_change == "after_touch" else (), ()]
  assert touch.call_args.args == ()
  assert display.set_park_available.call_args.args == (False,)


@pytest.mark.parametrize("stall", ["none", "both", "video_only", "short_timeout", "short_timeout_race"])
@pytest.mark.parametrize("layered", [False, True])
def test_scene_updates_preserve_arrival_times_and_sdl_stays_on_caller_thread(monkeypatch, caplog, stall, layered):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  owner = threading.get_ident()
  now, scenes, receivers, presented, waiting, camera_visibility = [10.0], [], [], [], [], []
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))

  class Scene:
    def __init__(self, *_args):
      self.states, self.videos = [], []
      scenes.append(self)

    def update(self, state, received_at, *, take_ownership):
      assert take_ownership
      self.states.append((state, received_at))

    def set_video(self, rgb, received_at, take_ownership=False):
      assert take_ownership
      self.videos.append((rgb, received_at))

    def _make_image(self):
      assert threading.get_ident() == owner
      self.last_status = {"video_fresh": now[0] - self.videos[-1][1] <= 0.5}
      return f"scene {len(self.videos)}"

    def render(self):
      assert not layered
      return self._make_image()

    def render_layers(self):
      assert layered
      return self._make_image()

    def close(self):
      pass

  class Receiver:
    def __init__(self, *_args):
      self.condition = threading.Condition()
      self.received_frames = self.displayed_frames = 0
      self.last_video_at = None
      self.last_state_at = 9.98
      self.screen_off = self.done = self.closed = False
      self.step = 0
      receivers.append(self)

    def start(self):
      pass

    def take_updates(self, timeout=0.02, *, catchup_at=None):
      self.step += 1
      if self.step == 1:
        self.received_frames = 1
        self.last_video_at = 9.99
        return ("first RGB", 9.99), ({"state_seq": 1}, 9.98)
      if stall in ("short_timeout", "short_timeout_race") and self.step == 2:
        now[0] = 10.21
        self.last_state_at = 10.2
        return None, ({"state_seq": 2}, self.last_state_at)
      if stall == "short_timeout" and self.step == 3:
        now[0] = 10.6
        self.last_state_at = 10.59
        return None, ({"state_seq": 3}, self.last_state_at)
      if stall == "short_timeout_race" and self.step == 3:
        # Simulate publication just after the owner's dequeue returned empty.
        now[0] = self.last_video_at = 10.3
        return None, None
      if stall in ("both", "video_only") and self.step == 2:
        now[0] = 10.6
        if stall == "video_only":
          self.last_state_at = 10.59
          return None, ({"state_seq": 2}, self.last_state_at)
        return None, None
      if stall in ("both", "video_only") and self.step == 3:
        now[0] = 12.01
        if stall == "video_only":
          self.last_state_at = 12.0
          return None, ({"state_seq": 3}, self.last_state_at)
        return None, None
      if stall == "both" and self.step == 4:
        now[0] = 12.02
        return None, None
      if stall == "video_only":
        if self.step in (4, 5):
          now[0] = 12.7 if self.step == 4 else 12.71
          return None, None
        if self.step == 6:
          now[0] = self.last_state_at = 12.8
          return None, ({"state_seq": 4}, self.last_state_at)
        assert "[CLUSTER_H264_RESUMED]" not in caplog.text
        now[0] = 12.9
      elif stall == "short_timeout":
        assert "[CLUSTER_H264_RESUMED]" not in caplog.text
        now[0] = 10.7
      elif stall == "short_timeout_race":
        assert "[CLUSTER_H264_RESUMED]" not in caplog.text
        now[0] = 10.3
      else:
        now[0] = 12.1 if stall == "both" else 10.1
      self.received_frames = 2
      self.last_video_at = now[0]
      return ("second RGB", now[0]), None

    def close(self):
      self.closed = True

    def record_display(self, _started, _rendered, _displayed, _video_at, presented, **_kwargs):
      camera_visibility.append(_kwargs["camera_visible"])
      self.displayed_frames += int(presented)

  def present(image):
    assert threading.get_ident() == owner
    presented.append((now[0], image))
    return True

  display = SimpleNamespace(pump_events=lambda: threading.get_ident() == owner, screen_off=False,
                            send_rgb=present, show_waiting=lambda: waiting.append(now[0]) or True,
                            last_frame_presented=True, can_present_layers=layered, send_layers=present,
                            compositor_backend="pi_gpu_camera" if layered else "cpu_scene")
  monkeypatch.setattr(h264_scene, "H264Scene", Scene)
  monkeypatch.setattr(h264_receiver, "H264Receiver", Receiver)
  with caplog.at_level(logging.INFO, logger="cluster_receiver"):
    frame_timeout = 0.2 if stall in ("short_timeout", "short_timeout_race") else 2.0
    assert h264_receiver.receive_h264_session(None, display, HELLO_DATA, frame_timeout=frame_timeout, max_frames=2) == 2
  if stall == "video_only":
    # Fresh metadata keeps the HUD updating on the camera waiting pane even
    # after 2s, and restores that pane when metadata returns by itself.
    assert presented == [(10.0, "scene 1"), (10.6, "scene 1"), (12.01, "scene 1"), (12.8, "scene 1"), (12.9, "scene 2")]
    assert waiting == [12.7]
    assert camera_visibility == [True, False, False, False, True]
    assert scenes[0].states == [({"state_seq": seq}, stamp) for seq, stamp in enumerate((9.98, 10.59, 12.0, 12.8), 1)]
  elif stall == "short_timeout":
    # The full waiting screen keeps the last video hidden until the scene
    # considers it stale and can draw a metadata-only frame.
    assert presented == [(10.0, "scene 1"), (10.6, "scene 1"), (10.7, "scene 2")]
    assert waiting == [10.21]
    assert camera_visibility == [True, False, True]
    assert scenes[0].states == [({"state_seq": seq}, stamp) for seq, stamp in enumerate((9.98, 10.2, 10.59), 1)]
  elif stall == "short_timeout_race":
    assert presented == [(10.0, "scene 1"), (10.3, "scene 2")]
    assert waiting == [10.21]
    assert camera_visibility == [True, True]
    assert scenes[0].states == [({"state_seq": 1}, 9.98), ({"state_seq": 2}, 10.2)]
  elif stall == "both":
    assert presented == [(10.0, "scene 1"), (10.6, "scene 1"), (12.1, "scene 2")]
    assert waiting == [12.01]
    assert camera_visibility == [True, False, True]
    assert scenes[0].states == [({"state_seq": 1}, 9.98)]
  else:
    assert presented == [(10.0, "scene 1"), (10.1, "scene 2")]
    assert not waiting
    assert camera_visibility == [True, True]
    assert scenes[0].states == [({"state_seq": 1}, 9.98)]
  assert caplog.text.count("[CLUSTER_H264_RESUMED]") == int(stall != "none")
  assert scenes[0].videos == [("first RGB", 9.99), ("second RGB", presented[-1][0])]
  assert receivers[0].closed and receivers[0].displayed_frames == len(presented)
  assert receivers[0].gpu_camera == layered


@pytest.mark.parametrize("render_cost,display_cost,screen_off", [
  (0.025, 0.014, False), (0.037, 0.014, False), (0.045, 0.014, False),
  (0.08, 0.014, False), (0.025, 0.014, True),
])
def test_render_deadlines_preserve_phase_without_discarding_a_slot_after_overrun(monkeypatch, render_cost, display_cost, screen_off):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  clock, starts, waits, receivers = [1.0], [], [], []
  jitter = (0.0, -0.003, 0.004, -0.001, 0.002)
  arrivals = [1.0 + index * 0.05 + jitter[index % len(jitter)] for index in range(100)]
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: clock[0]))

  class Scene:
    def __init__(self, *_args):
      pass

    def update(self, *_args, **_kwargs):
      pass

    def set_video(self, *_args, **_kwargs):
      pass

    def render(self):
      starts.append(clock[0])
      clock[0] += render_cost
      return "composed RGB"

    def close(self):
      pass

  class Receiver:
    def __init__(self, *_args):
      self.condition = threading.Condition()
      self.received_frames = 0
      self.last_video_at = self.last_state_at = None
      self._last_camera_display_at = self._last_display_at = 0.95
      self.screen_off = self.done = self.closed = False
      receivers.append(self)

    def start(self):
      pass

    def take_updates(self, timeout=0.02, *, catchup_at=None):
      waits.append(timeout)
      assert 0.0 <= timeout <= 0.02
      assert len(waits) < 2000, "A receiver with no pending updates must block, not spin"
      wake_at = clock[0] + timeout
      if self.received_frames < len(arrivals) and arrivals[self.received_frames] <= wake_at:
        clock[0] = max(clock[0], arrivals[self.received_frames])
        while self.received_frames < len(arrivals) and arrivals[self.received_frames] <= clock[0]:
          self.last_video_at = self.last_state_at = arrivals[self.received_frames]
          self.received_frames += 1
        return ("decoded RGB", self.last_video_at), None
      assert timeout > 0.0, "A due pending render must run before another empty poll"
      clock[0] = wake_at
      return None, None

    def record_display(self, *_args, **_kwargs):
      pass

    def close(self):
      self.closed = True

  def present(_image):
    clock[0] += display_cost
    return True

  monkeypatch.setattr(h264_scene, "H264Scene", Scene)
  monkeypatch.setattr(h264_receiver, "H264Receiver", Receiver)
  display = SimpleNamespace(pump_events=lambda: True, screen_off=screen_off, send_rgb=present, last_frame_presented=True)
  assert h264_receiver.receive_h264_session(None, display, HELLO_DATA, max_frames=100) == 100
  assert receivers[0].closed
  if screen_off:
    assert not starts
    assert all(timeout == 0.02 for timeout in waits)
    assert receivers[0]._last_camera_display_at is None and receivers[0]._last_display_at is None
  elif render_cost + display_cost < 0.05:
    # Replay the previous fixed-poll/reset-to-now policy with the same
    # arrivals and work. A pending picture can miss the next 50ms slot.
    legacy_now, legacy_last, legacy_index, legacy_frames = 1.0, 0.0, 0, 0
    legacy_pending = False
    while legacy_index < len(arrivals):
      if arrivals[legacy_index] <= legacy_now + 0.02:
        legacy_now = max(legacy_now, arrivals[legacy_index])
        while legacy_index < len(arrivals) and arrivals[legacy_index] <= legacy_now:
          legacy_index += 1
          legacy_pending = True
      else:
        legacy_now += 0.02
      if legacy_pending and legacy_now - legacy_last >= 0.05:
        legacy_last = legacy_now
        legacy_now += render_cost + display_cost
        legacy_frames += 1
        legacy_pending = False
    assert legacy_frames <= 86
    assert len(starts) >= 96
    assert (len(starts) - 1) / (starts[-1] - starts[0]) >= 19.5
    assert any(0.0 < timeout < 0.015 for timeout in waits)
  else:
    work = render_cost + display_cost
    # Work that just exceeds 50 ms must run near its actual throughput,
    # instead of alternating between two 50 ms deadlines (~10 FPS).
    expected_fps = 1.0 / work
    actual_fps = (len(starts) - 1) / (starts[-1] - starts[0])
    assert actual_fps >= expected_fps * 0.97
    assert all(second - first >= work - 1e-6 for first, second in pairwise(starts))


def test_gpu_displays_decoded_bursts_without_the_extra_source_timer(monkeypatch):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  def run(gpu):
    now, rendered = [1.0], []
    arrivals = [1 + index // 3 / 6 + (index % 3) * 0.015 for index in range(99)]
    monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class Scene:
      def __init__(self, *_args):
        self.video = None

      def set_video(self, rgb, **_kwargs):
        self.video = rgb

      update = staticmethod(lambda *_args, **_kwargs: None)

      def render(self):
        rendered.append(self.video)
        now[0] += 0.013
        return self.video

      render_layers = render
      close = staticmethod(lambda: None)

    class Receiver:
      def __init__(self, *_args):
        self.condition = threading.Condition()
        self.received_frames = self.polls = self.states = 0
        self.last_video_at = self.last_state_at = None
        self.done = False

      def take_updates(self, timeout, *, catchup_at=None):
        self.polls += 1
        assert self.polls < 1000, "Camera delivery must wait instead of busy polling"
        wake_at = min(now[0] + timeout, max(now[0], arrivals[self.received_frames]),
                      max(now[0], 1 + self.states * 0.05))
        now[0] = wake_at
        rgb = None
        while self.received_frames < len(arrivals) and arrivals[self.received_frames] <= wake_at + 1e-9:
          self.last_video_at = arrivals[self.received_frames]
          rgb = (self.received_frames, self.last_video_at)
          self.received_frames += 1
        state = None
        while 1 + self.states * 0.05 <= wake_at + 1e-9:
          self.last_state_at = 1 + self.states * 0.05
          self.states += 1
          state = ({"sequence": self.states}, self.last_state_at)
        return rgb, state

      start = close = staticmethod(lambda: None)
      record_display = staticmethod(lambda *_args, **_kwargs: None)
      record_pending_replacement = staticmethod(lambda: None)

    def present(_image):
      now[0] += 0.012
      return True

    monkeypatch.setattr(h264_scene, "H264Scene", Scene)
    monkeypatch.setattr(h264_receiver, "H264Receiver", Receiver)
    display = SimpleNamespace(pump_events=lambda: True, screen_off=False, can_present_layers=gpu,
                              compositor_backend="pi_gpu_camera" if gpu else "cpu_scene",
                              send_layers=present, send_rgb=present, last_frame_presented=True)
    assert h264_receiver.receive_h264_session(None, display, HELLO_DATA, max_frames=99) == 99
    return rendered

  # Same 18fps camera, 20Hz metadata and 25ms composition: a 50ms timer and
  # metadata-only redraw replace burst pictures; GPU delivery keeps each one.
  previous, accelerated = run(False), run(True)
  assert len(set(previous)) < len(set(accelerated))
  assert accelerated == list(range(99))


@pytest.mark.parametrize("camera_stalls,gpu,resumes", [
  (False, False, False), (False, True, False), (True, False, False), (True, True, False), (True, True, True),
])
def test_metadata_waits_for_new_camera_picture_with_bounded_hud_fallback(monkeypatch, camera_stalls, gpu, resumes):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_scene

  clock, rendered, scenes, receivers = [1.0], [], [], []
  prepared = []
  events = [(1.0, "state", 0), (1.0, "video", 0)]
  if camera_stalls:
    events.extend((1.047 + index * 0.05, "state", index + 1) for index in range(4 if resumes else 10))
    if resumes:
      events.extend([(1.202, "video", 1), (1.207, "video", 2)])
  else:
    for index in range(20):
      # Metadata is ready just before the next render slot, while the camera
      # arrives just after it. Rendering on metadata would repeat old pictures.
      events.extend(((1.047 + index * 0.05, "state", index + 1),
                     (1.055 + index * 0.05, "video", index + 1)))
  events.sort()
  monkeypatch.setattr(h264_receiver, "time", SimpleNamespace(monotonic=lambda: clock[0]))

  class Scene:
    def __init__(self, *_args):
      self.state = self.video = None
      scenes.append(self)

    def update(self, state, received_at, *, take_ownership):
      assert take_ownership
      self.state = state, received_at

    def set_video(self, video, received_at, **_kwargs):
      self.video = video

    def prepare_hud(self, now):
      prepared.append((now, self.state[0]))

    def render(self):
      rendered.append((clock[0], self.video, self.state))
      clock[0] += 0.002 if resumes else 0.025
      return "composed RGB"

    render_layers = render

    def close(self):
      pass

  class Receiver:
    def __init__(self, *_args):
      self.condition = threading.Condition()
      self.received_frames = 0
      self.last_video_at = self.last_state_at = None
      self.screen_off = self.done = self.closed = False
      self.index = 0
      self.polls = 0
      receivers.append(self)

    def start(self):
      pass

    def take_updates(self, timeout=0.02, *, catchup_at=None):
      self.polls += 1
      assert self.polls < 300, "Metadata coalescing must wait without busy polling"
      wake_at = clock[0] + timeout
      if self.index < len(events):
        wake_at = min(wake_at, max(clock[0], events[self.index][0]))
      clock[0] = wake_at
      rgb = state = None
      while self.index < len(events) and events[self.index][0] <= wake_at + 1e-9:
        arrival, kind, value = events[self.index]
        self.index += 1
        if kind == "video":
          rgb = value, arrival
          self.received_frames += 1
          self.last_video_at = arrival
        else:
          state = value, arrival
          self.last_state_at = arrival
      self.done = self.index == len(events) and clock[0] >= events[-1][0] + 0.12
      return rgb, state

    def record_pending_replacement(self):
      pytest.fail("A HUD-only redraw consumed a free camera slot")

    def record_display(self, *_args, **_kwargs):
      pass

    def close(self):
      self.closed = True

  def present(_image):
    clock[0] += 0.002 if resumes else 0.014
    return True

  monkeypatch.setattr(h264_scene, "H264Scene", Scene)
  monkeypatch.setattr(h264_receiver, "H264Receiver", Receiver)
  display = SimpleNamespace(pump_events=lambda: True, screen_off=False, send_rgb=present, send_layers=present,
                            can_present_layers=gpu, can_present_yuv=gpu, compositor_backend="pi_gpu_camera" if gpu else "cpu_scene",
                            last_frame_presented=True)
  expected = 3 if resumes else 1 if camera_stalls else 21
  assert h264_receiver.receive_h264_session(None, display, HELLO_DATA) == expected
  assert receivers[0].closed
  assert bool(prepared) is gpu
  if gpu:
    assert [index for _, index in prepared] == list(range(1, 5 if camera_stalls else 21))
  if resumes:
    # The first picture arrives during the HUD-only draw. It can use the
    # free camera slot, but the next picture must respect the 60 Hz limit.
    assert [frame for _at, frame, _state in rendered] == [0, 0, 1, 2]
    assert [at for at, *_ in rendered] == pytest.approx([1, 1.2, 1.204, 1.204 + 1 / 60])
  elif camera_stalls:
    # GPU presentation gives short Wi-Fi gaps 200ms before metadata-only
    # redraws; then HUD remains at 10Hz and expiry still clears the camera.
    assert len(rendered) >= (4 if gpu else 6)
    assert rendered[1][0] == pytest.approx(1.2 if gpu else 1.1)
    assert rendered[1][2] == pytest.approx((4, 1.197) if gpu else (2, 1.097))
    assert any(1.5 <= at < 1.53 for at, *_rest in rendered)
    assert rendered[-1][2][0] == 10
  else:
    assert [video for _at, video, _state in rendered] == list(range(21))
    assert all(video == state[0] for _at, video, state in rendered)

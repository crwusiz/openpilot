import asyncio
from copy import deepcopy
from dataclasses import replace
from functools import wraps
from fractions import Fraction
import socket
import sys
import threading
import time
from unittest.mock import AsyncMock, Mock, call

import numpy as np
import pytest

from openpilot.common.testing import mutable_stub, stub
from openpilot.selfdrive.addon.cluster.hdmi_display import network_bitrate, network_h264 as network
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_protocol as wire


@pytest.fixture(autouse=True)
def shutdown_records(monkeypatch):
  recorder = Mock()
  monkeypatch.setattr(network, "record_shutdown_stage", recorder)
  return recorder


@pytest.fixture(autouse=True)
def display_readiness(monkeypatch):
  readiness = Mock()
  monkeypatch.setattr(network, "publish_cluster_connection", readiness)
  return readiness


def asyncio_test(function):
  @wraps(function)
  def run(*args, **kwargs):
    return asyncio.run(function(*args, **kwargs))
  return run


def config():
  return mutable_stub(network_bind_host="127.0.0.1", network_port=0, width=1920, height=480, fps=20,
                      hdmi_profile="1920x480", is_metric=True, rotate_180=False, camera_contrast=1.08)


@pytest.mark.parametrize("support", ["available", "absent", "rejected"])
def test_state_transport_bounds_unsent_data_without_requiring_linux(monkeypatch, support):
  sock, writer, logger = Mock(), Mock(), Mock()
  writer.get_extra_info.return_value = sock
  monkeypatch.setattr(network, "flog", logger)
  if support == "absent":
    monkeypatch.delattr(socket, "TCP_NOTSENT_LOWAT", raising=False)
  else:
    monkeypatch.setattr(socket, "TCP_NOTSENT_LOWAT", 25, raising=False)
  if support == "rejected":
    sock.setsockopt.side_effect = [None, OSError("not supported")]
  network.configure_state_transport(writer)
  writer.transport.set_write_buffer_limits.assert_called_once_with(high=0, low=0)
  expected = [call(socket.SOL_SOCKET, socket.SO_SNDBUF, network.STATE.send_buffer_bytes)]
  if support != "absent":
    expected.append(call(socket.IPPROTO_TCP, 25, 1))
    assert ("WARN" in logger.call_args.args[0]) == (support == "rejected")
  assert sock.setsockopt.call_args_list == expected


@pytest.mark.parametrize("size", [103, 104, 147, 148])
def test_scene_tcp_info_uses_only_available_linux_fields(monkeypatch, size):
  writer = Mock()
  info = bytearray(148)
  for offset, value in ((24, 5), (56, 913), (68, 12730), (100, 209), (144, 1267)):
    info[offset:offset + 4] = value.to_bytes(4, sys.byteorder)
  read = writer.get_extra_info.return_value.getsockopt
  read.return_value = bytes(info[:size])
  monkeypatch.setattr(network, "sys", stub(platform="linux"))
  monkeypatch.setattr(socket, "TCP_INFO", 11, raising=False)
  fields = network._state_tcp_fields(writer)
  read.assert_called_once_with(socket.IPPROTO_TCP, 11, 148)
  if size < 104:
    assert not fields
    return
  assert "state_tcp_unacked=5" in fields and "state_tcp_last_ack_ms=913" in fields
  assert "state_tcp_rtt_ms=12.73" in fields and "state_tcp_retrans_total=209" in fields
  assert ("state_tcp_notsent_bytes=1267" in fields) == (size >= 148)


def test_scene_tcp_info_is_optional(monkeypatch):
  writer = Mock()
  monkeypatch.setattr(network, "sys", mutable_stub(platform="darwin"))
  monkeypatch.setattr(socket, "TCP_INFO", 11, raising=False)
  assert network._state_tcp_fields(writer) == ""
  writer.get_extra_info.assert_not_called()
  network.sys.platform = "linux"
  writer.get_extra_info.return_value.getsockopt.side_effect = OSError("closed")
  assert network._state_tcp_fields(writer) == ""
  assert network._state_tcp_fields(stub()) == ""


@pytest.mark.parametrize("hz", [5, 20])
def test_scene_slots_absorb_scheduler_jitter_and_rebase_after_a_blocked_drain(hz):
  scheduled = 0.
  for i in range(hz * 10):
    scheduled = network.next_state_slot(scheduled, scheduled + (i % 5) * .004, hz)
  assert scheduled == pytest.approx(10)
  assert network.next_state_slot(scheduled, 10 + .6 / hz, hz) == pytest.approx(10 + 1.6 / hz)
  assert network.next_state_slot(scheduled, 10.38, hz) == pytest.approx(10.38 + 1 / hz)


@asyncio_test
async def test_scene_sender_keeps_20hz_without_waiting_for_acknowledgements(monkeypatch):
  now = 0.
  writes, messages = [], []
  server = network.H264NetworkServer(config(), models())
  server.bitrate.current = 600_000
  track = stub(video_frame_id=0, video_timestamp_eof=0, video_frames=0, video_bytes=0, resyncs=0)
  info = Mock(return_value={"notsent_bytes": 3000})

  async def encode(_function, _frame, _timestamp, sequence, _compression, _dictionary):
    nonlocal now
    now += .012
    return sequence.to_bytes(4, "big"), 0.003, None

  async def drain(_writer, **_kwargs):
    return 0.

  async def sleep(delay):
    nonlocal now
    if len(writes) == 202:
      raise asyncio.CancelledError
    now += delay + .002

  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now))
  monkeypatch.setattr(network, "asyncio", stub(sleep=sleep, to_thread=encode))
  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "drain_state", drain)
  monkeypatch.setattr(network, "_state_tcp_info", info)
  writer = stub(write=lambda packet: writes.append((int.from_bytes(packet, "big"), now)))
  with pytest.raises(asyncio.CancelledError):
    await server._states(writer, track, stub())

  assert [seq for seq, _ in writes] == list(range(202))
  assert writes[-1][1] - writes[1][1] == pytest.approx(10.)
  assert info.call_count == 1  # The regular diagnostic sample only.
  assert any("state_target_hz=20" in line and "state_write_gap_max_ms=52.00" in line for line in messages)


def models():
  result = Mock()
  path = {"path_x": [1.0, 2.0], "path_y": [0.0, 0.0], "path_z": [0.0, 0.0],
          "calib_transform": np.eye(3, dtype=np.float32), "left_lane_x": [1234]}
  result.get_render_data.return_value = True, {"v_ego": 12.5, "enabled": True, "tpms": [34.0] * 4}, path
  result.get_camera_source_size.return_value = [1344, 760]
  return result


class Stream:
  def __init__(self):
    self.stopped = False
    self.disconnected = asyncio.Event()

  async def start(self):
    return stub(sdp="v=0\r\nanswer", type="answer")

  async def wait_for_connection(self):
    pass

  async def wait_for_disconnection(self):
    await self.disconnected.wait()

  async def stop(self):
    self.stopped = True
    self.disconnected.set()


def factory():
  stream = Stream()
  track = mutable_stub(video_frame_id=10, video_timestamp_eof=None, video_frames=20, video_bytes=1024,
                       last_video_at=None, resyncs=0, stop=Mock())
  def stop_track():
    assert stream.stopped, "Native senders must stop before their producer is released"
  track.stop.side_effect = stop_track
  return stream, track


@asyncio_test
async def test_only_connected_peer_can_check_udp_during_rtp_gap(monkeypatch):
  monkeypatch.setattr(network, "publish_status", Mock())
  stream, track = factory()
  server = network.H264NetworkServer(config(), models(), lambda _sdp: (stream, track))
  await server.start()
  endpoint = server.server.sockets[0].getsockname()
  reader, writer = await asyncio.open_connection(*endpoint)
  try:
    await network.read_control(reader)
    await network.write_control(writer, wire.KIND.offer, {"type": "offer", "sdp": "v=0\r\noffer", "rtp_gap_probe": True})
    kind, _, response = await network.read_control(reader)
    assert kind == wire.KIND.answer
    key = bytes.fromhex(response["rtp_gap_probe"])
    assert len(key) == wire.GAP_PROBE.token_bytes
    body = key + bytes(wire.GAP_PROBE.serial_bytes)
    packet = wire.GAP_PROBE.query + body
    server.datagram_received(packet, ("192.0.2.12", 9200))
    assert server._last_probe is None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as pi:
      pi.settimeout(1)
      for bad in (packet[:-1], packet + b"?", wire.discovery_query(), wire.GAP_PROBE.query + bytes(len(body))):
        pi.sendto(bad, endpoint)
      pi.sendto(packet, endpoint)
      pi.sendto(packet, endpoint)
      assert await asyncio.to_thread(pi.recvfrom, 256) == (wire.GAP_PROBE.reply + body, endpoint)
      pi.settimeout(0.1)
      with pytest.raises(TimeoutError):
        await asyncio.to_thread(pi.recvfrom, 256)
      assert len(server._probe_receipts) == 1
      serial, received, submitted, _, _ = server._probe_receipts[0]
      assert submitted and server._probe_writer is not None
      match = Mock(return_value=171.0)
      sample = {"gap_packets": [9, 33, 10, 33], "gap_probe_id": serial, "gap_probe_delay_ms": 131}
      assert server._probe_fields(sample, match).startswith("rtp_preprobe_path_ms=40.00 | rtp_gap_probe_delay_ms=131.00 | rtp_probe_echo_submitted=1")
      match.assert_called_once_with(sample["gap_packets"], end_at=received)
      for patch in ({"gap_probe_id": serial + 1}, {"gap_probe_id": False}, {"gap_probe_delay_ms": "131"},
                    {"gap_probe_delay_ms": 200}, {"gap_probe_delay_ms": float("nan")}):
        assert server._probe_fields(sample | patch, match) is None
  finally:
    writer.close()
    await server.close()
  assert server._probe_token is server._last_probe is server._probe_writer is None
  assert not server._probe_receipts
  assert not server._probe_arrivals


@asyncio_test
async def test_feedback_details_are_scoped_to_metrics_and_do_not_override_control_fields():
  reader = asyncio.StreamReader()
  nested = {"camera_delay_samples": 55, "camera_extra_delay_500ms": 2, "keyframe_request": True, "screen_off": True, "unknown": 123}
  fields = {"diagnostics": nested, "camera_delay_samples": 19, "screen_off": False}
  reader.feed_data(wire.pack_control(wire.KIND.feedback, fields, 1) + wire.pack_control(wire.KIND.offer, fields, 2))
  reader.feed_eof()
  assert await network.read_control(reader) == (wire.KIND.feedback, 1, {"camera_delay_samples": 19, "camera_extra_delay_500ms": 2,
                                                                    "screen_off": False})
  assert await network.read_control(reader) == (wire.KIND.offer, 2, fields)
  with pytest.raises(ValueError, match="object exceeds limit"):
    wire.pack_control(wire.KIND.state, {**dict.fromkeys(wire.FEEDBACK.details, 1), **dict.fromkeys(map(str, range(96)), 1)})
  with pytest.raises(ValueError, match="object exceeds limit"):
    wire.decode_payload(b'{"diagnostics":{' + b','.join(f'"{i}":0'.encode() for i in range(97)) + b'}}', kind=wire.KIND.feedback)


@asyncio_test
async def test_unmatched_rtp_and_coalesced_queries_keep_c4_observations_before_echo_throttling(monkeypatch):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  server = network.H264NetworkServer(config(), models())
  server.active = object()
  server.peer_ip = "192.0.2.1"
  server.discovery = Mock()
  server._probe_token = b"a" * wire.GAP_PROBE.token_bytes
  first = 2**32 - 1
  payload = {"gap_packets": [11, 42, 8, 42], "rtp_gap_seq_step": 65533, "gap_probe_id": first, "rtp_gap_max_ms": 550,
             "rtp_gap_probe_sent": 3, "rtp_gap_probe_acks": 0, "rtp_probe_pi_span_ms": 265, "rtp_probe_c4_seen": 99}
  assert "rtp_probe_c4_seen=0" in server._probe_group_fields(payload)
  monkeypatch.setattr(network, "VIDEO", replace(network.VIDEO, probe_clock=Mock(side_effect=[15, 15.001, 15.005, 15.01])))
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: 15))
  for serial in (first, first, 1, 0):
    data = wire.GAP_PROBE.query + server._probe_token + serial.to_bytes(wire.GAP_PROBE.serial_bytes, "big")
    server.datagram_received(data, (server.peer_ip, 9200))
  assert server.discovery.sendto.call_count == 1
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  with pytest.raises(EOFError):
    await server._feedback(None, stub(), stub(gap_packet_write_ms=lambda _: None))
  assert len(messages) == 1
  assert "rtp_probe_pi_span_ms=265.00 | rtp_probe_c4_seen=3 | rtp_probe_c4_echoes=1 | rtp_probe_c4_span_ms=10.00" in messages[0]
  assert "rtp_gap_write_ms" not in messages[0] and "rtp_probe_c4_seen=99" not in messages[0]
  partial = server._probe_group_fields(payload | {"gap_probe_id": 0})
  assert "rtp_probe_c4_seen=2" in partial and all("c4_span" not in key for key in partial)
  for change in ({"rtp_probe_pi_span_ms": 551}, {"rtp_probe_pi_span_ms": None}, {"gap_probe_id": True}, {"gap_probe_id": 2**32},
                 {"rtp_probe_pi_span_ms": float("nan")}, {"rtp_gap_probe_sent": 2}):
    assert not server._probe_group_fields(payload | change)


def test_c4_interface_samples_are_bounded_by_the_same_gap_across_query_wrap():
  server = network.H264NetworkServer(config(), models())
  sampler = server._probe_interface = Mock()
  sampler.delta.return_value = {"packets": 17, "span_ms": 261}
  server._probe_receipts.extend([(2**32 - 1, 10.15, True, {"retrans_total": 2**32 - 1}, "first"), (0, 10.28, True, {}, "second"),
                                 (1, 10.41, True, {"retrans_total": 2}, "last")])
  payload = {"gap_packets": [1, 42, 2, 42], "gap_probe_id": 2**32 - 1, "gap_probe_delay_ms": 130,
             "rtp_gap_probe_sent": 3, "rtp_gap_kernel_ms": 600}
  match = Mock(return_value=150)
  fields = server._probe_fields(payload, match)
  sampler.delta.assert_called_once_with("first", "last", pytest.approx(10.595))
  assert "rtp_c4_tx_packets=17" in fields and "rtp_c4_tx_span_ms=261" in fields
  assert "rtp_probe_tcp_span_ms=260.00 | rtp_probe_tcp_retrans_delta=3" in fields
  assert "rtp_c4_tx" not in server._probe_fields(payload | {"rtp_gap_probe_sent": 2}, match)
  assert "rtp_c4_tx" not in server._probe_fields(payload | {"rtp_gap_kernel_ms": float('nan')}, match)
  assert "rtp_probe_tcp_retrans_delta" not in server._probe_fields(payload | {"rtp_gap_probe_sent": 2}, match)
  assert "rtp_probe_tcp_retrans_delta" not in server._probe_fields(payload | {"rtp_gap_kernel_ms": 400}, match)
  sampler.delta.assert_called_once()


@pytest.mark.parametrize("end, totals, expected", [(10.26, (98, 98), 0), (10.26, (98, 100), 2), (10.26, (98, 0), None),
                                                  (10.05, (98, 100), None), (10.52, (98, 100), None)])
def test_tcp_retransmissions_only_during_the_probe_window_without_interface_samples(end, totals, expected):
  server = network.H264NetworkServer(config(), models())
  server._probe_receipts.extend([(1, 10.0, True, {"retrans_total": totals[0]}, None), (3, end, True, {"retrans_total": totals[1]}, None)])
  payload = {"gap_packets": [1, 42, 2, 42], "gap_probe_id": 1, "gap_probe_delay_ms": 130,
             "rtp_gap_probe_sent": 3, "rtp_gap_kernel_ms": 600}
  fields = server._probe_fields(payload, Mock(return_value=150))
  assert "rtp_probe_tcp_retrans_total=98" in fields
  if expected is None:
    assert "rtp_probe_tcp_retrans_delta" not in fields
  else:
    assert f"rtp_probe_tcp_retrans_delta={expected}" in fields


@pytest.mark.parametrize("echo", [False, True])
@asyncio_test
async def test_first_probe_tcp_snapshot_and_packet_counts_follow_the_matched_gap(monkeypatch, echo):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  server = network.H264NetworkServer(config(), models())
  server.active = object()
  server.peer_ip = "192.0.2.1"
  server.discovery = Mock()
  server._probe_token = b"a" * wire.GAP_PROBE.token_bytes
  server._probe_writer = Mock()
  if not echo:
    server.discovery.sendto.side_effect = OSError("no route")
  snapshot = Mock(side_effect=[{"unacked": 5, "last_ack_ms": 220}, {"unacked": 0}])
  monkeypatch.setattr(network, "_state_tcp_info", snapshot)
  for serial in (11, 12):
    server._last_probe = None
    data = wire.GAP_PROBE.query + server._probe_token + serial.to_bytes(wire.GAP_PROBE.serial_bytes, "big")
    server.datagram_received(data, (server.peer_ip, 9200))
  assert snapshot.call_args_list == [call(server._probe_writer)] * 2
  payload = {"gap_packets": [1, 42, 2, 42], "gap_probe_id": 11, "gap_probe_delay_ms": 130, "rtp_gap_probe_first_ms": 440,
             "rtp_gap_socket_drops": 2, "rtp_probe_tcp_unacked": 9999, "rtp_gap_prev_1ms": 9999, "rtp_pi_rx_packets": 7, "rtp_c4_tx_packets": 9999}
  stream = stub(gap_packet_write_ms=Mock(side_effect=[0.1, 152]), gap_packet_burst=Mock(return_value=(4, 5)))
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  with pytest.raises(EOFError):
    await server._feedback(None, stub(), stream)
  assert len(messages) == 1
  assert "rtp_probe_tcp_unacked=5 | rtp_probe_tcp_last_ack_ms=220" in messages[0]
  assert f"rtp_probe_echo_submitted={int(echo)}" in messages[0]
  assert "rtp_gap_write_ms=0.10 | rtp_gap_prev_1ms=4 | rtp_gap_next_1ms=5" in messages[0]
  assert "rtp_preprobe_path_ms=22.00" in messages[0] and "rtp_gap_probe_first_ms=440.00" in messages[0]
  assert "rtp_gap_socket_drops=2.00" in messages[0]
  assert "rtp_pi_rx_packets=7.00" in messages[0]
  assert all(text not in messages[0] for text in ("9999", "gap_probe_id", "gap_packets", server._probe_token.hex()))


@asyncio_test
async def test_udp_discovery_replies_to_requester_only_while_tcp_is_idle(monkeypatch):
  publish = Mock()
  monkeypatch.setattr(network, "publish_status", publish)
  server = network.H264NetworkServer(config(), models())
  await server.start()
  endpoint = server.server.sockets[0].getsockname()
  udp = server.discovery
  try:
    assert udp.get_extra_info("sockname") == endpoint
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as pi:
      pi.settimeout(1.0)
      query = wire.discovery_query()
      for packet in (b"?", query[:-1], query + b"extra", wire.discovery_reply(query), query):
        pi.sendto(packet, endpoint)
      assert await asyncio.to_thread(pi.recvfrom, 256) == (wire.discovery_reply(query), endpoint)
      publish.assert_not_called()
      reader, writer = await asyncio.open_connection(*endpoint)
      try:
        assert (await network.read_control(reader))[0] == wire.KIND.hello
        pi.settimeout(0.1)
        pi.sendto(wire.discovery_query(), endpoint)
        with pytest.raises(TimeoutError):
          await asyncio.to_thread(pi.recvfrom, 256)
      finally:
        writer.close()
        await writer.wait_closed()
      # A disconnected Pi may return with a new address on the next search.
      await asyncio.wait_for(asyncio.gather(*server.clients), timeout=2.0)
      pi.settimeout(1.0)
      query = wire.discovery_query()
      pi.sendto(query, endpoint)
      assert await asyncio.to_thread(pi.recvfrom, 256) == (wire.discovery_reply(query), endpoint)
  finally:
    await server.close()
  assert server.discovery is None and udp.is_closing()


@asyncio_test
async def test_cancelling_udp_startup_closes_the_tcp_listener(monkeypatch):
  monkeypatch.setitem(sys.modules, "openpilot.selfdrive.addon.cluster.cluster_policy",
                      stub(enforce_cluster_transport=lambda *_args: True))
  monkeypatch.setattr(network, "publish_status", Mock())
  settings, source = config(), models()
  server = network.H264NetworkServer(settings, source)
  monkeypatch.setattr(network, "H264NetworkServer", lambda *_: server)
  monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", AsyncMock(side_effect=asyncio.CancelledError))
  with pytest.raises(asyncio.CancelledError):
    await network.serve_h264(settings, source)
  assert server.server is None and server.discovery is None


@asyncio_test
async def test_unavailable_udp_discovery_keeps_tcp_signaling(monkeypatch):
  monkeypatch.setattr(network, "publish_status", Mock())
  monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", AsyncMock(side_effect=OSError("port in use")))
  server = network.H264NetworkServer(config(), models())
  await server.start()
  try:
    assert server.discovery is None
    reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
    try:
      assert (await network.read_control(reader))[0] == wire.KIND.hello
    finally:
      writer.close()
      await writer.wait_closed()
  finally:
    await server.close()


@asyncio_test
async def test_hud_readiness_requires_a_presented_fresh_scene(monkeypatch, display_readiness):
  reports = [
    {"display_fps": 0.0, "state_stale": False},
    {"display_fps": 19.5, "state_stale": False},
    {"keyframe_request": True, "screen_off": False},
    {"display_fps": 19.5, "state_stale": True},
    {"display_fps": 19.5, "state_stale": False},
    {"screen_off": True},
  ]
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[
    *((wire.KIND.feedback, i, report) for i, report in enumerate(reports)), EOFError(),
  ]))
  server = network.H264NetworkServer(config(), models())
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  assert display_readiness.call_args_list == [call("network", ready) for ready in (False, True, False, True, False)]


@pytest.mark.parametrize("changes,progress", [({}, True), ({"display_fps": 0}, False),
                                               ({"state_stale": None}, False), ({"screen_off": True}, False)])
@asyncio_test
async def test_live_display_with_stale_metadata_can_finish_current_write_without_marking_hud_ready(monkeypatch, display_readiness, changes, progress):
  payload = {"display_fps": 12.97, "state_stale": True, "state_age_ms": 506.64, **changes}
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  server = network.H264NetworkServer(config(), models())
  started = time.monotonic() - 0.1
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  assert server._state_peer_progress(started) is progress
  display_readiness.assert_called_once_with("network", False)


@pytest.mark.parametrize("failed", [False, True])
@asyncio_test
async def test_shutdown_checkpoints_identify_native_stop_without_reordering_cleanup(monkeypatch, shutdown_records, failed):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  events = []
  shutdown_records.side_effect = events.append
  stream, track = factory()
  stop = stream.stop

  async def native_stop():
    events.append("native_stop")
    if failed:
      raise RuntimeError("native close failed")
    await stop()

  stream.stop = native_stop
  track.stop.side_effect = lambda: events.append("producer_stop")
  server = network.H264NetworkServer(config(), models(), lambda _sdp: (stream, track))
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    assert (await network.read_control(reader))[0] == wire.KIND.hello
    await network.write_control(writer, wire.KIND.offer, {"type": "offer", "sdp": "v=0\r\noffer"})
    assert (await network.read_control(reader))[0] == wire.KIND.answer
    assert (await network.read_control(reader))[0] == wire.KIND.state
    server.receiver_stall_at = time.monotonic()
    server.receiver_stall_pending = True
    server._bitrate_sample_requested.set()
    await server.close()
  finally:
    writer.close()
    await writer.wait_closed()
  expected = ["network_close_begin", "native_stream_stop_begin", "native_stop"]
  if not failed:
    expected.append("native_stream_stop_end")
  assert events == expected + ["producer_stop", "network_close_end"]
  assert not server.clients and server.active is None and server.receiver_stall_at is None
  assert not server.receiver_stall_pending
  assert server._state_hz() == 20
  assert not server._bitrate_sample_requested.is_set()


@asyncio_test
async def test_failed_server_close_does_not_publish_a_completed_checkpoint(monkeypatch, shutdown_records):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  server = network.H264NetworkServer(config(), models())
  server.server = stub(close=Mock(), wait_closed=AsyncMock(side_effect=RuntimeError("server close failed")))
  with pytest.raises(RuntimeError, match="server close failed"):
    await server.close()
  assert [call.args[0] for call in shutdown_records.call_args_list] == ["network_close_begin"]


@pytest.mark.parametrize("failed", [False, True])
def test_models_close_checkpoints_record_only_successful_completion(monkeypatch, shutdown_records, failed):
  source = stub(close=Mock(side_effect=RuntimeError("models close failed") if failed else None))
  monkeypatch.setitem(sys.modules, "openpilot.selfdrive.addon.cluster.cluster_models", stub(ClusterModels=lambda **_kwargs: source))
  monkeypatch.setattr(network, "signal", stub(SIGTERM=15, signal=Mock()))

  async def serve(_config, _models):
    pass

  monkeypatch.setattr(network, "serve_h264", serve)
  if failed:
    with pytest.raises(RuntimeError, match="models close failed"):
      network.run_h264_cluster(config())
  else:
    network.run_h264_cluster(config())
  expected = ["models_close_begin"] + ([] if failed else ["models_close_end"])
  assert [call.args[0] for call in shutdown_records.call_args_list] == expected


@pytest.mark.parametrize("profile,height", [("1920x480", 480), ("1920x720", 720)])
@asyncio_test
async def test_hello_delivers_selected_native_hdmi_profile(monkeypatch, profile, height):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  settings = config()
  settings.hdmi_profile, settings.height = profile, height
  server = network.H264NetworkServer(settings, models(), Mock())
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    kind, _sequence, hello = await network.read_control(reader)
    assert kind == wire.KIND.hello
    assert hello["display_profile"] == profile
    assert (hello["width"], hello["height"]) == (1920, height)
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()


@pytest.mark.parametrize("initial", [None, "unknown", "1920x480", b"1920x480"])
@asyncio_test
async def test_profile_change_closes_network_server_for_normal_restart(monkeypatch, initial):
  monkeypatch.setitem(sys.modules, "openpilot.selfdrive.addon.cluster.cluster_policy",
                      stub(enforce_cluster_transport=lambda *_args: True))
  server = mutable_stub(start=AsyncMock(), close=AsyncMock())
  monkeypatch.setattr(network, "H264NetworkServer", lambda *_args: server)
  monkeypatch.setattr(network, "ClusterHealthGuard", lambda: stub(update=lambda *_args: None, degraded=False))
  monkeypatch.setattr(network, "ClusterRuntimeMetrics", lambda: stub(sample=lambda *_args: None))
  values = {"ClusterDisplayTransport": "network", "ClusterHdmiProfile": initial}
  settings, source = config(), models()
  settings.params, settings.display_transport = stub(get=values.get), "network"
  source.get_health_data.return_value = {}
  async def change_profile(_delay):
    values["ClusterHdmiProfile"] = "1920x720"
  sleep = AsyncMock(side_effect=change_profile)
  monkeypatch.setattr(network.asyncio, "sleep", sleep)

  await network.serve_h264(settings, source)

  sleep.assert_awaited_once()
  server.start.assert_awaited_once()
  server.close.assert_awaited_once()


@asyncio_test
async def test_tbt_toggle_updates_network_scenes_without_restart(monkeypatch):
  values = {"ClusterDisplayTransport": "network", "ClusterHdmiProfile": "1920x480"}
  settings, source = config(), models()
  settings.params, settings.display_transport = stub(get=Mock(side_effect=values.get)), "network"
  source.get_health_data.return_value = {}
  source.get_render_data.return_value[1].update(navdy_connected=True, navdy_turn_type=1003)
  server = mutable_stub(start=AsyncMock(), close=AsyncMock())
  active = True
  monkeypatch.setitem(sys.modules, "openpilot.selfdrive.addon.cluster.cluster_policy",
                      stub(enforce_cluster_transport=lambda *_args: active))
  monkeypatch.setattr(network, "H264NetworkServer", lambda *_args: server)
  monkeypatch.setattr(network, "ClusterHealthGuard", lambda: stub(update=lambda *_args: None, degraded=False))
  monkeypatch.setattr(network, "ClusterRuntimeMetrics", lambda: stub(sample=lambda *_args: None))
  now, sent = 0.0, []
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now, monotonic_ns=lambda: int(now * 1e9)))
  async def next_sample(_delay):
    nonlocal now, active
    sent.append(network.scene_snapshot(settings, source, {})["hud"])
    values["ClusterShowTbt"] = False
    now += 0.5
    active = len(sent) < 3
  monkeypatch.setattr(network.asyncio, "sleep", next_sample)
  await network.serve_h264(settings, source)
  assert [hud.get("navdy_turn_type") for hud in sent] == [1003, 1003, None]
  assert not any(key.startswith("navdy_") for key in sent[-1])
  assert settings.params.get.call_args_list.count(call("ClusterShowTbt")) == 2
  server.start.assert_awaited_once()
  server.close.assert_awaited_once()


def test_scene_snapshot_keeps_path_motion_but_excludes_unused_duplicate_lines():
  data = models()
  data.get_render_data.return_value[2]["acceleration_x"] = [1.23456, -1.23456]
  data.get_render_data.return_value[2]["model_frame_id"] = 0
  data.get_render_data.return_value[2]["velocity_x"] = [2.34567, 0.0]
  data.get_render_data.return_value[2]["radar_lead"] = {"present": True, "d_rel": 14.0, "d_camera": 15.52, "y_rel": -1.0}
  result = network.scene_snapshot(config(), data, {"model_age_ms": 10.0})
  assert result["path"]["calib_transform"] == [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
  assert result["path"]["acceleration_x"] == [1.235, -1.235]
  assert result["path"]["model_frame_id"] == 0
  assert result["path"]["velocity_x"] == [2.346, 0.0]
  assert result["path"]["radar_lead"] == data.get_render_data.return_value[2]["radar_lead"]
  assert "left_lane_x" not in result["path"]
  assert result["model_valid"] and result["hud"]["v_ego"] == 12.5
  assert not network.scene_snapshot(config(), data, {}, degraded=True)["model_valid"]
  data.get_camera_source_size.return_value = None
  assert not network.scene_snapshot(config(), data, {})["model_valid"]


def test_tbt_current_road_is_optional_and_keeps_legacy_hud_numeric():
  source, settings = models(), config()
  hud = source.get_render_data.return_value[1]
  hud.update(navdy_current_road="한밭대로", navdy_connected=True, navdy_active=True, navdy_guidance_valid=True)
  scene = network.scene_snapshot(settings, source, {})
  packet = wire.pack_scene(scene, compression="zlib")
  kind, _, _ = wire.unpack_control_header(packet[:wire.CONTROL.header.size])
  decoded = wire.decode_state_payload(kind, packet[wire.CONTROL.header.size:])
  assert decoded["tbt_current_road"] == hud["navdy_current_road"] == "한밭대로"
  assert "navdy_current_road" not in decoded["hud"]
  for bad in ("", 1, True, ["road"], "공주\u202e", " 한밭대로", "한" * 33, "a\nb"):
    with pytest.raises(ValueError, match="road name"):
      wire.pack_scene({**scene, "tbt_current_road": bad})
  hud["navdy_guidance_valid"] = False
  assert "tbt_current_road" not in network.scene_snapshot(settings, source, {})
  hud["navdy_guidance_valid"] = True
  settings.show_tbt = False
  assert "tbt_current_road" not in network.scene_snapshot(settings, source, {})


def test_legacy_atc_card_is_excluded_from_the_scene():
  source, settings = models(), config()
  settings.show_tbt = False
  original = source.get_render_data.return_value[1]
  atc = {"state": "blocked", "status": "차단", "title": "우측 출구", "reason": "우측 사각지대", "distance": 250}
  original.update(atc=atc, navdy_connected=True, navdy_turn_type=1067)
  scene = network.scene_snapshot(settings, source, {})
  hud = wire.decode_payload(wire.pack_scene(scene)[wire.CONTROL.header.size:])["hud"]
  assert "navdy_connected" not in hud and not any(key.startswith("atc") for key in hud)
  assert original["atc"] is atc


@pytest.mark.parametrize("now,seconds", [(1_800_000_000.8, 4020), (1_800_004_020, 0), (1_800_004_021, None)])
def test_tbt_scene_preserves_both_steps_and_uses_sender_clock_for_trip_times(monkeypatch, now, seconds):
  source = models()
  nav = {"navdy_connected": True, "navdy_turn_type": 17, "navdy_distance": 750, "navdy_next_turn_type": 12,
         "navdy_next_distance": 227, "navdy_arrival_time": 1_800_004_020, "navdy_destination_distance": 96000}
  source.get_render_data.return_value = True, nav, {}
  localtime = Mock(return_value=stub(tm_gmtoff=32400))
  monkeypatch.setattr(network.time, "localtime", localtime)
  monkeypatch.setattr(network.time, "time", lambda: now)
  state = network.scene_snapshot(config(), source, {})
  hud = wire.decode_payload(wire.pack_scene(state)[wire.CONTROL.header.size:])["hud"]
  expected = {**nav, "navdy_utc_offset_s": 32400}
  if seconds is not None:
    expected["navdy_remaining_seconds"] = seconds
  assert hud == expected
  localtime.assert_called_once_with(nav["navdy_arrival_time"])


def test_tbt_preserves_sender_estimate_across_clock_ticks(monkeypatch):
  source = models()
  source.get_render_data.return_value[1].update(navdy_navi_type=1, navdy_remaining_seconds=570, navdy_arrival_time=1_800_000_570)
  for delta in (0, 1, 2):
    monkeypatch.setattr(network.time, "time", lambda delta=delta: 1_800_000_000 + delta)
    assert network.scene_snapshot(config(), source, {})["hud"]["navdy_remaining_seconds"] == 570
  settings = config()
  settings.show_tbt = False
  source.get_render_data.return_value[1]["navdy_connected"] = True
  assert "navdy_remaining_seconds" not in network.scene_snapshot(settings, source, {})["hud"]


def test_driving_fault_guard_omits_path_serialization_while_retaining_current_hud_and_source_ages():
  source = models()
  class UnusedPath:
    def __contains__(self, _key):
      pytest.fail("Fault-guard metadata must not traverse hidden model geometry")

  source.get_render_data.return_value = True, {"v_ego": 31.0, "enabled": True}, UnusedPath()
  scene = network.scene_snapshot(config(), source, {"model_age_ms": 550.0, "car_state_age_ms": 7.0}, degraded=True)
  decoded = wire.decode_payload(wire.pack_scene(scene)[wire.CONTROL.header.size:])
  assert decoded["model_valid"] is False and decoded["path"] == {}
  assert decoded["hud"] == {"v_ego": 31.0, "enabled": True}
  assert decoded["source_size"] == [1344, 760] and decoded["model_age_ms"] == 550.0
  assert decoded["car_state_age_ms"] == 7.0


def test_park_fields_use_backward_compatible_scalar_hud_values(monkeypatch):
  source = models()
  hud = {"parked": True, "_park_car_state_age_ms": 14.0, "trip_distance_km": 12.45, "trip_duration_s": 504.0,
         "park_weather": {"code": 2, "temperature_c": 17.1234, "max_c": 18, "min_c": 10, "dust_grade": 1}}
  source.get_render_data.return_value = True, hud, {}
  monkeypatch.setattr(network.time, "localtime", lambda: stub(tm_gmtoff=32400))
  state = network.scene_snapshot(config(), source, {"car_state_age_ms": 10.0})
  payload = wire.decode_payload(wire.pack_scene(state)[wire.CONTROL.header.size:])
  assert payload["car_state_age_ms"] == 14.0
  assert payload["hud"] == {"parked": True, "trip_distance_km": 12.45, "trip_duration_s": 504.0, "park_utc_offset_s": 32400,
                            "park_weather_code": 2, "park_weather_temperature_c": 17.123, "park_weather_max_c": 18,
                            "park_weather_min_c": 10, "park_weather_dust_grade": 1}
  assert hud["park_weather"]["temperature_c"] == 17.1234


def test_scene_omits_unknown_gear_but_sends_confirmed_non_park():
  source = models()
  for parked in (None, False):
    source.get_render_data.return_value = True, {"parked": parked}, {}
    state = network.scene_snapshot(config(), source, {})
    hud = wire.decode_payload(wire.pack_scene(state)[wire.CONTROL.header.size:])["hud"]
    assert hud == ({} if parked is None else {"parked": False})


def test_scene_rounding_reduces_payload_without_visible_projection_error():
  source = models()
  xs = np.linspace(1.0, 120.0, 33)
  ys, zs = np.sin(xs / 17.0), np.cos(xs / 43.0) * 0.1
  matrix = np.array([[672.0135914, -909.8192581, 0.0014511], [379.1273948, -0.3193511, -909.1235519],
                     [0.99999791, 0.00020914, 0.00130571]])
  path = {"path_x": xs.tolist(), "path_y": ys.tolist(), "path_z": zs.tolist(), "calib_transform": matrix,
          "lane_lines": [[xs.tolist(), (ys + offset).tolist(), zs.tolist()] for offset in (-4.8, -1.6, 1.6, 4.8)]}
  hud = {"v_ego": 23.764358121, "steering_angle": -11.3896473, "enabled": True, "tpms": [34.0123412] * 4}
  source.get_render_data.return_value = True, hud, path
  compact = network.scene_snapshot(config(), source, {})
  full = deepcopy(compact)
  full.update(hud=hud, path={**path, "calib_transform": matrix.tolist()})
  assert len(wire.pack_control(wire.KIND.state, compact)) < len(wire.pack_control(wire.KIND.state, full)) * 0.6
  before = matrix @ np.stack((xs, ys, zs))
  after = np.array(compact["path"]["calib_transform"]) @ np.array([compact["path"][key] for key in ("path_x", "path_y", "path_z")])
  np.testing.assert_allclose(before[:2] / before[2], after[:2] / after[2], atol=0.75, rtol=0)
  assert abs(compact["hud"]["v_ego"] - hud["v_ego"]) < 0.001
  assert path["path_y"] == ys.tolist()  # Snapshot packing never mutates model inputs.


def test_plain_rounding_keeps_mixed_and_numpy_values_and_boolean_types():
  source = [1.2345678, True, 3, None, np.float32(4.567891), np.array([1.2345678, 9.8765432])]
  assert network._plain(source) == [1.235, True, 3, None, 4.568, [1.235, 9.877]]
  assert type(network._plain(source)[1]) is bool
  assert type(network._plain(source)[2]) is int
  assert network._plain((1.2345678, 9.8765432), precision=6) == [1.234568, 9.876543]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_fast_float_list_rounding_cannot_bypass_wire_numeric_checks(bad):
  source = models()
  source.get_render_data.return_value[2]["path_y"] = [bad, 0.0]
  with pytest.raises(ValueError):
    wire.pack_scene(network.scene_snapshot(config(), source, {}))


@pytest.mark.parametrize("compression", [None, "zlib", "zlib-prev", "zlib-prev-d2b"])
@pytest.mark.parametrize("model_valid", [False, True])
@pytest.mark.parametrize("bad_field", ["path_nan", "calibration_inf", "oversized_path", "hud_speed", "hud_tpms",
                                       "model_age_ms", "car_state_age_ms", "source_size", "camera_contrast"])
@asyncio_test
async def test_invalid_current_scene_recovers_over_same_real_socket(monkeypatch, compression, model_valid, bad_field):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  source, settings = models(), config()
  valid, hud, path = source.get_render_data.return_value
  healthy = deepcopy((valid, hud, path))
  source.get_render_data.return_value = model_valid, hud, path
  health = {"model_age_ms": 25.0, "car_state_age_ms": 5.0}
  if bad_field == "path_nan":
    path["path_y"][0] = float("nan")
  elif bad_field == "calibration_inf":
    path["calib_transform"][0, 0] = float("inf")
  elif bad_field == "oversized_path":
    path.update(path_x=[1.0] * 65, path_y=[0.0] * 65, path_z=[0.0] * 65)
  elif bad_field == "hud_speed":
    hud["v_ego"] = float("nan")
  elif bad_field == "hud_tpms":
    hud["tpms"][1] = float("inf")
  elif bad_field in health:
    health[bad_field] = float("nan")
  elif bad_field == "source_size":
    source.get_camera_source_size.return_value = [100_000, 760]
  elif bad_field == "camera_contrast":
    settings.camera_contrast = float("inf")
  before = repr((source.get_render_data.return_value, source.get_camera_source_size.return_value, health, settings))
  stream, track = factory()
  make_stream = Mock(return_value=(stream, track))
  server = network.H264NetworkServer(settings, source, make_stream)
  server.health = health
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())

  dictionary = wire.SceneDictionary() if compression in wire.DICTIONARY_ENCODINGS else None

  async def read_scene():
    kind, sequence, size = wire.unpack_control_header(await asyncio.wait_for(reader.readexactly(wire.CONTROL.header.size), 1))
    assert kind in (wire.KIND.state, wire.KIND.state_zlib, wire.KIND.state_packed_zlib)
    payload = wire.decode_state_payload(kind, await reader.readexactly(size), dictionary=dictionary,
                                        allow_packed=compression == wire.SCENE.packed_encoding)
    return sequence, wire.validate_scene(payload)

  try:
    assert (await network.read_control(reader))[0] == wire.KIND.hello
    offer = {"type": "offer", "sdp": "v=0\r\noffer"}
    if compression is not None:
      offer["state_compression"] = compression
    await network.write_control(writer, wire.KIND.offer, offer)
    assert (await network.read_control(reader))[0] == wire.KIND.answer
    owner = server.active
    sequence, rejected = await read_scene()
    assert sequence == 0 and rejected["state_seq"] == sequence
    assert rejected["model_valid"] is False and rejected["path"] == {}
    assert rejected["hud"]["enabled"] is True
    if bad_field == "hud_speed":
      assert "v_ego" not in rejected["hud"]  # No previous speed or replacement zero.
    else:
      assert rejected["hud"]["v_ego"] == 12.5
    if bad_field == "hud_tpms":
      assert "tpms" not in rejected["hud"]
    else:
      assert rejected["hud"]["tpms"] == [34.0] * 4
    if bad_field in health:
      assert rejected[bad_field] is None  # Unknown age never becomes freshly received source data.
    if bad_field == "source_size":
      assert rejected["source_size"] is None
    assert repr((source.get_render_data.return_value, source.get_camera_source_size.return_value, health, settings)) == before

    # A fresh source sample resumes on this connection, including after a
    # stale/invalid model snapshot. There is no cached HUD to replay.
    source.get_render_data.return_value = healthy[0], {**healthy[1], "v_ego": 31.0}, healthy[2]
    source.get_camera_source_size.return_value = [1344, 760]
    settings.camera_contrast = 1.08
    server.health = {"model_age_ms": 30.0, "car_state_age_ms": 7.0}
    for _ in range(8):
      next_sequence, current = await read_scene()
      assert next_sequence == (sequence + 1) & 0xFFFFFFFF
      sequence = next_sequence
      if current["model_valid"]:
        break
    else:
      pytest.fail("The same connection did not recover to the current valid scene")
    assert current["hud"]["v_ego"] == 31.0 and current["path"]["path_x"] == [1.0, 2.0]
    assert current["model_age_ms"] == 30.0 and current["car_state_age_ms"] == 7.0
    assert server.active is owner and not stream.stopped and not track.stop.called
    make_stream.assert_called_once()
    assert sum("[CLUSTER_H264_CONNECTED]" in message for message in messages) == 1
    assert sum("[CLUSTER_H264_STATE_INVALID]" in message for message in messages) == 1
    assert sum("[CLUSTER_H264_STATE_VALID]" in message for message in messages) == 1
    assert not any("[CLUSTER_H264_ERROR]" in message for message in messages)
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()


def test_invalid_scene_fallback_is_bounded_and_preserves_only_current_valid_values():
  scene = {"model_valid": True, "path": {"path_x": [float("nan")]}, "hud": {
    "v_ego": 22.5, "enabled": True, "tpms": [34.0, float("nan"), 33.0, 33.0], "bad": {"nested": "HUD"},
    **{f"unused_{index}": index for index in range(110)},
  }, "model_age_ms": float("inf"), "car_state_age_ms": -1.0, "source_size": [1_000_000, 2],
    "camera_contrast": "x" * wire.CONTROL.max_size, "is_metric": "yes", "rotate_180": True,
    "video_timestamp_eof": float("nan"), "video_frame_id": 12, "state_created_mono_ns": 1234, "state_seq": 8}
  before = repr(scene)
  fallback, dropped = network.invalid_scene_fallback(scene)
  assert wire.validate_scene(fallback)
  assert len(wire.pack_scene(fallback)) < wire.CONTROL.max_size
  assert fallback["model_valid"] is False and fallback["path"] == {}
  assert fallback["hud"]["v_ego"] == 22.5 and fallback["hud"]["enabled"] is True
  assert "tpms" not in fallback["hud"] and "bad" not in fallback["hud"] and len(fallback["hud"]) <= 96
  assert fallback["source_size"] is None and fallback["model_age_ms"] is None and fallback["car_state_age_ms"] is None
  assert fallback["rotate_180"] is True and "is_metric" not in fallback and "camera_contrast" not in fallback
  assert fallback["video_frame_id"] == 12 and fallback["state_seq"] == 8 and "video_timestamp_eof" not in fallback
  assert set(dropped) >= {"path", "hud.tpms", "hud.bad", "hud.remaining_fields", "model_age_ms", "car_state_age_ms"}
  assert repr(scene) == before


@pytest.mark.parametrize("age", [float("nan"), float("inf"), -float("inf"), -1, 10**400, "unknown", {}])
def test_invalid_fallback_source_age_remains_explicitly_unknown(age):
  fallback, dropped = network.invalid_scene_fallback({"model_valid": False, "hud": {}, "path": {},
                                                     "model_age_ms": age, "car_state_age_ms": age})
  assert fallback["model_age_ms"] is None and fallback["car_state_age_ms"] is None
  assert set(dropped) >= {"model_age_ms", "car_state_age_ms"}
  assert wire.validate_scene(fallback)


@asyncio_test
async def test_slow_state_compression_keeps_video_loop_responsive_and_writes_on_owner(monkeypatch):
  loop = asyncio.get_running_loop()
  owner = threading.get_ident()
  busy = asyncio.Event()
  release = threading.Event()
  rendered = []
  real_pack = network.pack_scene

  def pack(*args, **kwargs):
    assert threading.get_ident() != owner
    loop.call_soon_threadsafe(busy.set)
    assert release.wait(timeout=2)
    return real_pack(*args, **kwargs)

  def write(packet):
    assert threading.get_ident() == owner
    rendered.append(packet)
    raise ConnectionError("done")

  monkeypatch.setattr(network, "pack_scene", pack)
  server = network.H264NetworkServer(config(), models())
  stream, track = factory()
  task = asyncio.create_task(server._states(stub(write=write), track, stream))
  try:
    await asyncio.wait_for(busy.wait(), 1.0)
    await asyncio.sleep(0)
    assert not task.done() and not rendered
  finally:
    release.set()
  with pytest.raises(ConnectionError, match="done"):
    await task
  assert len(rendered) == 1


@pytest.mark.parametrize("alternating", [False, True])
@asyncio_test
async def test_invalid_scene_diagnostics_are_rate_limited_and_transport_failures_still_propagate(monkeypatch, alternating):
  clock, packets, messages = [0.0], [], []
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0], thread_time=lambda: 0,
                                                     monotonic_ns=lambda: 12345))
  monkeypatch.setattr(network, "flog", messages.append)
  source = models()
  healthy = deepcopy(source.get_render_data.return_value)
  source.get_render_data.return_value[2]["path_y"][0] = float("nan")
  if alternating:
    source.get_render_data.side_effect = lambda: healthy if int(clock[0]) % 2 else source.get_render_data.return_value
  server = network.H264NetworkServer(config(), source)
  stream, track = factory()

  def write(packet):
    packets.append(packet)
    if len(packets) == 7:
      raise ValueError("injected transport write failure")

  async def drain(_writer, **_kwargs):
    clock[0] += 1.0
    return 0.0

  monkeypatch.setattr(network, "drain_state", drain)
  with pytest.raises(ValueError, match="injected transport write failure"):
    await server._states(stub(write=write), track, stream)
  assert len(packets) == 7
  diagnostics = [line for line in messages if "[CLUSTER_H264_STATE_INVALID]" in line]
  assert len(diagnostics) == 2 and all(len(line) < 600 for line in diagnostics)
  assert "total=1" in diagnostics[0] and f"total={4 if alternating else 6}" in diagnostics[1]
  assert all("action=omit_path_keep_video" in line and '"path"' in line for line in diagnostics)
  # Alternating invalid/valid samples must not bypass the diagnostic limit
  # by logging a fresh recovery on every otherwise suppressed invalid sample.
  assert sum("[CLUSTER_H264_STATE_VALID]" in line for line in messages) == (1 if alternating else 0)


@pytest.mark.parametrize("compression", ["zlib-prev", "zlib-prev-d2b"])
@asyncio_test
async def test_unsent_bytes_do_not_delay_fresh_snapshots_or_break_dictionary_history(monkeypatch, compression):
  now = 0.
  stream, track = factory()
  source = models()
  server = network.H264NetworkServer(config(), source)
  dictionary = wire.SceneDictionary()
  received = []

  async def sleep(delay):
    nonlocal now
    now += delay
    track.video_frame_id = 10 + round(now * 100)

  def write(packet):
    offset = wire.CONTROL.header.size
    kind, seq, size = wire.unpack_control_header(packet[:offset])
    assert size == len(packet) - offset
    payload = wire.decode_state_payload(kind, packet[offset:], dictionary=dictionary, allow_packed=compression == "zlib-prev-d2b")
    received.append((seq, payload["state_seq"], payload["video_frame_id"]))
    if len(received) == 4:
      raise ConnectionError("end of test")

  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now, monotonic_ns=lambda: round(1e9 * now), thread_time=lambda: 0))
  monkeypatch.setattr(network, "asyncio", stub(sleep=sleep, to_thread=asyncio.to_thread))
  monkeypatch.setattr(network, "drain_state", AsyncMock(return_value=0.))
  monkeypatch.setattr(network, "_state_tcp_info", lambda _: {"notsent_bytes": 8192 if now < .155 else 0})
  with pytest.raises(ConnectionError, match="end of test"):
    await server._states(stub(write=write), track, stream, compression=compression)
  assert received == [(0, 0, 10), (1, 1, 15), (2, 2, 20), (3, 3, 25)]
  assert source.get_render_data.call_count == 4


@asyncio_test
async def test_valid_scene_hot_path_keeps_one_pack_and_does_not_enter_fallback(monkeypatch):
  pack = Mock(wraps=network.pack_scene)
  fallback = Mock(side_effect=AssertionError("Normal scene must not enter recovery"))
  monkeypatch.setattr(network, "pack_scene", pack)
  monkeypatch.setattr(network, "invalid_scene_fallback", fallback)
  stream, track = factory()
  server = network.H264NetworkServer(config(), models())
  writer = stub(write=Mock(side_effect=ConnectionError("closed socket")))
  with pytest.raises(ConnectionError, match="closed socket"):
    await server._states(writer, track, stream, compression="zlib")
  pack.assert_called_once()
  fallback.assert_not_called()


@pytest.mark.parametrize("track_at,track_age", [(9.65, "450.00"), (None, None), (float("nan"), None), (10.2, None)])
@asyncio_test
async def test_receiver_recovery_requests_are_rate_limited_and_decoder_errors_are_logged(monkeypatch, track_at, track_age):
  messages = []
  server = network.H264NetworkServer(config(), models())
  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "time", stub(monotonic=Mock(side_effect=[10.0, 10.1, 10.49, 10.5])))
  monkeypatch.setattr(server, "_read_feedback", AsyncMock(side_effect=[
    (wire.KIND.feedback, 0, {"keyframe_request": True, "decoder_errors": 2, "camera_display_fps": 14.75}),
    (wire.KIND.feedback, 1, {"keyframe_request": True, "recovery_reason": "video_stale",
                        "video_age_ms": 352, "decode_age_ms": 351.5, "latest_rtp_age_ms": 11.5, "video_track_age_ms": 1234}),
    (wire.KIND.feedback, 2, {"keyframe_request": True}),
    (wire.KIND.feedback, 3, {"keyframe_request": True}), EOFError(),
  ]))
  track = stub(request_recovery=Mock(), last_video_at=track_at)
  with pytest.raises(EOFError):
    await server._feedback(None, track)
  assert track.request_recovery.call_count == 2
  assert sum("[CLUSTER_H264_RECOVERY]" in message for message in messages) == 2
  assert any("decoder_errors=2.00" in message for message in messages)
  assert any("camera_display_fps=14.75" in message for message in messages)
  recovery = next(message for message in messages if "recovery_reason=video_stale" in message)
  assert "decode_age_ms=351.50 | latest_rtp_age_ms=11.50" in recovery
  assert "video_track_age_ms=1234" not in recovery
  if track_age is None:
    assert "video_track_age_ms=" not in recovery
  else:
    assert f"video_track_age_ms={track_age}" in recovery


@pytest.mark.parametrize("rtp_age,last_idr,reason,requested", [
  (370, 9.8, "video_stale", False),  # A periodic IDR was sent while packets were silent.
  (15, 9.8, "video_stale", True),  # RTP resumed but decoding is still stalled.
  (370, 9.1, "video_stale", True),
  (370, None, "video_stale", True),
  (None, 9.8, "video_stale", True),
  (370, 9.8, "decoder_error", True),
  (370, 9.8, "video_startup", True),
])
@asyncio_test
async def test_quiet_rtp_with_recent_submitted_idr(monkeypatch, rtp_age, last_idr, reason, requested):
  server = network.H264NetworkServer(config(), models())
  track = stub(last_submitted_idr_at=last_idr, request_recovery=Mock())
  payload = {"keyframe_request": True, "screen_off": False, "recovery_reason": reason,
             "latest_rtp_age_ms": rtp_age, "video_age_ms": 395}
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: 10.0))
  monkeypatch.setattr(server, "_read_feedback", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  with pytest.raises(EOFError):
    await server._feedback(None, track)
  assert track.request_recovery.called is requested
  assert server.receiver_stall_pending is (reason == "video_stale")


@pytest.mark.parametrize("changes", [
  {"keyframe_request": False},
  {"recovery_reason": "unknown\nfield"},
  {"decode_age_ms": True, "latest_rtp_age_ms": 10_001},
  {"decode_age_ms": float("inf"), "latest_rtp_age_ms": -1},
])
@asyncio_test
async def test_recovery_timing_telemetry_requires_a_known_request_and_bounded_ages(monkeypatch, changes):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  payload = {"keyframe_request": True, "recovery_reason": "video_stale",
             "decode_age_ms": 351.5, "latest_rtp_age_ms": 11.5, **changes}
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  server = network.H264NetworkServer(config(), models())
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  assert len(messages) == 1
  assert "decode_age_ms=" not in messages[0] and "latest_rtp_age_ms=" not in messages[0]
  assert "unknown" not in messages[0]
  assert server.receiver_stall_at is None


@pytest.mark.parametrize("track_at,changes,accepted", [
  (9.96, {}, True),
  (9.96, {"latest_rtp_age_ms": 100}, True),
  (9.89, {"video_track_age_ms": 0}, False),  # The Pi cannot supply the C4 clock.
  (None, {}, False),
  (10.1, {}, False),
  (9.96, {"latest_rtp_age_ms": 101}, False),
  (9.96, {"latest_rtp_age_ms": None}, False),
  (9.96, {"latest_rtp_age_ms": True}, False),
  (9.96, {"screen_off": True}, False),
  (9.96, {"screen_off": None}, False),
  (9.96, {"keyframe_request": False}, False),
  (9.96, {"recovery_reason": "video_stale"}, False),
])
@asyncio_test
async def test_bitrate_decoder_feedback_requires_recent_media_at_both_ends(monkeypatch, track_at, changes, accepted):
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: 10.0))
  payload = {"keyframe_request": True, "recovery_reason": "decoder_error", "decoder_errors": 5,
             "screen_off": False, "latest_rtp_age_ms": 1.0, **changes}
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  server = network.H264NetworkServer(config(), models())
  note = Mock()
  monkeypatch.setattr(server.bitrate, "note_decoder_error", note)
  track = stub(last_video_at=track_at, request_recovery=Mock())
  with pytest.raises(EOFError):
    await server._feedback(None, track)
  if accepted:
    note.assert_called_once_with(10.0, 5)
  else:
    note.assert_not_called()
  assert track.request_recovery.call_count == int(payload["keyframe_request"])


def visible_camera_report(**changes):
  return {"decoded_fps": 19, "camera_display_fps": 15, "hidden_camera_fps": 0, "video_age_ms": 42,
          "screen_off": False, "display_fps": 16, "state_stale": False, **changes}


def stalled_camera_report(**changes):
  return {"keyframe_request": True, "recovery_reason": "video_stale", "video_age_ms": 364,
          "decode_age_ms": 364, "latest_rtp_age_ms": 0.28, "decoder_errors": 3, "screen_off": False, **changes}


@pytest.mark.parametrize("case", [
  "normal_rate", "low_rate", "track_stale", "rtp_fresh", "decoder", "no_request", "no_previous_frame", "duplicate",
  "late", "batched", "different_gap", "state_fresh", "lag", "hidden", "park", "screen_off", "guard", "disabled", "recovered", "rtp_resumed",
])
@asyncio_test
async def test_state_rate_during_a_shared_video_and_scene_stall(monkeypatch, case):
  settings = config()
  writes = Mock()
  settings.params = stub(get=lambda _key: 5_000_000, put=writes)
  server = network.H264NetworkServer(settings, models())
  server.bitrate.current = 5_000_000 if case == "normal_rate" else 600_000
  server.bitrate.disabled = case == "disabled"
  server.degraded = case == "guard"
  track = mutable_stub(last_video_at=None)
  healthy = visible_camera_report(park_page_visible=0, camera_view_hidden=0)
  request = stalled_camera_report(latest_rtp_age_ms=20 if case == "rtp_fresh" else 360,
                                  recovery_reason="decoder_error" if case == "decoder" else "video_stale")
  # 13:56:26. The C4 sender was current but the Pi was missing both UDP video
  # and TCP scenes. Its second IDR request belongs to the same interruption.
  changes = {"duplicate": {"video_age_ms": 550, "camera_display_age_ms": 550},
             "different_gap": {"video_age_ms": 1900, "camera_display_age_ms": 1900},
             "state_fresh": {"state_age_ms": 40, "state_gap_max_ms": 800}, "lag": {"loop_lag_max_ms": 150},
             "hidden": {"camera_view_hidden": 1}, "park": {"park_page_visible": 1}, "screen_off": {"screen_off": True}}
  freeze = healthy | {"decoded_fps": 3, "camera_display_fps": 5, "video_age_ms": 855, "camera_display_age_ms": 800,
                      "state_age_ms": 837, "loop_lag_max_ms": 5} | changes.get(case, {})
  reports = []
  if case != "no_previous_frame":
    reports.append((9.5, healthy))
  if case != "no_request":
    reports.append((10, request))
  if case == "recovered":
    reports.append((10.2, healthy))
  if case == "low_rate":
    reports.append((10.49, stalled_camera_report(latest_rtp_age_ms=861, video_age_ms=853)))
  if case == "rtp_resumed":
    reports.append((10.49, stalled_camera_report(latest_rtp_age_ms=12, video_age_ms=853)))
  end = {"batched": 10.02, "late": 11.3, "duplicate": 10.6}.get(case, 10.5)
  reports.extend([(end, freeze), (end + 0.2, freeze)])
  messages = []
  now = 0

  async def read(_reader):
    nonlocal now
    if not reports:
      raise EOFError
    now, payload = reports.pop(0)
    track.last_video_at = now - (0.3 if case == "track_stale" else 0.026)
    return wire.KIND.feedback, 0, payload

  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now))
  monkeypatch.setattr(server, "_read_feedback", read)
  protect = Mock()
  with pytest.raises(EOFError):
    await server._feedback(None, track, stub(protect_keyframes_until=protect))
  writes.assert_not_called()
  accepted = case in ("normal_rate", "low_rate")
  assert sum("state_pressure=video_and_state_stalled" in msg for msg in messages) == int(accepted)
  assert protect.call_args_list == ([call(end + network.BITRATE.shared_gap_window_s)] if accepted else [])
  assert server._state_hz() == (5 if case in ("screen_off", "guard") else 20)


@pytest.mark.parametrize("mode", ["visible", "guard", "recovery", "hidden", "no_pressure"])
@asyncio_test
async def test_completed_delivery_stalls_after_scene_drain(monkeypatch, mode):
  settings = config()
  writes = []
  settings.params = stub(get=lambda _key: 1_500_000, put=lambda _key, value, **_kwargs: writes.append(value))
  server = network.H264NetworkServer(settings, models())
  server.degraded = mode == "guard"
  now = 10
  if mode != "no_pressure":
    server.bitrate.sample(now, None, 1300, drain_age_s=0.35)

  async def read(_reader):
    nonlocal now
    now += 1
    if now > 13:
      raise EOFError
    payload = visible_camera_report(camera_stalls_500ms=1, camera_display_gap_max_ms=751, decoded_gap_max_ms=733,
                                    state_gap_max_ms=555, rtp_gap_max_ms=550, loop_lag_max_ms=5, park_page_visible=0,
                                    camera_view_hidden=int(mode == "hidden"), keyframe_request=mode == "recovery")
    return wire.KIND.feedback, now, payload

  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now))
  monkeypatch.setattr(server, "_read_feedback", read)
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  server.bitrate.sample(13.1, None, 0, degraded=server.degraded)
  assert writes == ([1_125_000] if mode == "visible" else [])


@pytest.mark.parametrize("case", ["matched", "unverified", "old", "short", "normal_rate", "ack", "screen_off"])
@asyncio_test
async def test_matched_half_second_stall_protects_headers_without_slowing_the_scene(monkeypatch, case):
  settings = config()
  writes = Mock()
  settings.params = stub(get=lambda _key: 5_000_000, put=writes)
  server = network.H264NetworkServer(settings, models())
  server.bitrate.current = 1_500_000 if case == "normal_rate" else 600_000
  # 13:56:50. Lost packets do not invalidate a verified delay after transmission.
  gap = visible_camera_report(camera_stalls_500ms=int(case != "short"), camera_display_gap_max_ms=400 if case == "short" else 2429,
                              decoded_gap_max_ms=2420, park_page_visible=0, camera_view_hidden=0, loop_lag_max_ms=15,
                              screen_off=case == "screen_off", rtp_gap_max_ms=2416, rtp_gap_kernel_ms=2416,
                              rtp_gap_tcp_max_ms=2402, rtp_gap_probe_sent=3, rtp_gap_probe_acks=int(case == "ack"),
                              rtp_gap_socket_wait_ms=2, rtp_gap_dispatch_ms=1, rtp_gap_prev_wait_ms=3, rtp_gap_socket_drops=0,
                              rtp_gap_seq_step=57, gap_packets=[100, 0, 157, 4500])
  now = 9
  messages = []

  def match(_edges, *, end_at=None):
    if case == "unverified":
      return None
    return 1116 if end_at is None else (5500 if case == "old" else 2720)

  async def read(_reader):
    nonlocal now
    now += 1
    if now > 10:
      raise EOFError
    return wire.KIND.feedback, 0, gap

  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now))
  monkeypatch.setattr(server, "_read_feedback", read)
  protect = Mock()
  with pytest.raises(EOFError):
    await server._feedback(None, stub(), stub(gap_packet_write_ms=match, protect_keyframes_until=protect))
  writes.assert_not_called()
  assert protect.call_args_list == ([call(10 + network.BITRATE.shared_gap_window_s)] if case == "matched" else [])
  assert any("state_pressure=shared_gap_low_bandwidth" in msg for msg in messages) == (case == "matched")
  assert server._state_hz() == (5 if case == "screen_off" else 20)


@pytest.mark.parametrize("mode", ["normal", "no_match", "lost", "guard", "stale", "spoof"])
@asyncio_test
async def test_feedback_uses_matched_adjacent_writes_to_limit_competing_traffic(monkeypatch, mode):
  settings = config()
  changes = []
  settings.params = stub(get=lambda _key: 1_500_000, put=lambda _key, value, **_kwargs: changes.append(value))
  server = network.H264NetworkServer(settings, models())
  server.degraded = mode == "guard"
  messages = []
  now = 10

  def match(edges, *, end_at=None):
    if mode in ("no_match", "spoof"):
      return None
    if end_at is not None:
      assert end_at == now + 1000
      return 3000 if mode == "stale" else 900
    return 47

  async def read(_reader):
    nonlocal now
    now += 1
    if now > 13:
      raise EOFError
    payload = visible_camera_report(camera_stalls_500ms=0, camera_display_gap_max_ms=420, decoded_gap_max_ms=418,
                                    park_page_visible=0, camera_view_hidden=0, loop_lag_max_ms=4, rtp_gap_max_ms=376,
                                    rtp_gap_kernel_ms=371, rtp_gap_tcp_max_ms=356, rtp_gap_probe_sent=2, rtp_gap_probe_acks=0,
                                    rtp_gap_socket_wait_ms=2, rtp_gap_dispatch_ms=4, rtp_gap_prev_wait_ms=1,
                                    rtp_gap_seq_step=1, gap_packets=[65535, now, int(mode == "lost"), now + 4500], udp_drops_delta=0)
    if mode == "spoof":
      payload.update(rtp_gap_write_ms=1, rtp_gap_write_age_ms=500, rtp_shared_gaps=999)
    return wire.KIND.feedback, now, payload

  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now))
  monkeypatch.setattr(network, "VIDEO", replace(network.VIDEO, probe_clock=lambda: now + 1000))
  monkeypatch.setattr(server, "_read_feedback", read)
  protect = Mock()
  with pytest.raises(EOFError):
    await server._feedback(None, stub(), stub(gap_packet_write_ms=match, protect_keyframes_until=protect))
  assert protect.call_args_list == ([call(20), call(21)] if mode == "normal" else [])
  server.bitrate.sample(13.25, None, 0, degraded=server.degraded)
  assert changes == ([1_125_000] if mode == "normal" else [])
  assert server._state_hz() == (5 if mode == "guard" else 20)
  assert all("999" not in msg for msg in messages)
  if mode == "normal":
    assert "rtp_shared_gaps=1 | state_target_hz=20" in messages[0]
    assert "rtp_shared_gaps=3 | state_target_hz=20" in messages[-1]


@pytest.mark.parametrize("mode", [
  "loss", "duplicate", "mismatch", "reordered", "late", "sender", "local", "short", "echo", "unmatched", "no_stall", "two_probes", "hidden",
])
@asyncio_test
async def test_repeated_gaps_with_missing_packets_require_matching_fast_writes(monkeypatch, mode):
  settings = config()
  changes = []
  settings.params = stub(get=lambda _key: 1_500_000, put=lambda _key, value, **_kwargs: changes.append(value))
  server = network.H264NetworkServer(settings, models())
  # Dec 30, 14:06:44-50. The TCP state stream paused with RTP, but the
  # hardware sender kept writing. No corresponding pair was adjacent.
  reports = iter([(44., 28, 542.84, 144.91, 566.83), (47., 33, 2135.08, 198.65, 2521.93), (50., 48, 894.78, 303.82, 1016.76)])
  now = elapsed = age = 0.

  def match(edges, *, end_at=None):
    if mode == "unmatched":
      return None
    if end_at is None:
      return elapsed
    return age

  async def read(_reader):
    nonlocal now, elapsed, age
    record = next(reports, None)
    if record is None:
      raise EOFError
    now, step, gap, elapsed, display = record
    age = gap + (2500 if mode == "late" else 300)
    if mode == "duplicate":
      age = (now - 43.) * 1000
    if mode == "sender":
      elapsed = gap * .8
    if mode == "reordered":
      step = 65533
    first = 65520
    edges = [first, 1234, (first + step) & 0xffff, 10234]
    payload = visible_camera_report(camera_stalls_500ms=int(mode != "no_stall"), camera_display_gap_max_ms=display,
                                    decoded_gap_max_ms=90 if mode == "short" else display - 25,
                                    park_page_visible=0, camera_view_hidden=int(mode == "hidden"), loop_lag_max_ms=15, rtp_gap_max_ms=gap,
                                    rtp_gap_kernel_ms=gap, rtp_gap_tcp_max_ms=gap, rtp_gap_probe_sent=2 if mode == "two_probes" else 3,
                                    rtp_gap_probe_acks=int(mode == "echo"), rtp_gap_socket_drops=int(mode == "local"),
                                    rtp_gap_socket_wait_ms=1, rtp_gap_dispatch_ms=2, rtp_gap_prev_wait_ms=3,
                                    rtp_gap_seq_step=step + int(mode == "mismatch"), gap_packets=edges)
    return wire.KIND.feedback, int(now), payload

  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now))
  monkeypatch.setattr(server, "_read_feedback", read)
  protect = Mock()
  with pytest.raises(EOFError):
    await server._feedback(None, stub(), stub(gap_packet_write_ms=match, protect_keyframes_until=protect))
  assert protect.call_count == (2 if mode == "loss" else 0)
  server.bitrate.sample(now + .25, None, 0)
  assert changes == ([1_125_000] if mode == "loss" else [])


async def replay_decode_stall_feedback(monkeypatch, reports, track_age_ms=40):
  settings = config()
  writes = []
  settings.params = stub(get=lambda _key: None, put=lambda _key, value, **_kwargs: writes.append(value))
  server = network.H264NetworkServer(settings, models())
  note = Mock(wraps=server.bitrate.note_decode_stall)
  monkeypatch.setattr(server.bitrate, "note_decode_stall", note)
  now = 10.0
  track = mutable_stub(last_video_at=None, request_recovery=Mock())
  messages = iter(reports)

  async def read(_reader, budget_s=None):
    nonlocal now
    payload = next(messages, None)
    if payload is None:
      raise EOFError
    now += 0.3
    track.last_video_at = now - track_age_ms / 1000
    return wire.KIND.feedback, 0, payload

  def receiver_report(sequence, lost):
    return stub(ssrc=1, highest_seq_no=sequence, packets_lost=lost, fraction_lost=0)

  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now))
  monkeypatch.setattr(network, "read_control", read)
  server.bitrate.sample(now, receiver_report(100, 73), 0)
  with pytest.raises(EOFError):
    await server._feedback(None, track)
  server.bitrate.sample(now, receiver_report(200, 77), 0)
  return note.call_count, writes


@pytest.mark.parametrize("interruption,expected_writes", [
  ([], [3_750_000]),
  ([{"screen_off": True}], []),
  ([visible_camera_report(camera_display_fps=0, hidden_camera_fps=19)], []),
])
@asyncio_test
async def test_distinct_visible_camera_stalls_with_rtcp_loss_and_unchanged_decoder_count(monkeypatch, interruption, expected_writes):
  # One quiet decoder can request several keyframes during a gap. Only resumed
  # visible camera frames separate that gap from the next eligible observation.
  reports = [stalled_camera_report(), visible_camera_report(), stalled_camera_report(), stalled_camera_report(),
             *interruption, visible_camera_report(), stalled_camera_report()]
  notes, writes = await replay_decode_stall_feedback(monkeypatch, reports)
  assert notes == 2 and writes == expected_writes


@pytest.mark.parametrize("healthy,stalled,track_age_ms", [
  ({"camera_display_fps": 0}, {}, 40),
  ({"hidden_camera_fps": 1}, {}, 40),
  ({"decoded_fps": False}, {}, 40),
  ({"video_age_ms": 350}, {}, 40),
  ({"screen_off": None}, {}, 40),
  ({}, {"screen_off": None}, 40),
  ({}, {"decode_age_ms": True}, 40),
  ({}, {"decode_age_ms": 349}, 40),
  ({}, {"video_age_ms": 2001}, 40),
  ({}, {"latest_rtp_age_ms": 101}, 40),
  ({}, {"video_track_age_ms": 1}, 120),
])
@asyncio_test
async def test_decode_stall_requires_visible_recovery_and_fresh_media_at_both_ends(monkeypatch, healthy, stalled, track_age_ms):
  reports = [visible_camera_report(**healthy), stalled_camera_report(**stalled), stalled_camera_report()]
  assert await replay_decode_stall_feedback(monkeypatch, reports, track_age_ms) == (0, [])


@pytest.mark.parametrize("changes,following,accepted", [
  ({}, None, True),
  ({"recovery_reason": "decoder_error"}, None, False),
  ({"recovery_reason": "video_startup"}, None, False),
  ({"keyframe_request": 1}, None, False),
  ({"video_age_ms": True}, None, False),
  ({"video_age_ms": 349}, None, False),
  ({"video_age_ms": 2001}, None, False),
  ({"screen_off": True}, None, False),
  ({}, {"decoded_fps": 10, "video_age_ms": 438}, True),
  ({}, {"decoded_fps": 4, "video_age_ms": 50}, False),
  ({}, {"screen_off": True}, False),
])
@asyncio_test
async def test_only_recent_video_stale_recovery_feedback_is_kept_as_receiver_pressure(monkeypatch, changes, following, accepted):
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: 10.0))
  reports = [{"keyframe_request": True, "recovery_reason": "video_stale", "video_age_ms": 350, **changes}]
  if following is not None:
    reports.append(following)
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[
    *((wire.KIND.feedback, i, report) for i, report in enumerate(reports)), EOFError(),
  ]))
  server = network.H264NetworkServer(config(), models())
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  assert server.receiver_stall_at == (10.0 if accepted else None)


@asyncio_test
async def test_recovered_feedback_cannot_hide_stall_from_next_bitrate_sample(monkeypatch):
  monkeypatch.setattr(network, "BITRATE", replace(network.BITRATE, sample_interval_s=0.005))
  bad_report = {"keyframe_request": True, "recovery_reason": "video_stale", "video_age_ms": 360}
  recovered_report = {"decoded_fps": 20, "video_age_ms": 50}
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[
    (wire.KIND.feedback, 0, bad_report), (wire.KIND.feedback, 1, recovered_report), EOFError(),
  ]))
  settings = config()
  settings.params = stub(get=lambda _key: None)
  server = network.H264NetworkServer(settings, models())
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  assert server.receiver_stall_at is None and server.receiver_stall_pending

  sampled = asyncio.Event()
  samples = []

  def sample(_now, _report, _queued_bytes, **status):
    samples.append((status["receiver_stalled"], status["receiver_stall_observed"]))
    if len(samples) == 2:
      sampled.set()

  monkeypatch.setattr(server.bitrate, "sample", sample)
  writer = stub(transport=stub(get_write_buffer_size=lambda: 0))
  monitor = asyncio.create_task(server._network_budget(writer, Stream()))
  try:
    await asyncio.wait_for(sampled.wait(), 1)
    assert samples[:2] == [(False, True), (False, False)]
  finally:
    monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
      await monitor


@asyncio_test
async def test_existing_perf_window_logs_source_and_bounded_nack_diagnostics_without_affecting_stream(monkeypatch):
  clock, messages, writes = [0.0], [], []
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0], thread_time=lambda: 0.0,
                                                     monotonic_ns=lambda: int(clock[0] * 1e9)))
  monkeypatch.setattr(network, "flog", messages.append)
  stream, track = factory()
  track.take_source_status_fields = Mock(return_value=" | source_input_frames=0")
  track.params = stub(get=Mock(side_effect=[OSError("temporary read failure"), 5_000_000]))
  stream.get_cluster_rtcp_stats = Mock(side_effect=[
    {"nack_packets": 3, "nack_requested": 18, "nack_distance_ge100": 2, "nack_distance_unavailable": 1,
     "nack_distance_max": 130, "rtcp_invalid": 0, "rtcp_limited": 0},
    {"nack_packets": 3, "nack_requested": 18, "nack_distance_max": None,
     "rtcp_invalid": -1, "rtcp_limited": True, "unknown": "bad\nlog"},
  ])

  def write(packet):
    writes.append(packet)
    if len(writes) == 3:
      raise ConnectionError("end test stream")

  async def drain(_writer, **_kwargs):
    clock[0] += 10.0
    return 0.107 if len(writes) == 1 else 0.002

  monkeypatch.setattr(network, "drain_state", drain)
  server = network.H264NetworkServer(config(), models())
  with pytest.raises(ConnectionError, match="end test stream"):
    await server._states(stub(write=write), track, stream)
  reports = [line for line in messages if "[CLUSTER_H264_PERF]" in line]
  assert len(reports) == stream.get_cluster_rtcp_stats.call_count == 2
  assert track.take_source_status_fields.call_args_list == [call(10.0), call(20.0)]
  assert all("source_input_frames=0" in report for report in reports)
  assert "state_drain_max_ms=107.00" in reports[0] and "state_drain_max_ms=2.00" in reports[1]
  assert all("state_target_hz=20" in report for report in reports)
  assert "encoder_bitrate_setting=unavailable" in reports[0]
  assert "encoder_bitrate_setting=5000000" in reports[1]
  assert "rtcp_nack_requested=18" in reports[0] and "rtcp_nack_distance_max=130" in reports[0]
  assert "rtcp_nack_distance_ge100=2" in reports[0] and "rtcp_nack_distance_unavailable=1" in reports[0]
  assert "rtcp_invalid=0" in reports[0] and "rtcp_limited=0" in reports[0]
  assert "rtcp_nack_distance_max=none" in reports[1] and "rtcp_nack_requested=18" in reports[1]
  assert "rtcp_invalid=" not in reports[1] and "rtcp_limited=" not in reports[1] and "unknown" not in reports[1]
  assert not stream.stopped and not track.stop.called


@asyncio_test
async def test_receiver_network_telemetry_is_logged_without_changing_recovery_or_vehicle_state(monkeypatch):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  telemetry = {"loop_lag_max_ms": 153.25, "loop_wall_ms": 1005, "loop_cpu_ms": 82.75, "loop_samples": 8,
               "rtp_contiguous_gap_max_ms": 116.25, "yuv_recovery_dequeued": 1, "rtp_gap_kernel_end_s": 3899.259,
               "rtp_gap_max_ms": 120, "jitter_output_gap_max_ms": 139.7, "jitter_marker_frames": 121, "jitter_nack_retries": 3,
               "jitter_late_discards": 7, "jitter_broken_references": 4, "jitter_nack_suppressed": 11,
               "jitter_slice_nacks": 3, "jitter_slice_fills": 2, "jitter_unrequested_releases": 1,
               "pi_resource_age_ms": 2100, "pi_system_cpu_pct": 15, "pi_cpu_pct": 110, "pi_gpu_pct": 11, "pi_wifi_freq_mhz": 2457,
               "jitter_drained_frames": 3, "jitter_deadline_releases": 1, "jitter_history_releases": 2, "camera_stalls_500ms": 2,
               "camera_intervals": 17, "camera_interval_sum_ms": 1445.2, "camera_gaps_100ms": 4, "camera_gaps_250ms": 3,
               "camera_decode_to_display_max_ms": 53.4, "state_gap_max_ms": 505.4,
               "decoded_gap_max_ms": 151.25, "rgb_gap_max_ms": 148.5, "rgb_burst_frames": 3, "rgb_intervals": 20,
               "rgb_dispatch_wait_avg_ms": 2.25, "rgb_worker_avg_ms": 5.0, "rgb_resume_wait_avg_ms": 2.75,
               "rgb_catchup_dequeued": 1, "pending_replaced_frames": 2, "camera_yuv_frames": 17, "camera_rgb_frames": 0, "camera_display_age_ms": 2100,
               "udp_sockets": 1, "udp_drops_total": 103, "udp_drops_delta": 3,
               "udp_rmem_bytes": 201216, "udp_rcvbuf_bytes": 2097152}
  payload = dict(telemetry, gap_start_pts=0, gap_end_pts=4500, rtp_submit_gap_ms=12345)
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  track = stub(request_recovery=Mock())
  stream = stub(gap_submission_times=Mock(return_value=(49.58, 1.23)))
  server = network.H264NetworkServer(config(), models())
  with pytest.raises(EOFError):
    await server._feedback(None, track, stream)
  stream.gap_submission_times.assert_called_once_with(0, 4500)
  assert len(messages) == 1
  assert "rtp_submit_gap_ms=49.58 | rtp_submit_call_max_ms=1.23" in messages[0]
  assert "gap_start_pts" not in messages[0] and "12345" not in messages[0]
  assert "rtp_gap_kernel_end_s=3899.259" in messages[0]
  telemetry.pop("rtp_gap_kernel_end_s")
  for key, value in telemetry.items():
    assert f"{key}={value:.2f}" in messages[0]
  track.request_recovery.assert_not_called()
  assert server.health == {} and not server.screen_off


@pytest.mark.parametrize("key", ["park_page_visible", "camera_view_hidden"])
@asyncio_test
async def test_receiver_visibility_logs_only_explicit_zero_or_one(monkeypatch, key):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  reports = [{"display_fps": 19, "pi_wifi_signal_dbm": -42}] + [{key: value, "pi_wifi_signal_dbm": value} for value in (0, 1, True, 2, 0.5)]
  packets = [(wire.KIND.feedback, 0, report) for report in reports]
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[*packets, EOFError()]))
  server = network.H264NetworkServer(config(), models())
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  assert len(messages) == len(reports)
  assert "pi_wifi_signal_dbm=-42" in messages[0]
  assert all("pi_wifi_signal_dbm=" not in line for line in messages[1:])
  assert f"{key}=0 |" in messages[1] and f"{key}=1 |" in messages[2]
  assert all(f"{key}=" not in message for message in [messages[0], *messages[3:]])


@pytest.mark.parametrize("invalid", [None, True, -1, float("nan"), float("inf"), 1e9 + 1, "bad\nlog", [], {}])
@asyncio_test
async def test_unavailable_or_malformed_receiver_network_telemetry_is_omitted(monkeypatch, invalid):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  keys = ("loop_lag_max_ms", "loop_wall_ms", "loop_cpu_ms", "loop_samples", "udp_sockets",
          "rtp_gap_max_ms", "jitter_output_gap_max_ms", "jitter_marker_frames", "jitter_nack_retries",
          "jitter_late_discards", "jitter_broken_references",
          "rgb_dispatch_wait_avg_ms", "rgb_worker_avg_ms", "rgb_resume_wait_avg_ms",
          "decoded_gap_max_ms", "rgb_gap_max_ms", "rgb_burst_frames", "rgb_intervals", "rgb_catchup_dequeued", "pending_replaced_frames",
          "udp_drops_total", "udp_drops_delta", "udp_rmem_bytes", "udp_rcvbuf_bytes")
  payload = dict.fromkeys(keys, invalid)
  payload["camera_display_fps"] = 19.5
  monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, payload), EOFError()]))
  server = network.H264NetworkServer(config(), models())
  with pytest.raises(EOFError):
    await server._feedback(None, stub())
  assert len(messages) == 1 and "camera_display_fps=19.50" in messages[0]
  assert all(f"{key}=" not in messages[0] for key in keys)


def test_camera_age_uses_the_native_boot_clock_including_suspend(monkeypatch):
  get_boot = Mock(return_value=12_000_000_000)
  monkeypatch.setattr(network, "time", stub(CLOCK_BOOTTIME=7, clock_gettime_ns=get_boot, monotonic_ns=lambda: 9))
  assert network.camera_clock_ns() == 12_000_000_000
  get_boot.assert_called_once_with(7)
  monkeypatch.setattr(network, "time", stub(monotonic_ns=lambda: 9))
  assert network.camera_clock_ns() == 9


@pytest.mark.parametrize("uptime,age", [(None, None), (True, 1), (12, False), (2, 3), (10, -1), (2**32, 10), ("12", 1)])
def test_receiver_timing_ignores_missing_or_invalid_samples(uptime, age):
  assert network._receiver_timing_fields({"pi_uptime_s": uptime, "pi_h264_age_s": age}) == ""


@asyncio_test
async def test_real_control_socket_negotiates_video_separately_and_streams_state_without_frame_acks(monkeypatch, display_readiness):
  messages, statuses = [], []
  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "write_network_status", statuses.append)
  stream, track = factory()
  server = network.H264NetworkServer(config(), models(), lambda _sdp: (stream, track))
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    kind, _, hello = await network.read_control(reader)
    assert kind == wire.KIND.hello and hello["codec"] == "h264" and hello["transport"] == "webrtc"
    assert hello["receiver_timing"] is True
    await network.write_control(writer, wire.KIND.offer, {"type": "offer", "sdp": "v=0\r\noffer", "pi_uptime_s": 51, "pi_h264_age_s": 29})
    assert (await network.read_control(reader))[0] == wire.KIND.answer
    for _ in range(3):
      kind, sequence, state = await network.read_control(reader)
      assert kind == wire.KIND.state and wire.validate_scene(state)
      assert state["state_seq"] == sequence
    server.status_updated = time.monotonic() - 2
    await network.read_control(reader)
    assert statuses.count("127.0.0.1") >= 2  # Connection status expires after 10s unless renewed.
    display_readiness.assert_called_once_with("network", False)
    # A feedback packet reports telemetry only; state sends did not wait for it.
    await network.write_control(writer, wire.KIND.feedback, {"screen_off": True, "display_fps": 19.5})
    for _ in range(20):
      if server.screen_off:
        break
      await asyncio.sleep(0.005)
    assert server.screen_off
    assert any("compose=pi" in message and "pi_uptime_s=51 | pi_h264_age_s=29" in message for message in messages)
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()
  assert stream.stopped and track.stop.called and statuses[-1] is None
  assert not server.clients and server.active is None
  assert display_readiness.call_args == call("network", False)


@pytest.mark.parametrize("offered", [None, "zlib", "zlib-prev", "zlib-prev-d2", "zlib-prev-d2b", "unsupported"])
@asyncio_test
async def test_state_compression_is_negotiated_and_legacy_peers_stay_on_json(monkeypatch, offered):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  stream, track = factory()
  server = network.H264NetworkServer(config(), models(), lambda _sdp: (stream, track))
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    kind, _, hello = await network.read_control(reader)
    assert kind == wire.KIND.hello and hello["state_compression"] == "zlib"
    assert hello["state_dictionary"] == "zlib-prev"
    assert hello["state_path_delta"] == "zlib-prev-d2"
    assert hello["state_path_packed"] == "zlib-prev-d2b"
    offer = {"type": "offer", "sdp": "v=0\r\noffer"}
    if offered is not None:
      offer["state_compression"] = offered
    await network.write_control(writer, wire.KIND.offer, offer)
    kind, _, answer = await network.read_control(reader)
    assert kind == wire.KIND.answer
    delta, packed = offered == "zlib-prev-d2", offered == "zlib-prev-d2b"
    compressed = offered in ("zlib", *wire.DICTIONARY_ENCODINGS)
    dictionary = wire.SceneDictionary() if offered in wire.DICTIONARY_ENCODINGS else None
    assert answer.get("state_compression") == (offered if compressed else None)
    for _ in range(2):
      kind, sequence, size = wire.unpack_control_header(await reader.readexactly(wire.CONTROL.header.size))
      expected = {"zlib-prev-d2": wire.KIND.state_delta_zlib, "zlib-prev-d2b": wire.KIND.state_packed_zlib}
      assert kind == expected.get(offered, wire.KIND.state_zlib if compressed else wire.KIND.state)
      scene = wire.decode_state_payload(kind, await reader.readexactly(size), dictionary=dictionary, allow_deltas=delta, allow_packed=packed)
      assert scene["path"]["path_x"] == [1.0, 2.0]
      assert scene["state_seq"] == sequence and scene["hud"]["v_ego"] == 12.5
      assert wire.validate_scene(scene)
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()
  assert stream.stopped and not server.clients


@pytest.mark.parametrize("send_offer", [False, True])
@asyncio_test
async def test_initial_offer_has_its_own_bounded_cold_start_budget(monkeypatch, send_offer):
  assert network.SESSION.initial_offer_timeout_s == 30.0
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  monkeypatch.setattr(network, "SESSION", replace(network.SESSION, initial_offer_timeout_s=0.2 if send_offer else 0.03))
  real_read, budgets = network.read_control, []

  async def record_read(reader, budget_s=8.0):
    budgets.append(budget_s)
    return await real_read(reader, budget_s)

  monkeypatch.setattr(network, "read_control", record_read)
  stream, track = factory()
  create_stream = Mock(return_value=(stream, track))
  server = network.H264NetworkServer(config(), models(), create_stream)
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    assert (await real_read(reader))[0] == wire.KIND.hello
    if send_offer:
      await asyncio.sleep(0.06)
      await network.write_control(writer, wire.KIND.offer, {"type": "offer", "sdp": "v=0\r\noffer"})
      assert (await real_read(reader))[0] == wire.KIND.answer
      assert (await real_read(reader))[0] == wire.KIND.state
      assert budgets == [0.2, None]  # The live feedback watchdog owns its read deadline.
      create_stream.assert_called_once()
    else:
      kind, _, payload = await real_read(reader)
      assert kind == wire.KIND.error and payload["error"] == "TimeoutError"
      assert budgets == [0.03]
      create_stream.assert_not_called()
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()
  assert not server.clients and server.active is None
  assert stream.stopped == send_offer and track.stop.called == send_offer


@pytest.mark.parametrize("action", ["offer", "stall", "repeat", "invalid"])
@asyncio_test
async def test_negotiated_scene_preparation_is_one_bounded_extension_before_media(monkeypatch, action):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  monkeypatch.setattr(network, "SESSION", replace(network.SESSION, initial_offer_timeout_s=0.08, scene_preparation_timeout_s=0.3))
  real_read, budgets = network.read_control, []

  async def record_read(reader, budget_s=8.0):
    budgets.append(budget_s)
    return await real_read(reader, budget_s)

  monkeypatch.setattr(network, "read_control", record_read)
  stream, track = factory()
  make_stream = Mock(return_value=(stream, track))
  server = network.H264NetworkServer(config(), models(), make_stream)
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    kind, _, hello = await real_read(reader)
    assert kind == wire.KIND.hello and hello["scene_prepare"] is True
    await asyncio.sleep(0.02)
    await network.write_control(writer, wire.KIND.prepare, {"phase": "wrong" if action == "invalid" else "scene"})
    if action == "offer":
      await asyncio.sleep(0.1)  # Cold setup exceeds the ordinary initial budget.
      await network.write_control(writer, wire.KIND.offer, {"type": "offer", "sdp": "v=0\r\noffer"})
      assert (await real_read(reader))[0] == wire.KIND.answer
      assert (await real_read(reader))[0] == wire.KIND.state
      assert budgets[-1] is None and network.SESSION.feedback_timeout_s == 8.0
      make_stream.assert_called_once()
    else:
      if action == "repeat":
        await network.write_control(writer, wire.KIND.prepare, {"phase": "scene"})
      kind, _, payload = await real_read(reader)
      assert kind == wire.KIND.error
      assert payload["error"] == ("TimeoutError" if action == "stall" else "ValueError")
      make_stream.assert_not_called()
    assert budgets[0] == 0.08
    if action != "invalid":
      assert 0 < budgets[1] < 0.29  # Time already spent waiting is deducted.
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()
  assert not server.clients and server.active is None and server.state_drain_started is None


@asyncio_test
async def test_short_state_pause_keeps_video_session_and_resumes_with_latest_models(monkeypatch):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  bitrate = replace(network.BITRATE, tcp_pressure_s=0.30)
  monkeypatch.setattr(network, "BITRATE", bitrate)
  monkeypatch.setattr(network_bitrate, "BITRATE", bitrate)
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  stream, track = factory()
  source = models()
  server = network.H264NetworkServer(config(), source, lambda _sdp: (stream, track))
  resumed = asyncio.Event()
  states = server._states

  class PausedWriter:
    def __init__(self, writer):
      self.writer, self.transport = writer, writer.transport
      self.first = True

    def write(self, data):
      self.writer.write(data)

    async def drain(self):
      if self.first:
        self.first = False
        await resumed.wait()
      await self.writer.drain()

  async def paused_states(writer, camera, rtc_stream, compression=None):
    await states(PausedWriter(writer), camera, rtc_stream, compression=compression)

  monkeypatch.setattr(server, "_states", paused_states)
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    assert (await network.read_control(reader))[0] == wire.KIND.hello
    await network.write_control(writer, wire.KIND.offer, {"type": "offer", "sdp": "v=0\r\noffer"})
    assert (await network.read_control(reader))[0] == wire.KIND.answer
    assert (await network.read_control(reader))[0] == wire.KIND.state
    await asyncio.sleep(0.35)  # Exceeds the former 250 ms reconnect threshold.
    assert server.active is not None and not stream.stopped
    assert server.state_drain_started is not None
    assert source.get_render_data.call_count == 1  # No pending snapshots accumulate.
    valid, hud, path = source.get_render_data.return_value
    source.get_render_data.return_value = valid, {**hud, "v_ego": 31.0}, path
    resumed.set()
    kind, sequence, snapshot = await network.read_control(reader, budget_s=1)
    assert kind == wire.KIND.state and sequence == 1 and snapshot["hud"]["v_ego"] == 31.0
    assert sum("[CLUSTER_H264_CONNECTED]" in line for line in messages) == 1
    assert any("STATE_BACKPRESSURE" in line for line in messages)
    assert any("STATE_RECOVERED" in line for line in messages)
    assert server.bitrate.state_pressure_at is not None
    assert server._state_hz() == 20
    assert not stream.stopped
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()


@pytest.mark.parametrize("moving", [False, True])
@asyncio_test
async def test_stalled_scene_drain_rechecks_address_without_cutting_live_video(monkeypatch, moving):
  monkeypatch.setattr(network, "STATE", replace(network.STATE, drain_warn_s=0.001))
  monkeypatch.setattr(network, "POLL", replace(network.POLL, address_interval_s=0.005))
  released, done = asyncio.Event(), asyncio.Event()
  async def stalled():
    try:
      await released.wait()
    finally:
      done.set()

  def peer_progress(_since):
    if moving:
      released.set()
    return moving

  writer = stub(drain=stalled, transport=stub(get_write_buffer_size=lambda: 2048))
  check = Mock(side_effect=[False, True])
  task = network.drain_state(writer, peer_progress=peer_progress, address_changed=check)
  if moving:
    await asyncio.wait_for(task, 0.5)
  else:
    with pytest.raises(ConnectionError, match="IPv4 changed"):
      await asyncio.wait_for(task, 0.5)
  assert check.call_count == 2 and done.is_set()


@pytest.mark.parametrize("cancel", [False, True])
@asyncio_test
async def test_state_write_stall_has_a_hard_deadline_and_cleans_pending_drain(monkeypatch, cancel):
  monkeypatch.setattr(network, "STATE", replace(network.STATE, drain_warn_s=0.01, drain_timeout_s=0.05))
  started, finished = asyncio.Event(), asyncio.Event()

  async def stalled():
    started.set()
    try:
      await asyncio.Event().wait()
    finally:
      finished.set()

  writer = stub(drain=stalled, transport=stub(get_write_buffer_size=lambda: 4096))
  task = asyncio.create_task(network.drain_state(writer))
  await started.wait()
  if cancel:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
  else:
    with pytest.raises(TimeoutError, match=r"Scene TCP write stalled for 0\.05 seconds"):
      await asyncio.wait_for(task, 0.5)
  assert finished.is_set()


@pytest.mark.parametrize("reports,drains,finish", [
  (True, True, True), (True, True, False), (True, False, False), (False, True, False),
])
@asyncio_test
async def test_delayed_feedback_preserves_framing_only_while_media_and_scene_progress(monkeypatch, reports, drains, finish):
  monkeypatch.setattr(network, "time", stub(monotonic=time.perf_counter))
  server = network.H264NetworkServer(config(), models())
  reader = asyncio.StreamReader()
  frame = wire.pack_control(wire.KIND.feedback, {"state_stale": False}, 19)
  partial = wire.CONTROL.header.size + 1
  reader.feed_data(frame[:partial])
  monkeypatch.setattr(network, "SESSION", replace(network.SESSION, feedback_timeout_s=0.03, feedback_grace_s=0.03))
  messages = []

  def log(message):
    messages.append(message)
    if finish:
      reader.feed_data(frame[partial:])

  monkeypatch.setattr(network, "flog", log)
  read = asyncio.create_task(server._read_feedback(reader))
  await asyncio.sleep(0)
  now = time.perf_counter()
  server.bitrate.report_samples = 2
  server.bitrate.report_at = now if reports else now - 12
  server.last_state_drained_at = now if drains else now - 12
  if finish:
    assert await read == (wire.KIND.feedback, 19, {"state_stale": False})
  else:
    budget = "0.06" if reports and drains else "0.03"
    with pytest.raises(TimeoutError, match=f"Pi TCP feedback stalled for {budget} seconds"):
      await read
  assert len(messages) == int(reports and drains)


@pytest.mark.parametrize("finish", [True, False])
@asyncio_test
async def test_state_write_continues_same_packet_once_after_a_new_pi_display_report(monkeypatch, finish):
  monkeypatch.setattr(network, "time", stub(monotonic=time.perf_counter))
  server = network.H264NetworkServer(config(), models())
  monkeypatch.setattr(network, "STATE", replace(network.STATE, drain_warn_s=0.001, drain_timeout_s=0.03, drain_grace_s=0.03))
  released = asyncio.Event()
  writer = stub(drain=AsyncMock(side_effect=released.wait), transport=stub(get_write_buffer_size=lambda: 1200))
  messages = []

  def log(message):
    messages.append(message)
    if "STATE_BACKPRESSURE" in message:
      server.last_display_report_at = time.perf_counter()
    if "CONTROL_GRACE" in message and finish:
      released.set()

  monkeypatch.setattr(network, "flog", log)
  write = network.drain_state(writer, peer_progress=server._state_peer_progress)
  if finish:
    await write
    assert "STATE_RECOVERED" in messages[-1]
  else:
    with pytest.raises(TimeoutError, match=r"Scene TCP write stalled for 0\.06 seconds"):
      await write
  writer.drain.assert_awaited_once()
  assert sum("CONTROL_GRACE" in line for line in messages) == 1


@pytest.mark.parametrize("operation,finishes_at,expected_end", [
  ("feedback", 19.0, 19.0), ("feedback", None, 24.0),
  ("write", 7.0, 7.0), ("write", None, 11.0),
])
@asyncio_test
async def test_delayed_control_keeps_live_rtp_session_only_until_hard_deadline(monkeypatch, operation, finishes_at, expected_end, display_readiness):
  server = network.H264NetworkServer(config(), models())
  clock = [100.0]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0]))
  reader = asyncio.StreamReader()
  packet = wire.pack_control(wire.KIND.feedback, {"state_stale": False}, 19)
  split = wire.CONTROL.header.size + 1
  reader.feed_data(packet[:split])
  released = asyncio.Event()
  writer = stub(drain=AsyncMock(side_effect=released.wait), transport=stub(get_write_buffer_size=lambda: 1200))

  async def wait(tasks, **kwargs):
    task, = tasks
    deadline = clock[0] + kwargs["timeout"]
    if finishes_at is not None and deadline >= 100.0 + finishes_at:
      clock[0] = 100.0 + finishes_at
      reader.feed_data(packet[split:])
      released.set()
      await task
      return {task}, set()
    clock[0] = deadline
    # The independent RTCP sequence advances while the same TCP packet is pending.
    server.bitrate.report_samples += 2
    server.bitrate.report_at = deadline - 0.01
    if operation == "feedback":
      server.last_state_drained_at = deadline - 0.02
    return set(), tasks

  monkeypatch.setattr(network.asyncio, "wait", wait)
  action = server._read_feedback(reader) if operation == "feedback" else network.drain_state(writer, peer_progress=server._state_peer_progress)
  if finishes_at is None:
    with pytest.raises(TimeoutError, match=f"stalled for {expected_end:g} seconds"):
      await action
  elif operation == "feedback":
    assert await action == (wire.KIND.feedback, 19, {"state_stale": False})
  else:
    assert await action == finishes_at
  assert clock[0] == 100.0 + expected_end
  if operation == "write":
    writer.drain.assert_called_once()
  display_readiness.assert_not_called()


@pytest.mark.parametrize("pressure", ["tcp_only", "video_send", "receiver", "expired_receiver"])
@asyncio_test
async def test_network_budget_runs_while_state_drain_is_pending_and_survives_reconnect(monkeypatch, pressure):
  monkeypatch.setattr(network, "BITRATE", replace(network.BITRATE, sample_interval_s=0.005))
  clock = Mock(side_effect=(10 + index / 2 for index in range(100)))
  monkeypatch.setattr(network, "time", stub(monotonic=clock))
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  values, writes = {}, []
  adapted = asyncio.Event()

  def put(key, value, *, block):
    assert not block
    values[key] = value
    writes.append(value)
    adapted.set()

  settings = config()
  settings.params = stub(get=values.get, put=put)
  server = network.H264NetworkServer(settings, models())
  server.state_drain_started = 10.0
  writer = stub(transport=stub(get_write_buffer_size=lambda: 1600))
  stream = Stream()
  if pressure == "video_send":
    stream.get_send_pressure_age = Mock(return_value=0.35)
  elif pressure in ("receiver", "expired_receiver"):
    server.receiver_stall_at = 10.0 if pressure == "receiver" else 9.5
  monitor = asyncio.create_task(server._network_budget(writer, stream))
  try:
    await asyncio.wait_for(adapted.wait(), 1)
  finally:
    monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
      await monitor
  assert writes == [3_750_000]
  assert clock.call_count == (2 if pressure in ("video_send", "receiver") else 3)
  assert server.bitrate.current == 3_750_000 and server.bitrate.last_report is None
  # Closing the server (not each failed ICE session) restores the encoder.
  await server.close()
  assert writes == [3_750_000, 5_000_000]


@pytest.mark.parametrize("condition", ["overlap", "above_floor", "tcp_only", "receiver_only", "short_drain",
                                       "expired_feedback", "unqueued", "guard", "screen_off"])
@asyncio_test
async def test_receiver_and_tcp_pressure_can_lower_video_bitrate_without_slowing_the_scene(monkeypatch, condition):
  clock = [10.0]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0]))
  monkeypatch.setattr(network, "BITRATE", replace(network.BITRATE, sample_interval_s=0.005))
  log = Mock()
  monkeypatch.setattr(network, "flog", log)
  bitrate = 3_000_000 if condition == "above_floor" else network.BITRATE.minimum_bps
  settings = config()
  settings.params = stub(get=Mock(return_value=bitrate), put=Mock())
  server = network.H264NetworkServer(settings, models())
  server.degraded = condition == "guard"
  server.screen_off = condition == "screen_off"
  server.receiver_stall_at = None if condition == "tcp_only" else 9.0 if condition == "expired_feedback" else 10.0
  server.state_drain_started = None if condition == "receiver_only" else 9.9 if condition == "short_drain" else 9.75
  queued = 0 if condition == "unqueued" else 1600
  sampled = asyncio.Event()

  def buffer_size():
    sampled.set()
    return queued

  writer = stub(transport=stub(get_write_buffer_size=buffer_size))
  monitor = asyncio.create_task(server._network_budget(writer, Stream()))
  try:
    await asyncio.wait_for(sampled.wait(), 1)
    assert server._state_hz() == (5 if condition in ("guard", "screen_off") else 20)
    log.assert_not_called()
    if condition != "overlap":
      return
    assert server.bitrate.current == network.BITRATE.minimum_bps

    # A second stall without TCP backpressure leaves the video rate alone.
    sampled.clear()
    clock[0] = 12.0
    server.receiver_stall_at = 12.0
    server.state_drain_started = None
    await asyncio.wait_for(sampled.wait(), 1)
    assert server.bitrate.current == network.BITRATE.minimum_bps
    assert server._state_hz() == 20

    # Repeated overlap cuts the encoder below its normal floor.
    sampled.clear()
    clock[0] = 13.0
    server.receiver_stall_at = 13.0
    server.state_drain_started = 12.75
    await asyncio.wait_for(sampled.wait(), 1)
    assert server.bitrate.current < network.BITRATE.minimum_bps
    assert server._state_hz() == 20
    log.assert_not_called()
  finally:
    monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
      await monitor


@pytest.mark.parametrize("case", ["quiet_loss", "severe_loss", "no_loss", "single_stall", "above_floor", "loss_only", "guard", "screen_off"])
@asyncio_test
async def test_decode_stalls_and_loss_do_not_reduce_the_scene_rate_at_the_video_floor(monkeypatch, case):
  clock = [10.0]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0]))
  monkeypatch.setattr(network, "BITRATE", replace(network.BITRATE, sample_interval_s=0.005))
  log = Mock()
  monkeypatch.setattr(network, "flog", log)
  settings = config()
  bitrate = 3_000_000 if case in ("above_floor", "loss_only") else network.BITRATE.minimum_bps
  settings.params = stub(get=lambda _key: bitrate, put=Mock())
  server = network.H264NetworkServer(settings, models())
  server.degraded, server.screen_off = case == "guard", case == "screen_off"
  # Set up the first receiver report before either of the separately
  # confirmed camera stalls. There is no outstanding scene write.
  report = mutable_stub(ssrc=1, highest_seq_no=100, fraction_lost=0, packets_lost=11)
  sampled = asyncio.Event()

  def get_reports():
    sampled.set()
    return {"road": report}

  writer = stub(transport=stub(get_write_buffer_size=lambda: 0))
  protect = Mock()
  monitor = asyncio.create_task(server._network_budget(writer, stub(get_receiver_report_stats=get_reports, protect_keyframes_until=protect)))
  try:
    await asyncio.wait_for(sampled.wait(), 1)
    sampled.clear()
    if case != "loss_only":
      server.bitrate.note_decode_stall(10.2)
    if case not in ("single_stall", "loss_only"):
      server.bitrate.note_decode_stall(10.9)
    clock[0] = 11
    report.highest_seq_no = 200
    report.packets_lost += int(case != "no_loss")
    report.fraction_lost = 64 if case in ("severe_loss", "loss_only") else 0
    await asyncio.wait_for(sampled.wait(), 1)
    assert protect.call_args_list == ([call(11 + network.BITRATE.shared_gap_window_s)] if case == "above_floor" else [])
    if case in ("above_floor", "loss_only"):
      assert server.bitrate.current == 2_250_000
    if case in ("quiet_loss", "severe_loss"):
      settings.params.put.assert_not_called()
    assert server._state_hz() == (5 if case in ("guard", "screen_off") else 20)
    log.assert_not_called()
  finally:
    monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
      await monitor


@pytest.mark.parametrize("ceiling,current", [(5_000_000, 5_000_000), (5_000_000, 600_000), (1_000_000, 1_000_000)])
def test_scene_rate_is_independent_of_the_encoder_and_recovers_immediately_after_idle(ceiling, current):
  server = network.H264NetworkServer(config(), models())
  server.bitrate.ceiling = ceiling
  server.bitrate.current = current
  assert server._state_hz() == 20
  for flag in ("degraded", "screen_off"):
    setattr(server, flag, True)
    assert server._state_hz() == 5
    setattr(server, flag, False)
    assert server._state_hz() == 20


@pytest.mark.parametrize("feedback_first", [False, True])
@asyncio_test
async def test_short_receiver_tcp_overlap_adapts_before_the_regular_poll(monkeypatch, feedback_first):
  monkeypatch.setattr(network, "BITRATE", replace(network.BITRATE, sample_interval_s=60))
  tcp_blocked, release_drain, adapted = asyncio.Event(), asyncio.Event(), asyncio.Event()
  values, logs = {}, []

  def log(line):
    logs.append(line)
    if "STATE_BACKPRESSURE" in line:
      tcp_blocked.set()

  def put(key, value, *, block):
    assert not block
    values[key] = value
    adapted.set()

  monkeypatch.setattr(network, "flog", log)
  settings = config()
  settings.params = stub(get=values.get, put=put)
  server = network.H264NetworkServer(settings, models())
  stream, track = factory()
  stream.get_receiver_report_stats = Mock(return_value={})
  writer = stub(write=Mock(), drain=release_drain.wait,
                transport=stub(get_write_buffer_size=lambda: 1600))

  async def feedback():
    report = {"keyframe_request": True, "recovery_reason": "video_stale", "video_age_ms": 700}
    monkeypatch.setattr(network, "read_control", AsyncMock(side_effect=[(wire.KIND.feedback, 0, report), EOFError()]))
    with pytest.raises(EOFError):
      await server._feedback(None, track)

  if feedback_first:
    await feedback()
  monitor = asyncio.create_task(server._network_budget(writer, stream))
  states = asyncio.create_task(server._states(writer, track, stream))
  try:
    await asyncio.wait_for(tcp_blocked.wait(), 1)
    if not feedback_first:
      assert not adapted.is_set()
      await feedback()
    await asyncio.wait_for(adapted.wait(), 1)
    assert server.bitrate.current == 3_750_000
    assert server.bitrate.recovery_blocked == "receiver_tcp_backpressure"
    stream.get_receiver_report_stats.assert_not_called()
  finally:
    states.cancel()
    monitor.cancel()
    await asyncio.gather(states, monitor, return_exceptions=True)


@asyncio_test
async def test_optional_network_budget_failure_cannot_end_a_healthy_video_session(monkeypatch):
  monkeypatch.setattr(network, "BITRATE", replace(network.BITRATE, sample_interval_s=0.005))
  server = network.H264NetworkServer(config(), models())
  server.bitrate = stub(disabled=False, reset_connection=Mock(), sample=Mock())
  failed = asyncio.Event()

  def unavailable():
    failed.set()
    raise RuntimeError("report unavailable")

  monitor = asyncio.create_task(server._network_budget(None, stub(get_receiver_report_stats=unavailable)))
  try:
    await asyncio.wait_for(failed.wait(), 1)
    await asyncio.sleep(0)
    assert not monitor.done()
    server.bitrate.sample.assert_not_called()
  finally:
    monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
      await monitor
  assert server.bitrate.reset_connection.call_count == 2


@asyncio_test
@pytest.mark.parametrize("connected", [True, False])
async def test_startup_rate_precedes_first_sender_turn_only_after_success(monkeypatch, connected):
  stream, track = factory()
  cfg = config()
  cfg.params = Mock()
  cfg.params.get.return_value = 5_000_000
  server = network.H264NetworkServer(cfg, models(), lambda _sdp: (stream, track))
  messages, first_frame = [], []
  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  monkeypatch.setattr(network, "read_control", AsyncMock(return_value=(wire.KIND.offer, 0, {"type": "offer", "sdp": "v=0\r\noffer"})))

  async def connect():
    cfg.params.put.assert_not_called()
    if not connected:
      raise ValueError("ICE failed")
    asyncio.get_running_loop().call_soon(lambda: first_frame.append(cfg.params.put.call_args))

  stream.wait_for_connection = connect
  stream.disconnected.set()
  writer = stub(write=Mock(), drain=AsyncMock(), close=Mock(), transport=Mock(), wait_closed=AsyncMock(),
                get_extra_info=lambda key: ("127.0.0.1", 1) if key == "peername" else None)
  await server._client(None, writer)
  if connected:
    assert first_frame == [call("LivestreamEncoderBitrate", 1_500_000, block=False)]
    assert any("bitrate_start_target_bps=1500000 | bitrate_ceiling_bps=5000000" in msg for msg in messages)
  else:
    cfg.params.put.assert_not_called()
    assert not first_frame


@asyncio_test
async def test_failed_connection_aborts_a_transport_that_cannot_finish_closing(monkeypatch):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  monkeypatch.setattr(network, "read_control", AsyncMock(return_value=(wire.KIND.offer, 0, {"type": "offer", "sdp": "v=0\r\noffer"})))
  stream, track = factory()
  server = network.H264NetworkServer(config(), models(), lambda _sdp: (stream, track))

  async def stalled():
    await asyncio.Event().wait()

  monkeypatch.setattr(server, "_states", AsyncMock(side_effect=ConnectionError("control socket failed")))
  monkeypatch.setattr(server, "_feedback", lambda *_args: stalled())
  transport = Mock()
  writer = stub(write=Mock(), drain=AsyncMock(), close=Mock(), transport=transport, wait_closed=stalled,
                get_extra_info=lambda key: ("127.0.0.1", 1) if key == "peername" else None)
  await asyncio.wait_for(server._client(None, writer), 2)
  transport.abort.assert_called_once()
  assert stream.stopped and track.stop.called and server.active is None and not server.clients


@asyncio_test
async def test_second_peer_cannot_replace_active_cluster_and_shutdown_cancels_negotiation(monkeypatch):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  server = network.H264NetworkServer(config(), models())
  await server.start()
  address = server.server.sockets[0].getsockname()
  r1, w1 = await asyncio.open_connection(*address)
  r2 = w2 = None
  try:
    assert (await network.read_control(r1))[0] == wire.KIND.hello
    owner = server.active
    r2, w2 = await asyncio.open_connection(*address)
    kind, _, error = await network.read_control(r2)
    assert kind == wire.KIND.error and error["error"] == "h264_cluster_busy"
    assert server.active is owner
    await server.close()
    assert await r1.read() == b"" and not server.clients
  finally:
    w1.close()
    await w1.wait_closed()
    if w2 is not None:
      w2.close()
      await w2.wait_closed()
    await server.close()


@asyncio_test
async def test_missing_webrtc_is_explicit(monkeypatch):
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)

  def unavailable(_offer):
    raise ImportError("optional WebRTC backend unavailable")

  server = network.H264NetworkServer(config(), models(), unavailable)
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    assert (await network.read_control(reader))[0] == wire.KIND.hello
    await network.write_control(writer, wire.KIND.offer, {"type": "offer", "sdp": "v=0\r\noffer"})
    kind, _, error = await network.read_control(reader)
    assert kind == wire.KIND.error and error["error"] == "ImportError"
    assert await reader.read() == b""
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()


@asyncio_test
async def test_receiver_dependency_error_is_preserved_in_c4_log(monkeypatch):
  messages = []
  monkeypatch.setattr(network, "flog", messages.append)
  monkeypatch.setattr(network, "write_network_status", lambda _ip: None)
  server = network.H264NetworkServer(config(), models())
  await server.start()
  reader, writer = await asyncio.open_connection(*server.server.sockets[0].getsockname())
  try:
    assert (await network.read_control(reader))[0] == wire.KIND.hello
    await network.write_control(writer, wire.KIND.error, {"error": "ImportError", "detail": "aiortc unavailable; run pi_update.sh"})
    kind, _, error = await network.read_control(reader)
    assert kind == wire.KIND.error and "aiortc unavailable" in error["detail"]
    assert any("Pi H.264 unavailable: ImportError" in message and "pi_update.sh" in message for message in messages)
  finally:
    writer.close()
    await writer.wait_closed()
    await server.close()


@pytest.fixture
def camera_backend(monkeypatch):
  socket_options, requests = [], []
  packets = []

  class Packet(bytes):
    pts = 0

  class BaseTrack:
    camera_to_sock_mapping = {"road": "livestreamNarrowRoadEncodeData"}

    def __init__(self, camera_type):
      self._sock = self._make_sock(camera_type)
      self.params = stub(put=Mock())
      self._seen_keyframe = False

    async def recv(self):
      msg = packets.pop(0)
      if not self._seen_keyframe and msg.frame.idx.flags & 8:
        self._seen_keyframe = True
        self.params.put("LivestreamRequestKeyframe", False, block=False)
      return Packet(self._build_frame_data(msg))

    def request_keyframe(self):
      self._seen_keyframe = False
      requests.append(threading.get_ident())

    def stop(self):
      pass

  class Stream:
    def __init__(self, _offer, track):
      self.track = track

  monkeypatch.setitem(sys.modules, "openpilot.selfdrive.addon.cluster.hdmi_display.network_h264_stream",
                      stub(ClusterH264Stream=Stream))
  monkeypatch.setitem(sys.modules, "openpilot.system.webrtc.device.video", stub(LiveStreamVideoStreamTrack=BaseTrack))
  monkeypatch.setitem(sys.modules, "openpilot.cereal", stub(messaging=stub(
    sub_sock=lambda *args, **kwargs: socket_options.append(kwargs),
  )))

  def packet(index, key=False, header=b"", old=False, eof_ns=None):
    if eof_ns is None:
      eof_ns = time.monotonic_ns() - (1_000_000_000 if old else 0)
    data = stub(idx=mutable_stub(frameId=index, encodeId=index, flags=8 if key else 0,
                                 timestampEof=eof_ns),
                header=header, data=b"encoded")
    return mutable_stub(which=lambda: "frame", frame=data)

  return stub(packets=packets, packet=packet, requests=requests, socket_options=socket_options)


@asyncio_test
async def test_source_window_distinguishes_starvation_and_input_rejection(camera_backend, monkeypatch):
  clock = [10.0]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0]))
  monkeypatch.setattr(network, "camera_clock_ns", lambda: int(clock[0] * 1e9))
  _stream, track = network.create_camera_stream("v=0")

  def queue(index, timestamp_ns, *, key=False, header=b""):
    packet = camera_backend.packet(index, key=key, header=header)
    packet.frame.idx.timestampEof = timestamp_ns
    camera_backend.packets.append(packet)

  def window():
    return dict(field.split("=") for field in track.take_source_status_fields(clock[0]).split(" | ") if field)

  assert window()["source_input_age_ms"] == "n/a"
  queue(10, 10_000_000_000, key=True, header=b"sps-pps")
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  assert window() == {"source_input_frames": "1", "source_seq_gaps": "0", "source_stale_frames": "0",
                      "source_idr_wait_frames": "0", "source_input_gap_max_ms": "n/a", "source_capture_gap_max_ms": "n/a",
                      "source_input_age_ms": "0.0", "source_publish_gap_max_ms": "n/a",
                      "source_publish_to_track_max_ms": "n/a", "source_capture_to_publish_max_ms": "n/a"}

  clock[0] = 14.0
  report = window()
  assert report["source_input_frames"] == "0" and report["source_input_age_ms"] == "4000.0"
  assert report["source_input_gap_max_ms"] == "n/a" and report["source_capture_gap_max_ms"] == "n/a"
  # A missing sequence and stale payload can describe the same input. A
  # later fresh P frame still has to wait for the next usable keyframe.
  queue(12, 13_000_000_000)
  queue(13, 13_950_000_000)
  queue(14, 14_000_000_000, key=True)
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  assert track.video_frames == 2 and track.resyncs == 1
  assert window() == {"source_input_frames": "3", "source_seq_gaps": "1", "source_stale_frames": "1",
                      "source_idr_wait_frames": "1", "source_input_gap_max_ms": "4000.0",
                      "source_capture_gap_max_ms": "3000.0", "source_input_age_ms": "0.0",
                      "source_publish_gap_max_ms": "n/a", "source_publish_to_track_max_ms": "n/a", "source_capture_to_publish_max_ms": "n/a"}
  assert window()["source_stale_frames"] == "0"


@pytest.mark.parametrize("index,published_ns,publish_gap_ms,encode_ms,delivery_ms", [
  (2, 10_030_000_000, "50.0", "20.0", "70.0"),
  (2, 10_080_000_000, "100.0", "70.0", "20.0"),
  (3, 10_080_000_000, "n/a", "70.0", "20.0"),  # Skipped encoded frame makes publication cadence unknown
])
@asyncio_test
async def test_source_timing_distinguishes_encoder_and_track_delivery(camera_backend, monkeypatch,
                                                                     index, published_ns, publish_gap_ms, encode_ms, delivery_ms):
  clock = [10_000_000_000]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0] / 1e9))
  monkeypatch.setattr(network, "camera_clock_ns", lambda: clock[0])
  _stream, track = network.create_camera_stream("v=0")

  def packet(index, eof_ns, publish_ns, *, key=False):
    msg = camera_backend.packet(index, key=key, header=b"sps-pps" if key else b"")
    msg.frame.idx.timestampEof = eof_ns
    msg.logMonoTime = publish_ns
    return msg

  camera_backend.packets.append(packet(1, 9_960_000_000, 9_980_000_000, key=True))
  await track.recv()
  assert "source_publish_to_track_max_ms=20.0" in track.take_source_status_fields(10.0)

  clock[0] = 10_100_000_000
  camera_backend.packets.append(packet(index, 10_010_000_000, published_ns, key=True))
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  report = track.take_source_status_fields(10.1)
  assert "source_input_gap_max_ms=100.0" in report and "source_capture_gap_max_ms=50.0" in report
  assert f"source_publish_gap_max_ms={publish_gap_ms}" in report
  assert f"source_capture_to_publish_max_ms={encode_ms}" in report
  assert f"source_publish_to_track_max_ms={delivery_ms}" in report


@pytest.mark.parametrize("eof_ns,published_ns", [
  (0, 10_030_000_000),              # No camera clock
  (10_010_000_000, None),           # No encoder stamp
  (10_010_000_000, True),           # Not an integer timestamp
  (10_010_000_000, 10_000_000_000),  # Published before capture
  (10_010_000_000, 10_400_000_000),  # Clock is ahead of reception
  (9_950_000_000, 10_030_000_000),   # Capture clock regression
  (9_965_000_000, 9_970_000_000),    # Publisher clock regression
])
@asyncio_test
async def test_invalid_source_stamps_cannot_create_false_gaps_or_delays(camera_backend, monkeypatch, eof_ns, published_ns):
  clock = [10_000_000_000]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0] / 1e9))
  monkeypatch.setattr(network, "camera_clock_ns", lambda: clock[0])
  _stream, track = network.create_camera_stream("v=0")
  for index, capture, publish in ((1, 9_960_000_000, 9_980_000_000), (2, eof_ns, published_ns), (3, 10_050_000_000, 10_080_000_000)):
    msg = camera_backend.packet(index, key=index == 1, header=b"sps-pps" if index == 1 else b"")
    msg.frame.idx.timestampEof = capture
    msg.logMonoTime = publish
    camera_backend.packets.append(msg)
    await track.recv()
    report = track.take_source_status_fields(clock[0] / 1e9)
    assert "source_publish_gap_max_ms=n/a" in report
    assert ("source_capture_to_publish_max_ms=n/a" in report) == (index == 2)
    assert ("source_publish_to_track_max_ms=n/a" in report) == (index == 2)
    clock[0] = 10_100_000_000


@asyncio_test
async def test_native_camera_waits_for_idr_and_resynchronizes_after_encoded_reference_gap(camera_backend, monkeypatch):
  clock = [10.0]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0], monotonic_ns=time.monotonic_ns))
  packets, packet = camera_backend.packets, camera_backend.packet
  _stream, track = network.create_camera_stream("v=0")
  packets.extend([packet(10), packet(11, key=True, header=b"sps-pps")])
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  assert track.video_frame_id == 11 and track.video_frames == 1
  assert camera_backend.socket_options == [{"conflate": False}] and camera_backend.requests
  clock[0] += 1
  packets.extend([packet(13), packet(14, key=True)])
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  assert track.resyncs == 1 and track.video_frame_id == 14
  clock[0] += 1
  packets.extend([packet(15, old=True), packet(16, key=True)])
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  assert track.resyncs == 2 and track.video_frames == 3
  assert track._keyframe_requested_ns is None
  track.params.put.assert_called_with("LivestreamRequestKeyframe", False, block=False)
  clock[0] += 1
  track.request_recovery()
  packets.extend([packet(17), packet(18, key=True)])
  # Requesting an IDR after a receiver decode error must not discard the
  # healthy C4 source's P frames and manufacture an additional freeze.
  assert bytes(await track.recv()) == b"encoded"
  assert track.video_frame_id == 17 and track.resyncs == 3
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  assert track.video_frame_id == 18 and track.resyncs == 3
  clock[0] += 1
  clear_count = track.params.put.call_count
  track.request_keyframe()  # Receiver PLI while the reference chain is healthy.
  packets.append(packet(19, key=True))
  await track.recv()
  assert track._keyframe_requested_ns is None
  assert track.params.put.call_count == clear_count + 1
  clock[0] += 1
  track.request_keyframe()
  track.stop()  # Disconnect before the requested IDR arrives.
  assert track._keyframe_requested_ns is None
  assert track.params.put.call_count == clear_count + 2
  track.params.put.assert_called_with("LivestreamRequestKeyframe", False, block=False)
  track.stop()
  assert track.params.put.call_count == clear_count + 2


@asyncio_test
async def test_native_pli_burst_and_loop_feedback_use_one_owner_thread_and_one_pending_write(camera_backend):
  owner = threading.get_ident()
  _stream, track = network.create_camera_stream("v=0")

  def native_pli_burst():
    for _ in range(100):
      track.request_keyframe()

  callbacks = [threading.Thread(target=native_pli_burst) for _ in range(4)]
  for callback in callbacks:
    callback.start()
  for callback in callbacks:
    callback.join(timeout=2)
    assert not callback.is_alive()
  assert not camera_backend.requests  # Native callbacks never enter Params.
  track.request_recovery()  # TCP feedback can arrive before the queued PLI.
  await asyncio.sleep(0)
  assert camera_backend.requests == [owner]
  assert track._keyframe_requested_ns is not None
  camera_backend.packets.append(camera_backend.packet(1, key=True, header=b"sps-pps"))
  await track.recv()
  assert track._keyframe_requested_ns is None
  track.params.put.assert_called_once_with("LivestreamRequestKeyframe", False, block=False)
  track.stop()


@asyncio_test
async def test_queued_or_late_native_pli_cannot_write_params_after_camera_stop(camera_backend):
  _stream, track = network.create_camera_stream("v=0")
  callback = threading.Thread(target=track.request_keyframe)
  callback.start()
  callback.join(timeout=2)
  assert not callback.is_alive()
  track.stop()
  await asyncio.sleep(0)
  track.request_keyframe()
  late_callback = threading.Thread(target=track.request_keyframe)
  late_callback.start()
  late_callback.join(timeout=2)
  assert not late_callback.is_alive()
  await asyncio.sleep(0)
  assert not camera_backend.requests
  track.params.put.assert_not_called()


@asyncio_test
async def test_recovery_feedback_cannot_postpone_an_unfulfilled_keyframe_retry(camera_backend, monkeypatch):
  clock = [10.0]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0]))
  monkeypatch.setattr(network, "camera_clock_ns", lambda: int(clock[0] * 1e9))
  _stream, track = network.create_camera_stream("v=0")
  for now in (10.0, 10.5, 11.0):
    clock[0] = now
    track.request_recovery()
  assert len(camera_backend.requests) == 2
  track.stop()


@asyncio_test
async def test_recovery_after_idr_ack_is_deferred_without_gating_healthy_video_or_losing_request(camera_backend, monkeypatch):
  clock = [0.0]
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0]))
  monkeypatch.setattr(network, "camera_clock_ns", lambda: 10_000_000_000 + int(clock[0] * 1e9))
  _stream, track = network.create_camera_stream("v=0")
  track.request_keyframe()
  camera_backend.packets.append(camera_backend.packet(1, key=True, header=b"sps-pps", eof_ns=network.camera_clock_ns()))
  clock[0] = 0.1
  await track.recv()
  assert track._keyframe_requested_ns is None
  for now in (0.2, 0.3, 0.4):
    clock[0] = now
    track.request_recovery()
  assert len(camera_backend.requests) == 1
  assert track._deferred_keyframe_ns is not None
  camera_backend.packets.append(camera_backend.packet(2, eof_ns=network.camera_clock_ns()))
  assert bytes(await track.recv()) == b"encoded"
  track.note_video_submission(False)
  assert track.last_submitted_idr_at is None
  assert len(camera_backend.requests) == 1
  clock[0] = 1.0
  camera_backend.packets.append(camera_backend.packet(3, eof_ns=network.camera_clock_ns()))
  assert bytes(await track.recv()) == b"encoded"
  track.note_video_submission(False)
  assert len(camera_backend.requests) == 2
  assert track._keyframe_requested_ns is not None and track._deferred_keyframe_ns is not None
  assert track.keyframe_requests == 2 and track.keyframe_coalesced == 3 and track.keyframe_deferred == 1
  clock[0] = 1.1
  camera_backend.packets.append(camera_backend.packet(4, key=True, eof_ns=network.camera_clock_ns()))
  await track.recv()
  track.note_video_submission(True)
  assert track.last_submitted_idr_at == clock[0]
  assert track._keyframe_requested_ns is None and track._deferred_keyframe_ns is None
  assert track.keyframe_deferred_satisfied == 0
  # Stopping with only deferred intent must not issue a real request or leave
  # one scheduled for a late native callback to resurrect.
  track.request_recovery()
  assert track._deferred_keyframe_ns is not None
  writes = track.params.put.call_count
  track.stop()
  track.request_keyframe()
  assert track._deferred_keyframe_ns is None
  assert len(camera_backend.requests) == 2 and track.params.put.call_count == writes


@pytest.mark.parametrize("capture_offset_ns,requests", [
  (-1, 2), (0, 2), (1, 1), (None, 2), (100_000_001, 2),
])
@asyncio_test
async def test_periodic_idr_must_be_captured_after_latest_deferred_request(camera_backend, monkeypatch, capture_offset_ns, requests):
  clock = [0]
  boot_offset_ns = 10_000_000_000
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: clock[0] / 1e9))
  monkeypatch.setattr(network, "camera_clock_ns", lambda: boot_offset_ns + clock[0])
  _stream, track = network.create_camera_stream("v=0")
  track.request_keyframe()
  camera_backend.packets.append(camera_backend.packet(1, key=True, header=b"sps-pps", eof_ns=boot_offset_ns))
  await track.recv()
  clock[0] = 800_000_000
  track.request_recovery()
  clock[0] = 900_000_000
  track.request_recovery()
  captured = 0 if capture_offset_ns is None else boot_offset_ns + clock[0] + capture_offset_ns
  clock[0] = 1_000_000_000
  camera_backend.packets.append(camera_backend.packet(2, key=True, eof_ns=captured))
  assert bytes(await track.recv()) == b"sps-ppsencoded"
  assert track.keyframe_deferred_satisfied == 0 and len(camera_backend.requests) == 1
  track.note_video_submission(True)
  assert len(camera_backend.requests) == requests
  assert (track._keyframe_requested_ns is not None) == (requests == 2)
  assert track.params.put.call_count == 1
  assert track.keyframe_deferred == 1
  assert track.keyframe_deferred_satisfied == (requests == 1)
  track.stop()


@pytest.mark.parametrize("retry_eof,still_pending", [(10_899_999_999, True), (0, False)])
@asyncio_test
async def test_rejected_idrs_cannot_postpone_retry_or_confirm_submission(camera_backend, monkeypatch, retry_eof, still_pending):
  now = [10_000_000_000]
  monkeypatch.setattr(network, "camera_clock_ns", lambda: now[0])
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now[0] / 1e9))
  _stream, track = network.create_camera_stream("v=0")
  track.request_keyframe()
  camera_backend.packets.append(camera_backend.packet(1, key=True, header=b"sps-pps", eof_ns=now[0]))
  await track.recv()
  track.note_video_submission(True)
  now[0] = 10_900_000_000
  track.request_recovery()

  for i, timestamp in enumerate((10_950_000_000, 11_000_000_000), start=2):
    now[0] = timestamp
    camera_backend.packets.append(camera_backend.packet(i, key=True, eof_ns=now[0]))
    await track.recv()
    track.note_video_submission(False)
    assert len(camera_backend.requests) == i - 1
  assert track.keyframe_deferred_satisfied == 0

  now[0] += 10_000_000
  camera_backend.packets.append(camera_backend.packet(4, key=True, eof_ns=retry_eof))
  await track.recv()
  track.note_video_submission(True)
  assert track._keyframe_requested_ns is None
  assert (track._deferred_keyframe_ns is not None) == still_pending
  assert track.keyframe_deferred_satisfied == 0
  now[0] += 10_000_000
  camera_backend.packets.append(camera_backend.packet(5, key=True, eof_ns=now[0]))
  await track.recv()
  track.note_video_submission(True)
  assert track._deferred_keyframe_ns is None
  assert track.keyframe_deferred_satisfied == int(still_pending)
  assert len(camera_backend.requests) == 2
  track.stop()


@pytest.mark.parametrize("buffered_eof", [10_050_000_000, 0])
@asyncio_test
async def test_buffered_idr_acknowledges_written_flag_but_retains_later_pli(camera_backend, monkeypatch, buffered_eof):
  now = [10_000_000_000]
  monkeypatch.setattr(network, "camera_clock_ns", lambda: now[0])
  monkeypatch.setattr(network, "time", stub(monotonic=lambda: now[0] / 1e9))
  _stream, track = network.create_camera_stream("v=0")
  track.request_keyframe()
  buffered = camera_backend.packet(1, key=True, header=b"sps-pps", eof_ns=buffered_eof)
  now[0] += 100_000_000
  track.request_recovery()
  camera_backend.packets.append(buffered)
  await track.recv()
  track.note_video_submission(True)
  assert track._keyframe_requested_ns is None and track._deferred_keyframe_ns == now[0]

  now[0] += 100_000_000
  camera_backend.packets.append(camera_backend.packet(2, key=True, eof_ns=now[0]))
  await track.recv()
  track.note_video_submission(True)
  assert track._deferred_keyframe_ns is None
  assert track.keyframe_deferred_satisfied == 1
  track.stop()
  assert len(camera_backend.requests) == 1
  track.params.put.assert_called_once_with("LivestreamRequestKeyframe", False, block=False)


@asyncio_test
async def test_initial_idr_and_later_requested_idr_each_acknowledge_once(camera_backend):
  _stream, track = network.create_camera_stream("v=0")
  camera_backend.packets.append(camera_backend.packet(1, key=True, header=b"sps-pps"))
  await track.recv()
  assert not camera_backend.requests  # An available IDR needs no new request.
  assert track.params.put.call_count == 1
  track.request_keyframe()
  camera_backend.packets.append(camera_backend.packet(2, key=True))
  await track.recv()
  assert track.params.put.call_count == 2
  assert track._keyframe_requested_ns is None
  track.stop()


@asyncio_test
async def test_real_webrtc_h264_reaches_pi_decoder_with_independent_scene_control(monkeypatch):
  rtc = pytest.importorskip("aiortc")
  av = pytest.importorskip("av")
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.control_socket import recv_exact
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_receiver import H264Receiver

  monkeypatch.setattr(network, "write_network_status", lambda _address: None)
  backends = []

  class Video(rtc.VideoStreamTrack):
    def __init__(self):
      super().__init__()
      self.video_frame_id = self.video_timestamp_eof = None
      self.video_frames = self.video_bytes = self.resyncs = 0
      self.last_video_at = None

    async def recv(self):
      await asyncio.sleep(0.05)
      pixels = np.zeros((96, 160, 3), dtype=np.uint8)
      pixels[:, :, 1] = 160
      frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
      frame.pts, frame.time_base = self.video_frames * 4500, Fraction(1, 90000)
      self.video_frames += 1
      self.video_frame_id, self.video_timestamp_eof = self.video_frames, time.monotonic_ns()
      self.last_video_at = time.monotonic()
      return frame

  class Backend:
    def __init__(self, offer):
      self.offer, self.track = offer, Video()
      self.peer = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
      self.connected, self.disconnected = asyncio.Event(), asyncio.Event()

      @self.peer.on("connectionstatechange")
      async def state_changed():
        if self.peer.connectionState == "connected":
          self.connected.set()
        if self.peer.connectionState in ("closed", "failed"):
          self.disconnected.set()

    async def start(self):
      await self.peer.setRemoteDescription(rtc.RTCSessionDescription(sdp=self.offer, type="offer"))
      self.peer.addTrack(self.track)
      for transceiver in self.peer.getTransceivers():
        codecs = [codec for codec in rtc.RTCRtpSender.getCapabilities("video").codecs if codec.mimeType.lower() == "video/h264"]
        transceiver.setCodecPreferences(codecs)
      await self.peer.setLocalDescription(await self.peer.createAnswer())
      return self.peer.localDescription

    async def wait_for_connection(self):
      await self.connected.wait()

    async def wait_for_disconnection(self):
      await self.disconnected.wait()

    async def stop(self):
      await self.peer.close()

  def build(offer):
    backend = Backend(offer)
    backends.append(backend)
    return backend, backend.track

  server = network.H264NetworkServer(config(), models(), build)
  await server.start()
  address = server.server.sockets[0].getsockname()

  def connect():
    sock = socket.create_connection(address, timeout=3)
    kind, _, size = wire.unpack_control_header(recv_exact(sock, 16))
    assert kind == wire.KIND.hello
    return sock, wire.decode_payload(recv_exact(sock, size))

  sock, hello = await asyncio.to_thread(connect)
  receiver = H264Receiver(sock, hello)
  receiver.start()
  try:
    deadline = time.monotonic() + 12
    while receiver.received_frames < 4 and time.monotonic() < deadline:
      if receiver.error is not None:
        raise receiver.error
      await asyncio.sleep(0.02)
    assert receiver.received_frames >= 4 and receiver.error is None
    rgb, state = receiver.take_updates(timeout=0)
    assert rgb[0].shape == (96, 160, 3) and rgb[0][:, :, 1].mean() > 140
    assert state is not None and state[0]["hud"]["v_ego"] == 12.5
    assert backends[0].peer.connectionState == "connected"
  finally:
    await asyncio.to_thread(receiver.close)
    sock.close()
    await server.close()
  assert not receiver.thread.is_alive() and not server.clients

from io import BytesIO
import socket
import struct
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navi_tbt_bridge as bridge
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import COMMAND, WIRE, encode_frame, read_frame


def test_ignored_bluetooth_images_are_drained_in_chunks_before_guidance(monkeypatch):
  monkeypatch.setattr(WIRE, "discard_chunk_size", 7)
  discarded = []

  class ShortReads(BytesIO):
    def read(self, size):
      assert size <= 7
      return super().read(min(size, 3))

  next_frame = (COMMAND.guidance, b"guide")
  image = encode_frame(COMMAND.tbt_image, bytes(100))
  stream = ShortReads(image + encode_frame(COMMAND.heartbeat, b"") + encode_frame(*next_frame))
  assert read_frame(stream, commands=bridge.RELAY.forwarded, on_discard=lambda *args: discarded.append(args)) == next_frame
  assert discarded == [(COMMAND.tbt_image, 100), (COMMAND.heartbeat, 0)]
  assert read_frame(stream, commands=bridge.RELAY.forwarded) is None
  with pytest.raises(EOFError, match="incomplete Navdy payload"):
    read_frame(ShortReads(image[:-1]), commands=bridge.RELAY.forwarded)
  with pytest.raises(ValueError, match="exceeds"):
    read_frame(ShortReads(WIRE.header.pack(COMMAND.tbt_image, WIRE.max_frame_size + 1)), commands=bridge.RELAY.forwarded)


def test_stalled_tcp_retains_latest_updates_in_order_between_route_changes(monkeypatch):
  monkeypatch.setattr(bridge.RELAY, "max_pending_frames", 5)
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  session.forwarding = True
  session.queue_frame(COMMAND.guidance, b"before route", 0)
  session.queue_frame(COMMAND.route, b"route", 1)
  for t in range(2, 40):
    session.queue_frame(COMMAND.guidance, bytes(t), t)
    session.queue_frame(COMMAND.progress, b"progress", t)
  session.queue_frame(COMMAND.guidance, b"latest", 40)
  assert list(session.pending) == [(COMMAND.guidance, b"before route", 0), (COMMAND.route, b"route", 1),
                                   (COMMAND.progress, b"progress", 39), (COMMAND.guidance, b"latest", 40)]
  assert session.pending_bytes == sum(len(payload) for _, payload, _ in session.pending)
  assert not session.reset_forwarding
  assert session.stats.coalesced == 75 and session.stats.queue_peak == 4
  session.queue_frame(COMMAND.active, b"\x00", 41)
  assert list(session.pending) == [(COMMAND.active, b"\x00", 41)]
  assert session.pending_bytes == 1


def test_bridge_reports_windowed_cpu_and_image_bytes_even_with_only_ignored_traffic(monkeypatch, caplog):
  clock = iter([0., 10., 30., 31.])
  cpu = iter([5., 5.3, 5.4])
  monkeypatch.setattr(bridge, "monotonic", lambda: next(clock))
  monkeypatch.setattr(bridge, "process_time", lambda: next(cpu))
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  with caplog.at_level("INFO", logger=bridge.LOG.name):
    session.record_discard(COMMAND.tbt_image, 100)
    session.record_discard(0xFE, 40)
    session.record_discard(COMMAND.tbt_image, 25)
    session.report_traffic(32., final=True)
  assert [msg for msg in caplog.messages if "[NAVDY BRIDGE PERF]" in msg] == [
    "[NAVDY BRIDGE PERF] window_s=30.00 relay_rx_bytes=0 ignored_rx_bytes=140 image_rx_bytes=100 coalesced=0 queue_peak=0 cpu_pct=1.00",
    "[NAVDY BRIDGE PERF] window_s=2.00 relay_rx_bytes=0 ignored_rx_bytes=25 image_rx_bytes=25 coalesced=0 queue_peak=0 cpu_pct=5.00",
  ]


def test_chunked_route_uses_the_same_wire_format_and_size_limit(monkeypatch):
  monkeypatch.setattr(bridge.RELAY, "send_chunk_bytes", 3)
  monkeypatch.setattr(WIRE, "max_frame_size", 8)
  conn = Mock()
  point = WIRE.route_point.pack(37., 127.)
  bridge.send_frame(conn, COMMAND.route, point)
  assert b"".join(args[0] for args, _ in conn.sendall.call_args_list) == struct.pack("!HIff", 0x14, 8, 37., 127.)
  conn.reset_mock()
  with pytest.raises(ValueError):
    bridge.send_frame(conn, COMMAND.route, point + point)
  conn.sendall.assert_not_called()


def test_bridge_keeps_phone_connected_until_cluster_discovers_or_changes_comma(tmp_path, monkeypatch):
  monkeypatch.setattr(bridge.RELAY, "heartbeat_s", 0.05)
  monkeypatch.setattr(bridge.RELAY, "retry_s", 0.01)
  peer_file = tmp_path / "c4-address"
  route = (COMMAND.route, WIRE.route_point.pack(37., 127.))
  heartbeat = (COMMAND.heartbeat, b"")
  bt_socket, phone = socket.socketpair()
  with socket.socket() as first, socket.socket() as second, phone:
    first.bind(("127.0.0.1", 0))
    port = first.getsockname()[1]
    second.bind(("127.0.0.2", port))
    for listener in (first, second):
      listener.listen()
      listener.settimeout(3.)
    session = bridge.NavdySession(bt_socket, lambda: bridge.endpoint_from_file(peer_file, port))
    session.worker.start()
    try:
      phone.sendall(encode_frame(*route))
      with session.changed:
        assert session.changed.wait_for(lambda: session.route == route[1], timeout=3.)
      peer_file.write_text(first.getsockname()[0] + "\n", encoding="ascii")
      for listener in (first, second):
        conn, _ = listener.accept()
        with conn, conn.makefile("rb") as stream:
          conn.settimeout(3.)
          assert read_frame(stream) == heartbeat
          assert read_frame(stream) == route
          if listener is first:
            # Keep the original TCP connection open so a reconnect requires address discovery.
            peer_file.write_text(second.getsockname()[0] + "\n", encoding="ascii")
            while (frame := read_frame(stream)) == heartbeat:
              pass
            assert frame is None
    finally:
      phone.shutdown(socket.SHUT_RDWR)
      session.stop()
      session.worker.join(timeout=3.)
      assert not session.worker.is_alive()


def test_bridge_reconnect_replays_route_but_waits_for_fresh_guidance(monkeypatch):
  monkeypatch.setattr(bridge.RELAY, "heartbeat_s", 0.05)
  monkeypatch.setattr(bridge.RELAY, "retry_s", 0.01)
  route = WIRE.route_point.pack(37., 127.) + WIRE.route_point.pack(37.1, 127.1)
  active = (COMMAND.active, b"\x01")
  inactive = (COMMAND.active, b"\x00")
  guidance = (COMMAND.guidance, b'{"rgData": {"stGuidePoint": {"nTBTTurnType": 13, "nTBTDist": 3}}}')
  heartbeat = (COMMAND.heartbeat, b"")

  def next_data(stream):
    while (frame := read_frame(stream)) == heartbeat:
      pass
    return frame

  bt_socket, phone = socket.socketpair()
  with socket.socket() as listener, phone:
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(3.)
    session = bridge.NavdySession(bt_socket, listener.getsockname())
    session.worker.start()
    try:
      conn, _ = listener.accept()
      with conn, conn.makefile("rb") as stream:
        conn.settimeout(3.)
        assert read_frame(stream) == heartbeat
        phone.sendall(encode_frame(*active) + encode_frame(COMMAND.route, route) + encode_frame(*guidance))
        assert next_data(stream) == active
        assert next_data(stream) == (COMMAND.route, route)
        assert next_data(stream) == guidance

      conn, _ = listener.accept()
      with conn, conn.makefile("rb") as stream:
        conn.settimeout(3.)
        assert read_frame(stream) == heartbeat
        assert next_data(stream) == active
        assert next_data(stream) == (COMMAND.route, route)
        assert read_frame(stream) == heartbeat
        phone.sendall(encode_frame(*guidance))
        assert next_data(stream) == guidance
        phone.sendall(encode_frame(*inactive))
        assert next_data(stream) == inactive

      conn, _ = listener.accept()
      with conn, conn.makefile("rb") as stream:
        conn.settimeout(3.)
        assert read_frame(stream) == heartbeat
        assert next_data(stream) == inactive
        assert read_frame(stream) == heartbeat
        phone.shutdown(socket.SHUT_RDWR)
        assert next_data(stream) is None
    finally:
      session.stop()
      session.worker.join(timeout=3.)
      assert not session.worker.is_alive()

import socket
import struct
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navi_tbt_bridge as bridge
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import COMMAND, WIRE, encode_frame, read_frame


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

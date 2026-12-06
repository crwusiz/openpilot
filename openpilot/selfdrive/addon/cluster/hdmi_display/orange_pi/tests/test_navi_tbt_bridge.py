import socket

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navi_tbt_bridge as bridge
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import (
  BRIDGE_HEARTBEAT, NAVDY_ACTIVE, NAVDY_GUIDANCE, NAVDY_ROUTE, ROUTE_POINT, encode_frame, read_frame,
)


def test_bridge_keeps_phone_connected_until_cluster_discovers_or_changes_comma(tmp_path, monkeypatch):
  monkeypatch.setattr(bridge, "HEARTBEAT_S", 0.05)
  monkeypatch.setattr(bridge, "RETRY_S", 0.01)
  peer_file = tmp_path / "c4-address"
  route = (NAVDY_ROUTE, ROUTE_POINT.pack(37., 127.))
  heartbeat = (BRIDGE_HEARTBEAT, b"")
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
  monkeypatch.setattr(bridge, "HEARTBEAT_S", 0.05)
  monkeypatch.setattr(bridge, "RETRY_S", 0.01)
  route = ROUTE_POINT.pack(37., 127.) + ROUTE_POINT.pack(37.1, 127.1)
  active = (NAVDY_ACTIVE, b"\x01")
  inactive = (NAVDY_ACTIVE, b"\x00")
  guidance = (NAVDY_GUIDANCE, b'{"rgData": {"stGuidePoint": {"nTBTTurnType": 13, "nTBTDist": 3}}}')
  heartbeat = (BRIDGE_HEARTBEAT, b"")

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
        phone.sendall(encode_frame(*active) + encode_frame(NAVDY_ROUTE, route) + encode_frame(*guidance))
        assert next_data(stream) == active
        assert next_data(stream) == (NAVDY_ROUTE, route)
        assert next_data(stream) == guidance

      conn, _ = listener.accept()
      with conn, conn.makefile("rb") as stream:
        conn.settimeout(3.)
        assert read_frame(stream) == heartbeat
        assert next_data(stream) == active
        assert next_data(stream) == (NAVDY_ROUTE, route)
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

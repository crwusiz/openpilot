import asyncio
import io
import json
import socket
import struct

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import COMMAND, WIRE, decode_guidance, decode_route, encode_frame, read_frame
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navi_tbt_bridge import NavdySession
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import cluster_guidance
from openpilot.selfdrive.addon.navi_tbt_controller import STATUS, NaviTbtController


def guidance_payload(*, turn_type=13, distance=3, remaining=400):
  return json.dumps({
    "rgData": {
      "eRgStatus": 1,
      "nGoPosDist": remaining,
      "stGuidePoint": {"nTBTTurnType": turn_type, "nTBTDist": distance},
      "stGuidePointNext": {"nTBTTurnType": 12, "nTBTDist": 150},
    },
    "tbtListInfos": None,
    "oilType": 0,
  }).encode()


class ShortReads(io.BytesIO):
  def read(self, size=-1):
    return super().read(min(size, 2))


def test_navdy_framing_handles_short_reads_and_rejects_invalid_frames():
  payload = guidance_payload()
  data = encode_frame(COMMAND.guidance, payload) + encode_frame(COMMAND.active, b"\x01")
  with ShortReads(data) as stream:
    assert read_frame(stream) == (COMMAND.guidance, payload)
    assert read_frame(stream) == (COMMAND.active, b"\x01")
    assert read_frame(stream) is None

  with pytest.raises(EOFError):
    read_frame(io.BytesIO(data[:9]))
  with pytest.raises(ValueError, match="10 MiB"):
    read_frame(io.BytesIO(WIRE.header.pack(COMMAND.route, WIRE.max_frame_size + 1)))


def test_guidance_requires_a_current_step_and_valid_route():
  entry = decode_guidance(guidance_payload(turn_type=1003, distance=0))
  assert entry is not None
  assert (entry.turn_type, entry.distance, entry.next_turn_type, entry.next_distance) == (1003, 0, 12, 150)
  assert entry.destination_distance == 400 and entry.remaining_seconds is None
  assert decode_guidance(guidance_payload(distance=-1)) is None
  assert decode_guidance(guidance_payload(remaining=0)) is None
  assert decode_guidance(guidance_payload(turn_type=None)) is None
  with pytest.raises(ValueError, match="guidance JSON"):
    decode_guidance(b"\xff")


@pytest.mark.parametrize("payload", [b"", b"\0" * 3, WIRE.route_point.pack(91, 127), WIRE.route_point.pack(37, float("nan"))])
def test_route_rejects_invalid_length_and_coordinates(payload):
  with pytest.raises(ValueError):
    decode_route(payload)


def test_route_before_navigation_guidance_times_out_and_inactive_clears_state():
  receiver = NaviTbtController()
  route = struct.pack("!ffff", 37.5, 127.0, 37.51, 127.01)
  receiver.receive(COMMAND.route, route, 1)
  assert receiver.route == route
  assert receiver.status(1)["routePoints"] == 2
  receiver.receive(COMMAND.active, b"\x01", 2)
  receiver.receive(COMMAND.guidance, guidance_payload(), 2)
  assert receiver.status(3) == {
    "connected": False, "active": True, "guidanceValid": True, "turnType": 13, "distance": 3, "routePoints": 2, "guidanceAge": 1.0,
    "naviType": -1, "nextTurnType": 12, "nextDistance": 150, "destinationDistance": 400, "arrivalTime": 0,
  }
  stale = receiver.status(2 + STATUS.guidance_timeout_s)
  assert not stale["guidanceValid"]
  assert stale["distance"] == -1
  assert stale["routePoints"] == 2
  receiver.receive(COMMAND.guidance, guidance_payload(distance=9), 8)
  receiver.receive(COMMAND.guidance, guidance_payload(turn_type=None), 9)
  assert not receiver.status(9)["guidanceValid"]
  receiver.receive(COMMAND.active, b"\x00", 10)
  assert receiver.status(10)["routePoints"] == 0
  assert receiver.status(10)["guidanceAge"] == -1.0
  assert decode_route(b"\0" * 4) == b""


def test_next_step_and_arrival_follow_the_latest_guidance_frame(monkeypatch):
  receiver = NaviTbtController()
  monkeypatch.setattr("openpilot.selfdrive.addon.navi_tbt_controller.time.time", lambda: 1_800_000_000)
  receiver.receive(COMMAND.active, b"\x01", 0)
  data = json.loads(guidance_payload(distance=750, remaining=96000))
  data["rgData"].update(nGoPosTime=4020, stGuidePointNext={"nTBTTurnType": 1004, "nTBTDist": 227})
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 1)
  status = receiver.status(3)
  assert (status["nextTurnType"], status["nextDistance"]) == (1004, 227)
  assert (status["arrivalTime"], status["destinationDistance"]) == (1_800_004_020, 96000)

  data["rgData"].update(nGoPosTime=0, stGuidePointNext={"nTBTTurnType": 12, "nTBTDist": -1})
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 4)
  status = receiver.status(4)
  assert status["guidanceValid"] and status["distance"] == 750
  assert (status["nextTurnType"], status["nextDistance"], status["arrivalTime"], status["destinationDistance"]) == (0, -1, 0, 96000)
  assert receiver.status(4 + STATUS.guidance_timeout_s)["destinationDistance"] == -1


@pytest.mark.parametrize(("source", "current", "following", "expected"), [
  (1, (118, 644), (123, 3893), (118, 1074, 3249)),
  (1, (123, 719), (13, 859), (1074, 1003, 140)),
  (1, (12, 1821), (13, 2352), (1002, 1003, 531)),
  (1, (12, 132), (201, 159), (1002, 1088, 27)),
  (1, (1064, 0), (124, 0), (1064, 1072, 0)),
  (1, (117, 500), (201, 499), (117, 0, -1)),
  (1, (117, 500), (0, -1), (117, 0, -1)),
  (0, (123, 719), (13, 859), (123, 13, 859)),
  (None, (123, 719), (201, 227), (123, 201, 227)),
])
def test_source_specific_display_preserves_wire_codes_and_distances(source, current, following, expected):
  receiver = NaviTbtController()
  data = json.loads(guidance_payload(turn_type=current[0], distance=current[1], remaining=5000))
  data["rgData"]["stGuidePointNext"] = {"nTBTTurnType": following[0], "nTBTDist": following[1]}
  if source is not None:
    data["rgData"]["naviType"] = source
  receiver.receive(COMMAND.active, b"\x01", 0)
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 1)
  status = receiver.status(1)
  assert (status["turnType"], status["distance"], status["nextTurnType"], status["nextDistance"]) == (*current, *following)
  assert status["naviType"] == (-1 if source is None else source)
  assert cluster_guidance(status["naviType"], *current, *following) == expected


def test_repeated_three_meter_guidance_is_distinguishable_from_silence(caplog):
  receiver = NaviTbtController()
  with caplog.at_level("INFO", logger="navi_tbt"):
    receiver.receive(COMMAND.active, b"\x01", 0)
    for now in range(12):
      receiver.receive(COMMAND.guidance, guidance_payload(distance=3), now)
      assert receiver.status(now)["distance"] == 3
    assert caplog.text.count("[TBT] type=13 distance_m=3") == 3
    assert receiver.status(11 + STATUS.guidance_timeout_s)["distance"] == -1
    assert "[TBT] guidance stale" in caplog.text
    receiver.receive(COMMAND.guidance, guidance_payload(distance=190), 120)
    assert receiver.status(120)["distance"] == 190


def test_relay_session_over_tcp(caplog, monkeypatch):
  async def exercise():
    receiver = NaviTbtController()
    guidance_received = asyncio.Event()
    session_closed = asyncio.Event()
    receive = receiver.receive

    def receive_frame(command, payload, now):
      receive(command, payload, now)
      if receiver.guidance is not None:
        guidance_received.set()

    async def handle_client(reader, writer):
      await receiver.handle_client(reader, writer)
      if receiver.seen_connection:
        session_closed.set()

    monkeypatch.setattr(receiver, "receive", receive_frame)
    async with await asyncio.start_server(handle_client, "127.0.0.1", 0) as server:
      port = server.sockets[0].getsockname()[1]
      reader, writer = await asyncio.open_connection("127.0.0.1", port)
      writer.write(encode_frame(COMMAND.active, b"\x01"))
      await writer.drain()
      assert await asyncio.wait_for(reader.read(), 1) == b""
      writer.close()
      await writer.wait_closed()
      assert not receiver.seen_connection

      route = WIRE.route_point.pack(37.5, 127.0) + WIRE.route_point.pack(37.51, 127.01)
      bridge_socket, phone_socket = socket.socketpair()
      session = NavdySession(bridge_socket, ("127.0.0.1", port))
      session.worker.start()
      try:
        with phone_socket:
          phone_socket.sendall(
            encode_frame(COMMAND.route, route)
            + encode_frame(COMMAND.active, b"\x01")
            + encode_frame(COMMAND.guidance, guidance_payload())
          )
          await asyncio.wait_for(guidance_received.wait(), 2)
          assert receiver.connected
          assert receiver.route == route
          assert receiver.guidance.distance == 3
        await asyncio.wait_for(session_closed.wait(), 2)
      finally:
        session.stop()
        await asyncio.to_thread(session.worker.join, 2)
      assert receiver.seen_connection
      assert receiver.route == b""
      assert receiver.guidance is None

  with caplog.at_level("INFO", logger="navi_tbt"):
    asyncio.run(exercise())
  assert "[NAVDY ROUTE] points=2" in caplog.text
  assert "[TBT] type=13 distance_m=3" in caplog.text
  assert "[NAVDY LINK] disconnected" in caplog.text

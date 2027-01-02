import asyncio
import io
import json
import socket
import struct
import time
from types import SimpleNamespace

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.addon import navi_tbt_controller
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import (
  COMMAND, LIVE, WIRE, decode_guidance, decode_route, encode_frame, encode_live, read_frame,
)
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navi_tbt_bridge import NavdySession
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import cluster_guidance, display_guidance
from openpilot.selfdrive.addon.navi_tbt_controller import STATUS, NaviTbtController, serve_controller


def test_route_options_record_changes_without_assuming_model_activation(caplog):
  caplog.set_level("INFO", logger="navi_tbt")
  flags = {"NavModelEnabled": False, "AutoTurnControl": True}
  params = stub(get_bool=flags.__getitem__)
  previous = navi_tbt_controller._log_options(params, False, None)
  assert navi_tbt_controller._log_options(params, False, previous) == previous
  previous = navi_tbt_controller._log_options(params, True, previous)
  del flags["NavModelEnabled"]
  assert navi_tbt_controller._log_options(params, True, previous) == previous
  flags.update(NavModelEnabled=True)
  navi_tbt_controller._log_options(params, True, previous)
  assert caplog.messages == [
    "[TBT OPTIONS] navigation=0 nav_model=0 atc=1",
    "[TBT OPTIONS] navigation=1 nav_model=0 atc=1",
    "[TBT OPTIONS] navigation=1 nav_model=1 atc=1",
  ]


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


def test_route_coordinates_do_not_override_the_phone_steps(caplog):
  receiver = NaviTbtController()
  receiver.receive(COMMAND.active, b"\x01", 1)
  # This route used to trigger a local stop about 600 m ahead.
  route = b"".join(WIRE.route_point.pack(36.49842 + 0.000216 * i, 127.16898 + 0.001 * i) for i in range(8, -25, -1))
  receiver.receive(COMMAND.route, route, 2)
  data = json.loads(guidance_payload(turn_type=117, distance=1800, remaining=2820))
  rg = data["rgData"]
  rg.update(naviType=1, nTBTListCount=2, nShowHighway=1, roadcate=0)
  rg["stGuidePointNext"].update(nTBTTurnType=73, nTBTDist=2029)
  with caplog.at_level("INFO", logger="navi_tbt"):
    receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 3)
    status = receiver.status(3)
    assert (status["turnType"], status["distance"], status["nextTurnType"], status["nextDistance"]) == (117, 1800, 73, 2029)
    assert status.get("clusterServiceAreaDistance", -1) == -1
    rg["stGuidePointNext"]["nTBTDist"] = 2035
    receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 3.5)
    assert "next_type=73 next_m=2035" in caplog.messages[-1]
  with pytest.raises(ValueError):
    receiver.receive(COMMAND.route, b"?", 4)
  assert receiver.status(4)["routePoints"] == 0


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
    "unprotectedLeft": False, "nextUnprotectedLeft": False, "remainingSeconds": -1,
    "naverGuideHint": 0, "nextNaverGuideHint": 0, "naverUnderpass": False, "nextNaverUnderpass": False,
    "sessionId": 0, "routeEpoch": 2, "guidanceSeq": 1, "guidanceMonoTime": 2_000_000_000,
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


def test_receipt_metadata_counts_only_active_guidance_and_detects_short_resets():
  receiver = NaviTbtController()
  payload = guidance_payload()
  receiver.receive(COMMAND.guidance, payload, 1)
  assert receiver.status(1)["guidanceSeq"] == 0
  receiver.receive(COMMAND.active, b"\x01", 2)
  receiver.receive(COMMAND.guidance, payload, 2.25)
  receiver.receive(COMMAND.active, b"\x01", 2.3)
  receiver.receive(COMMAND.heartbeat, b"", 2.4)
  for now in (2.5, 3):
    status = receiver.status(now)
    assert (status["routeEpoch"], status["guidanceSeq"], status["guidanceMonoTime"]) == (1, 1, 2_250_000_000)
  receiver.receive(COMMAND.guidance, payload, 3.1)
  assert receiver.status(3.2)["guidanceSeq"] == 2
  receiver.receive(COMMAND.active, b"\x00", 3.3)
  receiver.receive(COMMAND.active, b"\x01", 3.4)
  receiver.receive(COMMAND.guidance, payload, 3.5)
  status = receiver.status(3.6)
  assert (status["routeEpoch"], status["guidanceSeq"], status["guidanceMonoTime"]) == (3, 3, 3_500_000_000)


def test_route_bytes_change_invalidates_receipt_even_if_point_count_is_unchanged():
  receiver = NaviTbtController()
  first = WIRE.route_point.pack(37.5, 127.0)
  receiver.receive(COMMAND.active, b"\x01", 1)
  receiver.receive(COMMAND.route, first, 2)
  receiver.receive(COMMAND.guidance, guidance_payload(), 3)
  receiver.receive(COMMAND.route, first, 3.1)
  original = receiver.status(3.2)
  assert (original["routeEpoch"], original["guidanceMonoTime"]) == (2, 3_000_000_000)
  receiver.receive(COMMAND.route, WIRE.route_point.pack(37.6, 127.0), 3.3)
  changed = receiver.status(3.4)
  assert changed["guidanceValid"] and changed["routePoints"] == 1
  assert (changed["routeEpoch"], changed["guidanceSeq"], changed["guidanceMonoTime"]) == (3, 1, 0)
  receiver.receive(COMMAND.guidance, guidance_payload(), 4)
  assert receiver.status(4)["guidanceMonoTime"] == 4_000_000_000
  receiver.receive(COMMAND.route, b"\0" * 4, 4.1)
  assert receiver.status(4.2)["guidanceMonoTime"] == 0


def test_route_publisher_pairs_coordinates_with_current_guidance_and_invalidates_immediately():
  updates, routes = [], []
  receiver = NaviTbtController(updates.append, routes.append)
  receiver.connected, receiver.session_id = True, 13
  route = struct.pack("!ffff", 37.5, 127., 37.51, 127.01)
  receiver.receive(COMMAND.route, route, 1)
  assert routes[-1]["points"] == b""  # received before navigation started
  receiver.receive(COMMAND.active, b"\x01", 2)
  receiver.receive(COMMAND.guidance, guidance_payload(), 3)
  assert routes[-1] == {"sessionId": 13, "routeEpoch": updates[-1]["routeEpoch"], "points": route}
  assert "points" not in updates[-1]
  receiver.receive(COMMAND.route, route, 4)
  receiver.receive(COMMAND.guidance, guidance_payload(), 5)
  assert len(routes) == 2

  replacement = struct.pack("!ffff", 37.5, 127., 37.52, 127.02)
  receiver.receive(COMMAND.route, replacement, 5.1)
  assert updates[-1]["guidanceMonoTime"] == 0
  assert routes[-1] == {"sessionId": 13, "routeEpoch": updates[-1]["routeEpoch"], "points": replacement}
  receiver.receive(COMMAND.guidance, guidance_payload(), 5.2)
  assert updates[-1]["guidanceMonoTime"] and updates[-1]["routeEpoch"] == routes[-1]["routeEpoch"]
  with pytest.raises(ValueError):
    receiver.receive(COMMAND.route, b"bad", 5.3)
  assert updates[-1]["guidanceMonoTime"] == 0
  assert routes[-1] == {"sessionId": 13, "routeEpoch": updates[-1]["routeEpoch"], "points": b""}
  receiver.receive(COMMAND.route, route, 5.4)
  receiver.receive(COMMAND.active, b"\x00", 5.5)
  assert routes[-1]["points"] == b"" and routes[-1]["routeEpoch"] == updates[-1]["routeEpoch"]
  receiver.reset_session()
  receiver._publish(5.6)
  assert routes[-1] == {"sessionId": 0, "routeEpoch": 0, "points": b""}


@pytest.mark.parametrize("timeout", [False, True])
def test_provider_switch_requires_new_coordinates_even_after_timeout(timeout):
  routes = []
  receiver = NaviTbtController(publish_route=routes.append)
  receiver.connected, receiver.session_id = True, 13
  route = struct.pack("!ffff", 37.5, 127., 37.51, 127.01)
  receiver.receive(COMMAND.active, b"\x01", 1)
  receiver.receive(COMMAND.route, route, 2)
  data = json.loads(guidance_payload())
  data["rgData"]["naviType"] = 1
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 3)
  now = 3.1
  if timeout:
    now += STATUS.guidance_timeout_s
    receiver._publish(now)
  assert routes[-1]["points"] == route
  data["rgData"]["naviType"] = 0
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), now)
  assert routes[-1]["points"] == b""
  assert routes[-1]["routeEpoch"] == receiver.status(now)["routeEpoch"]
  receiver.receive(COMMAND.route, route, now + .1)
  data["rgData"]["naviType"] = 1
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), now + .2)
  assert routes[-1]["points"] == route
  assert receiver.status(now + .2)["guidanceMonoTime"]


def test_route_resends_are_bounded_unlogged_and_preserve_wire_bytes():
  from openpilot.cereal import log
  from openpilot.cereal.services import SERVICE_LIST

  routes = []
  receiver = NaviTbtController(publish_route=routes.append)
  receiver.connected, receiver.session_id = True, 2**64 - 1
  receiver.receive(COMMAND.active, b"\x01", 0)
  point = WIRE.route_point.pack(37.5, 127.)
  receiver.receive(COMMAND.route, point, 1)
  assert not routes[-1]["points"]
  route = point * STATUS.max_route_points
  receiver.receive(COMMAND.route, route, 2)
  receiver._publish(2 + STATUS.route_resend_s - 0.01)
  assert len(routes) == 3
  receiver._publish(2 + STATUS.route_resend_s)
  assert len(routes) == 4 and routes[-1] == routes[-2]

  msg = log.Event.new_message(valid=True)
  msg.init("naviTbtRoute")
  msg.naviTbtRoute = routes[-1]
  encoded = msg.to_bytes()
  service = SERVICE_LIST["naviTbtRoute"]
  assert not service.should_log and 3 * (len(encoded) + 8) <= service.queue_size  # msgq requires room for three messages
  with log.Event.from_bytes(encoded) as event:
    assert event.naviTbtRoute.sessionId == receiver.session_id
    assert event.naviTbtRoute.points == route
  receiver.receive(COMMAND.route, route + point, 13)
  assert routes[-1]["points"] == b""
  assert receiver.status(13)["routePoints"] == STATUS.max_route_points + 1


@pytest.mark.parametrize(("command", "payload"), [
  (COMMAND.active, b"broken"), (COMMAND.guidance, b"\xff"), (COMMAND.route, b""), (COMMAND.route, b"broken"),
])
def test_bad_frame_invalidates_receipt_without_clearing_the_cluster(command, payload):
  receiver = NaviTbtController()
  receiver.receive(COMMAND.active, b"\x01", 1)
  receiver.receive(COMMAND.guidance, guidance_payload(), 2)
  with pytest.raises(ValueError):
    receiver.receive(command, payload, 2.1)
  status = receiver.status(2.2)
  assert status["guidanceValid"] and status["distance"] == 3
  assert (status["routeEpoch"], status["guidanceSeq"], status["guidanceMonoTime"]) == (2, 1, 0)
  receiver.receive(COMMAND.guidance, guidance_payload(), 2.25)
  assert receiver.status(2.3)["guidanceMonoTime"] == 2_250_000_000


@pytest.mark.parametrize("publish_at_expiry", [False, True])
def test_timeout_and_source_change_survive_recovery_between_publications(publish_at_expiry):
  receiver = NaviTbtController()
  receiver.receive(COMMAND.active, b"\x01", 1)
  receiver.receive(COMMAND.guidance, guidance_payload(), 2)
  now = 2 + STATUS.guidance_timeout_s
  if publish_at_expiry:
    assert receiver.status(now)["guidanceMonoTime"] == 0
  receiver.receive(COMMAND.guidance, guidance_payload(), now)
  assert receiver.status(now)["routeEpoch"] == 2
  data = json.loads(guidance_payload())
  data["rgData"]["naviType"] = 1
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), now + 0.1)
  assert receiver.status(now + 0.1)["routeEpoch"] == 3
  receiver.receive(COMMAND.guidance, guidance_payload(remaining=0), now + 0.2)
  assert receiver.status(now + 0.2)["guidanceMonoTime"] == 0
  receiver.receive(COMMAND.guidance, guidance_payload(), now + 0.3)
  status = receiver.status(now + 0.4)
  assert (status["routeEpoch"], status["guidanceSeq"]) == (4, 4)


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
  assert status["remainingSeconds"] == 4020

  data["rgData"].update(nGoPosTime=0, stGuidePointNext={"nTBTTurnType": 12, "nTBTDist": -1})
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 4)
  status = receiver.status(4)
  assert status["guidanceValid"] and status["distance"] == 750
  assert (status["nextTurnType"], status["nextDistance"], status["arrivalTime"], status["destinationDistance"]) == (0, -1, 0, 96000)
  assert status["remainingSeconds"] == -1
  assert receiver.status(4 + STATUS.guidance_timeout_s)["destinationDistance"] == -1


@pytest.mark.parametrize(("source", "current", "following", "expected"), [
  (1, (120, 1665), (117, 14512), (1055, 117, 12847)),
  (1, (75, 406), (75, 4062), (1041, 1041, 3656)),
  (1, (75, 1354), (117, 4434), (1041, 117, 3080)),
  (1, (73, 900), (120, 1800), (1042, 1055, 900)),
  (1, (12, 158), (12, 1110), (1002, 1002, 952)),
  (1, (1008, 158), (12, 1110), (1008, 1002, 952)),
  (0, (75, 406), (73, 4062), (75, 73, 3656)),
  (None, (120, 1665), (75, 14512), (120, 75, 14512)),
  (1, (118, 644), (123, 3893), (118, 1074, 3249)),
  (1, (123, 719), (13, 859), (1074, 1003, 140)),
  (1, (12, 1821), (13, 2352), (1002, 1003, 531)),
  (1, (12, 132), (201, 159), (1002, 1088, 27)),
  (1, (1064, 0), (124, 0), (1064, 1072, 0)),
  (1, (117, 500), (201, 499), (117, 0, -1)),
  (1, (117, 500), (0, -1), (117, 0, -1)),
  (0, (123, 719), (13, 859), (123, 13, 140)),
  (0, (123, 1212), (13, 1378), (123, 13, 166)),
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


@pytest.mark.parametrize(("source", "text", "next_text", "icons"), [
  (1, "비보호 좌회전", "좌회전", (1008, 1002)),
  (1, "좌회전", "비보호좌회전", (1002, 1008)),
  (1, "비보호", "좌회전(비보호)", (1008, 1008)),
  (1, "비보호 좌회전 금지", None, (1002, 1002)),
  (1, ["비보호"], "비보호사거리", (1002, 1002)),
  (0, "비보호 좌회전", "비보호", (12, 12)),
])
def test_unprotected_instruction_is_scoped_to_one_step_and_expires(source, text, next_text, icons, caplog):
  receiver = NaviTbtController()
  receiver.receive(COMMAND.active, b"\x01", 0)
  data = json.loads(guidance_payload(turn_type=12, distance=158, remaining=2356))
  rg = data["rgData"]
  rg["naviType"] = source
  rg["stGuidePoint"].update(szTBTMainText=text, szCrossName="비보호 좌회전")
  rg["stGuidePointNext"].update(nTBTDist=1110, szTBTMainText=next_text)
  with caplog.at_level("INFO", logger="navi_tbt"):
    receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 1)
  status = receiver.status(1)
  assert (status["turnType"], status["nextTurnType"]) == (12, 12)
  assert "비보호" not in caplog.text
  assert cluster_guidance(source, 12, 158, 12, 1110, unprotected_left=status["unprotectedLeft"],
                           next_unprotected_left=status["nextUnprotectedLeft"]) == (*icons, 952)
  stale = receiver.status(1 + STATUS.guidance_timeout_s)
  assert not stale["unprotectedLeft"] and not stale["nextUnprotectedLeft"]
  rg["stGuidePoint"].pop("szTBTMainText")
  rg.pop("stGuidePointNext")
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 10)
  assert not receiver.status(10)["unprotectedLeft"] and not receiver.status(10)["nextUnprotectedLeft"]


def test_left_turn_log_distinguishes_missing_text_without_saving_labels(caplog):
  receiver = NaviTbtController()
  receiver.receive(COMMAND.active, b"\x01", 0)
  data = json.loads(guidance_payload(turn_type=12))
  data["rgData"]["naviType"] = 1
  data["rgData"]["stGuidePointNext"]["szTBTMainText"] = "비보호 좌회전"
  with caplog.at_level("INFO", logger="navi_tbt"):
    for text in ("  ", "임의의 지명", "비보호 좌회전"):
      data["rgData"]["stGuidePoint"]["szTBTMainText"] = text
      receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 1)
  assert [line.split("unprotected_left=", 1)[1] for line in caplog.messages] == [
    "None next_unprotected_left=True", "False next_unprotected_left=True", "True next_unprotected_left=True",
  ]
  assert "지명" not in caplog.text and "비보호" not in caplog.text


@pytest.mark.parametrize(("turn", "text", "hint", "icon"), [
  (117, "오른쪽에 고가차로 진입", 71, 1071),
  (117, "지하차도 진입", 73, 1073),
  (118, "왼쪽 방향", 4, 1004),
  (118, "좌측 고가도로 진입", 62, 1062),
  (118, "왼쪽 고가차도 옆길", 63, 1063),
  (118, "왼쪽에 지하차도 진입", 64, 1064),
  (118, "지하차도 옆길", 65, 1065),
  (11, "분기 도로 진입", 54, 1054),
  (11, "자동차전용도로 진입", 75, 1052),
  (136, "회전교차로에서 유턴", 92, 1092),
  (141, "회전교차로에서 왼쪽 11시 방향", 97, 1097),
  (142, "로터리에서 직진 방향", 21, 1021),
  (151, "졸음쉼터", 86, 1086),
  (151, "가상 졸음쉼터", 86, 1086),
  (151, "공주휴게소", 85, 1085),
  (151, "휴게소 진입", 85, 1085),
  (151, "휴게소IC", 0, 151),
  (117, "공주휴게소", 0, 117),
  (249, "하이패스 전용 요금소", 122, 1122),
  (249, "원톨링", 123, 1123),
  (117, "왼쪽 지하차도 진입", 0, 117),
  (118, "지하차도 진입 금지", 0, 118),
  (118, "지하차도사거리", 0, 118),
  (151, "졸음쉼터로", 0, 151),
  (249, ["원톨링"], 0, 1121),
])
def test_naver_hint_is_specific_to_the_indicated_step(turn, text, hint, icon):
  data = json.loads(guidance_payload(turn_type=turn))
  rg = data["rgData"]
  rg["naviType"] = 1
  rg["stGuidePointNext"].update(nTBTTurnType=turn, szTBTMainText=text)
  entry = decode_guidance(json.dumps(data).encode())
  assert entry is not None
  assert (entry.guide_hint, entry.next_guide_hint) == (0, hint)
  assert cluster_guidance(1, turn, 3, turn, 150, next_guide_hint=entry.next_guide_hint)[1] == icon
  rg["naviType"] = 0
  entry = decode_guidance(json.dumps(data).encode())
  assert entry is not None and entry.next_guide_hint == 0


def test_guide_hints_expire_and_preserve_raw_turns_without_logging_names(caplog):
  receiver = NaviTbtController()
  receiver.receive(COMMAND.active, b"\x01", 0)
  data = json.loads(guidance_payload(turn_type=118))
  rg = data["rgData"]
  rg["naviType"] = 1
  rg["stGuidePoint"].update(szTBTMainText="지하차도 진입")
  rg["stGuidePointNext"].update(nTBTTurnType=118, szTBTMainText="지하차도 옆길")
  with caplog.at_level("INFO", logger="navi_tbt"):
    receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 1)
    status = receiver.status(1)
    assert (status["turnType"], status["nextTurnType"]) == (118, 118)
    assert (status["naverGuideHint"], status["nextNaverGuideHint"]) == (64, 65)
    rg["stGuidePoint"].update(szRoadName="지하차도 진입", szCrossName="지하차도 진입")
    rg.pop("stGuidePointNext")
    receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 2)
  assert "guide_hint=64 next_guide_hint=65" in caplog.text
  assert "guide_hint=0 next_guide_hint=0" in caplog.text
  assert "지하차도" not in caplog.text
  assert receiver.status(2)["naverGuideHint"] == receiver.status(2)["nextNaverGuideHint"] == 0
  rg["stGuidePoint"]["szTBTMainText"] = "고가도로 진입"
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 3)
  assert receiver.status(3)["naverGuideHint"] == 62
  assert receiver.status(3 + STATUS.guidance_timeout_s)["naverGuideHint"] == 0


def test_naver_underpass_hint_follows_the_same_junction_without_rewriting_the_phone_turn(monkeypatch):
  calls = []

  def resolve(route, tail):
    calls.append(tail)
    return 270

  monkeypatch.setattr(navi_tbt_controller, "_route_hint", resolve)
  receiver = NaviTbtController()
  receiver.connected = True
  receiver.receive(COMMAND.active, b"\x01", 1)
  receiver.receive(COMMAND.route, struct.pack("!ffff", 37., 127., 37.1, 127.), 2)

  def send(turn, distance, remaining, following, second, text=""):
    data = {"eRgStatus": 1, "naviType": 1, "nGoPosDist": remaining,
            "stGuidePoint": {"nTBTTurnType": turn, "nTBTDist": distance, "szTBTMainText": text},
            "stGuidePointNext": {"nTBTTurnType": following, "nTBTDist": second}}
    receiver.receive(COMMAND.guidance, json.dumps({"rgData": data}).encode(), 3)
    asyncio.run(receiver._resolve_underpass())
    return receiver.status(3)

  preview = send(12, 220, 6852, 118, 1367)
  assert preview["nextNaverGuideHint"] == 0 and preview["nextTurnType"] == 118
  assert not preview["naverUnderpass"] and preview["nextNaverUnderpass"]
  assert display_guidance(SimpleNamespace(**preview)) == (1002, 1064, 1147)
  current = send(118, 1137, 6621, 123, 2820)
  assert current["naverGuideHint"] == 0 and current["nextNaverGuideHint"] == 0
  assert current["naverUnderpass"] and not current["nextNaverUnderpass"]
  assert (current["turnType"], current["distance"], current["nextTurnType"], current["nextDistance"]) == (118, 1137, 123, 2820)
  assert display_guidance(SimpleNamespace(**current)) == (1064, 1074, 1683)
  moved = send(123, 1672, 5474, 13, 1785)
  assert not moved["naverUnderpass"] and not moved["nextNaverUnderpass"]
  assert (moved["turnType"], moved["distance"], moved["nextTurnType"], moved["nextDistance"]) == (123, 1672, 13, 1785)
  assert display_guidance(SimpleNamespace(**moved)) == (1074, 1003, 113)
  assert not send(118, 1137, 6621, 13, 1200)["naverUnderpass"]  # Intervening maneuver
  for text, hint in (("고가차도 진입", 62), ("지하차도 옆길", 65), ("왼쪽 방향", 4)):
    explicit = send(118, 1137, 6621, 123, 2820, text)
    assert explicit["naverGuideHint"] == hint and not explicit["naverUnderpass"]
    assert display_guidance(SimpleNamespace(**explicit))[0] == 1000 + hint
  assert calls == [5485]


@pytest.mark.parametrize("outcome", ["reroute", "failure", "no_match"])
def test_offline_hint_cannot_replace_a_later_route_or_interrupt_phone_guidance(monkeypatch, outcome):
  receiver = NaviTbtController()
  receiver.connected = True
  receiver.receive(COMMAND.active, b"\x01", 1)
  receiver.receive(COMMAND.route, struct.pack("!ffff", 37., 127., 37.1, 127.), 2)
  data = json.loads(guidance_payload(turn_type=118, distance=40))
  data["rgData"]["naviType"] = 1
  receiver.receive(COMMAND.guidance, json.dumps(data).encode(), 3)

  async def work(function, route, tail):
    if outcome == "failure":
      raise OSError("map unavailable")
    if outcome == "reroute":
      receiver.receive(COMMAND.route, struct.pack("!ffff", 37., 127., 37.2, 127.), 3.1)
      return 270
    return None

  monkeypatch.setattr(asyncio, "to_thread", work)
  asyncio.run(receiver._resolve_underpass())
  state = receiver.status(3.2)
  assert state["turnType"] == 118 and state["naverGuideHint"] == 0 and state["distance"] == 40
  assert not state["naverUnderpass"] and not state["nextNaverUnderpass"]
  assert display_guidance(SimpleNamespace(**state))[0] == 118
  assert state["guidanceValid"] and bool(state["guidanceMonoTime"]) == (outcome != "reroute")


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
          started_ns = time.monotonic_ns()
          phone_socket.sendall(
            encode_frame(COMMAND.route, route)
            + encode_frame(COMMAND.active, b"\x01")
            + encode_frame(COMMAND.guidance, guidance_payload())
          )
          await asyncio.wait_for(guidance_received.wait(), 2)
          assert receiver.connected
          assert receiver.route == route
          assert receiver.guidance is not None and receiver.guidance.distance == 3
          status = receiver.status(time.monotonic())
          assert started_ns <= status["guidanceMonoTime"] <= time.monotonic_ns()
          first_session = status["sessionId"]
          assert first_session > 0
        await asyncio.wait_for(session_closed.wait(), 2)
      finally:
        session.stop()
        await asyncio.to_thread(session.worker.join, 2)
      assert receiver.seen_connection
      assert receiver.route == b""
      assert receiver.guidance is None
      assert receiver.status(time.monotonic())["sessionId"] == 0
      guidance_received.clear()
      session_closed.clear()
      _, writer = await asyncio.open_connection("127.0.0.1", port)
      writer.write(encode_frame(COMMAND.heartbeat, b"") + encode_frame(COMMAND.active, b"\x01")
                   + encode_frame(COMMAND.guidance, guidance_payload()))
      await writer.drain()
      await asyncio.wait_for(guidance_received.wait(), 2)
      status = receiver.status(time.monotonic())
      assert status["sessionId"] not in (0, first_session)
      assert (status["routeEpoch"], status["guidanceSeq"]) == (1, 1)
      writer.close()
      await writer.wait_closed()
      await asyncio.wait_for(session_closed.wait(), 2)

  with caplog.at_level("INFO", logger="navi_tbt"):
    asyncio.run(exercise())
  assert "[NAVDY ROUTE] points=2" in caplog.text
  assert "[TBT] type=13 distance_m=3" in caplog.text
  assert "[NAVDY LINK] disconnected" in caplog.text


def test_guidance_events_do_not_replace_or_refresh_regular_status():
  samples = []
  receiver = NaviTbtController(samples.append)
  receiver.receive(COMMAND.guidance, guidance_payload(), 0)
  receiver.receive(COMMAND.active, b"\x01", 1)
  receiver.receive(COMMAND.heartbeat, b"", 1.1)
  assert not samples
  receiver.receive(COMMAND.guidance, guidance_payload(), 1.25)
  receiver.receive(COMMAND.guidance, guidance_payload(), 1.5)
  assert [s["guidanceSeq"] for s in samples] == [1, 2]
  assert [s["guidanceMonoTime"] for s in samples] == [1_250_000_000, 1_500_000_000]
  assert receiver.status(2)["guidanceAge"] == 0.5
  assert receiver.status(2)["guidanceSeq"] == 2
  assert not receiver.status(1.5 + STATUS.guidance_timeout_s)["guidanceValid"]
  receiver.receive(COMMAND.guidance, guidance_payload(), 7)
  receiver.receive(COMMAND.active, b"\x00", 7.1)
  assert samples[-2]["guidanceSeq"] == 3
  assert not samples[-1]["active"] and not samples[-1]["guidanceValid"]


def test_udp_waits_for_matching_tcp_control_and_rejects_old_or_unrelated_guidance(monkeypatch):
  now = 100.
  monkeypatch.setattr(navi_tbt_controller, "time", stub(monotonic=lambda: now, time=lambda: 1_800_000_001))
  updates = []
  receiver = NaviTbtController(updates.append)
  addr = ("192.0.2.10", 54321)
  key = b"x" * 16

  def packet(control, seq, distance=50, *, elapsed=0):
    return encode_live(key, control, seq, elapsed, COMMAND.guidance, guidance_payload(distance=distance))

  first = packet(2, 1, 51)
  receiver.datagram_received(first, addr)
  assert receiver.live_sequence == 0
  receiver.connected, receiver.peer_ip, receiver.hello_at, receiver.live_key = True, addr[0], now, key
  receiver.datagram_received(first, ("192.0.2.11", addr[1]))
  receiver.datagram_received(first[:-1] + bytes([first[-1] ^ 1]), addr)
  receiver.datagram_received(packet(2, 2, elapsed=-1000), addr)
  assert receiver.live_sequence == 0
  receiver.datagram_received(first, addr)
  receiver.datagram_received(packet(2, 3), addr)
  receiver.datagram_received(packet(2, 2, 52), addr)
  receiver.receive(COMMAND.active, b"\x01", now)
  assert not updates
  now += 0.25
  route = WIRE.route_point.pack(37.5, 127.0)
  receiver.receive(COMMAND.route, route, now)
  assert len(updates) == 1 and updates[0]["distance"] == 50
  assert updates[0]["guidanceAge"] == 0.25 and updates[0]["guidanceMonoTime"] == 100_000_000_000
  receiver.datagram_received(packet(2, 3), addr)
  receiver.receive(COMMAND.guidance, guidance_payload(distance=999), now)
  assert len(updates) == 1
  # Repeated controls are still part of the TCP ordering, even for an unchanged route.
  receiver.receive(COMMAND.route, route, now)
  receiver.datagram_received(packet(2, 4), addr)
  receiver.datagram_received(encode_live(key, 3, 7, 250, COMMAND.progress, b"progress"), addr)
  assert len(updates) == 1 and receiver.live_sequence == 3
  receiver.datagram_received(packet(3, 6, 48), addr)
  assert len(updates) == 2 and updates[-1]["distance"] == 48 and updates[-1]["routeEpoch"] == 2
  receiver.datagram_received(packet(3, 8, -1), addr)
  assert not updates[-1]["guidanceValid"] and updates[-1]["active"]
  receiver.datagram_received(packet(4, 9, 42), addr)
  now += 1
  receiver.receive(COMMAND.route, WIRE.route_point.pack(37.51, 127.01), now)
  assert len(updates) == 3 and receiver.pending_live is None
  receiver.receive(COMMAND.active, b"\x00", now)
  receiver.datagram_received(packet(4, 10, elapsed=1250), addr)
  receiver.datagram_received(packet(5, 11, elapsed=1250), addr)
  assert len(updates) == 4 and not updates[-1]["active"]
  receiver.receive(COMMAND.active, b"\x01", now)
  receiver.datagram_received(packet(6, 12, 25, elapsed=1250), addr)
  assert len(updates) == 5 and updates[-1]["distance"] == 25
  receiver.reset_session()
  receiver.connected, receiver.peer_ip, receiver.hello_at, receiver.live_key = True, addr[0], now, b"y" * 16
  receiver.receive(COMMAND.active, b"\x01", now)
  receiver.datagram_received(packet(1, 13, 100), addr)
  assert receiver.live_sequence == 0 and not receiver.status(now)["guidanceValid"]


@pytest.mark.parametrize("udp_available", [True, False])
def test_tcp_guidance_works_with_older_pi_or_unavailable_udp_port(udp_available, monkeypatch):
  async def unavailable(*args, **kwargs):
    raise OSError("port unavailable")

  async def exercise():
    if not udp_available:
      monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", unavailable)
    events = asyncio.Queue()
    receiver = NaviTbtController(events.put_nowait)
    async with serve_controller(receiver, "127.0.0.1", 0) as port:
      assert receiver.udp_ready == udp_available
      previous_key = None
      for distance in (33, 21):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        # The original relay writes all frames without waiting for a response.
        writer.write(encode_frame(COMMAND.heartbeat, b"") + encode_frame(COMMAND.active, b"\x01")
                     + encode_frame(COMMAND.guidance, guidance_payload(distance=distance)))
        await writer.drain()
        event = await asyncio.wait_for(events.get(), 1)
        assert event["guidanceSeq"] == 1 and event["distance"] == distance and not receiver.live_sequence
        if udp_available:
          magic, key = LIVE.offer.unpack(await asyncio.wait_for(reader.readexactly(LIVE.offer.size), 1))
          assert magic == LIVE.magic and receiver.live_key == key and key != previous_key
          previous_key = key
        else:
          assert receiver.live_key is None
        writer.close()
        await writer.wait_closed()
        assert not (await asyncio.wait_for(events.get(), 1))["connected"]

  asyncio.run(exercise())


def test_split_transport_with_independent_2hz_publications(monkeypatch):
  async def exercise():
    assert STATUS.publish_interval_s == 0.5 and WIRE.port == 3848
    events = asyncio.Queue()
    receiver = NaviTbtController(events.put_nowait)
    tcp_commands = []
    receive = receiver.receive

    def record_tcp(command, payload, now):
      tcp_commands.append(command)
      receive(command, payload, now)

    monkeypatch.setattr(receiver, "receive", record_tcp)
    async with serve_controller(receiver, "127.0.0.1", 0) as port:
      assert receiver.udp_ready
      relay, phone = socket.socketpair()
      session = NavdySession(relay, ("127.0.0.1", port))
      session.worker.start()
      # More than one TCP send and far larger than a live datagram.
      route = WIRE.route_point.pack(37.5, 127.0) * 9000
      try:
        with phone:
          phone.sendall(encode_frame(COMMAND.active, b"\x01") + encode_frame(COMMAND.route, route)
                        + encode_frame(COMMAND.guidance, guidance_payload(distance=400)))
          first = await asyncio.wait_for(events.get(), 2)
          assert first["distance"] == 400 and first["guidanceSeq"] == 1 and first["routePoints"] == 9000
          assert receiver.route == route
          assert tcp_commands == [COMMAND.active, COMMAND.route] and receiver.live_sequence == 1
          timer = asyncio.create_task(receiver.publish_periodically())
          try:
            tick = await asyncio.wait_for(events.get(), 1)
            assert tick["guidanceMonoTime"] == first["guidanceMonoTime"]
            # This sample must arrive before the next regular publication.
            phone.sendall(encode_frame(COMMAND.progress, b"progress") + encode_frame(COMMAND.guidance, guidance_payload(distance=375)))
            event = await asyncio.wait_for(events.get(), 0.4)
            assert event["distance"] == 375 and event["guidanceSeq"] == 2 and event["guidanceAge"] == 0
            assert receiver.live_sequence == 3
            second_tick = await asyncio.wait_for(events.get(), 1)
            assert second_tick["guidanceMonoTime"] == event["guidanceMonoTime"]
            assert second_tick["guidanceSeq"] == 2 and second_tick["guidanceAge"] > 0
          finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
          phone.sendall(encode_frame(COMMAND.active, b"\x00"))
          stopped = await asyncio.wait_for(events.get(), 1)
          assert stopped["connected"] and not stopped["active"] and not stopped["guidanceValid"]
          assert stopped["routePoints"] == 0 and tcp_commands == [COMMAND.active, COMMAND.route, COMMAND.active]
        closed = await asyncio.wait_for(events.get(), 2)
        assert not closed["connected"] and not closed["guidanceValid"] and receiver.live_key is None
      finally:
        session.stop()
        await asyncio.to_thread(session.worker.join, 2)

  asyncio.run(exercise())

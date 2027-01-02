from dataclasses import replace
from io import BytesIO
import json
import socket
import struct
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navi_tbt_bridge as bridge
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navdy_confirmation as confirmation
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navdy_protocol
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import (
  COMMAND, LIVE, WIRE, compact_guidance, decode_guidance, decode_live, encode_frame, encode_live, read_frame, unpack_live_guidance,
)


@pytest.mark.parametrize(("source", "turn", "point", "expected"), [
  (0, 117, {"szCrossName": "  유성JC ", "szRoadName": "테스트고속도로"}, "유성JC"),
  (0, 117, {"szTBTMainText": "유성JC"}, "유성JC"),
  (0, 117, {"szCrossName": "-", "szRoadName": "시험\n도로"}, "시험 도로"),
  (1, 12, {"szTBTMainText": "비보호 좌회전", "szRoadName": "시험로"}, "시험로"),
])
def test_current_title_stays_on_pi_and_matches_exact_hud(monkeypatch, tmp_path, caplog, source, turn, point, expected):
  monkeypatch.setattr(confirmation, "CONFIRMATION", replace(confirmation.CONFIRMATION, runtime_dir=tmp_path))
  data = {"eRgStatus": 1, "naviType": source, "nGoPosDist": 35010,
          "stGuidePoint": {"nTBTTurnType": turn, "nTBTDist": 19304, **point},
          "stGuidePointNext": {"nTBTTurnType": 13, "nTBTDist": 22214, "szCrossName": "다른지점"}}
  payload = json.dumps({"rgData": data}, ensure_ascii=False).encode()
  session = bridge.NavdySession(Mock(), None)
  with caplog.at_level("INFO"):
    session.record_phone_frame(COMMAND.guidance, payload, 10.)
  assert expected not in caplog.text
  assert expected.encode() not in encode_live(b"k" * 16, 1, 1, 0, COMMAND.guidance, payload)
  key = (source, 1008 if source else turn, 19304, 35010)
  assert confirmation.read_guidance_title(key, 10.) == (expected, 15.)
  for pos in range(len(key)):
    changed = (*key[:pos], key[pos] + 1, *key[pos+1:])
    assert not confirmation.read_guidance_title(changed, 10.)[0]
  assert not confirmation.read_guidance_title(key, 15.)[0]
  assert not confirmation.read_guidance_title(key, 9.)[0]
  for command, body in ((COMMAND.active, b"\0"), (COMMAND.route, b""), (COMMAND.guidance, b"{}")):
    session.record_phone_frame(COMMAND.guidance, payload, 10.)
    session.record_phone_frame(command, body, 10.2)
    assert not confirmation.read_guidance_title(key, 10.3)[0]


@pytest.mark.parametrize(("name", "distance", "second", "remaining"), [("시청", 394, 3643, 4443), ("공주", 718, 2401, 6203)])
def test_confirmed_naver_underpass_keeps_only_the_matching_left_fork_title(monkeypatch, tmp_path, caplog, name, distance, second, remaining):
  monkeypatch.setattr(confirmation, "CONFIRMATION", replace(confirmation.CONFIRMATION, runtime_dir=tmp_path))
  data = {"naviType": 1, "eRgStatus": 1, "nGoPosDist": remaining,
          "stGuidePoint": {"nTBTTurnType": 118, "nTBTDist": distance, "szTBTMainText": name, "szCrossName": "", "szRoadName": ""},
          "stGuidePointNext": {"nTBTTurnType": 123, "nTBTDist": second}}
  payload = json.dumps({"rgData": data}, ensure_ascii=False).encode()
  session = bridge.NavdySession(Mock(), None)
  with caplog.at_level("INFO"):
    session.record_phone_frame(COMMAND.guidance, payload, 10.)
  assert name not in caplog.text
  assert name.encode() not in encode_live(b"k" * 16, 1, 1, 0, COMMAND.guidance, payload)
  for turn in (118, 1064):
    assert confirmation.read_guidance_title((1, turn, distance, remaining), 11.) == (name, 15.)
  for key in ((0, 1064, distance, remaining), (1, 1065, distance, remaining),
              (1, 1064, distance - 1, remaining), (1, 1064, distance, remaining + 1)):
    assert not confirmation.read_guidance_title(key, 11.)[0]
  assert not confirmation.read_guidance_title((1, 1064, distance, remaining), 15.)[0]


@pytest.mark.parametrize("text", ["지하차도 진입", "지하차도옆길", "좌측방향", "왼쪽", "전방에", "목적지", "시험역", "시청, 공주", "123", "공주\u202e"])
def test_naver_fork_signpost_excludes_commands_and_goals(text):
  data = {"naviType": 1, "eRgStatus": 1, "nGoPosDist": 6203, "szGoalName": "시험역",
          "stGuidePoint": {"nTBTTurnType": 118, "nTBTDist": 718, "szTBTMainText": text}}
  assert navdy_protocol.guidance_title(json.dumps({"rgData": data}).encode()) is None


@pytest.mark.parametrize(("turn", "main", "expected"), [
  (118, "공주", "공주"), (118, "시청 방면", "시청 방면"), (13, "시청", "시청"),
  (117, "오른쪽 방향", "한밭대로"), (12, "비보호 좌회전", "한밭대로"), (12, "학교", "한밭대로"),
  (118, "지하차도 진입", "한밭대로"), (118, "지하차도", "한밭대로"), (151, "휴게소", "한밭대로"),
])
def test_naver_signpost_precedes_duplicate_road_fields_without_using_commands_or_goal(turn, main, expected):
  rg = {"naviType": 1, "eRgStatus": 1, "nGoPosDist": 6203, "szGoPosName": "학교",
        "stGuidePoint": {"nTBTTurnType": turn, "nTBTDist": 718, "szTBTMainText": main, "szCrossName": "한밭대로", "szRoadName": "한밭대로"}}
  assert navdy_protocol.guidance_title(json.dumps({"rgData": rg}).encode())[1] == expected


def test_bt_road_and_signpost_diagnostics_do_not_log_the_labels(caplog, monkeypatch, tmp_path):
  monkeypatch.setattr(confirmation, "CONFIRMATION", replace(confirmation.CONFIRMATION, runtime_dir=tmp_path))
  session = bridge.NavdySession(Mock(), None)
  rg = {"naviType": 1, "eRgStatus": 1, "nGoPosDist": 6203, "stGuidePoint": {"nTBTTurnType": 118, "nTBTDist": 718}}
  with caplog.at_level("INFO", logger="navi_tbt_bridge"):
    for i, name in enumerate(("", "한밭대로")):
      rg["szPosRoadName"] = name
      rg["stGuidePoint"]["szTBTMainText"] = "공주" if name else ""
      session.record_phone_frame(COMMAND.guidance, json.dumps({"rgData": rg}, ensure_ascii=False).encode(), 10. + i)
  assert "has_road=0 has_title=0" in caplog.text and "has_road=1 has_title=1" in caplog.text
  assert "한밭대로" not in caplog.text and "공주" not in caplog.text


def test_current_title_matches_in_flight_hud_until_the_junction_changes(monkeypatch, tmp_path):
  monkeypatch.setattr(confirmation, "CONFIRMATION", replace(confirmation.CONFIRMATION, runtime_dir=tmp_path))
  session = bridge.NavdySession(Mock(), None)

  def update(distance, when, title="유성JC"):
    data = {"eRgStatus": 1, "naviType": 0, "nGoPosDist": 15000 + distance,
            "stGuidePoint": {"nTBTTurnType": 117, "nTBTDist": distance, "szCrossName": title}}
    session.record_phone_frame(COMMAND.guidance, json.dumps({"rgData": data}).encode(), when)
    return 0, 117, distance, 15000 + distance

  older = update(19262, 10.)
  current = update(19237, 11.)
  assert confirmation.read_guidance_title(older, 11.3) == ("유성JC", 15.)
  assert confirmation.read_guidance_title(current, 11.3) == ("유성JC", 16.)
  assert not confirmation.read_guidance_title((0, 117, 19250, 34250), 11.3)[0]
  update(19212, 12., "다른JC")
  assert not confirmation.read_guidance_title(current, 12.1)[0]
  session.record_phone_frame(COMMAND.route, b"", 12.2)
  update(19187, 13.)
  assert not confirmation.read_guidance_title(older, 13.1)[0]


@pytest.mark.parametrize("bad", [None, 0, "-", "   ", "이름\u202e", "a" * 129, "\ud800"])
def test_never_uses_raw_instruction_or_destination_as_road_name(bad):
  rg = {"eRgStatus": 1, "naviType": 0, "nGoPosDist": 40, "szGoalName": "목적지",
        "stGuidePoint": {"nTBTTurnType": 117, "nTBTDist": 30, "szCrossName": bad, "szTBTMainText": "오른쪽 방향"}}
  assert navdy_protocol.guidance_title(json.dumps({"rgData": rg}).encode()) is None
  for instruction in ("우측 방향 유성JC", "MUSIC"):
    rg["stGuidePoint"]["szTBTMainText"] = instruction
    assert navdy_protocol.guidance_title(json.dumps({"rgData": rg}).encode()) is None
  rg["stGuidePoint"].update(nTBTTurnType=201, szCrossName="목적지")
  assert navdy_protocol.guidance_title(json.dumps({"rgData": rg}).encode()) is None


@pytest.mark.parametrize("source", [0, 1])
@pytest.mark.parametrize("instruction", ["우측 지하차도 진입", "고가도로진입", "도로명"])
def test_relay_preserves_guidance_fields_and_disambiguation(source, instruction):
  guide = {"naviType": source, "eRgStatus": "1", "nGoPosDist": 8000, "nGoPosTime": 655,
           "stGuidePoint": {"nTBTTurnType": 117, "nTBTDist": 500, "szTBTMainText": instruction,
                            "szCrossName": "도로명", "szRoadName": "도로명", "unused": "x" * 8000},
           "stGuidePointNext": {"nTBTTurnType": 12, "nTBTDist": 900, "szTBTMainText": "비보호 좌회전"}}
  full = json.dumps({"rgData": guide}).encode()
  small = compact_guidance(full)
  assert len(small) < 512 and b"unused" not in small
  assert decode_guidance(full) == decode_guidance(small)
  assert compact_guidance(small) is small
  assert read_frame(BytesIO(encode_frame(COMMAND.guidance, small))) == (COMMAND.guidance, small)
  key = b"g" * 16
  packet = encode_live(key, 100, 23, -30, COMMAND.guidance, full)
  assert len(packet) == 77 and b"unused" not in packet
  *header, body = decode_live(key, packet)
  assert header == [100, 23, -30, COMMAND.guidance]
  assert unpack_live_guidance(body) == decode_guidance(full)


@pytest.mark.parametrize(("current", "following", "hints"), [
  ((151, 9166, "공주휴게소"), (117, 53134, ""), (85, 0)),
  ((117, 53134, "휴게소 방면"), (73, 53363, ""), (0, 0)),
  ((117, 220, ""), (151, 26010, "가상 졸음쉼터"), (0, 86)),
  ((151, 33200, ""), None, (0, 0)),
])
def test_phone_facility_steps_survive_both_relays(current, following, hints):
  def point(step):
    turn, distance, name = step
    return {"nTBTTurnType": turn, "nTBTDist": distance, "szTBTMainText": name, "szCrossName": "", "szRoadName": ""}

  rg = {"naviType": 1, "eRgStatus": 1, "nGoPosDist": 67729, "nGoPosTime": 2665, "nShowHighway": 1, "roadcate": 0,
        "stGuidePoint": point(current), "nTBTListCount": 1 if following is None else 2, "unused": "X" * 1400}
  if following is not None:
    rg["stGuidePointNext"] = point(following)
  full = json.dumps({"rgData": rg, "tbtListInfos": None, "oilType": 0}, ensure_ascii=False).encode()
  small = compact_guidance(full)
  assert len(small) < len(full)
  key = b"k" * 16
  packet = encode_live(key, 1, 1, 0, COMMAND.guidance, full)
  *_, body = decode_live(key, packet)
  guide = unpack_live_guidance(body)
  assert guide == decode_guidance(small) == decode_guidance(full)
  assert (guide.turn_type, guide.distance) == current[:2]
  assert (guide.next_turn_type, guide.next_distance) == (following[:2] if following else (0, -1))
  assert (guide.guide_hint, guide.next_guide_hint) == hints


def test_phone_guidance_log_tracks_step_changes_without_names(caplog):
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  rg = {"naviType": 1, "eRgStatus": 1, "nShowHighway": 1, "roadcate": 0, "nTBTListCount": 2,
        "stGuidePoint": {"nTBTTurnType": "117", "nTBTDist": 53134, "szTBTMainText": "비공개"},
        "stGuidePointNext": {"nTBTTurnType": 73, "nTBTDist": 53363}}

  def sample(now):
    session.log_guidance(json.dumps({"rgData": rg}, ensure_ascii=False).encode(), now)

  with caplog.at_level("INFO", logger="navi_tbt_bridge"):
    sample(0)
    rg["stGuidePoint"]["nTBTDist"] = 53100
    sample(1)
    sample(bridge.RELAY.stats_interval_s)
    rg["stGuidePointNext"] = rg["stGuidePoint"]
    rg["stGuidePoint"] = {"nTBTTurnType": 151, "nTBTDist": 9132, "szTBTMainText": "비공개휴게소"}
    sample(bridge.RELAY.stats_interval_s + 1)
    rg.update(nShowHighway=0, nTBTListCount=1, stGuidePointNext=None)
    sample(bridge.RELAY.stats_interval_s + 2)
  assert len(caplog.messages) == 4
  assert caplog.messages[0].startswith("[NAVDY BT] navi_type=1 status=1 highway=1 roadcate=0 count=2 "
                                       + "type=117 distance_m=53134 next_type=73 next_m=53363 bytes=")
  assert "distance_m=53100" in caplog.messages[1]
  assert caplog.messages[1].endswith(" app=NAVER")
  assert "type=151 distance_m=9132 next_type=117 next_m=53100" in caplog.messages[2]
  assert "highway=0 roadcate=0 count=1" in caplog.messages[3] and "next_type=None" in caplog.messages[3]
  assert "비공개" not in caplog.text


def test_phone_guidance_log_handles_invalid_frames_and_resets_on_new_routes(caplog):
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  data = b'{"rgData":{"stGuidePoint":{"nTBTTurnType":151,"nTBTDist":"secret"}}}'
  with caplog.at_level("INFO", logger="navi_tbt_bridge"):
    session.log_guidance(b"secret", 1)
    session.log_guidance(b"X" * 65537, 2)
    session.log_guidance(data, 3)
    session.queue_frame(COMMAND.route, WIRE.route_point.pack(37., 127.), 4)
    session.log_guidance(data, 5)
  assert caplog.messages[0] == "[NAVDY BT] unavailable bytes=6"
  assert len(caplog.messages) == 3 and caplog.messages[1] == caplog.messages[2]
  assert caplog.messages[1].endswith(" app=unknown")
  assert "type=151 distance_m=None" in caplog.messages[1] and "secret" not in caplog.text


def test_phone_session_distinguishes_stop_from_disconnect_and_counts_unsampled_guidance(caplog):
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  data = b'{"rgData":{"naviType":1,"stGuidePoint":{"nTBTTurnType":12,"szTBTMainText":"secret"}}}'
  with caplog.at_level("INFO", logger="navi_tbt_bridge"):
    session.record_phone_frame(COMMAND.active, b"\x01", 0)
    session.record_phone_frame(COMMAND.guidance, data, 0.1)
    session.record_phone_frame(COMMAND.active, b"\x01", 0.2)
    session.record_phone_frame(COMMAND.route, b"secret", 0.3)
    session.record_phone_frame(COMMAND.guidance, data, 0.4)
    session.record_phone_frame(COMMAND.progress, b"secret", 0.5)
    session.record_phone_frame(COMMAND.active, b"\x00", 5.4)
    session.log_phone_end("disconnect", 6)
    session.record_phone_frame(COMMAND.active, b"\x01", 7)
    session.log_phone_end("disconnect", 8)
  assert [m for m in caplog.messages if "event=" in m] == [
    "[NAVDY BT] event=start",
    "[NAVDY BT] event=stop duration_ms=5400 guidance_rx=2 progress_rx=1 route_rx=1 last_guidance_age_ms=5000",
    "[NAVDY BT] event=start",
    "[NAVDY BT] event=disconnect duration_ms=1000 guidance_rx=0 progress_rx=0 route_rx=0 last_guidance_age_ms=-1",
  ]
  assert caplog.text.count("[NAVDY BT] navi_type=1") == 1
  assert "secret" not in caplog.text


@pytest.mark.parametrize(("reason", "next_source", "gap", "switch"), [
  ("stop", 0, 0.006, True), ("stop", 1, 0.006, False), ("disconnect", 0, 0.006, False),
  ("stop", 0, bridge.RELAY.source_switch_s + 0.01, False), ("stop", None, 0.006, False),
])
def test_phone_source_switch_after_short_guidance(reason, next_source, gap, switch, caplog):
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  data = {"naviType": 1, "eRgStatus": 1, "nGoPosDist": 18001,
          "stGuidePoint": {"nTBTTurnType": 12, "nTBTDist": 1960, "szTBTMainText": "secret"}}

  def receive(command, payload, now):
    session.queue_frame(command, payload, now)
    session.record_phone_frame(command, payload, now)

  with caplog.at_level("INFO", logger="navi_tbt_bridge"):
    receive(COMMAND.active, b"\x01", 0.)
    receive(COMMAND.guidance, json.dumps({"rgData": data}).encode(), 0.)
    receive(COMMAND.route, WIRE.route_point.pack(37., 127.), .01)
    if reason == "stop":
      receive(COMMAND.active, b"\x00", .059)
      assert session.active == b"\x00" and session.route is None and session.initial_guidance is None
    else:
      session.log_phone_end(reason, .059)
    receive(COMMAND.active, b"\x01", .060)
    data = {"naviType": next_source, "eRgStatus": 0}
    receive(COMMAND.guidance, json.dumps({"rgData": data}).encode(), .059 + gap)
    receive(COMMAND.guidance, b'{"rgData":{"naviType":0,"eRgStatus":0}}', .159 + gap)
  events = [msg for msg in caplog.messages if "event=source_switch" in msg]
  expected = ("[NAVDY BT] event=source_switch from_type=1 from_status=1 from_duration_ms=59 to_type=0 to_status=0 gap_ms=6 "
              + "from_app=NAVER to_app=TMAP")
  assert events == ([expected] if switch else [])
  assert any("navi_type=0 status=0" in msg and msg.endswith(" app=TMAP") for msg in caplog.messages)
  assert "secret" not in caplog.text


def test_tmap_progress_over_udp_size_limit_does_not_mask_guidance_errors(monkeypatch, caplog):
  monkeypatch.setattr(bridge, "monotonic", lambda: 10.)
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  link = bridge._RelayLink(Mock())
  udp = Mock()
  key = b"0123456789abcdef"
  link.udp, link.key = udp, key
  stats = session.stats
  limit = LIVE.max_packet_size - LIVE.header.size - LIVE.tag_size
  inactive = b'{"rgData":{"naviType":0,"eRgStatus":0}}'
  point = {"nTBTTurnType": 124, "nTBTDist": 172}
  valid = json.dumps({"rgData": {"naviType": 0, "eRgStatus": 1, "nGoPosDist": 2700, "stGuidePoint": point,
                                "name": "private" * 200}}).encode()
  assert len(valid) > LIVE.max_packet_size
  with caplog.at_level("INFO", logger=bridge.LOG.name):
    link.send(COMMAND.progress, bytes(limit + 1), 10., stats)
    assert link.sequence == 0 and not udp.sendto.called
    link.send(COMMAND.progress, bytes(limit), 10., stats)
    assert len(udp.sendto.call_args.args[0]) == LIVE.max_packet_size
    for data in (inactive, inactive, valid):
      stats.relay_rx_bytes += len(data)
      session.record_phone_frame(COMMAND.guidance, data, 10.)
      link.send(COMMAND.guidance, data, 10., stats)
    body = decode_live(key, udp.sendto.call_args.args[0])
    assert body is not None and body[1] == 4 and navdy_protocol.unpack_live_guidance(body[-1]) == decode_guidance(valid)
    for i in range(bridge.RELAY.read_history):
      session.record_payload_read(COMMAND.guidance, 10. + i / 2, 10.25 + i / 2)
    session.report_traffic(40.)
    assert "guidance_rx_total=3 guidance_status_zero_total=2 guidance_tx_total=3" in caplog.messages[-1]
    assert "progress_oversize_total=1" in caplog.messages[-1]
    assert caplog.messages[-1].index("progress_oversize_total") < caplog.messages[-1].index("bt_reads_ms")
    assert len("2026-12-18T03:35:23+00:00 " + caplog.messages[-1]) <= 768
    assert "dropped live" not in caplog.text

    # A sender can still hold the previous window when a send completes.
    link.send(COMMAND.guidance, valid, 8., stats)
    udp.sendto.side_effect = OSError
    link.send(COMMAND.guidance, valid, 10., stats)
    session.stats.relay_rx_bytes += len(valid)
    session.report_traffic(70.)
    assert "guidance_tx_total=3 guidance_expired_total=1 guidance_udp_errors_total=1" in caplog.messages[-1]
    assert "dropped live update type=0x0010" in caplog.text and "private" not in caplog.text


def test_live_packet_only_contains_validated_guidance_or_progress():
  key = b"k" * 16
  fields = {"eRgStatus": 1, "nGoPosDist": 8000, "nGoPosTime": None,
            "stGuidePoint": {"nTBTTurnType": 12, "nTBTDist": 0, "szTBTMainText": "좌회전"},
            "stGuidePointNext": {"nTBTTurnType": 118, "nTBTDist": 55, "szTBTMainText": "지하차도 진입"}}
  for source in (None, 0, 1, -1, 2**31 - 1):
    fields["naviType"] = source
    raw = json.dumps({"rgData": fields, "unused": "x" * 100000}).encode()
    packet = encode_live(key, 1, 2, 33, COMMAND.guidance, raw)
    assert len(packet) == 77
    assert unpack_live_guidance(decode_live(key, packet)[-1]) == decode_guidance(raw)
  assert decode_live(b"z" * 16, packet) is None
  assert decode_live(key, packet[:-1]) is None
  assert decode_live(key, b"") is None
  assert decode_live(key, encode_live(key, 1, 0, 10, COMMAND.progress, b"progress")) is None
  assert decode_live(key, encode_live(key, 1, 1, 10, COMMAND.progress, b"progress"))[-1] == b"progress"
  clear = encode_live(key, 1, 2, 99, COMMAND.guidance, b'{"rgData":{"eRgStatus":0}}')
  assert unpack_live_guidance(decode_live(key, clear)[-1]) is None
  for body in (b"short", bytes(LIVE.guidance.size)):
    with pytest.raises(ValueError):
      unpack_live_guidance(body)
  for cmd in (COMMAND.active, COMMAND.route, COMMAND.heartbeat):
    with pytest.raises(ValueError, match="TCP"):
      encode_live(key, 1, 3, 100, cmd, b"")
  with pytest.raises(ValueError, match="too large"):
    encode_live(key, 1, 4, 110, COMMAND.progress, bytes(LIVE.max_packet_size))


def test_late_split_offer_switches_to_udp_and_dropped_samples_never_return_on_tcp(monkeypatch):
  key = b"a" * 16
  offer = LIVE.offer.pack(LIVE.magic, key)
  tcp, udp = Mock(), Mock()
  tcp.family = socket.AF_INET
  tcp.getsockname.return_value = ("192.0.2.30", 52300)
  tcp.getpeername.return_value = ("192.0.2.42", WIRE.port)
  tcp.recv.side_effect = [offer[:3], offer[3:]]
  ready = iter([True, False, True])
  monkeypatch.setattr(bridge.select, "select", lambda *_: ([tcp] if next(ready) else [], [], []))
  monkeypatch.setattr(bridge.socket, "socket", lambda *_: udp)
  monkeypatch.setattr(bridge, "monotonic", lambda: 10.)
  stats = bridge.RelayStats(10., 0.)
  link = bridge._RelayLink(tcp)
  link.send(COMMAND.active, b"\x01", 10., stats)
  link.send(COMMAND.progress, b"one", 10., stats)
  tcp.sendall.assert_called_with(encode_frame(COMMAND.progress, b"one"))
  link.send(COMMAND.progress, b"two", 10., stats)
  udp.bind.assert_called_once_with(("192.0.2.30", 0))
  udp.setblocking.assert_called_once_with(False)
  payload, endpoint = udp.sendto.call_args.args
  assert endpoint == ("192.0.2.42", WIRE.port)
  assert decode_live(key, payload) == (1, 1, 0, COMMAND.progress, b"two")
  udp.sendto.side_effect = BlockingIOError
  link.send(COMMAND.progress, b"three", 10., stats)
  link.send(COMMAND.guidance, b"invalid", 10., stats)
  link.send(COMMAND.progress, b"expired", 8., stats)
  assert udp.sendto.call_count == 2 and tcp.sendall.call_count == 2
  link.send(COMMAND.active, b"\x00", 10., stats)
  tcp.sendall.assert_called_with(encode_frame(COMMAND.active, b"\x00"))
  link.close()
  udp.close.assert_called_once()


def test_local_udp_setup_failure_preserves_the_tcp_session(monkeypatch):
  tcp, udp = Mock(), Mock()
  tcp.getsockname.return_value = ("192.0.2.30", 52300)
  tcp.recv.return_value = LIVE.offer.pack(LIVE.magic, b"k" * 16)
  udp.bind.side_effect = OSError("address unavailable")
  monkeypatch.setattr(bridge.select, "select", lambda *_: ([tcp], [], []))
  monkeypatch.setattr(bridge.socket, "socket", lambda *_: udp)
  link = bridge._RelayLink(tcp)
  stats = bridge.RelayStats(link.started, 0.)
  for command, message in ((COMMAND.progress, b"first"), (COMMAND.progress, b"next"), (COMMAND.active, b"\x00")):
    link.send(command, message, link.started, stats)
    tcp.sendall.assert_called_with(encode_frame(command, message))
  udp.close.assert_called_once()
  tcp.recv.assert_called_once()
  udp.sendto.assert_not_called()


@pytest.mark.parametrize("payload", [b"short", b"x" * 4096, b"[" * 1800, b"\xff" * 1300,
                                     b'{"rgData": {"eRgStatus": 0}}' + b" " * 1200, b"x" * 66000],
                         ids=["short", "invalid", "nested", "utf8", "inactive", "oversized"])
def test_relay_leaves_small_invalid_inactive_or_oversized_guidance_untouched(payload):
  assert compact_guidance(payload) is payload


def test_ignored_bluetooth_images_are_drained_in_chunks_before_guidance(monkeypatch):
  monkeypatch.setattr(navdy_protocol, "WIRE", replace(navdy_protocol.WIRE, discard_chunk_size=7))
  discarded = []

  class ShortReads(BytesIO):
    def read(self, size):
      assert size <= 7
      return super().read(min(size, 3))

  next_frame = (COMMAND.guidance, b"guide")
  image = encode_frame(0x0B, bytes(100))
  stream = ShortReads(image + encode_frame(COMMAND.heartbeat, b"") + encode_frame(*next_frame))
  assert read_frame(stream, commands=bridge.RELAY.forwarded, on_discard=lambda *args: discarded.append(args)) == next_frame
  assert discarded == [(COMMAND.tbt_image, 100), (COMMAND.heartbeat, 0)]
  assert read_frame(stream, commands=bridge.RELAY.forwarded) is None
  with pytest.raises(EOFError, match="incomplete Navdy payload"):
    read_frame(ShortReads(image[:-1]), commands=bridge.RELAY.forwarded)
  with pytest.raises(ValueError, match="exceeds"):
    read_frame(ShortReads(WIRE.header.pack(COMMAND.tbt_image, WIRE.max_frame_size + 1)), commands=bridge.RELAY.forwarded)


def test_stalled_tcp_retains_latest_updates_in_order_between_route_changes(monkeypatch):
  monkeypatch.setattr(bridge, "RELAY", replace(bridge.RELAY, max_pending_frames=5))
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


def test_guidance_read_span_excludes_idle_and_truncated_frames(monkeypatch, caplog):
  clock = iter([10., 10.250, 15., 15.005, 18., 19., 21.])
  monkeypatch.setattr(navdy_protocol, "monotonic", lambda: next(clock))
  monkeypatch.setattr(bridge, "monotonic", lambda: 0.)
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  raw = encode_frame(COMMAND.guidance, b"private")
  stream = BytesIO(raw + raw + encode_frame(COMMAND.route, b"route") + raw[:-1])
  for _ in range(3):
    frame = read_frame(stream, on_payload_read=session.record_payload_read)
    assert frame is not None
    session.stats.relay_rx_bytes += len(frame[1])
  with pytest.raises(EOFError):
    read_frame(stream, on_payload_read=session.record_payload_read)
  assert list(session.stats.slow_reads) == [(10.25, 0.25)]
  with caplog.at_level("INFO", logger=bridge.LOG.name):
    session.report_traffic(30.)
  assert caplog.messages[-1].endswith("bt_end_s=30.000 bt_reads_ms=19750/250")
  assert "private" not in caplog.text and not session.stats.slow_reads
  for index in range(100):
    session.record_payload_read(COMMAND.guidance, index, index + 0.125)
  assert len(session.stats.slow_reads) == bridge.RELAY.read_history
  assert session.stats.slow_reads[-1] == (99.125, 0.125)


def test_bridge_reports_windowed_cpu_and_image_bytes_even_with_only_ignored_traffic(monkeypatch, caplog):
  clock = iter([0., 10., 30., 31.])
  cpu = iter([5., 5.3, 5.4])
  monkeypatch.setattr(bridge, "monotonic", lambda: next(clock))
  monkeypatch.setattr(bridge, "process_time", lambda: next(cpu))
  session = bridge.NavdySession(Mock(), ("127.0.0.1", WIRE.port))
  with caplog.at_level("INFO", logger=bridge.LOG.name):
    session.record_discard(0x0B, 100)
    session.record_discard(0x16, 40)
    session.record_discard(0x0B, 25)
    session.report_traffic(32., final=True)
  assert [msg for msg in caplog.messages if "[NAVDY BRIDGE PERF]" in msg] == [
    "[NAVDY BRIDGE PERF] window_s=30.00 relay_rx_bytes=0 ignored_rx_bytes=140 image_rx_bytes=100 coalesced=0 queue_peak=0 cpu_pct=1.00 guidance_saved_bytes=0",
    "[NAVDY BRIDGE PERF] window_s=2.00 relay_rx_bytes=0 ignored_rx_bytes=25 image_rx_bytes=25 coalesced=0 queue_peak=0 cpu_pct=5.00 guidance_saved_bytes=0",
  ]


def test_chunked_route_uses_the_same_wire_format_and_size_limit(monkeypatch):
  monkeypatch.setattr(bridge, "RELAY", replace(bridge.RELAY, send_chunk_bytes=3))
  monkeypatch.setattr(navdy_protocol, "WIRE", replace(navdy_protocol.WIRE, max_frame_size=8))
  conn = Mock()
  point = WIRE.route_point.pack(37., 127.)
  bridge.send_frame(conn, COMMAND.route, point)
  assert b"".join(args[0] for args, _ in conn.sendall.call_args_list) == struct.pack("!HIff", 0x14, 8, 37., 127.)
  conn.reset_mock()
  with pytest.raises(ValueError):
    bridge.send_frame(conn, COMMAND.route, point + point)
  conn.sendall.assert_not_called()


def test_phone_stop_finishes_writes_once_and_drains_a_late_offer_in_tcp_worker(monkeypatch):
  monkeypatch.setattr(bridge, "monotonic", lambda: 0.)
  conn = Mock()
  endpoint = ("127.0.0.1", 1234)
  conn.getpeername.return_value = endpoint
  session = bridge.NavdySession(Mock(), endpoint)
  offer = LIVE.offer.pack(LIVE.magic, bytes(16))
  conn.recv.side_effect = [offer[:2], offer[2:], b""]

  def stop(link, peer):
    session.stop()
    session.stop()
    conn.recv.assert_not_called()

  monkeypatch.setattr(session, "_send_pending", stop)
  session.send_frames(conn, endpoint)
  conn.shutdown.assert_called_once_with(socket.SHUT_WR)
  assert [call.args[0] for call in conn.recv.call_args_list] == [len(offer) + 1, len(offer) - 1, 1]
  assert [call.args[0] for call in conn.settimeout.call_args_list] == [bridge.RELAY.close_timeout_s] * 3
  assert session.tcp_socket is None and session.stopped


def test_late_offer_cannot_extend_close_deadline(monkeypatch):
  now = 0.
  monkeypatch.setattr(bridge, "monotonic", lambda: now)
  conn = Mock()
  endpoint = ("127.0.0.1", 1234)
  conn.getpeername.return_value = endpoint
  session = bridge.NavdySession(Mock(), endpoint)
  monkeypatch.setattr(session, "_send_pending", lambda link, peer: None)

  def slow_read(size):
    nonlocal now
    now += bridge.RELAY.close_timeout_s
    return b"B"

  conn.recv.side_effect = slow_read
  session.send_frames(conn, endpoint)
  conn.shutdown.assert_called_once_with(socket.SHUT_WR)
  conn.recv.assert_called_once()
  assert session.tcp_socket is None


def test_bridge_keeps_phone_connected_until_cluster_discovers_or_changes_comma(tmp_path, monkeypatch):
  monkeypatch.setattr(bridge, "RELAY", replace(bridge.RELAY, heartbeat_s=0.05, retry_s=0.01))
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
  monkeypatch.setattr(bridge, "RELAY", replace(bridge.RELAY, heartbeat_s=0.05, retry_s=0.01))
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
        full = json.dumps({"rgData": {"eRgStatus": 1, "nGoPosDist": 5263, "naviType": 1, "unused": "x" * 8192,
                                      "stGuidePoint": {"nTBTTurnType": 117, "nTBTDist": 163, "szTBTMainText": "지하차도 진입"}}}).encode()
        phone.sendall(encode_frame(COMMAND.guidance, full))
        command, small = next_data(stream)
        assert command == COMMAND.guidance and len(small) < 256
        assert decode_guidance(small) == decode_guidance(full)
        assert decode_guidance(small).guide_hint == 73
        assert session.stats.guidance_saved_bytes == len(full) - len(small)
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

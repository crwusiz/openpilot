from dataclasses import replace
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

from openpilot.common.testing import mutable_stub, stub
from openpilot.common.constants import UnitConverter


REAR_CAMERA_TYPES = (75, 76, 86, 87, 88, 89)


def load_navi_controller():
  cereal = ModuleType("openpilot.cereal")
  cereal.messaging = mutable_stub(sub_sock=lambda service, **kwargs: None)
  realtime = ModuleType("openpilot.common.realtime")
  realtime.Ratekeeper = type("Ratekeeper", (), {})
  stubs = {
    "openpilot.cereal": cereal,
    "openpilot.common.realtime": realtime,
    "fcntl": ModuleType("fcntl"),
  }
  with patch.dict(sys.modules, stubs):
    path = Path(__file__).resolve().parents[1] / "navi_controller.py"
    spec = spec_from_file_location("_navi_controller_under_test", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


navi_controller = load_navi_controller()


@pytest.fixture
def limiter(monkeypatch):
  conv = UnitConverter.__new__(UnitConverter)
  conv.is_metric = True
  monkeypatch.setattr(navi_controller, "UnitConverter", lambda: conv)
  return navi_controller.SpeedLimiter()


def make_navi_data(cam_type, *, distance=600, is_highway=False, rear=False):
  data = mutable_stub(
    active=1,
    roadLimitSpeed=70,
    isHighway=is_highway,
    camType=cam_type,
    camLimitSpeedLeftDist=distance,
    camLimitSpeed=70,
    sectionLimitSpeed=0,
    sectionLeftDist=0,
    sectionAvgSpeed=0,
    sectionAdjustSpeed=False,
    camSpeedFactor=1.0,
    currentRoadName="금벽로",
  )
  if rear:
    data.camRearHoldDist = 87.5
    data.camDistanceAge = 0.25
    data.camDistanceId = 1234567890123456
    data.camLimitSpeedLeftDistPrecise = float(distance)
  return data


def test_speed_limiter_receives_only_latest_navigation_state(monkeypatch, tmp_path):
  monkeypatch.setattr(navi_controller.time, 'monotonic_ns', lambda: 100_000_000_000)
  active = make_navi_data(20, distance=50)
  active.camLimitSpeed = 30
  inactive = stub(active=0)
  messaging = stub(
    sub_sock=MagicMock(return_value=object()),
    recv_one_or_none=MagicMock(side_effect=[stub(naviData=active, logMonoTime=100_000_000_000, valid=True),
                                None, stub(naviData=inactive, logMonoTime=100_000_000_000, valid=True)]),
  )
  debug_path = tmp_path / 'navi_debug.log'
  conv = UnitConverter.__new__(UnitConverter)
  conv.is_metric = True
  monkeypatch.setattr(navi_controller, 'UnitConverter', lambda: conv)
  monkeypatch.setattr(navi_controller, 'messaging', messaging)
  monkeypatch.setattr(navi_controller, 'DEBUG', replace(navi_controller.DEBUG, log_path=str(debug_path)))

  with navi_controller.navi_debug_logging():
    limiter = navi_controller.SpeedLimiter()
    messaging.sub_sock.assert_called_once_with('naviData', conflate=True)
    limiter.recv()
    limiter.get_max_speed(40)
    assert limiter.get_in_school_zone()
    limiter.recv()
    assert limiter.naviData is active
    limiter.recv()
    assert limiter.naviData is inactive
    assert not limiter.get_in_school_zone()
    assert messaging.recv_one_or_none.call_count == 3

  assert 'first naviData received' in debug_path.read_text()


@pytest.mark.parametrize("delivery", ["no_message", "queued_old_message", "receive_error", "invalid_message"])
def test_stale_publisher_releases_cached_limits_and_recovers(limiter, monkeypatch, delivery):
  now = 100.0
  monkeypatch.setattr(navi_controller.time, "monotonic_ns", lambda: int(now * 1e9))
  active = make_navi_data(20, distance=50)
  active.camLimitSpeed = 30
  frame = mutable_stub(valid=True, logMonoTime=100_000_000_000, naviData=active)
  recv = MagicMock(return_value=frame)
  monkeypatch.setattr(navi_controller.messaging, "recv_one_or_none", recv, raising=False)
  limiter.recv()
  limiter.get_max_speed(40)
  assert limiter.get_in_school_zone()

  if delivery == "invalid_message":
    frame.valid = False
  else:
    now += navi_controller.UDP.timeout_s + 0.1
    if delivery == "no_message":
      recv.return_value = None
    elif delivery == "receive_error":
      recv.side_effect = OSError()
  limiter.recv()
  assert limiter.get_active() == limiter.get_road_limit_speed() == 0
  assert not limiter.get_in_school_zone()
  assert not limiter.cam_decel

  recv.side_effect = None
  recv.return_value = stub(valid=True, logMonoTime=int(now * 1e9), naviData=active)
  limiter.recv()
  assert limiter.get_active() == 1
  assert limiter.get_road_limit_speed() == 70


@pytest.mark.parametrize("distance,speed", [(0, 0), (202, 0), (0, 30), (202, 9), (202, 101)])
def test_invalid_school_start_does_not_enter_zone(limiter, distance, speed, caplog):
  limiter.naviData = make_navi_data(20, distance=distance)
  limiter.naviData.camLimitSpeed = speed
  with caplog.at_level("INFO", logger="navi"):
    limiter.get_max_speed(30)
  assert not limiter.get_in_school_zone()
  assert "school zone ENTER" not in caplog.text


@pytest.mark.parametrize("speed,is_highway", [(10, False), (30, False), (100, False), (120, True)])
def test_valid_school_start_enters_and_keeps_zone_after_passing(limiter, speed, is_highway):
  limiter.naviData = make_navi_data(20, distance=50, is_highway=is_highway)
  limiter.naviData.camLimitSpeed = speed
  limiter.get_max_speed(30)
  assert limiter.get_in_school_zone()

  # Passing the start marker must not end a legitimate school zone.
  limiter.naviData.camLimitSpeed = 0
  limiter.naviData.camLimitSpeedLeftDist = 0
  limiter.get_max_speed(30)
  assert limiter.get_in_school_zone()

  limiter.naviData.camType = 21
  limiter.get_max_speed(30)
  assert not limiter.get_in_school_zone()


def test_school_zone_keeps_limit_through_expiry_and_unnamed_speed_bump(limiter):
  limiter.naviData = make_navi_data(20, distance=15)
  limiter.naviData.camLimitSpeed = 30
  limiter.get_max_speed(34)
  assert limiter.get_school_zone_limit_speed() == 30

  limiter.naviData.camLimitSpeed = 0
  limiter.naviData.camLimitSpeedLeftDist = 0
  limiter.get_max_speed(35)
  assert limiter.get_school_zone_limit_speed() == 30

  limiter.naviData = make_navi_data(22, distance=17)
  limiter.naviData.camLimitSpeed = 30
  limiter.naviData.currentRoadName = ""
  limiter.get_max_speed(35)
  assert limiter.get_in_school_zone()
  assert limiter.get_school_zone_limit_speed() == 30

  limiter.naviData = make_navi_data(0, distance=0)
  limiter.naviData.currentRoadName = "다음 도로"
  limiter.get_max_speed(35)
  assert not limiter.get_in_school_zone()
  assert limiter.get_school_zone_limit_speed() == 0


def test_expired_school_start_cannot_reenter_after_road_change(limiter, caplog):
  # 11/6 09:04:18.818: road change exits the zone; an expired type 20
  # must not enter it again on the next control frame (limit=0, distance=0).
  limiter.naviData = make_navi_data(20, distance=202)
  limiter.naviData.camLimitSpeed = 30
  limiter.naviData.currentRoadName = "지족로"
  with caplog.at_level("INFO", logger="navi"):
    limiter.get_max_speed(30)
    assert limiter.get_in_school_zone()
    limiter.naviData.camLimitSpeed = 0
    limiter.naviData.camLimitSpeedLeftDist = 0
    limiter.naviData.currentRoadName = "반석서로"
    for _ in range(3):
      limiter.get_max_speed(30)
      assert not limiter.get_in_school_zone()
  assert caplog.text.count("school zone ENTER") == 1

  # A later fresh start on the new road still enters normally.
  limiter.naviData.camLimitSpeed = 30
  limiter.naviData.camLimitSpeedLeftDist = 150
  limiter.get_max_speed(30)
  assert limiter.get_in_school_zone()


def test_new_school_zone_on_different_road_keeps_first_entry(limiter, caplog):
  # 11/10 18:47:19.950: a new start marker was immediately forced out by
  # the road name retained from the previous navigation limit.
  limiter.naviData = make_navi_data(1, distance=100)
  limiter.naviData.currentRoadName = "이전 도로"
  limiter.get_max_speed(80)
  assert limiter.cam_decel

  limiter.naviData = make_navi_data(20, distance=50)
  limiter.naviData.camLimitSpeed = 30
  limiter.naviData.currentRoadName = "동서대로"
  with caplog.at_level("DEBUG", logger="navi"):
    assert limiter.get_max_speed(40) == (40.0, True)
    assert limiter.get_in_school_zone()
    assert limiter.started_speed == 40
    for _ in range(3):
      limiter.get_max_speed(40)
      assert limiter.get_in_school_zone()

  assert caplog.text.count("school zone ENTER") == 1
  assert "school zone FORCED EXIT" not in caplog.text
  assert "decel reset (road changed)" in caplog.text


@pytest.mark.parametrize("new_road,new_cam_type", [("다음 도로", 20), ("금벽로", 22)])
def test_existing_school_zone_still_exits_on_road_or_camera_change(limiter, new_road, new_cam_type):
  limiter.naviData = make_navi_data(20, distance=50)
  limiter.get_max_speed(40)
  assert limiter.get_in_school_zone()

  limiter.naviData.currentRoadName = new_road
  limiter.naviData.camType = new_cam_type
  limiter.get_max_speed(40)
  assert not limiter.get_in_school_zone()


@pytest.mark.parametrize("active", [1, 2])
def test_nmirror_511_uses_the_reported_kph_with_or_without_a_route(monkeypatch, active):
  # Build 511 already emits the TMAP limit in km/h when route guidance is off as well.
  packet = {"active": active, "road_limit": {"road_limit_speed": 110, "is_highway": True}}
  sock = stub(recvfrom=lambda size: (json.dumps(packet).encode(), ("192.0.2.1", 12345)))
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  server = navi_controller.NaviServer(start_broadcast=False)
  assert server.udp_recv(sock) and server.active == active
  assert server.get_limit_val("road_limit_speed", 0) == 110
  assert server.get_limit_val("is_highway", False)


@pytest.mark.parametrize("cam_type", REAR_CAMERA_TYPES)
def test_udp_accepts_rear_camera_payload(monkeypatch, cam_type):
  road_limit = {
    "road_limit_speed": 70,
    "cam_type": cam_type,
    "cam_limit_speed": 70,
    "cam_limit_speed_left_dist": 600,
  }
  payload = json.dumps({"active": 1, "road_limit": road_limit}).encode()
  remote_addr = ("192.0.2.1", 12345)
  sock = stub(recvfrom=lambda size: (payload, remote_addr))
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  server = navi_controller.NaviServer(start_broadcast=False)

  assert server.udp_recv(sock)
  assert server.active == 1
  assert server.get_limit_val("cam_type", 0) == cam_type
  assert server.get_limit_val("cam_limit_speed", 0) == 70
  assert server.get_limit_val("cam_limit_speed_left_dist", 0) == 600


def test_udp_logs_distinct_and_periodic_road_limit_snapshots(monkeypatch):
  server = navi_controller.NaviServer(start_broadcast=False)
  addr = ("192.0.2.1", 20000)
  road = {"road_limit_speed": 70, "cam_limit_speed_left_dist": 520}
  closer_road = {**road, "cam_limit_speed_left_dist": 510}
  sock = MagicMock()
  now = 100.0
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  monkeypatch.setattr(navi_controller.time, "monotonic", lambda: now)

  with patch.object(navi_controller.log, "debug") as debug:
    for now, snapshot, remote, log_count in (
      (100.000, road, addr, 1),
      (100.005, road, addr, 1),
      (100.250, road, addr, 1),
      (100.999, road, addr, 1),
      (101.000, road, addr, 2),
      (101.005, closer_road, addr, 3),
      (101.010, closer_road, (addr[0], addr[1] + 1), 4),
    ):
      sock.recvfrom.return_value = (json.dumps({"active": 1, "road_limit": snapshot}).encode(), remote)
      assert server.udp_recv(sock)
      assert server.last_updated == now
      assert server.json_road_limit == snapshot
      assert debug.call_count == log_count
    debug.assert_called_with("[3843 RECV] %s", closer_road)


def test_udp_diagnostics_report_schema_rejections_and_link_gap(monkeypatch, caplog):
  server = navi_controller.NaviServer(start_broadcast=False)
  sock = MagicMock()
  now = 100.0
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  monkeypatch.setattr(navi_controller.time, "monotonic", lambda: now)
  caplog.set_level("DEBUG", logger="navi")

  def receive(payload):
    wire_data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    sock.recvfrom.return_value = wire_data, ("192.0.2.1", 20000)
    server.udp_recv(sock)

  def report():
    server.check()
    server.log_udp_diagnostics(
      now, connected=server.remote_addr is not None, road_present=server.json_road_limit is not None,
      road_at=server.last_updated, heartbeat_at=server.last_updated_active,
      source_age=None, source_expired=False, active=server.active,
    )
    return [r.message for r in caplog.records if r.message.startswith("[NAVI UDP]")]

  receive({"active": 1, "road_limit": {"cam_distance_id": 25, "cam_distance_age": 0.5, "detail": "private data"},
           "additional_field": "private text"})
  initial, = report()
  assert "event=started accepted=1 heartbeat=1 road_limit=1" in initial
  assert "source_age_packets=1 source_id_packets=1 extra_root_fields=1 extra_road_fields=1" in initial
  assert all(text not in initial for text in ("private data", "private text", "192.0.2.1", "additional_field"))

  now = 101.0
  receive({"active": 1, "road_limit": {"cam_distance_id": 24}})
  receive({"active": "bad"})
  receive({"active": 1, "road_limit": {}})
  receive(b"{" * navi_controller.UDP.buffer_size)
  assert report() == [initial]

  now = 105.0
  _, summary = report()
  assert "event=sample accepted=1 heartbeat=1 road_limit=1 empty_road_limit=1" in summary
  assert "at_buffer_limit=1 rejected=3 reject_reasons=invalid_active:1,invalid_json:1,reordered:1" in summary

  now = 108.0
  _, _, gap = report()
  assert "event=gap" in gap
  assert "connected=0 road_present=0 road_age_s=7.00 heartbeat_age_s=7.00" in gap
  assert "published_active=0" in gap

  now = 109.0
  assert len(report()) == 3
  receive({"active": 2, "road_limit": {"road_limit_speed": 80}})
  _, _, _, recovered = report()
  assert "event=recovered accepted=1" in recovered
  assert "connected=1 road_present=1 road_age_s=0.00" in recovered
  assert "published_active=2" in recovered


def test_rlog_distinguishes_inactive_heartbeat_from_contact_loss(monkeypatch):
  transitions = []
  server = navi_controller.NaviServer(start_broadcast=False, transition_log=transitions.append)
  sock = MagicMock()
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))

  def report(now, active=None):
    monkeypatch.setattr(navi_controller.time, "monotonic", lambda: now)
    if active is not None:
      payload = {"active": active, "road_limit": {"current_road_name": "private"} if active else {}}
      sock.recvfrom.return_value = (json.dumps(payload).encode(), ("192.0.2.1", 20000))
      assert server.udp_recv(sock)
    server.check()
    server.log_udp_diagnostics(
      now, connected=server.remote_addr is not None, road_present=server.json_road_limit is not None,
      road_at=server.last_updated, heartbeat_at=server.last_updated_active,
      source_age=None, source_expired=False, active=server.active,
    )

  report(100, 1)
  report(101, 2)  # Still active.
  report(103, 0)
  report(104, 0)
  report(108, 0)  # A periodic summary is file-only.
  report(115)
  start, stopped, gap = transitions
  assert "event=started" in start
  assert "event=active_changed" in stopped and "connected=1" in stopped
  assert "published_active=0 inactive_heartbeat=1" in stopped
  assert "event=gap" in gap and "connected=0" in gap and "inactive_heartbeat=0" in gap
  assert all("private" not in line and "192.0.2.1" not in line for line in transitions)


def test_target_speed_logs_new_deceleration_immediately(limiter, monkeypatch, caplog):
  limiter.naviData = make_navi_data(75, distance=399)
  monotonic = MagicMock()
  monkeypatch.setattr(navi_controller.time, "monotonic", monotonic)
  caplog.set_level("DEBUG", logger="navi")

  for now, distance, new_zone, log_count in (
    (100.000, 399, True, 1),
    (100.250, 394, False, 1),
    (101.000, 380, False, 2),
    (101.125, 0, False, 2),
    (101.250, 399, True, 3),
  ):
    monotonic.return_value = now
    limiter.naviData.camLimitSpeedLeftDist = distance
    _, is_limit_zone = limiter.get_max_speed(80)
    assert is_limit_zone is new_zone
    target_logs = [record.message for record in caplog.records if " target_speed=" in record.message]
    assert len(target_logs) == log_count

  assert "is_limit_zone=True" in target_logs[-1]


@pytest.mark.parametrize("cam_type", REAR_CAMERA_TYPES)
@pytest.mark.parametrize("is_highway", [False, True])
def test_rear_camera_decelerates_and_releases(limiter, cam_type, is_highway, caplog):
  limiter.naviData = make_navi_data(cam_type, is_highway=is_highway)

  with caplog.at_level("DEBUG", logger="navi"):
    assert limiter.get_camera_limit_active()
    assert limiter.get_max_speed(80) == (0, False)
    assert not limiter.cam_decel

    limiter.naviData.camLimitSpeedLeftDist = 399
    target, is_limit_zone = limiter.get_max_speed(80)
    assert 70 < target <= 80
    assert is_limit_zone
    assert limiter.cam_decel

    previous_target = target
    for distance in (350, 300, 250, 200, 150, 100, 80):
      limiter.naviData.camLimitSpeedLeftDist = distance
      target, is_limit_zone = limiter.get_max_speed(80)
      assert 70 <= target <= previous_target
      assert not is_limit_zone
      assert limiter.cam_decel
      previous_target = target
    assert target == 70

    limiter.naviData.camLimitSpeedLeftDist = 0
    assert not limiter.get_camera_limit_active()
    assert limiter.get_max_speed(80) == (0, False)
    assert not limiter.cam_decel

  assert f"rear camera event: cam_type={cam_type}" in caplog.text


@pytest.mark.parametrize("cam_type", REAR_CAMERA_TYPES)
@pytest.mark.parametrize("speed,distance", [(0, 100), (70, 0)])
def test_rear_camera_requires_speed_and_distance(limiter, cam_type, speed, distance):
  limiter.naviData = make_navi_data(cam_type, distance=distance)
  limiter.naviData.camLimitSpeed = speed

  assert not limiter.get_camera_limit_active()
  assert limiter.get_max_speed(80) == (0, False)
  assert not limiter.cam_decel


@pytest.mark.parametrize("cam_type", REAR_CAMERA_TYPES)
def test_rear_camera_holds_through_exact_boundary(limiter, cam_type):
  limiter.naviData = make_navi_data(cam_type, distance=399, rear=True)
  target, first_event = limiter.get_max_speed(80)
  assert 70 < target <= 80
  assert first_event
  started_distance = limiter.started_dist

  for distance in (350.0, 300.5, 250.0, 200.0, 170.25, 100.0, 1.5, 0.0, -0.9, -10.0, -87.5):
    limiter.naviData.camLimitSpeedLeftDist = int(distance)
    limiter.naviData.camLimitSpeedLeftDistPrecise = distance
    limiter.naviData.camDistanceId += 1
    assert limiter.get_camera_limit_active()
    target, first_event = limiter.get_max_speed(80)
    assert 70 <= target <= 80
    assert not first_event
    assert limiter.cam_decel
    assert limiter.started_dist == started_distance
    if distance <= 170.25:
      assert target == 70

  # The precise value must release the camera even though Int16 truncation
  # still places -87.5001 inside the 87.5 m hold range.
  limiter.naviData.camLimitSpeedLeftDist = -87
  limiter.naviData.camLimitSpeedLeftDistPrecise = -87.5001
  assert not limiter.get_camera_limit_active()
  assert limiter.get_max_speed(80) == (0, False)
  assert not limiter.cam_decel


@pytest.mark.parametrize("cam_type", REAR_CAMERA_TYPES)
@pytest.mark.parametrize("distance", [0.0, -10.0])
def test_rear_camera_can_enter_hold_after_first_received_message(limiter, cam_type, distance):
  limiter.naviData = make_navi_data(cam_type, distance=distance, rear=True)
  assert limiter.get_camera_limit_active()
  assert limiter.get_max_speed(80) == (70, True)
  assert limiter.cam_decel


@pytest.mark.parametrize("age", [3.0, 3.01])
@pytest.mark.parametrize("distance", [100.0, 0.0, -10.0])
def test_expired_rear_camera_releases_even_with_new_udp_messages(limiter, age, distance):
  limiter.naviData = make_navi_data(75, distance=100, rear=True)
  assert limiter.get_max_speed(80) == (70, True)
  limiter.naviData.camLimitSpeedLeftDist = int(distance)
  limiter.naviData.camLimitSpeedLeftDistPrecise = distance
  limiter.naviData.camDistanceAge = age
  assert not limiter.get_camera_limit_active()
  assert limiter.get_max_speed(80) == (0, False)
  assert not limiter.cam_decel


def test_rear_hold_releases_to_ongoing_section_limit(limiter):
  limiter.naviData = make_navi_data(87, distance=-10, rear=True)
  limiter.naviData.sectionLimitSpeed = 60
  limiter.naviData.sectionLeftDist = 1000
  assert limiter.get_max_speed(80) == (70, True)
  limiter.naviData.camLimitSpeedLeftDist = -87
  limiter.naviData.camLimitSpeedLeftDistPrecise = -87.5001
  assert limiter.get_camera_limit_active()  # The independent section remains.
  assert limiter.get_max_speed(80) == (60, True)
  assert not limiter.cam_decel
  assert limiter.sec_decel


def test_new_camera_far_ahead_releases_previous_rear_hold_deceleration(limiter):
  limiter.naviData = make_navi_data(75, distance=-20.0, rear=True)
  assert limiter.get_max_speed(80) == (70, True)
  assert limiter.cam_decel
  limiter.naviData.camDistanceId += 1
  limiter.naviData.camLimitSpeedLeftDist = 600
  limiter.naviData.camLimitSpeedLeftDistPrecise = 600.0
  assert limiter.get_camera_limit_active()
  assert limiter.get_max_speed(80) == (0, False)
  assert not limiter.cam_decel


@pytest.mark.parametrize("cam_type", [2, 86, 88])
def test_section_start_camera_keeps_approach_deceleration(limiter, cam_type):
  limiter.naviData = make_navi_data(cam_type, distance=399, rear=cam_type != 2)
  limiter.naviData.sectionLimitSpeed = 70
  limiter.naviData.sectionLeftDist = 2000
  target, first_event = limiter.get_max_speed(80)
  assert 70 < target <= 80
  assert first_event
  assert limiter.cam_decel


@pytest.mark.parametrize("distance", [27, 60])
@pytest.mark.parametrize("cluster_speed", [0.0, 0.1])
def test_stopped_camera_distance_rounding_keeps_existing_approach(limiter, distance, cluster_speed):
  # The 10/23 log toggles 27/26 m and 60/59 m while the vehicle stops.
  limiter.naviData = make_navi_data(1, distance=399)
  limiter.naviData.camLimitSpeed = 60
  assert limiter.get_max_speed(80)[1]
  for approach_distance in (300, 200, 100, distance):
    limiter.naviData.camLimitSpeedLeftDist = approach_distance
    assert not limiter.get_max_speed(80)[1]
  started_dist, started_speed = limiter.started_dist, limiter.started_speed

  for rounded_distance in (distance, distance - 1, distance, distance - 1):
    limiter.naviData.camLimitSpeedLeftDist = rounded_distance
    assert not limiter.get_max_speed(cluster_speed)[1]
    assert limiter.cam_decel
    assert (limiter.started_dist, limiter.started_speed) == (started_dist, started_speed)


def test_stopped_camera_larger_distance_jump_starts_new_approach(limiter):
  limiter.naviData = make_navi_data(1, distance=27)
  assert limiter.get_max_speed(80)[1]

  limiter.naviData.camLimitSpeedLeftDist = 25
  assert limiter.get_max_speed(0) == (70, True)
  assert limiter.started_dist == 25
  assert limiter.started_speed == 0


def test_rear_udp_preserves_fractional_distance_and_large_sample_id(monkeypatch):
  road_limit = {
    "road_limit_speed": 70,
    "cam_type": 75,
    "cam_limit_speed": 70,
    "cam_limit_speed_left_dist": -0.9,
    "cam_rear_hold_dist": 87.5,
    "cam_distance_age": 0.25,
    "cam_distance_id": 9223372036854775807,
  }
  payload = json.dumps({"active": 1, "road_limit": road_limit}).encode()
  sock = stub(recvfrom=lambda size: (payload, ("192.0.2.1", 12345)))
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  server = navi_controller.NaviServer(start_broadcast=False)
  assert server.udp_recv(sock)
  assert server.get_json_val(server.json_road_limit, "cam_limit_speed_left_dist", 0) == -0.9
  assert server.get_limit_val("cam_rear_hold_dist", 0) == 87.5
  assert server.get_limit_val("cam_distance_age", 0) == 0.25
  assert server.get_limit_val("cam_distance_id", 0) == 9223372036854775807


@pytest.mark.parametrize("key", ["cam_rear_hold_dist", "cam_distance_age"])
@pytest.mark.parametrize("value", [-0.1, float("nan"), float("inf"), -float("inf"), True, "0.25", None])
def test_rear_metadata_rejects_invalid_float_values(key, value):
  assert not navi_controller.NaviServer._valid_road_limit({key: value})


@pytest.mark.parametrize("key", ["cam_rear_hold_dist", "cam_distance_age"])
@pytest.mark.parametrize("value", [0, 0.0, 0.25, 87.5])
def test_rear_metadata_accepts_finite_nonnegative_values(key, value):
  assert navi_controller.NaviServer._valid_road_limit({key: value})


@pytest.mark.parametrize("value", [-1, 2 ** 63, 1.0, 1.5, True, "123", None, float("nan"), float("inf")])
def test_source_sample_id_rejects_non_int64_values(value):
  assert not navi_controller.NaviServer._valid_road_limit({"cam_distance_id": value})


@pytest.mark.parametrize("value", [0, 1, 32768, 2 ** 53 + 1, 2 ** 63 - 1])
def test_source_sample_id_accepts_exact_nonnegative_int64(value):
  assert navi_controller.NaviServer._valid_road_limit({"cam_distance_id": value})


def test_invalid_rear_update_leaves_last_accepted_data_unchanged(monkeypatch):
  server = navi_controller.NaviServer(start_broadcast=False)
  previous = {"cam_type": 75, "cam_limit_speed": 70, "cam_limit_speed_left_dist": 100}
  server.json_road_limit = previous
  server.active = 1
  server.last_updated = 100.0
  payload = json.dumps({"active": 0, "road_limit": {"cam_distance_id": 2 ** 63}}).encode()
  sock = stub(recvfrom=lambda size: (payload, ("192.0.2.1", 12345)))
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  server.udp_recv(sock)
  assert server.json_road_limit is previous
  assert server.active == 1
  assert server.last_updated == 100.0


def test_road_name_must_be_utf8_text():
  assert navi_controller.NaviServer._valid_road_limit({"current_road_name": "금벽로 🚦"})
  assert not navi_controller.NaviServer._valid_road_limit({"current_road_name": "\ud800"})


def test_sdp_advertises_rear_capable_protocol():
  server = navi_controller.NaviServer(start_broadcast=False)
  server.remote_addr = ("192.0.2.1", 12345)
  sock = MagicMock()
  server.send_sdp(sock)
  sock.sendto.assert_called_once_with(b"EON:ROAD_LIMIT_SERVICE:v2", ("192.0.2.1", navi_controller.UDP.broadcast_port))


@pytest.mark.parametrize("payload", [
  {"traffic_signal": []}, {"traffic_signal": {"isRedLightOn": "yes"}},
  {"traffic_signal": {"redLightRemainTime": 32768}}, {"traffic_signal": {"distance": 10.5}},
])
def test_rejected_packet_preserves_navigation_session(monkeypatch, payload):
  server = navi_controller.NaviServer(start_broadcast=False)
  sock = MagicMock()
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  previous = {"active": 1, "road_limit": {"cam_distance_id": 42}, "traffic_signal": {"isGreenLightOn": True}}
  peer = ("192.0.2.1", 10000)
  sock.recvfrom.return_value = json.dumps(previous).encode(), peer
  assert server.udp_recv(sock)
  sock.recvfrom.return_value = json.dumps({"active": 0, **payload}).encode(), ("192.0.2.2", 10001)
  assert not server.udp_recv(sock)
  assert server.active == 1
  assert server.remote_addr == peer
  assert server.source_generation == 1
  assert server.last_camera_source_id == 42
  assert server.json_traffic_signal == previous["traffic_signal"]
  assert server.json_road_limit == previous["road_limit"]
  sock.sendto.assert_not_called()


@pytest.mark.parametrize("field", ["cmd", "echo_cmd", "echo", "unknown"])
def test_unknown_field_is_ignored_with_or_without_navigation(monkeypatch, field):
  server = navi_controller.NaviServer(start_broadcast=False)
  sock = MagicMock()
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  peer = ("192.0.2.1", 10000)
  signal = {"isRedLightOn": True}
  extra = {field: "unused"}
  sock.recvfrom.side_effect = [
    (json.dumps({"traffic_signal": signal, **extra}).encode(), peer),
    (json.dumps(extra).encode(), ("192.0.2.2", 10001)),
  ]

  assert server.udp_recv(sock)
  assert not server.udp_recv(sock)
  assert server.remote_addr == peer
  assert server.json_traffic_signal == signal
  assert server.source_generation == 1
  sock.sendto.assert_not_called()


@pytest.mark.parametrize("handoff", ["new_peer", "expired_heartbeat"])
def test_separate_traffic_updates_and_peer_handoff(monkeypatch, handoff):
  server = navi_controller.NaviServer(start_broadcast=False)
  sock = MagicMock()
  peer = ("192.0.2.1", 10000)
  now = 100.0
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  monkeypatch.setattr(navi_controller.time, "monotonic", lambda: now)

  def receive(packet):
    sock.recvfrom.return_value = json.dumps(packet).encode(), peer
    assert server.udp_recv(sock)

  signal = {"isRedLightOn": True, "redLightRemainTime": 4.0}
  receive({"active": 1, "traffic_signal": signal})
  server.check()
  assert server.json_traffic_signal == signal
  now += 4.
  receive({"active": 1, "road_limit": {"road_limit_speed": 80}})
  now += 3.
  server.check()
  assert server.json_traffic_signal is None
  assert server.get_limit_val("road_limit_speed") == 80
  receive({"traffic_signal": signal})
  if handoff == "new_peer":
    peer = ("192.0.2.2", 10001)
  else:
    now += 2.
    receive({"road_limit": {"road_limit_speed": 80}})
    now += 2.  # Heartbeat expired, but the previous session's road data is still recent.
  receive({"active": 1})
  assert server.json_road_limit is None
  assert server.json_traffic_signal is None


def test_broadcast_advertises_rear_capable_protocol(monkeypatch):
  sock = MagicMock()
  sock.__enter__.return_value = sock
  monkeypatch.setattr(navi_controller.socket, "socket", lambda *args: sock)
  monkeypatch.setattr(navi_controller, "terminate_flag", stub(is_set=MagicMock(side_effect=[False, True])))
  monkeypatch.setattr(navi_controller.time, "sleep", lambda seconds: None)
  server = navi_controller.NaviServer(start_broadcast=False)
  monkeypatch.setattr(server, "get_broadcast_address", lambda: "192.0.2.100")
  server.broadcast_thread()
  assert sock.sendto.call_count == 254
  assert all(call.args[0] == b"EON:ROAD_LIMIT_SERVICE:v2" for call in sock.sendto.call_args_list)
  assert sock.sendto.call_args_list[0].args[1] == ("192.0.2.1", navi_controller.UDP.broadcast_port)
  assert sock.sendto.call_args_list[-1].args[1] == ("192.0.2.254", navi_controller.UDP.broadcast_port)


def run_publisher(monkeypatch, road_limit, *, frames=6, after_frame=None):
  """Run the production publishing loop against deterministic message/socket fakes."""
  now = [100.0]
  stop = [False]
  published = []

  class FakeSubMaster:
    updated = {"carState": True}

    def __init__(self, services):
      assert services == ["carState"]

    def update(self, timeout):
      pass

    def __getitem__(self, service):
      assert service == "carState"
      return stub(vEgo=20.0)

  class FakeMessage:
    def __init__(self):
      self.naviData = mutable_stub()

    def to_bytes(self):
      return self.naviData

  class FakeRatekeeper:
    def __init__(self, rate, **kwargs):
      assert rate == 10

    def keep_time(self):
      now[0] += 0.5
      if after_frame is not None:
        after_frame(server, len(published), now[0])
      stop[0] = len(published) >= frames

  monkeypatch.setattr(navi_controller, "terminate_flag", stub(is_set=lambda: stop[0]))
  monkeypatch.setattr(navi_controller.time, "monotonic", lambda: now[0])
  monkeypatch.setattr(navi_controller, "Ratekeeper", FakeRatekeeper)
  monkeypatch.setattr(navi_controller.socket, "socket", lambda *args: MagicMock())
  monkeypatch.setattr(navi_controller, "messaging", stub(
    SubMaster=FakeSubMaster,
    pub_sock=lambda service: stub(send=published.append),
    new_message=lambda service, **kwargs: FakeMessage(),
  ))
  server = navi_controller.NaviServer(start_broadcast=False)
  server.active = 1
  server.remote_addr = ("192.0.2.1", 12345)
  server.last_updated = now[0]
  server.last_updated_active = now[0]
  server.json_road_limit = dict(road_limit)
  monkeypatch.setattr(server, "check", lambda: None)
  navi_controller.publish_thread(server)
  return published


def rear_road_limit(distance):
  return {
    "cam_type": 75,
    "cam_limit_speed": 70,
    "cam_limit_speed_left_dist": distance,
    "cam_rear_hold_dist": 87.5,
    "cam_distance_age": 0.5,
    "cam_distance_id": 1234567890123456,
  }


def test_publisher_compensates_source_age_and_keeps_negative_distance(monkeypatch):
  from openpilot.selfdrive.addon.navi_helpers import camera_limit_active

  published = run_publisher(monkeypatch, rear_road_limit(10.0))
  assert [n.camLimitSpeedLeftDistPrecise for n in published[:-1]] == pytest.approx([0.0, -10.0, -20.0, -30.0, -40.0])
  assert [n.camLimitSpeedLeftDist for n in published[:-1]] == [0, -10, -20, -30, -40]
  assert [n.camDistanceAge for n in published] == pytest.approx([0.5, 1.0, 1.5, 2.0, 2.5, 3.0])
  assert all(camera_limit_active(n) for n in published[:-1])
  assert published[-1].camLimitSpeed == 0
  assert not camera_limit_active(published[-1])


def test_publisher_preserves_fractional_rear_distance(monkeypatch):
  published = run_publisher(monkeypatch, rear_road_limit(-0.9), frames=1)
  assert published[0].camLimitSpeedLeftDistPrecise == pytest.approx(-10.9)
  assert published[0].camLimitSpeedLeftDist == -10
  assert published[0].camDistanceId == 1234567890123456


def test_publisher_duplicate_udp_packets_cannot_restart_age_or_distance(monkeypatch):
  def duplicate(server, frame, now):
    server.last_updated = now
    server.json_road_limit["cam_distance_age"] = 0.5
    server.json_road_limit["cam_limit_speed_left_dist"] = 100.0

  published = run_publisher(monkeypatch, rear_road_limit(100.0), after_frame=duplicate)
  assert [n.camLimitSpeedLeftDistPrecise for n in published[:-1]] == pytest.approx([90.0, 80.0, 70.0, 60.0, 50.0])
  assert published[-1].camDistanceAge >= 3.0
  assert published[-1].camLimitSpeed == 0


def test_publisher_legacy_duplicate_does_not_restart_passed_camera(monkeypatch):
  def duplicate(server, frame, now):
    server.last_updated = now

  road_limit = {"cam_type": 1, "cam_limit_speed": 50, "cam_limit_speed_left_dist": 4}
  published = run_publisher(monkeypatch, road_limit, frames=3, after_frame=duplicate)
  assert [n.camLimitSpeedLeftDist for n in published] == [4, 0, 0]
  assert [n.camLimitSpeed for n in published] == [50, 0, 0]


def test_publisher_releases_when_rear_camera_payload_disappears(monkeypatch):
  from openpilot.selfdrive.addon.navi_helpers import camera_limit_active

  def remove(server, frame, now):
    server.json_road_limit = None

  published = run_publisher(monkeypatch, rear_road_limit(-10.0), frames=2, after_frame=remove)
  assert camera_limit_active(published[0])
  assert published[1].camLimitSpeed == 0
  assert not camera_limit_active(published[1])


def rear_section_road_limit(distance):
  values = rear_road_limit(distance)
  values.update({
    "cam_type": 86,
    "road_limit_speed": 70,
    "section_limit_speed": 60,
    "section_left_dist": 1000,
    "section_avg_speed": 65,
    "section_adjust_speed": True,
    "current_road_name": "금벽로",
  })
  return values


def test_publisher_rear_source_expiry_releases_all_guidance_and_section_limit(monkeypatch, limiter, caplog):
  caplog.set_level("DEBUG", logger="navi")
  published = run_publisher(monkeypatch, rear_section_road_limit(100.0))
  assert published[0].active == 1
  assert published[0].sectionLimitSpeed == 60
  assert published[0].sectionLeftDist == 1000
  expired = published[-1]
  assert expired.camDistanceAge >= 3.0
  assert expired.active == 0
  assert expired.roadLimitSpeed == 0
  assert expired.camLimitSpeed == 0
  assert expired.camRearHoldDist == 0.0
  assert expired.sectionLimitSpeed == 0
  assert expired.sectionLeftDist == 0
  assert expired.sectionAvgSpeed == 0
  assert expired.sectionAdjustSpeed is False
  assert expired.currentRoadName == ""
  received_log, expired_log = [r.message for r in caplog.records if r.message.startswith("[NAVI UDP]")]
  assert "source_age_s=0.50 source_expired=0 published_active=1" in received_log
  assert "event=source_expired" in expired_log
  assert "source_age_s=3.00 source_expired=1 published_active=0" in expired_log
  limiter.naviData = expired
  assert not limiter.get_camera_limit_active()
  assert limiter.get_max_speed(80) == (0, False)


def test_publisher_rear_hold_distance_expiry_keeps_fresh_section_guidance(monkeypatch, limiter):
  published = run_publisher(monkeypatch, rear_section_road_limit(-80.0), frames=1)
  current = published[0]
  assert current.camDistanceAge == 0.5
  assert current.camLimitSpeed == 0
  assert current.camRearHoldDist == 0.0
  assert current.active == 1
  assert current.roadLimitSpeed == 70
  assert current.sectionLimitSpeed == 60
  assert current.sectionLeftDist == 1000
  assert current.sectionAvgSpeed == 65
  assert current.sectionAdjustSpeed is True
  assert current.currentRoadName == "금벽로"
  limiter.naviData = current
  assert limiter.get_camera_limit_active()
  assert limiter.get_max_speed(80) == (57.5, True)
  assert limiter.sec_decel
  assert not limiter.cam_decel


@pytest.mark.parametrize("reconnect_reason", ["peer_change", "inactive_gap"])
def test_publisher_accepts_lower_source_id_after_session_change_without_disconnected_frame(monkeypatch, reconnect_reason):
  def reconnect(server, frame, now):
    if frame != 1:
      return
    new_data = rear_road_limit(200.0)
    new_data["cam_distance_id"] = 42
    remote_addr = ("192.0.2.2" if reconnect_reason == "peer_change" else "192.0.2.1", 12345)
    if reconnect_reason == "inactive_gap":
      server.last_updated_active = now - 7.0
    payload = json.dumps({"active": 1, "road_limit": new_data}).encode()
    sock = stub(recvfrom=lambda size: (payload, remote_addr))
    monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
    assert server.udp_recv(sock)

  published = run_publisher(monkeypatch, rear_road_limit(100.0), frames=2, after_frame=reconnect)
  assert published[0].camDistanceId == 1234567890123456
  assert published[1].camDistanceId == 42
  assert published[1].camLimitSpeed == 70
  assert published[1].camLimitSpeedLeftDistPrecise == pytest.approx(190.0)


def test_udp_reordered_source_id_does_not_replace_current_camera(monkeypatch):
  now = [100.0]
  monkeypatch.setattr(navi_controller.time, "monotonic", lambda: now[0])
  server = navi_controller.NaviServer(start_broadcast=False)
  sock = MagicMock()
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))
  new_data = rear_road_limit(-10.0)
  old_data = rear_road_limit(200.0)
  old_data["cam_distance_id"] -= 1
  remote_addr = ("192.0.2.1", 12345)
  sock.recvfrom.side_effect = [
    (json.dumps({"active": 1, "road_limit": new_data}).encode(), remote_addr),
    (json.dumps({"active": 1, "road_limit": old_data}).encode(), remote_addr),
  ]
  assert server.udp_recv(sock)
  now[0] = 100.5
  assert not server.udp_recv(sock)
  assert server.json_road_limit == new_data
  assert server.last_updated == 100.0


def test_road_before_first_heartbeat_keeps_sample_order_and_expires(monkeypatch):
  now = 100.0
  server = navi_controller.NaviServer(start_broadcast=False)
  peer = ("192.0.2.1", 12345)
  sock = MagicMock()
  monkeypatch.setattr(navi_controller.time, "monotonic", lambda: now)
  monkeypatch.setattr(navi_controller.select, "select", lambda *args: ([sock], [], []))

  def receive(packet):
    sock.recvfrom.return_value = json.dumps(packet).encode(), peer
    return server.udp_recv(sock)

  road = {"cam_distance_id": 50, "road_limit_speed": 80}
  assert receive({"road_limit": road})
  now += 1.
  server.check()
  assert server.remote_addr == peer
  assert not receive({"road_limit": {"cam_distance_id": 49}})
  assert receive({"active": 1})
  assert server.json_road_limit == road

  now += navi_controller.UDP.timeout_s + 0.1
  server.check()
  assert server.remote_addr is None
  assert server.active == server.last_camera_source_id == 0
  assert server.json_road_limit is None

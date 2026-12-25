import json
import math

import pytest

from openpilot.cereal import log
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.atc_labels import REASON as R, decode_atc, encode_atc
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import COMMAND
from openpilot.selfdrive.addon.navi_tbt_controller import NaviTbtController
from openpilot.selfdrive.controls.lib.atc_observer import OBSERVER, ATCObserver

NOW = 30_000_000_000
MS = 1_000_000


class Frame:
  def __init__(self):
    self.observer = ATCObserver()
    self.messages = {name: log.Event.new_message().init(name) for name in OBSERVER.services}
    self.valid = dict.fromkeys(OBSERVER.services, True)
    self.stamps = dict.fromkeys(OBSERVER.services, NOW)
    self.nav, self.car, self.cc, self.model, self.radar = (self.messages[name] for name in OBSERVER.services)
    self.nav.connected = self.nav.active = self.nav.guidanceValid = True
    self.nav.sessionId = self.nav.routeEpoch = self.nav.guidanceSeq = self.nav.naviType = 1
    self.nav.guidanceMonoTime, self.nav.guidanceAge = NOW, 0.
    self.nav.turnType, self.nav.distance, self.nav.destinationDistance = 104, 180, 1000
    self.car.canValid, self.car.gearShifter, self.car.vEgo, self.car.rightLaneLine = True, "drive", 20., 10
    self.cc.latActive = True
    self.model.laneLineProbs, self.model.roadEdgeStds = [.9] * 4, [1., 1.]
    self.model.meta.laneChangeAvailableRight = True

  def observe(self, ms=0, *, sensors=True, fix=False):
    now = NOW + ms * MS
    if sensors:
      self.stamps.update(dict.fromkeys(OBSERVER.services[1:], now))
    if fix:
      self.stamps["naviTbt"] = self.nav.guidanceMonoTime = now
      self.nav.guidanceSeq += 1
    readers = {k: v.as_reader() for k, v in self.messages.items()}
    result = self.observer.update(now, readers, self.stamps, self.valid)
    assert decode_atc(encode_atc(result.hud())) == result.hud()
    return result


@pytest.fixture
def frame():
  return Frame()


@pytest.mark.parametrize(("code", "kind", "state"), [
  (6, "forkRight", "unknown"), (1070, "forkRight", "unknown"), (104, "exitRight", "unknown"), (1067, "exitRight", "unknown"),
  (7, "forkLeft", "excluded"), (1061, "forkLeft", "excluded"), (105, "exitLeft", "excluded"), (1058, "exitLeft", "excluded"),
  (12, "turnLeft", "observe"), (1002, "turnLeft", "observe"), (1008, "unprotectedLeft", "observe"),
  (13, "turnRight", "observe"), (1003, "turnRight", "observe"), (43, "other", "excluded"), (73, "other", "excluded"),
  (117, "other", "excluded"), (118, "other", "excluded"), (136, "other", "excluded"), (9999, "other", "excluded"),
])
def test_navdy_raw_guidance_only(frame, code, kind, state):
  frame.nav.turnType = code
  frame.nav.nextTurnType, frame.nav.nextDistance = 104, 190
  result = frame.observe()
  assert (result.kind, result.state, result.turn_type) == (kind, state, code)
  if state == "unknown":
    assert result.unknowns == (R.coverage, R.need, R.freshness) and not result.reasons
    assert result.direction == "right" and result.hud()["reason"] == R.coverage
  elif state == "observe":
    assert result.reasons == (R.turn,)


def test_unprotected_flag_and_source(frame):
  frame.nav.turnType, frame.nav.unprotectedLeft = 12, True
  assert frame.observe().kind == "unprotectedLeft"
  frame.nav.turnType, frame.nav.naviType = 104, -1
  result = frame.observe(10, fix=True)
  assert result.reasons == (R.source,) and result.kind == "other" and not result.direction


@pytest.mark.parametrize(("code", "kind", "state"), [
  (12, "turnLeft", "observe"), (13, "turnRight", "observe"),
  (104, "exitRight", "unknown"), (114, "exitRight", "unknown"),
  (105, "exitLeft", "excluded"), (115, "exitLeft", "excluded"),
  (6, "other", "excluded"), (117, "other", "excluded"), (201, "other", "excluded"), (1067, "other", "excluded"),
])
def test_tmap_observer_uses_raw_navigation_codes(frame, code, kind, state):
  frame.nav.naviType, frame.nav.turnType = 0, code
  result = frame.observe()
  assert (result.kind, result.state, result.navi_type) == (kind, state, 0)
  if kind == "other":
    assert result.reasons == (R.other,) and not result.direction
  elif kind == "exitRight":
    assert result.unknowns == (R.coverage, R.need, R.freshness)
  elif state == "observe":
    assert result.reasons == (R.turn,)


def test_tmap_observer_does_not_treat_conflicting_flags_as_an_exit(frame):
  frame.nav.naviType, frame.nav.turnType, frame.nav.unprotectedLeft = 0, 104, True
  result = frame.observe()
  assert result.state == "excluded" and not result.direction
  frame.nav.turnType = 12
  assert frame.observe(10, fix=True).kind == "unprotectedLeft"


@pytest.mark.parametrize(("field", "value", "reason"), [
  ("connected", False, R.disconnected), ("active", False, R.inactive), ("guidanceValid", False, R.no_guidance),
  ("guidanceAge", -1., R.invalid), ("guidanceAge", math.nan, R.invalid), ("guidanceAge", 5., R.stale),
  ("distance", -1, R.invalid), ("distance", 0, R.passed), ("distance", 351, R.approach),
  ("guidanceSeq", 0, R.route), ("guidanceMonoTime", 0, R.route), ("guidanceMonoTime", NOW + 1, R.clock),
  ("guidanceMonoTime", NOW - 5000 * MS, R.stale),
])
def test_guidance_bounds(frame, field, value, reason):
  setattr(frame.nav, field, value)
  assert frame.observe().reasons == (reason,)


def test_stale_future_missing_and_reversed_clocks(frame):
  assert ATCObserver().update(NOW, {}, {}, {}).reasons == (R.waiting,)
  first = frame.observe()
  assert frame.observe(1500).reasons == (R.lag,)
  assert frame.observe(-1).reasons == (R.clock,)
  assert frame.observe(-1).reasons == (R.clock,)  # publication would be in the future
  assert frame.observe(0).point_id > first.point_id
  frame.valid["naviTbt"] = False
  assert frame.observe().point_id == 0


def test_legacy_guidance_counts_publication_delay_once(frame):
  frame.nav.sessionId = frame.nav.routeEpoch = frame.nav.guidanceMonoTime = frame.nav.guidanceSeq = 0
  frame.nav.guidanceAge = .25
  result = frame.observe(250)
  assert (result.distance_raw, result.distance, result.age, result.publish_age) == (180, 170, .5, .25)
  frame.nav.guidanceAge = 4.75
  assert frame.observe(250).reasons == (R.stale,)


def test_real_receiver_status_roundtrips_to_cluster_and_invalidates_old_fix(frame):
  receiver = NaviTbtController()
  receiver.connected, receiver.session_id = True, 7
  receiver.receive(COMMAND.active, b"\x01", 29.)
  payload = {"naviType": 1, "eRgStatus": 1, "nGoPosDist": 1300, "stGuidePoint": {"nTBTTurnType": 6, "nTBTDist": 205}}
  receiver.receive(COMMAND.guidance, json.dumps({"rgData": payload}).encode(), 29.75)
  frame.car.rightBlindspot = True

  def observe(ms):
    msg = log.Event.new_message(valid=True, logMonoTime=NOW + ms * MS)
    msg.init("naviTbt")
    msg.naviTbt = receiver.status(msg.logMonoTime / 1e9)
    frame.stamps["naviTbt"] = msg.logMonoTime
    frame.messages["naviTbt"] = msg.naviTbt
    return frame.observe(ms)

  assert observe(0).hud() == {"state": "blocked", "title": "우측 분기", "status": "차단", "reason": "우측 사각지대", "distance": 200}
  receiver.receive(COMMAND.route, b"\x00" * 4, 30.01)
  assert receiver.status(30.02)["guidanceValid"]  # Original TBT can remain visible.
  assert observe(20).reasons == (R.route,)


def test_older_fix_in_same_epoch_is_rejected(frame):
  frame.observe()
  frame.nav.guidanceMonoTime -= 50 * MS
  assert frame.observe(50).reasons == (R.clock,)


def test_car_expiry_does_not_make_unchanged_receipt_look_frozen(frame):
  frame.observe()
  for ms in range(50, 1001, 50):
    frame.observe(ms)
  result = frame.observe(1100, sensors=False)
  assert result.distance == 160 and result.hud()["reason"] == R.car


@pytest.mark.parametrize("speed", [0., 20.])
def test_travel_since_fix_republish_and_repeated_distance(frame, speed):
  frame.car.vEgo = speed
  first = frame.observe()
  for ms in range(50, 1050, 50):
    if ms == 500:
      frame.nav.guidanceAge, frame.stamps["naviTbt"] = .5, NOW + 500 * MS
    result = frame.observe(ms)
    assert result.point_id == first.point_id and result.distance == round(180 - speed * ms / 1000)
    assert R.distance not in result.reasons
  frame.nav.guidanceAge = 0.
  result = frame.observe(1000, fix=True)
  assert (R.distance in result.reasons) == (speed > 0.)
  frame.nav.distance, frame.nav.destinationDistance = 159, 979
  result = frame.observe(1050, fix=True)
  assert result.distance == 159 and R.distance not in result.reasons


def test_same_point_survives_code_alias_reconnect_and_distance_jump(frame):
  frame.nav.turnType, frame.nav.distance = 6, 120
  frame.car.buttonEvents = [{"type": "cancel", "pressed": True}]
  first = frame.observe()
  assert first.state == "canceled"
  frame.car.buttonEvents = []
  frame.nav.turnType = 1070
  assert frame.observe(10, fix=True).point_id == first.point_id
  frame.nav.distance = 190
  result = frame.observe(20, fix=True)
  assert result.point_basis == "ambiguous" and result.point_id == first.point_id and result.reasons[0] == R.cancel
  frame.nav.connected = False
  assert frame.observe(30).state == "idle"
  frame.nav.sessionId, frame.nav.connected, frame.nav.distance = 2, True, 120
  result = frame.observe(40, fix=True)
  assert result.state == "canceled" and result.point_id == first.point_id


def test_ambiguous_jump_and_route_replacement_are_not_new_points(frame):
  first = frame.observe()
  frame.nav.distance += 60
  assert frame.observe(10, fix=True).reasons == (R.distance,)
  frame.nav.routeEpoch += 1
  assert frame.observe(20, fix=True).point_id == first.point_id
  frame.nav.turnType, frame.nav.distance = 6, 150
  assert frame.observe(30, fix=True).state == "unknown"
  frame.nav.routeEpoch += 1
  assert frame.observe(40, fix=True).reasons == (R.route,)


def test_reentry_after_unrelated_guidance_keeps_used_point_locked(frame):
  frame.car.buttonEvents = [{"type": "cancel", "pressed": True}]
  assert frame.observe().state == "canceled"
  frame.nav.turnType = 43
  assert frame.observe(10, fix=True).state == "excluded"
  frame.nav.turnType = 104
  assert frame.observe(20, fix=True, sensors=False).reasons == (R.prior,)


def test_next_point_uses_absolute_distance_and_same_press_is_not_reused(frame):
  frame.nav.nextTurnType, frame.nav.nextDistance = 1067, 320  # 140 m between points
  frame.car.buttonEvents = [{"type": "cancel", "pressed": True}]
  first = frame.observe()
  frame.nav.distance, frame.nav.destinationDistance = 141, 821
  result = frame.observe(10, sensors=False, fix=True)
  assert result.point_id == first.point_id + 1 and result.point_basis == "next"
  assert result.state == "unknown" and result.distance == 141


def test_sensors_expire_independently(frame):
  assert frame.observe(99, sensors=False).unknowns[0] == R.coverage
  assert frame.observe(100, sensors=False).unknowns[:2] == (R.car, R.control)
  assert frame.observe(350, sensors=False).unknowns[:4] == (R.car, R.control, R.radar, R.model)
  frame.valid["carState"] = frame.valid["radarState"] = False
  result = frame.observe(360)
  assert result.unknowns[:2] == (R.car, R.radar)


@pytest.mark.parametrize(("field", "value", "reason"), [
  ("gearShifter", "reverse", R.gear), ("canValid", False, R.can), ("vEgo", 13., R.speed),
  ("steerFaultTemporary", True, R.steer_fault), ("steerFaultPermanent", True, R.steer_fault),
  ("rightBlindspot", True, R.bsd), ("rightLongDist", 6., R.front), ("rightRearLongDist", 4., R.rear),
  ("rightLaneLine", 11, R.solid), ("rightLaneLine", 20, R.line), ("rightLaneLine", 15, R.line),
  ("brakePressed", True, R.brake), ("gasPressed", True, R.gas), ("steeringPressed", True, R.steering),
  ("blinkerLamp", 3, R.hazard), ("blinkerLamp", 2, R.lamp), ("rightBlinker", True, R.lamp),
])
def test_vehicle_evidence_without_control_writes(frame, field, value, reason):
  setattr(frame.car, field, value)
  before = {k: v.to_dict() for k, v in frame.messages.items()}
  result = frame.observe()
  assert result.state == "blocked" and result.hud()["reason"] == reason
  assert result.lever == "" and not result.manual_start
  assert before == {k: v.to_dict() for k, v in frame.messages.items()}


@pytest.mark.parametrize("line", [11, 14])
def test_recent_solid_and_no_authorization_from_existing_flag(frame, line):
  frame.car.rightLaneLine = line
  assert frame.observe().reasons == (R.solid,)
  frame.car.rightLaneLine = 10
  assert frame.observe(50).reasons == (R.line_hold,)
  assert not frame.observe(250).reasons
  frame.car.rightLaneLine = -1
  assert R.missing_line in frame.observe(1010).unknowns
  frame.model.roadEdgeStds = [1., .3]
  assert R.edge in frame.observe(1020).reasons


def test_right_radar_multiple_leads_errors_and_bad_values(frame):
  frame.radar.leadRight = {"present": True, "dRel": 5., "vRel": 1.}
  frame.radar.leadsRight = [{"present": True, "dRel": -17., "vRel": 5.}, {"present": True, "dRel": 14., "vRel": -4.}]
  assert frame.observe().reasons == (R.front, R.rear)
  frame.radar.radarErrors.canError = True
  result = frame.observe(10)
  assert result.state == "unknown" and R.radar_error in result.unknowns
  frame.radar.radarErrors.canError = False
  frame.radar.leadRight = {"present": True, "dRel": 5., "vRel": math.nan}
  assert R.radar_error in frame.observe(20).unknowns


def test_stalk_wrap_manual_start_and_lamp_feedback(frame):
  frame.car.rightBlinkerStalkCount = 255
  frame.observe()
  frame.car.rightBlinkerStalkCount = 0
  frame.car.blinkerLamp = 2
  result = frame.observe(10)
  assert result.state == "manual" and result.lever == "right" and not result.manual_start
  result = frame.observe(20)
  assert not result.lever and not result.manual_start and result.lamp == 2
  assert result.state == "manual" and result.hud()["reason"] == R.lever
  frame.model.meta.laneChangeState, frame.model.meta.laneChangeDirection = "laneChangeStarting", "right"
  result = frame.observe(30)
  assert result.state == "manual" and result.manual_start and result.manual_direction == "right"
  assert not frame.observe(40).manual_start
  frame.model.meta.laneChangeState = "off"
  assert frame.observe(50).reasons[0] == R.manual


def test_opposite_lever_and_torque_priority(frame):
  frame.cc.latActive = False
  frame.car.steeringPressed, frame.car.steeringTorque = True, 1.
  assert frame.observe().reasons == (R.steering, R.lat)
  frame.cc.latActive = True
  frame.car.leftBlinkerStalkCount = 1
  assert frame.observe(10).reasons[0] == R.lever
  frame.car.steeringPressed = False
  assert frame.observe(20).state == "canceled"


@pytest.mark.parametrize(("turn", "command", "direction", "desire", "phase"), [
  (104, 20, "right", "laneChangeRight", "change"), (6, 23, "right", "laneChangeRight", "change"),
  (12, 15, "left", "turnLeft", "turn"), (13, 10, "right", "turnRight", "turn"),
])
def test_atc_request_is_not_a_manual_start(frame, turn, command, direction, desire, phase):
  frame.nav.turnType = turn
  meta = frame.model.meta
  meta.navModel = meta.navMapValid = True
  meta.navCommand, meta.atcDirection = command, direction
  result = frame.observe()
  assert (result.state, result.atc_phase, result.reasons) == ("automatic", "signal", (R.signal_request,))
  meta.desire = desire
  if phase == "change":
    meta.laneChangeState, meta.laneChangeDirection = "laneChangeStarting", direction
  frame.car.blinkerLamp = 1 if direction == "left" else 2
  result = frame.observe(50)
  assert (result.state, result.atc_phase) == ("automatic", phase)
  assert not result.manual_start and not result.manual_direction
  assert frame.observe(160, sensors=False).state not in ("automatic", "manual")
  meta.atcDirection, meta.laneChangeState, meta.desire = "none", "off", "none"
  frame.car.blinkerLamp = 0
  assert frame.observe(200).state not in ("automatic", "manual")


@pytest.mark.parametrize("condition", ["no_map", "wrong_command", "wrong_direction", "wrong_desire", "wrong_lane", "not_started"])
def test_inconsistent_atc_request_does_not_imply_a_manual_lane_change(frame, condition):
  meta = frame.model.meta
  meta.navModel, meta.navMapValid = True, condition != "no_map"
  meta.navCommand = 10 if condition == "wrong_command" else 20
  meta.atcDirection = "left" if condition == "wrong_direction" else "right"
  meta.desire = "turnRight" if condition == "wrong_desire" else "laneChangeRight"
  meta.laneChangeState = "off" if condition == "not_started" else "laneChangeStarting"
  meta.laneChangeDirection = "left" if condition == "wrong_lane" else "right"
  result = frame.observe()
  assert not result.manual_start and not result.atc_phase and result.state == "unknown"


@pytest.mark.parametrize(("turn", "command", "direction", "torque"), [(104, 20, "right", 1.), (12, 15, "left", -1.)])
def test_countersteer_wins_over_previous_atc_frame(frame, turn, command, direction, torque):
  frame.nav.turnType = turn
  meta = frame.model.meta
  meta.navModel = meta.navMapValid = True
  meta.navCommand, meta.atcDirection = command, direction
  assert frame.observe().state == "automatic"
  frame.car.steeringPressed, frame.car.steeringTorque = True, torque
  frame.stamps["carState"] += 10 * MS
  result = frame.observe(10, sensors=False)
  assert result.state == "canceled" and result.reasons[0] == R.counter
  frame.car.steeringPressed, meta.atcDirection = False, "none"
  assert frame.observe(50).state == "canceled"

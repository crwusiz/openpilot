from unittest.mock import Mock

import pytest

from openpilot.common.testing import stub
from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.auto_turn import AutoTurn
from openpilot.selfdrive.controls.tests.test_auto_turn import set_turn_geometry
from openpilot.selfdrive.modeld.atc_status import AtcStatus
from openpilot.selfdrive.modeld.nav_control import NavControl
from openpilot.selfdrive.navigation import FRAME as MAP_FRAME
from openpilot.selfdrive.navigation.model_input import NavigationInput
from openpilot.selfdrive.navigation.tbt import tbt_route_id

NOW = 100_000_000_000
FRAME = 50_000_000


def test_requested_but_missing_model_reports_periodically():
  params = stub(get_bool=lambda k: True, get=lambda k: "network")
  publish = Mock()
  logger = AtcStatus(params, publish, "missing")
  sm = {"carControl": log.Event.new_message().init("carControl")}
  meta = log.ModelDataV2.new_message().meta
  meta.desire = log.Desire.laneChangeRight
  for i in range(601):
    logger.update(NOW + i * FRAME, None, sm, meta, True)
  assert publish.call_count == 2
  event = publish.call_args.kwargs
  assert event["requested"] and not event["available"] and not event["active"]
  assert (event["state"], event["model"], event["prep"], event["desire"]) == ("no_model", "missing", "network", 0)


def test_spas_block_transitions_report_immediately_without_losing_turn_limit():
  logger = AtcStatus(stub(get_bool=lambda k: True, get=lambda k: "ready"), Mock(), "loaded")
  services = ("carState", "carControl", "atcSensors", "naviTbt")
  sm = {s: log.Event.new_message().init(s) for s in services}
  control = stub(atc=AutoTurn(), cue=None, atc_enabled=True, wait_for_gps=False)
  meta = log.ModelDataV2.new_message().meta
  meta.atcTurnSpeed = 20 / 3.6
  for i, value in enumerate(("none", "timeout", "timeout", "failed", "failed", "none")):
    sm["atcSensors"].signalBlock = value
    control.atc.status = "spas_failed" if i == 4 else "approach"
    logger.update(NOW + i * FRAME, control, sm, meta, True)
  events = [call.kwargs for call in logger.publish.call_args_list]
  assert [e.get("signal_block") for e in events] == [None, "timeout", "failed", "failed", None]
  assert events[-2]["reason"] == "spas_failed"
  assert all(e["turn_limit_kph"] == 20 and not e["signal_active"] and not e["active"] for e in events)


def test_sync_sends_and_lamp_edges_report_separately():
  logger = AtcStatus(stub(get_bool=lambda k: True, get=lambda k: "ready"), Mock(), "loaded")
  sm = {s: log.Event.new_message().init(s) for s in ("carState", "carControl", "atcSensors", "naviTbt")}
  sm["atcSensors"].signalSync = True
  control = stub(atc=AutoTurn(), cue=None, atc_enabled=True, wait_for_gps=False)
  meta = log.ModelDataV2.new_message().meta
  meta.atcDirection = "right"
  for i, (active, lamp) in enumerate(((False, 0), (True, 0), (True, 2), (True, 2), (True, 0))):
    sm["atcSensors"].signalActive, sm["carState"].blinkerLamp = active, lamp
    logger.update(NOW + i * FRAME, control, sm, meta, True)
  events = [call.kwargs for call in logger.publish.call_args_list]
  assert all(e["signal_sync"] for e in events)
  assert [(e["signal_active"], e["lamp"]) for e in events] == [(False, 0), (True, 0), (True, 2), (True, 0)]


def test_optional_boot_diagnostics_do_not_block_model_startup():
  def get(key):
    if key == "NavModelPrepInfo":
      raise KeyError(key)
    return "ready"
  logger = AtcStatus(stub(get_bool=lambda k: True, get=get), Mock(), "loaded")
  assert logger.prep_info == {}


def test_boot_diagnostics_in_heartbeat_include_only_summary_fields():
  prep = {"prep_source": "onnx", "prep_error": "usb", "prep_code": 1, "prep_retry": True}
  params = stub(get_bool=lambda k: True, get={"NavModelPrepInfo": {**prep, "stderr": "private"}, "NavModelPrepState": "compile_failed"}.get)
  publish = Mock()
  logger = AtcStatus(params, publish, "missing")
  sm = {"carControl": log.Event.new_message().init("carControl")}
  for now in (NOW, NOW + 31_000_000_000):
    logger.update(now, None, sm, log.ModelDataV2.new_message().meta, True)
  assert publish.call_count == 2
  for event in publish.call_args_list:
    assert event.kwargs["prep"] == "compile_failed"
    assert {k: event.kwargs[k] for k in prep} == prep
    assert "private" not in str(event)


@pytest.mark.parametrize(("turn", "age", "route", "expected"), [
  (117, 0., True, "unsupported"), (151, 0., True, "unsupported"), (104, 0., True, "supported"),
  (13, 3., True, "stale"), (13, 0., False, "route_mismatch"),
])
def test_diagnostics_distinguish_tmap_turn_from_map_availability(turn, age, route, expected):
  logger = AtcStatus(stub(get_bool=lambda k: True, get=lambda k: "ready"), Mock(), "loaded")
  services = ("carState", "carControl", "atcSensors", "navInstruction", "naviTbt")
  data = {s: log.Event.new_message().init(s) for s in services}
  sm = Mock(valid=dict.fromkeys(services, True), logMonoTime=dict.fromkeys(services, NOW))
  sm.__getitem__ = Mock(side_effect=data.__getitem__)
  tbt = data["naviTbt"]
  tbt.connected = tbt.active = tbt.guidanceValid = True
  tbt.sessionId, tbt.routeEpoch, tbt.guidanceSeq, tbt.naviType = 4, 2, 1, 0
  tbt.guidanceMonoTime, tbt.guidanceAge = NOW, age
  tbt.turnType, tbt.distance, tbt.destinationDistance = turn, 325, 610
  data["navInstruction"].routeId = tbt_route_id(tbt) if route else 1
  control = stub(atc=AutoTurn(), cue=None, atc_enabled=True, wait_for_gps=False)
  logger.update(NOW, control, sm, log.ModelDataV2.new_message().meta, True)
  event = logger.publish.call_args.kwargs
  assert (event["tbt"], event["tbt_source"], event["tbt_turn"]) == (expected, 0, turn)
  assert not event["active"] and not event["map"]


@pytest.mark.parametrize("code,command,direction,desire", [(13, 10, 2, log.Desire.turnRight), (12, 15, 1, log.Desire.turnLeft)])
@pytest.mark.parametrize("cancel", ["brake", "vehicle_position", "early_brake", "stalk_and_cancel"])
def test_route_to_confirmed_signal_and_actual_turn_request_then_cancel(code, command, direction, desire, cancel):
  params = stub(get_bool=lambda k: True, get=lambda k: "ready")
  publish = Mock()
  logger = AtcStatus(params, publish, "loaded")
  services = ("carState", "carControl", "radarState", "atcSensors", "navInstruction", "naviTbt")
  data = {s: log.Event.new_message().init(s) for s in services}
  sm = Mock(valid=dict.fromkeys(services, True))
  sm.__getitem__ = Mock(side_effect=data.__getitem__)
  cs, cc, sensors = data["carState"], data["carControl"], data["atcSensors"]
  cs.gearShifter, cs.canValid, cs.vEgo = "drive", True, 5.
  cc.enabled = cc.latActive = cc.longActive = True
  cs.vCruise = 50.
  sensors.rearValid = sensors.signalsValid = True
  tbt = data["naviTbt"]
  tbt.connected = tbt.active = tbt.guidanceValid = True
  tbt.guidanceAge = 0.
  tbt.sessionId, tbt.routeEpoch, tbt.naviType, tbt.turnType = 10, 1, 0, code
  route = tbt_route_id(tbt)
  data["navInstruction"].external, data["navInstruction"].routeId = True, route
  client = Mock(timestamp_sof=route, frame_id=1)
  client.recv.return_value = stub(width=256, height=256, data=bytes(65536))
  control = NavControl(params, NavigationInput(client), AutoTurn())

  def frame(index):
    now = NOW + FRAME * index
    sm.logMonoTime = dict.fromkeys(services, now)
    client.timestamp_eof = now
    if index % 20 == 0:
      tbt.guidanceSeq += 1
      tbt.guidanceMonoTime = now
      tbt.distance = 30 - 5 * (index // 20)
      tbt.destinationDistance = tbt.distance + 1000
    inputs = control.update(sm, cs.vEgo, now)
    model = log.ModelDataV2.new_message()
    set_turn_geometry(model)
    control.fill_meta(model, True)
    logger.update(now, control, sm, model.meta, True)
    if inputs:
      assert inputs['navigation'][command] == 1 and model.meta.navMapValid
    return model.meta

  for i in range(32):
    meta = frame(i)
    assert meta.desire == log.Desire.none
    if i == 20:
      assert meta.atcTurnSpeed * 3.6 == pytest.approx(20.) and not meta.atcDirection.raw
      assert publish.call_args.kwargs["turn_limit_kph"] == 20 and not publish.call_args.kwargs["active"]
  assert meta.atcDirection.raw == direction
  assert publish.call_args.kwargs["state"] == "wait_lamp"
  if cancel in ("early_brake", "stalk_and_cancel"):
    if cancel == "early_brake":
      cs.brakePressed = True
    else:
      cs.rightBlinkerStalkCount += 1
      sensors.cancelButtonCount += 1
    assert not frame(32).atcDirection.raw
    event = publish.call_args.kwargs
    assert event["ended"] and event["reason"] == "override" and not event["lamp"]
    assert event["brake_pressed"] == (cancel == "early_brake")
    assert event["blinker_stalk"] == event["cancel_button"] == (cancel == "stalk_and_cancel")
    assert not (event["gas_pressed"] or event["steering_pressed"] or event["cruise_cancel"])
    frame(33)
    assert control.atc is not None and control.atc.override_inputs is None
    return
  sensors.signalActive, cs.blinkerLamp = True, direction
  for i in range(32, 52):
    assert frame(i).desire == log.Desire.none
  assert frame(52).desire == desire
  assert frame(53).desire == desire
  assert publish.call_args.kwargs["state"] == "turn"
  if cancel == "vehicle_position":
    client.frame_id = MAP_FRAME.frame_id(54, True)
    held = frame(54)
    assert held.navMapValid and held.navCommand == command and control.clear_atc
    assert not held.atcDirection.raw and not held.atcTurnSpeed and held.desire == log.Desire.none
    assert not control.atc_enabled and control.last_model is None
    assert control.atc is not None and not control.atc.direction and not control.atc.desire
    assert publish.call_args.kwargs["ended"] and publish.call_args.kwargs["state"] == "wait_receiver_gps"
    assert "brake_pressed" not in publish.call_args.kwargs
    return
  cs.brakePressed = True
  canceled = frame(54)
  assert not canceled.atcDirection.raw and not canceled.navCommand and control.clear_atc
  assert not canceled.atcTurnSpeed and not publish.call_args.kwargs["turn_limit_kph"]
  assert publish.call_args.kwargs["ended"] and publish.call_args.kwargs["reason"] == "override"
  assert publish.call_args.kwargs["brake_pressed"]

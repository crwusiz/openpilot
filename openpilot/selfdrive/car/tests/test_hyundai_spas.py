from unittest.mock import Mock

import pytest

from openpilot.common.testing import stub
from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.hyundai import hyundaicanfd, interface
from opendbc.car.hyundai.spas import APRK, SPAS, STALK, frame
from opendbc.car.hyundai.values import CAR, HyundaiExFlags, HyundaiFlags, HyundaiSafetyFlags
from openpilot.cereal import log
from openpilot.selfdrive.car.hyundai_spas import SpasSignals


def car_params():
  cp = structs.CarParams(brand="hyundai", flags=HyundaiFlags.CANFD_SPAS_BLINKERS.value)
  cp.init("safetyConfigs", 1)
  cp.safetyConfigs[0].safetyModel = "hyundaiCanfd"
  cp.safetyConfigs[0].safetyParam = HyundaiSafetyFlags.CANFD_SPAS_BLINKERS.value
  return cp


@pytest.mark.parametrize("setting,docs,stalk_length,bus,expected", [
  (True, False, 8, 0, True),
  (False, False, 8, 0, False),
  (True, True, 8, 0, False),
  (True, False, 24, 0, False),
  (True, False, 8, 1, False),
])
def test_fingerprint_admits_aprk_spas_only_when_opted_in(monkeypatch, setting, docs, stalk_length, bus, expected):
  monkeypatch.setattr(interface, "Params", lambda: stub(get_bool=lambda key: setting and key == "CanfdBlinkerControl"))
  fingerprint = gen_empty_fingerprint()
  fingerprint[bus] = {0x165: 24, 0x16A: 32, STALK.addr: stalk_length, 0x1CF: 8}
  cp = interface.CarInterface.get_params(CAR.KIA_EV6, fingerprint, [], False, False, docs)
  assert bool(cp.flags & HyundaiFlags.CANFD_SPAS_BLINKERS) == expected
  assert bool(cp.safetyConfigs[-1].safetyParam & HyundaiSafetyFlags.CANFD_SPAS_BLINKERS) == expected


class Inputs(dict):
  seen: dict[str, bool]
  updated: dict[str, bool]
  frame: int

  def __init__(self):
    self.control = structs.CarControl(latActive=True, leftBlinker=True)
    self.model = log.ModelDataV2.new_message()
    self.panda = log.PandaState.new_message(controlsAllowed=True, safetyModel="hyundaiCanfd",
                                           safetyParam=HyundaiSafetyFlags.CANFD_SPAS_BLINKERS.value)
    self.cs = structs.CarState(gearShifter="drive", canValid=True, vEgo=15)
    super().__init__(carControl=self.control, modelV2=self.model, pandaStates=[self.panda])
    self.recv_time = {}

  def all_checks(self, services):
    return all(service in self for service in services)

  def request(self):
    self.model.meta.laneChangeState = "laneChangeStarting"
    self.model.meta.desire = "laneChangeLeft"

  def request_atc(self, command=20):
    left = command == 15
    self.control.enabled = True
    self.control.leftBlinker, self.control.rightBlinker = left, not left
    self.model.meta.atcDirection = "left" if left else "right"
    self.model.meta.navCommand = command
    self.model.meta.navModel = self.model.meta.navMapValid = True


def make_session(signals):
  sm = Inputs()

  def step(now, *frames, initialized=True, stale=None, atc_allowed=True):
    # Use distinct CLOCK_BOOTTIME and CLOCK_MONOTONIC values.
    stamp = round((now + 8) * 1e9)
    signals.observe([(stamp, frames)], now, stamp)
    sm.recv_time.update(dict.fromkeys(sm, now))
    if stale:
      sm.recv_time[stale] -= .15
    return signals.update(sm.cs, sm, now, initialized, atc_allowed=atc_allowed)

  def ready():
    for i in range(11):
      stalk = [(STALK.addr, b"\x65" + bytes(7), 0)] if i % 4 == 0 else []
      step(1 + i * 0.02, *[frame(a, i, None, 0) for a in SPAS.sizes], *stalk)

  return stub(signals=signals, sm=sm, step=step, ready=ready)


@pytest.fixture
def session():
  return make_session(SpasSignals(car_params()))


@pytest.mark.parametrize("condition", ["passive", "replay", "missing_safety_flag", "legacy_blinkers"])
def test_transport_requires_matching_car_and_safety_flags(condition):
  cp = car_params()
  if condition == "passive":
    cp.passive = True
  elif condition == "missing_safety_flag":
    cp.safetyConfigs[0].safetyParam = 0
  elif condition == "legacy_blinkers":
    cp.flags |= HyundaiFlags.CANFD_ENABLE_BLINKERS.value
  assert SpasSignals(cp, replay=condition == "replay").session is None


def test_confirmed_lane_change_and_two_ecu_acks_required(session):
  session.ready()
  assert not session.signals.owns_blinker
  session.sm.request()
  assert session.step(1.22, atc_allowed=False) == [(APRK.request_addr, APRK.extended, 0)]
  assert session.signals.owns_blinker
  extended_ack = (APRK.response_addr, b"\x02\x50\x03" + bytes(5), 0)
  assert session.step(1.24, extended_ack) == [(APRK.request_addr, APRK.disable, 0)]
  assert session.step(1.26) == []
  disable_ack = (APRK.response_addr, b"\x02\x68\x03" + bytes(5), 0)
  assert session.step(1.28, disable_ack) == []
  assert [msg[0] for msg in session.step(1.39)] == list(SPAS.sizes)
  session.sm.panda.safetyTxBlocked = 1
  assert session.step(1.41) == [(APRK.request_addr, APRK.enable, 0)]
  assert session.signals.owns_blinker


def activate_atc(session, command=20):
  session.ready()
  session.sm.request_atc(command)
  direction = "left" if command == 15 else "right"
  # Indicate before assigning a model desire, and wait for both ECU replies.
  assert session.sm.model.meta.desire == log.Desire.none
  assert session.sm.model.meta.laneChangeState == log.LaneChangeState.off
  assert session.step(1.22) == [(APRK.request_addr, APRK.extended, 0)]
  assert session.step(1.24, (APRK.response_addr, b"\x02\x50\x03" + bytes(5), 0)) == [(APRK.request_addr, APRK.disable, 0)]
  assert session.step(1.26, (APRK.response_addr, b"\x02\x68\x03" + bytes(5), 0)) == []
  assert session.step(1.32) == []
  assert session.signals.session.state == "quiet"
  assert session.step(1.39) == [frame(address, 11, direction, 0) for address in SPAS.sizes]
  assert session.signals.session.state == "active"


@pytest.mark.parametrize("command,desire", [(15, "turnLeft"), (10, "turnRight"), (20, "laneChangeRight"), (23, "laneChangeRight")])
def test_atc_confirmation_execution_and_release(session, command, desire):
  activate_atc(session, command)
  sm = session.sm
  left = command == 15
  sm.cs.leftBlinker, sm.cs.rightBlinker = left, not left
  sm.cs.leftBlindspot, sm.cs.rightBlindspot = not left, left  # Only the opposite side is occupied.
  sm.cs.blinkerLamp = 1 if left else 2
  sm.model.meta.desire = desire
  if desire == "laneChangeRight":
    sm.model.meta.laneChangeState = "laneChangeStarting"
  assert session.step(1.42) == [frame(address, 12, "left" if left else "right", 0) for address in SPAS.sizes]
  sm.model.meta.atcDirection = "none"
  sm.model.meta.desire = "none"
  sm.model.meta.laneChangeState = "off"
  assert session.step(1.44) == [(APRK.request_addr, APRK.enable, 0)]
  assert session.signals.session.state == "restore_enable"


@pytest.mark.parametrize("condition", ["left_exit", "wrong_command", "opposite_control", "both_controls",
                                      "opposite_lamp", "opposite_blinker", "can_timeout", "disabled", "no_nav_model"])
def test_atc_refuses_conflicting_request(session, condition):
  session.ready()
  sm = session.sm
  sm.request_atc()
  if condition == "left_exit":
    sm.model.meta.atcDirection = "left"
    sm.control.leftBlinker, sm.control.rightBlinker = True, False
    sm.model.meta.navCommand = 21
  elif condition == "wrong_command":
    sm.model.meta.navCommand = 15
  elif condition == "opposite_control":
    sm.control.leftBlinker, sm.control.rightBlinker = True, False
  elif condition == "both_controls":
    sm.control.leftBlinker = True
  elif condition == "opposite_lamp":
    sm.cs.blinkerLamp = 1
  elif condition == "opposite_blinker":
    sm.cs.leftBlinker = True
  elif condition == "can_timeout":
    sm.cs.canTimeout = True
  elif condition == "disabled":
    sm.control.enabled = False
  elif condition == "no_nav_model":
    sm.model.meta.navModel = False
  assert session.step(1.22) == []
  assert not session.signals.owns_blinker


@pytest.mark.parametrize("phase", ["extended", "disable", "quiet"])
def test_atc_cancellation_precedes_ecu_ack_and_first_lamp_frame(session, phase):
  session.ready()
  session.sm.request_atc()
  assert session.step(1.22) == [(APRK.request_addr, APRK.extended, 0)]
  extended_ack = (APRK.response_addr, b"\x02\x50\x03" + bytes(5), 0)
  disable_ack = (APRK.response_addr, b"\x02\x68\x03" + bytes(5), 0)
  if phase != "extended":
    assert session.step(1.24, extended_ack) == [(APRK.request_addr, APRK.disable, 0)]
  if phase == "quiet":
    assert session.step(1.26, disable_ack) == []
  assert session.signals.session.state == phase
  session.sm.model.meta.navMapValid = False
  ack = extended_ack if phase == "extended" else disable_ack
  now = {"extended": 1.24, "disable": 1.26, "quiet": 1.39}[phase]
  assert session.step(now, ack) == [(APRK.request_addr, APRK.enable, 0)]
  assert session.signals.session.state == "restore_enable"


@pytest.mark.parametrize("condition", ["steeringPressed", "brakePressed", "gasPressed", "leftBlinker", "canTimeout",
                                      "steerFaultPermanent", "steerFaultTemporary", "steeringDisengage", "rightBlindspot", "lever", "button",
                                      "invalid_can", "stalk", "stalk_crc", "map_loss", "cancel", "modelV2", "carControl", "manual", "toggle"])
def test_atc_cancels_active_spas_without_sending_another_indicator(session, condition):
  activate_atc(session)
  sm = session.sm
  frames = []
  if condition in ("steeringPressed", "brakePressed", "gasPressed", "leftBlinker", "canTimeout",
                   "steerFaultPermanent", "steerFaultTemporary", "steeringDisengage", "rightBlindspot"):
    setattr(sm.cs, condition, True)
  elif condition == "lever":
    sm.cs.blinkerLever = 1
  elif condition == "button":
    sm.cs.buttonEvents = [structs.CarState.ButtonEvent(pressed=True, type=structs.CarState.ButtonEvent.Type.cancel)]
  elif condition == "invalid_can":
    sm.cs.canValid = False
  elif condition in ("stalk", "stalk_crc"):
    frames.append((STALK.addr, b"\xfa\x00\x00\x40" + bytes(4) if condition == "stalk" else bytes(8), 0))
  elif condition == "map_loss":
    sm.model.meta.navMapValid = False
  elif condition == "cancel":
    sm.control.cruiseControl.cancel = True
  elif condition in ("manual", "toggle"):
    # A manual request cannot inherit ATC ownership, even on the same side.
    if condition == "manual":
      sm.model.meta.atcDirection = "none"
    sm.model.meta.laneChangeState = "laneChangeStarting"
    sm.model.meta.desire = "laneChangeRight"
  stale = condition if condition in ("modelV2", "carControl") else None
  assert session.step(1.42, *frames, stale=stale, atc_allowed=condition != "toggle") == [(APRK.request_addr, APRK.enable, 0)]
  assert session.signals.session.state == "restore_enable"
  assert session.signals.cancel_button_count == int(condition == "button")


@pytest.fixture
def make_car(monkeypatch):
  from opendbc.car.hyundai import carstate
  from openpilot.selfdrive.car import card

  enabled = {"OpenpilotEnabledToggle"}
  params = Mock(get=lambda _: None, get_bool=Mock(side_effect=enabled.__contains__))
  monkeypatch.setattr(carstate, "Params", lambda: stub(get=lambda _: str(gen_empty_fingerprint())))
  monkeypatch.setattr(card, "Params", lambda: params)
  for name in ("Ratekeeper", "CruiseController", "CanFaultDiagnostics", "NaviCanDiagnostics"):
    monkeypatch.setattr(card, name, Mock(return_value=None))
  for name in ("sub_sock", "pub_sock", "SubMaster"):
    monkeypatch.setattr(card.messaging, name, Mock(), raising=False)
  monkeypatch.setattr(card.messaging, "PubMaster", lambda services: Mock(sock=dict.fromkeys(services)), raising=False)

  def create(condition=None):
    cp = car_params()
    cp.carFingerprint = CAR.HYUNDAI_IONIQ5_PE
    cp.flags |= int(CAR.HYUNDAI_IONIQ5_PE.config.flags | HyundaiFlags.CANFD_CAMERA_SCC)
    if condition != "no_ccnc":
      cp.exFlags = HyundaiExFlags.CCNC.value
    if condition == "no_safety":
      cp.safetyConfigs[0].safetyParam = 0
    monkeypatch.setattr(card, "REPLAY", condition == "replay")
    return card.Car(interface.CarInterface(cp), Mock()), enabled

  return create


@pytest.mark.parametrize("condition", ["replay", "no_safety", "no_ccnc"])
def test_card_omits_atc_sensors_for_unsupported_sessions(make_car, condition):
  car, _ = make_car(condition)
  assert car.atc_sensors is None
  assert "atcSensors" not in car.pm.sock


@pytest.mark.parametrize("key", ["AutoTurnControl", "NavModelEnabled", "NavigationEnabled"])
def test_card_atc_live_switches_from_disabled_boot(make_car, key, monkeypatch):
  from openpilot.selfdrive.car import card

  car, enabled = make_car()
  assert car.atc_sensors is not None and "atcSensors" in car.pm.sock
  session = make_session(car.spas_signals)
  session.ready()
  car.sm = sm = session.sm
  sm["onroadEvents"] = []
  sm.seen = {"onroadEvents": True}
  sm.updated = {"modelV2": True}
  sm.frame = 0
  car.initialized_prev = True
  car.state_update = lambda: (sm.cs, None)
  car.state_publish = Mock()
  car.controls_update = Mock()
  clock = Mock(monotonic=Mock(side_effect=[1.21, 1.22, 1.23, 1.24, 1.25]))
  monkeypatch.setattr(card, "time", clock)
  car.params.get_bool.reset_mock()

  car.step()
  assert car.pm.send.call_args.args[0] == "atcSensors"
  car.params.get_bool.assert_not_called()
  sm.request_atc()
  # A late ATC lane-change frame must not fall through to a manual request.
  sm.model.meta.laneChangeState = "laneChangeStarting"
  sm.model.meta.desire = "laneChangeRight"
  car.step()
  assert car.controls_update.call_args.args[-1] == []
  sm.model.meta.laneChangeState = "off"
  sm.model.meta.desire = "none"
  enabled.update(("AutoTurnControl", "NavModelEnabled", "NavigationEnabled"))
  car.step()
  assert car.controls_update.call_args.args[-1] == [(APRK.request_addr, APRK.extended, 0)]
  sm.updated["modelV2"] = False
  car.params.get_bool.reset_mock()
  car.step()
  car.params.get_bool.assert_not_called()
  assert car.spas_signals.session.state == "extended"
  sm.updated["modelV2"] = True
  enabled.remove(key)
  car.step()
  assert car.controls_update.call_args.args[-1] == [(APRK.request_addr, APRK.enable, 0)]
  assert car.spas_signals.session.state == "restore_enable"


@pytest.mark.parametrize("state,reason,expected", [
  ("idle", "", "none"), ("active", "", "none"), ("restore_enable", "session_timeout", "timeout"),
  ("restore_default", "disable_timeout", "timeout"), ("restore_stock", "ecu_rejected", "rejected"),
  ("restore_enable", "request_ended", "restoring"), ("failed", "restore_unconfirmed", "failed"),
])
def test_card_publishes_signal_block_independently_of_lamp(make_car, state, reason, expected):
  car, _ = make_car()
  car.sm = sm = Inputs()
  sm["onroadEvents"] = []
  sm.seen, sm.updated, sm.frame = {"onroadEvents": True}, {"modelV2": False}, 5
  car.state_update = lambda: (sm.cs, None)
  car.state_publish = car.controls_update = Mock()
  car.spas_signals.update = Mock(return_value=[])
  car.spas_signals.session.state, car.spas_signals.session.reason = state, reason
  car.step()
  sensors = car.pm.send.call_args.args[1].atcSensors
  assert sensors.signalBlock == expected and sensors.signalActive == (state == "active")


def test_card_publishes_one_tick_cancel_between_sensor_snapshots(make_car):
  car, _ = make_car()
  car.sm = sm = Inputs()
  sm["onroadEvents"] = []
  sm.seen, sm.updated = {"onroadEvents": True}, {"modelV2": False}
  car.state_update = lambda: (sm.cs, None)
  car.state_publish = car.controls_update = Mock()
  car.spas_signals.cancel_button_count = 255
  for i in range(6):
    sm.frame = i
    sm.cs.buttonEvents = ([structs.CarState.ButtonEvent(pressed=i == 2, type=structs.CarState.ButtonEvent.Type.cancel)]
                          if i in (2, 3) else [])
    car.step()
  counts = [args[1].atcSensors.cancelButtonCount for args, _ in car.pm.send.call_args_list if args[0] == "atcSensors"]
  assert counts == [255, 0]


def test_card_passes_spas_hud_override_to_hyundai_controller_as_reader(session, monkeypatch):
  from opendbc.car.hyundai import carstate
  from openpilot.selfdrive.car.card import Car

  monkeypatch.setattr(carstate, "Params", lambda: stub(get=lambda _: str(gen_empty_fingerprint())))
  cp = car_params()
  cp.carFingerprint = CAR.HYUNDAI_IONIQ5_PE
  cp.flags |= int(CAR.HYUNDAI_IONIQ5_PE.config.flags | HyundaiFlags.CANFD_CAMERA_SCC)
  car = Car.__new__(Car)
  car.CI = interface.CarInterface(cp)
  car.CI.update([])
  car.spas_signals = session.signals
  car.sm = Mock(valid={"modelV2": False}, all_alive=lambda _: True)
  car.initialized_prev = True
  car.cruise_controller = Mock()
  car.send_can = Mock()
  car.can_log_mono_time = 0
  session.ready()
  control = session.sm.control.as_reader()

  car.controls_update(session.sm.cs, control)
  assert car.CC_prev is control
  # The ATC marker suppresses ADRV hold even before SPAS owns the lamps.
  car.sm = session.sm
  car.sm.valid = {"modelV2": True}
  car.sm.all_alive = lambda _: True
  session.sm.request_atc(15)
  car.controls_update(session.sm.cs, control)
  assert not session.signals.owns_blinker
  assert car.CC_prev.hudControl.suppressBlinkerHold
  assert not control.hudControl.suppressBlinkerHold
  session.sm.model.meta.atcDirection = "none"
  car.controls_update(session.sm.cs, control)
  assert car.CC_prev is control
  session.sm.request()
  outgoing = session.step(1.22)
  assert car.spas_signals.owns_blinker
  car.controls_update(session.sm.cs, control, outgoing)
  assert car.CC_prev.hudControl.suppressBlinkerHold
  assert not control.hudControl.suppressBlinkerHold
  assert car.send_can.call_args.args[1][-len(outgoing):] == outgoing


@pytest.mark.parametrize("condition", ["not_initialized", "park", "controls_disallowed"])
def test_transport_does_not_take_over_without_live_driving_controls(session, condition):
  session.ready()
  session.sm.request()
  if condition == "park":
    session.sm.cs.gearShifter = "park"
  elif condition == "controls_disallowed":
    session.sm.panda.controlsAllowed = False
  assert session.step(1.22, initialized=condition != "not_initialized") == []
  assert not session.signals.owns_blinker


def sync_params(monkeypatch, *, missing=None, candidate=CAR.HYUNDAI_IONIQ5_PE, wrong_len=False):
  options = {"CanfdBlinkerControl", "CanfdBlinkerSync", "CameraSccEnable", "IsHda2"} - {missing}
  params = stub(get_bool=options.__contains__)
  monkeypatch.setattr(interface, "Params", lambda: params)
  monkeypatch.setattr(hyundaicanfd, "Params", lambda: params)
  fingerprint = gen_empty_fingerprint()
  fingerprint[0] = {0x165: 24, 0x16A: 16 if wrong_len else 32, STALK.addr: 8, 0x1CF: 8}
  fingerprint[1] = {0x110: 32, 0x165: 16, STALK.addr: 24}
  return interface.CarInterface.get_params(candidate, fingerprint, [], False, False, False)


@pytest.mark.parametrize("case", ["master_off", "camera_off", "wrong_len", "other_car", "both", "legacy", "sync"])
def test_sync_requires_supported_opt_in_and_matching_panda(monkeypatch, case):
  missing = {"master_off": "CanfdBlinkerControl", "camera_off": "CameraSccEnable", "legacy": "CanfdBlinkerSync"}
  cp = sync_params(monkeypatch, missing=missing.get(case), wrong_len=case == "wrong_len",
                   candidate=CAR.KIA_EV6 if case == "other_car" else CAR.HYUNDAI_IONIQ5_PE)
  if case == "both":
    cp.safetyConfigs[0].safetyParam |= HyundaiSafetyFlags.CANFD_SPAS_BLINKERS.value
  signals = SpasSignals(cp)
  if case == "sync":
    assert signals.signal_sync and cp.safetyConfigs[0].safetyParam == 9373
  elif case == "legacy":
    assert signals.session is not None and not signals.signal_sync and cp.safetyConfigs[0].safetyParam == 5277
  else:
    assert signals.session is None


@pytest.fixture
def sync_session(monkeypatch):
  cp = sync_params(monkeypatch)
  session = make_session(SpasSignals(cp))
  session.sm.panda.safetyParam = cp.safetyConfigs[0].safetyParam
  session.ready()
  session.sm.request_atc(10)
  assert session.signals.signal_sync
  return session


def stock_tick(counter):
  return [frame(address, counter, None, 0) for address in SPAS.sizes]


def test_sync_needs_panda_echo_and_lamp_is_independent(sync_session):
  s = sync_session
  assert s.step(1.21) == [frame(SPAS.indicator_addr, 10, "right", 0)]
  assert s.step(1.215) == []
  assert s.signals.session.state == "sync_wait"
  assert s.step(1.22, *stock_tick(11), frame(SPAS.indicator_addr, 12, "right", 128)) == [frame(SPAS.indicator_addr, 11, "right", 0)]
  assert s.signals.session.state == "active" and not s.sm.cs.blinkerLamp
  assert s.step(1.23, atc_allowed=False) == [frame(SPAS.indicator_addr, 11, None, 0)]
  assert not s.signals.owns_blinker
  assert s.step(1.24, *stock_tick(12)) == []


@pytest.mark.parametrize("case", ["opposite", "checksum", "counter", "rejected", "timeout", "no_return", "late_return"])
def test_sync_no_diagnostic_retry_after_failed_submission(sync_session, case):
  s = sync_session
  s.step(1.21)
  tick, bus = 11, 192 if case == "rejected" else 128
  if case in ("timeout", "no_return", "late_return"):
    for tick in range(11, 17):
      extras = [frame(SPAS.indicator_addr, 12, "right", 128)] if case == "timeout" and tick == 11 else []
      s.step(1. + .02 * tick, *stock_tick(tick), *extras)
    tick = 17 if case != "timeout" else 18
  data = frame(SPAS.indicator_addr, tick + int(case != "counter"), "left" if case == "opposite" else "right", bus).dat
  returns = [] if case in ("timeout", "no_return") else [(SPAS.indicator_addr, bytes(32) if case == "checksum" else data, bus)]
  expected = [] if case == "rejected" else [frame(SPAS.indicator_addr, tick, None, 0)]
  assert s.step(1. + .02 * tick + .001, *stock_tick(tick), *returns) == expected
  assert s.signals.signal_block == ("timeout" if case in ("timeout", "no_return", "late_return") else "rejected")
  assert s.step(1.40, *stock_tick(tick + 1), atc_allowed=False) == []
  assert s.step(1.42, *stock_tick(tick + 2)) == []


@pytest.mark.parametrize("veto", ["gasPressed", "brakePressed", "steeringPressed", "blinkerLever", "leftBlinker", "canTimeout", "stationary",
                                   "stale", "busOff", "errorPassive", "bad_crc", "missed_frame", "safety_param", "driver_stalk"])
def test_sync_cancel_is_local_and_does_not_rearm_during_held_atc(sync_session, veto):
  s = sync_session
  assert s.step(1.21)
  frames = stock_tick(11)
  if veto == "stationary":
    s.sm.cs.vEgo = 0.
  elif veto == "bad_crc":
    frames[0] = (0x165, bytes(24), 0)
  elif veto == "missed_frame":
    frames[0] = frame(0x165, 12, None, 0)
  elif veto == "safety_param":
    s.sm.panda.safetyParam = 5277
  elif veto == "driver_stalk":
    frames.append((STALK.addr, bytes(8), 0))
  elif veto in ("busOff", "errorPassive"):
    setattr(s.sm.panda.canState0, veto, True)
  elif veto != "stale":
    setattr(s.sm.cs, veto, 1 if veto == "blinkerLever" else True)
  expected = [] if veto == "safety_param" else [frame(SPAS.indicator_addr, 11, None, 0)]
  assert s.step(1.22, *frames, stale="modelV2" if veto == "stale" else None) == expected
  assert not s.signals.owns_blinker
  s.sm.cs = Inputs().cs
  assert s.step(1.24, *stock_tick(12)) == []

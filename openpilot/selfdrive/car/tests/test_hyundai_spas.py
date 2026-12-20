from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.hyundai import interface
from opendbc.car.hyundai.spas import APRK, DISABLE, ENABLE, EXTENDED, RESPONSE, SPAS, STALK, frame
from opendbc.car.hyundai.values import CAR, HyundaiFlags, HyundaiSafetyFlags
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
  monkeypatch.setattr(interface, "Params", lambda: SimpleNamespace(get_bool=lambda key: setting and key == "CanfdBlinkerControl"))
  fingerprint = gen_empty_fingerprint()
  fingerprint[bus] = {0x165: 24, 0x16A: 32, STALK: stalk_length, 0x1CF: 8}
  cp = interface.CarInterface.get_params(CAR.KIA_EV6, fingerprint, [], False, False, docs)
  assert bool(cp.flags & HyundaiFlags.CANFD_SPAS_BLINKERS) == expected
  assert bool(cp.safetyConfigs[-1].safetyParam & HyundaiSafetyFlags.CANFD_SPAS_BLINKERS) == expected


class Inputs(dict):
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


@pytest.fixture
def session():
  signals = SpasSignals(car_params())
  sm = Inputs()

  def step(now, *frames, initialized=True, stale=None):
    # Use distinct CLOCK_BOOTTIME and CLOCK_MONOTONIC values.
    stamp = round((now + 8) * 1e9)
    signals.observe([(stamp, frames)], now, stamp)
    sm.recv_time.update(dict.fromkeys(sm, now))
    if stale:
      sm.recv_time[stale] -= .15
    return signals.update(sm.cs, sm, now, initialized)

  def ready():
    for i in range(11):
      stalk = [(STALK, b"\x65" + bytes(7), 0)] if i % 4 == 0 else []
      step(1 + i * 0.02, *[frame(a, i, None, 0) for a in SPAS], *stalk)

  return SimpleNamespace(signals=signals, sm=sm, step=step, ready=ready)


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
  assert session.step(1.22) == [(APRK, EXTENDED, 0)]
  assert session.signals.owns_blinker
  extended_ack = (RESPONSE, b"\x02\x50\x03" + bytes(5), 0)
  assert session.step(1.24, extended_ack) == [(APRK, DISABLE, 0)]
  assert session.step(1.26) == []
  disable_ack = (RESPONSE, b"\x02\x68\x03" + bytes(5), 0)
  assert session.step(1.28, disable_ack) == []
  assert [msg[0] for msg in session.step(1.39)] == list(SPAS)
  session.sm.panda.safetyTxBlocked = 1
  assert session.step(1.41) == [(APRK, ENABLE, 0)]
  assert session.signals.owns_blinker


def activate_atc(session, command=20):
  session.ready()
  session.sm.request_atc(command)
  direction = "left" if command == 15 else "right"
  # Indicate before assigning a model desire, and wait for both ECU replies.
  assert session.sm.model.meta.desire == log.Desire.none
  assert session.sm.model.meta.laneChangeState == log.LaneChangeState.off
  assert session.step(1.22) == [(APRK, EXTENDED, 0)]
  assert session.step(1.24, (RESPONSE, b"\x02\x50\x03" + bytes(5), 0)) == [(APRK, DISABLE, 0)]
  assert session.step(1.26, (RESPONSE, b"\x02\x68\x03" + bytes(5), 0)) == []
  assert session.step(1.32) == []
  assert session.signals.session.state == "quiet"
  assert session.step(1.39) == [frame(address, 11, direction, 0) for address in SPAS]
  assert session.signals.session.state == "active"


@pytest.mark.parametrize("command,desire", [(15, "turnLeft"), (10, "turnRight"), (20, "laneChangeRight"), (23, "laneChangeRight")])
def test_atc_confirmation_execution_and_release(session, command, desire):
  activate_atc(session, command)
  sm = session.sm
  left = command == 15
  sm.cs.leftBlinker, sm.cs.rightBlinker = left, not left
  sm.cs.blinkerLamp = 1 if left else 2
  sm.model.meta.desire = desire
  if desire == "laneChangeRight":
    sm.model.meta.laneChangeState = "laneChangeStarting"
  assert session.step(1.42) == [frame(address, 12, "left" if left else "right", 0) for address in SPAS]
  sm.model.meta.atcDirection = "none"
  sm.model.meta.desire = "none"
  sm.model.meta.laneChangeState = "off"
  assert session.step(1.44) == [(APRK, ENABLE, 0)]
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
  assert session.step(1.22) == [(APRK, EXTENDED, 0)]
  extended_ack = (RESPONSE, b"\x02\x50\x03" + bytes(5), 0)
  disable_ack = (RESPONSE, b"\x02\x68\x03" + bytes(5), 0)
  if phase != "extended":
    assert session.step(1.24, extended_ack) == [(APRK, DISABLE, 0)]
  if phase == "quiet":
    assert session.step(1.26, disable_ack) == []
  assert session.signals.session.state == phase
  session.sm.model.meta.navMapValid = False
  ack = extended_ack if phase == "extended" else disable_ack
  now = {"extended": 1.24, "disable": 1.26, "quiet": 1.39}[phase]
  assert session.step(now, ack) == [(APRK, ENABLE, 0)]
  assert session.signals.session.state == "restore_enable"


@pytest.mark.parametrize("condition", ["steeringPressed", "brakePressed", "gasPressed", "leftBlinker", "canTimeout",
                                      "invalid_can", "stalk", "stalk_crc", "map_loss", "cancel", "modelV2", "carControl", "manual"])
def test_atc_cancels_active_spas_without_sending_another_indicator(session, condition):
  activate_atc(session)
  sm = session.sm
  frames = []
  if condition in ("steeringPressed", "brakePressed", "gasPressed", "leftBlinker", "canTimeout"):
    setattr(sm.cs, condition, True)
  elif condition == "invalid_can":
    sm.cs.canValid = False
  elif condition in ("stalk", "stalk_crc"):
    frames.append((STALK, b"\xfa\x00\x00\x40" + bytes(4) if condition == "stalk" else bytes(8), 0))
  elif condition == "map_loss":
    sm.model.meta.navMapValid = False
  elif condition == "cancel":
    sm.control.cruiseControl.cancel = True
  elif condition == "manual":
    # A manual request cannot inherit ATC ownership, even on the same side.
    sm.model.meta.atcDirection = "none"
    sm.model.meta.laneChangeState = "laneChangeStarting"
    sm.model.meta.desire = "laneChangeRight"
  stale = condition if condition in ("modelV2", "carControl") else None
  assert session.step(1.42, *frames, stale=stale) == [(APRK, ENABLE, 0)]
  assert session.signals.session.state == "restore_enable"


def test_card_passes_spas_hud_override_to_hyundai_controller_as_reader(session, monkeypatch):
  from opendbc.car.hyundai import carstate
  from openpilot.selfdrive.car.card import Car

  monkeypatch.setattr(carstate, "Params", lambda: SimpleNamespace(get=lambda _: str(gen_empty_fingerprint())))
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

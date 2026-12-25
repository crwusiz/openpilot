from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.car import can_diagnostics as diag
from opendbc.can.parser import MessageState


def message(address, **status):
  return MessageState(address, f'MSG_{address}', 8, [], timeout_threshold=100_000_000, **status)


def car_state():
  return SimpleNamespace(canValid=True, canTimeout=False, steerFaultTemporary=False,
                         vEgo=10.0, aEgo=0.0, steeringAngleDeg=0.0, steeringRateDeg=0.0, steeringTorque=0.0,
                         brakePressed=False, gasPressed=False, steeringPressed=False, leftBlinker=False, rightBlinker=False,
                         cruiseState=SimpleNamespace(enabled=False, available=True), buttonEvents=[], gearShifter='drive')


def test_parser_snapshot_uses_parser_clock_and_caps_message_details():
  first = message(1)
  second = message(2, timestamps=deque([800_000_000]))
  third = message(3, ignore_alive=True, counter_fail=diag.MAX_BAD_COUNTER)
  ignored = message(4, ignore_alive=True)
  healthy = message(5, timestamps=deque([950_000_000]))
  states = [first, second, third, ignored, healthy, *(message(i) for i in range(20, 40))]
  parser = SimpleNamespace(bus=2, bus_timeout=False, _last_update_nanos=1_000_000_000,
                           message_states={state.address: state for state in states})

  result = diag.parser_fault_snapshot(parser, 'car')
  assert (result['bus'], result['missing'], result['timed_out'], result['counter_errors']) == (2, 21, 1, 1)
  assert len(result['messages']) == diag.MAX_MESSAGE_DETAILS
  missing, stale, counter = result['messages'][:3]
  assert missing['missing'] and missing['age_ms'] is None
  assert stale['age_ms'] == 200 and stale['timeout_ms'] == 100 and stale['timed_out']
  assert counter['counter_fail'] == diag.MAX_BAD_COUNTER and not counter['missing']


def test_fault_records_no_batch_and_recovery_with_rate_limit(monkeypatch):
  log = Mock()
  clock = Mock()
  monkeypatch.setattr(diag, 'cloudlog', log)
  monkeypatch.setattr(diag, 'BOOTTIME_CLOCK', None)
  monkeypatch.setattr(diag.time, 'monotonic_ns', clock)
  fault = diag.CanFaultDiagnostics()
  cs = car_state()

  def observe(seconds, batches, initialized=True):
    clock.return_value = int(seconds * 1e9)
    fault.observe(batches, cs, None, 2, (), None, initialized=initialized)

  observe(2, [(1_980_000_000, [])], initialized=False)
  observe(2, [], initialized=False)
  clock.assert_not_called()
  observe(2.1, [])
  observe(2.2, [])
  observe(2.24, [(2_240_000_000, [])])
  observe(2.28, [])  # The first good batch did not persist.
  observe(2.3, [(2_300_000_000, [])])
  observe(2.5, [(2_500_000_000, [])])
  observe(2.6, [(2_590_000_000, [])])

  first, second = log.event.call_args_list
  assert first.args == second.args == ('card.can_fault',)
  assert first.kwargs['error'] and first.kwargs['phase'] == 'fault'
  assert first.kwargs['receive_timeout'] and first.kwargs['last_can_age_ms'] == 120
  assert first.kwargs['can_valid'] and not first.kwargs['can_bus_timeout']
  assert second.kwargs['phase'] == 'recovered' and second.kwargs['duration_ms'] == 200
  assert second.kwargs['boot_ns'] == 2_600_000_000 and second.kwargs['last_can_age_ms'] == 10


def test_radar_fault_continues_between_radar_publications(monkeypatch):
  log = Mock()
  clock = Mock()
  monkeypatch.setattr(diag, 'cloudlog', log)
  monkeypatch.setattr(diag, 'BOOTTIME_CLOCK', None)
  monkeypatch.setattr(diag.time, 'monotonic_ns', clock)
  fault = diag.CanFaultDiagnostics()
  cs = car_state()
  radar = SimpleNamespace(bus=1, bus_timeout=True, _last_update_nanos=1_000_000_000, message_states={})
  batches = [(1_000_000_000, [])]

  for i, result in enumerate((True, None, False, None), 1):
    clock.return_value = i * 1_000_000_000
    rd = None if result is None else SimpleNamespace(errors=SimpleNamespace(canError=result))
    fault.observe(batches, cs, rd, 0, (), radar, initialized=True)

  samples = [call.kwargs for call in log.event.call_args_list]
  assert [sample['phase'] for sample in samples] == ['fault', 'fault', 'recovered']
  assert samples[1]['radar_can_error'] and samples[1]['parsers'][0]['role'] == 'radar'
  assert not samples[-1]['radar_can_error']


@pytest.mark.parametrize('repeat,parser_fault,expected', [
  (False, False, []),
  (True, False, ['fault', 'recovered']),
  (False, True, ['fault', 'recovered']),
])
def test_receive_gap_needs_confirmation_only_for_an_isolated_short_timeout(monkeypatch, repeat, parser_fault, expected):
  log = Mock()
  clock = Mock()
  monkeypatch.setattr(diag, 'cloudlog', log)
  monkeypatch.setattr(diag, 'BOOTTIME_CLOCK', None)
  monkeypatch.setattr(diag.time, 'monotonic_ns', clock)
  fault = diag.CanFaultDiagnostics()
  cs = car_state()

  def observe(now_ms, received, timeout_count):
    clock.return_value = now_ms * 1_000_000
    can_list = [((now_ms - 6) * 1_000_000, [])] if received else []
    fault.observe(can_list, cs, None, timeout_count, (), None, initialized=True)

  observe(1000, True, 0)
  cs.canValid = not parser_fault
  observe(1023, False, 1)  # Last batch age 29ms, like the short gaps on 12/3.
  cs.canValid = True
  observe(1038, True, 1)
  if repeat:
    observe(1062, False, 2)  # Second pause before sustained recovery.
  observe(1075, True, 1 + repeat)
  observe(1330, True, 1 + repeat)

  samples = [call.kwargs for call in log.event.call_args_list]
  assert [sample['phase'] for sample in samples] == expected
  if expected:
    assert samples[0]['duration_ms'] == (39 if repeat else 0)
    assert samples[0]['motion_before_fault'][0]['before_ms'] == 29
    assert samples[-1]['duration_ms'] == (52 if repeat else 15)


def test_valid_can_temporary_steering_fault_preserves_only_recent_received_motion(monkeypatch):
  log = Mock()
  clock = Mock()
  monkeypatch.setattr(diag, 'cloudlog', log)
  monkeypatch.setattr(diag, 'BOOTTIME_CLOCK', None)
  monkeypatch.setattr(diag.time, 'monotonic_ns', clock)
  fault = diag.CanFaultDiagnostics()
  cs = car_state()

  def observe(ms, *, received=True):
    clock.return_value = ms * 1_000_000
    batches = [((ms - 5) * 1_000_000, [])] if received else []
    fault.observe(batches, cs, None, int(not received), (), None, initialized=True)

  for ms in range(100, 6200, 20):
    cs.steeringAngleDeg = float(ms) / 100
    cs.steeringRateDeg = float('nan')
    cs.gasPressed = ms >= 3000
    cs.rightBlinker = ms >= 4100
    observe(ms)
  clock.assert_not_called()
  assert not log.event.called

  cs.steerFaultTemporary = True
  cs.steeringRateDeg = 248.0
  cs.gearShifter = 'reverse'
  observe(6200)
  first = log.event.call_args.kwargs
  assert first['steer_fault_temporary'] and first['can_valid'] and not first['receive_timeout']
  assert first['steer_fault_boot_ns'] == 6_195_000_000
  assert first['fault_start_boot_ns'] == 6_200_000_000
  assert first['motion_at_report']['steering_rate_dps'] == 248.0
  assert first['motion_at_report']['gear'] == 'reverse'
  assert first['motion_at_report']['can_boot_ns'] == first['steer_fault_boot_ns']
  context = first['motion_before_fault']
  assert len(context) == 25 and all(0 < s['before_ms'] <= 5000 for s in context)
  assert context[-1]['before_ms'] == 105 and context[-1]['steering_deg'] == 61
  assert context[-1]['steering_rate_dps'] is None and context[-1]['speed_kph'] == 36
  assert context[-1]['gear'] == 'drive'
  assert not context[0]['gas'] and context[-1]['gas'] and context[-1]['right_blinker']

  observe(6300)
  log.event.assert_called_once()
  cs.steerFaultTemporary = False
  observe(6380)
  observe(6640)
  recovered = log.event.call_args.kwargs
  assert recovered['phase'] == 'recovered' and recovered['steer_fault_boot_ns'] == first['steer_fault_boot_ns']
  assert 'motion_before_fault' not in recovered


def test_button_edges_and_steering_onset_survive_timeout_and_rate_limit(monkeypatch):
  log, clock = Mock(), Mock()
  monkeypatch.setattr(diag, 'cloudlog', log)
  monkeypatch.setattr(diag, 'BOOTTIME_CLOCK', None)
  monkeypatch.setattr(diag.time, 'monotonic_ns', clock)
  fault, cs = diag.CanFaultDiagnostics(), car_state()

  def observe(ms, *, button=None, received=True):
    clock.return_value = ms * 1_000_000
    cs.buttonEvents = [] if button is None else [SimpleNamespace(type='decelCruise', pressed=button)]
    fault.observe([((ms - 5) * 1_000_000, [])] if received else [], cs, None, 1, (), None, initialized=True)

  observe(1000, button=True)  # Outside the history window.
  observe(8000)
  observe(8010, button=True)
  cs.cruiseState.enabled = True
  observe(8060, button=False)
  cs.brakePressed, cs.cruiseState.enabled = True, False
  observe(8090)
  observe(8180, button=True, received=False)
  first = log.event.call_args.kwargs
  edges = first['control_edges']
  assert [e['can_boot_ns'] for e in edges] == [8_005_000_000, 8_055_000_000, 8_085_000_000]
  assert [(e['button'], e['pressed']) for e in edges if 'button' in e] == [('decelCruise', True), ('decelCruise', False)]
  assert edges[1]['cruise_enabled'] and not edges[2]['cruise_enabled'] and edges[2]['brake']
  assert first['steer_fault_boot_ns'] is None
  cs.steerFaultTemporary = True
  cs.steeringAngleDeg = 18
  observe(8300)
  cs.steeringAngleDeg = 0
  cs.steerFaultTemporary = False
  observe(8320, received=False)
  cs.canValid = False
  observe(8340, button=True)
  cs.canValid = True
  observe(8390)
  observe(8650)
  assert log.event.call_count == 2
  recovery = log.event.call_args.kwargs
  assert recovery['phase'] == 'recovered'
  assert recovery['motion_at_steer_fault']['steering_deg'] == 18
  assert recovery['steer_fault_boot_ns'] == 8_295_000_000
  assert recovery['steer_clear_boot_ns'] == 8_385_000_000
  assert [e['steer_fault_temporary'] for e in recovery['control_edges']] == [True, False]
  observe(9000, received=False)
  assert log.event.call_args.kwargs['steer_fault_boot_ns'] is None
  assert 'steer_clear_boot_ns' not in log.event.call_args.kwargs


@pytest.mark.parametrize("toi,aci", [(1, 0), (0, 2), (1, 1)])
def test_mdps_snapshot_reads_only_observed_indications(toi, aci):
  class Existing(dict):
    def __getitem__(self, key):
      raise AssertionError("Diagnostics must not register a message")

  values = {"LKA_ToiFailStat": toi, "ADAS_AciFault_Lv2": aci, "unrelated": 27}
  parser = SimpleNamespace(bus=1, vl=Existing(MDPS=values), ts_nanos={"MDPS": {"LKA_ToiFailStat": 99}})
  assert diag._steering_fault_signals([SimpleNamespace(vl=Existing()), parser], 100) == {
    "mdps_bus": 1, "mdps_boot_ns": 99, "mdps_lka_toi_fail": toi, "mdps_adas_aci_fault_lv2": aci,
  }
  assert diag._steering_fault_signals([parser], 98) == {}
  parser.ts_nanos.clear()
  assert diag._steering_fault_signals([parser], 100) == {}


def test_parking_fault_keeps_observed_lamp_and_panda_counters(monkeypatch):
  class Messages(dict):
    valid = {"carControl": True, "pandaStates": True}
    alive = valid.copy()
    logMonoTime = {"carControl": 99, "pandaStates": 75}

  log = Mock()
  monkeypatch.setattr(diag, "cloudlog", log)
  monkeypatch.setattr(diag, "BOOTTIME_CLOCK", None)
  monkeypatch.setattr(diag.time, "monotonic_ns", lambda: 102)
  values = {"LKA_ToiFailStat": 0, "ADAS_AciFault_Lv2": 4, "WarningLamp": 0, "ADAS_ActiveStat_Lv2": 1}
  parser = SimpleNamespace(bus=4, vl={"MDPS": values}, ts_nanos={"MDPS": dict.fromkeys(values, 100)})
  panda = SimpleNamespace(txBufferOverflow=0, rxBufferOverflow=0, safetyTxBlocked=28, spiErrorCount=0)
  sm = Messages(carControl=SimpleNamespace(enabled=True, latActive=False, actuators=SimpleNamespace(steeringAngleDeg=22.5)),
                pandaStates=[None, panda])
  cs = car_state()
  cs.steerFaultTemporary, cs.gearShifter = True, "reverse"
  diag.CanFaultDiagnostics().observe([(100, [])], cs, None, 0, [parser], None, initialized=True, sm=sm)
  motion = log.event.call_args.kwargs["motion_at_steer_fault"]
  assert motion["mdps_warning_lamp"] == 0 and motion["mdps_adas_active_lv2"] == 1
  assert not motion["lat_active"] and motion["control_mono_ns"] == 99
  assert motion["control_enabled"] and motion["requested_angle_deg"] == 22.5
  assert motion["panda_index"] == 1 and motion["panda_mono_ns"] == 75
  assert motion["tx_buffer_overflow"] == motion["rx_buffer_overflow"] == motion["spi_error_count"] == 0
  assert motion["safety_tx_blocked"] == 28
  parser.ts_nanos["MDPS"]["WarningLamp"] = 90
  assert "mdps_warning_lamp" not in diag._steering_fault_signals([parser], 100)
  sm.alive["carControl"] = False
  assert diag._steering_context(sm, None) == diag._steering_context(sm, 8) == {}
  sm.valid["pandaStates"] = False
  assert diag._steering_context(sm, 4) == {}


def test_control_edges_are_bounded_and_reset_on_clock_regression():
  fault, cs = diag.CanFaultDiagnostics(), car_state()
  for stamp in range(1, 100):
    cs.brakePressed = not cs.brakePressed
    fault.observe([(stamp, [])], cs, None, 0, (), None, initialized=True)
  assert len(fault._controls) == diag.MAX_CONTROL_EDGES
  fault.observe([(1, [])], cs, None, 0, (), None, initialized=True)
  assert not fault._controls

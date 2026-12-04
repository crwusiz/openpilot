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
                         cruiseState=SimpleNamespace(enabled=False), gearShifter='drive')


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

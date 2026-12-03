from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

from openpilot.selfdrive.car import can_diagnostics as diag
from opendbc.can.parser import MessageState


def message(address, **status):
  return MessageState(address, f'MSG_{address}', 8, [], timeout_threshold=100_000_000, **status)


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
  cs = SimpleNamespace(canValid=True, canTimeout=False)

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
  cs = SimpleNamespace(canValid=True, canTimeout=False)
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

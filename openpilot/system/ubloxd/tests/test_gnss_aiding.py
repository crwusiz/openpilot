from datetime import UTC, datetime
from unittest.mock import Mock, call

import pytest

from openpilot.cereal import log
from openpilot.common.testing import stub
from openpilot.system.ubloxd import pigeond


def last_position(age_s=3600, *, valid=True, fix=True, latitude=37.):
  event = log.Event.new_message()
  event.valid = valid
  gps = event.init('gpsLocationExternal')
  gps.hasFix = fix
  gps.unixTimestampMillis = int((datetime.now(UTC).timestamp() - age_s) * 1000)
  gps.latitude, gps.longitude, gps.altitude = latitude, 127., 45.
  return event.to_bytes()


@pytest.mark.parametrize('values', [
  {'age_s': -60}, {'age_s': 8 * 86400}, {'valid': False}, {'fix': False}, {'latitude': float('nan')}, {'latitude': 91.},
])
def test_reject_invalid_start_position(monkeypatch, values):
  monkeypatch.setattr(pigeond, 'Params', lambda: stub(get=lambda key: last_position(**values)))
  receiver = Mock()
  pigeond.send_position(receiver)
  receiver.send_with_ack.assert_not_called()


def test_clock_recovery_without_network_and_receiver_restart(monkeypatch):
  # No AssistNow thread. Simulate a delayed wall clock and more than five minutes of live data.
  now = 0.
  receiver = Mock()
  def receive():
    nonlocal now
    now += 1.
    return b'\x00' if now == 15. else b'\xb5\x62'

  receiver.receive.side_effect = receive
  publisher = Mock()
  monkeypatch.setattr(pigeond, 'TTYPigeon', lambda: receiver)
  monkeypatch.setattr(pigeond, 'init', lambda device: True)
  monkeypatch.setattr(pigeond, 'time', stub(monotonic=lambda: now))
  monkeypatch.setattr(pigeond, 'threading', Mock())
  monkeypatch.setattr(pigeond.messaging, 'PubMaster', lambda services: publisher)
  monkeypatch.setattr(pigeond, 'system_time_valid', lambda: now >= 11.)
  monkeypatch.setattr(pigeond, 'Params', lambda: stub(get=lambda key: last_position()))
  sent = []
  receiver.send_with_ack.side_effect = lambda msg, ack: sent.append((now, msg[6], ack))
  pigeond.run_receiving(duration=330)
  assert sent == [(t, kind, pigeond.UBLOX_ASSIST_ACK) for t in (11., 15.) for kind in (0x10, 0x01)]
  assert publisher.send.call_count == 329
  receiver.send.assert_not_called()


@pytest.mark.parametrize('outcome', [True, False, TimeoutError(), OSError()])
def test_save_only_after_stop_and_always_power_down(monkeypatch, outcome):
  receiver = Mock()
  receiver.wait_for_ack.side_effect = [outcome]
  monkeypatch.setattr(pigeond, 'set_power', receiver.power)
  with pytest.raises(SystemExit):
    pigeond.deinitialize_and_exit(receiver)
  assert receiver.mock_calls == [
    call.send(pigeond.UBLOX_STOP), call.send(pigeond.UBLOX_BACKUP),
    call.wait_for_ack(ack=pigeond.UBLOX_SOS_ACK, nack=pigeond.UBLOX_SOS_NACK), call.power(False),
  ]
  for packet in (pigeond.UBLOX_STOP, pigeond.UBLOX_BACKUP):
    assert pigeond.add_ubx_checksum(packet[:-2]) == packet


def test_exit_during_initialization_skips_backup(monkeypatch):
  power = Mock()
  monkeypatch.setattr(pigeond, 'set_power', power)
  with pytest.raises(SystemExit):
    pigeond.deinitialize_and_exit(None)
  power.assert_called_once_with(False)

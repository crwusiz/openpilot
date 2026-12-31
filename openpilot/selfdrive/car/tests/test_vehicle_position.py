import struct
from unittest.mock import Mock

import pytest

from opendbc.car import Bus
from opendbc.car.hyundai.values import CAR, HyundaiFlags
from openpilot.cereal import log
from openpilot.cereal.services import SERVICE_LIST
from openpilot.common.testing import stub
from openpilot.selfdrive.car.vehicle_position import POSITION, VehiclePosition, supports_vehicle_position


def packet(offset=0):
  return struct.pack('<II', 37000000 + offset, 127000000)


def send(sensor, t, data, speed=5., *, bus=0, age_ns=0, address=0x374, valid=True, timeout=False, event_valid=True):
  cs = stub(canValid=valid, canTimeout=timeout, vEgo=speed)
  now = round(t * 1e9)
  # Boot and monotonic clocks may have different offsets after a suspend.
  boot = now + 70_000_000_000
  event = log.Event.new_message(valid=event_valid, logMonoTime=boot - age_ns)
  event.init('can', 1)[0] = {'address': address, 'dat': data, 'src': bus}
  return sensor.update([(boot - age_ns, [(address, data, bus)])], [event.to_bytes()], cs, now, boot)


def ready():
  sensor = VehiclePosition()
  for index in range(3):
    msg = send(sensor, index + 1, packet(45 * index))
    assert msg.valid == (index == 2)
  return sensor


def test_only_the_verified_platform_dbc_and_bus_enable_position():
  ci = Mock()
  ci.CP.brand, ci.CP.carFingerprint, ci.CP.flags = 'hyundai', CAR.HYUNDAI_IONIQ5_PE, int(HyundaiFlags.CANFD)
  pt = Mock(bus=0)
  ci.can_parsers = {Bus.pt: pt}
  msg = Mock(address=0x374, size=8)
  pt.dbc.name_to_msg = {'VEHICLE_POSITION_374': msg}
  assert supports_vehicle_position(ci)
  for attr, key, wrong in [(ci.CP, 'brand', 'other'), (ci.CP, 'flags', 0), (ci.CP, 'carFingerprint', CAR.KIA_EV6),
                           (pt, 'bus', 1), (msg, 'address', 0x206), (msg, 'size', 32)]:
    old = getattr(attr, key)
    setattr(attr, key, wrong)
    assert not supports_vehicle_position(ci)
    setattr(attr, key, old)
  pt.dbc.name_to_msg.clear()
  assert not supports_vehicle_position(ci)
  ci.can_parsers.clear()
  assert not supports_vehicle_position(ci)


def test_vehicle_position_is_an_optional_nonlogged_service():
  assert not SERVICE_LIST['navVehiclePosition'].should_log
  msg = send(ready(), 4, packet(135), age_ns=80_000_000)
  with log.Event.from_bytes(msg.to_bytes()) as evt:
    assert evt.which() == 'navVehiclePosition' and evt.valid and evt.logMonoTime == 3_920_000_000
    pos = evt.navVehiclePosition
    assert pos.latitude == pytest.approx(37.000135, abs=1e-10)
    assert pos.longitude == pytest.approx(127., abs=1e-10)
    assert pos.speed == 5. and pos.status == 'ready'


@pytest.mark.parametrize('kwargs', [{'bus': 2}, {'bus': 128}, {'bus': 130}, {'bus': 192}, {'address': 0x206}])
def test_echo_camera_and_other_messages_are_ignored(kwargs):
  sensor = ready()
  assert send(sensor, 3.1, packet(500), **kwargs) is None
  assert send(sensor, 4., packet(135)).valid


@pytest.mark.parametrize('data', [b'', bytes(7), bytes(9), bytes(8), b'\xff' * 8, struct.pack('<II', 0, 127000000),
                                  struct.pack('<II', 85000001, 127000000), struct.pack('<II', 37000000, 180000001)])
def test_invalid_points_clear_history_and_withhold_coordinates(data):
  sensor = ready()
  msg = send(sensor, 4., data)
  assert not msg.valid and msg.navVehiclePosition.status == 'invalid'
  assert msg.navVehiclePosition.latitude == msg.navVehiclePosition.longitude == 0.
  assert not send(sensor, 5., packet(180)).valid


@pytest.mark.parametrize('kwargs', [{'speed': float('nan')}, {'valid': False}, {'timeout': True}, {'event_valid': False},
                                    {'age_ns': -1}, {'age_ns': POSITION.max_transport_ns}])
def test_bad_transport_or_car_state_revokes_a_fix(kwargs):
  sensor = ready()
  assert not send(sensor, 4., packet(135), **kwargs).valid
  assert not send(sensor, 5., packet(180)).valid


def test_multiple_positions_in_one_burst_are_not_a_fresh_fix():
  sensor = ready()
  cs = stub(canValid=True, canTimeout=False, vEgo=5.)
  frames = [(0x374, packet(135), 0), (0x374, packet(180), 0)]
  msg = sensor.update([(4_000_000_000, frames)], [], cs, 4_000_000_000, 4_000_000_000)
  assert not msg.valid and msg.navVehiclePosition.status == 'discontinuity'
  assert not send(sensor, 5., packet(180)).valid


@pytest.mark.parametrize('t', [2.5, 3., 3.01, 5.])
def test_reordered_burst_or_gap_requires_reacquisition(t):
  sensor = ready()
  msg = send(sensor, t, packet(135))
  assert not msg.valid and msg.navVehiclePosition.status == 'discontinuity'
  assert not send(sensor, t + 1, packet(180)).valid
  assert send(sensor, t + 2, packet(225)).valid


def test_jump_is_discarded_even_when_the_next_point_returns_to_the_original_path():
  sensor = ready()
  msg = send(sensor, 4., packet(488), speed=3.5)  # about 44 m in one second
  assert not msg.valid and msg.navVehiclePosition.status == 'jump'
  assert not send(sensor, 5., packet(180)).valid
  assert not send(sensor, 6., packet(225)).valid
  assert send(sensor, 7., packet(270)).valid


def test_repeated_positions_do_not_renew_the_clock_while_moving():
  sensor = ready()
  assert send(sensor, 4, packet(90)) is None
  assert send(sensor, 5, packet(180)).valid
  assert send(sensor, 6, packet(180)) is None
  frozen = send(sensor, 7, packet(180))
  assert not frozen.valid and frozen.navVehiclePosition.status == 'frozen'
  assert not send(sensor, 8, packet(225)).valid
  assert not send(sensor, 9, packet(270)).valid
  assert send(sensor, 10, packet(315)).valid


def test_stationary_state_keeps_a_live_fix():
  sensor = ready()
  for t in range(4, 30):
    assert send(sensor, t, packet(90), speed=0.).valid

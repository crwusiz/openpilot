import math

import pytest

from openpilot.selfdrive.addon.dashboard.dashboard_mount import MountAdjustment


_STEP_NS = 10_000_000
_START_NS = 1_000_000_000
_LEVEL_FORCE = (0., 0., -9.81)
_RESTING_GYRO = (0., 0., 0.)


def samples(start, count, vector):
  return [(_START_NS + index * _STEP_NS, vector) for index in range(start, start + count)]


def update(adjustment, start, count, force=_LEVEL_FORCE, gyro=_RESTING_GYRO):
  return adjustment.update(samples(start, count, force), samples(start, count, gyro))


def test_reference_needs_half_second_of_still_samples():
  adjustment = MountAdjustment()
  assert update(adjustment, 0, 50) is None
  assert update(adjustment, 50, 1) == (0., 0.)


def test_moving_during_reference_restarts_the_still_window():
  adjustment = MountAdjustment()
  assert update(adjustment, 0, 40) is None
  assert update(adjustment, 40, 10, gyro=(0., .45, 0.)) is None
  assert update(adjustment, 50, 50) is None
  assert update(adjustment, 100, 1) == (0., 0.)


def test_static_bias_does_not_accumulate_heading_change():
  adjustment = MountAdjustment()
  bias = (.005, -.008, .014)
  assert update(adjustment, 0, 51, gyro=bias) == (0., 0.)
  assert update(adjustment, 51, 100, gyro=bias) == (0., 0.)


@pytest.mark.parametrize('degrees', [8., -8.])
def test_pitch_increases_when_lens_points_down(degrees):
  adjustment = MountAdjustment()
  update(adjustment, 0, 51)
  angle = math.radians(degrees)
  tilted_force = (-9.81 * math.sin(angle), 0., -9.81 * math.cos(angle))
  assert update(adjustment, 51, 160, force=tilted_force) == pytest.approx((degrees, 0.), abs=.01)


@pytest.mark.parametrize('degrees', [12., -12.])
def test_heading_compensates_for_mount_pitch_and_roll(degrees):
  adjustment = MountAdjustment()
  pitch = math.radians(25.)
  roll = math.radians(17.)
  down = (math.sin(pitch), math.cos(pitch) * math.sin(roll), math.cos(pitch) * math.cos(roll))
  force = tuple(-9.81 * value for value in down)
  update(adjustment, 0, 51, force=force)
  turn = tuple(-math.radians(degrees) * value for value in down)
  assert update(adjustment, 51, 100, force=force, gyro=turn) == pytest.approx((0., degrees), abs=.07)
  # A stationary sample completes the trapezoid at the end of the turn.
  assert update(adjustment, 151, 1, force=force) == pytest.approx((0., degrees))


def test_optical_roll_does_not_generate_heading():
  adjustment = MountAdjustment()
  force = (-3., 0., -math.sqrt(9.81**2 - 9.))
  update(adjustment, 0, 51, force=force)
  assert update(adjustment, 51, 100, force=force, gyro=(.3, 0., 0.)) == pytest.approx((0., 0.))


@pytest.mark.parametrize('down_deg,roll_deg,left_deg', [(12., 12., 0.), (-12., 12., 0.), (9., -8., 6.), (-9., 8., -6.)])
def test_combined_tilt_roll_and_turn_matches_known_pose_at_sensor_rate(down_deg, roll_deg, left_deg):
  adjustment = MountAdjustment()
  rate_hz, turn_samples = 104, 52
  duration = turn_samples / rate_hz
  pitch, roll, yaw = map(math.radians, (-down_deg, roll_deg, -left_deg))
  for index in range(3 * rate_hz):
    progress = max(0, min(index - rate_hz, turn_samples)) / turn_samples
    theta, phi = pitch * progress, roll * progress
    # Project world gravity and Euler angle rates onto the rotating sensor axes.
    force = (9.81 * math.sin(theta), -9.81 * math.cos(theta) * math.sin(phi), -9.81 * math.cos(theta) * math.cos(phi))
    gyro = _RESTING_GYRO
    if rate_hz < index <= rate_hz + turn_samples:
      gyro = ((roll - yaw * math.sin(theta)) / duration,
              (pitch * math.cos(phi) + yaw * math.sin(phi) * math.cos(theta)) / duration,
              (-pitch * math.sin(phi) + yaw * math.cos(phi) * math.cos(theta)) / duration)
      if index < rate_hz + turn_samples // 2:
        force = (0., 0., -13.)  # Gravity is briefly obscured while moving the mount.
    timestamp = _START_NS + round(index * 1e9 / rate_hz)
    result = adjustment.update([(timestamp, force)], [(timestamp, gyro)])
    if index == rate_hz + turn_samples // 4:
      assert result == pytest.approx((down_deg * progress, left_deg * progress), abs=.1)
  assert result == pytest.approx((down_deg, left_deg), abs=.05)


def test_stale_gap_during_reference_restarts_capture():
  adjustment = MountAdjustment()
  assert update(adjustment, 0, 40) is None
  assert update(adjustment, 80, 50) is None
  assert update(adjustment, 130, 1) == (0., 0.)


def test_active_measurement_rejects_interruption():
  adjustment = MountAdjustment()
  assert update(adjustment, 0, 51) == (0., 0.)
  with pytest.raises(ValueError, match='interrupted'):
    adjustment.update(samples(51, 20, _LEVEL_FORCE), [])


@pytest.mark.parametrize('force', [(0., 0., 0.), (0., 0., -13.)])
def test_continuous_unusable_acceleration_expires_even_when_both_sensors_publish(force):
  adjustment = MountAdjustment()
  assert update(adjustment, 0, 51) == (0., 0.)
  assert update(adjustment, 51, 50, force=force) == (0., 0.)
  with pytest.raises(ValueError, match='Gravity'):
    update(adjustment, 101, 1, force=force)


def test_brief_disturbances_end_when_a_new_gravity_sample_arrives():
  adjustment = MountAdjustment()
  assert update(adjustment, 0, 51) == (0., 0.)
  for start in (51, 92, 133):
    assert update(adjustment, start, 40, force=(0., 0., -14.)) == (0., 0.)
    assert update(adjustment, start + 40, 1) == (0., 0.)


@pytest.mark.parametrize('accel, gyro', [
  (samples(50, 1, _LEVEL_FORCE), []),
  ([], samples(51, 1, (0., math.nan, 0.))),
])
def test_active_measurement_rejects_invalid_or_duplicate_samples(accel, gyro):
  adjustment = MountAdjustment()
  update(adjustment, 0, 51)
  with pytest.raises(ValueError, match='Invalid or out-of-order'):
    adjustment.update(accel, gyro)


def test_nearly_vertical_reference_is_unavailable():
  adjustment = MountAdjustment()
  with pytest.raises(ValueError, match='vertical'):
    update(adjustment, 0, 51, force=(-9.81, 0., 0.))

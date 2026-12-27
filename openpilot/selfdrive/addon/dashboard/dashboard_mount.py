from dataclasses import dataclass
from heapq import merge
import math


Vector = tuple[float, float, float]
TimedVector = tuple[int, Vector]


@dataclass(frozen=True, slots=True)
class ImuConfig:
  gravity_m_s2: float = 9.81
  gravity_tolerance_m_s2: float = 0.8
  max_still_accel_change_m_s2: float = 0.4
  max_still_gyro_rad_s: float = math.radians(3.)
  max_gyro_rad_s: float = 10.0  # Same sanity limit as locationd.
  reference_ns: int = 500_000_000
  min_reference_samples: int = 8
  max_gap_ns: int = 150_000_000
  max_gravity_age_ns: int = 500_000_000
  gravity_filter_s: float = 0.20
  min_horizontal_projection: float = 0.20


IMU = ImuConfig()


def _mean_update(mean: Vector, sample: Vector, count: int) -> Vector:
  x, y, z = mean
  sx, sy, sz = sample
  return x + (sx - x) / count, y + (sy - y) / count, z + (sz - z) / count


def _pitch(down: Vector) -> float:
  return math.atan2(down[0], math.hypot(down[1], down[2]))


def _rotate_gravity(down: Vector, omega: Vector, dt: float) -> Vector:
  speed = math.hypot(*omega)
  if not speed:
    return down
  # Gravity is fixed in the world. In camera coordinates it rotates by the
  # inverse of the measured body rotation (Rodrigues' rotation formula).
  ax, ay, az = (rate / speed for rate in omega)
  gx, gy, gz = down
  angle = -speed * dt
  c, s = math.cos(angle), math.sin(angle)
  parallel = (1. - c) * (ax * gx + ay * gy + az * gz)
  return (c * gx + s * (ay * gz - az * gy) + parallel * ax,
          c * gy + s * (az * gx - ax * gz) + parallel * ay,
          c * gz + s * (ax * gy - ay * gx) + parallel * az)


class MountAdjustment:
  """Track changes from a stationary reference using camera-frame IMU samples."""

  def __init__(self):
    self._last_accel_ns = 0
    self._last_gyro_ns = 0
    self._last_gravity_ns = 0
    self._clear_reference()
    self._down: Vector | None = None
    self._baseline_pitch = 0.
    self._yaw = 0.
    self._previous_yaw_rate = 0.

  def _clear_reference(self):
    self._still_accel_start_ns = 0
    self._still_gyro_start_ns = 0
    self._still_accel_count = 0
    self._still_gyro_count = 0
    self._mean_accel: Vector = (0., 0., 0.)
    self._gyro_bias: Vector = (0., 0., 0.)

  def _observe_acceleration(self, timestamp_ns: int, sample: Vector, dt: float):
    magnitude = math.hypot(*sample)
    if abs(magnitude - IMU.gravity_m_s2) > IMU.gravity_tolerance_m_s2:
      if self._down is None:
        self._clear_reference()
      return

    self._last_gravity_ns = timestamp_ns
    if self._down is None:
      if self._still_accel_count and math.dist(sample, self._mean_accel) > IMU.max_still_accel_change_m_s2:
        self._clear_reference()
      if not self._still_accel_count:
        self._still_accel_start_ns = timestamp_ns
      self._still_accel_count += 1
      self._mean_accel = _mean_update(self._mean_accel, sample, self._still_accel_count)
    else:
      # The accelerometer measures specific force, which points up at rest.
      ax, ay, az = sample
      gx, gy, gz = self._down
      weight = dt / (IMU.gravity_filter_s + dt)
      x = (1. - weight) * gx - weight * ax / magnitude
      y = (1. - weight) * gy - weight * ay / magnitude
      z = (1. - weight) * gz - weight * az / magnitude
      # x determines camera pitch. Correct roll in the lateral/vertical plane
      # without letting a roll-only accelerometer correction change that pitch.
      lateral_norm = math.hypot(y, z)
      horizontal = math.sqrt(max(0., 1. - x * x))
      if min(lateral_norm, horizontal) < IMU.min_horizontal_projection:
        raise ValueError('Camera direction is nearly vertical')
      scale = horizontal / lateral_norm
      self._down = x, y * scale, z * scale

  def _observe_gyroscope(self, timestamp_ns: int, sample: Vector, dt: float):
    if self._down is None:
      if math.hypot(*sample) > IMU.max_still_gyro_rad_s:
        self._clear_reference()
        return
      if not self._still_gyro_count:
        self._still_gyro_start_ns = timestamp_ns
      self._still_gyro_count += 1
      self._gyro_bias = _mean_update(self._gyro_bias, sample, self._still_gyro_count)
    else:
      omega = (sample[0] - self._gyro_bias[0], sample[1] - self._gyro_bias[1], sample[2] - self._gyro_bias[2])
      self._down = _rotate_gravity(self._down, omega, dt)
      _, y, z = self._down
      if math.hypot(y, z) < IMU.min_horizontal_projection:
        raise ValueError('Camera direction is nearly vertical')
      # Heading depends on gravity's lateral/vertical components. Rotation around
      # the camera's forward axis does not change where it points.
      yaw_rate = -(y * omega[1] + z * omega[2]) / (y * y + z * z)
      self._yaw += 0.5 * (self._previous_yaw_rate + yaw_rate) * dt
      self._previous_yaw_rate = yaw_rate

  def _capture_reference(self):
    if min(self._still_accel_count, self._still_gyro_count) < IMU.min_reference_samples:
      return
    end = min(self._last_accel_ns, self._last_gyro_ns)
    start = max(self._still_accel_start_ns, self._still_gyro_start_ns)
    if end - start < IMU.reference_ns:
      return

    x, y, z = self._mean_accel
    norm = math.hypot(x, y, z)
    if norm < IMU.min_horizontal_projection or math.hypot(y, z) < norm * IMU.min_horizontal_projection:
      raise ValueError('Camera direction is nearly vertical')
    self._down = -x / norm, -y / norm, -z / norm
    self._baseline_pitch = _pitch(self._down)

  def update(self, acceleration: list[TimedVector], gyroscope: list[TimedVector]) -> tuple[float, float] | None:
    """Receive nanosecond timestamps and FRD vectors in m/s² or rad/s.

    Return pitch down and heading left in degrees from the captured reference.
    """
    accel_samples = ((timestamp, False, sample) for timestamp, sample in acceleration)
    gyro_samples = ((timestamp, True, sample) for timestamp, sample in gyroscope)
    # For a shared sensor IRQ, predict up to its timestamp before correcting
    # the estimate with the accelerometer sample taken at that same time.
    for timestamp_ns, is_gyro, sample in merge(gyro_samples, accel_samples, key=lambda event: event[0]):
      previous = self._last_gyro_ns if is_gyro else self._last_accel_ns
      if timestamp_ns <= previous or len(sample) != 3 or not all(math.isfinite(value) for value in sample):
        raise ValueError('Invalid or out-of-order IMU sample')
      if is_gyro and math.hypot(*sample) >= IMU.max_gyro_rad_s:
        raise ValueError('Gyroscope sample is outside its valid range')
      if previous and timestamp_ns - previous > IMU.max_gap_ns:
        if self._down is not None:
          raise ValueError('IMU samples were interrupted')
        # If the other source already restarted capture, retain its newer samples.
        still_samples = self._still_gyro_count if is_gyro else self._still_accel_count
        if still_samples:
          self._clear_reference()
      # Brief vibration may obscure gravity. A fresh timestamp on an unusable
      # accelerometer sample cannot keep an old tilt or yaw projection valid.
      if self._down is not None and timestamp_ns - self._last_gravity_ns > IMU.max_gravity_age_ns:
        raise ValueError('Gravity measurement is unavailable')
      dt = (timestamp_ns - previous) * 1e-9 if previous else 0.

      if is_gyro:
        self._last_gyro_ns = timestamp_ns
        self._observe_gyroscope(timestamp_ns, sample, dt)
      else:
        self._last_accel_ns = timestamp_ns
        self._observe_acceleration(timestamp_ns, sample, dt)

      if self._down is None:
        self._capture_reference()
      elif abs(self._last_accel_ns - self._last_gyro_ns) > IMU.max_gap_ns:
        raise ValueError('IMU samples were interrupted')

    if self._down is None:
      return None
    return math.degrees(_pitch(self._down) - self._baseline_pitch), math.degrees(self._yaw)

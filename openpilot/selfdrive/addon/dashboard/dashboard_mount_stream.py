from collections import deque
from dataclasses import dataclass
from functools import lru_cache
import math
import time

from openpilot.selfdrive.addon.dashboard.dashboard_mount import TimedVector


@dataclass(frozen=True, slots=True)
class StreamConfig:
  sample_max_age_ns: int = 250_000_000
  device_max_age_ns: int = 1_500_000_000  # deviceState is published at 2 Hz.
  sensor_clock_tolerance_ns: int = 100_000_000  # Same IRQ-to-publication tolerance as locationd.
  batch_limit: int = 128  # Bound work on the dashboard event loop when a view reopens.
  stationary_speed_limit: float = 0.1  # m/s
  ignition_off: str = '시동이 켜진 정차 상태에서 장착 조정을 시작하세요.'
  moving: str = '차량 움직임이 감지됐습니다. 정차 후 기준을 다시 잡으세요.'
  lost_status: str = '차량 상태 수신이 끊겼습니다. 정차 상태에서 기준을 다시 잡으세요.'


STREAM = StreamConfig()


def _stationary(event) -> bool | None:
  car = event.carState
  if not car.canValid or car.canTimeout or not all(math.isfinite(v) for v in (car.vEgo, car.vEgoRaw)):
    return None
  return car.standstill and max(abs(car.vEgo), abs(car.vEgoRaw)) < STREAM.stationary_speed_limit


class MountSensorStream:
  """Read the existing sensor publishers without adding a subscriber for each web client."""

  def __init__(self):
    from capnp import KjException
    from openpilot.cereal import messaging

    self.messaging = messaging
    self._read_errors = (messaging.IpcError, KjException)
    try:
      self.car_socket = messaging.sub_sock('carState')
      self.device_socket = messaging.sub_sock('deviceState')
    except messaging.IpcError as error:
      raise RuntimeError('차량 상태를 읽을 수 없습니다.') from error
    self.accel_socket = None
    self.gyro_socket = None
    self.car_status: tuple[int, bool | None] | None = None
    self.device_status: tuple[int, bool | None] | None = None
    self._last_interruption: tuple[int, str] | None = None
    self.acceleration: deque[TimedVector] = deque(maxlen=STREAM.batch_limit)
    self.gyroscope: deque[TimedVector] = deque(maxlen=STREAM.batch_limit)

  def _interrupt(self, timestamp: int, reason: str) -> None:
    # Other clients may next poll after the car has already stopped or a lost signal has recovered.
    if self._last_interruption is None or timestamp >= self._last_interruption[0]:
      self._last_interruption = timestamp, reason

  def _read_status(self, socket, latest, max_age: int, check, reason: str):
    for _ in range(STREAM.batch_limit):
      event = self.messaging.recv_one_or_none(socket)
      if event is None:
        return latest, True
      timestamp = event.logMonoTime
      now = time.monotonic_ns()
      if not 0 < timestamp <= now:
        if latest is not None and latest[1] is True:
          self._interrupt(min(now, latest[0] + max_age), STREAM.lost_status)
        latest = None
        continue
      allowed = check(event) if event.valid else None
      if latest is not None and latest[1] is True:
        if timestamp - latest[0] > max_age:
          self._interrupt(latest[0] + max_age, STREAM.lost_status)
        elif allowed is None:
          self._interrupt(timestamp, STREAM.lost_status)
      if allowed is False:
        self._interrupt(timestamp, reason)
      if latest is None or timestamp >= latest[0]:
        latest = timestamp, allowed
    return latest, False

  def _receive_imu(self, socket, service: str, field: str, history: deque[TimedVector]) -> None:
    for _ in range(STREAM.batch_limit):
      event = self.messaging.recv_one_or_none(socket)
      if event is None:
        break
      if not event.valid:
        continue
      sample = getattr(event, service)
      timestamp = sample.timestamp
      now = time.monotonic_ns()
      if not 0 < timestamp <= now or now - timestamp > STREAM.sample_max_age_ns:
        continue
      if not 0 < event.logMonoTime <= now or abs(timestamp - event.logMonoTime) > STREAM.sensor_clock_tolerance_ns:
        continue
      if (history and timestamp <= history[-1][0]) or sample.which() != field:
        continue
      values = getattr(sample, field).v
      if len(values) == 3:
        x, y, z = values
        # Same sensor-to-camera forward/right/down frame transform as locationd.
        history.append((timestamp, (-z, -y, -x)))

  def read(self, after_accel_ns: int, after_gyro_ns: int, *, started_ns: int) -> tuple[list[TimedVector], list[TimedVector]] | None:
    try:
      return self._read(after_accel_ns, after_gyro_ns, started_ns)
    except self._read_errors as error:
      raise RuntimeError('센서 또는 차량 상태를 읽을 수 없습니다.') from error

  def _read(self, after_accel_ns: int, after_gyro_ns: int, started_ns: int) -> tuple[list[TimedVector], list[TimedVector]] | None:
    self.car_status, car_caught_up = self._read_status(self.car_socket, self.car_status, STREAM.sample_max_age_ns,
                                                       _stationary, STREAM.moving)
    self.device_status, device_caught_up = self._read_status(self.device_socket, self.device_status, STREAM.device_max_age_ns,
                                                             lambda event: event.deviceState.started, STREAM.ignition_off)
    if not (car_caught_up and device_caught_up):
      return None
    now = time.monotonic_ns()
    for status, max_age, reason in ((self.device_status, STREAM.device_max_age_ns, STREAM.ignition_off),
                                    (self.car_status, STREAM.sample_max_age_ns, STREAM.moving)):
      if status is None or status[1] is None or now - status[0] > max_age:
        return None
      if not status[1]:
        raise RuntimeError(reason)
    if self._last_interruption is not None and started_ns <= self._last_interruption[0]:
      raise RuntimeError(self._last_interruption[1])

    # Keep the subscriptions after first use. Reconnecting consumes more native reader slots.
    if self.accel_socket is None:
      self.accel_socket = self.messaging.sub_sock('accelerometer')
    if self.gyro_socket is None:
      self.gyro_socket = self.messaging.sub_sock('gyroscope')
    self._receive_imu(self.accel_socket, 'accelerometer', 'acceleration', self.acceleration)
    self._receive_imu(self.gyro_socket, 'gyroscope', 'gyroUncalibrated', self.gyroscope)
    now = time.monotonic_ns()
    if any(not history or not 0 <= now - history[-1][0] <= STREAM.sample_max_age_ns for history in (self.acceleration, self.gyroscope)):
      return None
    return (
      [sample for sample in self.acceleration if after_accel_ns < sample[0] and 0 <= now - sample[0] <= STREAM.sample_max_age_ns],
      [sample for sample in self.gyroscope if after_gyro_ns < sample[0] and 0 <= now - sample[0] <= STREAM.sample_max_age_ns],
    )


@lru_cache(maxsize=1)
def get_mount_sensor_stream() -> MountSensorStream:
  return MountSensorStream()

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class RoadEventConfig:
  school_zone_start: int = 20
  school_zone_end: int = 21
  speed_bump: int = 22


ROAD_EVENT = RoadEventConfig()


@dataclass(frozen=True, slots=True)
class CameraSourceConfig:
  timeout_s: float = 3.0
  id_max: int = 2**63 - 1
  rear_types: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({
    75: "후면 과속 단속",
    76: "후면 신호·과속 단속",
    86: "후면 구간단속 시작",
    87: "후면 구간단속 종료",
    88: "후면 신호·구간단속 시작",
    89: "후면 신호·구간단속 종료",
  }))


CAMERA_SOURCE = CameraSourceConfig()


def _has_rear_metadata(navi_data):
  return int(getattr(navi_data, "camType", 0)) in CAMERA_SOURCE.rear_types and any(
    getattr(navi_data, key, 0) != 0 for key in ("camRearHoldDist", "camDistanceAge", "camDistanceId")
  )


def camera_limit_distance(navi_data):
  """Return published, already age-compensated distance; never compensate it again."""
  if _has_rear_metadata(navi_data):
    return float(getattr(navi_data, "camLimitSpeedLeftDistPrecise", getattr(navi_data, "camLimitSpeedLeftDist", 0)))
  return float(getattr(navi_data, "camLimitSpeedLeftDist", 0))


def camera_limit_active(navi_data):
  """Point camera validity, including the signed rear-camera hold interval."""
  if navi_data is None or getattr(navi_data, "camLimitSpeed", 0) <= 0:
    return False
  distance = camera_limit_distance(navi_data)
  if not math.isfinite(distance):
    return False
  if _has_rear_metadata(navi_data):
    hold = float(getattr(navi_data, "camRearHoldDist", 0))
    age = float(getattr(navi_data, "camDistanceAge", 0))
    sample_id = getattr(navi_data, "camDistanceId", 0)
    return (math.isfinite(hold) and hold > 0 and math.isfinite(age) and 0 <= age < CAMERA_SOURCE.timeout_s
            and isinstance(sample_id, int) and not isinstance(sample_id, bool) and 0 < sample_id <= CAMERA_SOURCE.id_max and distance >= -hold)
  return distance > 0


def rear_camera_hold_active(navi_data):
  return camera_limit_active(navi_data) and _has_rear_metadata(navi_data) and camera_limit_distance(navi_data) <= 0


class CameraDistanceTracker:
  """Keep a source distance sample alive only for its own lifetime, even on UDP retransmission."""
  last_time: float | None
  last_raw_distance: float | None
  last_camera_signature: tuple[int, int, float] | None
  frozen_time: float
  legacy_sample: tuple[float, int, int] | None
  legacy_distance: float
  source_id: int
  source_distance: float
  source_signature: tuple[int, int, float] | None
  travelled: float
  effective_age: float
  expired: bool

  def __init__(self):
    self.reset()

  def reset(self):
    self.last_time = None
    self.last_raw_distance = None
    self.last_camera_signature = None
    self.frozen_time = 0.0
    self.legacy_sample = None
    self.legacy_distance = 0.0
    self.source_id = 0
    self.source_distance = 0.0
    self.source_signature = None
    self.travelled = 0.0
    self.effective_age = 0.0
    self.expired = False

  def update(self, raw_distance: float, cam_type: int, cam_speed: int, rear_hold_dist: float, source_age: float,
             source_id: int, received_at: float, now: float, v_ego: float) -> tuple[float, float, bool]:
    dt = max(now - self.last_time, 0.0) if self.last_time is not None else 0.0
    self.last_time = now
    speed = max(float(v_ego), 0.0) if math.isfinite(v_ego) else 0.0
    since_received = max(now - received_at, 0.0)
    rear_metadata = cam_type in CAMERA_SOURCE.rear_types and (rear_hold_dist != 0 or source_age != 0 or source_id != 0)
    signature = (cam_type, cam_speed, rear_hold_dist)

    if raw_distance > 0 or rear_metadata:
      if raw_distance == self.last_raw_distance and signature == self.last_camera_signature:
        if speed > 1.0:
          self.frozen_time += dt
      else:
        self.frozen_time = 0.0
      self.last_raw_distance = raw_distance
      self.last_camera_signature = signature
    else:
      self.last_raw_distance = None
      self.last_camera_signature = None
      self.frozen_time = 0.0

    if not rear_metadata:
      if self.source_id:
        self.expired = True
        self.effective_age += dt
      # Legacy senders repeat the previous distance before the next sample.
      # A fresh UDP timestamp must not rewind travel or revive a passed camera.
      sample = (raw_distance, cam_type, cam_speed)
      if sample != self.legacy_sample:
        self.legacy_distance = max(raw_distance - speed * since_received, 0.0)
        self.legacy_sample = sample
      else:
        self.legacy_distance = max(self.legacy_distance - speed * dt, 0.0)
      distance = self.legacy_distance
      valid = cam_speed > 0 and distance > 0 and self.frozen_time <= CAMERA_SOURCE.timeout_s
      return (distance if valid else 0.0), 0.0, valid

    self.legacy_sample = None
    packet_age = source_age + since_received
    valid_source_id = isinstance(source_id, int) and not isinstance(source_id, bool) and 0 < source_id <= CAMERA_SOURCE.id_max
    if not (math.isfinite(raw_distance) and math.isfinite(rear_hold_dist) and rear_hold_dist > 0
            and math.isfinite(source_age) and source_age >= 0 and valid_source_id and cam_speed > 0):
      if valid_source_id and source_id >= self.source_id:
        self.source_id = source_id
        self.expired = True
        self.effective_age = max(self.effective_age + dt, packet_age)
        return 0.0, self.effective_age, False
      return 0.0, packet_age, False
    if source_id < self.source_id:
      return 0.0, packet_age, False

    if source_id != self.source_id:
      self.source_id = source_id
      self.source_distance = raw_distance
      self.source_signature = signature
      self.travelled = speed * packet_age
      self.effective_age = packet_age
      self.expired = False
    else:
      if signature != self.source_signature:
        self.expired = True
        self.effective_age = max(self.effective_age + dt, packet_age)
        return 0.0, self.effective_age, False
      next_age = self.effective_age + dt
      self.travelled += speed * (dt + max(packet_age - next_age, 0.0))
      self.effective_age = max(next_age, packet_age)

    distance = self.source_distance - self.travelled
    self.expired = (self.expired or self.effective_age >= CAMERA_SOURCE.timeout_s or distance < -rear_hold_dist
                    or self.frozen_time > CAMERA_SOURCE.timeout_s)
    return (0.0 if self.expired else distance), self.effective_age, not self.expired

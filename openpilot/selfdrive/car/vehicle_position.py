"""Read the optional IONIQ 5 PE navigation position without adding CAN validity requirements."""
import math
import struct
from dataclasses import dataclass

from opendbc.car import Bus
from opendbc.car.hyundai.values import CAR, HyundaiFlags
from openpilot.cereal import messaging


@dataclass(frozen=True, slots=True)
class PositionConfig:
  address: int = 0x374
  bus: int = 0
  max_transport_ns: int = 200_000_000
  min_interval_s: float = .5
  max_interval_s: float = 1.5
  required_samples: int = 3
  travel_margin_m: float = 8.
  frozen_distance_m: float = 4.


POSITION = PositionConfig()


def supports_vehicle_position(ci) -> bool:
  cp = ci.CP
  if cp.brand != 'hyundai' or cp.carFingerprint != CAR.HYUNDAI_IONIQ5_PE or not cp.flags & HyundaiFlags.CANFD:
    return False
  # Inspect the configured ECAN parser without subscribing to an extra required message.
  pt = ci.can_parsers.get(Bus.pt)
  if pt is None or pt.bus != POSITION.bus:
    return False
  msg = pt.dbc.name_to_msg.get('VEHICLE_POSITION_374')
  return msg is not None and msg.address == POSITION.address and msg.size == 8


class VehiclePosition:
  """Qualify a 1 Hz position independently of route guidance and vehicle actuation."""
  def __init__(self):
    self.previous: tuple[int, float, float, float] | None = None
    self.samples = 0
    self.unchanged_m = 0.

  def _reset(self):
    self.previous = None
    self.unchanged_m = 0.
    self.samples = 0

  def _check(self, stamp: int, lat: float, lon: float, speed: float) -> str | None:
    previous = self.previous
    self.previous = stamp, lat, lon, speed
    if previous is None:
      self.samples = 1
      return 'checking'
    last, y, x, v = previous
    dt = (stamp - last) * 1e-9
    if not POSITION.min_interval_s <= dt <= POSITION.max_interval_s:
      self.unchanged_m = 0.
      self.samples = 1
      return 'discontinuity'

    travel = (v + speed) * .5 * dt
    # A repeated position is normal at a stop. Do not refresh it indefinitely in motion.
    if lat == y and lon == x:
      self.unchanged_m += travel
      if self.unchanged_m >= POSITION.frozen_distance_m:
        if self.unchanged_m - travel < POSITION.frozen_distance_m:
          # A single repeated sample is common at 1 Hz. Keep the old timestamp
          # so the receiver's 2 s deadline still applies, even if CAN stops.
          return None
        self.samples = 0
        return 'frozen'
    else:
      meters = math.hypot(lat - y, (lon - x) * math.cos(math.radians(y))) * 111195.
      # A one-cycle hold can be followed by two seconds of travel in one report.
      allowed = travel + min(self.unchanged_m, v * POSITION.max_interval_s) + POSITION.travel_margin_m
      self.unchanged_m = 0.
      if meters > allowed:
        self._reset()
        return 'jump'

    self.samples = min(self.samples + 1, POSITION.required_samples)
    return 'ready' if self.samples == POSITION.required_samples else 'checking'

  def update(self, can_list, can_events, cs, now_ns: int, boot_ns: int):
    if not cs.canValid or cs.canTimeout or not math.isfinite(cs.vEgo):
      if self.previous is None:
        return None
      self._reset()
      return self._message('canError', now_ns)

    sample = None
    for index, (stamp, frames) in enumerate(can_list):
      for address, data, bus in frames:
        if address == POSITION.address and bus == POSITION.bus:
          if sample is not None:
            self._reset()
            return self._message('discontinuity', now_ns)
          sample = index, stamp, data
    if sample is None:
      return None

    index, stamp, data = sample
    # can_capnp_to_list preserves event order but drops Event.valid. Check only
    # the 1 Hz envelope containing the position, without changing the CAN parser.
    event = messaging.log_from_bytes(can_events[index])
    age = boot_ns - stamp
    if not event.valid or event.logMonoTime != stamp or len(data) != 8 or stamp <= 0 or not 0 <= age < POSITION.max_transport_ns:
      self._reset()
      return self._message('invalid', now_ns)

    # VEHICLE_POSITION_374 uses two unsigned little-endian microdegree fields.
    lat_e6, lon_e6 = struct.unpack('<II', data)
    if not 0 < lat_e6 <= 85_000_000 or not 0 < lon_e6 <= 180_000_000:
      self._reset()
      return self._message('invalid', now_ns)

    lat, lon, speed = lat_e6 * 1e-6, lon_e6 * 1e-6, max(0., cs.vEgo)
    status = self._check(stamp, lat, lon, speed)
    if status is None:
      return None
    msg = self._message(status, now_ns - age)
    if msg.valid:
      pos = msg.navVehiclePosition
      pos.latitude, pos.longitude, pos.speed = lat, lon, speed
    return msg

  @staticmethod
  def _message(status: str, stamp: int):
    msg = messaging.new_message('navVehiclePosition', valid=status == 'ready', logMonoTime=stamp)
    msg.navVehiclePosition.status = status
    return msg

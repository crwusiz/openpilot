"""Shared shape of a single-channel navigation frame."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FrameConfig:
  size: int = 256
  # This stream has a full-width route ID in SOF and render start in EOF.
  # Carry position provenance atomically in the high bit of its private uint32 frame ID.
  vehicle_mask: int = 1 << 31

  def frame_id(self, sequence: int, vehicle: bool) -> int:
    return (sequence & (self.vehicle_mask - 1)) | (self.vehicle_mask if vehicle else 0)

  @property
  def shape(self) -> tuple[int, int]:
    return (self.size, self.size)

  @property
  def pixels(self) -> int:
    return self.size * self.size


FRAME = FrameConfig()

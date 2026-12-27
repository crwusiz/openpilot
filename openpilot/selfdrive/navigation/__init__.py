"""Shared shape of a single-channel navigation frame."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FrameConfig:
  size: int = 256

  @property
  def shape(self) -> tuple[int, int]:
    return (self.size, self.size)

  @property
  def pixels(self) -> int:
    return self.size * self.size


FRAME = FrameConfig()

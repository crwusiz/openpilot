"""HDMI monitor profiles and startup settings shared by C4 and the standalone Pi receiver."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class ProfileConfig:
  default: str = "1920x480"
  rotations: tuple[int, ...] = (0, 90, 180, 270)
  sizes: Mapping[str, Mapping[str, int]] = field(default_factory=lambda: MappingProxyType({
    "1920x480": MappingProxyType({"width": 1920, "height": 480, "output_width": 480, "output_height": 1920, "rotation": 90}),
    "1920x720": MappingProxyType({"width": 1920, "height": 720, "output_width": 1920, "output_height": 720, "rotation": 0}),
  }))


PROFILE = ProfileConfig()


# Start in landscape until the C4 selects the panel's physical mode and rotation.
@dataclass(frozen=True, slots=True)
class StartupConfig:
  width: int = 1920
  height: int = 480
  rotation: int = 0

  @property
  def size(self) -> tuple[int, int]:
    return (self.width, self.height)


STARTUP = StartupConfig()


@dataclass(frozen=True, slots=True)
class BrightnessConfig:
  default: int = 80
  minimum: int = 10
  maximum: int = 100
  step: int = 10


BRIGHTNESS = BrightnessConfig()


def normalize_hdmi_profile(value):
  if isinstance(value, bytes):
    value = value.decode("utf-8", errors="replace")
  value = value.strip().lower() if isinstance(value, str) else ""
  return value if value in PROFILE.sizes else PROFILE.default

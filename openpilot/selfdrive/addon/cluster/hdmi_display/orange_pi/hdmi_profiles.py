"""HDMI monitor profiles and startup settings shared by C4 and the standalone Pi receiver."""

from types import SimpleNamespace


PROFILE = SimpleNamespace(
  default="1920x480",
  rotations=(0, 90, 180, 270),
  sizes={
    "1920x480": {"width": 1920, "height": 480, "output_width": 480, "output_height": 1920, "rotation": 90},
    "1920x720": {"width": 1920, "height": 720, "output_width": 1920, "output_height": 720, "rotation": 0},
  },
)

# Start in landscape until the C4 selects the panel's physical mode and rotation.
STARTUP = SimpleNamespace(width=1920, height=480, rotation=0)
STARTUP.size = (STARTUP.width, STARTUP.height)

BRIGHTNESS = SimpleNamespace(default=80, minimum=10, maximum=100, step=10)


def normalize_hdmi_profile(value):
  if isinstance(value, bytes):
    value = value.decode("utf-8", errors="replace")
  value = value.strip().lower() if isinstance(value, str) else ""
  return value if value in PROFILE.sizes else PROFILE.default

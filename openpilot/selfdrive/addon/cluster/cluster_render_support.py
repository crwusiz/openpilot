"""Portable rendering primitives shared by C4 and the standalone Pi bundle."""

from types import SimpleNamespace

try:
  from openpilot.selfdrive.color_support import ClusterColors as Colors, RGBColor, RGBAColor, colors_alpha
except ImportError:
  from color_support import ClusterColors as Colors, RGBColor, RGBAColor, colors_alpha


__all__ = ["CALIBRATION", "IMAGE", "LAYOUT", "PARK_LAYOUT", "Colors", "FirstOrderFilter", "RGBAColor", "RGBColor", "colors_alpha",
           "park_layout", "park_pairing_button_bounds", "park_segment_upload_button_bounds", "park_upload_button_bounds"]


CALIBRATION = SimpleNamespace(default_camera_height_m=1.22)
IMAGE = SimpleNamespace(camera_contrast=1.08, min_contrast=0.5, max_contrast=2.0)
LAYOUT = SimpleNamespace(border_px=10, rows=3, side_columns=4)

PARK_LAYOUT = SimpleNamespace(
  width=1920,
  height=480,
  button_left=1434,
  button_right=1808,
  single_button_y=(321, 401),
  paired_button_y=(313, 363),
  segment_button_y=(373, 423),
)


def park_layout(size):
  width, height = size
  scale = min(width / PARK_LAYOUT.width, height / PARK_LAYOUT.height)
  return scale, (width - PARK_LAYOUT.width * scale) / 2, (height - PARK_LAYOUT.height * scale) / 2


def _park_button_bounds(size, y_top, y_bottom, *, x_left=PARK_LAYOUT.button_left, x_right=PARK_LAYOUT.button_right):
  scale, left, top = park_layout(size)
  return (round(left + x_left * scale), round(top + y_top * scale),
          round(left + x_right * scale), round(top + y_bottom * scale))


def park_upload_button_bounds(size, *, paired=False):
  """Inclusive edges in the unrotated logical frame."""
  return _park_button_bounds(size, *(PARK_LAYOUT.paired_button_y if paired else PARK_LAYOUT.single_button_y))


def park_segment_upload_button_bounds(size):
  return _park_button_bounds(size, *PARK_LAYOUT.segment_button_y)


def park_pairing_button_bounds(size):
  # Square button at the right edge of the trip card's title row.
  return _park_button_bounds(size, 60, 124, x_left=PARK_LAYOUT.button_right - 64)


class FirstOrderFilter:
  """Pi fallback for common.filter_simple.FirstOrderFilter's exact update."""

  def __init__(self, x0, rc, dt, initialized=True):
    self.x = x0
    self.dt = dt
    self.update_alpha(rc)
    self.initialized = initialized

  def update_alpha(self, rc):
    self.alpha = self.dt / (rc + self.dt)

  def update(self, x):
    if self.initialized:
      self.x = (1.0 - self.alpha) * self.x + self.alpha * x
    else:
      self.initialized = True
      self.x = x
    return self.x

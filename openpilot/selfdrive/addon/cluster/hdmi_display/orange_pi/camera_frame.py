"""Retain a decoder-owned picture for native planar texture upload."""

from dataclasses import dataclass

try:
  from .h264_protocol import VIDEO
except ImportError:
  from h264_protocol import VIDEO


@dataclass(frozen=True, slots=True, eq=False)
class YuvCameraFrame:
  frame: object
  conversion_mode: int

  @classmethod
  def from_frame(cls, frame):
    """Return a directly uploadable 8-bit I420 picture, or use the RGB path."""
    fmt = getattr(getattr(frame, "format", None), "name", None)
    if fmt not in ("yuv420p", "yuvj420p"):
      return None
    width, height = getattr(frame, "width", 0), getattr(frame, "height", 0)
    if not (2 <= width <= VIDEO.max_decoded_dimension and 2 <= height <= VIDEO.max_decoded_dimension):
      return None
    # SDL2 supports full-range JPEG/601 and limited 601/709. An unspecified
    # frame uses libswscale's default 601 coefficients on the existing RGB path.
    space, color_range = getattr(frame, "colorspace", None), getattr(frame, "color_range", None)
    if space not in (1, 2, 5, 6) or color_range not in (0, 1, 2):
      return None
    full = color_range == 2 or (fmt == "yuvj420p" and color_range == 0)
    if full and space == 1:
      return None
    planes = getattr(frame, "planes", ())
    if len(planes) != 3:
      return None
    for plane, w, h in zip(planes, (width, (width + 1) // 2, (width + 1) // 2),
                           (height, (height + 1) // 2, (height + 1) // 2), strict=True):
      pitch = getattr(plane, "line_size", 0)
      if pitch < w or getattr(plane, "buffer_size", 0) < pitch * h or not getattr(plane, "buffer_ptr", None):
        return None
    # SDL_YUV_CONVERSION_JPEG, BT709, BT601 respectively.
    return cls(frame, 0 if full else 2 if space == 1 else 1)

  def to_rgb(self):
    return self.frame.to_ndarray(format="rgb24")

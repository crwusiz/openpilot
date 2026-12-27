"""Palette rasterizer for the navigation panel. It never renders a model input."""
from dataclasses import dataclass, field

import numpy as np

from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.helpers import readonly_array


# Higher indices win at crossings on the same level. The UI chooses the day or night palette.
@dataclass(frozen=True, slots=True)
class InkConfig:
  ground: int = 0
  green: int = 1
  water: int = 2
  building: int = 3
  stream: int = 4
  edge: int = 5
  tunnel: int = 6
  service: int = 7
  street: int = 8
  ramp: int = 9
  secondary: int = 10
  primary: int = 11
  trunk: int = 12
  motorway: int = 13
  route_edge: int = 14
  route: int = 15


INK = InkConfig()


@dataclass(frozen=True, slots=True)
class DetailConfig:
  service_max_mpp: float = 2.2
  max_strip_samples: int = 8192
  margin: int = 8
  # Widths indexed by ink at 1 m/px. The route retains its width at highway zoom.
  widths: np.ndarray = field(default_factory=lambda: readonly_array([0, 0, 0, 0, 2.4, 0, 0, 1.8, 3.4, 4.2, 5.4, 7.2, 8.4, 10., 0, 6.4]), compare=False)


DETAIL = DetailConfig()


def _ranges(first: np.ndarray, counts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
  """Expand variable-length integer ranges into (owner, index) arrays."""
  owner = np.repeat(np.arange(len(counts)), counts)
  offsets = first + counts - counts.cumsum()
  return owner, offsets[owner] + np.arange(len(owner))


def _fill(image: np.ndarray, start: np.ndarray, end: np.ndarray, color: int, offset: float):
  # Intersect each edge with the scanlines it crosses. MVT holes have the opposite
  # winding, and overlapping outer rings (including tile buffers) stay filled.
  x, y = start.T
  dx, dy = (end - start).T
  top = np.clip(np.ceil(np.minimum(y, end[:, 1]) - offset), 0, FRAME.size).astype(int)
  bottom = np.clip(np.ceil(np.maximum(y, end[:, 1]) - offset), 0, FRAME.size).astype(int)
  edge, row = _ranges(top, bottom - top)
  if not len(edge):
    return
  cross = x[edge] + (row + offset - y[edge]) * dx[edge] / dy[edge]
  col = np.clip(np.ceil(cross - offset), 0, FRAME.size).astype(int)
  winding = np.zeros((FRAME.size, FRAME.size + 1), dtype=np.int32)
  np.add.at(winding, (row, col), np.sign(dy[edge]).astype(int))
  np.cumsum(winding, axis=1, out=winding)
  image[winding[:, :FRAME.size] != 0] = color


def _stroke(layer: np.ndarray, start: np.ndarray, end: np.ndarray, radii: np.ndarray, colors: np.ndarray, edge: int, border: float):
  """Sample a strip along each segment's longer axis, using round caps and joins."""
  delta = end - start
  steep = np.abs(delta[:, 1]) > np.abs(delta[:, 0])
  origin = np.where(steep[:, None], start[:, ::-1], start)
  vector = np.where(steep[:, None], delta[:, ::-1], delta)
  reach = radii + border + .25
  a, b = origin[:, 0], origin[:, 0] + vector[:, 0]
  low = np.clip(np.floor(np.minimum(a, b) - reach), 0, FRAME.size).astype(int)
  high = np.clip(np.ceil(np.maximum(a, b) + reach), 0, FRAME.size).astype(int)
  # Bound temporary arrays even for a route with many repeated fixes in one view.
  if (high - low).sum() > DETAIL.max_strip_samples:
    mid = len(start) // 2
    for part in (slice(None, mid), slice(mid, None)):
      _stroke(layer, start[part], end[part], radii[part], colors[part], edge, border)
    return
  segment, u = _ranges(low, high - low)
  if not len(segment):
    return
  du, dv = vector[segment].T
  offset = u + 0.5 - origin[segment, 0]
  along = np.divide(offset, du, out=np.zeros_like(offset), where=du != 0)
  center = origin[segment, 1] + dv * np.clip(along, 0, 1)
  half = reach[segment] * np.sqrt(2.)
  first = np.clip(np.floor(center - half), 0, FRAME.size).astype(int)
  last = np.clip(np.ceil(center + half), 0, FRAME.size).astype(int)
  sample, v = _ranges(first, last - first)
  segment, u = segment[sample], u[sample]
  x, y = np.where(steep[segment], v, u), np.where(steep[segment], u, v)
  dx, dy = delta[segment].T
  px, py = x + 0.5 - start[segment, 0], y + 0.5 - start[segment, 1]
  t = np.clip((px * dx + py * dy) / np.maximum(dx * dx + dy * dy, 1e-12), 0, 1)
  distance2 = (px - dx * t)**2 + (py - dy * t)**2
  for sample_layer, offset in zip(layer, (-.25, .25), strict=True):
    radius = radii[segment] + offset
    ink = np.where(distance2 <= radius**2, colors[segment], edge)
    np.maximum.at(sample_layer, (y, x), np.where(distance2 <= (radius + border)**2, ink, 0))


def paint(image: np.ndarray, start: np.ndarray, end: np.ndarray, colors: np.ndarray, levels: np.ndarray,
          route: np.ndarray, meters_per_pixel: float):
  # Two 4-bit coverage samples fit in the same one byte per pixel on the UI socket.
  samples = np.zeros((2, FRAME.size, FRAME.size), dtype=np.uint8)
  for color in (INK.green, INK.water, INK.building):
    use = colors == color
    if use.any():
      _fill(samples[0], start[use], end[use], color, .25)
      _fill(samples[1], start[use], end[use], color, .75)

  layer = np.zeros_like(samples)
  widths = np.maximum(1.4, DETAIL.widths / np.sqrt(meters_per_pixel))
  visible = ((colors >= INK.stream) & (np.maximum(start, end) >= -DETAIL.margin).all(axis=1)
             & (np.minimum(start, end) <= FRAME.size + DETAIL.margin).all(axis=1))
  # Hide parking aisles at highway scale, unless they are the only streets in view.
  if meters_per_pixel > DETAIL.service_max_mpp and np.any(colors[visible] >= INK.street):
    visible &= colors != INK.service
  for level in (-2, -1, 0, 1):  # waterways, tunnels, streets, bridges
    use = visible & (levels == level)
    if not use.any():
      continue
    layer.fill(0)
    ink = colors[use]
    radius = widths[ink] / 2
    if level == -1:
      ink = np.full_like(ink, INK.tunnel)
    _stroke(layer, start[use], end[use], radius, ink, INK.edge, 1.4 if level == 1 else 0.65 if level == 0 else 0.)
    np.copyto(samples, layer, where=layer != 0)
  n = len(route) - 1
  _stroke(samples, route[:-1], route[1:], np.full(n, DETAIL.widths[INK.route] / 2), np.full(n, INK.route), INK.route_edge, 1.6)
  image[:] = (samples[0] << 4) | samples[1]

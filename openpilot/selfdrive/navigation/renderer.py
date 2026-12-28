"""Deterministic CPU rasterization of vector roads and a supplied route.

Styled after the training map renderer: 1 m per pixel, the ego three quarters
down the frame, pure white roads whose casings are part of the stroke, bridges cutting over the roads beneath
them, a grey route and a white ego arrow.
"""
import math
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING

import numpy as np

from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.helpers import readonly_array
from openpilot.selfdrive.navigation.pmtiles import PMTiles
from openpilot.selfdrive.navigation.route import cumulative_distance, nearest_segment
from openpilot.selfdrive.navigation.vector_tile import Road, decode_roads

if TYPE_CHECKING:
  from openpilot.selfdrive.navigation.offline_map import ShortbreadTiles


@dataclass(frozen=True, slots=True)
class ViewConfig:
  tile_zoom: int = 15
  cache_tiles: int = 128
  route_sample_m: int = 100
  forward_offset: float = 64.
  view_margin: int = 16
  tile_size: int = 256
  earth_circumference_m: float = 40075016.68557849  # equatorial circumference for Web Mercator
  max_road_distance_m: float = 100.  # nearest road centerline for a valid map
  ego: np.ndarray = field(init=False, compare=False)

  def __post_init__(self):
    object.__setattr__(self, "ego", readonly_array((FRAME.size / 2, FRAME.size / 2 + self.forward_offset)))


VIEW = ViewConfig()


# N16 consumes a grayscale map at 1 m/px. These values are independent of the display palette.
@dataclass(frozen=True, slots=True)
class StyleConfig:
  background: int = 0
  road_intensity: int = 255
  route_intensity: int = 128
  arrow_intensity: int = 255
  route_width: float = 5.
  cut_width: float = 3.
  arrow: np.ndarray = field(default_factory=lambda: readonly_array([(0, -9), (7, 7), (0, 3), (-7, 7)]), compare=False)
  arrow_outline: float = 2.


STYLE = StyleConfig()


# Each road class has (zoom, width, zoom, width) stops for the interior and one side of the casing.
# Only the top interval is needed at 1 m/px for latitudes below 78 degrees.
@dataclass(frozen=True, slots=True)
class RoadConfig:
  major: int = 0
  medium: int = 1
  street: int = 2
  minor: int = 3
  track: int = 4
  stops: np.ndarray = field(default_factory=lambda: readonly_array([
    [[5, 0.75, 18, 32], [10, 1, 18, 2]],  # motorway, trunk, primary
    [[5, 0.1, 18, 26], [10, 0.75, 18, 2]],  # secondary, tertiary
    [[14, 2, 18, 18], [12, 0.75, 20, 2]],  # residential, unclassified, living streets, major links
    [[14, 0.5, 18, 12], [12, 0.75, 20, 2]],  # service roads and minor links
    [[14, 1, 18, 12], [12, 0.75, 20, 2]],  # track
  ]), compare=False)


ROAD = RoadConfig()


def stroke_widths(zoom: float, styles: np.ndarray, levels: np.ndarray) -> np.ndarray:
  """Full stroke width of each segment: the style's exponential (base 1.5) interpolation between its stops, flat
  beyond them, with the casing on both sides except for tunnels, which are drawn at their interior width."""
  z0, w0, z1, w1 = np.moveaxis(ROAD.stops, -1, 0)
  z = np.clip(zoom, z0, z1)
  table = w0 + (w1 - w0) * (1.5 ** (z - z0) - 1) / (1.5 ** (z1 - z0) - 1)  # (style, interior / casing)
  return table[styles, 0] + np.where(levels < 0, 0, 2 * table[styles, 1])


def road_style(road: Road) -> int | None:
  """The style for a road, or None when hidden. Protomaps kind_detail is the underlying OSM highway type."""
  detail = road.detail
  if detail in ('platform', 'pier', 'raceway'):
    return None
  if detail in ('motorway', 'trunk', 'primary') or (not detail and road.kind == 'highway'):
    return ROAD.major
  if detail in ('secondary', 'tertiary') or (not detail and road.kind == 'major_road'):
    return ROAD.medium
  if detail == 'track':
    return ROAD.track
  if detail in ('secondary_link', 'tertiary_link', 'service', 'driveway', 'parking_aisle', 'alley') or (
    road.kind == 'other' and detail != 'living_street'):
    return ROAD.minor
  return ROAD.street


def road_level(road: Road) -> int:
  """Draw order: tunnels, then ground roads, then bridges, each cutting over the levels beneath."""
  return 1 if road.bridge else -1 if road.tunnel else 0


def mercator(coordinates: np.ndarray) -> np.ndarray:
  """Longitude/latitude -> normalized Web Mercator, x east / y south."""
  longitude, latitude = coordinates.T
  y = (1.0 - np.arcsinh(np.tan(np.deg2rad(latitude))) / np.pi) / 2.0
  return np.column_stack(((longitude + 180.0) / 360.0, y))


def project(points: np.ndarray, longitude: float, latitude: float, bearing: float) -> np.ndarray:
  """Mercator points to pixels of a frame at a position, headed along a bearing in degrees clockwise from north."""
  origin = mercator(np.array([[longitude, latitude]]))[0]
  delta = points - origin
  delta[:, 0] = (delta[:, 0] + 0.5) % 1.0 - 0.5  # wrap across the antimeridian
  delta *= VIEW.earth_circumference_m * math.cos(math.radians(latitude))  # meters, which are pixels
  c, s = math.cos(math.radians(bearing)), math.sin(math.radians(bearing))
  return VIEW.ego + delta @ np.array([[c, -s], [s, c]])  # x right, y down


def draw_segments(image: np.ndarray, starts: np.ndarray, ends: np.ndarray, radii: np.ndarray | float, intensity: int,
                  *, overlay: bool = False, caps: np.ndarray | None = None):
  """Strokes with round joins and one pixel of analytic edge antialiasing.

  caps is (segments, 2): whether each segment's start/end gets a round cap; without it every end is round.
  Max blending (the default) makes draw order irrelevant; overlay replaces the pixels beneath.
  """
  radii = np.broadcast_to(np.asarray(radii, dtype=np.float64), (len(starts),))
  reach = radii[:, None] + 1
  low = np.maximum(np.floor(np.minimum(starts, ends) - reach), 0).astype(int)
  high = np.minimum(np.ceil(np.maximum(starts, ends) + reach), [image.shape[1] - 1, image.shape[0] - 1]).astype(int)
  # Cull offscreen segments in one pass, then loop over plain Python floats.
  visible = np.flatnonzero((high >= low).all(axis=1))
  round_caps = np.ones((len(starts), 2), dtype=bool) if caps is None else caps
  for i, (sx, sy), (ex, ey), (x0, y0), (x1, y1), radius in zip(visible.tolist(), starts[visible].tolist(), ends[visible].tolist(),
                                                               low[visible].tolist(), high[visible].tolist(), radii[visible].tolist(),
                                                               strict=True):
    dx, dy = ex - sx, ey - sy
    px = np.arange(x0, x1 + 1) + (0.5 - sx)
    py = (np.arange(y0, y1 + 1) + (0.5 - sy))[:, None]
    along = (px * dx + py * dy) / max(dx * dx + dy * dy, 1e-12)
    t = np.clip(along, 0, 1)
    alpha = np.clip(radius + 0.5 - np.hypot(px - t * dx, py - t * dy), 0, 1)
    if not round_caps[i, 0]:
      alpha = alpha * (along >= 0)
    if not round_caps[i, 1]:
      alpha = alpha * (along <= 1)
    view = image[y0:y1 + 1, x0:x1 + 1]
    if overlay:
      view[:] = np.rint(view * (1 - alpha) + intensity * alpha).astype(np.uint8)
    else:
      np.maximum(view, np.rint(alpha * intensity).astype(np.uint8), out=view)


def draw_vehicle(image: np.ndarray):
  """The training ego marker: a white arrow with a black outline, drawn over everything else."""
  arrow = STYLE.arrow + VIEW.ego
  (x0, y0), (x1, y1) = (np.floor(arrow.min(axis=0)) - 2).astype(int), (np.ceil(arrow.max(axis=0)) + 2).astype(int)
  px, py = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
  inside = np.zeros(px.shape, dtype=bool)
  for a, b, c in ((arrow[0], arrow[1], arrow[2]), (arrow[0], arrow[2], arrow[3])):  # the concave arrow as two triangles
    sides = [(q[0] - p[0]) * (py - p[1]) - (q[1] - p[1]) * (px - p[0]) for p, q in ((a, b), (b, c), (c, a))]
    inside |= ((sides[0] >= 0) & (sides[1] >= 0) & (sides[2] >= 0)) | ((sides[0] <= 0) & (sides[1] <= 0) & (sides[2] <= 0))
  image[y0:y1, x0:x1][inside] = STYLE.arrow_intensity
  draw_segments(image, arrow, np.roll(arrow, -1, axis=0), STYLE.arrow_outline / 2, STYLE.background, overlay=True)


class MapRenderer:
  def __init__(self, archive: 'PMTiles | ShortbreadTiles', decode=decode_roads):
    self.archive = archive
    self.decode = decode
    self.zoom = min(max(VIEW.tile_zoom, archive.min_zoom), archive.max_zoom)
    self.roads = lru_cache(maxsize=VIEW.cache_tiles)(self._load_roads)

  def _load_roads(self, x: int, y: int):
    """A tile's visible road segments as flat arrays: mercator starts/ends, style index, level and polyline end flags."""
    tile = self.archive.get(self.zoom, x, y)
    if tile is None:
      return None
    starts, ends, styles, levels, caps = [np.empty((0, 2))], [np.empty((0, 2))], [np.empty(0, int)], [np.empty(0, int)], [np.empty((0, 2), bool)]
    for road in self.decode(tile):
      style = road_style(road)
      if style is None:
        continue
      points = (road.points + np.array([x, y])) / (1 << self.zoom)
      n = len(points) - 1
      starts.append(points[:-1])
      ends.append(points[1:])
      styles.append(np.full(n, style))
      levels.append(np.full(n, road_level(road)))
      ends_of_line = np.zeros((n, 2), dtype=bool)
      ends_of_line[0, 0] = ends_of_line[-1, 1] = True
      caps.append(ends_of_line)
    return np.concatenate(starts), np.concatenate(ends), np.concatenate(styles), np.concatenate(levels), np.concatenate(caps)

  def view_tiles(self, longitude: float, latitude: float) -> list[tuple[int, int]]:
    """Tiles covering the view at a point for every heading."""
    origin = mercator(np.array([[longitude, latitude]]))[0]
    # A bounding circle includes all headings, forward offset and road stroke widths.
    radius = (FRAME.size / math.sqrt(2) + VIEW.forward_offset + VIEW.view_margin) / (VIEW.earth_circumference_m * math.cos(math.radians(latitude)))
    count = 1 << self.zoom
    low = np.floor((origin - radius) * count).astype(int)
    high = np.floor((origin + radius) * count).astype(int)
    return [(x % count, y) for y in range(low[1], high[1] + 1) for x in range(low[0], high[0] + 1) if 0 <= y < count]

  def route_tiles(self, route: np.ndarray) -> set[tuple[int, int]]:
    """Every tile the view can show while the pose is snapped onto the route, sampled every 100 m."""
    distance = cumulative_distance(route)
    samples = np.column_stack([np.interp(np.arange(0, distance[-1], VIEW.route_sample_m), distance, route[:, axis]) for axis in (0, 1)])
    return {tile for lon, lat in np.vstack((samples, route)).tolist() for tile in self.view_tiles(lon, lat)}

  def prefetch(self, route: np.ndarray):
    self.archive.prefetch((self.zoom, x, y) for x, y in self.route_tiles(route))

  def render(self, longitude: float, latitude: float, bearing: float, route: np.ndarray) -> tuple[np.ndarray, bool]:
    """The map image at a position and bearing, and whether every tile was present with a road near the ego."""
    image = np.full(FRAME.shape, STYLE.background, dtype=np.uint8)
    loaded = [self.roads(x, y) for x, y in self.view_tiles(longitude, latitude)]
    tiles = [tile for tile in loaded if tile is not None]
    # The training renderer's latitude-dependent style zoom: the web mercator zoom with one meter per pixel
    # at this latitude, under the 512-pixel tile convention. Tile zoom and style zoom are independent.
    style_zoom = math.log2(math.cos(math.radians(latitude)) * VIEW.earth_circumference_m / VIEW.tile_size) - 1
    road_distance = math.inf
    if tiles:
      starts, ends, styles, levels, caps = (np.concatenate(column) for column in zip(*tiles, strict=True))
      starts, ends = project(starts, longitude, latitude, bearing), project(ends, longitude, latitude, bearing)
      widths = stroke_widths(style_zoom, styles, levels)
      if len(starts):
        road_distance = nearest_segment(starts, ends, VIEW.ego)[2]
      for level in np.unique(levels):
        chosen = levels == level
        if level > levels.min():
          # Cut the roads beneath, open at way endpoints so a bridge does not end in a black oval.
          draw_segments(image, starts[chosen], ends[chosen], (widths[chosen] + STYLE.cut_width) / 2, STYLE.background,
                        overlay=True, caps=~caps[chosen])
        draw_segments(image, starts[chosen], ends[chosen], widths[chosen] / 2, STYLE.road_intensity)
    pixels = project(mercator(route), longitude, latitude, bearing)
    draw_segments(image, pixels[:-1], pixels[1:], STYLE.route_width / 2, STYLE.route_intensity, overlay=True)
    draw_vehicle(image)
    return image, len(tiles) == len(loaded) and road_distance <= VIEW.max_road_distance_m

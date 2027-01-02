"""Read-only Korean Shortbread vector tiles for the panel and the N16 road renderer."""
import math
import sqlite3
import zlib
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

import numpy as np

from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.offline_render import INK, paint
from openpilot.selfdrive.navigation.renderer import VIEW, mercator, project
from openpilot.selfdrive.navigation.route import nearest_segment
from openpilot.selfdrive.navigation.vector_tile import MVT, Road, decode_lines, decode_value, fields, integers, unzigzag


@dataclass(frozen=True, slots=True)
class ShortbreadConfig:
  zoom: int = 14
  extent: int = MVT.extent
  cache_tiles: int = 8
  max_tile_bytes: int = 4 * 1024 * 1024
  layers: Mapping[bytes, int] = field(default_factory=lambda: MappingProxyType({
    b'streets': 2, b'street_labels': 2, b'street_labels_points': 1, b'water_lines': 2, b'water_polygons': 3,
    b'land': 3, b'buildings': 3,
  }))
  green: frozenset[str] = frozenset({
    'forest', 'wood', 'grass', 'grassland', 'meadow', 'garden', 'park', 'recreation_ground',
    'playground', 'scrub', 'village_green', 'golf_course', 'orchard', 'cemetery', 'allotments',
  })
  # Only vehicle streets can establish coverage. Railways, paths and runways share the same layer.
  styles: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({
    'motorway': INK.motorway, 'trunk': INK.trunk, 'primary': INK.primary, 'secondary': INK.secondary, 'tertiary': INK.secondary,
    'residential': INK.street, 'living_street': INK.street, 'unclassified': INK.street, 'service': INK.service, 'track': INK.service,
  }))


SHORTBREAD = ShortbreadConfig()


@dataclass(frozen=True, slots=True)
class LabelConfig:
  street: int = -1
  junction: int = -2
  road_distance_m: float = 18.
  junction_distance_m: float = 20.
  max_length: int = 32


LABEL = LabelConfig()


@dataclass(frozen=True, slots=True)
class MapLabels:
  road: str = ''
  ref: str = ''
  junction: str = ''
  exit_ref: str = ''
  x: int = 0
  y: int = 0


def decode_tile(blob: bytes) -> bytes:
  """Read a single gzip member without trusting the expanded size in the archive."""
  if not isinstance(blob, bytes):
    raise ValueError("Invalid Shortbread tile data")
  decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
  try:
    tile = decoder.decompress(blob, SHORTBREAD.max_tile_bytes)
  except zlib.error as exc:
    raise ValueError("Corrupt Shortbread tile") from exc
  if not decoder.eof or decoder.unused_data:
    raise ValueError("Oversized or malformed Shortbread tile")
  return tile


def valid_metadata(db: sqlite3.Connection) -> bool:
  metadata = dict(db.execute("SELECT name, value FROM metadata WHERE name IN ('name', 'format', 'maxzoom')"))
  return metadata == {'name': 'Shortbread', 'format': 'pbf', 'maxzoom': str(SHORTBREAD.zoom)}


def _features(tile: bytes, *, only_layer: bytes | None = None):
  for number, wire, layer in fields(tile):
    if (number, wire) != (3, 2):
      continue
    name = next((v for n, w, v in fields(layer) if (n, w) == (1, 2)), None)
    if name is None or name not in SHORTBREAD.layers or (only_layer is not None and name != only_layer):
      continue
    entries = list(fields(layer))
    extent = next((v for n, w, v in entries if (n, w) == (5, 0)), SHORTBREAD.extent)
    version = next((v for n, w, v in entries if (n, w) == (15, 0)), 1)
    if not extent or version not in MVT.versions:
      raise ValueError("Unsupported Shortbread layer version or extent")
    keys = [v for n, w, v in entries if (n, w) == (3, 2)]
    values = [decode_value(v) for n, w, v in entries if (n, w) == (4, 2)]
    for n, w, feature in entries:
      if (n, w) != (2, 2):
        continue
      parts = {(k, wire_type): v for k, wire_type, v in fields(feature)}
      if parts.get((3, 0)) != SHORTBREAD.layers[name]:
        continue
      props = {}
      if name not in (b'buildings', b'water_polygons'):
        tags = integers(parts.get((2, 2), b''))
        try:
          props = {keys[key]: values[value] for key, value in zip(tags[::2], tags[1::2], strict=True)}
        except IndexError as exc:
          raise ValueError("Invalid Shortbread tag index") from exc
      yield name, props, parts.get((4, 2), b''), extent


def _rings(commands: list[int]):
  # A ClosePath closes the ring without resetting the MVT delta cursor.
  x = y = pos = 0
  while pos < len(commands):
    if commands[pos] != 9 or pos + 3 >= len(commands):
      raise ValueError("Invalid polygon MoveTo")
    x += unzigzag(commands[pos + 1])
    y += unzigzag(commands[pos + 2])
    ring = [(x, y)]
    pos += 3
    while pos < len(commands) and commands[pos] & 7 == 2:
      count = commands[pos] >> 3
      pos += 1
      if not count or pos + 2 * count > len(commands):
        raise ValueError("Invalid polygon LineTo")
      for _ in range(count):
        x += unzigzag(commands[pos])
        y += unzigzag(commands[pos + 1])
        ring.append((x, y))
        pos += 2
    if len(ring) < 3 or pos >= len(commands) or commands[pos] != 15:
      raise ValueError("Unclosed polygon")
    pos += 1
    ring.append(ring[0])
    yield np.asarray(ring, dtype=np.float64)


def _streets(props: dict, geometry: bytes):
  style = SHORTBREAD.styles.get(props.get(b'kind'))
  if style is None or props.get(b'rail'):
    return
  if props.get(b'link'):
    style = INK.ramp if style >= INK.primary else INK.street
  level = 1 if props.get(b'bridge') else -1 if props.get(b'tunnel') else 0
  for line in decode_lines(integers(geometry)):
    yield line, style, level


def street_lines(tile: bytes):
  """Check a downloaded archive without parsing building, water or label geometry."""
  for _, props, geometry, extent in _features(tile, only_layer=b'streets'):
    for line, style, level in _streets(props, geometry):
      yield line / extent, style, level


def model_roads(tile: bytes):
  """Give the N16 renderer vehicle roads in tile coordinates, without any UI labels or colors."""
  for _, props, geometry, extent in _features(tile, only_layer=b'streets'):
    kind = props.get(b'kind')
    if kind not in SHORTBREAD.styles or props.get(b'rail'):
      continue
    detail = kind + '_link' if props.get(b'link') else kind
    for line in decode_lines(integers(geometry)):
      yield Road(line / extent, '', detail, bool(props.get(b'tunnel')), bool(props.get(b'bridge')))


def _text(value) -> str:
  return ' '.join(value.split())[:LABEL.max_length] if isinstance(value, str) else ''


def _shapes(tile: bytes, *, labels_only: bool = False):
  for name, props, geometry, extent in _features(tile, only_layer=b'street_labels' if labels_only else None):
    kind = props.get(b'kind')
    if name == b'streets':
      for line, style, level in _streets(props, geometry):
        yield line / extent, style, level, None
    elif name == b'water_lines':
      if not props.get(b'tunnel') and kind in ('canal', 'river', 'stream'):
        for line in decode_lines(integers(geometry)):
          yield line / extent, INK.stream, -2, None
    elif name in (b'street_labels', b'street_labels_points'):
      road = _text(props.get(b'name')) or _text(props.get(b'name_en'))
      ref = _text(props.get(b'ref')).replace(';', '/')
      if not (road or ref):
        continue
      if name == b'street_labels' and kind in SHORTBREAD.styles:
        for line in decode_lines(integers(geometry)):
          yield line / extent, LABEL.street, 0, (road, ref)
      elif name == b'street_labels_points' and kind == 'motorway_junction':
        point = integers(geometry)
        if len(point) == 3 and point[0] == 9:
          xy = (unzigzag(point[1]), unzigzag(point[2]))
          yield np.array([xy, xy], dtype=np.float64) / extent, LABEL.junction, 0, (road, ref)
    else:
      if name == b'land' and kind not in SHORTBREAD.green:
        continue
      color = INK.green if name == b'land' else INK.water if name == b'water_polygons' else INK.building
      for ring in _rings(integers(geometry)):
        yield ring / extent, color, 0, None


class _Tile:
  """Cache spatial bounds per path so a moving view only projects nearby geometry."""
  def __init__(self, tile: bytes, x: int, y: int, *, labels_only: bool = False):
    paths, colors, levels = [], [], []
    self.names: dict[int, tuple[str, str]] = {}
    for line, color, level, label in _shapes(tile, labels_only=labels_only):
      if label is not None:
        self.names[len(paths)] = label
      paths.append(line)
      colors.append(color)
      levels.append(level)
    self.colors = np.asarray(colors, dtype=np.int8)
    self.levels = np.asarray(levels, dtype=np.int8)
    self.points = (np.concatenate(paths + [np.empty((0, 2))]) + (x, y)) / (1 << SHORTBREAD.zoom)
    lengths = np.array([len(line) for line in paths], dtype=int)
    self.offsets = lengths.cumsum() - lengths
    self.counts = lengths - 1
    self.low = np.minimum.reduceat(self.points, self.offsets, axis=0)
    self.high = np.maximum.reduceat(self.points, self.offsets, axis=0)

  def visible(self, center: np.ndarray, radius: float):
    # Cull entire rings, never individual edges. An offscreen edge can enclose the whole view.
    x, y = center
    visible = np.flatnonzero((self.low[:, 0] <= x + radius) & (self.high[:, 0] >= x - radius) &
                             (self.low[:, 1] <= y + radius) & (self.high[:, 1] >= y - radius))
    counts = self.counts[visible]
    owner = np.repeat(visible, counts)
    idx = np.repeat(self.offsets[visible] + counts - counts.cumsum(), counts) + np.arange(len(owner))
    names = [self.names[i] for i in owner[self.colors[owner] < 0]]
    return self.points[idx], self.points[idx + 1], self.colors[owner], self.levels[owner], names


def _road_label(start: np.ndarray, end: np.ndarray, kinds: np.ndarray, names: list[tuple[str, str]], scale: float) -> tuple[str, str]:
  # Do not borrow a cross street's name at an intersection. Prefer segments aligned with travel.
  streets = np.flatnonzero(kinds == LABEL.street)
  if len(streets):
    a = start[streets]
    v = end[streets] - a
    length2 = (v * v).sum(axis=1)
    t = np.clip(((VIEW.ego - a) * v).sum(axis=1) / np.maximum(length2, 1e-12), 0, 1)
    distance = np.linalg.norm(a + t[:, None] * v - VIEW.ego, axis=1) * scale
    lateral = np.abs(v[:, 0]) / np.sqrt(np.maximum(length2, 1e-12))
    usable = (length2 > 0) & (lateral < .82) & (distance <= LABEL.road_distance_m)
    if usable.any():
      score = np.where(usable, distance + 9 * lateral, np.inf)
      return names[streets[score.argmin()]]
  return '', ''


def _labels(start: np.ndarray, end: np.ndarray, kinds: np.ndarray, names: list[tuple[str, str]], route: np.ndarray, scale: float) -> MapLabels:
  road, ref = _road_label(start, end, kinds, names, scale)
  junction = exit_ref = ''
  x = y = 0
  nearest = math.inf
  for i in np.flatnonzero(kinds == LABEL.junction):
    a = start[i]
    if 0 <= a[0] < FRAME.size and 0 <= a[1] < VIEW.ego[1] - 8:
      # This is a map landmark, never an instruction to take this exit.
      distance = math.hypot(*(a - VIEW.ego))
      if distance < nearest and nearest_segment(route[:-1], route[1:], a)[2] * scale <= LABEL.junction_distance_m:
        name, exit_ref = names[i]
        junction = name.replace('분기점', 'JC').replace('나들목', 'IC')
        x, y, nearest = int(a[0]), int(a[1]), distance
  return MapLabels(road, ref, junction, exit_ref, x, y)


class ShortbreadTiles:
  """Each reader owns a read-only snapshot of the atomically installed database."""
  min_zoom = max_zoom = SHORTBREAD.zoom

  def __init__(self, path: Path):
    self.db = sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro&immutable=1', uri=True)
    self.db.execute('PRAGMA trusted_schema = OFF')
    self.db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, SHORTBREAD.max_tile_bytes)

  def close(self):
    self.db.close()

  def get(self, z: int, x: int, y: int) -> bytes | None:
    if z != SHORTBREAD.zoom:
      return None
    # MBTiles uses TMS (south to north). The projection uses XYZ (north to south).
    row = self.db.execute('SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?',
                          (z, x, (1 << z) - 1 - y)).fetchone()
    return None if row is None else decode_tile(row[0])

  def prefetch(self, tiles):
    # SQLite already has local random access. Only decode tiles inside the view.
    pass


@lru_cache(maxsize=SHORTBREAD.cache_tiles)
def _label_tile(path: Path, version: tuple[int, int], x: int, y: int) -> _Tile | None:
  # The file can be replaced during a trip. Cache only geometry from that version, never a SQLite handle.
  with closing(ShortbreadTiles(path)) as archive:
    tile = archive.get(SHORTBREAD.zoom, x, y) if valid_metadata(archive.db) else None
  return _Tile(tile, x, y, labels_only=True) if tile else None


def current_road_name(path: Path, longitude: float, latitude: float, bearing: float) -> str:
  """Use the display's road matching without painting a map or decoding unrelated layers."""
  stat = path.stat()
  version = stat.st_ino, stat.st_mtime_ns
  center = mercator(np.array([[longitude, latitude]]))[0]
  radius = LABEL.road_distance_m / (VIEW.earth_circumference_m * math.cos(math.radians(latitude)))
  left, top = np.floor((center - radius) * (1 << SHORTBREAD.zoom)).astype(int)
  right, bottom = np.floor((center + radius) * (1 << SHORTBREAD.zoom)).astype(int)
  batches = []
  for x in range(left, right + 1):
    for y in range(top, bottom + 1):
      tile = _label_tile(path, version, x, y)
      if tile is None:
        return ''
      batches.append(tile.visible(center, radius))
  points, ends, colors, _, names = zip(*batches, strict=True)
  start = project(np.concatenate(points), longitude, latitude, bearing)
  end = project(np.concatenate(ends), longitude, latitude, bearing)
  return _road_label(start, end, np.concatenate(colors), [name for group in names for name in group], 1.)[0]


class OfflineMap(ShortbreadTiles):
  """The display worker keeps its own cache of colored map geometry."""
  def __init__(self, path: Path):
    super().__init__(path)
    self.tiles = lru_cache(maxsize=SHORTBREAD.cache_tiles)(self._load_tile)

  def close(self):
    self.tiles.cache_clear()
    super().close()

  def _load_tile(self, x: int, y: int) -> _Tile | None:
    tile = self.get(SHORTBREAD.zoom, x, y)
    return None if tile is None else _Tile(tile, x, y)

  def render(self, longitude: float, latitude: float, bearing: float, route: np.ndarray, meters_per_pixel: float = 1.) -> tuple[np.ndarray, bool, MapLabels]:
    image = np.zeros(FRAME.shape, dtype=np.uint8)
    center = mercator(np.array([[longitude, latitude]]))[0]
    radius = (math.hypot(*VIEW.ego) + 12) * meters_per_pixel / (VIEW.earth_circumference_m * math.cos(math.radians(latitude)))
    count = 1 << SHORTBREAD.zoom
    left, top = np.floor((center - radius) * count).astype(int)
    right, bottom = np.floor((center + radius) * count).astype(int)
    batches = []
    for x in range(left, right + 1):
      for y in range(top, bottom + 1):
        tile = self.tiles(x, y)
        if tile is None:
          return image, False, MapLabels()
        batches.append(tile.visible(center, radius))
    points, ends, colors, levels, names = zip(*batches, strict=True)

    def pixels(coords):
      return VIEW.ego + (project(coords, longitude, latitude, bearing) - VIEW.ego) / meters_per_pixel

    start, end = pixels(np.concatenate(points)), pixels(np.concatenate(ends))
    ink, z = np.concatenate(colors), np.concatenate(levels)
    streets = ink >= INK.service
    if not streets.any() or nearest_segment(start[streets], end[streets], VIEW.ego)[2] * meters_per_pixel > VIEW.max_road_distance_m:
      return image, False, MapLabels()
    path = pixels(mercator(route))
    text = ink < 0
    labels = _labels(start[text], end[text], ink[text], [name for group in names for name in group], path, meters_per_pixel)
    paint(image, start, end, ink, z, path, meters_per_pixel)
    return image, True, labels

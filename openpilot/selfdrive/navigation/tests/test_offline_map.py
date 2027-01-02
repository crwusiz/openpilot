import gzip
import sqlite3
from contextlib import closing
from dataclasses import dataclass

import numpy as np
import pytest

from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.helpers import readonly_array
from openpilot.selfdrive.navigation.offline_map import SHORTBREAD, MapLabels, OfflineMap, current_road_name, decode_tile, street_lines
from openpilot.selfdrive.navigation.offline_render import INK
from openpilot.selfdrive.navigation.renderer import VIEW


# Center of a single z14 tile in Seoul, away from tile boundaries.
@dataclass(frozen=True, slots=True)
class SeoulConfig:
  x: int = 13970
  y: int = 6344
  count: int = 1 << 14

  @property
  def lon(self) -> float:
    return 360 * (self.x + 0.5) / self.count - 180

  @property
  def lat(self) -> float:
    return np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * (self.y + 0.5) / self.count))))

  @property
  def route(self) -> np.ndarray:
    return readonly_array(((self.lon, self.lat), (self.lon + 0.002, self.lat)))


SEOUL = SeoulConfig()


def tile(kind=b'primary', flag=b'bridge', layer=b'streets'):
  # Small MVT fields all fit in one-byte lengths. The line crosses the tile center vertically.
  def field(number, value):
    return bytes([number << 3 | 2, len(value)]) + value

  line = bytes([9, 64, 0, 10, 0, 128, 1])  # MoveTo(32, 0), LineTo(32, 64)
  feature = field(2, bytes([0, 0, 1, 1])) + bytes([24, 2]) + field(4, line)
  tags = field(3, b'kind') + field(3, flag) + field(4, field(1, kind)) + field(4, bytes([56, 1]))
  return field(3, field(1, layer) + field(2, feature) + tags + bytes([40, 64, 120, 2]))


def feature(layer, paths, **props):
  """A z14 MVT feature with coordinates relative to the center of the Seoul test tile."""
  def varint(value):
    return bytes([value]) if value < 128 else bytes([128 | (value & 127)]) + varint(value >> 7)

  def field(number, value):
    return bytes([number * 8 + 2]) + varint(len(value)) + value

  geometry = bytearray()
  x = y = 0
  kind = SHORTBREAD.layers[layer]
  for path in paths:
    for i, (px, py) in enumerate(path):
      if i == 0:
        geometry.append(9)
      elif i == 1:
        geometry.extend(varint((len(path) - 1) * 8 + 2))
      for delta in (2048 + px - x, 2048 + py - y):
        geometry.extend(varint((delta << 1) ^ (delta >> 31)))
      x, y = 2048 + px, 2048 + py
    if kind == 3:
      geometry.append(15)
  tags = bytes(i for i in range(len(props)) for _ in range(2))
  item = field(2, tags) + bytes([24, kind]) + field(4, geometry)
  keys = b''.join(field(3, key.encode()) for key in props)
  values = b''.join(field(4, field(1, value.encode())) for value in props.values())
  return field(3, field(1, layer) + field(2, item) + keys + values)


def archive(path, data):
  with closing(sqlite3.connect(path)) as db:
    db.execute('CREATE TABLE tiles(zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)')
    db.execute('INSERT INTO tiles VALUES (14, ?, ?, ?)', (SEOUL.x, SEOUL.count - 1 - SEOUL.y, data))
    db.commit()
  return OfflineMap(path)


@pytest.mark.parametrize(('flag', 'style', 'level'), [(b'bridge', INK.primary, 1), (b'tunnel', INK.primary, -1), (b'link', INK.ramp, 0)])
def test_streets(flag, style, level):
  (line, line_style, line_level), = street_lines(tile(flag=flag))
  assert (line_style, line_level) == (style, level)
  np.testing.assert_equal(line, [[0.5, 0], [0.5, 1]])


def test_tms_map_and_cache(tmp_path):
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(tile()))) as offline:
    frame, valid, labels = offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route)
    assert valid and frame.shape == FRAME.shape and frame.dtype == np.uint8
    assert labels == MapLabels()
    x, y = VIEW.ego.astype(int)
    assert frame[y - 50, x] == INK.primary * 17 and frame[y, x + 50] == INK.route * 17
    rotated, valid, _ = offline.render(SEOUL.lon, SEOUL.lat, 90., SEOUL.route)
    assert valid and rotated[y - 50, x] == INK.route * 17 and rotated[y, x + 50] == INK.primary * 17
    assert offline.tiles.cache_info().hits == 1
    assert not offline.render(SEOUL.lon + 1, SEOUL.lat, 0., SEOUL.route)[1]


@pytest.mark.parametrize(('kind', 'ink'), [(b'motorway', INK.motorway), (b'trunk', INK.trunk), (b'primary', INK.primary),
                                         (b'secondary', INK.secondary), (b'residential', INK.street), (b'service', INK.service)])
def test_road_classes_keep_their_own_color(tmp_path, kind, ink):
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(tile(kind)))) as offline:
    frame, valid, _ = offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route)
    assert valid and frame[120, 128] == ink * 17


def test_area_rings_water_stream_and_buildings_at_two_scales(tmp_path):
  outer = [(-220, -370), (-40, -370), (-40, -40), (-220, -40)]
  hole = [(-180, -290), (-180, -240), (-110, -240), (-110, -290)]
  building = [(60, -170), (200, -170), (200, -100), (60, -100)]
  water = [(60, -340), (200, -340), (200, -240), (60, -240)]
  data = (tile() + feature(b'land', [outer, hole], kind='park') + feature(b'buildings', [building])
          + feature(b'water_polygons', [water]) + feature(b'water_lines', [[(45, -200), (205, -200)]], kind='stream'))
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(data))) as offline:
    for scale in (1., 2.):
      image, valid, _ = offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route, scale)
      assert valid
      for x, y, color in [(-66, -60, INK.green), (-66, -125, INK.ground), (60, -65, INK.building), (60, -130, INK.water)]:
        assert image[192 + int(y / scale), 128 + int(x / scale)] == color * 17
      assert INK.stream in image[:, 128 + int(60 / scale)] % 16


def test_label_direction_junction_proximity_and_road_number(tmp_path):
  data = (tile() + feature(b'street_labels', [[(-500, 0), (500, 0)]], kind='primary', name='교차도로')
          + feature(b'street_labels', [[(8, -500), (8, 500)]], kind='motorway', name='경부고속도로', ref='1')
          + feature(b'street_labels_points', [[(0, -180)]], kind='motorway_junction', name='학의분기점', ref='32')
          + feature(b'street_labels_points', [[(100, -95)]], kind='motorway_junction', name='옆 도로', ref='33')
          + feature(b'street_labels_points', [[(0, 50)]], kind='motorway_junction', name='지난 출구', ref='34'))
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(data))) as offline:
    north = np.array([[SEOUL.lon, SEOUL.lat], [SEOUL.lon, SEOUL.lat + .003]])
    _, valid, labels = offline.render(SEOUL.lon, SEOUL.lat, 0., north)
    assert valid and (labels.road, labels.ref, labels.junction, labels.exit_ref) == ('경부고속도로', '1', '학의JC', '32')
    assert labels.x == 128 and 100 <= labels.y <= 110
    _, _, east = offline.render(SEOUL.lon, SEOUL.lat, 90., SEOUL.route)
    assert east == MapLabels('교차도로')
    _, _, away = offline.render(SEOUL.lon + .0004, SEOUL.lat, 0., north)
    assert not away.road


def test_cluster_road_only_uses_nearby_aligned_label_and_reloads_installed_map(tmp_path):
  path = tmp_path / 'korea.mbtiles'
  for north in ('한밭대로', '바뀐도로'):
    data = (tile() + feature(b'street_labels', [[(-500, 0), (500, 0)]], kind='primary', name='교차도로')
            + feature(b'street_labels', [[(8, -500), (8, 500)]], kind='primary', name=north)
            + feature(b'street_labels_points', [[(0, -30)]], kind='motorway_junction', name='다음분기점'))
    staged = tmp_path / 'new.mbtiles'
    archive(staged, gzip.compress(data)).close()
    with closing(sqlite3.connect(staged)) as db:
      db.execute('CREATE TABLE metadata(name TEXT, value TEXT)')
      db.executemany('INSERT INTO metadata VALUES (?, ?)', [('name', 'Shortbread'), ('format', 'pbf'), ('maxzoom', '14')])
      db.commit()
    staged.replace(path)
    assert current_road_name(path, SEOUL.lon, SEOUL.lat, 0.) == north
    assert current_road_name(path, SEOUL.lon, SEOUL.lat, 90.) == '교차도로'
    assert not current_road_name(path, SEOUL.lon + .0004, SEOUL.lat, 0.)


def test_non_road_details_cannot_establish_coverage(tmp_path):
  park = feature(b'land', [[(-500, -500), (500, -500), (500, 500), (-500, 500)]], kind='forest')
  stream = feature(b'water_lines', [[(0, -50), (0, 200)]], kind='river')
  name = feature(b'street_labels', [[(0, -50), (0, 200)]], kind='primary', name='세종대로')
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(park + stream + name))) as offline:
    assert not offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route)[1]


def test_zoom_hides_parking_aisles_but_keeps_the_only_street(tmp_path):
  aisle = feature(b'streets', [[(120, -500), (120, 500)]], kind='service')
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(tile() + aisle))) as offline:
    local, valid, _ = offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route)
    assert valid and INK.service in local % 16
    wide, valid, _ = offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route, 3.)
    assert valid and INK.service not in wide % 16
  with closing(archive(tmp_path / 'parking.mbtiles', gzip.compress(aisle))) as offline:
    only, valid, _ = offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route, 3.)
    assert valid and INK.service in only % 16


def test_subdividing_dense_strokes_does_not_change_colors(tmp_path):
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(tile()))) as offline:
    frame, _, _ = offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route)
    repeated = np.repeat(SEOUL.route, 1024, axis=0)
    dense, _, _ = offline.render(SEOUL.lon, SEOUL.lat, 0., repeated)
    np.testing.assert_equal(frame, dense)


@pytest.mark.parametrize('data', [tile(b'footway'), tile(flag=b'rail'), tile(layer=b'street_labels')])
def test_non_roads_cannot_validate_a_map(tmp_path, data):
  with closing(archive(tmp_path / 'korea.mbtiles', gzip.compress(data))) as offline:
    assert not offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route)[1]


@pytest.mark.parametrize('data', [b'not gzip', gzip.compress(tile())[:-5], gzip.compress(tile()) + b'junk', gzip.compress(tile()[:-3])])
def test_bad_tiles(tmp_path, data):
  with closing(archive(tmp_path / 'korea.mbtiles', data)) as offline, pytest.raises(ValueError):
    offline.render(SEOUL.lon, SEOUL.lat, 0., SEOUL.route)


def test_tile_expansion_is_bounded():
  with pytest.raises(ValueError):
    decode_tile(gzip.compress(bytes(SHORTBREAD.max_tile_bytes + 1)))


def test_missing_archive_is_never_created(tmp_path):
  path = tmp_path / 'korea.mbtiles'
  with pytest.raises(sqlite3.OperationalError):
    OfflineMap(path)
  assert not path.exists()

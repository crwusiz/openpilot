import gzip
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from openpilot.selfdrive.navigation import underpass
from openpilot.selfdrive.navigation.tests.test_offline_map import SEOUL, archive, tile


@pytest.mark.parametrize(('flag', 'offset', 'expected'), [
  (b'tunnel', 0., True), (b'bridge', 0., False), (b'tunnel', .0002, False),
])
def test_underpass_requires_route_overlap_and_an_installed_map(tmp_path, monkeypatch, flag, offset, expected):
  path = tmp_path / 'test.mbtiles'
  monkeypatch.setattr(underpass, 'map_path', lambda: path)
  route = np.array([[SEOUL.lat - .003, SEOUL.lon + offset], [SEOUL.lat + .003, SEOUL.lon + offset]], dtype='>f4')
  assert underpass.underpass_offset(route.tobytes(), 400) is None
  archive(path, gzip.compress(tile(flag=flag))).close()
  with closing(sqlite3.connect(path)) as db:
    db.execute('CREATE TABLE metadata(name TEXT, value TEXT)')
    db.executemany('INSERT INTO metadata VALUES (?, ?)', [('name', 'Shortbread'), ('format', 'pbf'), ('maxzoom', '14')])
    db.commit()
  assert (underpass.underpass_offset(route.tobytes(), 400) is not None) is expected
  assert underpass.underpass_offset(route.tobytes(), 1200) is None
  assert underpass.underpass_offset(route.tobytes(), 5) is None
  crossing = np.array([[SEOUL.lat, SEOUL.lon - .003], [SEOUL.lat, SEOUL.lon + .003]], dtype='>f4')
  assert underpass.underpass_offset(crossing.tobytes(), 400) is None


def test_crossings_do_not_hide_a_tunnel_but_a_parallel_surface_road_does(monkeypatch):
  path = np.column_stack([np.full(11, SEOUL.lon), np.linspace(SEOUL.lat - .0005, SEOUL.lat + .0005, 11)])
  lines = [(np.array([[.502, .4], [.502, .6]]), 1, -1), (np.array([[.4, .5], [.6, .5]]), 1, 0)]
  monkeypatch.setattr(underpass, 'street_lines', lambda _: lines)

  class Tiles:
    def get(self, z, x, y):
      return b'tile' if (z, x, y) == (14, SEOUL.x, SEOUL.y) else None

  assert underpass._entrance_offset(Tiles(), path) == 0
  lines.append((np.array([[.5, .4], [.5, .6]]), 1, 0))
  assert underpass._entrance_offset(Tiles(), path) is None

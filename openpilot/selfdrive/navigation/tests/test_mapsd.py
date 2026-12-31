import gzip
import sqlite3
import struct
import sys
import time
from contextlib import closing
from unittest.mock import MagicMock

import numpy as np
import pytest

from openpilot.common.testing import stub
from openpilot.cereal import log
from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.mapsd import MAPSD, MapInputStatus, MapsD
from openpilot.selfdrive.navigation.pmtiles import TileFetchError
from openpilot.selfdrive.navigation.renderer import MapRenderer
from openpilot.selfdrive.navigation.route import TRACKING, cumulative_distance
from openpilot.selfdrive.navigation.tbt import tbt_route_id
from openpilot.selfdrive.navigation.tests.test_offline_map import SEOUL, archive, tile
from openpilot.selfdrive.navigation.vector_tile import Road


class Messages(dict):
  def __init__(self):
    super().__init__((name, log.Event.new_message().init(name)) for name in
                     ('navInstruction', 'navRoute', 'naviTbtRoute', 'gpsLocationExternal', 'gpsLocation'))
    self.updated = dict.fromkeys(self, True)
    self.valid = dict.fromkeys(self, True)
    self.recv_time = dict.fromkeys(self, 100.)
    self.logMonoTime = dict.fromkeys(self, 100_000_000_000)


@pytest.fixture
def frame(monkeypatch):
  monkeypatch.setattr(time, 'monotonic', lambda: 100.)
  sm = Messages()
  gps = sm['gpsLocationExternal']
  gps.hasFix, gps.longitude, gps.latitude, gps.speed = True, 127., 37., 20.
  sm.recv_time['gpsLocationExternal'] = 99.5
  sm.logMonoTime['gpsLocationExternal'] = 99_500_000_000
  native = sm['navRoute']
  native.routeId = 11
  native.coordinates = [{'longitude': 127., 'latitude': 37.}, {'longitude': 127.01, 'latitude': 37.}]
  phone = sm['naviTbtRoute']
  phone.sessionId, phone.routeEpoch = 2**64 - 1, 2**32 - 1
  phone.points = struct.pack('!ffff', 37., 127., 37.01, 127.)
  sm['navInstruction'].routeId = tbt_route_id(phone)
  mapsd = MapsD()
  mapsd.renderer = MagicMock()
  mapsd.renderer.render.return_value = np.ones(FRAME.shape, dtype=np.uint8), True
  return sm, mapsd


def assert_blank(sm, mapsd):
  image, timestamp = mapsd.update(sm)
  assert timestamp == 0 and not image.any()


def test_map_status_uses_render_input_and_reports_missing_gps_with_a_valid_route(frame, monkeypatch):
  sm, mapsd = frame
  mapsd.tile_source = 'osm'
  sm.valid['gpsLocation'] = False
  gps = sm['gpsLocationExternal']
  gps.satelliteCount = 9
  publish = MagicMock()
  status = MapInputStatus(publish)

  def update(now):
    monkeypatch.setattr(time, 'monotonic', lambda: now)
    sm.recv_time['navInstruction'] = now
    _, stamp = mapsd.update(sm)
    status.update(sm, mapsd, bool(stamp))

  update(100.)
  publish.assert_called_once_with('mapsd.input_status', gps_fix=True, route=True, rendered=True, source='osm', reason='ready',
                                  satellites=9, first_fix_s=0, position='c4', gps_state='ready', vehicle_state='absent')
  gps.hasFix, gps.satelliteCount = False, 3
  update(100.5)
  assert publish.call_count == 1
  update(101.)
  publish.assert_called_with('mapsd.input_status', gps_fix=False, route=True, rendered=False, source='osm', reason='no_fix',
                             satellites=3, first_fix_s=0, position='none', gps_state='no_fix', vehicle_state='absent')
  gps.satelliteCount = 2
  sm.recv_time['gpsLocationExternal'] = 102.
  sm.logMonoTime['gpsLocationExternal'] = 102_000_000_000
  update(102.)
  assert publish.call_count == 2
  update(104.)
  publish.assert_called_with('mapsd.input_status', gps_fix=False, route=True, rendered=False, source='osm', reason='no_gps',
                             satellites=0, first_fix_s=0, position='none', gps_state='no_gps', vehicle_state='absent')
  update(133.)
  assert publish.call_count == 3
  update(134.)
  assert publish.call_count == 4
  mapsd.renderer.render.assert_called_once()


def test_map_status_keeps_first_fix_wait_even_if_the_first_fix_is_brief(frame, monkeypatch):
  sm, mapsd = frame
  publish = MagicMock()
  status = MapInputStatus(publish)
  sm.valid['navInstruction'] = False
  for now, fix, expected in ((100., False, None), (1505., False, None), (1505.2, True, None), (1506., False, 1405), (1540., True, 1405)):
    monkeypatch.setattr(time, 'monotonic', lambda now=now: now)
    sm.recv_time['gpsLocationExternal'] = now
    sm.logMonoTime['gpsLocationExternal'] = round(now * 1e9)
    sm['gpsLocationExternal'].hasFix = fix
    assert_blank(sm, mapsd)
    status.update(sm, mapsd, False)
    assert publish.call_args.kwargs['first_fix_s'] == expected
  assert publish.call_args.kwargs['reason'] == 'no_route'


def test_map_status_distinguishes_invalid_position_from_off_route(frame):
  sm, mapsd = frame
  gps = sm['gpsLocationExternal']
  gps.longitude = float('nan')
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'invalid_fix'
  gps.longitude = 127.01
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'off_route'
  gps.longitude = 127.
  assert mapsd.update(sm)[1] and mapsd.render_reason == 'ready'


@pytest.fixture
def installed_map(tmp_path, monkeypatch, frame):
  sm, mapsd = frame
  path = tmp_path / 'korea.mbtiles'
  monkeypatch.setattr('openpilot.selfdrive.navigation.mapsd.map_path', lambda: path)
  sm['gpsLocationExternal'].longitude, sm['gpsLocationExternal'].latitude = SEOUL.lon, float(SEOUL.lat)
  sm['gpsLocationExternal'].speed = 0.
  sm['navInstruction'].routeId = sm['navRoute'].routeId
  sm['navRoute'].coordinates = [{'longitude': float(lon), 'latitude': float(lat)} for lon, lat in SEOUL.route]
  mapsd.close()

  def install(data, name='Shortbread'):
    archive(path, data).close()
    with closing(sqlite3.connect(path)) as db:
      db.execute('CREATE TABLE metadata(name TEXT, value TEXT)')
      db.executemany('INSERT INTO metadata VALUES (?,?)', [('name', name), ('format', 'pbf'), ('maxzoom', '14')])
      db.commit()
  yield sm, mapsd, install
  mapsd.close()


def test_local_osm_supplies_training_style_map_without_remote_metadata(installed_map, monkeypatch):
  sm, mapsd, install = installed_map
  install(gzip.compress(tile()))
  remote = MagicMock(side_effect=AssertionError('No network access for an installed map'))
  monkeypatch.setitem(sys.modules, 'openpilot.selfdrive.navigation.tiles', stub(RemoteTiles=remote))
  image, stamp = mapsd.update(sm)
  assert stamp == sm.logMonoTime['gpsLocationExternal'] and mapsd.tile_source == 'osm'
  assert mapsd.route_id == sm['navInstruction'].routeId
  assert image.shape == FRAME.shape and image.dtype == np.uint8
  # Equivalent Protomaps geometry must paint the very same pixels, including the bridge and route.
  road = Road(np.array([[.5, 0.], [.5, 1.]]), 'highway', 'primary', False, True)
  reference = MapRenderer(stub(min_zoom=14, max_zoom=14, get=lambda *_: b'road'), lambda _: [road])
  expected, valid = reference.render(*mapsd.tracker.pose(mapsd.tracker.progress), mapsd.tracker.route)
  assert valid
  np.testing.assert_array_equal(image, expected)
  sm['gpsLocationExternal'].hasFix = False
  assert_blank(sm, mapsd)
  sm['gpsLocationExternal'].hasFix = True
  sm['navInstruction'].routeId = 99
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'no_route'
  remote.assert_not_called()


@pytest.mark.parametrize('data', [tile(b'footway'), tile(flag=b'rail'), tile(layer=b'street_labels')], ids=['footway', 'rail', 'labels'])
def test_local_osm_must_have_vehicle_roads(installed_map, data):
  sm, mapsd, install = installed_map
  install(gzip.compress(data))
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'no_roads'


def test_first_installation_replaces_remote_reader_during_retry(installed_map):
  sm, mapsd, install = installed_map
  remote = MagicMock()
  mapsd.renderer = remote
  mapsd.tile_source, mapsd.retry_at = 'remote', 160.
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'retry'
  install(gzip.compress(tile()))
  mapsd.next_installation_check = 100.
  image, stamp = mapsd.update(sm)
  assert stamp and image.any() and mapsd.tile_source == 'osm'
  remote.archive.close.assert_called_once()
  remote.render.assert_not_called()


@pytest.mark.parametrize('data,name', [(b'broken', 'Shortbread'), ('not a blob', 'Shortbread'), (gzip.compress(tile()), 'unknown')],
                         ids=['broken', 'wrong_type', 'wrong_schema'])
def test_corrupt_archive_does_not_publish_route_only_map(installed_map, data, name, monkeypatch):
  sm, mapsd, install = installed_map
  install(data, name)
  logger = MagicMock()
  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog', stub(cloudlog=logger))
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'tile_error'
  assert mapsd.renderer is None
  logger.event.assert_called_once_with('mapsd.tiles_unavailable', error=True, stage='osm', reason='invalid_response',
                                       http_status=None, retry_seconds=MAPSD.retry_s)


def test_instruction_selects_cached_route_and_compensates_for_gps_age(frame):
  sm, mapsd = frame
  image, stamp = mapsd.update(sm)
  assert image.any() and stamp == sm.logMonoTime['gpsLocationExternal']
  assert mapsd.route_id == 2**64 - 1
  lon, lat, bearing, _ = mapsd.renderer.render.call_args.args
  assert lon == 127. and bearing == 0.
  assert (lat - 37.) * TRACKING.meters_per_degree == pytest.approx(10.)
  tracker = mapsd.tracker
  mapsd.update(sm)
  assert mapsd.tracker is tracker
  mapsd.renderer.prefetch.assert_called_once()

  sm.updated = dict.fromkeys(sm, False)
  sm['navInstruction'].routeId = 11
  assert mapsd.update(sm)[1] and mapsd.route_id == 11
  assert mapsd.renderer.render.call_args.args[2] == pytest.approx(90.)
  sm['navInstruction'].routeId = 0
  assert_blank(sm, mapsd)
  assert mapsd.route_id == 0


def test_route_replacement_waits_for_a_fresh_matching_instruction(frame):
  sm, mapsd = frame
  assert mapsd.update(sm)[1]
  sm['naviTbtRoute'].routeEpoch = 1
  assert_blank(sm, mapsd)
  sm.updated['naviTbtRoute'] = False
  sm['navInstruction'].routeId = tbt_route_id(sm['naviTbtRoute'])
  assert mapsd.update(sm)[1]
  for service in ('navInstruction', 'naviTbtRoute'):
    sm.valid[service] = False
    assert_blank(sm, mapsd)
    sm.valid[service] = True
  for received in (98., 100.1):
    sm.recv_time['navInstruction'] = received
    assert_blank(sm, mapsd)
  sm.recv_time['navInstruction'] = 100.
  assert mapsd.update(sm)[1]


@pytest.mark.parametrize('points', [
  b'', b'partial', struct.pack('!ff', 37., 127.) * (MAPSD.max_route_points + 1),
  struct.pack('!ffff', 37., 127., 37., 127.), struct.pack('!ffff', 37., 127., 37., float('nan')),
  struct.pack('!ffff', 37., 127., 90., 127.), struct.pack('!ffff', 37., 127., 37., 181.),
], ids=['empty', 'partial', 'oversize', 'degenerate', 'nan', 'polar', 'invalid_longitude'])
def test_bad_phone_route_never_fetches_tiles(frame, points):
  sm, mapsd = frame
  sm['naviTbtRoute'].points = points
  assert_blank(sm, mapsd)
  mapsd.renderer.prefetch.assert_not_called()


def test_off_route_and_stale_gps_cannot_move_or_reuse_previous_map(frame):
  sm, mapsd = frame
  assert mapsd.update(sm)[1]
  gps = sm['gpsLocationExternal']
  gps.longitude, gps.latitude = 127.001, 37.005
  assert_blank(sm, mapsd)
  assert mapsd.tracker.progress == 0.
  gps.longitude, gps.latitude = 127., 37.
  sm.recv_time['gpsLocationExternal'] = 98.
  assert_blank(sm, mapsd)
  sm.recv_time['gpsLocationExternal'] = 100.
  gps.speed = float('nan')
  assert_blank(sm, mapsd)
  mapsd.renderer.render.assert_called_once()
  gps.speed = 20.
  mapsd.renderer.render.return_value = np.ones(FRAME.shape, dtype=np.uint8), False
  assert_blank(sm, mapsd)


def test_prefetch_is_bounded_by_distance_even_for_sparse_routes(frame):
  sm, mapsd = frame
  sm['naviTbtRoute'].points = struct.pack('!ffff', 37., 127., 40., 127.)
  for latitude in (37., 37.01):
    sm['gpsLocationExternal'].latitude = latitude
    assert mapsd.update(sm)[1]
    points = mapsd.renderer.prefetch.call_args.args[0]
    assert cumulative_distance(points)[-1] == pytest.approx(MAPSD.prefetch_m)
  assert mapsd.renderer.prefetch.call_count == 2


def test_fetch_backoff_starts_after_failure_and_resets_after_recovery(frame, monkeypatch):
  sm, mapsd = frame
  now = [100.]
  logger = MagicMock()
  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog', stub(cloudlog=logger))
  monkeypatch.setattr(time, 'monotonic', lambda: now[0])

  def timeout(*_args):
    now[0] += 11.
    raise TileFetchError('metadata', 'timeout')

  render = MagicMock(side_effect=timeout)
  monkeypatch.setattr(mapsd, '_render', render)
  for index, delay in enumerate((10, 20, 40, 60, 60), 1):
    sm.recv_time.update(dict.fromkeys(sm, now[0]))
    sm.logMonoTime['gpsLocationExternal'] = round(now[0] * 1e9)
    assert_blank(sm, mapsd)
    assert mapsd.retry_at == now[0] + delay
    logger.event.assert_called_with('mapsd.tiles_unavailable', error=True, stage='metadata', reason='timeout',
                                    http_status=None, retry_seconds=delay)
    now[0] = mapsd.retry_at - .01
    sm.recv_time.update(dict.fromkeys(sm, now[0]))
    sm.logMonoTime['gpsLocationExternal'] = round(now[0] * 1e9)
    assert_blank(sm, mapsd)
    assert render.call_count == logger.event.call_count == index
    now[0] = mapsd.retry_at
  render.side_effect = None
  render.return_value = np.ones(FRAME.shape, dtype=np.uint8)
  assert mapsd.update(sm)[1]
  render.side_effect = timeout
  assert_blank(sm, mapsd)
  assert mapsd.retry_at == now[0] + 10


def test_replay_without_instructions_uses_the_native_route(frame):
  sm, mapsd = frame
  del sm.valid['navInstruction']
  assert mapsd.update(sm)[1]
  assert mapsd.renderer.render.call_args.args[2] == pytest.approx(90.)
  sm['navRoute'].coordinates = []
  assert_blank(sm, mapsd)


def set_vehicle(sm, *, longitude=127., latitude=37., speed=6., status='ready', stamp=99_500_000_000):
  key = 'navVehiclePosition'
  sm[key] = log.Event.new_message().init(key)
  sm[key].longitude, sm[key].latitude, sm[key].speed, sm[key].status = longitude, latitude, speed, status
  sm.valid[key] = sm.updated[key] = True
  sm.recv_time[key], sm.logMonoTime[key] = 99.99, stamp


@pytest.mark.parametrize('problem', ['missing', 'no_fix', 'old_receipt', 'old_stamp', 'future_stamp', 'poor_accuracy',
                                     'invalid_accuracy', 'invalid_position', 'invalid_speed'])
def test_auxiliary_position_only_when_receiver_unusable(frame, problem):
  sm, mapsd = frame
  key = 'gpsLocationExternal'
  gps = sm[key]
  set_vehicle(sm)
  if problem == 'missing':
    sm.valid[key] = False
  elif problem == 'no_fix':
    gps.hasFix = False
  elif problem == 'old_receipt':
    sm.recv_time[key] = 98.
  elif problem == 'old_stamp':
    sm.logMonoTime[key] = 98_000_000_000
  elif problem == 'future_stamp':
    sm.logMonoTime[key] = 100_000_000_001
  elif problem == 'poor_accuracy':
    gps.horizontalAccuracy = 26.
  elif problem == 'invalid_accuracy':
    gps.horizontalAccuracy = float('nan')
  elif problem == 'invalid_position':
    gps.latitude = float('nan')
  else:
    gps.speed = float('inf')
  image, stamp = mapsd.update(sm)
  assert image.any() and mapsd.position.vehicle and stamp == sm.logMonoTime['navVehiclePosition']
  # Project from the original CAN timestamp, not the later receipt.
  assert (mapsd.renderer.render.call_args.args[1] - 37.) * TRACKING.meters_per_degree == pytest.approx(3.)
  # A good C4 fix wins even when another receiver and the vehicle have newer reports.
  receiver = sm['gpsLocation']
  receiver.longitude, receiver.latitude, receiver.hasFix = 127., 37., True
  sm.logMonoTime['gpsLocation'] = 99_100_000_000
  assert mapsd.update(sm)[1] == sm.logMonoTime['gpsLocation']
  assert not mapsd.position.vehicle and mapsd.position.gps_state == 'ready'


@pytest.mark.parametrize('values', [
  {'longitude': 0.}, {'latitude': -1.}, {'longitude': 181.}, {'latitude': float('nan')}, {'speed': -3.},
  {'status': 'checking'}, {'status': 'jump'}, {'stamp': 0}, {'stamp': 98_000_000_000}, {'stamp': 100_000_000_001},
])
def test_bad_or_stale_vehicle_position_cannot_supply_a_map(frame, values):
  sm, mapsd = frame
  sm['gpsLocationExternal'].hasFix = False
  set_vehicle(sm, **values)
  assert_blank(sm, mapsd)
  mapsd.renderer.render.assert_not_called()


def test_vehicle_requires_matching_route_and_never_overrides_good_off_route_gps(frame):
  sm, mapsd = frame
  gps = sm['gpsLocationExternal']
  gps.longitude = 127.01
  set_vehicle(sm)
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'off_route' and not mapsd.position.vehicle
  gps.hasFix = False
  sm['navVehiclePosition'].longitude = 127.01
  assert_blank(sm, mapsd)
  assert mapsd.render_reason == 'off_route' and mapsd.position.vehicle
  sm['navVehiclePosition'].longitude = 127.
  sm['navInstruction'].routeId = 8
  assert_blank(sm, mapsd)
  mapsd.renderer.render.assert_not_called()


def test_vehicle_fix_does_not_set_gnss_timing_or_advance_restored_receiver(frame, monkeypatch):
  sm, mapsd = frame
  sm.valid['gpsLocation'] = False
  gps = sm['gpsLocationExternal']
  gps.hasFix = False
  set_vehicle(sm, latitude=37.00015, speed=0.)
  publish = MagicMock()
  status = MapInputStatus(publish)
  assert mapsd.update(sm)[1] and mapsd.position.vehicle
  status.update(sm, mapsd, True)
  values = publish.call_args.kwargs
  assert values['position'] == 'vehicle' and values['gps_state'] == 'no_fix' and not values['gps_fix']
  assert values['first_fix_s'] is None and values['reason'] == 'ready' and values['vehicle_state'] == 'ready'
  assert mapsd.tracker.progress > 15.
  monkeypatch.setattr(time, 'monotonic', lambda: 101.)
  gps.hasFix, gps.horizontalAccuracy = True, 4.
  sm.recv_time['gpsLocationExternal'] = 101.
  sm.logMonoTime['gpsLocationExternal'] = 101_000_000_000
  assert mapsd.update(sm)[1] and not mapsd.position.vehicle
  assert mapsd.tracker.progress == 0.
  status.update(sm, mapsd, True)
  assert publish.call_args.kwargs['first_fix_s'] == 1 and publish.call_args.kwargs['position'] == 'c4'

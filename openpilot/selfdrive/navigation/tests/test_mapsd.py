import struct
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from openpilot.cereal import log
from openpilot.selfdrive.navigation.mapsd import MAX_ROUTE_POINTS, PREFETCH_M, MapInputStatus, MapsD
from openpilot.selfdrive.navigation.pmtiles import TileFetchError
from openpilot.selfdrive.navigation.renderer import SIZE
from openpilot.selfdrive.navigation.route import METERS_PER_DEGREE, cumulative_distance
from openpilot.selfdrive.navigation.tbt import tbt_route_id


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
  mapsd.renderer.render.return_value = np.ones((SIZE, SIZE), dtype=np.uint8), True
  return sm, mapsd


def assert_blank(sm, mapsd):
  image, timestamp = mapsd.update(sm)
  assert timestamp == 0 and not image.any()


def test_map_status_uses_render_input_and_reports_missing_gps_with_a_valid_route(frame, monkeypatch):
  sm, mapsd = frame
  publish = MagicMock()
  status = MapInputStatus(publish)

  def update(now):
    monkeypatch.setattr(time, 'monotonic', lambda: now)
    sm.recv_time['navInstruction'] = now
    _, stamp = mapsd.update(sm)
    status.update(mapsd.gps_fix, mapsd.tracker is not None, bool(stamp))

  update(100.)
  publish.assert_called_once_with('mapsd.input_status', gps_fix=True, route=True, rendered=True)
  sm['gpsLocationExternal'].hasFix = False
  update(100.5)
  assert publish.call_count == 1
  update(101.)
  publish.assert_called_with('mapsd.input_status', gps_fix=False, route=True, rendered=False)
  update(130.)
  assert publish.call_count == 2
  update(131.)
  assert publish.call_count == 3


def test_instruction_selects_cached_route_and_compensates_for_gps_age(frame):
  sm, mapsd = frame
  image, stamp = mapsd.update(sm)
  assert image.any() and stamp == sm.logMonoTime['gpsLocationExternal']
  assert mapsd.route_id == 2**64 - 1
  lon, lat, bearing, _ = mapsd.renderer.render.call_args.args
  assert lon == 127. and bearing == 0.
  assert (lat - 37.) * METERS_PER_DEGREE == pytest.approx(10.)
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
  b'', b'partial', struct.pack('!ff', 37., 127.) * (MAX_ROUTE_POINTS + 1),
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
  mapsd.renderer.render.return_value = np.ones((SIZE, SIZE), dtype=np.uint8), False
  assert_blank(sm, mapsd)


def test_prefetch_is_bounded_by_distance_even_for_sparse_routes(frame):
  sm, mapsd = frame
  sm['naviTbtRoute'].points = struct.pack('!ffff', 37., 127., 40., 127.)
  for latitude in (37., 37.01):
    sm['gpsLocationExternal'].latitude = latitude
    assert mapsd.update(sm)[1]
    points = mapsd.renderer.prefetch.call_args.args[0]
    assert cumulative_distance(points)[-1] == pytest.approx(PREFETCH_M)
  assert mapsd.renderer.prefetch.call_count == 2


def test_fetch_backoff_starts_after_failure_and_resets_after_recovery(frame, monkeypatch):
  sm, mapsd = frame
  now = [100.]
  logger = MagicMock()
  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog', SimpleNamespace(cloudlog=logger))
  monkeypatch.setattr(time, 'monotonic', lambda: now[0])

  def timeout(*_args):
    now[0] += 11.
    raise TileFetchError('metadata', 'timeout')

  render = MagicMock(side_effect=timeout)
  monkeypatch.setattr(mapsd, '_render', render)
  for index, delay in enumerate((10, 20, 40, 60, 60), 1):
    sm.recv_time.update(dict.fromkeys(sm, now[0]))
    assert_blank(sm, mapsd)
    assert mapsd.retry_at == now[0] + delay
    logger.event.assert_called_with('mapsd.tiles_unavailable', error=True, stage='metadata', reason='timeout',
                                    http_status=None, retry_seconds=delay)
    now[0] = mapsd.retry_at - .01
    sm.recv_time.update(dict.fromkeys(sm, now[0]))
    assert_blank(sm, mapsd)
    assert render.call_count == logger.event.call_count == index
    now[0] = mapsd.retry_at
  render.side_effect = None
  render.return_value = np.ones((SIZE, SIZE), dtype=np.uint8)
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

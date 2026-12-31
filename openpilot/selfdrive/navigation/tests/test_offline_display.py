import select
import socket
import struct
import time
from contextlib import closing
from dataclasses import dataclass, field
from unittest.mock import Mock

import numpy as np
import pytest

from openpilot.cereal import log
from openpilot.selfdrive.navigation import FRAME, offline_display as display
from openpilot.selfdrive.navigation import offline_download
from openpilot.selfdrive.navigation.model_input import NavigationInput
from openpilot.selfdrive.navigation.offline_map import MapLabels
from openpilot.selfdrive.navigation.tbt import tbt_route_id


@dataclass(frozen=True, slots=True)
class FixConfig:
  now: float = 100.
  stamp: int = 99_500_000_000
  lon: float = 127.
  lat: float = 37.
  labels: MapLabels = field(default_factory=lambda: MapLabels('경부고속도로', '1', '양재IC', '49', 126, 110))


FIX = FixConfig()


class Messages(dict):
  def __init__(self):
    super().__init__((name, log.Event.new_message().init(name)) for name in
                     ('gpsLocation', 'gpsLocationExternal', 'navRoute', 'naviTbtRoute', 'navInstruction', 'naviTbt'))
    self.updated = dict.fromkeys(self, True)
    self.valid = dict.fromkeys(self, True)
    self.recv_time = dict.fromkeys(self, FIX.now - 0.5)
    self.logMonoTime = dict.fromkeys(self, FIX.stamp)
    self.update = Mock()


@pytest.fixture
def inputs(monkeypatch):
  monkeypatch.setattr(time, 'monotonic', lambda: FIX.now)
  monkeypatch.setattr(time, 'monotonic_ns', lambda: int(FIX.now * 1e9))
  sm = Messages()
  gps = sm['gpsLocation']
  gps.hasFix, gps.longitude, gps.latitude = True, FIX.lon, FIX.lat
  route = sm['naviTbtRoute']
  route.sessionId, route.routeEpoch = 2**64 - 1, 2**32 - 1
  route.points = struct.pack('!ffff', FIX.lat, FIX.lon, FIX.lat + .01, FIX.lon)
  sm['navInstruction'].routeId = tbt_route_id(route)
  renderer = Mock()
  renderer.render.return_value = np.full(FRAME.shape, 42, dtype=np.uint8), True, FIX.labels
  return sm, renderer


def test_frame_uses_original_fix_and_switches_routes(inputs):
  sm, renderer = inputs
  view = display.DisplayRoute(renderer)
  data = view.frame(sm)
  assert display.PACKET.header.unpack_from(data)[:2] == (2**64 - 1, FIX.stamp)
  assert display.unpack_frame(data).labels == FIX.labels
  assert data[display.PACKET.header.size:] == bytes([42]) * FRAME.pixels
  assert renderer.render.call_args.args[:3] == pytest.approx((FIX.lon, FIX.lat, 0.))
  tracker = view.tracker
  assert view.frame(sm) == data and view.tracker is tracker
  sm['navInstruction'].routeId = 17
  assert view.frame(sm) == display.PACKET.blank
  native = sm['navRoute']
  native.routeId = 17
  native.coordinates = [{'longitude': FIX.lon, 'latitude': FIX.lat}, {'longitude': FIX.lon + .01, 'latitude': FIX.lat}]
  assert display.PACKET.header.unpack_from(view.frame(sm))[:2] == (17, FIX.stamp)
  assert renderer.render.call_args.args[2] == pytest.approx(90.)


def test_display_shares_fallback_age_projection_and_receiver_priority(inputs):
  sm, renderer = inputs
  view = display.DisplayRoute(renderer)
  key = 'navVehiclePosition'
  sm[key] = log.Event.new_message().init(key)
  sm[key].status, sm[key].latitude, sm[key].longitude, sm[key].speed = 'ready', FIX.lat + .00005, FIX.lon, 8.
  sm.recv_time[key] = FIX.now
  sm.logMonoTime[key] = FIX.stamp
  sm.valid[key] = True
  gps = sm['gpsLocation']
  gps.horizontalAccuracy = 31.
  assert display.unpack_frame(view.frame(sm)).stamp == pytest.approx(FIX.stamp * 1e-9)
  assert renderer.render.call_args.args[1] == pytest.approx(FIX.lat + .00005 + 4. / display.TRACKING.meters_per_degree, abs=1e-8)
  sm.valid[key] = False
  assert view.frame(sm) == display.PACKET.blank
  sm.valid[key] = True
  gps.horizontalAccuracy = 5.
  assert view.frame(sm) != display.PACKET.blank
  assert view.tracker is not None and view.tracker.progress == 0.
  gps.hasFix = False
  sm.logMonoTime[key] -= 1_500_000_000
  assert view.frame(sm) == display.PACKET.blank


def test_invalid_inputs_clear_the_display(inputs):
  sm, renderer = inputs
  view = display.DisplayRoute(renderer)
  assert view.frame(sm) != display.PACKET.blank
  sm['gpsLocation'].longitude += .01
  assert view.frame(sm) == display.PACKET.blank
  sm['gpsLocation'].longitude = FIX.lon
  sm.logMonoTime['gpsLocation'] -= 2_000_000_000
  assert view.frame(sm) == display.PACKET.blank
  sm.logMonoTime['gpsLocation'] = FIX.stamp
  sm['gpsLocation'].hasFix = False
  assert view.frame(sm) == display.PACKET.blank
  sm['gpsLocation'].hasFix = True
  sm['naviTbtRoute'].points = b'invalid'
  assert view.frame(sm) == display.PACKET.blank
  renderer.render.assert_called_once()


def test_speed_and_maneuver_zoom_bounds():
  zoom = display.ZOOM
  assert display._target_scale(0., np.inf) == zoom.urban
  assert display._target_scale(-1., -1.) == zoom.urban
  assert display._target_scale(np.nan, np.nan) == zoom.urban
  assert display._target_scale(45., 400.) == zoom.highway
  assert display._target_scale(30., 0.) == zoom.close
  assert zoom.close < display._target_scale(30., 120.) < zoom.highway


def test_auto_zoom_eases_in_and_resets_after_gps_loss(inputs, monkeypatch):
  sm, renderer = inputs
  sm['gpsLocation'].speed = 30.
  view = display.DisplayRoute(renderer)
  view.frame(sm)
  assert renderer.render.call_args.args[-1] == display.ZOOM.highway
  sm['navInstruction'].maneuverType = 'turn'
  sm['navInstruction'].maneuverDistance = 42.
  monkeypatch.setattr(time, 'monotonic_ns', lambda: 100_250_000_000)
  view.frame(sm)
  assert display.ZOOM.close < renderer.render.call_args.args[-1] < display.ZOOM.highway
  monkeypatch.setattr(time, 'monotonic_ns', lambda: 103_000_000_000)
  sm.recv_time['navInstruction'] = 103.
  sm.recv_time['gpsLocation'] = 103.
  sm.logMonoTime['gpsLocation'] = 103_000_000_000
  view.frame(sm)
  assert renderer.render.call_args.args[-1] == display.ZOOM.close


def test_phone_zoom_requires_matching_fresh_guidance(inputs):
  sm, _ = inputs
  sm['navInstruction'].external = True
  nav, route = sm['naviTbt'], sm['naviTbtRoute']
  nav.connected = nav.active = nav.guidanceValid = True
  nav.sessionId, nav.routeEpoch = route.sessionId, route.routeEpoch
  nav.guidanceSeq, nav.guidanceMonoTime, nav.guidanceAge = 1, FIX.stamp, 0.
  nav.turnType, nav.distance, nav.destinationDistance = 14, 25, 500
  now = int(FIX.now * 1e9)
  assert display._turn_distance(sm, now) == 25
  assert display._turn_distance(sm, now + 2_000_000_000) == np.inf
  nav.routeEpoch = 2
  assert display._turn_distance(sm, now) == np.inf


def test_invalid_map_sends_no_stale_labels(inputs):
  sm, renderer = inputs
  view = display.DisplayRoute(renderer)
  frame = display.unpack_frame(view.frame(sm))
  assert frame.labels == FIX.labels
  renderer.render.return_value = np.zeros(FRAME.shape, np.uint8), False, FIX.labels
  assert view.frame(sm) == display.PACKET.blank
  assert display.unpack_frame(display.PACKET.blank).labels == MapLabels()


def test_private_socket_cannot_supply_model_input(inputs, tmp_path, monkeypatch):
  sm, renderer = inputs
  path = tmp_path / 'korea.mbtiles'
  monkeypatch.setattr(offline_download, 'map_path', lambda: path)
  model_client = Mock()
  model_client.recv.return_value = None
  model = NavigationInput(model_client)

  def render(peer):
    with peer:
      display.serve(peer, sm, renderer)

  monkeypatch.setattr(display, '_run_renderer', render)
  with closing(display.DisplayMapClient()) as client:
    assert client.poll() is None and client.worker is None
    path.touch()
    client.next_request = 0
    deadline = time.perf_counter() + 2.
    while (frame := client.poll()) is None:
      assert time.perf_counter() < deadline
      time.sleep(.001)
    assert frame == display.DisplayFrame(2**64 - 1, 99.5, bytes([42]) * FRAME.pixels, FIX.labels)
    assert client.poll() is None
    sm.update.assert_called_once_with(0)
    model.poll_map(int(FIX.now * 1e9))
    assert model.image is None and model.route_id == 0
  worker = client.worker
  assert worker is not None
  worker.join(timeout=2)
  assert not worker.is_alive()


def test_incomplete_response_and_renderer_exit(inputs):
  with closing(display.DisplayMapClient()) as client:
    client.next_request = FIX.now
    client.sock, peer = socket.socketpair()
    client.sock.setblocking(False)
    with peer:
      assert client.poll() is None
      assert peer.recv(1) == b'.'
      peer.sendall(b'partial')
      assert select.select([client.sock], [], [], 2)[0]
      assert client.poll() is None
    assert select.select([client.sock], [], [], 2)[0]
    assert client.poll() == display.DisplayFrame(0, 0., b'')
    assert client.sock is None and not client.buffer
    assert client.poll() is None

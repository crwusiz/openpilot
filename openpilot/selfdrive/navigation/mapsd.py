#!/usr/bin/env python3
import sqlite3
import time
from dataclasses import dataclass

import numpy as np

from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.helpers import GPS, MapPosition, map_position
from openpilot.selfdrive.navigation.offline_download import map_path
from openpilot.selfdrive.navigation.offline_map import ShortbreadTiles, model_roads, valid_metadata
from openpilot.selfdrive.navigation.pmtiles import PMTiles, TileFetchError
from openpilot.selfdrive.navigation.renderer import MapRenderer
from openpilot.selfdrive.navigation.route import TRACKING, RouteTracker, local_meters
from openpilot.selfdrive.navigation.tbt import tbt_route_id


@dataclass(frozen=True, slots=True)
class MapsdConfig:
  retry_s: int = 10
  max_retry_s: int = 60
  installation_check_s: float = 2.
  max_route_points: int = 65536
  max_off_route_m: float = 25.
  prefetch_m: float = 2000.
  sample_step_m: float = 100.
  route_radius_m: float = 500.
  reset_after_s: float = 2.
  instruction_age_s: float = 2.
  frequency_hz: float = 20.
  buffer_count: int = 4


MAPSD = MapsdConfig()


@dataclass(frozen=True, slots=True)
class StatusConfig:
  sample_s: float = 1.
  heartbeat_s: float = 30.


STATUS = StatusConfig()


class MapInputStatus:
  """Explain an unavailable map even when the navigation model is not loaded."""
  def __init__(self, publish):
    self.publish = publish
    self.started = time.monotonic()
    self.first_fix_s: int | None = None
    self.next_sample = self.next_report = 0.
    self.previous = None

  def update(self, sm, mapsd: 'MapsD', rendered: bool):
    now = time.monotonic()
    # Later heartbeats survive a bounded driving-log export even when the initial wait does not.
    position = mapsd.position
    gps = position.receiver
    gps_fix = gps is not None and sm[gps].hasFix
    if self.first_fix_s is None and gps_fix:
      self.first_fix_s = round(now - self.started)
    if now < self.next_sample:
      return
    self.next_sample = now + STATUS.sample_s
    reason = mapsd.render_reason
    route, source = mapsd.tracker is not None, mapsd.tile_source
    origin = 'vehicle' if position.vehicle else 'c4' if position.source else 'none'
    vehicle = 'absent'
    if stamp := sm.logMonoTime.get(GPS.vehicle_service):
      vehicle = str(sm[GPS.vehicle_service].status) if 0 <= now - stamp * 1e-9 < GPS.max_age_s else 'stale'
    # Satellite count varies continuously. Only report it on transitions and heartbeats.
    state = gps_fix, route, rendered, source, reason, self.first_fix_s, origin, position.gps_state, vehicle
    if state != self.previous or now >= self.next_report:
      self.previous = state
      self.next_report = now + STATUS.heartbeat_s
      self.publish('mapsd.input_status', gps_fix=gps_fix, route=route, rendered=rendered, source=source,
                   reason=reason, satellites=max(0, sm[gps].satelliteCount) if gps is not None else 0,
                   first_fix_s=self.first_fix_s, position=origin, gps_state=position.gps_state, vehicle_state=vehicle)


def selected_route(sm, now: float) -> tuple[str | None, int]:
  # Older replays without an instruction stream can only supply the native route.
  if 'navInstruction' not in sm.valid:
    return 'navRoute', 0
  if sm.valid['navInstruction'] and 0 <= now - sm.recv_time['navInstruction'] < MAPSD.instruction_age_s:
    route_id = sm['navInstruction'].routeId
    if route_id and sm.valid.get('naviTbtRoute') and route_id == tbt_route_id(sm['naviTbtRoute']):
      return 'naviTbtRoute', route_id
    if route_id and sm.valid.get('navRoute') and route_id == sm['navRoute'].routeId:
      return 'navRoute', route_id
  return None, 0


def route_points(service: str, msg) -> np.ndarray | None:
  if service == 'naviTbtRoute':
    points = msg.points
    if len(points) % 8 or not 2 <= len(points) // 8 <= MAPSD.max_route_points:
      return None
    # Navdy sends network-order (latitude, longitude) pairs.
    route = np.frombuffer(points, dtype='>f4').reshape((-1, 2))[:, ::-1].astype(np.float64)
  else:
    if not 2 <= len(msg.coordinates) <= MAPSD.max_route_points:
      return None
    route = np.array([(c.longitude, c.latitude) for c in msg.coordinates], dtype=np.float64)
  # The renderer uses Web Mercator. Reject non-finite, polar and zero-length paths.
  if not np.all(np.abs(route) <= TRACKING.coordinate_limits) or not np.any(route != route[0]):
    return None
  return route


class MapsD:
  def __init__(self):
    self.position = MapPosition()
    self.render_reason = 'no_route'
    self.tile_source = 'none'
    self.next_installation_check = 0.
    self.renderer = None
    self.tracker = None
    self.route_id = 0
    self.prefetch_at = 0.
    self.last_render = 0.
    self.last_vehicle = False
    self.retry_at = 0.0
    self.tile_retry_seconds = MAPSD.retry_s

  def _open_renderer(self) -> MapRenderer:
    path = map_path()
    if path.is_file():
      # Use only road geometry. The display's colored and zoomed frames are not model inputs.
      self.tile_source = 'osm'
      archive = ShortbreadTiles(path)
      try:
        if not valid_metadata(archive.db):
          raise ValueError('Invalid Shortbread metadata')
        return MapRenderer(archive, model_roads)
      except Exception:
        archive.close()
        raise
    from openpilot.selfdrive.navigation.tiles import RemoteTiles
    self.tile_source = 'remote'
    return MapRenderer(PMTiles(RemoteTiles()))

  def _update_route(self, sm, now: float):
    service, route_id = selected_route(sm, now)
    if service is None:
      self.route_id, self.tracker = 0, None
    elif self.route_id != route_id or sm.updated[service]:
      # SubMaster retains both polylines. A source switch need not wait for a resend.
      route = route_points(service, sm[service])
      if self.route_id != route_id or self.tracker is None or route is None or not np.array_equal(self.tracker.route, route):
        self.route_id = route_id
        self.tracker = RouteTracker(route) if route is not None else None
        self.prefetch_at = 0.

  def _render(self, tracker: RouteTracker, gps, age: float):
    position = gps.longitude, gps.latitude
    if not np.isfinite(gps.speed) or not np.all(np.abs(position) <= TRACKING.coordinate_limits):
      self.render_reason = 'invalid_fix'
      return None
    previous = tracker.progress
    progress = tracker.project(*position)
    if np.linalg.norm(local_meters(position, tracker.pose(progress)[:2])) > MAPSD.max_off_route_m:
      tracker.progress = previous  # a bad fix must not advance the search window
      self.render_reason = 'off_route'
      return None

    # As in training, center and orient on the route, advancing from the GPS fix to now.
    progress = min(progress + max(gps.speed, 0.) * age, tracker.distance[-1])
    if self.renderer is None:
      self.renderer = self._open_renderer()
    if self.tile_source != 'osm' and progress >= self.prefetch_at:
      # Bound tile requests even for sparse, long-distance phone routes.
      end = min(progress + MAPSD.prefetch_m, tracker.distance[-1])
      samples = np.r_[np.arange(progress, end, MAPSD.sample_step_m), end]
      ahead = np.column_stack([np.interp(samples, tracker.distance, axis) for axis in tracker.route.T])
      self.renderer.prefetch(ahead)
      self.prefetch_at = progress + MAPSD.prefetch_m / 2
    first, last = np.searchsorted(tracker.distance, [progress - MAPSD.route_radius_m, progress + MAPSD.route_radius_m])
    image, valid = self.renderer.render(*tracker.pose(progress), tracker.route[max(0, first - 1):last + 1])
    self.render_reason = 'ready' if valid else 'no_roads'
    return image if valid else None

  def update(self, sm) -> tuple[np.ndarray, int]:
    """The map frame for the latest messages: black with a zero timestamp without a usable map, never stale."""
    now = time.monotonic()
    self._update_route(sm, now)
    self.position = map_position(sm, now)
    source = self.position.source
    self.render_reason = self.position.gps_state if source is None else 'no_route' if self.tracker is None else 'retry'
    try:
      if self.tile_source == 'remote' and now >= self.next_installation_check:
        # The dashboard can atomically install a local map while the remote reader is backing off.
        self.next_installation_check = now + MAPSD.installation_check_s
        if map_path().is_file():
          self.close()
          self.tile_source = 'none'
          self.retry_at = 0.
          self.tile_retry_seconds = MAPSD.retry_s
      if self.tracker is not None and source is not None and now >= self.retry_at:
        if now - self.last_render > MAPSD.reset_after_s or self.last_vehicle != self.position.vehicle:
          # A newly restored GNSS fix must not inherit progress from the vehicle position.
          self.tracker.progress = -np.inf
          self.prefetch_at = 0.
        self.last_vehicle = self.position.vehicle
        try:
          fix_time = sm.logMonoTime[source] * 1e-9 if self.position.vehicle else sm.recv_time[source]
          image = self._render(self.tracker, sm[source], now - fix_time)
        except (sqlite3.Error, OSError, ValueError) as exc:
          if self.tile_source != 'osm':
            raise
          raise TileFetchError('osm', 'invalid_response') from exc
        if image is not None:
          self.last_render = now
          self.tile_retry_seconds = MAPSD.retry_s
          return image, sm.logMonoTime[source]
    except TileFetchError as error:
      from openpilot.common.swaglog import cloudlog
      self.render_reason = 'tile_error'
      self.close()
      # A request can consume the whole initial delay. Measure the pause
      # from its completion and never publish the last successful image.
      delay = self.tile_retry_seconds
      self.retry_at = time.monotonic() + delay
      self.tile_retry_seconds = min(delay * 2, MAPSD.max_retry_s)
      cloudlog.event('mapsd.tiles_unavailable', error=True, stage=error.stage, reason=error.reason,
                     http_status=error.status, retry_seconds=delay)
    except Exception:  # a failed fetch, or a corrupt cached tile
      from openpilot.common.swaglog import cloudlog
      self.render_reason = 'render_error'
      cloudlog.exception('mapsd.render_failed')
      self.close()  # a changed archive needs a fresh reader
      self.retry_at = time.monotonic() + MAPSD.retry_s
    return np.zeros(FRAME.shape, dtype=np.uint8), 0

  def close(self):
    if self.renderer is not None:
      self.renderer.archive.close()
    self.renderer = None
    self.prefetch_at = 0.


def main():
  import openpilot.cereal.messaging as messaging
  from msgq.visionipc import VisionIpcServer
  from openpilot.cereal.visionipc import VisionStreamType
  from openpilot.common.realtime import Ratekeeper
  from openpilot.common.swaglog import cloudlog

  rk = Ratekeeper(MAPSD.frequency_hz)
  sm = messaging.SubMaster(['gpsLocation', 'gpsLocationExternal', GPS.vehicle_service, 'navRoute', 'naviTbtRoute', 'navInstruction'])
  server = VisionIpcServer('mapsd')
  server.create_buffers_with_sizes(VisionStreamType.VISION_STREAM_MAP, MAPSD.buffer_count, FRAME.size, FRAME.size,
                                   FRAME.pixels, FRAME.size, FRAME.pixels)
  server.start_listener()
  mapsd = MapsD()
  status = MapInputStatus(cloudlog.event)
  try:
    while True:
      sm.update(0)
      # Map frames carry their route ID in SOF. Age EOF from before potentially blocking tile requests.
      start_ns = time.monotonic_ns()
      image, timestamp = mapsd.update(sm)
      frame_id = FRAME.frame_id(rk.frame, mapsd.position.vehicle)
      server.send(VisionStreamType.VISION_STREAM_MAP, image.tobytes(), frame_id, mapsd.route_id if timestamp else 0, start_ns)
      status.update(sm, mapsd, bool(timestamp))
      rk.keep_time()
  finally:
    mapsd.close()


if __name__ == '__main__':
  main()

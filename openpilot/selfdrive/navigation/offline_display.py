"""The navigation panel's private, on-demand map renderer. Only the panel has the other end of this socket."""
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import NamedTuple

import numpy as np

from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.helpers import GPS, map_position
from openpilot.selfdrive.navigation.mapsd import MAPSD, route_points, selected_route
from openpilot.selfdrive.navigation.offline_map import MapLabels
from openpilot.selfdrive.navigation.route import TRACKING, RouteTracker, local_meters
from openpilot.selfdrive.navigation.tbt import guidance_age, tbt_route_id


@dataclass(frozen=True, slots=True)
class DisplayConfig:
  interval_s: float = 0.25
  retry_s: float = 5.
  idle_s: float = 15.
  max_age_s: float = 2.
  nice: int = 10


DISPLAY = DisplayConfig()


@dataclass(frozen=True, slots=True)
class ZoomConfig:
  close: float = 0.9
  urban: float = 1.2
  highway: float = 3.
  full_speed: float = 28.
  turn_pixels: float = 70.
  smoothing_s: float = 0.45
  deadband: float = 0.04


ZOOM = ZoomConfig()


# One fixed-length message ties labels to the exact same route ID, GPS timestamp and pixels.
@dataclass(frozen=True, slots=True)
class PacketConfig:
  header: struct.Struct = field(default_factory=lambda: struct.Struct('!QQBB96s32s96s32s'))
  blank: bytes = field(init=False, repr=False)

  def __post_init__(self):
    object.__setattr__(self, "blank", bytes(self.size))

  @property
  def size(self) -> int:
    return self.header.size + FRAME.pixels


PACKET = PacketConfig()


class DisplayFrame(NamedTuple):
  route_id: int
  stamp: float
  image: bytes
  labels: MapLabels = MapLabels()


def unpack_frame(data: bytes | bytearray) -> DisplayFrame:
  route_id, stamp, x, y, *titles = PACKET.header.unpack_from(data)
  road, ref, junction, exit_ref = (s.rstrip(b'\0').decode('utf-8', errors='ignore') for s in titles)
  return DisplayFrame(route_id, stamp * 1e-9, bytes(data[PACKET.header.size:]), MapLabels(road, ref, junction, exit_ref, x, y))


def _turn_distance(sm, now: int) -> float:
  instruction = sm['navInstruction']
  # The phone also supplies display-only maneuvers without an equivalent model command.
  if instruction.external and sm.valid.get('naviTbt'):
    nav = sm['naviTbt']
    if (tbt_route_id(nav) == instruction.routeId and guidance_age(nav, sm.logMonoTime['naviTbt'], now) < DISPLAY.max_age_s
        and nav.turnType > 0 and 0 <= nav.distance and (nav.destinationDistance < 0 or nav.distance <= nav.destinationDistance)):
      return nav.distance
  return instruction.maneuverDistance if instruction.maneuverType else math.inf


def _target_scale(speed: float, turn_distance: float) -> float:
  fraction = min(1., max(0., speed) / ZOOM.full_speed) if math.isfinite(speed) else 0.
  scale = ZOOM.urban + (ZOOM.highway - ZOOM.urban) * fraction
  if math.isfinite(turn_distance) and turn_distance >= 0:
    scale = min(scale, max(ZOOM.close, turn_distance / ZOOM.turn_pixels))
  return scale


class DisplayRoute:
  def __init__(self, renderer):
    self.renderer = renderer
    self.tracker: RouteTracker | None = None
    self.route_id = 0
    self.last_fix = 0.
    self.last_vehicle = False
    self.scale = ZOOM.urban

  def frame(self, sm) -> bytes:
    start = time.monotonic_ns()
    now = start * 1e-9
    service, route_id = selected_route(sm, now)
    if not service or not route_id:
      self.route_id, self.tracker = 0, None
      return PACKET.blank
    if route_id != self.route_id or sm.updated[service]:
      points = route_points(service, sm[service])
      if points is None:
        self.tracker = None
      elif self.tracker is None or route_id != self.route_id or not np.array_equal(points, self.tracker.route):
        self.tracker = RouteTracker(points)
        self.last_fix = 0.
      self.route_id = route_id

    selected = map_position(sm, now)
    source = selected.source
    tracker = self.tracker
    if tracker is None or source is None or not 0 <= start - sm.logMonoTime[source] < DISPLAY.max_age_s * 1e9:
      return PACKET.blank
    fix = sm[source]
    position = fix.longitude, fix.latitude
    if not np.all(np.abs(position) <= TRACKING.coordinate_limits):
      return PACKET.blank
    if now - self.last_fix >= DISPLAY.max_age_s or self.last_vehicle != selected.vehicle:
      tracker.progress = -np.inf
    self.last_vehicle = selected.vehicle
    previous = tracker.progress
    progress = tracker.project(*position)
    pose = tracker.pose(progress)
    if np.linalg.norm(local_meters(position, pose[:2])) > MAPSD.max_off_route_m:
      tracker.progress = previous
      return PACKET.blank
    if selected.vehicle:
      # Use the same bounded, along-route advance as mapsd between 1 Hz samples.
      progress = min(progress + fix.speed * (start - sm.logMonoTime[source]) * 1e-9, tracker.distance[-1])
      pose = tracker.pose(progress)
    target = _target_scale(fix.speed, _turn_distance(sm, start))
    if not self.last_fix or now - self.last_fix >= DISPLAY.max_age_s:
      self.scale = target
    elif abs(target - self.scale) > ZOOM.deadband:
      self.scale += (target - self.scale) * (1 - math.exp(-(now - self.last_fix) / ZOOM.smoothing_s))
    self.last_fix = now
    radius = FRAME.size * self.scale
    first, last = np.searchsorted(tracker.distance, [progress - radius, progress + radius])
    image, valid, labels = self.renderer.render(*pose, tracker.route[max(0, first - 1):last + 1], self.scale)
    if not valid:
      return PACKET.blank
    header = PACKET.header.pack(route_id, sm.logMonoTime[source], labels.x, labels.y, labels.road.encode(), labels.ref.encode(),
                                labels.junction.encode(), labels.exit_ref.encode())
    return header + image.tobytes()


def _run_renderer(peer: socket.socket):
  # Launch and reap off the render thread. Only this private fd crosses the UI/renderer boundary.
  with peer:
    try:
      subprocess.run([sys.executable, '-m', 'openpilot.selfdrive.navigation.offline_display', str(peer.fileno())],
                     pass_fds=(peer.fileno(),), env={**os.environ, 'OPENBLAS_NUM_THREADS': '1'}, check=False)
    except (OSError, ValueError):
      return  # unsupported platform or unavailable renderer, the panel keeps showing TBT


class DisplayMapClient:
  """Request at most one frame at a time. Never wait for SQLite, GPS, a slow renderer or a child exit in the UI."""
  def __init__(self):
    self.worker: threading.Thread | None = None
    self.sock: socket.socket | None = None
    self.next_request = 0.
    self.pending = False
    self.buffer = bytearray()

  def _start(self, now: float):
    from openpilot.selfdrive.navigation.offline_download import map_path

    if self.worker is not None and self.worker.is_alive():
      return
    if not map_path().is_file():
      self.next_request = now + DISPLAY.retry_s
      return
    self.sock, peer = socket.socketpair()
    self.sock.setblocking(False)
    # A private UI child, outside the list of processes required for engagement.
    self.worker = threading.Thread(target=_run_renderer, args=(peer,), daemon=True)
    self.worker.start()

  def poll(self) -> DisplayFrame | None:
    now = time.monotonic()
    try:
      if self.sock is not None and now >= self.next_request + DISPLAY.idle_s - DISPLAY.interval_s:
        self.close()  # returning after the panel was hidden long enough for its worker to exit
      if self.sock is None:
        if now < self.next_request:
          return None
        self._start(now)
        if self.sock is None:
          return None
      if not self.pending:
        if now < self.next_request:
          return None
        self.sock.send(b'.')
        self.pending = True
        self.next_request = now + DISPLAY.interval_s
      chunk = self.sock.recv(PACKET.size - len(self.buffer))
      if not chunk:
        raise EOFError
      self.buffer.extend(chunk)
      if len(self.buffer) < PACKET.size:
        return None
      frame = unpack_frame(self.buffer)
      self.buffer.clear()
      self.pending = False
      return frame
    except BlockingIOError:
      if now < self.next_request + DISPLAY.retry_s:
        return None
    except (OSError, EOFError, RuntimeError):
      pass
    self.close()
    self.next_request = now + DISPLAY.retry_s
    return DisplayFrame(0, 0., b'')

  def close(self):
    if self.sock is not None:
      self.sock.close()
      self.sock = None
    self.buffer.clear()
    self.pending = False
    self.next_request = 0.


def serve(peer: socket.socket, sm, renderer):
  peer.settimeout(DISPLAY.idle_s)
  display = DisplayRoute(renderer)
  try:
    while peer.recv(1):
      sm.update(0)
      peer.sendall(display.frame(sm))
  except (TimeoutError, ConnectionError):
    pass  # panel hidden or UI closed


def main():
  from contextlib import closing
  from openpilot.cereal import messaging
  from openpilot.common.realtime import drop_realtime
  from openpilot.selfdrive.navigation.offline_download import map_path
  from openpilot.selfdrive.navigation.offline_map import OfflineMap

  drop_realtime()
  if hasattr(os, 'nice'):
    os.nice(DISPLAY.nice)
  sm = messaging.SubMaster(['gpsLocation', 'gpsLocationExternal', GPS.vehicle_service, 'navRoute', 'naviTbtRoute', 'navInstruction', 'naviTbt'])
  with socket.socket(fileno=int(sys.argv[1])) as peer, closing(OfflineMap(map_path())) as renderer:
    serve(peer, sm, renderer)


if __name__ == '__main__':
  main()

#!/usr/bin/env python3
from dataclasses import dataclass
import os

import numpy as np
import requests

import openpilot.cereal.messaging as messaging
from openpilot.common.api import API_HOST, Api
from openpilot.common.params import Params
from openpilot.common.realtime import Ratekeeper
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.navigation.helpers import latest_gps_source
from openpilot.selfdrive.navigation.route import TRACKING, RouteTracker, along_path, local_meters

import time
from openpilot.selfdrive.navigation.tbt import TBT, guidance_age, tbt_maneuver, tbt_route_id


@dataclass(frozen=True, slots=True)
class NavdConfig:
  reroute_distance_m: int = 25
  transition_threshold_m: int = 10
  reroute_counter_min: int = 3
  route_resend_period: int = 10  # updates before a restarted mapsd receives the route
  recompute_hold: int = 10  # updates between route requests
  request_timeout_s: int = 10
  frequency_hz: float = 1.
  max_route_points: int = 10000
  max_maneuvers: int = 64
  max_maneuver_chars: int = 32


NAVD = NavdConfig()


def set_banner(instruction, banners, distance_to_maneuver):
  """Fill the banner fields from the banner to show now: the last one still ahead of the ego, else the first."""
  if not banners:
    return
  banner = next((b for b in reversed(banners) if distance_to_maneuver < b['distanceAlongGeometry']), banners[0])
  instruction.showFull = distance_to_maneuver < banner['distanceAlongGeometry']
  primary = banner['primary']
  instruction.maneuverPrimaryText = primary.get('text') or ''
  instruction.maneuverType = primary.get('type') or ''
  instruction.maneuverModifier = primary.get('modifier') or ''
  if banner.get('secondary') is not None:
    instruction.maneuverSecondaryText = banner['secondary']['text']


class RouteEngine:
  def __init__(self, sm, pm, params=None):
    self.sm = sm
    self.pm = pm
    self.params = params if params is not None else Params()

    self.last_position = None  # (longitude, latitude)
    self.last_bearing = None

    self.nav_destination = None
    self.step_idx = None
    self.route = None
    self.route_geometry = None  # an (n, 2) array of (longitude, latitude) per step
    self.route_id = 0
    self.route_tracker = None
    self.maneuver_distances = None
    self.external = False

    self.recompute_hold = 0
    self.reroute_counter = 0

    self.mapbox_token = os.environ.get("MAPBOX_TOKEN")
    self.api = Api(self.params.get("DongleId")) if self.mapbox_token is None else None
    self.mapbox_host = "https://api.mapbox.com" if self.mapbox_token is not None else API_HOST.rstrip('/') + '/v1/nav'

  def update(self):
    self.sm.update(0)

    if 'naviTbt' in self.sm.valid:
      nav = self.sm['naviTbt']
      if nav.connected and nav.active:
        if not self.external:
          self.clear_route()
          self.send_route()
          self.recompute_hold = 0
          self.external = True
        # An active phone owns the route even if this particular instruction is unusable.
        self.send_tbt(nav)
        return
      self.external = False

    source = latest_gps_source(self.sm)
    if source is not None:
      gps = self.sm[source]
      self.last_position, self.last_bearing = (gps.longitude, gps.latitude), gps.bearingDeg
    route = self.route
    try:
      self.recompute_route(gps_ok=source is not None)
      if source is None or latest_gps_source(self.sm) is None:
        self.pm.send('navInstruction', messaging.new_message('navInstruction'))
      else:
        self.send_instruction()
    except Exception:
      cloudlog.exception("navd.failed_to_compute")
    # mapsd dedupes repeats, so a periodic resend is how a restarted mapsd gets the route
    if self.route is not route or self.sm.frame % NAVD.route_resend_period == 0:
      self.send_route()

  def send_tbt(self, nav):
    msg = messaging.new_message('navInstruction')
    instruction = msg.navInstruction
    instruction.external = True
    age = guidance_age(nav, self.sm.logMonoTime['naviTbt'], time.monotonic_ns())
    if self.sm.valid['naviTbt'] and age < TBT.max_age_s and nav.naviType in (0, 1):
      msg.valid = True
      instruction.routeId = tbt_route_id(nav)
      instruction.distanceRemaining = nav.destinationDistance
      instruction.timeRemaining = nav.remainingSeconds
      # Unknown, ambiguous or unprotected turns can still display the map and ETA.
      if (step := tbt_maneuver(nav)) is not None:
        instruction.maneuverType = step.type
        instruction.maneuverModifier = step.modifier
        instruction.maneuverDistance = step.distance
        instruction.allManeuvers = [{'type': step.type, 'modifier': step.modifier, 'distance': step.distance}]
    self.pm.send('navInstruction', msg)

  def recompute_route(self, gps_ok: bool):
    if self.last_position is None:
      return

    destination = self.params.get("NavDestination")
    if destination is None:
      self.clear_route()
      self.recompute_hold = 0
      return
    new_destination = (destination['longitude'], destination['latitude'])
    if self.nav_destination is not None and new_destination != self.nav_destination:
      self.clear_route()
      self.recompute_hold = 0
      self.pm.send('navInstruction', messaging.new_message('navInstruction'))

    # Don't recompute when GPS drifts in tunnels
    if not gps_ok:
      return

    self.recompute_hold -= 1
    if (self.should_recompute() or new_destination != self.nav_destination) and self.recompute_hold <= 0:
      self.recompute_hold = NAVD.recompute_hold
      self.calculate_route(new_destination)
      self.reroute_counter = 0

  def calculate_route(self, destination):
    assert self.last_position is not None
    cloudlog.warning(f"Calculating route {self.last_position} -> {destination}")
    self.nav_destination = destination

    lang = self.params.get('LanguageSetting')
    if lang is not None:
      lang = lang.replace('main_', '')

    token = self.mapbox_token
    if self.api is not None:
      token = self.api.get_token()

    params = {
      'access_token': token,
      'geometries': 'geojson',
      'overview': 'full',
      'steps': 'true',
      'banner_instructions': 'true',
      'alternatives': 'false',
      'language': lang,
    }
    if self.last_bearing is not None:
      params['bearings'] = f"{(self.last_bearing + 360) % 360:.0f},90;"

    coords_str = ';'.join(f'{lon},{lat}' for lon, lat in (self.last_position, destination))
    url = self.mapbox_host + '/directions/v5/mapbox/driving-traffic/' + coords_str
    try:
      resp = requests.get(url, params=params, timeout=NAVD.request_timeout_s)
      if resp.status_code != 200:
        cloudlog.event("API request failed", status_code=resp.status_code, text=resp.text, error=True)
      resp.raise_for_status()

      r = resp.json()
      if len(r['routes']):
        steps = r['routes'][0]['legs'][0]['steps']
        paths = [np.asarray(step['geometry']['coordinates'], dtype=np.float64) for step in steps]
        if (not paths or any(path.ndim != 2 or path.shape[1] != 2 or len(path) < 2 for path in paths)
            or sum(map(len, paths)) > NAVD.max_route_points or not np.all(np.abs(coords := np.concatenate(paths)) <= TRACKING.coordinate_limits)):
          self.clear_route()
          return
        self.route, self.route_geometry = steps, paths
        self.route_tracker = RouteTracker(coords)
        # A step begins with its maneuver, whereas its banner describes the next one.
        self.maneuver_distances = self.route_tracker.distance[np.cumsum([0] + [len(path) for path in self.route_geometry[:-1]])]
        self.route_id = time.monotonic_ns()
        self.step_idx = 0
      else:
        cloudlog.warning("Got empty route response")
        self.clear_route()

    except (requests.exceptions.RequestException, ValueError, TypeError, KeyError, IndexError):
      cloudlog.exception("failed to get route")
      self.clear_route()

  def send_instruction(self):
    msg = messaging.new_message('navInstruction', valid=True)

    if self.step_idx is None:
      msg.valid = False
      self.pm.send('navInstruction', msg)
      return

    assert self.route is not None and self.route_geometry is not None and self.last_position is not None
    assert self.route_tracker is not None and self.maneuver_distances is not None
    step = self.route[self.step_idx]
    along_geometry, _ = along_path(self.route_geometry[self.step_idx], self.last_position)
    distance_to_maneuver_along_geometry = step['distance'] - along_geometry

    # Banner instructions are for the following maneuver step, don't use empty last step
    banner_step = step
    if not len(banner_step['bannerInstructions']) and self.step_idx == len(self.route) - 1:
      banner_step = self.route[max(self.step_idx - 1, 0)]

    # Current instruction
    msg.navInstruction.maneuverDistance = distance_to_maneuver_along_geometry
    set_banner(msg.navInstruction, banner_step['bannerInstructions'], distance_to_maneuver_along_geometry)

    previous = self.route_tracker.progress
    progress = self.route_tracker.project(*self.last_position)
    if np.linalg.norm(local_meters(self.last_position, self.route_tracker.pose(progress)[:2])) <= NAVD.reroute_distance_m:
      msg.navInstruction.routeId = self.route_id
      # Bound the serialized instruction for long routes and retain only upcoming maneuvers.
      start = int(np.searchsorted(self.maneuver_distances, progress))
      stop = start + NAVD.max_maneuvers
      msg.navInstruction.allManeuvers = [
        {'distance': float(distance - progress), 'type': s['maneuver']['type'][:NAVD.max_maneuver_chars],
         'modifier': s['maneuver'].get('modifier', '')[:NAVD.max_maneuver_chars]}
        for s, distance in zip(self.route[start:stop], self.maneuver_distances[start:stop], strict=True) if 'maneuver' in s]
    else:
      self.route_tracker.progress = previous
      msg.valid = False

    # Total remaining distance and time: the rest of this step, then every step after it
    remaining = 1.0 - along_geometry / max(step['distance'], 1)
    future = self.route[self.step_idx + 1:]
    msg.navInstruction.distanceRemaining = step['distance'] * remaining + sum(s['distance'] for s in future)
    msg.navInstruction.timeRemaining = step['duration'] * remaining + sum(s['duration'] for s in future)

    self.pm.send('navInstruction', msg)

    # Transition to next route segment
    if distance_to_maneuver_along_geometry < -NAVD.transition_threshold_m:
      if self.step_idx + 1 < len(self.route):
        self.step_idx += 1
        self.recompute_hold = 0
      else:
        cloudlog.warning("Destination reached")

        # Clear route if driving away from destination
        if np.linalg.norm(local_meters(self.last_position, self.nav_destination)) > NAVD.reroute_distance_m:
          self.params.remove("NavDestination")
          self.clear_route()

  def send_route(self):
    coords = np.concatenate(self.route_geometry) if self.route_geometry is not None else np.empty((0, 2))
    msg = messaging.new_message('navRoute', valid=True)
    msg.navRoute.routeId = self.route_id
    msg.navRoute.coordinates = [{'longitude': lon, 'latitude': lat} for lon, lat in coords.tolist()]
    self.pm.send('navRoute', msg)

  def clear_route(self):
    self.route = None
    self.route_geometry = None
    self.route_tracker = None
    self.maneuver_distances = None
    self.route_id = 0
    self.step_idx = None
    self.nav_destination = None

  def should_recompute(self):
    if self.step_idx is None:
      return True

    assert self.route is not None and self.route_geometry is not None and self.last_position is not None
    # Don't recompute in last segment, assume destination is reached
    if self.step_idx == len(self.route) - 1:
      return False

    # TODO: Check for going wrong way in segment
    if along_path(self.route_geometry[self.step_idx], self.last_position)[1] > NAVD.reroute_distance_m:
      self.reroute_counter += 1
    else:
      self.reroute_counter = 0
    return self.reroute_counter > NAVD.reroute_counter_min


def main():
  pm = messaging.PubMaster(['navInstruction', 'navRoute'])
  sm = messaging.SubMaster(['gpsLocation', 'gpsLocationExternal', 'naviTbt'])

  rk = Ratekeeper(NAVD.frequency_hz)
  route_engine = RouteEngine(sm, pm)
  while True:
    route_engine.update()
    rk.keep_time()


if __name__ == "__main__":
  main()

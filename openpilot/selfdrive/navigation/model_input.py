"""Fresh navigation inputs for N16. A missing input is zero-filled by ModelState on every frame."""
from dataclasses import dataclass
import math

import numpy as np

from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.helpers import VALHALLA, navigation_input
from openpilot.selfdrive.navigation.tbt import TBT, guidance_age, tbt_maneuver, tbt_route_id


@dataclass(frozen=True, slots=True)
class N16InputConfig:
  retry_ns: int = 1_000_000_000
  instruction_age_ns: int = 2_000_000_000
  map_age_ns: int = 500_000_000


N16_INPUT = N16InputConfig()


@dataclass(frozen=True, slots=True)
class Guidance:
  route_id: int
  command: int
  distance: float
  tail: int  # remaining route length after this maneuver, or -1 when unavailable
  fix: int   # original Navdy receipt time, zero for comma connect


def fresh(sm, service, now, timeout):
  stamp = sm.logMonoTime[service]
  return sm.valid[service] and stamp > 0 and 0 <= now - stamp < timeout


class NavigationInput:
  def __init__(self, client=None):
    if client is None:
      from msgq.visionipc import VisionIpcClient
      from openpilot.cereal.visionipc import VisionStreamType
      client = VisionIpcClient('mapsd', VisionStreamType.VISION_STREAM_MAP, True)
    self.client = client
    self.last_vehicle_time = 0
    self.reset()

  def reset(self):
    self.retry_at = 0
    self.image = None
    self.route_id = 0
    self.image_time = 0
    self.vehicle_map = False

  def poll_map(self, now):
    if not self.client.is_connected():
      self.image = None
      if now < self.retry_at:
        return
      self.retry_at = now + N16_INPUT.retry_ns
      if not self.client.connect(False):
        return
    frame = self.client.recv(0)
    if frame is not None:
      self.image = None
      self.route_id = self.client.timestamp_sof
      self.image_time = self.client.timestamp_eof
      self.vehicle_map = bool(self.client.frame_id & FRAME.vehicle_mask)
      # A delayed receiver frame from before the handover cannot re-arm ATC,
      # even if the user toggled navigation or the route still matches.
      if self.vehicle_map:
        self.last_vehicle_time = now
      elif self.image_time <= self.last_vehicle_time:
        return
      if self.route_id and (frame.width, frame.height) == FRAME.shape and len(frame.data) >= FRAME.pixels:
        self.image = np.frombuffer(frame.data, dtype=np.uint8, count=FRAME.pixels).reshape(FRAME.shape).copy()

  def update(self, sm, speed: float, now: int) -> tuple[dict[str, np.ndarray], Guidance | None]:
    try:
      self.poll_map(now)
    except (OSError, RuntimeError, ValueError):
      self.image = None
      self.retry_at = now + N16_INPUT.retry_ns

    instruction, nav = sm['navInstruction'], sm['naviTbt']
    route_id = instruction.routeId
    if not route_id or not fresh(sm, 'navInstruction', now, N16_INPUT.instruction_age_ns) or not math.isfinite(speed):
      return {}, None

    tail, fix = -1, 0
    if nav.connected and nav.active:
      # Use the original fix, including when a 2 Hz status republishes it between navd updates.
      age = guidance_age(nav, sm.logMonoTime['naviTbt'], now)
      step = tbt_maneuver(nav)
      if (not sm.valid['naviTbt'] or not instruction.external or tbt_route_id(nav) != route_id
          or age >= TBT.max_age_s or step is None or step.distance <= max(0., speed) * age):
        return {}, None
      maneuvers = [step]
      tail = nav.destinationDistance - nav.distance if nav.destinationDistance >= nav.distance else -1
      fix = nav.guidanceMonoTime
    else:
      if instruction.external:
        return {}, None
      age = (now - sm.logMonoTime['navInstruction']) * 1e-9
      maneuvers = instruction.allManeuvers

    vector = navigation_input(maneuvers, max(0., speed) * age)
    command = int(vector[:-1].argmax())
    inputs = {'navigation': vector}
    if self.image is not None and self.route_id == route_id and 0 <= now - self.image_time < N16_INPUT.map_age_ns:
      inputs['nav_map'] = self.image
    return inputs, Guidance(route_id, command, float(vector[-1]) * VALHALLA.distance_unit_m, tail, fix)

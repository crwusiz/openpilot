"""Side history for explicit navigation turns. Forks and exits use the lane change checks."""
import math
from collections import deque
from dataclasses import dataclass

import numpy as np

from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.controls.lib.atc_checks import CLEARANCE
from openpilot.selfdrive.controls.lib.lane_change_availability import LaneChangeAvailability
from openpilot.selfdrive.modeld.constants import ModelConstants


@dataclass(frozen=True, slots=True)
class SideConfig:
  lane_width_m: float = 2.5
  opening_m: float = 4.
  history_frames: int = round(1. / DT_MDL)
  sustain_frames: int = int(.2 / DT_MDL)
  object_frames: int = int(.3 / DT_MDL)
  bsd_frames: int = int(2. / DT_MDL)
  receding_frames: int = 1 + int(.25 / DT_MDL)
  receding_speed_mps: float = 3.
  receding_start_m: float = 6.
  receding_gain_m: float = 1.
  receding_jitter_m: float = .25


SIDE = SideConfig()


def radar_fault(radar) -> bool:
  errors = radar.radarErrors
  return errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary


def target_front_clear(radar, left: bool) -> bool:
  # carrot-wip atc_gap.target_front_clear, with this branch's LeadData.present.
  if radar_fault(radar):
    return False
  leads = (radar.leadLeft, *radar.leadsLeft) if left else (radar.leadRight, *radar.leadsRight)
  for lead in leads:
    if not lead.present:
      continue
    distance = lead.dRel
    if not math.isfinite(distance):
      return False
    if distance < 0.:
      continue
    if not math.isfinite(lead.vRel) or min(distance, distance + CLEARANCE.prediction_s * lead.vRel) < CLEARANCE.front_gap_m:
      return False
  return True


def _corner(lead) -> bool:
  # Only a corner radar track can establish that a previously detected car is receding.
  track = lead.radarTrackId
  return lead.present and (200 <= track < 220 or 240 <= track < 250 or 300 <= track < 412 or track >= 1000)


def _front_object(speed, lead) -> bool:
  return lead.present and .1 < lead.dRel < 160. and LaneChangeAvailability._lead_is_unsafe(speed, lead)


class TurnSide:
  def __init__(self, left: bool):
    self.left = left
    self.widths: deque[float] = deque(maxlen=SIDE.history_frames)
    self.reset()

  def reset(self) -> None:
    self._reset_geometry()
    self.bsd_hold = self.object_clear = self.receding_frames = 0
    self.track = -1
    self.start_distance = self.last_distance = 0.

  def _reset_geometry(self) -> None:
    self.widths.clear()
    self.streak = self.wide_frames = 0
    self.far_gap = 0.

  @property
  def geometry_valid(self) -> bool:
    return bool(self.widths)

  @property
  def lane_available(self) -> bool:
    return self.wide_frames > SIDE.sustain_frames

  def update_geometry(self, model) -> None:
    # Match carrot-wip lane_math on the model's fixed T_IDXS grid.
    # The far gap uses the current lane sampled at 1.0 and the edge at 2.0.
    if len(model.laneLines) != 4 or len(model.roadEdges) != 2:
      self._reset_geometry()
      return
    outer, current, edge = (0, 1, 0) if self.left else (3, 2, 1)
    outer_y, current_y, edge_y = model.laneLines[outer].y, model.laneLines[current].y, model.roadEdges[edge].y
    if any(len(y) != ModelConstants.IDX_N for y in (outer_y, current_y, edge_y)):
      self._reset_geometry()
      return
    lane = float(np.interp(1., ModelConstants.T_IDXS, current_y))
    adjacent = float(np.interp(1., ModelConstants.T_IDXS, outer_y))
    near, far = np.interp((1., 2.), ModelConstants.T_IDXS, edge_y)
    if not all(math.isfinite(y) for y in (lane, adjacent, near, far)) or lane == adjacent == near == far:
      self._reset_geometry()
      return
    self.far_gap = abs(lane - float(far))
    self.widths.append(min(abs(lane - adjacent), abs(lane - float(near))))
    # SideState uses a moving mean followed by an ExistCounter. A short
    # interruption freezes the count until one value is sustained again.
    if sum(self.widths) / len(self.widths) > SIDE.lane_width_m:
      self.streak = max(self.streak, 0) + 1
      if self.streak >= SIDE.sustain_frames:
        self.wide_frames += 1
    else:
      self.streak = min(self.streak, 0) - 1
      if self.streak <= -SIDE.sustain_frames:
        self.wide_frames = 0

  def turn_candidate(self, imminent: bool) -> bool:
    # An explicit turn already contributes two points in maneuver_classifier.
    # Missing geometry cannot stand in for a missing adjacent lane.
    return self.geometry_valid and (self.far_gap > SIDE.opening_m or (imminent and not self.lane_available))

  def _receding(self, speed: float, corners) -> bool:
    candidates = [lead for lead in corners if lead.vRel >= SIDE.receding_speed_mps and .1 < lead.dRel < 160.
                  and (lead.radarTrackId == self.track or lead.dRel <= SIDE.receding_start_m)]
    if not candidates:
      self.track, self.receding_frames = -1, 0
      return False
    lead = min(candidates, key=lambda obj: (obj.radarTrackId != self.track, obj.dRel, obj.radarTrackId))
    other = any(obj.radarTrackId != lead.radarTrackId and _front_object(speed, obj) for obj in corners)
    if other or lead.radarTrackId != self.track or lead.dRel < self.last_distance - SIDE.receding_jitter_m:
      self.track, self.start_distance, self.receding_frames = lead.radarTrackId, lead.dRel, 0
    self.last_distance = lead.dRel
    self.receding_frames += 1
    return (not other and self.receding_frames >= SIDE.receding_frames and not _front_object(speed, lead)
            and lead.dRel >= CLEARANCE.front_gap_m and lead.dRel - self.start_distance >= SIDE.receding_gain_m)

  def update_traffic(self, radar, speed: float, blindspot: bool) -> None:
    primary, leads = (radar.leadLeft, radar.leadsLeft) if self.left else (radar.leadRight, radar.leadsRight)
    corners = [obj for obj in leads if _corner(obj)]
    obstacle = _front_object(speed, primary) or any(_front_object(speed, obj) for obj in corners)
    self.object_clear = 0 if obstacle else min(SIDE.object_frames, self.object_clear + 1)
    if blindspot:
      self.bsd_hold, self.track, self.receding_frames = SIDE.bsd_frames, -1, 0
    elif self.bsd_hold:
      self.bsd_hold -= 1
      if self.bsd_hold and self._receding(speed, corners):
        self.bsd_hold = 0
        if not obstacle:
          self.object_clear = SIDE.object_frames

  def blocked_reason(self, radar, rear_blocked: bool) -> str:
    if rear_blocked or self.bsd_hold:
      return "blindspot"
    if not target_front_clear(radar, self.left):
      return "front_gap"
    if self.object_clear < SIDE.object_frames:
      return "side_object"
    return ""

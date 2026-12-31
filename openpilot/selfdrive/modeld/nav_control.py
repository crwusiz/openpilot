"""Per-frame NOO and ATC settings for a loaded N16 model."""
import numpy as np

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.auto_turn import AutoTurn
from openpilot.selfdrive.controls.lib.desire_helper import LANE_CHANGE_SPEED_MIN
from openpilot.selfdrive.navigation.model_input import Guidance, NavigationInput


class DesireHistory:
  """Mirror N16's FIFO without automatic pulses for cancellation or switch-off."""
  def __init__(self, shape, dtype):
    self.driver = np.zeros(shape, dtype)
    self.atc_frames_left = 0

  def update(self, pulse: np.ndarray, automatic: bool, clear_atc: bool) -> np.ndarray | None:
    # Replace the previous frame's queue before the model appends this frame's pulse.
    restore = None
    if clear_atc and self.atc_frames_left:
      restore = self.driver.copy()
      self.atc_frames_left = 0
    self.driver[:-1] = self.driver[1:]
    self.driver[-1] = 0 if automatic else pulse
    if automatic and pulse.any():
      self.atc_frames_left = len(self.driver)
    elif self.atc_frames_left:
      self.atc_frames_left -= 1
    return restore


class NavControl:
  def __init__(self, params, navigation: NavigationInput, atc: AutoTurn | None):
    self.params = params
    self.navigation = navigation
    self.atc = atc
    self.enabled = self.atc_enabled = False
    self.cue: Guidance | None = None
    self.map_valid = False
    self.wait_for_gps = False
    self.last_model = None

  @property
  def clear_atc(self) -> bool:
    return not self.atc_enabled or (self.atc is not None and self.atc.withdraw_desire)

  def update(self, sm, speed: float, now_ns: int):
    enabled = self.params.get_bool("NavigationEnabled") and self.params.get_bool("NavModelEnabled")
    if self.enabled and not enabled:
      self.navigation.reset()
    self.enabled = enabled
    inputs, self.cue = self.navigation.update(sm, speed, now_ns) if enabled else ({}, None)
    if self.atc is not None:
      # Do not re-arm on a gap, cached phone instruction or switch toggle. Only a
      # matching fresh map built from receiver GPS can end a vehicle-position hold.
      if self.navigation.vehicle_map:
        self.wait_for_gps = True
      elif 'nav_map' in inputs and self.cue is not None:
        self.wait_for_gps = False
      self.atc_enabled = enabled and not self.wait_for_gps and self.params.get_bool("AutoTurnControl")
      self.atc.update(sm, self.cue if 'nav_map' in inputs else None, self.last_model, now_ns, LANE_CHANGE_SPEED_MIN, enabled=self.atc_enabled)
      if not self.atc_enabled:
        self.last_model = None
      elif self.atc.suppress_guidance(self.cue):
        inputs, self.cue = {}, None
    self.map_valid = 'nav_map' in inputs
    return inputs

  def fill_meta(self, model, valid: bool):
    meta = model.meta
    meta.navModel = self.enabled
    meta.navCommand = self.cue.command if self.cue else 0
    meta.navMapValid = self.map_valid
    if self.atc_enabled and self.atc is not None:
      if valid and self.map_valid and self.cue is not None:
        meta.atcTurnSpeed = self.atc.turn_speed
      if self.atc.direction:
        meta.atcDirection = self.atc.direction
        meta.desire = self.atc.desire
        if self.atc.desire == log.Desire.laneChangeRight:
          meta.laneChangeDirection = self.atc.direction
          meta.laneChangeState = log.LaneChangeState.laneChangeStarting
      self.last_model = model if valid else None

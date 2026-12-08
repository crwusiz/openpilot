from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.realtime import DT_MDL
from openpilot.common.params import Params
from openpilot.selfdrive.controls.lib.lane_change_availability import LaneChangeAvailability

ALC_START_TIME = 3.
ROAD_EDGE_CONFIDENCE_THRESHOLD = 0.5
LANE_LINE_PROB_THRESHOLD = 0.5

LaneChangeState = log.LaneChangeState
LaneChangeDirection = log.LaneChangeDirection
TurnDirection = log.Desire

LANE_CHANGE_SPEED_MIN = 50 * CV.KPH_TO_MS
LANE_CHANGE_TIME_MAX = 10.
LANE_CHANGE_START_TIME = 0.5

def check_invalid_lane(lane_line_probs, road_edge_stds, direction_left: bool) -> bool:
  lane_idx = 1 if direction_left else 2
  edge_idx = 0 if direction_left else 1

  lane_prob = lane_line_probs[lane_idx] if len(lane_line_probs) > lane_idx else 0.0
  edge_std = road_edge_stds[edge_idx] if len(road_edge_stds) > edge_idx else 1.0

  target_lane_visible = lane_prob > LANE_LINE_PROB_THRESHOLD
  target_edge_visible = edge_std < ROAD_EDGE_CONFIDENCE_THRESHOLD

  if target_edge_visible:
    return True

  edge_prob = max(0.0, min(1.0 - edge_std, 1.0))
  if not target_lane_visible and edge_prob > 0.35:
    return True

  return False


class DesireHelper:
  def __init__(self):
    self.lane_change_state = LaneChangeState.off
    self.lane_change_direction = LaneChangeDirection.none
    self.lane_change_timer = 0.0
    self.lane_change_pulse_timer = 0.0
    self.prev_one_blinker = False
    self.prev_steering_pressed = False
    self.steering_pressed = False
    self.desire = log.Desire.none

    self.params = Params()
    self.frame = 0
    self.lane_line_check = 0
    self.lane_change_available_left = False
    self.lane_change_available_right = False
    self.lane_change_availability = {side: LaneChangeAvailability(side) for side in ('left', 'right')}

    self.auto_lane_change_enable = self.params.get_bool("AutoLaneChangeEnable")
    self.auto_lane_change_timer = 0.0

  def _update_lane_change_availability(self, carstate, model_data, radar_state):
    # Publish both sides for the cluster independently of the selected blinker.
    self.lane_change_available_left = False
    self.lane_change_available_right = False
    for side in ('left', 'right'):
      lane_line_info = getattr(carstate, f'{side}LaneLine')
      line_allowed = lane_line_info > 0 and (lane_line_info % 10 in (0, 5) if self.lane_line_check >= 1 else lane_line_info // 10 != 2)
      if model_data is not None:
        line_allowed = line_allowed and not check_invalid_lane(model_data.get('laneLineProbs', ()),
                                                               model_data.get('roadEdgeStds', ()), side == 'left')
      available = self.lane_change_availability[side].update(carstate, model_data, radar_state, line_allowed)
      setattr(self, f'lane_change_available_{side}', available)

  @staticmethod
  def get_lane_change_direction(CS):
    return LaneChangeDirection.left if CS.leftBlinker else LaneChangeDirection.right

  def update(self, carstate, lateral_active, lane_change_prob, model_data=None, radar_state=None):
    if self.frame % round(1.0 / DT_MDL) == 0:
      self.lane_line_check = self.params.get("LaneLineCheck", return_default=True) or 0
    self.frame += 1
    self._update_lane_change_availability(carstate, model_data, radar_state)

    v_ego = carstate.vEgo
    one_blinker = carstate.leftBlinker != carstate.rightBlinker
    below_lane_change_speed = v_ego < LANE_CHANGE_SPEED_MIN

    # only count steering presses that start after engaging
    self.steering_pressed = lateral_active and carstate.steeringPressed and (self.steering_pressed or not self.prev_steering_pressed)
    self.prev_steering_pressed = carstate.steeringPressed

    invalid_lane_detected = False
    if model_data is not None:
      lane_line_probs = model_data.get('laneLineProbs', [0, 0, 0, 0])
      road_edge_stds = model_data.get('roadEdgeStds', [1.0, 1.0])

      target_dir = self.lane_change_direction
      if target_dir == LaneChangeDirection.none:
        if carstate.leftBlinker:
          target_dir = LaneChangeDirection.left
        elif carstate.rightBlinker:
          target_dir = LaneChangeDirection.right

      if target_dir != LaneChangeDirection.none:
        direction_left = (target_dir == LaneChangeDirection.left)
        invalid_lane_detected = check_invalid_lane(lane_line_probs, road_edge_stds, direction_left)

    if not lateral_active or self.lane_change_timer > LANE_CHANGE_TIME_MAX:
      self.lane_change_state = LaneChangeState.off
      self.lane_change_direction = LaneChangeDirection.none
      self.lane_change_timer = 0.0
    else:
      if self.lane_change_state == LaneChangeState.off and one_blinker and not self.prev_one_blinker and not below_lane_change_speed:
        self.lane_change_state = LaneChangeState.preLaneChange
        self.lane_change_timer = 0.0
        # Initialize lane change direction to prevent UI alert flicker
        self.lane_change_direction = self.get_lane_change_direction(carstate)

      elif self.lane_change_state == LaneChangeState.preLaneChange:
        self.lane_change_direction = self.get_lane_change_direction(carstate)

        blindspot_detected = ((carstate.leftBlindspot and self.lane_change_direction == LaneChangeDirection.left) or
                              (carstate.rightBlindspot and self.lane_change_direction == LaneChangeDirection.right))

        auto_timer_ready = (self.auto_lane_change_enable and
                            (ALC_START_TIME + 0.25) > self.auto_lane_change_timer > ALC_START_TIME and
                            not invalid_lane_detected and not blindspot_detected and lane_change_prob > 0.5)

        torque_applied = (self.steering_pressed and
                          ((carstate.steeringTorque > 0 and self.lane_change_direction == LaneChangeDirection.left) or
                           (carstate.steeringTorque < 0 and self.lane_change_direction == LaneChangeDirection.right)) or
                          auto_timer_ready)

        if not one_blinker or below_lane_change_speed:
          self.lane_change_state = LaneChangeState.off
          self.lane_change_direction = LaneChangeDirection.none
          self.lane_change_timer = 0.0
        elif invalid_lane_detected or blindspot_detected:
          self.auto_lane_change_timer = 0.0
        elif torque_applied or self.lane_change_pulse_timer > 2.:
          self.lane_change_state = LaneChangeState.laneChangeStarting
          self.lane_change_timer = 0.0

      elif self.lane_change_state == LaneChangeState.laneChangeStarting:
        self.lane_change_timer += DT_MDL

        blindspot_detected = ((carstate.leftBlindspot and self.lane_change_direction == LaneChangeDirection.left) or
                              (carstate.rightBlindspot and self.lane_change_direction == LaneChangeDirection.right))

        # Lane change cancellation safety feature (Custom)
        if invalid_lane_detected or blindspot_detected:
          self.lane_change_state = LaneChangeState.off
          self.lane_change_direction = LaneChangeDirection.none
          self.lane_change_timer = 0.0
        elif lane_change_prob < 0.02 and self.lane_change_timer >= LANE_CHANGE_START_TIME:
          self.lane_change_timer = 0.0
          if one_blinker:
            self.lane_change_state = LaneChangeState.preLaneChange
            self.lane_change_direction = self.get_lane_change_direction(carstate)
          else:
            self.lane_change_state = LaneChangeState.off
            self.lane_change_direction = LaneChangeDirection.none

    # ALC and Pulse timers
    blindspot_detected = ((carstate.leftBlindspot and self.lane_change_direction == LaneChangeDirection.left) or
                          (carstate.rightBlindspot and self.lane_change_direction == LaneChangeDirection.right))

    if self.lane_change_state == LaneChangeState.off:
      self.auto_lane_change_timer = 0.0
      self.lane_change_pulse_timer = 0.0
    elif self.lane_change_state == LaneChangeState.preLaneChange:
      if invalid_lane_detected or blindspot_detected:
        self.auto_lane_change_timer = 0.0
      else:
        self.lane_change_pulse_timer += DT_MDL
        if self.auto_lane_change_timer < (ALC_START_TIME + 0.25):
          self.auto_lane_change_timer += DT_MDL
    else:
      if self.auto_lane_change_timer < (ALC_START_TIME + 0.25):
        self.auto_lane_change_timer += DT_MDL

    self.prev_one_blinker = one_blinker and lateral_active

    self.desire = log.Desire.none
    if self.lane_change_state == LaneChangeState.laneChangeStarting:
      if self.lane_change_direction == LaneChangeDirection.left:
        self.desire = log.Desire.laneChangeLeft
      elif self.lane_change_direction == LaneChangeDirection.right:
        self.desire = log.Desire.laneChangeRight

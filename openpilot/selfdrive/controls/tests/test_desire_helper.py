import unittest
from types import SimpleNamespace

from opendbc.car import structs
from openpilot.cereal import log
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.controls.lib import desire_helper


class TestLaneChangeAvailability(unittest.TestCase):
  def setUp(self):
    self.helper = desire_helper.DesireHelper()
    self.carstate = structs.CarState(vEgo=20., leftLaneLine=10, rightLaneLine=10)
    self.model_data = {
      'laneLineProbs': [0.9, 0.9, 0.9, 0.9], 'roadEdgeStds': [1., 1.],
      'laneLines': [SimpleNamespace(x=[0., 30., 60.], y=[y] * 3) for y in (-5.4, -1.8, 1.8, 5.4)],
      'roadEdges': [SimpleNamespace(x=[0., 30., 60.], y=[y] * 3) for y in (-8., 8.)],
    }
    self.radar_state = log.RadarState.new_message()
    self.warmup(self.model_data)

  def warmup(self, model_data):
    for _ in range(round(0.3 / DT_MDL)):
      result = self.update(model_data)
    return result

  def update(self, model_data, lateral_active=True):
    self.helper.update(self.carstate, lateral_active, 0., model_data, self.radar_state)
    return self.helper.lane_change_available_left, self.helper.lane_change_available_right

  def test_both_sides_are_reported_without_a_blinker(self):
    self.assertEqual(self.update(self.model_data), (True, True))
    self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.off)
    self.assertEqual(self.helper.desire, log.Desire.none)

  def test_each_side_uses_its_own_lane_and_road_edge(self):
    cases = (
      ({'laneLineProbs': [0.9, 0.4, 0.9, 0.9]}, (False, True)),
      ({'laneLineProbs': [0.9, 0.9, 0.4, 0.9]}, (True, False)),
      ({'laneLineProbs': [0.9, 0.5, 0.5, 0.9]}, (False, False)),
      ({'roadEdgeStds': [0.4, 1.]}, (False, True)),
      ({'roadEdgeStds': [1., 0.4]}, (True, False)),
    )
    for changes, expected in cases:
      with self.subTest(changes=changes):
        self.assertEqual(self.warmup(self.model_data | changes), expected)

  def test_only_detected_dashed_lines_allow_availability_regardless_of_colour(self):
    cases = (
      (10, 20, (True, True)),
      (25, 15, (True, True)),
      (30, 35, (True, True)),
      (11, 25, (False, True)),
      (15, 21, (True, False)),
      (18, 17, (False, False)),
      (-1, 0, (False, False)),
      (0, 10, (False, True)),
      (20, -1, (True, False)),
    )
    for left, right, expected in cases:
      with self.subTest(left=left, right=right):
        self.carstate.leftLaneLine, self.carstate.rightLaneLine = left, right
        self.assertEqual(self.update(self.model_data), expected)

  def test_blindspots_block_only_the_corresponding_side(self):
    self.carstate.leftBlindspot = True
    self.assertEqual(self.update(self.model_data), (False, True))
    self.carstate.rightBlindspot = True
    self.assertEqual(self.update(self.model_data), (False, False))
    self.carstate.leftBlindspot = False
    for _ in range(round(2.0 / DT_MDL) - 1):
      self.assertEqual(self.update(self.model_data), (False, False))
    self.assertEqual(self.update(self.model_data), (True, False))
    self.carstate.rightBlindspot = False
    for _ in range(round(2.0 / DT_MDL) - 1):
      self.assertEqual(self.update(self.model_data), (True, False))
    self.assertEqual(self.update(self.model_data), (True, True))

  def test_missing_model_clears_previous_availability(self):
    for model_data in (None, {}, {'laneLineProbs': [], 'roadEdgeStds': []}):
      with self.subTest(model_data=model_data):
        self.assertEqual(self.warmup(self.model_data), (True, True))
        self.assertEqual(self.update(model_data), (False, False))

  def test_partial_or_nonfinite_model_data_cannot_enable_the_missing_side(self):
    cases = (
      ({'laneLineProbs': [0.9, 0.9]}, (True, False)),
      ({'roadEdgeStds': [1.]}, (True, False)),
      ({'laneLineProbs': [0.9, float('nan'), 0.9, 0.9]}, (False, True)),
      ({'laneLineProbs': [0.9, 0.9, float('inf'), 0.9]}, (True, False)),
      ({'roadEdgeStds': [float('nan'), 1.]}, (False, True)),
      ({'roadEdgeStds': [1., float('inf')]}, (True, False)),
    )
    for changes, expected in cases:
      with self.subTest(changes=changes):
        self.assertEqual(self.warmup(self.model_data | changes), expected)

  def test_display_availability_does_not_require_active_steering(self):
    self.carstate.vEgo = 0.
    self.assertEqual(self.update(self.model_data, lateral_active=False), (True, True))
    self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.off)

  def test_existing_lane_change_progression(self):
    self.carstate.leftBlinker = True
    self.update(self.model_data)
    self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.preLaneChange)
    self.carstate.steeringPressed = True
    self.carstate.steeringTorque = 1.
    self.update(self.model_data)
    self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.laneChangeStarting)
    self.assertEqual(self.helper.desire, log.Desire.laneChangeLeft)
    self.carstate.leftBlindspot = True
    self.update(self.model_data)
    self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.off)
    self.assertEqual(self.helper.desire, log.Desire.none)
    self.assertFalse(self.helper.lane_change_available_left)

  def test_right_blinker_waits_for_matching_driver_torque(self):
    self.carstate.rightBlinker = True
    self.carstate.steeringTorque = -1.
    for _ in range(round(5. / DT_MDL)):
      self.helper.update(self.carstate, True, 0.9, self.model_data, self.radar_state)
      self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.preLaneChange)
      self.assertEqual(self.helper.desire, log.Desire.none)

    self.carstate.steeringPressed = True
    self.carstate.steeringTorque = 1.
    self.update(self.model_data)
    self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.preLaneChange)
    self.carstate.steeringTorque = -1.
    self.update(self.model_data)
    self.assertEqual(self.helper.lane_change_state, log.LaneChangeState.laneChangeStarting)
    self.assertEqual(self.helper.desire, log.Desire.laneChangeRight)

  def test_availability_fields_round_trip_through_model_schema(self):
    model = log.ModelDataV2.new_message()
    self.assertFalse(model.meta.laneChangeAvailableLeft)
    self.assertFalse(model.meta.laneChangeAvailableRight)
    for side in ('left', 'right'):
      with self.subTest(side=side):
        model = log.ModelDataV2.new_message()
        self.carstate.leftBlindspot = side == 'left'
        self.carstate.rightBlindspot = side == 'right'
        self.helper = desire_helper.DesireHelper()
        self.warmup(self.model_data)
        model.meta.laneChangeAvailableLeft = self.helper.lane_change_available_left
        model.meta.laneChangeAvailableRight = self.helper.lane_change_available_right
        model.meta.desire = log.Desire.laneChangeRight
        with log.ModelDataV2.from_bytes(model.to_bytes()) as reader:
          self.assertEqual(reader.meta.laneChangeAvailableLeft, side != 'left')
          self.assertEqual(reader.meta.laneChangeAvailableRight, side != 'right')
          self.assertEqual(reader.meta.desire, log.Desire.laneChangeRight)


if __name__ == '__main__':
  unittest.main()

import unittest
from collections import deque
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from openpilot.common.testing import mutable_stub, stub
from opendbc.car.structs import car
from openpilot.cereal import custom, log
from openpilot.selfdrive.addon.traffic_controller import TrafficState, TrafficStopPlan, XState
from openpilot.selfdrive.controls.lib.accel_boost import AccelBoost
from openpilot.selfdrive.controls.lib.auto_turn import AutoTurn, TURN
from openpilot.selfdrive.controls.lib.longcontrol import LongCtrlState
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib import long_mpc
from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner
from openpilot.selfdrive.controls.tests.test_auto_turn import set_turn_geometry
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.navigation.model_input import Guidance


def make_radar_lead(distance=20.0, speed=8.0, accel=0.0, prob=0.95):
  return stub(present=True, dRel=distance, vLead=speed, aLeadK=accel, aLeadTau=1.5, modelProb=prob)


def make_boost_inputs(personality=log.LongitudinalPersonality.aggressive, plan_ahead=2.0, model_accel=0.5):
  v_ego = 12.0
  model = log.ModelDataV2.new_message()
  model.position.x = [0.0, (v_ego + plan_ahead) * 10.0]
  model.position.t = [0.0, 10.0]
  model.action.desiredAcceleration = model_accel
  return {
    'carState': car.CarState(vEgo=v_ego, vCruise=100.0),
    'controlsState': log.ControlsState(longControlState=LongCtrlState.pid),
    'modelV2': model,
    'radarState': log.RadarState(),
    'selfdriveState': log.SelfdriveState(personality=personality),
    'vehicleParameters': log.VehicleParameters(),
  }


class TestAccelBoost(unittest.TestCase):
  @staticmethod
  def highway():
    sm = make_boost_inputs(log.LongitudinalPersonality.relaxed)
    cs = car.CarState(vEgo=28., vEgoCluster=29., vCruise=121., vCruiseCluster=121., canValid=True, naviAvailable=True, naviLimitSpeed=110, speedLimit=110.)
    cs.cruiseState.enabled = True
    sm['carState'] = cs
    sm['modelV2'].position.x = [0., 300.]
    nav = custom.NaviData(active=2, isHighway=True, roadLimitSpeed=110)
    return sm, nav

  def test_highway_recovery_uses_applied_set_and_respects_posted_limit(self):
    sm, nav = self.highway()
    boost = AccelBoost()
    baseline = AccelBoost()
    for _ in range(200):
      old = baseline.update(sm, -0.05, 0.)
      new = boost.update(sm, -0.05, 0., nav=nav)
      if old <= 0.:
        self.assertEqual(old, new)
      self.assertLessEqual(new - old, 0.075)
    self.assertGreater(new, old + 0.07)
    sm['carState'].vEgoCluster = 108 / 3.6
    # With the same SET and plan, the slowly rising filter must not drop at 108.
    at_108 = boost.update(sm, -0.05, 0., nav=nav) - baseline.update(sm, -0.05, 0.)
    self.assertGreaterEqual(at_108, new - old)
    self.assertLessEqual(at_108, 0.075)
    sm['carState'].vEgoCluster = 109.5 / 3.6
    self.assertAlmostEqual(boost.update(sm, -0.05, 0., nav=nav) - baseline.update(sm, -0.05, 0.), 0.075 / 2, places=5)
    for speed in (110., 110.1, 116., 120., 121.):
      sm['carState'].vEgoCluster = speed / 3.6
      self.assertEqual(boost.update(sm, -0.05, 0., nav=nav), baseline.update(sm, -0.05, 0.))
    boost.reset()
    self.assertEqual(boost.recovery_filter.x, 0.)

  def test_lower_applied_speed_wins_over_displayed_set_and_clears_bias(self):
    sm, nav = self.highway()
    cs = sm['carState']
    boost = AccelBoost()
    for _ in range(200):
      boost.update(sm, 0.01, 0., nav=nav)
    cs.vEgoCluster = 106. / 3.6
    self.assertEqual(cs.vCruiseCluster, 121.)
    for applied, expected in ((108., 0.075 / 4), (107., 0.), (100., 0.)):
      cs.vCruise = applied
      boost.update(sm, 0.01, 0., nav=nav)
      self.assertAlmostEqual(boost.recovery_filter.x, expected, places=5)

  def test_camera_and_section_cancel_until_both_clear_then_ramp_from_zero(self):
    sm, nav = self.highway()
    boost = AccelBoost()
    for _ in range(200):
      boost.update(sm, 0.01, 0., nav=nav)
    before = boost.recovery_filter.x
    self.assertGreater(before, 0.)
    # The first camera notice can precede the new applied speed.
    for camera, section, applied in ((110, 0, 121.), (110, 0, 110.), (110, 100, 100.), (0, 100, 100.), (0, 0, 100.)):
      nav.camLimitSpeed, nav.sectionLimitSpeed = camera, section
      nav.camLimitSpeedLeftDist = 300 if camera else 0
      nav.sectionLeftDist = 2000 if section else 0
      sm['carState'].vCruise = applied
      boost.update(sm, 0.01, 0., nav=nav)
      self.assertEqual(boost.recovery_filter.x, 0.)
    sm['carState'].vCruise = 121.
    boost.update(sm, 0.01, 0., nav=nav)
    self.assertGreater(boost.recovery_filter.x, 0.)
    self.assertLess(boost.recovery_filter.x, before / 10)

  def test_recovery_exclusions_cancel_without_delay(self):
    for field, value in (('active', 0), ('isHighway', False), ('roadLimitSpeed', 100), ('camLimitSpeed', 110), ('sectionLeftDist', 10),
                         ('camType', 2), ('camLimitSpeedLeftDist', 250), ('sectionLimitSpeed', 100), ('naviSectionActive', True),
                         ('schoolZoneActive', True), ('speedLimitDistance', 400.),
                         ('naviLimitSpeed', 0), ('naviAvailable', False), ('speedLimit', 90.), ('speedBumpDistance', 300.),
                         ('naviCurveSpeed', 90.), ('naviActive', True), ('leftBlinker', True), ('rightBlindspot', True),
                         ('gasPressed', True), ('brakePressed', True), ('steeringPressed', True), ('vCruise', 104.),
                         ('vCruise', 255.), ('vCruise', 146.), ('vCruise', float('nan')), ('vCruise', float('inf')),
                         ('vEgoCluster', float('nan')), ('leadOne', True), ('leadTwo', True), ('isRedLightOn', True),
                         ('canValid', False), ('canTimeout', True), ('accFaulted', True), ('steerFaultTemporary', True), ('radarFault', True),
                         ('radarUnavailableTemporary', True), ('leadsCutIn', True), ('atcDirection', 'right'), ('laneChangeState', 'preLaneChange')):
      with self.subTest(field=field):
        sm, nav = self.highway()
        boost = AccelBoost()
        for _ in range(20):
          boost.update(sm, 0.01, 0., nav=nav)
        self.assertGreater(boost.recovery_filter.x, 0.)
        if field in ('leadOne', 'leadTwo'):
          getattr(sm['radarState'], field).present = value
        elif field in ('radarFault', 'radarUnavailableTemporary'):
          setattr(sm['radarState'].radarErrors, field, value)
        elif field == 'leadsCutIn':
          sm['radarState'].init(field, 1)
        elif field in ('atcDirection', 'laneChangeState'):
          setattr(sm['modelV2'].meta, field, value)
        elif field == 'isRedLightOn':
          nav.ts.isRedLightOn = True
        else:
          setattr(nav if hasattr(nav, field) else sm['carState'], field, value)
        boost.update(sm, 0.01, 0., nav=nav)
        self.assertEqual(boost.recovery_filter.x, 0.)

  def test_recovery_never_relaxes_braking_curves_or_a_slowing_plan(self):
    for raw, curve, distance, valid in ((-0.12, 0., 300., True), (0.01, -0.1, 300., True), (0.01, 0., 280., True), (0.01, 0., 300., False)):
      sm, nav = self.highway()
      boost, baseline = AccelBoost(), AccelBoost()
      for _ in range(25):
        baseline.update(sm, 0.01, 0.)
        boost.update(sm, 0.01, 0., nav=nav)
      sm['modelV2'].position.x = [0., distance]
      self.assertEqual(boost.update(sm, raw, curve, nav=nav if valid else None), baseline.update(sm, raw, curve))
      self.assertEqual(boost.recovery_filter.x, 0.)

  def test_curve_drops_bias_immediately_and_bias_recovers_gradually(self):
    boost = AccelBoost(dt=0.05)
    sm = make_boost_inputs()
    for _ in range(60):
      output = boost.update(sm, 0.5, 0.0)
    self.assertAlmostEqual(boost.update(sm, 0.4, -0.1), 0.4)
    recovered = boost.update(sm, 0.5, 0.0)
    self.assertAlmostEqual(recovered, 0.5 + 0.1 * 0.5 + 0.15 * 0.05 / 1.05)
    self.assertLess(recovered, output)

  def test_invalid_trajectory_drops_boost_and_clears_filters(self):
    cases = (([], []), ([0.0, 140.0], []), ([0.0, 140.0], [0.0, 0.0]),
             ([0.0, float('nan')], [0.0, 10.0]), ([0.0, 140.0], [0.0, float('inf')]))
    for x, t in cases:
      with self.subTest(x=x, t=t):
        boost = AccelBoost(dt=0.05)
        sm = make_boost_inputs()
        first_output = boost.update(sm, 0.5, 0.0)
        self.assertGreater(boost.update(sm, 0.5, 0.0), first_output)
        sm['modelV2'].position.x = x
        sm['modelV2'].position.t = t
        self.assertEqual(boost.update(sm, 0.5, 0.0), 0.5)
        self.assertAlmostEqual(boost.update(make_boost_inputs(), 0.5, 0.0), first_output)


class TestLongitudinalMpc(unittest.TestCase):
  def setUp(self):
    solver_class = self.enterContext(patch.object(long_mpc, 'AcadosOcpSolverCython'))
    self.solver = solver_class.return_value
    self.solver.solve.return_value = 0
    self.solver.get_stats.return_value = [0.001]
    self.solver.get.side_effect = lambda _, field: np.zeros(long_mpc.X_DIM if field == 'x' else 1)
    self.mpc = long_mpc.LongitudinalMpc()
    self.car_state = mutable_stub(vEgo=0.0, gasPressed=False, leftBlinker=False, steeringAngleDeg=0.0)
    self.no_lead = stub(present=False, modelProb=0.0)

  def test_radar_lead_extrapolates_decaying_acceleration(self):
    lead = make_radar_lead(speed=10.0, accel=-2.0)
    trajectory = self.mpc.process_lead(None, lead)

    expected_accel = lead.aLeadK * np.exp(-lead.aLeadTau * long_mpc.T_IDXS**2 / 2.0)
    expected_speed = lead.vLead + np.cumsum(long_mpc.T_DIFFS * expected_accel)
    expected_distance = lead.dRel + np.cumsum(long_mpc.T_DIFFS * expected_speed)
    np.testing.assert_allclose(trajectory[:, 0], expected_distance)
    np.testing.assert_allclose(trajectory[:, 1], expected_speed)

  def test_model_lead_accel_changes_obstacle_after_radar_initial_state(self):
    radar_lead = make_radar_lead(speed=2.0)
    radar_state = stub(leadOne=radar_lead, leadTwo=self.no_lead)
    model = log.ModelDataV2.new_message()
    model_lead = model.init('leadsV3', 1)[0]
    model_lead.a = [1.0] * len(ModelConstants.LEAD_T_IDXS)
    self.mpc.update(model, radar_state, car_state=self.car_state, use_model_leads=False)
    radar_obstacle = self.mpc.params[:, 2].copy()

    self.mpc.update(model, radar_state, car_state=self.car_state)
    self.assertEqual(self.mpc.source, long_mpc.LongitudinalPlanSource.lead0)
    self.assertEqual(self.mpc.params[0, 2], radar_obstacle[0])
    self.assertGreater(self.mpc.params[-1, 2], radar_obstacle[-1])

  def test_invalid_model_accel_or_low_confidence_uses_radar(self):
    sample_count = len(ModelConstants.LEAD_T_IDXS)
    model_lead = log.ModelDataV2.new_message().init('leadsV3', 1)[0]
    cases = ((0.5, [1.0] * sample_count), (0.95, []), (0.95, [1.0]), (0.95, [float('nan')] * sample_count))
    for probability, accelerations in cases:
      with self.subTest(probability=probability, accelerations=accelerations):
        radar_lead = make_radar_lead(prob=probability)
        model_lead.a = accelerations
        np.testing.assert_array_equal(self.mpc.process_lead(model_lead, radar_lead), self.mpc.process_lead(None, radar_lead))

  def test_hard_braking_prefers_the_more_conservative_radar_trajectory(self):
    self.mpc.set_cur_state(20.0, 0.0)
    radar_lead = make_radar_lead(distance=24.0, speed=8.0, accel=-4.0)
    model_lead = log.ModelDataV2.new_message().init('leadsV3', 1)[0]
    model_lead.a = [2.0] * len(ModelConstants.LEAD_T_IDXS)

    np.testing.assert_allclose(self.mpc.process_lead(model_lead, radar_lead), self.mpc.process_lead(None, radar_lead))

  def test_standstill_radar_fallback_blends_over_half_a_meter(self):
    model_lead = log.ModelDataV2.new_message().init('leadsV3', 1)[0]
    model_lead.a = [2.0] * len(ModelConstants.LEAD_T_IDXS)
    reference_lead = make_radar_lead(distance=long_mpc.STOP_DISTANCE + 1.0, speed=0.0)
    fused_reference = self.mpc.process_lead(model_lead, reference_lead)
    self.assertGreater(fused_reference[-1, 1], 0.0)

    for gap, radar_weight in ((0.0, 1.0), (0.25, 0.5), (0.5, 0.0)):
      with self.subTest(gap=gap):
        radar_lead = make_radar_lead(distance=long_mpc.STOP_DISTANCE + gap, speed=0.0)
        radar_trajectory = self.mpc.process_lead(None, radar_lead)
        fused_trajectory = fused_reference - [reference_lead.dRel - radar_lead.dRel, 0.0]
        expected = radar_weight * radar_trajectory + (1.0 - radar_weight) * fused_trajectory
        np.testing.assert_allclose(self.mpc.process_lead(model_lead, radar_lead), expected)

  def test_second_radar_lead_uses_the_second_model_slot(self):
    radar_lead = make_radar_lead(speed=2.0)
    radar_state = stub(leadOne=self.no_lead, leadTwo=radar_lead)
    model = log.ModelDataV2.new_message()
    first_model_lead, second_model_lead = model.init('leadsV3', 2)
    first_model_lead.a = [-1.0] * len(ModelConstants.LEAD_T_IDXS)
    second_model_lead.a = [1.0] * len(ModelConstants.LEAD_T_IDXS)

    self.mpc.update(model, radar_state, car_state=self.car_state)
    self.assertEqual(self.mpc.source, long_mpc.LongitudinalPlanSource.lead1)
    trajectory = self.mpc.process_lead(second_model_lead, radar_lead)
    expected_obstacles = trajectory[:, 0] + long_mpc.get_stopped_equivalence_factor(trajectory[:, 1])
    np.testing.assert_allclose(self.mpc.params[:, 2], expected_obstacles)

  def test_update_with_second_radar_lead_without_model_leads(self):
    radar_state = stub(leadOne=self.no_lead, leadTwo=make_radar_lead(speed=0.0))
    self.mpc.update(log.ModelDataV2.new_message(), radar_state, car_state=self.car_state)

    self.assertEqual(self.mpc.source, long_mpc.LongitudinalPlanSource.lead1)
    np.testing.assert_allclose(self.mpc.params[:, 2], radar_state.leadTwo.dRel)

  def test_planner_enables_model_lead_fusion_for_openpilot_longitudinal_control(self):
    sm = make_boost_inputs()
    model = sm['modelV2']
    model.init('leadsV3', 1)[0].a = [1.0] * len(ModelConstants.LEAD_T_IDXS)
    sm['radarState'].leadOne = log.RadarState.LeadData(dRel=50.0, vLead=8.0, present=True, modelProb=0.95)

    obstacles = []
    for openpilot_long in (False, True):
      planner = LongitudinalPlanner(car.CarParams(openpilotLongitudinalControl=openpilot_long), init_v=12.0)
      with patch.object(planner.mpc.traffic_controller, 'update', wraps=planner.mpc.traffic_controller.update) as update_traffic:
        planner.update(sm)
        update_traffic.assert_called_once_with(sm['carState'], model, sm['radarState'], long_mpc.COMFORT_BRAKE)
      obstacles.append(planner.mpc.params[-1, 2])

    self.assertGreater(obstacles[1], obstacles[0])

  def test_planner_publishes_second_radar_lead_without_a_primary_lead(self):
    planner = LongitudinalPlanner(car.CarParams(openpilotLongitudinalControl=True), init_v=10.0)
    model = log.ModelDataV2.new_message()
    model.action.desiredAcceleration = 0.5
    radar = log.RadarState(leadTwo=log.RadarState.LeadData(dRel=20.0, present=True))
    states = {
      'carState': car.CarState(vEgo=10.0, vCruise=100.0),
      'controlsState': log.ControlsState(longControlState=LongCtrlState.pid),
      'modelV2': model,
      'radarState': radar,
      'selfdriveState': log.SelfdriveState(personality=log.LongitudinalPersonality.standard),
      'vehicleParameters': log.VehicleParameters(),
    }
    sm = MagicMock(logMonoTime={'modelV2': 0})
    sm.__getitem__.side_effect = states.__getitem__
    sm.all_checks.return_value = True
    pm = Mock()

    planner.update(sm)
    planner.publish(sm, pm)

    pm.send.assert_called_once()
    service, message = pm.send.call_args.args
    self.assertEqual(service, 'longitudinalPlan')
    self.assertTrue(message.longitudinalPlan.hasLead)
    self.assertEqual(message.longitudinalPlan.longitudinalPlanSource, long_mpc.LongitudinalPlanSource.lead1)

  def test_planner_scales_accel_boost_by_personality(self):
    personalities = (
      (log.LongitudinalPersonality.aggressive, 0.15, 0.10),
      (log.LongitudinalPersonality.standard, 0.10, 1 / 15),
      (log.LongitudinalPersonality.relaxed, 0.075, 0.05),
      (log.LongitudinalPersonality.morerelaxed, 0.05, 1 / 30),
    )
    cases = ((2.0, 0.5, 1.0), (0.25, 0.5, 0.5), (-0.5, 0.5, 0.0), (2.0, -0.5, 1.0))
    dt = 0.10
    self.enterContext(patch('openpilot.selfdrive.controls.lib.longitudinal_planner.get_accel_from_plan', return_value=1.0))
    self.enterContext(patch('openpilot.selfdrive.controls.lib.longitudinal_planner.get_cruise_accel', return_value=1.0))
    for personality, bias, gain in personalities:
      for plan_ahead, model_accel, gate in cases:
        with self.subTest(personality=personality, plan_ahead=plan_ahead, model_accel=model_accel):
          sm = make_boost_inputs(personality, plan_ahead, model_accel)
          planner = LongitudinalPlanner(car.CarParams(openpilotLongitudinalControl=True), init_v=12.0, dt=dt)
          planner.update(sm)

          expected_boost = gate * (bias * dt / (1.0 + dt) + gain * max(model_accel, 0.0))
          self.assertAlmostEqual(planner.output_a_target, model_accel + expected_boost)

  def test_planner_resets_boost_on_driver_input_or_stop_request(self):
    cases = (('carState', 'gasPressed'), ('carState', 'brakePressed'),
             ('controlsState', 'forceDecel'), ('modelV2', 'shouldStop'))
    for service, field in cases:
      with self.subTest(service=service, field=field):
        sm = make_boost_inputs(model_accel=-0.5)
        planner = LongitudinalPlanner(car.CarParams(openpilotLongitudinalControl=True), init_v=12.0)
        planner.update(sm)
        self.assertGreater(planner.output_a_target, -0.5)

        target = sm[service].action if service == 'modelV2' else sm[service]
        setattr(target, field, True)
        planner.update(sm)

        # Forced deceleration can demand stronger braking than the model's -0.5.
        self.assertEqual(planner.output_a_target, min(-0.5, planner.a_cruise) if field == 'forceDecel' else -0.5)
        self.assertEqual(planner.accel_boost.bias_filter.x, 0.0)
        self.assertEqual(planner.accel_boost.recovery_filter.x, 0.0)
        self.assertFalse(planner.accel_boost.plan_ahead_filter.initialized)

  def turn_approach(self):
    states = make_boost_inputs()
    states['carControl'] = car.CarControl(enabled=True, latActive=True, longActive=True)
    states['atcSensors'] = custom.AtcSensors(rearValid=True, signalsValid=True)
    states['carState'] = car.CarState(vEgo=14., vCruise=60., vCluRatio=0.96, canValid=True, gearShifter='drive')
    model = states['modelV2']
    model.big = model.meta.navModel = model.meta.navMapValid = True
    model.meta.navCommand, model.meta.atcTurnSpeed = TURN.left_command, TURN.target_speed_mps
    sm = MagicMock(logMonoTime=dict.fromkeys(states, 1_000_000_000), valid=dict.fromkeys(states, True))
    sm.__getitem__.side_effect = states.__getitem__
    sm.all_checks.return_value = True
    planner = LongitudinalPlanner(car.CarParams(openpilotLongitudinalControl=True, longitudinalActuatorDelay=.5), init_v=14.)
    mpc = self.enterContext(patch('openpilot.selfdrive.controls.lib.longitudinal_planner.get_accel_from_plan', return_value=1.))
    return planner, sm, custom.NaviData(active=1, roadLimitSpeed=60), mpc

  def test_atc_brakes_before_lamp_and_turn_desire_with_actuator_delay(self):
    planner, sm, nav, _ = self.turn_approach()
    self.enterContext(patch.object(planner.mpc, 'update'))
    cs, model = sm['carState'], sm['modelV2']
    set_turn_geometry(model)
    cs.vCluRatio = 1.
    speed = planner.v_desired_filter.x = 60. / 3.6
    distance = 200.
    delay = planner.CP.longitudinalActuatorDelay
    pending = deque([0.] * round(delay / planner.dt))
    atc = AutoTurn(delay)
    for i in range(500):
      now = 1_000_000_000 + round(i * planner.dt * 1e9)
      sm.logMonoTime = dict.fromkeys(sm.logMonoTime, now)
      cs.vEgo = speed
      sm['atcSensors'].signalActive, cs.blinkerLamp = bool(atc.direction), atc.direction
      cue = Guidance(1, TURN.left_command, distance, 1000, now)
      atc.update(sm, cue, model, now, 50. / 3.6)
      model.meta.atcTurnSpeed = atc.turn_speed
      planner.update(sm, nav=nav)
      if speed >= TURN.max_speed_mps or distance > TURN.signal_distance_m:
        self.assertFalse(atc.direction)
      if distance <= TURN.signal_distance_m:
        self.assertLess(speed, TURN.max_speed_mps)
      if atc.desire:
        self.assertEqual(atc.desire, log.Desire.turnLeft)
        self.assertLessEqual(distance, TURN.request_distance_m)
        self.assertAlmostEqual(speed * 3.6, 20., delta=2.)
        break
      pending.append(float(planner.output_a_target))
      speed += pending.popleft() * planner.dt
      distance -= speed * planner.dt
    else:
      self.fail("No confirmed turn on a clear 60 km/h approach")

  def test_atc_caps_cruise_with_jerk_limit_and_preserves_stronger_braking(self):
    planner, sm, nav, mpc = self.turn_approach()
    planner.update(sm, nav=nav)
    self.assertLess(planner.output_a_target, 0.)
    self.assertGreater(planner.output_a_target, -0.1)
    for _ in range(30):
      planner.update(sm, nav=nav)
    self.assertAlmostEqual(planner.output_a_target, -TURN.decel_mps2)
    self.assertEqual(sm['carState'].vCruise, 60.)
    pm = Mock()
    planner.publish(sm, pm)
    plan = pm.send.call_args.args[1].longitudinalPlan
    self.assertAlmostEqual(plan.atcTurnSpeed * 3.6, 20., places=4)
    self.assertFalse(plan.shouldStop)
    mpc.return_value = -2.
    planner.update(sm, nav=nav)
    self.assertEqual(planner.output_a_target, -2.)
    sm['modelV2'].action.desiredAcceleration = -2.5
    sm['modelV2'].action.shouldStop = True
    planner.update(sm, nav=nav)
    self.assertEqual(planner.output_a_target, -2.5)
    self.assertTrue(planner.output_should_stop)

  def test_atc_speed_cap_with_an_occupied_side_and_no_signal(self):
    planner, sm, nav, _ = self.turn_approach()
    self.enterContext(patch.object(planner.mpc, 'update'))
    cs, model = sm['carState'], sm['modelV2']
    set_turn_geometry(model)
    sm['radarState'].leadsLeft = [{'present': True, 'dRel': 8.5, 'vRel': -1.73}]
    atc = AutoTurn(planner.CP.longitudinalActuatorDelay)
    for i in range(19):
      now = 1_000_000_000 + round(i * planner.dt * 1e9)
      sm.logMonoTime = dict.fromkeys(sm.logMonoTime, now)
      cue = Guidance(1, TURN.left_command, 85. - i * planner.dt * cs.vEgo, 1000, now)
      atc.update(sm, cue, model, now, 50. / 3.6)
      model.meta.atcTurnSpeed = atc.turn_speed
      planner.update(sm, nav=nav)
      self.assertFalse(atc.direction or atc.desire or atc.owns_signal)
    self.assertGreater(planner.atc_turn_speed, 0.)
    self.assertLess(planner.atc_turn_speed, cs.vEgo)
    self.assertLess(planner.output_a_target, 0.)
    self.assertEqual(cs.vCruise, 60.)
    cs.brakePressed = True
    planner.update(sm, nav=nav)
    self.assertEqual(planner.atc_turn_speed, 0.)

  def test_atc_cap_release_and_control_exclusions(self):
    planner, sm, nav, _ = self.turn_approach()
    for obj, key, value in [
      (sm['carState'], 'brakePressed', True), (sm['carState'], 'gasPressed', True), (sm['carState'], 'canValid', False),
      (sm['carState'], 'vCruise', 18.), (sm['carState'], 'vCruise', 255.), (sm['carState'], 'steeringPressed', True),
      (sm['carControl'], 'longActive', False), (sm['carControl'], 'latActive', False), (sm['carControl'].cruiseControl, 'cancel', True),
      (sm['controlsState'], 'forceDecel', True), (sm['controlsState'], 'longControlState', LongCtrlState.off),
      (sm['modelV2'], 'big', False), (sm['modelV2'].meta, 'navMapValid', False), (sm['modelV2'].meta, 'navModel', False),
      (sm['modelV2'].meta, 'navCommand', 20), (sm['modelV2'].meta, 'atcTurnSpeed', float('nan')),
      (sm['modelV2'].meta, 'atcTurnSpeed', 0.), (sm['modelV2'].meta, 'atcTurnSpeed', 1.),
      (nav, 'isHighway', True), (nav, 'active', 0), (planner.CP, 'openpilotLongitudinalControl', False),
    ]:
      with self.subTest(key=key, value=value):
        planner.update(sm, nav=nav)
        self.assertGreater(planner.atc_turn_speed, 0.)
        original = getattr(obj, key)
        setattr(obj, key, value)
        planner.update(sm, nav=nav)
        self.assertEqual(planner.atc_turn_speed, 0.)
        setattr(obj, key, original)
    planner.update(sm, nav=None)
    self.assertEqual(planner.atc_turn_speed, 0.)
    sm.logMonoTime['carControl'] -= 200_000_000
    planner.update(sm, nav=nav)
    self.assertEqual(planner.atc_turn_speed, 0.)

  def test_highway_recovery_stays_below_mpc_and_cruise_and_cancels_on_traffic(self):
    sm, nav = TestAccelBoost.highway()
    sm['modelV2'].action.desiredAcceleration = -0.05
    planner = LongitudinalPlanner(car.CarParams(openpilotLongitudinalControl=True), init_v=28.)
    self.enterContext(patch.object(planner.mpc, 'update'))
    traffic = planner.mpc.traffic_controller
    traffic.x_state, traffic.traffic_state = XState.e2eCruise, TrafficState.green
    mpc = self.enterContext(patch('openpilot.selfdrive.controls.lib.longitudinal_planner.get_accel_from_plan', return_value=1.))
    cruise = self.enterContext(patch('openpilot.selfdrive.controls.lib.longitudinal_planner.get_cruise_accel', return_value=1.))
    for _ in range(200):
      planner.update(sm, nav=nav)
    self.assertGreater(planner.output_a_target, 0.09)
    self.assertLessEqual(planner.output_a_target, 0.101)
    mpc.return_value = -0.4
    planner.update(sm, nav=nav)
    self.assertEqual(planner.output_a_target, -0.4)
    mpc.return_value, cruise.return_value = 1., -0.2
    planner.update(sm, nav=nav)
    self.assertEqual(planner.output_a_target, -0.2)
    cruise.return_value = 1.
    traffic.traffic_state = TrafficState.red
    planner.update(sm, nav=nav)
    self.assertEqual(planner.accel_boost.recovery_filter.x, 0.)
    self.assertAlmostEqual(planner.output_a_target, 0.025, places=4)

  def test_traffic_stop_input_and_accel_floor(self):
    self.car_state.vEgo = 10.0
    self.mpc.set_cur_state(self.car_state.vEgo, 0.0)
    model = stub(leadsV3=[])
    radar_state = mutable_stub(leadOne=self.no_lead, leadTwo=self.no_lead)
    plan = TrafficStopPlan(raw_stop_distance=70.0, stop_distance=20.0, signal_stop_active=True)

    with patch.object(self.mpc.traffic_controller, 'update', return_value=plan) as update_traffic:
      self.mpc.update(model, radar_state, car_state=self.car_state)

      update_traffic.assert_called_once_with(self.car_state, model, radar_state, long_mpc.COMFORT_BRAKE)
      self.assertEqual(self.mpc.source, long_mpc.LongitudinalPlanSource.e2e)
      np.testing.assert_allclose(self.mpc.params[:, 0], -2.2)

      radar_state.leadOne = make_radar_lead(distance=10.0, speed=0.0)
      self.mpc.update(model, radar_state, car_state=self.car_state)

      self.assertEqual(self.mpc.source, long_mpc.LongitudinalPlanSource.lead0)
      np.testing.assert_allclose(self.mpc.params[:, 0], long_mpc.ACCEL_MIN)

  def test_failed_solution_is_not_used_for_fcw(self):
    radar_state = stub(leadOne=make_radar_lead(distance=0.0, speed=0.0), leadTwo=self.no_lead)
    model = log.ModelDataV2.new_message()
    model.init('leadsV3', 1)[0].a = [1.0] * len(ModelConstants.LEAD_T_IDXS)
    self.mpc.update(model, radar_state, car_state=self.car_state)
    self.assertEqual(self.mpc.crash_cnt, 1)

    self.solver.get.reset_mock()
    self.solver.solve.return_value = 1
    with patch.object(long_mpc.cloudlog, 'warning'):
      self.mpc.update(model, radar_state, car_state=self.car_state)

    self.solver.get.assert_not_called()
    self.assertEqual(self.mpc.crash_cnt, 0)

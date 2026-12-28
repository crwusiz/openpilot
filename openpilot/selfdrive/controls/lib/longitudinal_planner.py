#!/usr/bin/env python3
import numpy as np

import openpilot.cereal.messaging as messaging
from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.addon.traffic_controller import TrafficState, XState
from openpilot.selfdrive.controls.lib.accel_boost import AccelBoost
from openpilot.selfdrive.controls.lib.auto_turn import TIMING, TURN
from openpilot.selfdrive.controls.lib.curve_speed import CurveSpeed
from openpilot.selfdrive.controls.lib.longcontrol import LongCtrlState
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalMpc, LongitudinalPlanSource
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import T_IDXS as T_IDXS_MPC
from openpilot.selfdrive.controls.lib.drive_helpers import CONTROL_N, get_accel_from_plan, should_stop
from openpilot.selfdrive.car.cruise import V_CRUISE_MAX, V_CRUISE_UNSET
from openpilot.common.swaglog import cloudlog

J_CRUISE_VALS = [1.6, 1.2, 0.8, 0.6]
J_CRUISE_BP = [0., 10.0, 25., 40.]
A_CRUISE_MIN = -0.5
A_FORCE_DECEL_MIN = -1.2  # unresponsive driver, soft disable
CONTROL_N_T_IDX = ModelConstants.T_IDXS[:CONTROL_N]


def get_cruise_accel(v_cruise, v_ego, a_cruise_prev, a_target_prev, dt, a_min=A_CRUISE_MIN):
  target_accel = np.clip(v_cruise - v_ego, a_min, ACCEL_MAX)
  j_cruise = np.interp(v_ego, J_CRUISE_BP, J_CRUISE_VALS)
  target_accel = float(np.clip(target_accel, min(a_cruise_prev, a_target_prev) - j_cruise * dt, a_cruise_prev + j_cruise * dt))

  return target_accel


def get_atc_turn_speed(sm, nav, v_cruise):
  # plannerd supplies nav only for fresh, checked data with longitudinal control active.
  # A city turn cap must never be inferred from a highway exit or a missing road feed.
  model = sm['modelV2']
  meta = model.meta
  limit = meta.atcTurnSpeed
  if (not np.float32(TURN.target_speed_mps) <= limit < v_cruise or nav is None or nav.active <= 0 or nav.isHighway
      or not model.big or not meta.navModel or not meta.navMapValid or meta.navCommand not in (TURN.left_command, TURN.right_command)
      or meta.laneChangeState != log.LaneChangeState.off):
    return 0.
  cs, cc = sm['carState'], sm['carControl']
  if (not cc.enabled or not cc.latActive or not cc.longActive or cc.cruiseControl.cancel
      or not cs.canValid or cs.canTimeout or cs.accFaulted or cs.standstill or cs.steeringPressed or cs.blinkerLever
      or cs.gearShifter != 'drive' or not 0 < cs.vCruise <= V_CRUISE_MAX
      or any(abs(sm.logMonoTime['modelV2'] - sm.logMonoTime[s]) >= TIMING.max_car_age_ns for s in ('carState', 'carControl', 'controlsState'))):
    return 0.
  return limit


class LongitudinalPlanner:
  def __init__(self, CP, init_v=0.0, init_a=0.0, dt=DT_MDL):
    self.CP = CP
    self.mpc = LongitudinalMpc(dt=dt)
    self.fcw = False
    self.dt = dt
    self.accel_boost = AccelBoost(dt)
    self.curve_speed = CurveSpeed(dt)

    self.v_desired_filter = FirstOrderFilter(init_v, 2.0, self.dt)
    self.a_cruise = init_a
    self.atc_turn_speed = 0.
    self.output_a_target = init_a
    self.output_should_stop = False

    self.v_desired_trajectory = np.zeros(CONTROL_N)
    self.a_desired_trajectory = np.zeros(CONTROL_N)
    self.j_desired_trajectory = np.zeros(CONTROL_N)

  def update(self, sm, *, nav=None):
    car_state = sm['carState']
    controls_state = sm['controlsState']
    model = sm['modelV2']
    v_ego = car_state.vEgo
    v_cruise_kph = min(car_state.vCruise, V_CRUISE_MAX)
    v_cruise = v_cruise_kph * CV.KPH_TO_MS
    a_cruise_min = A_CRUISE_MIN
    force_decel = controls_state.forceDecel
    if force_decel:
      v_cruise = 0.0
      a_cruise_min = A_FORCE_DECEL_MIN

    vCluRatio = car_state.vCluRatio
    if vCluRatio > 0.5:
      v_cruise *= vCluRatio
      v_cruise += 0.069444

    long_control_off = controls_state.longControlState == LongCtrlState.off

    # Reset current state when not engaged, or user is controlling the speed
    reset_state = long_control_off if self.CP.openpilotLongitudinalControl else not sm['selfdriveState'].enabled
    # PCM cruise speed may be updated a few cycles later, check if initialized
    v_cruise_initialized = car_state.vCruise != V_CRUISE_UNSET
    reset_state = reset_state or not v_cruise_initialized or car_state.gasPressed or car_state.brakePressed

    self.atc_turn_speed = 0.
    if self.CP.openpilotLongitudinalControl and not reset_state and not force_decel and controls_state.longControlState == LongCtrlState.pid:
      self.atc_turn_speed = get_atc_turn_speed(sm, nav, v_cruise)
      if self.atc_turn_speed:
        # Already in physical m/s. Leave the driver SET and upstream camera/section limits untouched.
        v_cruise = self.atc_turn_speed
        a_cruise_min = -TURN.decel_mps2

    if reset_state:
      self.v_desired_filter.x = v_ego
      self.output_a_target = np.clip(car_state.aEgo, ACCEL_MIN, ACCEL_MAX)
      self.a_cruise = self.output_a_target
      self.curve_speed.reset()

    # Prevent divergence, smooth in current v_ego
    self.v_desired_filter.x = max(0.0, self.v_desired_filter.update(v_ego))

    # No change cost when user is controlling the speed, or when standstill
    prev_accel_constraint = not (reset_state or car_state.standstill)

    personality = sm['selfdriveState'].personality
    self.mpc.set_weights(prev_accel_constraint, personality=personality)
    if self.CP.openpilotLongitudinalControl:
      self.mpc.set_cur_state(self.v_desired_filter.x, self.output_a_target)
    else:
      self.mpc.set_cur_state(v_ego, car_state.aEgo)
    self.mpc.update(model, sm['radarState'], personality=personality, car_state=car_state,
                    use_model_leads=self.CP.openpilotLongitudinalControl)

    self.v_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.v_solution)
    self.a_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.a_solution)
    self.j_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC[:-1], self.mpc.j_solution)

    # TODO counter is only needed because radar is glitchy, remove once radar is gone
    self.fcw = self.mpc.crash_cnt > 2 and not car_state.standstill and not reset_state
    if self.fcw:
      cloudlog.info("FCW triggered")

    # Save starting point for next iteration
    a_prev = self.output_a_target

    action_t =  self.CP.longitudinalActuatorDelay + DT_MDL
    output_a_target_mpc = get_accel_from_plan(self.v_desired_trajectory, self.a_desired_trajectory, CONTROL_N_T_IDX,
                                              action_t=action_t)
    output_should_stop_mpc = should_stop(v_ego, output_a_target_mpc)
    curve_offset = self.curve_speed.update(model, sm['vehicleParameters'].roll)
    output_a_target_e2e = model.action.desiredAcceleration + curve_offset
    output_should_stop_e2e = model.action.shouldStop
    if reset_state or force_decel or output_should_stop_e2e:
      self.accel_boost.reset()
    else:
      traffic = self.mpc.traffic_controller
      if self.fcw or traffic.x_state != XState.e2eCruise or traffic.traffic_state != TrafficState.green:
        nav = None
      output_a_target_e2e = self.accel_boost.update(sm, output_a_target_e2e, curve_offset, nav=nav)

    self.a_cruise = get_cruise_accel(v_cruise, self.v_desired_filter.x, self.a_cruise, self.output_a_target, self.dt, a_cruise_min)
    cruise_should_stop = should_stop(v_ego, self.a_cruise)

    candidates = [(output_a_target_mpc, self.mpc.source, output_should_stop_mpc),
                  (self.a_cruise, LongitudinalPlanSource.cruise, cruise_should_stop),
                  (output_a_target_e2e, LongitudinalPlanSource.e2e, output_should_stop_e2e)]

    output_a_target, self.mpc.source, _ = min(candidates, key=lambda c: c[0])
    self.output_should_stop = any(should_stop for _, _, should_stop in candidates)
    self.output_a_target = np.clip(output_a_target, ACCEL_MIN, ACCEL_MAX)

    self.v_desired_filter.x = self.v_desired_filter.x + self.dt * (self.output_a_target + a_prev) / 2.0

  def publish(self, sm, pm):
    plan_send = messaging.new_message('longitudinalPlan')

    plan_send.valid = sm.all_checks()

    longitudinalPlan = plan_send.longitudinalPlan
    longitudinalPlan.modelMonoTime = sm.logMonoTime['modelV2']
    longitudinalPlan.processingDelay = (plan_send.logMonoTime - sm.logMonoTime['modelV2']) / 1e9
    longitudinalPlan.solverExecutionTime = self.mpc.solve_time

    longitudinalPlan.speeds = self.v_desired_trajectory.tolist()
    longitudinalPlan.accels = self.a_desired_trajectory.tolist()
    longitudinalPlan.jerks = self.j_desired_trajectory.tolist()

    longitudinalPlan.hasLead = sm['radarState'].leadOne.present or sm['radarState'].leadTwo.present
    longitudinalPlan.longitudinalPlanSource = self.mpc.source
    longitudinalPlan.fcw = self.fcw

    longitudinalPlan.aTarget = float(self.output_a_target)
    longitudinalPlan.atcTurnSpeed = self.atc_turn_speed
    longitudinalPlan.shouldStop = bool(self.output_should_stop)
    longitudinalPlan.allowBrake = True

    longitudinalPlan.trafficState = self.mpc.traffic_controller.traffic_state.value
    longitudinalPlan.xState = self.mpc.traffic_controller.x_state.value

    pm.send('longitudinalPlan', plan_send)

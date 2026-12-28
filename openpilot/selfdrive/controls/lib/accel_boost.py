import math
from dataclasses import dataclass

import numpy as np
from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.car.cruise import V_CRUISE_MAX

PLAN_GATE = [-0.5, 1.0]  # m/s the plan runs ahead of holding the current speed: no boost at 0.5 behind, full boost at 1 ahead
ACCEL_BOOST_BIAS = {  # m/s^2
  log.LongitudinalPersonality.aggressive: 0.15,
  log.LongitudinalPersonality.standard: 0.10,
  log.LongitudinalPersonality.relaxed: 0.075,
  log.LongitudinalPersonality.morerelaxed: 0.05,
}


@dataclass(frozen=True, slots=True)
class HighwayRecoveryConfig:
  min_speed_kph: float = 80.
  deadband_kph: float = 1.
  full_gap_kph: float = 5.
  limit_fade_kph: float = 1.
  # Road limit offset, must match ROAD_LIMIT in cruise_controller (110 -> 121 km/h).
  offset_speed_bp_kph: tuple[float, float] = (10., 100.)
  offset_ratio_v: tuple[float, float] = (1.30, 1.10)
  min_plan_ahead: float = 0.5
  max_extra_accel: float = 0.075
  max_request: float = 0.15
  rise_time_s: float = 1.


RECOVERY = HighwayRecoveryConfig()


def _recovery_target(sm, nav, plan_ahead, base, bias):
  # Correct only an already-positive, near-coasting request on an open highway.
  if nav is None or not 0. < base < RECOVERY.max_request or plan_ahead <= RECOVERY.min_plan_ahead:
    return 0.
  cs, radar = sm['carState'], sm['radarState']
  errors, meta = radar.radarErrors, sm['modelV2'].meta
  if (not cs.canValid or cs.canTimeout or cs.accFaulted or cs.steerFaultTemporary or cs.steerFaultPermanent or cs.vehicleSensorsInvalid
    or errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary or len(radar.leadsCutIn)
    or meta.atcDirection != log.LaneChangeDirection.none or meta.laneChangeState != log.LaneChangeState.off):
    return 0.
  if (not nav.isHighway or nav.active <= 0 or not cs.naviAvailable or nav.roadLimitSpeed != cs.naviLimitSpeed
    or not 90 <= nav.roadLimitSpeed <= 130 or nav.ts.isRedLightOn
    or nav.camType or nav.camLimitSpeed or nav.camLimitSpeedLeftDist > 0 or nav.sectionLimitSpeed or nav.sectionLeftDist > 0
    or cs.naviActive or cs.naviSectionActive or cs.schoolZoneActive or cs.naviSpeed
    or cs.speedLimitDistance > 0 or cs.speedBumpDistance > 0
    or cs.naviCurveSpeed or cs.naviCurveDistance > 0 or (cs.speedLimit and cs.speedLimit < nav.roadLimitSpeed)
    or radar.leadOne.present or radar.leadTwo.present or cs.leftBlinker or cs.rightBlinker or cs.leftBlindspot or cs.rightBlindspot
    or cs.steeringPressed or cs.gasPressed or cs.brakePressed or not cs.cruiseState.enabled):
    return 0.
  if not (math.isfinite(cs.vEgoCluster) and math.isfinite(cs.vEgo) and 0. < cs.vCruise <= V_CRUISE_MAX):
    return 0.
  # CarState stores m/s as Float32. An exact 110 km/h can round-trip as 109.999999.
  speed = round(max(cs.vEgoCluster, cs.vEgo) * CV.MS_TO_KPH, 3)
  if min(cs.vEgoCluster, cs.vEgo) * CV.MS_TO_KPH < RECOVERY.min_speed_kph:
    return 0.
  # vCruise already includes the road offset and active limits. The displayed SET can remain higher.
  scale = np.interp(cs.vCruise - speed, [RECOVERY.deadband_kph, RECOVERY.full_gap_kph], [0., 1.])
  # The extra contribution must reach zero at the offset road limit, even with a higher SET.
  target_limit = nav.roadLimitSpeed * np.interp(nav.roadLimitSpeed, RECOVERY.offset_speed_bp_kph, RECOVERY.offset_ratio_v)
  scale = min(scale, max(0., target_limit - speed) / RECOVERY.limit_fade_kph)
  scale *= np.interp(plan_ahead, [RECOVERY.min_plan_ahead, PLAN_GATE[1]], [0., 1.])
  return min(min(bias, RECOVERY.max_extra_accel) * scale, RECOVERY.max_request - base)


def get_accel_boost(personality=log.LongitudinalPersonality.standard):
  bias = ACCEL_BOOST_BIAS.get(getattr(personality, 'raw', personality), 0.0)
  # Scale the proportional gain with each bias using upstream's 0.2 to 0.3 ratio.
  return bias, bias * (2.0 / 3.0)


class AccelBoost:
  def __init__(self, dt=DT_MDL):
    self.plan_ahead_filter = FirstOrderFilter(0.0, 0.3, dt, initialized=False)  # smooths 1-3 frame blips in the plan
    self.bias_filter = FirstOrderFilter(0.0, 1.0, dt)  # the bias drops at once when the plan slows and comes back over ~1 s
    self.recovery_filter = FirstOrderFilter(0., RECOVERY.rise_time_s, dt)

  def reset(self):
    self.plan_ahead_filter.initialized = False
    self.bias_filter.x = 0.0
    self.recovery_filter.x = 0.

  def update(self, sm, output_a_target_e2e, curve_offset, *, nav=None):
    pos = sm['modelV2'].position
    distances, times = pos.x, pos.t
    if not len(times) or len(distances) != len(times):
      self.reset()
      return output_a_target_e2e
    horizon = times[-1]
    if not math.isfinite(horizon) or horizon <= 0.0:
      self.reset()
      return output_a_target_e2e

    # m/s the plan's average speed over the next 10 s (distance / time) runs ahead of the current speed
    plan_ahead = distances[-1] / horizon - max(sm['carState'].vEgo, 1.0)
    if not math.isfinite(plan_ahead):
      self.reset()
      return output_a_target_e2e

    bias, gain = get_accel_boost(sm['selfdriveState'].personality)
    filtered_plan_ahead = self.plan_ahead_filter.update(plan_ahead)
    gate = np.interp(filtered_plan_ahead, PLAN_GATE, [0.0, 1.0]) if curve_offset == 0.0 else 0.0
    gated_bias = bias * gate
    self.bias_filter.x = min(self.bias_filter.x, gated_bias)  # drop immediately as the gate closes
    filtered_bias = self.bias_filter.update(gated_bias)

    gas_boost = gate * gain * max(output_a_target_e2e, 0.0)
    base = output_a_target_e2e + gas_boost + filtered_bias
    extra = _recovery_target(sm, nav, min(plan_ahead, filtered_plan_ahead), base, bias) if curve_offset == 0. else 0.
    self.recovery_filter.x = min(self.recovery_filter.x, extra)
    return base + self.recovery_filter.update(extra)

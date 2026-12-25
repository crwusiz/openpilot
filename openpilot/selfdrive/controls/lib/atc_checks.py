"""ATC input checks shared by the controller and read-only diagnostics."""

from types import SimpleNamespace

COMMAND = SimpleNamespace(
  turn_right=10,
  turn_left=15,
  exit_right=20,
  fork_right=23,
)

LANE_LINE = SimpleNamespace(
  white_dashed=10,
  solid_types=(1, 4),  # Solid and double marking with the solid line on our side.
  max_age_ns=350_000_000,
)

CLEARANCE = SimpleNamespace(
  confirm_ns=200_000_000,
  front_gap_m=5.,
  prediction_s=3.,
)

SIGNAL = SimpleNamespace(
  left_lamp=1,
  right_lamp=2,
  hazard_lamp=3,
  counter_modulus=256,
  timeout_s=2.5,
  min_time_s=1.0,
  max_lamp_gap_s=1.0,
  feedback_hold_s=1.0,
)


def front_gap_blocked(distance, relative_speed):
  return distance >= 0. and min(distance, distance + relative_speed * CLEARANCE.prediction_s) <= CLEARANCE.front_gap_m

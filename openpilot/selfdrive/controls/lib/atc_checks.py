"""ATC input checks shared by the controller and read-only diagnostics."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CommandConfig:
  turn_right: int = 10
  turn_left: int = 15
  exit_right: int = 20
  fork_right: int = 23


COMMAND = CommandConfig()


@dataclass(frozen=True, slots=True)
class LaneLineConfig:
  white_dashed: int = 10
  solid_types: tuple[int, ...] = (1, 4)  # Solid and double marking with the solid line on our side.
  max_age_ns: int = 350_000_000


LANE_LINE = LaneLineConfig()


@dataclass(frozen=True, slots=True)
class ClearanceConfig:
  confirm_ns: int = 200_000_000
  front_gap_m: float = 5.
  prediction_s: float = 3.


CLEARANCE = ClearanceConfig()


@dataclass(frozen=True, slots=True)
class SignalConfig:
  left_lamp: int = 1
  right_lamp: int = 2
  hazard_lamp: int = 3
  counter_modulus: int = 256
  timeout_s: float = 2.5
  min_time_s: float = 1.0
  max_lamp_gap_s: float = 1.0
  feedback_hold_s: float = 1.0


SIGNAL = SignalConfig()


def front_gap_blocked(distance, relative_speed):
  return distance >= 0. and min(distance, distance + relative_speed * CLEARANCE.prediction_s) <= CLEARANCE.front_gap_m

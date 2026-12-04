"""Bounded CAN fault snapshots for qlog and the driving diagnostics export."""
from collections import deque
import math
import time

from opendbc.can.parser import MAX_BAD_COUNTER, CANParser

from openpilot.common.swaglog import cloudlog


EVENT = 'card.can_fault'
REPORT_INTERVAL_NS = 1_000_000_000
RECOVERY_CONFIRM_NS = 250_000_000
RECEIVE_GAP_NS = 50_000_000
MOTION_SAMPLE_NS = 200_000_000
MOTION_HISTORY_NS = 5_000_000_000
MAX_MESSAGE_DETAILS = 8
BOOTTIME_CLOCK = getattr(time, 'CLOCK_BOOTTIME', None)


def parser_fault_snapshot(parser: CANParser, role: str) -> dict | None:
  # Use the parser's CAN message clock and read existing state. Calling
  # parser.can_valid again would advance the invalid counter and log warnings.
  parser_ns = parser._last_update_nanos
  bus_timeout = parser.bus_timeout
  details = []
  missing = timed_out = counters = 0
  for state in parser.message_states.values():
    age_ns = parser_ns - state.timestamps[-1] if state.timestamps else None
    no_message = not state.ignore_alive and age_ns is None
    stale = not state.ignore_alive and age_ns is not None and age_ns > state.timeout_threshold
    bad_counter = state.counter_fail >= MAX_BAD_COUNTER
    missing += no_message
    timed_out += stale
    counters += bad_counter
    if (no_message or stale or bad_counter) and len(details) < MAX_MESSAGE_DETAILS:
      details.append({'address': f'0x{state.address:X}', 'name': state.name, 'missing': no_message,
                      'age_ms': round(age_ns / 1e6, 1) if age_ns is not None else None,
                      'timeout_ms': round(state.timeout_threshold / 1e6, 1),
                      'timed_out': stale, 'counter_fail': state.counter_fail})
  if not (bus_timeout or missing or timed_out or counters):
    return None
  return {'role': role, 'bus': parser.bus, 'bus_timeout': bus_timeout, 'missing': missing,
          'timed_out': timed_out, 'counter_errors': counters, 'messages': details}


class CanFaultDiagnostics:
  def __init__(self):
    self.last_can_ns = None
    self.radar_can_error = False
    self.fault_started_ns = self.last_report_ns = self.good_since_ns = None
    self.steer_fault_boot_ns = None
    self._motion = deque(maxlen=MOTION_HISTORY_NS // MOTION_SAMPLE_NS + 1)
    self._pre_fault_motion = ()

  @staticmethod
  def _motion_sample(cs):
    fields = {
      'speed_kph': cs.vEgo * 3.6,
      'accel_mps2': cs.aEgo,
      'steering_deg': cs.steeringAngleDeg,
      'steering_rate_dps': cs.steeringRateDeg,
      'steering_torque': cs.steeringTorque,
    }
    sample = {key: round(value, 2) if math.isfinite(value) else None for key, value in fields.items()}
    sample.update(brake=cs.brakePressed, gas=cs.gasPressed, steering_pressed=cs.steeringPressed,
                  left_blinker=cs.leftBlinker, right_blinker=cs.rightBlinker, cruise_enabled=cs.cruiseState.enabled,
                  gear=str(cs.gearShifter))
    return sample

  def _record_motion(self, stamp, cs):
    if self._motion and stamp < self._motion[-1][0]:
      self._motion.clear()
    if stamp > 0 and (not self._motion or stamp - self._motion[-1][0] >= MOTION_SAMPLE_NS):
      self._motion.append((stamp, self._motion_sample(cs)))

  def observe(self, can_list, cs, rd, timeout_count, car_parsers, radar_parser, *, initialized):
    if can_list:
      self.last_can_ns = can_list[-1][0]
    if rd is not None:
      self.radar_can_error = bool(rd.errors.canError)
    if not initialized:
      return

    receive_timeout = not can_list
    car_parser_fault = cs.canTimeout or not cs.canValid
    parser_fault = car_parser_fault or self.radar_can_error
    steer_fault = cs.steerFaultTemporary
    faulty = receive_timeout or parser_fault or steer_fault
    if not faulty:
      # CAN batch timestamps prevent repeating stale state during a receive gap.
      self._record_motion(self.last_can_ns, cs)
    if not faulty and self.fault_started_ns is None:
      return

    # pandad timestamps CAN events with CLOCK_BOOTTIME, which includes suspend.
    now = time.monotonic_ns() if BOOTTIME_CLOCK is None else time.clock_gettime_ns(BOOTTIME_CLOCK)
    last_can_age_ns = now - self.last_can_ns if self.last_can_ns is not None and self.last_can_ns <= now else None
    # Keep the first valid observation even when an ongoing episode is rate-limited.
    if steer_fault and self.steer_fault_boot_ns is None and can_list and not car_parser_fault:
      self.steer_fault_boot_ns = self.last_can_ns if last_can_age_ns is not None else now
    fault_start_boot_ns = self.fault_started_ns if self.fault_started_ns is not None else now
    steer_fault_boot_ns = self.steer_fault_boot_ns
    motion_context = {}
    if faulty:
      self.good_since_ns = None
      if self.fault_started_ns is None:
        self.fault_started_ns = now
        self._pre_fault_motion = tuple(self._motion)
        # A single 20ms card socket timeout can recover on the next cycle
        # with valid parser state. Keep its onset for a repeat within the
        # recovery window, or report immediately if CAN is already stale.
        if not (parser_fault or steer_fault) and (last_can_age_ns is None or last_can_age_ns < RECEIVE_GAP_NS):
          return
      if self.last_report_ns is not None and now - self.last_report_ns < REPORT_INTERVAL_NS:
        return
      if self.last_report_ns is None:
        motion_context['motion_before_fault'] = [
          {'before_ms': round((self.fault_started_ns - stamp) / 1e6, 1), **sample}
          for stamp, sample in self._pre_fault_motion if 0 < self.fault_started_ns - stamp <= MOTION_HISTORY_NS
        ]
        if can_list and not car_parser_fault and last_can_age_ns is not None:
          motion_context['motion_at_report'] = {'can_boot_ns': self.last_can_ns, **self._motion_sample(cs)}
        self._pre_fault_motion = ()
      self.last_report_ns = now
      parsers = []
      if car_parser_fault:
        for parser in car_parsers:
          snapshot = parser_fault_snapshot(parser, 'car')
          if snapshot is not None:
            parsers.append(snapshot)
      if self.radar_can_error and radar_parser is not None:
        snapshot = parser_fault_snapshot(radar_parser, 'radar')
        if snapshot is not None:
          parsers.append(snapshot)
      phase = 'fault'
      duration_ns = now - self.fault_started_ns
    else:
      if self.good_since_ns is None:
        self.good_since_ns = now
      if now - self.good_since_ns < RECOVERY_CONFIRM_NS:
        return
      phase = 'recovered'
      duration_ns = self.good_since_ns - self.fault_started_ns
      parsers = []
      reported_fault = self.last_report_ns is not None
      self.fault_started_ns = self.last_report_ns = self.good_since_ns = None
      self.steer_fault_boot_ns = None
      self._pre_fault_motion = ()
      if not reported_fault:
        return

    cloudlog.event(EVENT, error=True, phase=phase, boot_ns=now, duration_ms=round(duration_ns / 1e6, 1),
                   fault_start_boot_ns=fault_start_boot_ns, steer_fault_temporary=bool(steer_fault),
                   steer_fault_boot_ns=steer_fault_boot_ns,
                   can_valid=bool(cs.canValid), can_bus_timeout=bool(cs.canTimeout), radar_can_error=self.radar_can_error,
                   receive_timeout=receive_timeout, receive_timeout_count=timeout_count, can_batches=len(can_list),
                   last_can_age_ms=round(last_can_age_ns / 1e6, 1) if last_can_age_ns is not None else None,
                   parsers=parsers, **motion_context)

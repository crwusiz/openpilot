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
MAX_CONTROL_EDGES = 20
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


def _steering_fault_signals(parsers, stamp):
  # Hyundai CAN FD combines these two MDPS indications in steerFaultTemporary.
  # Only inspect signals that the vehicle parser already decoded. A keyed
  # vl lookup would register new messages on vehicles without MDPS.
  for parser in parsers:
    values = parser.vl.get("MDPS")
    if not values or "LKA_ToiFailStat" not in values or "ADAS_AciFault_Lv2" not in values:
      continue
    timestamps = parser.ts_nanos.get("MDPS", {})
    when = timestamps.get("LKA_ToiFailStat", 0)
    if 0 < when <= stamp and (values["LKA_ToiFailStat"] or values["ADAS_AciFault_Lv2"]):
      signals = {"mdps_bus": parser.bus, "mdps_boot_ns": when, "mdps_lka_toi_fail": values["LKA_ToiFailStat"],
                 "mdps_adas_aci_fault_lv2": values["ADAS_AciFault_Lv2"]}
      for field, name in (("WarningLamp", "mdps_warning_lamp"), ("ADAS_ActiveStat_Lv2", "mdps_adas_active_lv2")):
        if field in values and timestamps.get(field) == when:
          signals[name] = values[field]
      return signals
  return {}


def _steering_context(sm, bus):
  # A controller may report temporary unavailability during parking. Record
  # the last valid samples with their own timestamps, only at fault onset.
  context = {}
  if sm is None:
    return context
  if sm.valid["carControl"] and sm.alive["carControl"]:
    control = sm["carControl"]
    context.update(control_mono_ns=sm.logMonoTime["carControl"], control_enabled=control.enabled, lat_active=control.latActive)
    if math.isfinite(control.actuators.steeringAngleDeg):
      context['requested_angle_deg'] = round(control.actuators.steeringAngleDeg, 2)
  if bus is not None and sm.valid["pandaStates"] and sm.alive["pandaStates"]:
    index = bus // 4
    if 0 <= index < len(sm["pandaStates"]):
      panda = sm["pandaStates"][index]
      context.update(panda_index=index, panda_mono_ns=sm.logMonoTime["pandaStates"],
                     tx_buffer_overflow=panda.txBufferOverflow, rx_buffer_overflow=panda.rxBufferOverflow,
                     safety_tx_blocked=panda.safetyTxBlocked, spi_error_count=panda.spiErrorCount)
  return context


class CanFaultDiagnostics:
  def __init__(self):
    self.last_can_ns = None
    self.radar_can_error = False
    self.fault_started_ns = self.last_report_ns = self.good_since_ns = None
    self.steer_fault_boot_ns = None
    self._steer_clear_ns = self._steer_motion = None
    self._motion = deque(maxlen=MOTION_HISTORY_NS // MOTION_SAMPLE_NS + 1)
    self._pre_fault_motion = ()
    self._controls = deque(maxlen=MAX_CONTROL_EDGES)
    self._control_state = self._control_ns = None
    self._reported_control_ns = 0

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

  def _record_controls(self, stamp, cs):
    # Button press and release can both fit between two motion samples.
    # Keep edges on the CAN clock, including those during a rate-limited fault.
    if stamp <= 0 or stamp == self._control_ns:
      return
    if self._control_ns is not None and stamp < self._control_ns:
      self._controls.clear()
      self._control_state = None
      self._reported_control_ns = 0
    self._control_ns = stamp
    cruise = cs.cruiseState
    state = (cruise.available, cruise.enabled, cs.brakePressed, cs.steerFaultTemporary)
    buttons = cs.buttonEvents
    if state == self._control_state and not buttons:
      return
    edge = {"can_boot_ns": stamp, "cruise_available": state[0], "cruise_enabled": state[1],
            "brake": state[2], "steer_fault_temporary": state[3]}
    if buttons:
      for button in buttons:
        self._controls.append(dict(edge, button=str(button.type), pressed=button.pressed))
    elif self._control_state is not None:
      self._controls.append(edge)
    self._control_state = state

  def observe(self, can_list, cs, rd, timeout_count, car_parsers, radar_parser, *, initialized, sm=None):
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
    if can_list and not car_parser_fault:
      self._record_controls(self.last_can_ns, cs)
    if not faulty:
      # CAN batch timestamps prevent repeating stale state during a receive gap.
      self._record_motion(self.last_can_ns, cs)
    if not faulty and self.fault_started_ns is None:
      return

    # pandad timestamps CAN events with CLOCK_BOOTTIME, which includes suspend.
    now = time.monotonic_ns() if BOOTTIME_CLOCK is None else time.clock_gettime_ns(BOOTTIME_CLOCK)
    last_can_age_ns = now - self.last_can_ns if self.last_can_ns is not None and self.last_can_ns <= now else None
    # Keep the first valid observation even when an ongoing episode is rate-limited.
    if can_list and not car_parser_fault:
      if steer_fault:
        self._steer_clear_ns = None
        if self.steer_fault_boot_ns is None:
          self.steer_fault_boot_ns = self.last_can_ns if last_can_age_ns is not None and self.last_can_ns > 0 else now
          if last_can_age_ns is not None and self.last_can_ns > 0:
            signals = _steering_fault_signals(car_parsers, self.last_can_ns)
            self._steer_motion = {'can_boot_ns': self.last_can_ns, **self._motion_sample(cs), **signals,
                                  **_steering_context(sm, signals.get("mdps_bus"))}
      elif (self.steer_fault_boot_ns is not None and last_can_age_ns is not None
            and self.last_can_ns > self.steer_fault_boot_ns and self._steer_clear_ns is None):
        self._steer_clear_ns = self.last_can_ns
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
      self._pre_fault_motion = ()
      if not reported_fault:
        return

    since = fault_start_boot_ns - MOTION_HISTORY_NS if self._reported_control_ns == 0 else self._reported_control_ns
    edges = [edge for edge in self._controls if since < edge['can_boot_ns'] <= now]
    if edges:
      motion_context['control_edges'] = edges
      self._reported_control_ns = edges[-1]['can_boot_ns']
    if self._steer_motion is not None:
      motion_context['motion_at_steer_fault'] = self._steer_motion
      self._steer_motion = None
    if self._steer_clear_ns is not None:
      motion_context['steer_clear_boot_ns'] = self._steer_clear_ns
    if phase == 'recovered':
      self.steer_fault_boot_ns = self._steer_clear_ns = None
      self._reported_control_ns = 0

    cloudlog.event(EVENT, error=True, phase=phase, boot_ns=now, duration_ms=round(duration_ns / 1e6, 1),
                   fault_start_boot_ns=fault_start_boot_ns, steer_fault_temporary=bool(steer_fault),
                   steer_fault_boot_ns=steer_fault_boot_ns,
                   can_valid=bool(cs.canValid), can_bus_timeout=bool(cs.canTimeout), radar_can_error=self.radar_can_error,
                   receive_timeout=receive_timeout, receive_timeout_count=timeout_count, can_batches=len(can_list),
                   last_can_age_ms=round(last_can_age_ns / 1e6, 1) if last_can_age_ns is not None else None,
                   parsers=parsers, **motion_context)

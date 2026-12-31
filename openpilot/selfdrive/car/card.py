#!/usr/bin/env python3
import json
import os
import time

import openpilot.cereal.messaging as messaging

from openpilot.cereal import log
from opendbc.car.structs import car

from openpilot.common.params import Params
from openpilot.common.realtime import config_realtime_process, Priority, Ratekeeper
from openpilot.common.swaglog import cloudlog, ForwardingHandler

from opendbc.car import DT_CTRL, structs
from opendbc.car.can_definitions import CanData, CanRecvCallable, CanSendCallable
from opendbc.car.carlog import carlog
from opendbc.car.fw_versions import ObdCallback
from opendbc.car.car_helpers import get_car, interfaces
from opendbc.car.hyundai.values import HyundaiFlags
from opendbc.car.interfaces import CarInterfaceBase, RadarInterfaceBase
from openpilot.selfdrive.pandad import can_capnp_to_list, can_list_to_can_capnp
from openpilot.selfdrive.addon.cruise_controller import CruiseController, cruise_debug_logging
from openpilot.selfdrive.addon.navi_can_diagnostics import NaviCanDiagnostics
from openpilot.selfdrive.addon.navi_controller import log as navi_log, navi_debug_logging
from openpilot.selfdrive.car.atc_sensors import AtcSensors
from openpilot.selfdrive.car.can_diagnostics import CanFaultDiagnostics
from openpilot.selfdrive.car.hyundai_spas import SpasSignals
from openpilot.selfdrive.car.vehicle_position import VehiclePosition, supports_vehicle_position

REPLAY = "REPLAY" in os.environ
CAN_CLOCK = getattr(time, "CLOCK_BOOTTIME", None)

EventName = log.OnroadEvent.EventName

# forward
carlog.addHandler(ForwardingHandler(cloudlog))


def obd_callback(params: Params) -> ObdCallback:
  def set_obd_multiplexing(obd_multiplexing: bool):
    if params.get_bool("ObdMultiplexingEnabled") != obd_multiplexing:
      cloudlog.warning(f"Setting OBD multiplexing to {obd_multiplexing}")
      params.remove("ObdMultiplexingChanged")
      params.put_bool("ObdMultiplexingEnabled", obd_multiplexing, block=True)
      params.get_bool("ObdMultiplexingChanged", block=True)
      cloudlog.warning("OBD multiplexing set successfully")
  return set_obd_multiplexing


def can_comm_callbacks(logcan: messaging.SubSocket, sendcan: messaging.PubSocket) -> tuple[CanRecvCallable, CanSendCallable]:
  def can_recv(wait_for_one: bool = False) -> list[list[CanData]]:
    """
    wait_for_one: wait the normal logcan socket timeout for a CAN packet, may return empty list if nothing comes

    Returns: CAN packets comprised of CanData objects for easy access
    """
    ret = []
    for can in messaging.drain_sock(logcan, wait_for_one=wait_for_one):
      ret.append([CanData(msg.address, msg.dat, msg.src) for msg in can.can])
    return ret

  def can_send(msgs: list[CanData]) -> None:
    sendcan.send(can_list_to_can_capnp(msgs, msgtype='sendcan'))

  return can_recv, can_send


class Car:
  CI: CarInterfaceBase
  RI: RadarInterfaceBase
  CP: car.CarParams

  def __init__(self, CI=None, RI=None) -> None:
    self.params = Params()
    self.can_sock = messaging.sub_sock('can', timeout=20)
    self.sm = messaging.SubMaster(['pandaStates', 'carControl', 'onroadEvents', 'modelV2', 'radarState'])
    self.pm = messaging.PubMaster(['sendcan', 'carState', 'carParams', 'carOutput', 'radarTracks'])

    self.can_rcv_cum_timeout_counter = 0
    self.can_diagnostics = None if REPLAY else CanFaultDiagnostics()

    self.CC_prev = car.CarControl.new_message()
    self.CS_prev = car.CarState.new_message()
    self.initialized_prev = False

    self.last_actuators_output = structs.CarControl.Actuators()

    self.can_callbacks = can_comm_callbacks(self.can_sock, self.pm.sock['sendcan'])

    is_release = self.params.get_bool("IsReleaseBranch")

    if CI is None:
      # wait for one pandaState and one CAN packet
      print("Waiting for CAN messages...")
      while True:
        can = messaging.recv_one_retry(self.can_sock)
        if len(can.can) > 0:
          break

      alpha_long_allowed = self.params.get_bool("AlphaLongitudinalEnabled")

      cached_params = None
      cached_params_raw = self.params.get("CarParamsCache")
      if cached_params_raw is not None:
        with car.CarParams.from_bytes(cached_params_raw) as _cached_params:
          cached_params = _cached_params

      self.CI = get_car(*self.can_callbacks, obd_callback(self.params), alpha_long_allowed, is_release, cached_params)
      self.RI = interfaces[self.CI.CP.carFingerprint].RadarInterface(self.CI.CP)
      self.CP = self.CI.CP

      # continue onto next fingerprinting step in pandad
      self.params.put_bool("FirmwareQueryDone", True, block=True)
    else:
      assert RI is not None
      self.CI, self.CP = CI, CI.CP
      self.RI = RI

    self.CP.alternativeExperience = 0
    openpilot_enabled_toggle = self.params.get_bool("OpenpilotEnabledToggle")
    controller_available = self.CI.CC is not None and openpilot_enabled_toggle and not self.CP.dashcamOnly
    self.CP.passive = not controller_available or self.CP.dashcamOnly
    if self.CP.passive:
      safety_config = structs.CarParams.SafetyConfig()
      safety_config.safetyModel = structs.CarParams.SafetyModel.noOutput
      self.CP.safetyConfigs = [safety_config]

    if self.CP.secOcRequired:
      # Copy user key if available
      try:
        with open("/cache/params/SecOCKey") as f:
          user_key = f.readline().strip()
          if len(user_key) == 32:
            self.params.put("SecOCKey", user_key, block=True)
      except Exception:
        pass

      secoc_key = self.params.get("SecOCKey")
      if secoc_key is not None:
        saved_secoc_key = bytes.fromhex(secoc_key.strip())
        if len(saved_secoc_key) == 16:
          self.CP.secOcKeyAvailable = True
          self.CI.CS.secoc_key = saved_secoc_key
          if controller_available:
            self.CI.CC.secoc_key = saved_secoc_key
        else:
          cloudlog.warning("Saved SecOC key is invalid")

    # Write previous route's CarParams
    prev_cp = self.params.get("CarParamsPersistent")
    if prev_cp is not None:
      self.params.put("CarParamsPrevRoute", prev_cp, block=True)

    # Write CarParams for controls and radard
    cp_bytes = self.CP.to_bytes()
    self.params.put("CarParams", cp_bytes, block=True)
    self.params.put("CarParamsCache", cp_bytes)
    self.params.put("CarParamsPersistent", cp_bytes)

    # card is driven by can recv, expected at 100Hz
    self.rk = Ratekeeper(100, print_delay_threshold=None)

    self.cruise_controller = CruiseController(self.CP, self.CI)
    self.spas_signals = SpasSignals(self.CP, replay=REPLAY)
    # Keep sensor freshness independent of the live navigation switches. Only
    # cars with the original SPAS safety configuration can provide ATC feedback.
    self.atc_allowed = False
    self.atc_sensors = None
    if self.spas_signals.session is not None:
      sensors = AtcSensors(self.CI)
      if sensors.frames:
        self.atc_sensors = sensors
        self.pm.sock['atcSensors'] = messaging.pub_sock('atcSensors')
    self.navi_can_diagnostics = None
    self.vehicle_position = None
    if not REPLAY and self.CP.brand == "hyundai" and self.CP.flags & HyundaiFlags.CANFD:
      self.navi_can_diagnostics = NaviCanDiagnostics()
      if supports_vehicle_position(self.CI):
        self.vehicle_position = VehiclePosition()
        self.pm.sock['navVehiclePosition'] = messaging.pub_sock('navVehiclePosition')

  def state_update(self) -> tuple[car.CarState, structs.RadarDataT | None]:
    """carState update loop, driven by can"""

    can_strs = messaging.drain_sock_raw(self.can_sock, wait_for_one=True)
    can_list = can_capnp_to_list(can_strs)
    if self.atc_sensors is not None:
      self.atc_sensors.observe(can_list)
    if self.spas_signals.session is not None:
      # CAN messages use CLOCK_BOOTTIME; SubMaster uses monotonic time.
      now = time.monotonic()
      can_clock_nanos = time.clock_gettime_ns(CAN_CLOCK) if CAN_CLOCK is not None else int(now * 1e9)
      self.spas_signals.observe(can_list, now, can_clock_nanos)
    if self.navi_can_diagnostics is not None and can_list:
      received_ns = time.monotonic_ns()
      for can_boot_ns, frames in can_list:
        self.navi_can_diagnostics.observe(frames, received_ns, can_boot_ns=can_boot_ns)

    # Update carState from CAN
    CS = self.CI.update(can_list)
    if self.vehicle_position is not None:
      mono_ns = time.monotonic_ns()
      boot_ns = time.clock_gettime_ns(CAN_CLOCK) if CAN_CLOCK is not None else mono_ns
      position = self.vehicle_position.update(can_list, can_strs, CS, mono_ns, boot_ns)
      if position is not None:
        self.pm.send('navVehiclePosition', position)

    # Update radar tracks from CAN
    RD: structs.RadarDataT | None = self.RI.update(can_list)

    self.sm.update(0)

    can_rcv_valid = len(can_strs) > 0

    # Check for CAN timeout
    if not can_rcv_valid:
      self.can_rcv_cum_timeout_counter += 1

    if can_rcv_valid and REPLAY:
      self.can_log_mono_time = messaging.log_from_bytes(can_strs[0]).logMonoTime

    # neokii cruise controller
    self.cruise_controller.update_v_cruise(CS, self.sm, self.sm['carControl'].enabled)
    CS.vCruise = float(self.cruise_controller.v_cruise_kph)
    CS.vCruiseCluster = float(self.cruise_controller.v_cruise_cluster_kph)

    if self.can_diagnostics is not None:
      radar_parser = self.RI.rcp if self.RI.rcp is not None else getattr(self.RI, 'rcp_scc', None)
      self.can_diagnostics.observe(can_list, CS, RD, self.can_rcv_cum_timeout_counter, self.CI.can_parsers.values(),
                                   radar_parser, initialized=self.initialized_prev, sm=self.sm)

    return CS, RD

  def state_publish(self, CS: car.CarState, RD: structs.RadarDataT | None):
    """carState and carParams publish loop"""

    # carParams - logged every 50 seconds (> 1 per segment)
    if self.sm.frame % int(50. / DT_CTRL) == 0:
      cp_send = messaging.new_message('carParams')
      cp_send.valid = True
      cp_send.carParams = self.CP
      self.pm.send('carParams', cp_send)

    # publish new carOutput
    co_send = messaging.new_message('carOutput')
    co_send.valid = self.sm.all_checks(['carControl'])
    co_send.carOutput.actuatorsOutput = self.last_actuators_output
    self.pm.send('carOutput', co_send)

    # kick off controlsd step while we actuate the latest carControl packet
    cs_send = messaging.new_message('carState')
    cs_send.valid = CS.canValid
    cs_send.carState = CS
    cs_send.carState.canErrorCounter = self.can_rcv_cum_timeout_counter
    cs_send.carState.cumLagMs = -self.rk.remaining * 1000.
    self.pm.send('carState', cs_send)

    if RD is not None:
      tracks_msg = messaging.new_message('radarTracks')
      # only CAN errors are invalid like carState, selfdrived handles the radar's own errors
      tracks_msg.valid = not RD.errors.canError
      tracks_msg.radarTracks = RD
      self.pm.send('radarTracks', tracks_msg)

  def send_can(self, CS, can_sends, now_nanos):
    self.pm.send('sendcan', can_list_to_can_capnp(can_sends, msgtype='sendcan', valid=CS.canValid))
    if self.navi_can_diagnostics is not None:
      self.navi_can_diagnostics.observe(can_sends, now_nanos, outgoing=True)

  def controls_update(self, CS: car.CarState, CC: car.CarControl, spas_sends=()):
    """control update loop, driven by carControl"""

    if not self.initialized_prev:
      # Initialize CarInterface, once controls are ready
      # TODO: this can make us miss at least a few cycles when doing an ECU knockout
      self.CI.init(self.CP, *self.can_callbacks)
      # signal pandad to switch to car safety mode
      self.params.put_bool("ControlsReady", True)

    if self.sm.all_alive(['carControl']):
      # send car controls over can
      now_nanos = self.can_log_mono_time if REPLAY else int(time.monotonic() * 1e9)
      MD = self.sm['modelV2'] if self.sm.valid['modelV2'] else None
      if self.spas_signals.owns_blinker or (MD is not None and MD.meta.atcDirection != log.LaneChangeDirection.none):
        control = CC.as_builder()
        control.hudControl.suppressBlinkerHold = True
        CC = control.as_reader()
      self.last_actuators_output, can_sends = self.CI.apply(CC, now_nanos, MD)
      self.cruise_controller.spam_message(CS, can_sends)
      can_sends.extend(spas_sends)
      self.send_can(CS, can_sends, now_nanos)
      self.CC_prev = CC
    elif spas_sends:
      self.send_can(CS, spas_sends, time.monotonic_ns())

  def step(self):
    CS, RD = self.state_update()

    self.state_publish(CS, RD)

    initialized = (not any(e.name == EventName.selfdriveInitializing for e in self.sm['onroadEvents']) and
                   self.sm.seen['onroadEvents'])
    ready = not self.CP.passive and initialized
    # Veto in-flight ATC requests once per requesting model frame, not per CAN tick.
    if self.atc_sensors is not None and self.sm.updated['modelV2']:
      requested = self.sm['modelV2'].meta.atcDirection != log.LaneChangeDirection.none
      self.atc_allowed = requested and all(self.params.get_bool(k) for k in ("AutoTurnControl", "NavModelEnabled", "NavigationEnabled"))
    spas_sends = self.spas_signals.update(CS, self.sm, time.monotonic(), ready and self.initialized_prev, atc_allowed=self.atc_allowed)
    if self.atc_sensors is not None and self.sm.frame % 5 == 0:
      sensors = messaging.new_message('atcSensors', valid=ready and CS.canValid and not CS.canTimeout)
      now_ns = time.clock_gettime_ns(CAN_CLOCK) if CAN_CLOCK is not None else sensors.logMonoTime
      sensors.atcSensors = self.atc_sensors.snapshot(CS, now_ns, mono_ns=sensors.logMonoTime)
      sensors.atcSensors.cancelButtonCount = self.spas_signals.cancel_button_count
      session = self.spas_signals.session
      sensors.atcSensors.signalActive = session is not None and session.state == 'active'
      sensors.atcSensors.signalBlock = self.spas_signals.signal_block
      sensors.atcSensors.signalSync = self.spas_signals.signal_sync
      self.pm.send('atcSensors', sensors)
    if ready:
      self.controls_update(CS, self.sm['carControl'], spas_sends)
    elif spas_sends:
      self.send_can(CS, spas_sends, time.monotonic_ns())

    if self.navi_can_diagnostics is not None:
      frames = self.navi_can_diagnostics.report(time.monotonic_ns())
      if frames:
        navi_log.info("[NAVI CAN] can_valid=%d route=%d curve_m=%.1f curve_kph=%.1f speed_kph=%.1f steer_deg=%.1f frames=%s",
                      CS.canValid, CS.naviCurveRouteState, CS.naviCurveDistance, CS.naviCurveSpeed,
                      CS.vEgo * 3.6, CS.steeringAngleDeg, json.dumps(frames, separators=(',', ':')))

    self.initialized_prev = initialized
    self.CS_prev = CS

  def card_thread(self):
    while True:
      self.step()
      self.rk.monitor_time()


def main():
  # Start the log writers before setting the vehicle loop's real-time priority and affinity.
  with cruise_debug_logging(), navi_debug_logging():
    config_realtime_process(4, Priority.CTRL_HIGH)
    car = Car()
    car.card_thread()


if __name__ == "__main__":
  main()

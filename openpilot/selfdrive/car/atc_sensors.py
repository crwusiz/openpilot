"""Independent CAN freshness checks for Hyundai CAN-FD navigation assistance."""
import math
from types import SimpleNamespace

from opendbc.car import Bus
from opendbc.car.hyundai.canfd_signals import LAMP_MAX_AGE_NS, STALK_MAX_AGE_NS
from opendbc.car.hyundai.spas import STALK, stalk_pressed
from opendbc.car.hyundai.values import HyundaiExFlags, HyundaiFlags
from openpilot.selfdrive.controls.lib.atc_checks import LANE_LINE

LANE = SimpleNamespace(
  fields=tuple(f"{side}_LANE_{suffix}" for side in ("LEFT", "RIGHT") for suffix in ("TYPE", "COLOR", "PROB")),
)

BLINKER = SimpleNamespace(
  lamp_max_age_ns=LAMP_MAX_AGE_NS,
  lamp_fields=("LEFT_LAMP", "RIGHT_LAMP", "LEFT_LAMP_ALT", "RIGHT_LAMP_ALT"),
  stalk_max_age_ns=STALK_MAX_AGE_NS,
  stalk_fields=("LEFT_BLINKER", "RIGHT_BLINKER", "LEFT_BLINKER_TAP", "RIGHT_BLINKER_TAP"),
)

BSD = SimpleNamespace(
  message="BLINDSPOTS_REAR_CORNERS",
  left_fields=("FL_INDICATOR", "INDICATOR_LEFT_TWO", "INDICATOR_LEFT_THREE", "INDICATOR_LEFT_FOUR"),
  right_fields=("FR_INDICATOR", "INDICATOR_RIGHT_TWO", "INDICATOR_RIGHT_THREE", "INDICATOR_RIGHT_FOUR"),
)

REAR = SimpleNamespace(
  max_age_ns=150_000_000,
  fields=("LR_DETECT", "LR_DETECT_DISTANCE", "RR_DETECT", "RR_DETECT_DISTANCE"),
  ccnc_max_state=14,
  adrv_max_state=3,
  min_clearance_m=20.0,
  saturation_m=24.9,
)


def rear_blocked(values, side, max_state):
  state, distance = values[f"{side}_DETECT"], values[f"{side}_DETECT_DISTANCE"]
  if state == 0 and distance == 0:
    return False
  # Unknown and saturated slots cannot establish separation, even with an inactive OEM warning.
  return not (1 <= state <= max_state and REAR.min_clearance_m <= distance < REAR.saturation_m)


class AtcSensors:
  def __init__(self, ci):
    self.parsers = {}
    self.frames = {}
    self.stamps = {}
    self.corners = {}
    self.lane = None
    self.lane_stamp = self.lane_mono_time = 0
    cp, cs = ci.CP, ci.CS
    if cp.passive or cp.brand != "hyundai" or not cp.flags & HyundaiFlags.CANFD or not cp.exFlags & HyundaiExFlags.CCNC:
      return

    # Match CarState's fingerprint and parser selection. Looking up missing
    # messages through parser.vl[name] would change the car's CAN checks.
    def bind(bus, name):
      parser = ci.can_parsers.get(bus)
      if parser is not None and (msg := parser.dbc.name_to_msg.get(name)) is not None:
        self.frames[parser.bus, msg.address] = (name, msg.size)
        self.parsers[name] = parser

    for name in ("BLINKERS", "BLINKERS_ALT", "BLINKER_STALKS"):
      bind(Bus.pt, name)
    if cp.flags & HyundaiFlags.CAMERA_SCC:
      self.lane = "CAM_0x362" if cs.has_cam_0x362 else "CAM_0x2a4" if cs.has_cam_0x2a4 else None
      if self.lane:
        bind(Bus.alt, self.lane)
    if cp.enableBsm:
      camera_bsm = cp.flags & HyundaiFlags.CANFD_CAMERA_SCC and cp.exFlags & HyundaiExFlags.CCNC_HDA2
      bind(Bus.cam if camera_bsm else Bus.pt, BSD.message)
    if cs.has_ccnc_msg_162:
      self.corners["CCNC_0x162"] = REAR.ccnc_max_state
    if cs.has_adrv_msg_1ea:
      self.corners["ADRV_0x1ea"] = REAR.adrv_max_state
    for name in self.corners:
      bind(Bus.cam, name)

  def observe(self, can_list):
    # The parser does not retain frame lengths. Match each decoded sample to
    # the latest actual receipt on that bus, including a rejected last frame.
    for stamp, frames in can_list:
      for address, data, bus in frames:
        source = self.frames.get((bus, address))
        if source is not None:
          name, size = source
          good = len(data) == size and (address != STALK or stalk_pressed(data) is not None)
          self.stamps[name] = stamp if good else 0

  def _fresh(self, name, fields, now_ns, max_age_ns):
    parser = self.parsers.get(name)
    stamp = self.stamps.get(name, 0)
    if parser is None or stamp <= 0 or not 0 <= now_ns - stamp < max_age_ns or parser.bus_timeout:
      return None
    times, values = parser.ts_nanos.get(name, {}), parser.vl.get(name, {})
    if any(times.get(k) != stamp or k not in values or not math.isfinite(values[k]) for k in fields):
      return None
    return values

  def _signals_valid(self, now_ns):
    if self._fresh("BLINKER_STALKS", BLINKER.stalk_fields, now_ns, BLINKER.stalk_max_age_ns) is None:
      return False
    # Respect CarState's preference for the primary lamp message even if
    # another source has newer data.
    pt = self.parsers["BLINKER_STALKS"]
    primary = pt.ts_nanos.get("BLINKERS", {}).get("LEFT_LAMP", 0)
    name = "BLINKERS" if primary and 0 <= pt.last_update_nanos - primary <= BLINKER.lamp_max_age_ns else "BLINKERS_ALT"
    return self._fresh(name, BLINKER.lamp_fields, now_ns, BLINKER.lamp_max_age_ns) is not None

  def snapshot(self, cs, now_ns, *, mono_ns=None):
    status = {"laneValid": False, "laneMonoTime": 0, "signalsValid": False, "rearValid": False, "leftBlocked": True, "rightBlocked": True}
    if not cs.canValid or cs.canTimeout:
      return status
    if self._fresh(self.lane, LANE.fields, now_ns, LANE_LINE.max_age_ns) is not None:
      # CAN uses CLOCK_BOOTTIME. Convert once per receipt so republishing
      # the same frame cannot advance or rewind its monotonic timestamp.
      stamp = self.stamps[self.lane]
      if stamp != self.lane_stamp:
        self.lane_stamp = stamp
        self.lane_mono_time = (now_ns if mono_ns is None else mono_ns) - (now_ns - stamp)
      if self.lane_mono_time > 0:
        status.update(laneValid=True, laneMonoTime=self.lane_mono_time)
    status["signalsValid"] = self._signals_valid(now_ns)
    bsd = self._fresh(BSD.message, BSD.left_fields + BSD.right_fields, now_ns, REAR.max_age_ns)
    if bsd is None or not self.corners:
      return status
    left = cs.leftBlindspot or any(bsd[k] != 0 for k in BSD.left_fields)
    right = cs.rightBlindspot or any(bsd[k] != 0 for k in BSD.right_fields)
    for name, max_state in self.corners.items():
      values = self._fresh(name, REAR.fields, now_ns, REAR.max_age_ns)
      if values is None:
        return status
      left |= rear_blocked(values, "LR", max_state)
      right |= rear_blocked(values, "RR", max_state)
    status.update(rearValid=True, leftBlocked=left, rightBlocked=right)
    return status

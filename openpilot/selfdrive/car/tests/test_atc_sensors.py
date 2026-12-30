import math

import pytest

from openpilot.common.testing import mutable_stub, stub
from opendbc.can import CANPacker, CANParser
from opendbc.car import Bus
from opendbc.car.hyundai.values import CAR, DBC, HyundaiExFlags, HyundaiFlags
from openpilot.cereal import log
from openpilot.selfdrive.car.atc_sensors import AtcSensors

NOW = 8_000_000_000
MS = 1_000_000
BSD = "BLINDSPOTS_REAR_CORNERS"
DBC_NAME = DBC[CAR.KIA_EV6][Bus.pt]
BLOCKED = {"laneValid": False, "laneMonoTime": 0, "signalsValid": False, "rearValid": False, "leftBlocked": True, "rightBlocked": True}


class Sensors:
  def __init__(self, *, camera_bsm=False, ccnc=True, adrv=False, alt_lane=False, **kwargs):
    cp = mutable_stub(brand="hyundai", passive=False, flags=HyundaiFlags.CANFD | HyundaiFlags.CAMERA_SCC,
                      exFlags=HyundaiExFlags.CCNC, enableBsm=True)
    if camera_bsm:
      cp.flags |= HyundaiFlags.CANFD_CAMERA_SCC
      cp.exFlags |= HyundaiExFlags.CCNC_HDA2
    vars(cp).update(kwargs)
    cs = stub(has_cam_0x362=not alt_lane, has_cam_0x2a4=True, has_ccnc_msg_162=ccnc, has_adrv_msg_1ea=adrv)
    self.cs = mutable_stub(canValid=True, canTimeout=False, leftBlindspot=False, rightBlindspot=False)
    self.packer = CANPacker(DBC_NAME)
    messages = {Bus.pt: ["BLINKERS", "BLINKERS_ALT", "BLINKER_STALKS"], Bus.cam: ["CCNC_0x162", "ADRV_0x1ea"],
                Bus.alt: ["CAM_0x362", "CAM_0x2a4"]}
    messages[Bus.cam if camera_bsm else Bus.pt].append(BSD)
    self.parsers = {bus: CANParser(DBC_NAME, [(name, math.nan) for name in names], i)
                    for i, (bus, names) in enumerate(messages.items())}
    self.sensors = AtcSensors(stub(CP=cp, CS=cs, can_parsers=self.parsers))

  def receive(self, now=NOW, *, skip=(), extra=(), mono_ns=None, **changes):
    frames: list[tuple[int, bytes, int]] = list(extra)
    for parser in self.parsers.values():
      for name in parser.ts_nanos:
        if not isinstance(name, str) or name in skip:
          continue
        if name == "BLINKER_STALKS":
          frames.append((0x3C1, b"\x65" + bytes(7), parser.bus))
        else:
          frames.append(self.packer.make_can_msg(name, parser.bus, changes.get(name, {})))
    packets = [(now, frames)]
    self.sensors.observe(packets)
    for parser in self.parsers.values():
      parser.update(packets)
    return self.sensors.snapshot(self.cs, now, mono_ns=mono_ns)


@pytest.mark.parametrize("config", [{}, {"alt_lane": True}, {"camera_bsm": True}, {"ccnc": False, "adrv": True}])
def test_each_fingerprinted_source_and_serialization(config):
  case = Sensors(**config)
  assert case.sensors.snapshot(case.cs, NOW) == BLOCKED
  fields = case.receive()
  assert fields == {"laneValid": True, "laneMonoTime": NOW, "signalsValid": True, "rearValid": True, "leftBlocked": False, "rightBlocked": False}
  msg = log.Event.new_message(valid=True, atcSensors=fields)
  msg.atcSensors.signalActive = True
  with log.Event.from_bytes(msg.to_bytes()) as event:
    assert event.atcSensors.to_dict() == fields | {"signalActive": True, "cancelButtonCount": 0, "signalBlock": "none", "signalSync": False}


@pytest.mark.parametrize("alt_lane", [False, True])
def test_lane_stamp_follows_camera_not_snapshot_time(alt_lane):
  case = Sensors(alt_lane=alt_lane)
  lane = "CAM_0x2a4" if alt_lane else "CAM_0x362"
  assert case.receive()["laneMonoTime"] == NOW
  assert case.receive(NOW + 200 * MS, skip=(lane,))["laneMonoTime"] == NOW
  assert case.receive(NOW + 350 * MS, skip=(lane,))["laneMonoTime"] == 0
  assert case.receive(NOW + 400 * MS)["laneMonoTime"] == NOW + 400 * MS


def test_lane_timestamp_uses_model_clock_and_is_stable_across_republication():
  case = Sensors()
  mono = NOW - 3_000 * MS
  assert case.receive(mono_ns=mono)["laneMonoTime"] == mono
  assert case.sensors.snapshot(case.cs, NOW + 50 * MS, mono_ns=mono + 50 * MS - 80)["laneMonoTime"] == mono
  assert case.receive(NOW + 100 * MS, mono_ns=mono + 100 * MS)["laneMonoTime"] == mono + 100 * MS


@pytest.mark.parametrize("config", [{"brand": "other"}, {"exFlags": 0}, {"flags": 0}, {"passive": True}])
def test_unsupported(config):
  assert Sensors(**config).receive() == BLOCKED


@pytest.mark.parametrize("config", [{"enableBsm": False}, {"ccnc": False}])
def test_rear_sources_required(config):
  status = Sensors(**config).receive()
  assert not status["rearValid"] and status["leftBlocked"] and status["rightBlocked"]


def test_age_against_boottime_and_can_state():
  case = Sensors()
  case.receive()
  assert case.sensors.snapshot(case.cs, NOW - 1) == BLOCKED
  assert not case.sensors.snapshot(case.cs, NOW + 150 * MS)["rearValid"]
  assert not case.sensors.snapshot(case.cs, NOW + 300 * MS)["signalsValid"]
  assert case.sensors.snapshot(case.cs, NOW + 350 * MS) == BLOCKED
  case.cs.canTimeout = True
  assert case.sensors.snapshot(case.cs, NOW) == BLOCKED
  case.cs.canTimeout, case.cs.canValid = False, False
  assert case.sensors.snapshot(case.cs, NOW) == BLOCKED


def test_fresh_alternate_cannot_replace_selected_stale_lane_or_missing_corner():
  case = Sensors(adrv=True)
  case.receive()
  status = case.receive(NOW + 400 * MS, skip=("CAM_0x362", "ADRV_0x1ea", "BLINKERS", "BLINKER_STALKS"))
  assert status["signalsValid"]  # fresh alternative lamp source selected by CarState
  assert not status["laneValid"]
  assert not status["rearValid"] and status["leftBlocked"] and status["rightBlocked"]
  assert not case.receive(NOW + 500 * MS, skip=("BLINKER_STALKS",))["signalsValid"]


@pytest.mark.parametrize("indicator", ["FR_INDICATOR", "INDICATOR_RIGHT_TWO", "INDICATOR_RIGHT_THREE", "INDICATOR_RIGHT_FOUR"])
def test_oem_veto(indicator):
  status = Sensors().receive(**{BSD: {indicator: 1}})
  assert status["rearValid"] and status["rightBlocked"] and not status["leftBlocked"]


@pytest.mark.parametrize("state,distance,blocked", [(0, 0, False), (0, 22, True), (2, 5, True), (2, 21, False),
                                                   (2, 24.9, True), (2, 25, True), (15, 22, True)])
def test_corner_veto(state, distance, blocked):
  status = Sensors().receive(CCNC_0x162={"LR_DETECT": state, "LR_DETECT_DISTANCE": distance})
  assert status["rearValid"] and status["leftBlocked"] == blocked and not status["rightBlocked"]


def test_corrupt_or_rejected_receipts_do_not_reuse_earlier_sample():
  case = Sensors()
  case.receive()
  bad_frames = [(0x3C1, bytes(8), 0), (0x1BA, bytes(24), 0), (0x362, bytes(8), 2)]
  assert case.receive(NOW + MS, skip=("BLINKER_STALKS", BSD, "CAM_0x362"), extra=bad_frames) == BLOCKED


def test_missing_selected_signal_timestamp():
  case = Sensors()
  case.receive()
  case.parsers[Bus.alt].ts_nanos["CAM_0x362"]["RIGHT_LANE_COLOR"] = 0
  assert not case.sensors.snapshot(case.cs, NOW)["laneValid"]

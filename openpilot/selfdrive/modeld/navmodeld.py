"""Manager-owned, offroad-only N16 preparation. Never replace a running model."""
from http.client import HTTPException
import shutil
import subprocess
import time
from types import SimpleNamespace

from openpilot.cereal import log
from openpilot.selfdrive.modeld.helpers import chestnut_compiled, chestnut_present
from openpilot.selfdrive.modeld.prepare_nav_model import DEFAULT_OUTPUT, ONNX_SIZE, prepare_nav_model

PREP = SimpleNamespace(
  check_s=0.5, retry_s=15, failure_retry_s=300,
  networks=(log.DeviceState.NetworkType.wifi, log.DeviceState.NetworkType.ethernet),
  # Leave the logger's free-space reserve intact when downloading or staging a new artifact.
  reserve_bytes=5 * 1024**3, reserve_fraction=0.1,
)


class Pending(Exception):
  """A prerequisite is temporarily missing."""


class Preparation:
  def __init__(self, params, sm):
    self.params = params
    self.sm = sm
    self.state = ""
    self.next_check = 0.

  def report(self, state):
    if state != self.state:
      self.params.put("NavModelPrepState", state, block=True)
      self.state = state

  def check(self, stage):
    now = time.monotonic()
    if stage == "downloading" and self.state == stage and now < self.next_check:
      return
    self.next_check = now + PREP.check_s
    self.sm.update(0)
    device, pandas = self.sm["deviceState"], self.sm["pandaStates"]
    if (not self.sm.all_alive() or not self.sm.all_valid() or not len(pandas)
        or any(p.pandaType == log.PandaState.PandaType.unknown or p.ignitionLine or p.ignitionCan for p in pandas)
        or device.started or not all(self.params.get_bool(k) for k in ("IsOffroad", "NavigationEnabled", "NavModelEnabled"))):
      raise Pending("offroad")
    if device.thermalStatus != log.DeviceState.ThermalStatus.ok:
      raise Pending("cooling")
    if not chestnut_present():
      raise Pending("chestnut")
    if not chestnut_compiled():
      raise Pending("stock_models")
    if stage == "downloading" and (device.networkMetered or device.networkType not in PREP.networks):
      raise Pending("network")
    if stage != self.state and stage in ("downloading", "compiling"):
      disk = shutil.disk_usage(DEFAULT_OUTPUT.parent)
      needed = ONNX_SIZE * (2 if stage == "downloading" else 1)
      if disk.free - needed < max(PREP.reserve_bytes, disk.total * PREP.reserve_fraction):
        raise Pending("space")
    if stage != "checking" or not self.state:
      self.report(stage)

  def attempt(self) -> int:
    # A failed build must not affect the stock model or cause a rapid download loop.
    try:
      self.check("checking")
      prepare_nav_model(progress=self.check)
      self.report("ready")
      return 0
    except Pending as exc:
      self.report(str(exc))
      return PREP.retry_s
    except BlockingIOError:
      self.report("busy")
      return PREP.retry_s
    except (OSError, HTTPException, ValueError, RuntimeError, subprocess.CalledProcessError):
      self.report("failed")
      return PREP.failure_retry_s


def main():
  from openpilot.cereal import messaging
  from openpilot.common.params import Params
  from openpilot.common.swaglog import cloudlog
  sm = messaging.SubMaster(["deviceState", "pandaStates"], poll="deviceState")
  prep = Preparation(Params(), sm)
  try:
    while True:
      sm.update(1000)
      previous = prep.state
      delay = prep.attempt()
      if previous != prep.state:
        cloudlog.event("navmodeld.preparation", state=prep.state)
      if not delay:
        # Manager stops us on ignition or toggle-off. Do not repeatedly hash the installed model.
        while True:
          time.sleep(60)
      time.sleep(delay)
  except KeyboardInterrupt:
    if prep.state in ("checking", "downloading", "compiling", "installing"):
      prep.report("interrupted")

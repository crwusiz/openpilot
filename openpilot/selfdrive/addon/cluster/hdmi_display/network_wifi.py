"""Scope the C4 wlan0 power policy and radio sampling to the visible stream."""

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import socket
import time

from openpilot.selfdrive.addon.cluster.cluster_logging import flog


@dataclass(frozen=True, slots=True)
class PowerConfig:
  helper: str = str(Path(__file__).resolve().with_name("cluster_wifi_power"))
  reply_timeout_s: int = 3
  exit_timeout_s: int = 2


POWER = PowerConfig()


@dataclass(frozen=True, slots=True)
class RadioConfig:
  interval_s: float = 5.0
  timeout_s: float = 0.1
  max_age_s: float = 5.0
  max_span_s: float = 12.0


RADIO = RadioConfig()


def _station_sample():
  # No scans or network identifiers. Driver support for the counters is optional.
  from openpilot.common.hardware.comma.hardware import wpa_supplicant_cmd

  fields = {}
  for command, keys in (("SIGNAL_POLL", (("RSSI", "signal_dbm", -150, -1), ("FREQUENCY", "freq_mhz", 2000, 71000))),
                        ("PKTCNT_POLL", (("TXGOOD", "tx_good", 0, 2**64 - 1), ("TXBAD", "tx_bad", 0, 2**64 - 1)))):
    try:
      values = wpa_supplicant_cmd(command, timeout=RADIO.timeout_s)
    except OSError:
      continue
    for key, name, low, high in keys:
      try:
        value = int(values.get(key, ""))
      except ValueError:
        continue
      if low <= value <= high:
        fields[name] = value
  return time.monotonic(), fields


class StreamWifiPower:
  def __init__(self, local_address):
    self.address = local_address
    self.active = self.closed = False
    self.changed = asyncio.Event()
    self.task = None
    self.status = "unknown"
    self._reading: asyncio.Future | None = None
    self._next_read = 0.0
    self._previous = None

  @classmethod
  def for_connection(cls, writer):
    if os.path.isfile("/AGNOS"):
      local = writer.get_extra_info("sockname")
      if isinstance(local, tuple) and len(local) == 2:
        try:
          return cls(socket.inet_pton(socket.AF_INET, local[0]))
        except (TypeError, OSError):
          pass
    return None

  def update(self, visible):
    if self.active != visible and not self.closed:
      self.active = visible
      if not visible:
        self._reset_samples()
      self.changed.set()
      if self.task is None:
        self.task = asyncio.create_task(self._run(), name="cluster_wifi_power")

  async def close(self):
    self.closed = True
    self._reset_samples()
    self.changed.set()
    if self.task is not None:
      await self.task

  def _reset_samples(self):
    if self._reading is not None:
      if not self._reading.cancel() and not self._reading.cancelled():
        self._reading.exception()
      self._reading = None
    self._previous = None

  def radio_fields(self):
    # Never wait on the wireless driver in the video or feedback coroutine.
    if not self.active or self.closed or self.status not in ("disabled", "already_off"):
      return []
    now = time.monotonic()
    ready = self._reading
    if ready is not None and not ready.done():
      return []
    self._reading = None
    if now >= self._next_read:
      self._next_read = now + RADIO.interval_s
      self._reading = asyncio.get_running_loop().run_in_executor(None, _station_sample)
    if ready is None or ready.cancelled() or ready.exception() is not None:
      return []
    stamp, sample = ready.result()
    if not sample or not 0 <= now - stamp <= RADIO.max_age_s:
      return []
    previous, self._previous = self._previous, (stamp, sample)
    result = {key: sample[key] for key in ("signal_dbm", "freq_mhz") if key in sample}
    if previous is not None:
      start, old = previous
      counters = ("tx_good", "tx_bad")
      if (0 < stamp - start <= RADIO.max_span_s and sample.get("freq_mhz") == old.get("freq_mhz")
          and all(key in old and key in sample and sample[key] >= old[key] for key in counters)):
        result.update({key: sample[key] - old[key] for key in counters})
        result["span_ms"] = round((stamp - start) * 1000)
    if result:
      result["age_ms"] = round((now - stamp) * 1000)
    return [f"c4_wifi_{key}={value}" for key, value in result.items()]

  def _log(self, status, code=0):
    self.status = status
    flog(f"[CLUSTER_H264_WIFI] power_save={status} | code={code}")

  async def _hold(self, elevated):
    # Only retry the fixed helper on EPERM from an enabled station. No shell,
    # connection profile, peer-controlled argv or interactive authentication.
    command = ["/usr/bin/sudo", "-n", "--", POWER.helper] if elevated else [POWER.helper]
    proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    reader, writer = proc.stdout, proc.stdin
    try:
      if writer is None or reader is None:
        raise RuntimeError("Wi-Fi helper pipes unavailable")
      writer.write(self.address)
      reply = await asyncio.wait_for(reader.readline(), POWER.reply_timeout_s)
      if reply == b"disabled\n":
        self._log("disabled")
        await self.changed.wait()
      elif reply == b"already_off\n":
        self._log("already_off")
    finally:
      # EOF also restores the policy if the video process exits unexpectedly.
      if writer is not None:
        writer.close()
      try:
        await asyncio.wait_for(proc.wait(), POWER.exit_timeout_s)
      except TimeoutError:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), POWER.exit_timeout_s)
    if reply == b"disabled\n" and proc.returncode == 0:
      self._log("restored")
    return proc.returncode

  async def _run(self):
    while not self.closed:
      await self.changed.wait()
      self.changed.clear()
      if not self.active or self.closed:
        continue
      try:
        code = await self._hold(False)
        if code == 77 and self.active and not self.closed:
          code = await self._hold(True)
        if code:
          self._log("unavailable", code)
      except (OSError, RuntimeError, TimeoutError) as exc:
        self._log("unavailable", getattr(exc, "errno", None) or -1)

"""Scope the C4 wlan0 power policy to the visible WebRTC stream."""

import asyncio
import os
from pathlib import Path
import socket

from openpilot.selfdrive.addon.cluster.cluster_logging import flog

_HELPER = str(Path(__file__).resolve().with_name("cluster_wifi_power"))


class StreamWifiPower:
  def __init__(self, local_address):
    self.address = local_address
    self.active = self.closed = False
    self.changed = asyncio.Event()
    self.task = None
    self.status = "unknown"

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
      self.changed.set()
      if self.task is None:
        self.task = asyncio.create_task(self._run(), name="cluster_wifi_power")

  async def close(self):
    self.closed = True
    self.changed.set()
    if self.task is not None:
      await self.task

  def _log(self, status, code=0):
    self.status = status
    flog(f"[CLUSTER_H264_WIFI] power_save={status} | code={code}")

  async def _hold(self, elevated):
    # Only retry the fixed helper on EPERM from an enabled station. No shell,
    # connection profile, peer-controlled argv or interactive authentication.
    command = ["/usr/bin/sudo", "-n", "--", _HELPER] if elevated else [_HELPER]
    proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    try:
      proc.stdin.write(self.address)
      reply = await asyncio.wait_for(proc.stdout.readline(), 3)
      if reply == b"disabled\n":
        self._log("disabled")
        await self.changed.wait()
      elif reply == b"already_off\n":
        self._log("already_off")
    finally:
      # EOF also restores the policy if the video process exits unexpectedly.
      proc.stdin.close()
      try:
        await asyncio.wait_for(proc.wait(), 2)
      except TimeoutError:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), 2)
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

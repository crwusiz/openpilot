import asyncio
from collections.abc import Callable
import os
from typing import Any

from openpilot.common.params import Params
from openpilot.selfdrive.addon.cluster.hdmi_display.network_status import get_connected_pi_ip


class LivestreamBitrateController:
  bitrates = [500_000, 1_500_000, int(os.environ.get("STREAM_BITRATE", "5000000"))]
  label_to_bitrate = { "high": bitrates[2], "med": bitrates[1], "low": bitrates[0]}
  sample_interval = 0.2
  high_level = 0.1 # drop immediately
  med_level = 0.05 # drop after # of samples
  low_level = 0 # raise after # of samples
  down_samples = 5
  param_name = "LivestreamEncoderBitrate"

  def __init__(self, get_stats: Callable[[], dict[str, Any]], params: Params, enabled: bool = True):
    self.get_stats = get_stats
    self.params = params

    # The encoder already has a default. Joining the stream must not reset
    # another viewer's adaptive rate, especially while this video is paused.
    self.level: int | None = None
    self.prev_stats: tuple[Any, ...] | None = None
    self.counter = 0
    self.up_samples = 5 # 1s
    self._manual_bitrate: int | None = None
    self._enabled = enabled

  def enable(self, enable: bool):
    if enable and not self._enabled and self._manual_bitrate is not None:
      self._publish(self._manual_bitrate)
    if not enable:
      self.level = None
    self._enabled = enable

  async def run(self):
    while True:
      await asyncio.sleep(self.sample_interval)
      if not self._enabled:
        continue
      if self._manual_bitrate is not None:
        continue

      loss_rate = self._sample()
      if loss_rate is None:
        continue
      # The cluster already adapts this shared stream using Pi feedback. A
      # second viewer's clean link must not undo its congestion backoff.
      if get_connected_pi_ip() is not None:
        self.level = None
        continue
      if self.level is None:
        # Rejoin at the current rate after a pause, manual setting or Pi handoff.
        current = self.params.get(self.param_name)
        self.level = next((i for i, rate in enumerate(self.bitrates) if type(current) is int and 0 < current <= rate), 2)
        self.counter, self.up_samples = 0, 5
      if loss_rate >= self.med_level and self.level > 0:
        self.counter += 1
        if self.counter >= self.down_samples or loss_rate >= self.high_level:
          self.level -= 1
          self.up_samples *= 2 # exponential backoff before raising again
          self.counter = 0
          self._publish(self.bitrates[self.level])
      elif loss_rate <= self.low_level and self.level < len(self.bitrates) - 1:
        self.counter -= 1
        if -self.counter >= self.up_samples:
          self.level += 1
          self.counter = 0
          self._publish(self.bitrates[self.level])

  def _sample(self) -> float | None:
    report = next(iter(self.get_stats().values()), None)
    if report is None:
      return None

    current = (report.ssrc, report.fraction_lost, report.packets_lost, report.highest_seq_no, report.jitter, report.lsr, report.dlsr)
    if self.prev_stats == current:
      return None
    self.prev_stats = current

    loss_rate = report.fraction_lost / 256
    return loss_rate

  def _publish(self, bitrate: float):
    self.params.put(self.param_name, bitrate)

  def set_quality(self, quality):
    if quality in self.label_to_bitrate:
      self.level = None
      self._manual_bitrate = self.label_to_bitrate[quality]
      if self._enabled:
        self._publish(self._manual_bitrate)
    elif quality == "auto":
      self._manual_bitrate = None

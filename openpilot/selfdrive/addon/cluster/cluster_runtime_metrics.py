from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from pathlib import Path
import threading
import time
from types import MappingProxyType

from openpilot.selfdrive.addon.cluster.cluster_config import DISPLAY


@dataclass(frozen=True, slots=True)
class MetricsConfig:
  status_path: str = "/proc/self/status"
  min_interval_s: float = 0.1
  process_names: tuple[str, ...] = ("modeld", "locationd", "selfdrived")
  counters: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "model_lagging_updates": "model_lagging_update_total",
    "locationd_input_error_updates": "device_motion_input_error_total",
    "posenet_error_updates": "device_motion_posenet_error_total",
    "comm_issue_logs": "comm_issue_log_total",
  }))
  peaks: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({
    "model_drop_max": ("model_drop_perc", "model_drop_peak_perc"),
    "model_exec_max_ms": ("model_exec_ms",),
    "device_cpu_max_pct": ("device_cpu_max_pct",),
    "cpu_temp_max_c": ("cpu_temp_max_c",),
    "device_memory_max_pct": ("device_memory_pct",),
  }))


METRICS = MetricsConfig()


def read_process_resources(status_path=METRICS.status_path):
  """Read current Linux RSS/native threads; unavailable fields stay unknown."""
  rss_mb = threads = None
  try:
    with Path(status_path).open("rb") as stream:
      for line in stream:
        fields = line.split()
        try:
          if len(fields) == 3 and fields[0] == b"VmRSS:" and fields[2] == b"kB" and fields[1].isdigit():
            rss_mb = int(fields[1]) / 1024
          elif len(fields) == 2 and fields[0] == b"Threads:" and fields[1].isdigit():
            count = int(fields[1])
            threads = count if count > 0 else None
        except (ValueError, OverflowError):
          continue
        if rss_mb is not None and threads is not None:
          break
  except OSError:
    pass
  return rss_mb, threads


def _number(value):
  if not isinstance(value, (int, float)) or isinstance(value, bool):
    return None
  try:
    return float(value) if math.isfinite(value) else None
  except OverflowError:
    return None


def _format_number(value):
  number = _number(value)
  return f"{number:.1f}" if number is not None else "n/a"


def _format_bool(value):
  return str(int(value)) if isinstance(value, bool) else "n/a"


class ClusterRuntimeMetrics:
  """Sample health cheaply on the render thread and report every ten seconds.

  Process CPU is the change in CPU seconds divided by wall time: 100% means
  one saturated core, and a multithreaded process can exceed 100%. This records
  correlations with model/locationd inputs; it does not infer causation.
  """

  def __init__(self, interval=DISPLAY.status_interval_s, clock=time.monotonic, cpu_clock=time.process_time, resources=read_process_resources):
    self.interval = max(float(interval), METRICS.min_interval_s)
    self._clock = clock
    self._cpu_clock = cpu_clock
    self._resources = resources
    self._started = clock()
    self._cpu_started = cpu_clock()
    self._latest = {}
    self._peaks = dict.fromkeys(METRICS.peaks)
    self._last_counts = dict.fromkeys(METRICS.counters, 0)

  def sample(self, health):
    if isinstance(health, Mapping):
      self._latest = dict(health)
      for peak, fields in METRICS.peaks.items():
        highest = self._peaks[peak]
        for field in fields:
          value = _number(health.get(field))
          if value is not None and (highest is None or value > highest):
            highest = value
        self._peaks[peak] = highest
    now = self._clock()
    elapsed = now - self._started
    if elapsed < self.interval:
      return None

    cpu_now = self._cpu_clock()
    cpu_pct = max(0.0, (cpu_now - self._cpu_started) * 100 / max(elapsed, 1e-6))
    rss_mb, threads = self._resources()
    counts = {}
    for label, field in METRICS.counters.items():
      value = _number(self._latest.get(field))
      if value is None or value < 0:
        counts[label] = 0
        continue  # An unavailable counter cannot establish a new baseline.
      total = int(value)
      previous = self._last_counts[label]
      counts[label] = total - previous if total >= previous else total
      self._last_counts[label] = total
    detail = [
      f"cpu_pct={cpu_pct:.1f}", f"rss_mb={_format_number(rss_mb)}",
      f"threads={threads if threads is not None else 'n/a'}", f"python_threads={threading.active_count()}",
      f"onroad_started={_format_bool(self._latest.get('onroad_started'))}",
      f"car_state_seen={_format_bool(self._latest.get('car_state_seen'))}",
      f"car_state_age_ms={_format_number(self._latest.get('car_state_age_ms'))}",
      f"model_seen={_format_bool(self._latest.get('model_seen'))}",
      f"model_age_ms={_format_number(self._latest.get('model_age_ms'))}",
      f"model_drop_perc={_format_number(self._latest.get('model_drop_perc'))}",
      f"model_exec_ms={_format_number(self._latest.get('model_exec_ms'))}",
      f"device_motion_seen={_format_bool(self._latest.get('device_motion_seen'))}",
      f"device_motion_age_ms={_format_number(self._latest.get('device_motion_age_ms'))}",
      f"inputs_ok={_format_bool(self._latest.get('device_motion_inputs_ok'))}",
      f"posenet_ok={_format_bool(self._latest.get('device_motion_posenet_ok'))}",
      f"thermal_status={self._latest.get('thermal_status') or 'n/a'}",
      f"drive_fault_alert={self._latest.get('drive_fault_alert') or 'none'}",
      f"selfdrive_state_age_ms={_format_number(self._latest.get('selfdrive_state_age_ms'))}",
      f"manager_age_ms={_format_number(self._latest.get('manager_age_ms'))}",
      *(f"{name}_pid={self._latest.get(name + '_pid') if self._latest.get(name + '_pid') is not None else 'n/a'}"
        for name in METRICS.process_names),
    ]
    detail += [f"{label}={_format_number(value)}" for label, value in self._peaks.items()]
    detail += [f"{label}={count}" for label, count in counts.items()]
    self._started = now
    self._cpu_started = cpu_now
    self._peaks = dict.fromkeys(METRICS.peaks)
    return "[CLUSTER_RESOURCE_PERF] " + " | ".join(detail)

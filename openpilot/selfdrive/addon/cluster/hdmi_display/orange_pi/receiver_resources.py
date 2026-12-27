"""Bounded, read-only process, network interface and UDP socket samples."""
import asyncio
from dataclasses import dataclass, field
from itertools import islice
import math
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import weakref
from typing import NamedTuple


@dataclass(frozen=True, slots=True)
class SampleConfig:
  max_sensor_entries: int = 32
  max_status_bytes: int = 16384
  max_sensor_bytes: int = 128
  max_cpu_line_bytes: int = 512
  max_interface_read_s: float = 0.04


SAMPLE = SampleConfig()


@dataclass(frozen=True, slots=True)
class UdpConfig:
  max_transports: int = 8
  metric_names: tuple[str, ...] = ("udp_sockets", "udp_drops_total", "udp_drops_delta", "udp_rmem_bytes", "udp_rcvbuf_bytes")
  socket_meminfo: struct.Struct = field(default_factory=lambda: struct.Struct("=9I"))


UDP = UdpConfig()


class ResourceSampleWorker:
  """Run at most one diagnostic read across receiver sessions, without a queue.

  Sensor reads can stall indefinitely in the kernel. A daemon thread keeps that
  optional work independent of the RTC loop and its default executor shutdown.
  A stalled read prevents further samples, rather than accumulating threads.
  """
  def __init__(self, clock=time.monotonic, thread_factory=threading.Thread):
    self._clock = clock
    self._thread_factory = thread_factory
    self._lock = threading.Lock()
    self._running = False
    self._completed = None

  def request(self, sampler):
    """Start a sample if idle; the worker only retains the sampler instance."""
    with self._lock:
      if self._running:
        return False
      started = self._clock()
      self._running = True
      self._completed = None
      try:
        thread = self._thread_factory(target=self._sample, args=(sampler, started), name="cluster-resource", daemon=True)
        thread.start()
      except Exception:
        self._running = False
        return False
    return True

  def _sample(self, sampler, started):
    snapshot = None
    try:
      snapshot = sampler.sample()
    except Exception:
      pass  # Optional diagnostics must not stop media or receiver feedback.
    finally:
      with self._lock:
        self._completed = (sampler, started, snapshot) if snapshot is not None else None
        self._running = False

  def take(self, sampler, max_age_s=5.0):
    """Consume only this sampler's fresh result, returning (snapshot, age)."""
    with self._lock:
      if self._completed is None or self._completed[0] is not sampler:
        return None
      _, started, snapshot = self._completed
      self._completed = None
      age = self._clock() - started
    # A delayed read is old even if it has only just completed.
    return (snapshot, age) if math.isfinite(age) and 0 <= age <= max_age_s else None


RESOURCE_SAMPLE_WORKER = ResourceSampleWorker()


class _InterfaceSample(NamedTuple):
  start: float
  end: float
  index: int
  counters: tuple[int, ...]


class GapInterfaceSampler:
  """Read device-wide counters off the media loop only during existing gap probes."""

  def __init__(self, interface, *, transmit=False, clock=time.monotonic):
    self.interface = interface
    self.offset = 8 if transmit else 0
    self.clock = clock
    self.pending = None

  def _sample(self, requested):
    try:
      start = self.clock()
      index = socket.if_nametoindex(self.interface)
      text = _read(Path("/proc/net/dev"), SAMPLE.max_status_bytes)
      end = self.clock()
      if text and 0 <= end - requested <= SAMPLE.max_interface_read_s:
        for line in text.splitlines():
          name, _, data = line.partition(":")
          if name.strip() == self.interface:
            values = tuple(map(int, data.split()[self.offset:self.offset + 4]))
            if len(values) == 4 and all(value >= 0 for value in values):
              return _InterfaceSample(start, end, index, values)
    except (AttributeError, OSError, ValueError):
      pass
    return None

  def request(self):
    if sys.platform != "linux" or not isinstance(self.interface, str) or not self.interface:
      return None
    if self.pending is not None and not self.pending.done():
      return None
    try:
      self.pending = asyncio.get_running_loop().run_in_executor(None, self._sample, self.clock())
      return self.pending
    except RuntimeError:
      return None

  @staticmethod
  def delta(first, last, until):
    # Never wait for a read. Both snapshots must have finished before the
    # packet ending this gap, with no device change or reset in between.
    if any(f is None or not f.done() or f.cancelled() or f.exception() is not None for f in (first, last)):
      return {}
    a, b = first.result(), last.result()
    if a is None or b is None or a.index != b.index or b.end > until or b.start - a.end < 0.1:
      return {}
    changes = [y - x for x, y in zip(a.counters, b.counters, strict=True)]
    if any(not 0 <= value <= 1e9 for value in changes):
      return {}
    return dict(zip(("bytes", "packets", "errors", "dropped"), changes, strict=True), span_ms=round((b.end - a.start) * 1000, 2))


class ReceiverUDPSampler:
  """Sample only registered ICE sockets; never receive packets or enumerate process sockets.

  Totals cover the current socket lifetimes. A delta is valid only when every
  socket was readable in consecutive samples and the owned socket set is unchanged.
  """
  def __init__(self, platform=sys.platform, socket_api=socket):
    self._level = socket_api.SOL_SOCKET
    self._option = getattr(socket_api, "SO_MEMINFO", 55) if platform.startswith("linux") and self._level == 1 else None
    self._transports = []
    self._next_token = 0
    self._previous = None
    self._complete = True

  @staticmethod
  def empty_snapshot(socket_count=None):
    return dict.fromkeys(UDP.metric_names) | {"udp_sockets": socket_count}

  def _active(self):
    active = []
    for token, reference in self._transports:
      transport = reference()
      try:
        if transport is not None and not transport.is_closing():
          active.append((token, reference))
      except (AttributeError, OSError, RuntimeError):
        pass
    self._transports = active
    return active

  def register(self, transport):
    active = self._active()
    if any(reference() is transport for _, reference in active):
      return True
    if len(active) >= UDP.max_transports:
      self._complete = False  # Untracked sockets make aggregate coverage unknown.
      return False
    try:
      reference = weakref.ref(transport)
    except TypeError:
      self._complete = False
      return False
    self._next_token += 1
    self._transports.append((self._next_token, reference))
    return True

  def active_transports(self):
    """Borrow the bounded live set for a receiver-owned setup operation."""
    return tuple(transport for _, reference in self._active() if (transport := reference()) is not None)

  def sample(self):
    active = self._active()
    result = self.empty_snapshot(len(active))
    current, allocated, capacity = {}, 0, 0
    complete = self._complete and self._option is not None and bool(active)
    for token, reference in active if complete else ():
      transport = reference()
      try:
        sock = transport.get_extra_info("socket")
        # Linux SO_MEMINFO returns the native-endian u32 SK_MEMINFO_* array.
        values = UDP.socket_meminfo.unpack(sock.getsockopt(self._level, self._option, UDP.socket_meminfo.size))
        current[(token, id(sock))] = values[8]
        allocated += values[0]
        capacity += values[1]
      except (AttributeError, OSError, RuntimeError, TypeError, ValueError, struct.error):
        complete = False
        break
    if complete:
      result.update(udp_drops_total=sum(current.values()), udp_rmem_bytes=allocated, udp_rcvbuf_bytes=capacity)
      if self._previous is not None and current.keys() == self._previous.keys():
        differences = [value - self._previous[key] for key, value in current.items()]
        if all(value >= 0 for value in differences):
          result["udp_drops_delta"] = sum(differences)
    self._previous = current if complete else None
    return result


def _read(path, limit=SAMPLE.max_sensor_bytes):
  try:
    with path.open("rb") as source:
      value = source.read(limit + 1)
    return value.decode("ascii").strip() if len(value) <= limit else None
  except (OSError, UnicodeError):
    return None


def _integer(path):
  try:
    return int(_read(path))
  except (TypeError, ValueError):
    return None


def _paths(root, pattern):
  try:
    return list(islice(root.glob(pattern), SAMPLE.max_sensor_entries))
  except OSError:
    return []


def read_cpu_times(proc, *, include_cores=True):
  """Read only the bounded CPU prefix; /proc/stat's IRQ tail can be very large."""
  counters = {}
  try:
    with (proc / "stat").open("rb") as source:
      for _ in range(SAMPLE.max_sensor_entries + 1 if include_cores else 1):
        line = source.readline(SAMPLE.max_cpu_line_bytes + 1)
        if len(line) > SAMPLE.max_cpu_line_bytes:
          break
        fields = line.decode("ascii").split()
        if not fields or not (fields[0] == "cpu" or (fields[0].startswith("cpu") and fields[0][3:].isdigit())):
          break
        try:
          # guest/guest_nice (fields 9/10) are already included in user/nice.
          values = [int(value) for value in fields[1:9]]
          if len(values) >= 4 and all(value >= 0 for value in values):
            counters[fields[0]] = sum(values), values[3] + (values[4] if len(values) > 4 else 0)
        except ValueError:
          continue
  except (OSError, UnicodeError):
    pass
  return counters


def cpu_percent(current, previous):
  if current is None or previous is None:
    return None
  total, idle = current[0] - previous[0], current[1] - previous[1]
  if total <= 0 or not 0 <= idle <= total:
    return None
  return 100 * (total - idle) / total


def _wifi_link(interface):
  # Read the current association only. Never scan or forward network names.
  if not isinstance(interface, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", interface):
    return {}
  try:
    result = subprocess.run(["iw", "dev", interface, "link"], capture_output=True, timeout=0.4, check=True)
  except (OSError, subprocess.SubprocessError):
    return {}
  fields = {}
  for line in result.stdout[:4096].splitlines():
    if match := re.fullmatch(rb"freq:\s*(\d{4,5})(?:\.0+)?(?: MHz)?", line.strip()):
      fields["wifi_freq_mhz"] = int(match[1])
    elif match := re.fullmatch(rb"signal:\s*(-\d{1,3}) dBm", line.strip()):
      fields["wifi_signal_dbm"] = int(match[1])
  return fields


class ReceiverResourceSampler:
  """CPU percent includes native threads; 100% represents one fully used core."""
  def __init__(self, proc=Path("/proc"), sysfs=Path("/sys"), clock=time.monotonic, cpu_clock=time.process_time, modules=None, *, gpu_reader=None):
    self.proc, self.sysfs = Path(proc), Path(sysfs)
    self.clock, self.cpu_clock = clock, cpu_clock
    self.modules = sys.modules if modules is None else modules
    self.gpu_reader = gpu_reader
    self.network_interface = None
    self.previous = None
    self.previous_cpu_times = {}

  def sample(self):
    now, cpu_now = self.clock(), self.cpu_clock()
    cpu_pct = None
    if self.previous is not None:
      elapsed, cpu_elapsed = now - self.previous[0], cpu_now - self.previous[1]
      if elapsed > 0 and cpu_elapsed >= 0 and math.isfinite(elapsed) and math.isfinite(cpu_elapsed):
        cpu_pct = 100 * cpu_elapsed / elapsed
    self.previous = (now, cpu_now) if math.isfinite(now) and math.isfinite(cpu_now) else None

    cpu_times = read_cpu_times(self.proc)
    cpu_usage = {name: cpu_percent(counters, self.previous_cpu_times.get(name)) for name, counters in cpu_times.items()}
    self.previous_cpu_times = cpu_times
    core_usage = {name: value for name, value in cpu_usage.items() if name != "cpu" and value is not None}

    rss_mb, threads = None, None
    for line in (_read(self.proc / "self/status", SAMPLE.max_status_bytes) or "").splitlines():
      fields = line.split()
      if len(fields) < 2:
        continue
      try:
        if fields[0] == "VmRSS:" and len(fields) == 3 and fields[2] == "kB" and int(fields[1]) >= 0:
          rss_mb = int(fields[1]) / 1024
        elif fields[0] == "Threads:" and int(fields[1]) > 0:
          threads = int(fields[1])
      except ValueError:
        continue

    temperatures = []
    for zone in _paths(self.sysfs / "class/thermal", "thermal_zone*"):
      kind = (_read(zone / "type") or "").lower()
      # DDR/NPU/GPU/PMIC temperatures must not masquerade as CPU temperature.
      if "cpu" not in kind and kind != "x86_pkg_temp":
        continue
      temperature = _integer(zone / "temp")
      if temperature is not None and -40000 <= temperature <= 150000:
        temperatures.append(temperature / 1000)

    fan_pwm_pct = None
    for hwmon in _paths(self.sysfs / "class/hwmon", "hwmon*"):
      if _read(hwmon / "name") not in ("pwmfan", "pwm-fan"):
        continue
      pwm = _integer(hwmon / "pwm1")
      if pwm is not None and 0 <= pwm <= 255:
        fan_pwm_pct = round(pwm * 100 / 255)
        break

    frequencies = []
    policies = _paths(self.sysfs / "devices/system/cpu/cpufreq", "policy*")
    if not policies:
      policies = [cpu / "cpufreq" for cpu in _paths(self.sysfs / "devices/system/cpu", "cpu[0-9]*")]
    for policy in policies:
      frequency = _integer(policy / "scaling_cur_freq")
      if frequency is not None and 0 < frequency <= 10000000:
        frequencies.append(frequency / 1000)

    opencv_threads = None
    cv2 = self.modules.get("cv2")
    if cv2 is not None:
      try:
        count = cv2.getNumThreads()
        if isinstance(count, int) and count >= 0:
          opencv_threads = count
      except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    return {
      "cpu_pct": cpu_pct,
      "rss_mb": rss_mb,
      "threads": threads,
      "cpu_temp_max_c": max(temperatures, default=None),
      "fan_pwm_pct": fan_pwm_pct,
      "cpu_freq_min_mhz": min(frequencies, default=None),
      "cpu_freq_max_mhz": max(frequencies, default=None),
      "opencv_threads": opencv_threads,
      "system_cpu_pct": cpu_usage.get("cpu"),
      "cpu_cores_pct": core_usage or None,
      **({"gpu_pct": self.gpu_reader()} if self.gpu_reader is not None else {}),
      **(_wifi_link(self.network_interface) if sys.platform == "linux" else {}),
    }


def format_receiver_resources(snapshot):
  fields = []
  for key in ("cpu_pct", "rss_mb", "threads", "cpu_temp_max_c", "fan_pwm_pct",
              "cpu_freq_min_mhz", "cpu_freq_max_mhz", "opencv_threads", "system_cpu_pct", "cpu_cores_pct"):
    value = snapshot.get(key)
    if key == "cpu_cores_pct" and value is not None:
      formatted = ",".join(f"{name}:{percent:.1f}" for name, percent in value.items())
    else:
      formatted = "n/a" if value is None else f"{value:.1f}" if isinstance(value, float) else str(value)
    fields.append(f"{key}={formatted}")
  for key in ("gpu_pct", "wifi_freq_mhz", "wifi_signal_dbm"):
    if snapshot.get(key) is not None:
      fields.append(f"{key}={snapshot[key]}")
  return " | ".join(fields)

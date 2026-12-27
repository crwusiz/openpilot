"""Small, dependency-free Pi samples and C4 jobs, used off SDL's owner thread."""
from dataclasses import dataclass
import http.client
import ipaddress
import json
from itertools import islice
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

try:
  from .receiver_build import ReceiverVersion
  from .receiver_dependencies import repair_needed
  from .receiver_resources import cpu_percent, read_cpu_times
except ImportError:
  from receiver_build import ReceiverVersion
  from receiver_dependencies import repair_needed
  from receiver_resources import cpu_percent, read_cpu_times


@dataclass(frozen=True, slots=True)
class DashboardConfig:
  action_path: str = "/api/cluster/actions"
  park_upload_actions: tuple[str, ...] = ("park_upload_logs", "upload_segments")
  port: int = 7000
  max_response_bytes: int = 4096
  request_timeout_s: float = 1.0
  version_check_interval_s: float = 60.0


DASHBOARD = DashboardConfig()


@dataclass(frozen=True, slots=True)
class SensorConfig:
  max_bytes: int = 4096
  max_entries: int = 32
  cpu_sample_gap_s: float = 3.0
  gpu_read_timeout_s: float = 0.5
  gpu_setup_timeout_s: int = 5
  gpu_permission_retry_s: int = 60
  gpu_rule_marker: str = "# Managed by cluster receiver GPU telemetry.\n"


SENSOR = SensorConfig()
LOG = logging.getLogger("cluster_receiver.touch")


def _integer(path):
  try:
    value = _read_sensor(path)
    return int(value) if value is not None else None
  except ValueError:
    return None


def _read_sensor(path):
  try:
    with path.open("rb") as source:
      value = source.read(SENSOR.max_bytes + 1)
    return value.decode("ascii").strip() if len(value) <= SENSOR.max_bytes else None
  except (OSError, UnicodeError):
    return None


def _pwm_fan_status(sysfs):
  partial = (None, None)
  for hwmon in islice((sysfs / "class/hwmon").glob("hwmon*"), SENSOR.max_entries):
    if _read_sensor(hwmon / "name") not in ("pwmfan", "pwm-fan"):
      continue
    duty = _integer(hwmon / "pwm1")
    pwm = round(duty * 100 / 255) if duty is not None and 0 <= duty <= 255 else None
    rpm = None
    # The kernel exports fanN_input only for configured tachometer channels.
    channels = sorted(islice(hwmon.glob("fan[1-9]*_input"), SENSOR.max_entries), key=lambda path: (len(path.name), path.name))
    for channel in channels:
      if re.fullmatch(r"fan[1-9][0-9]*_input", channel.name):
        speed = _integer(channel)
        if speed is not None and 0 <= speed <= 100000:
          rpm = speed
          break
    if pwm is not None and rpm is not None:
      return pwm, rpm
    # Keep a useful partial sample without pairing readings from different fans.
    if partial == (None, None) or (partial[0] is None and pwm is not None):
      partial = pwm, rpm
  return partial


def _privileged_gpu_read():
  try:
    result = subprocess.run(["/usr/bin/sudo", "-n", "--", "/usr/bin/head", "-c", str(SENSOR.max_bytes + 1), "--",
                             "/sys/kernel/debug/pvr/status"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=SENSOR.gpu_read_timeout_s, check=False)
    return result.stdout if result.returncode == 0 else None
  except (OSError, subprocess.SubprocessError):
    return None


def _gpu_usage(sysfs, privileged_read=None):
  # Only GPU devfreq devices qualify: a DDR/NPU load is not GPU utilisation.
  try:
    devices = list(islice((sysfs / "class/devfreq").glob("*"), SENSOR.max_entries))
  except OSError:
    devices = []
  for device in devices:
    try:
      name = str(device.resolve().relative_to(sysfs.resolve())).lower()
    except ValueError:
      name = device.name.lower()
    except OSError:
      continue
    if not any(token in name for token in ("gpu", "mali", "pvr", "g3d")):
      continue
    for filename in ("load", "utilisation", "utilization", "gpu_load"):
      text = _read_sensor(device / filename)
      match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%?(?:\s*@\s*\d+\s*Hz)?", text or "")
      if match and 0 <= (value := float(match[1])) <= 100:
        return value

  # The A733's PowerVR driver publishes the whole GPU figure in debugfs.
  # Do not mistake a 2D/3D engine percentage or a clock value for GPU usage.
  status = sysfs / "kernel/debug/pvr/status"
  try:
    with status.open("rb") as source:
      raw = source.read(SENSOR.max_bytes + 1)
  except PermissionError:
    raw = b""
    if status == Path("/sys/kernel/debug/pvr/status"):
      # Pi Update permits this exact read command only. Never prompt or change
      # debugfs permissions while sampling on the existing touch worker.
      raw = (privileged_read or _privileged_gpu_read)() or b""
  except OSError:
    raw = b""
  if len(raw) > SENSOR.max_bytes:
    return None
  try:
    values = re.findall(r"^\s*GPU Utili[sz]ation\s*:\s*(\d+(?:\.\d+)?)\s*%\s*$",
                        raw.decode("ascii"), re.MULTILINE | re.IGNORECASE)
    return max((float(value) for value in values if 0 <= float(value) <= 100), default=None)
  except UnicodeError:
    return None


class PiStatus:
  def __init__(self, proc=Path("/proc"), sysfs=Path("/sys"), clock=time.monotonic):
    self.proc, self.sysfs = Path(proc), Path(sysfs)
    self.clock = clock
    self.previous_cpu = None
    self.sampled_at = None
    self._gpu_retry_at = 0.0

  def _privileged_gpu_status(self):
    now = self.clock()
    if now < self._gpu_retry_at:
      return None
    value = _privileged_gpu_read()
    if value is None:
      self._gpu_retry_at = now + SENSOR.gpu_permission_retry_s
      LOG.warning("GPU load read unavailable; retrying in %ds. Pi Update installs the scoped GPU reader permission.",
                  SENSOR.gpu_permission_retry_s)
    return value

  def gpu_usage(self):
    return _gpu_usage(self.sysfs, self._privileged_gpu_status)

  def sample(self):
    now = self.clock()
    if self.sampled_at is not None and now - self.sampled_at > SENSOR.cpu_sample_gap_s:
      self.previous_cpu = None
    self.sampled_at = now
    current = read_cpu_times(self.proc, include_cores=False).get("cpu")
    cpu = cpu_percent(current, self.previous_cpu)
    self.previous_cpu = current

    temperatures, gpu_temperatures = [], []
    for zone in islice((self.sysfs / "class/thermal").glob("thermal_zone*"), SENSOR.max_entries):
      temperature = _integer(zone / "temp")
      if temperature is None or not -40000 <= temperature <= 150000:
        continue
      kind = (_read_sensor(zone / "type") or "").lower()
      if "gpu" in kind:
        gpu_temperatures.append(temperature / 1000)
      elif "cpu" in kind or "soc" in kind:
        temperatures.append(temperature / 1000)

    pwm, rpm = _pwm_fan_status(self.sysfs)
    return {"cpu": cpu, "temperature": max(temperatures, default=None), "gpu": self.gpu_usage(),
            "gpu_temperature": max(gpu_temperatures, default=None), "fan_pwm": pwm, "fan_rpm": rpm}


class ActionHTTPError(RuntimeError):
  def __init__(self, status):
    self.status = status
    super().__init__(f"C4 maintenance HTTP {status}")


def request_action(host, payload=None):
  host = str(ipaddress.IPv4Address(host))
  connection = http.client.HTTPConnection(host, DASHBOARD.port, timeout=DASHBOARD.request_timeout_s)
  try:
    body = None if payload is None else json.dumps(payload).encode("ascii")
    connection.request("GET" if body is None else "POST", DASHBOARD.action_path, body=body,
                       headers={"Content-Type": "application/json", "Connection": "close"})
    response = connection.getresponse()
    if response.status not in (200, 202):
      raise ActionHTTPError(response.status)
    data = response.read(DASHBOARD.max_response_bytes + 1)
    if len(data) > DASHBOARD.max_response_bytes:
      raise ValueError("Oversized C4 action response")
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("state") not in ("idle", "running", "succeeded", "warning", "failed"):
      raise ValueError("Invalid C4 action response")
    if result["state"] != "idle" and (result.get("action") not in ("pi_update", "upload_logs", "commit_check", "git_pull", *DASHBOARD.park_upload_actions)
                                       or not isinstance(result.get("request_id"), str)):
      raise ValueError("Invalid C4 action identity")
    if payload is not None and (result.get("request_id") != payload["request_id"] or result.get("action") != payload["action"]):
      raise ValueError("C4 action reply does not match the request")
    # A previous C4 version may still report a completed touch upload.
    if result.get("action") == "upload_logs" and result["state"] != "running":
      result = {**result, "action": None, "state": "idle"}
    return result
  finally:
    connection.close()


class TouchWorker:
  def __init__(self, sampler=None, request=request_action, clock=time.monotonic, versions=None, check_interval=DASHBOARD.version_check_interval_s):
    self.sampler = sampler or PiStatus()
    self.request, self.clock = request, clock
    self.host = None
    self.pending = None
    self.pending_at = None
    self.job = None
    self.versions = versions or ReceiverVersion()
    self.check_interval = check_interval
    self._next_check = 0.0
    self._last_finished_action = None

  def _version_status(self, job, version):
    result = {**(job or {}), **version}
    current, desired = result.get("pi_package_sha256"), result.get("c4_pi_sha256")
    known = all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in (current, desired))
    result["pi_update_available"] = known and (current != desired or repair_needed())
    result["pi_version_state"] = "available" if result["pi_update_available"] else "current" if known else "unknown"
    return result

  def exchange(self, host, action=None, *, park_allowed=False, check_updates=True):
    """One serialized worker call; no pygame objects cross this boundary."""
    if action not in (None, "pi_update", "git_pull", *DASHBOARD.park_upload_actions):
      raise ValueError("Unsupported touch action")
    stats = self.sampler.sample()
    version = self.versions.sample()
    if host != self.host:
      self.host, self.pending, self.job = host, None, None
      self._next_check = 0.0
      self._last_finished_action = None
    if not park_allowed:
      if self.pending is not None and self.pending["action"] in DASHBOARD.park_upload_actions:
        # A reply may have been lost. Poll the server without repeating the
        # POST after P is no longer confirmed.
        self.pending = None
      if action in DASHBOARD.park_upload_actions:
        return stats, self._version_status({"action": action, "state": "failed", "reason": "park_required"}, version)
    if action is not None:
      self.pending = {"action": action, "request_id": uuid.uuid4().hex}
      self.pending_at = self.clock()
      self.job = {**self.pending, "state": "checking"}
    if host is None:
      return stats, self._version_status({"state": "unavailable"}, version)
    try:
      job = self.request(host, self.pending)
      if (self.check_interval is not None and job.get("action") in ("git_pull", *DASHBOARD.park_upload_actions)
          and job["state"] in ("succeeded", "failed", "warning") and job["request_id"] != self._last_finished_action):
        # Show long-running operations' results before an automatic check replaces them.
        self._last_finished_action = job["request_id"]
        self._next_check = self.clock() + self.check_interval
      # The single Git Pull button reflects an automatic, periodically refreshed
      # commit check. Poll existing jobs before starting a new background check.
      if (check_updates and self.pending is None and action is None and job["state"] != "running"
          and self.check_interval is not None and self.clock() >= self._next_check):
        self.pending = {"action": "commit_check", "request_id": uuid.uuid4().hex}
        self.pending_at = self.clock()
        self._next_check = self.clock() + self.check_interval
        self.job = {**job, **self.pending, "state": "checking", "commit_state": "checking", "update_available": False}
        job = self.request(host, self.pending)
      self.pending = None
      if job["state"] == "idle" and self.job is not None and self.job.get("state") in ("running", "checking"):
        self.job = {**self.job, "state": "failed", "reason": "interrupted"}
      elif not (self.job is not None and self.job.get("state") == "failed" and self.job.get("reason")
                and job.get("request_id") != self.job.get("request_id")):
        self.job = job
    except ActionHTTPError as error:
      if self.pending is not None:
        reason = {403: "not_connected", 404: "update_c4", 409: "busy"}.get(error.status, "connection")
        if error.status == 400 and self.pending["action"] in DASHBOARD.park_upload_actions:
          reason = "update_c4"
        self.job = {**self.pending, "state": "failed",
                    "reason": reason}
        self.pending = None
      elif self.job is None:
        self.job = {"state": "unavailable", "reason": "update_c4" if error.status == 404 else "connection"}
    except (OSError, http.client.HTTPException, ValueError):
      if self.pending is not None:
        # Retry the SAME ID: the first POST may have started a job before its
        # reply was lost. Never turn a transport timeout into a second update.
        expired = self.clock() - self.pending_at >= 30.0
        self.job = {**self.pending, "state": "failed" if expired else "checking",
                    "reason": "connection"}
        if expired:
          self.pending = None
      elif self.job is None:
        self.job = {"state": "unavailable", "reason": "connection"}
      # Keep a previously accepted running job busy until it can be queried.
    return stats, self._version_status(self.job, version)


def install_gpu_access(account=None, directory=Path("/etc/sudoers.d"), run=subprocess.run):
  """Root-only deployment step; allow one bounded read, not arbitrary commands."""
  if not hasattr(os, "geteuid") or os.geteuid() != 0:
    raise PermissionError("GPU reader setup requires root")
  if account is None:
    result = run(["/usr/bin/systemctl", "show", "--property=User", "--value", "cluster-hdmi.service"],
                 capture_output=True, text=True, timeout=SENSOR.gpu_setup_timeout_s, check=True)
    account = result.stdout.strip()
  if not account or account == "root":
    return
  if re.fullmatch(r"[a-z_][a-z0-9_-]*\$?", account) is None:
    raise ValueError("Invalid receiver service account")
  directory = Path(directory)
  if directory.is_symlink() or not directory.is_dir():
    raise OSError("GPU reader sudoers directory is unavailable or unsafe")
  info = directory.stat()
  if os.name == "posix" and (info.st_uid != 0 or info.st_mode & 0o022):
    raise PermissionError("GPU reader sudoers directory must be root-owned and protected")
  target = directory / "cluster-gpu-status"
  if target.is_symlink() or (target.exists() and not target.is_file()):
    raise OSError("GPU reader rule path is unsafe")
  if target.exists() and not target.read_text(encoding="ascii").startswith(SENSOR.gpu_rule_marker):
    raise OSError("GPU reader rule is not managed by cluster; keeping the existing file")
  rule = (SENSOR.gpu_rule_marker + f"{account} ALL=(root) NOPASSWD: "
          + f"/usr/bin/head -c {SENSOR.max_bytes + 1} -- /sys/kernel/debug/pvr/status\n")
  temporary = None
  try:
    # Dotted files are ignored by sudo's includedir. Validate before publishing
    # an atomic, root-owned 0440 rule in the same protected directory.
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", newline="\n", prefix=".cluster-gpu-",
                                     dir=directory, delete=False) as stream:
      temporary = Path(stream.name)
      stream.write(rule)
    if os.name == "posix":
      os.chown(temporary, 0, 0)
      os.chmod(temporary, 0o440)
    result = run(["/usr/sbin/visudo", "-c", "-f", str(temporary)], capture_output=True, text=True, timeout=SENSOR.gpu_setup_timeout_s, check=False)
    if result.returncode != 0:
      raise RuntimeError("visudo rejected the GPU reader rule")
    os.replace(temporary, target)
    print(f"[CLUSTER_GPU_ACCESS] Installed a bounded, read-only GPU statistics rule for {account}.")
  finally:
    if temporary is not None and temporary.exists():
      temporary.unlink()


if __name__ == "__main__":
  args = sys.argv[1:]
  if not args or args[0] != "--install-gpu-access" or len(args) > 2:
    raise SystemExit("Usage: sudo python3 touch_status.py --install-gpu-access [service-account]")
  try:
    install_gpu_access(args[1] if len(args) == 2 else None)
  except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
    print(f"[CLUSTER_GPU_ACCESS] GPU usage will be unavailable: {error}", file=sys.stderr)
    raise SystemExit(1) from None

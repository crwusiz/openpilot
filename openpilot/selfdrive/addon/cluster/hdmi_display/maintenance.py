"""Fixed C4 maintenance jobs requested by the connected Orange Pi cluster."""
import asyncio
from collections import OrderedDict
import ipaddress
import logging
import os
from pathlib import Path
import re
import signal
import time
import uuid
from types import SimpleNamespace

from openpilot.common.log_paths import CLUSTER_PULL_STATE, current_boot_id, read_cluster_pull_state
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.receiver_build import package_digest
from openpilot.selfdrive.addon.cluster.hdmi_display.route_log_upload import current_route_log_targets

LOG = logging.getLogger(__name__)
ACTION = SimpleNamespace(
  path="/api/cluster/actions",
  max_output_bytes=64 * 1024,
  park_upload="park_upload_logs",
  segment_upload="upload_segments",
)
ACTION.park_actions = (ACTION.park_upload, ACTION.segment_upload)


def car_is_parked():
  from openpilot.cereal import messaging
  from opendbc.car import structs

  socket = messaging.sub_sock("carState", timeout=200, conflate=True)
  event = messaging.recv_one(socket)
  return (
    event is not None and event.valid and event.which() == "carState"
    and 0 <= time.monotonic() - event.logMonoTime / 1e9 <= 0.5
    and event.carState.gearShifter == structs.CarState.GearShifter.park
  )


def request_device_reboot():
  from openpilot.common.params import Params

  params = Params()
  params.put_bool("DoReboot", True, block=True)
  if not params.get_bool("DoReboot"):
    raise OSError("C4 device reboot request was not persisted")


def device_reboot_pending():
  from openpilot.common.params import Params

  return Params().get_bool("DoReboot")


def reboot_block_reason():
  from openpilot.cereal import messaging

  def fresh_state(service, timeout, max_age):
    event = messaging.recv_one(messaging.sub_sock(service, timeout=timeout, conflate=True))
    if event is not None and event.valid and event.which() == service and 0 <= time.monotonic() - event.logMonoTime / 1e9 <= max_age:
      return getattr(event, service)
    return None

  device = fresh_state("deviceState", 1500, 1.5)
  if device is not None:
    if not device.started:
      return None
    controls = fresh_state("selfdriveState", 300, 0.5)
    if controls is not None:
      return "controls_engaged" if controls.enabled else None
  return "drive_state_unavailable"


async def run_command(command, budget_s, on_output=None):
  env = {key: value for key, value in os.environ.items() if key not in ("TMUX", "TMUX_PANE")}
  process = await asyncio.create_subprocess_exec(
    *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.STDOUT, start_new_session=True, env=env,
  )
  output = bytearray()

  async def read():
    while chunk := await process.stdout.read(4096):
      output.extend(chunk)
      del output[:-ACTION.max_output_bytes]
      if on_output:
        on_output(output)
    return await process.wait(), output.decode("utf-8", errors="replace")

  try:
    return await asyncio.wait_for(read(), budget_s)
  finally:
    if process.returncode is None:
      # Stop shell children too so a retry cannot overlap a previous job.
      def stop(sig):
        try:
          if os.name == "posix":
            os.killpg(process.pid, sig)
          elif sig == signal.SIGTERM:
            process.terminate()
          else:
            process.kill()
        except ProcessLookupError:
          pass
      stop(signal.SIGTERM)
      try:
        await asyncio.wait_for(process.wait(), 3.0)
      except TimeoutError:
        stop(signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
        await process.wait()


class ClusterActions:
  def __init__(self, scripts="/data/openpilot/scripts", runner=run_command,
               commit_file="/data/params/d/CommitCompare", package_reader=None,
               log_file="/data/log/cluster_debug.log", park_check=car_is_parked, segment_targets=current_route_log_targets,
               pull_state=CLUSTER_PULL_STATE, boot_id=current_boot_id, reboot=request_device_reboot, reboot_check=reboot_block_reason):
    self.scripts = Path(scripts)
    self.log_file = Path(log_file)
    self.park_check = park_check
    self.segment_targets = segment_targets
    self.runner = runner
    self.jobs = OrderedDict()
    self.active = None
    self.tasks = set()
    self.commit_file = Path(commit_file)
    self.checks = {}
    self.pull_state = Path(pull_state)
    self.boot_id = boot_id
    self.reboot = reboot
    self.reboot_check = reboot_check
    package = self.scripts.parent / "openpilot/selfdrive/addon/cluster/hdmi_display/orange_pi"
    self.package_reader = package_reader or (lambda: package_digest(package))

  def _public(self, job):
    return {**self.checks.get(job["owner"], {}), **{key: value for key, value in job.items() if key != "owner"}}

  def status(self, owner, connected_peer):
    if owner is None:
      raise PermissionError("Connected Orange Pi required")
    for job in reversed(self.jobs.values()):
      if job["owner"] == owner:
        return self._public(job)
    if owner != connected_peer:
      raise PermissionError("Connected Orange Pi required")
    return {"state": "idle"}

  def submit(self, action, owner, request_id, connected_peer):
    owner = str(ipaddress.IPv4Address(owner))
    if action not in ("pi_update", "commit_check", "git_pull", *ACTION.park_actions):
      raise ValueError("Unknown cluster action")
    if not isinstance(request_id, str) or re.fullmatch(r"[a-f0-9]{32}", request_id) is None:
      raise ValueError("Invalid action request ID")
    # Repeating a request after a lost HTTP reply never starts a second job,
    # even if Pi deployment has already disconnected its video connection.
    for job in self.jobs.values():
      if job["owner"] == owner and job["request_id"] == request_id:
        if job["action"] != action:
          raise ValueError("Action request ID was already used")
        return self._public(job)
    if owner != connected_peer:
      raise PermissionError("Connected Orange Pi required")
    if self.active is not None:
      raise RuntimeError("A cluster maintenance job is already running")
    if action == "git_pull" and not self.checks.get(owner, {}).get("update_available"):
      raise ValueError("Check commits before requesting Git Pull")
    if action in ("commit_check", "git_pull"):
      self.checks[owner] = {**self.checks.get(owner, {}), "update_available": False, "commit_state": "checking"}
    if action == "commit_check":
      self.checks[owner].pop("commit_compare", None)
    job = {"job_id": uuid.uuid4().hex, "request_id": request_id, "owner": owner,
           "action": action, "state": "running", "message": ""}
    if action == "git_pull":
      job["phase"] = "git_pull"
    self.jobs[job["job_id"]] = job
    while len(self.jobs) > 8:
      self.jobs.popitem(last=False)
    self.active = job["job_id"]
    task = asyncio.create_task(self._run(job))
    self.tasks.add(task)
    task.add_done_callback(self.tasks.discard)
    return self._public(job)

  def _save_pull_stage(self, boot, owner, target, stage):
    temporary = self.pull_state.with_suffix(".tmp")
    temporary.write_text(f"{boot} {owner} {target} {stage}\n", encoding="ascii")
    temporary.replace(self.pull_state)

  async def _git_pull(self, job):
    owner = job["owner"]
    check = self.checks[owner]
    target = check["commit_compare"].split('"')[3]
    boot = self.boot_id()
    if reason := await asyncio.to_thread(self.reboot_check):
      job.update(state="failed", reason=reason, message="Check driving state before updating C4")
      return

    # A Pi/SSH failure can leave a fully synchronized checkout. Resume at the
    # Pi only if that exact revision and its tracked worktree are still intact.
    pending = read_cluster_pull_state(self.pull_state)
    resume = False
    if pending == [boot, owner, target, "pi"]:
      git = ["git", "-C", str(self.scripts.parent)]
      code, head = await self.runner([*git, "rev-parse", "--verify", "HEAD"], 10.0)
      if code == 0 and head.strip() == target:
        code, _ = await self.runner([*git, "diff", "--quiet", "--ignore-submodules=none", "HEAD", "--"], 30.0)
        resume = code == 0
    if not resume:
      self._save_pull_stage(boot, owner, target, "pull")
      code, output = await self.runner(["bash", str(self.scripts / "gitpull.sh"), "--prepare-only"], 900.0)
      ready = re.search(r"^CLUSTER_GIT_READY=([0-9a-f]{40})\r?$", output, re.MULTILINE)
      if code or not ready:
        raise RuntimeError(f"Git checkout failed (exit {code}): {output[-2048:]}")
      target = ready[1]
      self._save_pull_stage(boot, owner, target, "pi")
      check.update(commit_compare=f'"{target}" == "{target}"', current_commit=target)
    job["phase"] = "pi_check"

    def pi_progress(output_tail):
      if b"CLUSTER_PI_SYNC=updating\n" in output_tail:
        job["phase"] = "pi_update"

    # Run the helper from the updated checkout. Its success marker means the
    # receiver was current or its update finished and the reboot was accepted.
    code, output = await self.runner(["bash", str(self.scripts / "pi_update.sh"), owner, "--sync-before-c4-reboot"],
                                     900.0, pi_progress)
    if code or "CLUSTER_PI_SYNC=ready" not in output.splitlines():
      raise RuntimeError(f"Pi synchronization failed (exit {code}): {output[-2048:]}")

    job["phase"] = "c4_reboot"
    if reason := await asyncio.to_thread(self.reboot_check):
      job.update(state="failed", reason=reason, message="Check driving state before rebooting C4")
      return
    self._save_pull_stage(boot, owner, target, "reboot")
    try:
      self.reboot()
    except Exception:
      self._save_pull_stage(boot, owner, target, "pi")
      raise
    check.update(update_available=False, retry_pending=False, commit_state="current", current_commit=target)
    job.update(state="succeeded", message="C4 device reboot requested")

  async def _run(self, job):
    action = job["action"]
    script = self.scripts / {"pi_update": "pi_update.sh", ACTION.park_upload: "log_upload.sh", ACTION.segment_upload: "realdata_upload.sh",
                             "commit_check": "commit_compare.sh", "git_pull": "gitpull.sh"}[action]
    args = []
    budget = {"pi_update": 900.0, "commit_check": 20.0, ACTION.segment_upload: 3600.0}.get(action, 240.0)
    if action == "pi_update":
      args.append(job["owner"])
    elif action == ACTION.park_upload:
      args.append(str(self.log_file))
    LOG.info("[CLUSTER_TOUCH_ACTION] action=%s job=%s state=running", action, job["job_id"])
    try:
      if action == "git_pull":
        await self._git_pull(job)
        return
      if action == "commit_check":
        try:
          digest = await asyncio.to_thread(self.package_reader)
          self.checks[job["owner"]]["c4_pi_sha256"] = digest
        except (OSError, UnicodeError, ValueError):
          self.checks[job["owner"]].pop("c4_pi_sha256", None)
          LOG.warning("C4 receiver package version unavailable", exc_info=True)
      if not script.is_file():
        job.update(state="failed", message="Required script is missing")
        return
      if action in ACTION.park_actions and not await asyncio.to_thread(self.park_check):
        job.update(state="failed", reason="park_required", message="Shift into Park to upload logs")
        return
      if action == ACTION.segment_upload:
        try:
          targets, open_segments = await asyncio.to_thread(self.segment_targets)
        except ValueError:
          job.update(state="failed", reason="no_current_route", message="Current drive route is unavailable")
          return
        if not targets:
          job.update(state="failed", reason="no_closed_segments", message="No completed log segments for this drive yet")
          return
        args.extend(("--logs-only", *map(str, targets)))
      code, output = await self.runner(["bash", str(script), *args], budget)
      if action == ACTION.segment_upload:
        if code == 0 and open_segments:
          job.update(state="warning", reason="open_segment_skipped", message="Completed logs uploaded; recording segment omitted")
        elif code == 0:
          job.update(state="succeeded", message="Current drive segment logs uploaded")
        elif code == 2:
          job.update(state="warning", reason="partial_upload", message="Some segment log files could not be uploaded")
        else:
          job.update(state="failed", reason="upload_failed", message="Segment log upload failed")
        if code != 0:
          LOG.warning("[CLUSTER_TOUCH_ACTION] action=%s job=%s exit=%s output_tail=%s", action, job["job_id"], code, output[-4096:])
        return
      if code != 0:
        job.update(state="failed", message=f"Command failed (exit {code}); check C4 dashboard logs")
        LOG.warning("[CLUSTER_TOUCH_ACTION] action=%s job=%s exit=%s output_tail=%s", action, job["job_id"], code, output[-4096:])
      elif action == ACTION.park_upload:
        if "CLUSTER_LOG_WARNING:" in output:
          job.update(state="warning", message="Cluster log uploaded; some diagnostic logs need collection/upload retry")
        elif "CLUSTER_PI_LOG_WARNING:" in output:
          job.update(state="warning", reason="pi_log_warning", message="C4 log uploaded; Pi log needs collection/upload retry")
        else:
          job.update(state="succeeded", message="Cluster log upload completed")
      elif action == "commit_check":
        comparison = self.commit_file.read_text(encoding="ascii").strip()
        match = re.fullmatch(r'"([a-f0-9]{7,40})" (==|!=) "([a-f0-9]{7,40})"', comparison)
        if match is None or (match[1] == match[3]) != (match[2] == "=="):
          job.update(state="failed", message="Invalid commit comparison; check again")
        else:
          pending = read_cluster_pull_state(self.pull_state)
          # Fetch can discover a newer upstream after the commit check, then
          # fail after resetting HEAD. An unfinished pull must still be retryable.
          retry = (len(pending) == 4 and pending[1] == job["owner"] and pending[0] == self.boot_id()
                   and (pending[3] == "pull" or pending[2] == match[3] and pending[3] in ("pi", "reboot")))
          if retry and pending[3] == "reboot":
            # Recover a dashboard interruption between writing the log-reset
            # marker and persisting DoReboot, while ignoring an accepted reboot.
            retry = not await asyncio.to_thread(device_reboot_pending)
            if retry:
              self._save_pull_stage(pending[0], job["owner"], match[3], "pi")
          available = match[2] == "!=" or retry
          self.checks[job["owner"]].update(update_available=available, retry_pending=retry, commit_compare=comparison,
                                           current_commit=match[1], commit_state="available" if available else "current")
          job.update(state="succeeded", message="Commit check completed")
      else:
        unchanged = "CLUSTER_PI_UNCHANGED" in output
        job.update(state="succeeded", unchanged=unchanged,
                   message="Pi already up to date" if unchanged else "Pi reboot scheduled")
    except TimeoutError:
      job.update(state="failed", message="Operation timed out")
    except asyncio.CancelledError:
      job.update(state="failed", message="Operation interrupted")
      raise
    except Exception:
      LOG.exception("[CLUSTER_TOUCH_ACTION] action=%s job=%s", action, job["job_id"])
      job.update(state="failed", message="Operation could not be started")
    finally:
      if action == "git_pull" and job["state"] != "succeeded":
        phase = job["phase"]
        reason = {"git_pull": "git_pull_failed", "c4_reboot": "c4_reboot_failed"}.get(phase, "pi_sync_failed")
        job.setdefault("reason", reason)
        self.checks[job["owner"]].update(update_available=True, retry_pending=True, commit_state="available")
      if action == "commit_check" and job["state"] != "succeeded":
        self.checks[job["owner"]].update(update_available=False, commit_state="failed")
      self.active = None
      LOG.info("[CLUSTER_TOUCH_ACTION] action=%s job=%s state=%s", action, job["job_id"], job["state"])

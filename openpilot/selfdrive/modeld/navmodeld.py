"""One-shot C4 boot preparation, after the base build and before manager starts any driving processes."""
from dataclasses import dataclass
import errno
from pathlib import Path
import shutil
import subprocess
import time

from openpilot.common.spinner import Spinner
from openpilot.selfdrive.modeld.helpers import chestnut_compiled, chestnut_present
from openpilot.selfdrive.modeld.nav_model_status import BUILD_ERRORS, preparation_label
from openpilot.selfdrive.modeld.prepare_nav_model import DEFAULT_OUTPUT, ONNX_SIZE, InvalidSource, prepare_nav_model


@dataclass(frozen=True, slots=True)
class PrepConfig:
  enumerate_s: float = 10.
  retry_delay_s: float = 1.
  timeout_s: float = 900.
  check_s: float = 0.2
  heartbeat_s: float = 5.
  reserve_bytes: int = 5 * 1024**3
  reserve_fraction: float = 0.1


PREP = PrepConfig()
PREP_SOURCES = {"checking": "local", "restoring": "saved", "recovering": "previous", "source": "onnx"}


class Pending(Exception):
  """Skip this build and allow normal startup to continue."""


def compiler_error(exc: subprocess.CalledProcessError) -> str:
  # Do not put command lines, filesystem paths or raw tracebacks in driving logs.
  if exc.returncode < 0:
    return "signal"
  tail = str(exc.stderr or "").lower()
  if "no space left on device" in tail:
    return "space"
  if any(s in tail for s in ("out of memory", "memoryerror", "cannot allocate memory")):
    return "memory"
  if "assertionerror" in tail:
    return "assertion"
  if any(s in tail for s in ("runtimeerror: libusb_", "pcie link not up", "bulk in short read", "tlp error after retries")):
    return "usb"
  if "timeouterror" in tail or "operation timed out" in tail:
    return "timeout"
  return "exit"


def report(params, state: str, elapsed: int | None = None) -> None:
  # Keep terminal states as plain strings for the existing ATC log.
  value = state if elapsed is None else f"{state}:{elapsed}"
  params.put("NavModelPrepState", value, block=True)
  print(f"[N16] {preparation_label(value, False)}", flush=True)


class Preparation:
  def __init__(self, params, *, manual=False):
    self.params = params
    self.manual = manual
    self.korean = str(params.get("LanguageSetting")).removeprefix("main_") == "ko"
    self.spinner: Spinner | None = None
    self.state = ""
    self.info: dict[str, str | int | bool] = {}
    self.started = time.monotonic()
    self.next_check = self.next_report = 0.

  def _show(self, stage: str) -> None:
    now = time.monotonic()
    if stage != self.state or now >= self.next_report:
      elapsed = int(now - self.started)
      report(self.params, stage, elapsed)
      if self.spinner is not None:
        self.spinner.update("N16 " + preparation_label(f"{stage}:{elapsed}", self.korean))
      self.state = stage
      self.next_report = now + PREP.heartbeat_s

  def _begin_build(self) -> None:
    if not self.manual and self.spinner is None:
      self.spinner = Spinner()
    if not chestnut_compiled():
      raise Pending("stock_models")
    disk = shutil.disk_usage(DEFAULT_OUTPUT.parent)
    if disk.free - ONNX_SIZE < max(PREP.reserve_bytes, disk.total * PREP.reserve_fraction):
      raise Pending("space")

  def check(self, stage: str) -> None:
    now = time.monotonic()
    if stage == self.state and now < self.next_check:
      return
    if now - self.started >= PREP.timeout_s:
      raise Pending("timeout")
    if self.manual and (self.params.get_bool("ChestnutLoading") or self.params.get_bool("ChestnutActive")):
      raise Pending("busy")
    if not self.params.get_bool("NavigationEnabled"):
      raise Pending("disabled")
    if stage in PREP_SOURCES:
      self.info["prep_source"] = PREP_SOURCES[stage]
    if stage == "source" and self.state != stage:
      self._begin_build()
    if stage == "compiling" and self.state == "source":
      # A USB cable can be detected before the Chestnut finishes enumeration.
      deadline = now + PREP.enumerate_s
      while not chestnut_present():
        self._show("connecting")
        if not self.params.get_bool("NavigationEnabled"):
          raise Pending("disabled")
        now = time.monotonic()
        if now - self.started >= PREP.timeout_s:
          raise Pending("timeout")
        if now >= deadline:
          raise Pending("chestnut")
        time.sleep(0.1)
    elif stage in ("compiling", "testing") and not chestnut_present():
      raise Pending("chestnut")
    self.next_check = time.monotonic() + PREP.check_s
    self._show(stage)

  def _prepare(self, onnx: Path | None) -> Path:
    # Only boot owns the GPU. A fresh compiler may recover a transient USB reset.
    # Both attempts share the same deadline, and each uses a fresh temporary output.
    while True:
      try:
        return prepare_nav_model(onnx, progress=self.check)
      except subprocess.CalledProcessError as exc:
        reason = compiler_error(exc)
        self.info.update(prep_error=reason, prep_code=abs(exc.returncode))
        if reason not in ("usb", "timeout") or not self._can_retry():
          raise
      except Pending as exc:
        if str(exc) != "chestnut" or not self._can_retry():
          raise
        self.info["prep_error"] = "usb"
      self.info["prep_retry"] = True
      self._show("retrying")
      time.sleep(PREP.retry_delay_s)

  def _can_retry(self) -> bool:
    return (not self.manual and not self.info.get("prep_retry") and self.state in ("compiling", "testing")
            and time.monotonic() - self.started + PREP.retry_delay_s < PREP.timeout_s and self.params.get_bool("NavigationEnabled"))

  def _finish(self, state: str) -> None:
    try:
      self.params.put("NavModelPrepInfo", self.info, block=True)
    except Exception as exc:
      # Optional telemetry must not override the model's actual readiness.
      print(f"[N16] Cannot save boot diagnostics ({type(exc).__name__})", flush=True)
    report(self.params, state)

  def attempt(self, onnx: Path | None = None) -> Path | None:
    try:
      path = self._prepare(onnx)
      self._finish("prepared")
      return path
    except Pending as exc:
      self._finish(str(exc))
    except BlockingIOError:
      report(self.params, "busy")
    except InvalidSource as exc:
      print(f"[N16] {exc}", flush=True)
      self._finish("source_invalid")
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
      print(f"[N16] {self.state} failed ({exc})", flush=True)
      if isinstance(exc, OSError):
        self.info.update(prep_error="space" if exc.errno == errno.ENOSPC else "io", prep_code=exc.errno or 0)
      elif not isinstance(exc, subprocess.CalledProcessError):
        self.info.pop("prep_code", None)
        self.info["prep_error"] = "invalid" if isinstance(exc, ValueError) else "runtime"
      self._finish("space" if self.info.get("prep_error") == "space" else BUILD_ERRORS.get(self.state, "failed"))
    except KeyboardInterrupt:
      self._finish("interrupted")
      raise
    finally:
      if self.spinner is not None:
        self.spinner.close()
    return None


def prepare_at_boot(params) -> None:
  if params.get_bool("NavigationEnabled"):
    try:
      Preparation(params).attempt()
    except Exception:
      # An optional model must never prevent the rest of manager from starting.
      from openpilot.common.swaglog import cloudlog
      cloudlog.exception("N16 boot preparation failed")


def prepare_from_terminal(onnx: Path | None) -> None:
  from openpilot.common.params import Params
  if not Path("/AGNOS").is_file():
    raise SystemExit("Run on C4 with a powered Chestnut, or use --verify to check the ONNX")
  params = Params()
  if not params.get_bool("NavigationEnabled"):
    raise SystemExit("Enable Navigation and reboot")
  # A boot-time terminal follows the existing job. Never compile alongside an active GPU model.
  state = params.get("NavModelPrepState") or ""
  if ":" in state or params.get_bool("ChestnutLoading") or params.get_bool("ChestnutActive"):
    previous = None
    deadline = time.monotonic() + PREP.timeout_s
    while True:
      if state != previous:
        print(f"[N16] {preparation_label(state, False)}", flush=True)
        previous = state
      if ":" not in state and not params.get_bool("ChestnutLoading"):
        if state in ("prepared", "ready"):
          return
        raise SystemExit(1)
      if time.monotonic() >= deadline:
        raise SystemExit("Timed out waiting for N16 preparation")
      time.sleep(0.5)
      state = params.get("NavModelPrepState") or ""
  path = Preparation(params, manual=True).attempt(onnx)
  if path is None:
    raise SystemExit(1)
  print(f"[N16] Prepared {path}", flush=True)

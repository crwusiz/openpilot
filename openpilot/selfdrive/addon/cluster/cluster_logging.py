from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import faulthandler
import os
from pathlib import Path
import signal
import sys
import threading
import time
import traceback
from typing import BinaryIO, TextIO


@dataclass(frozen=True, slots=True)
class LogTimeConfig:
  record: str = "%Y-%m-%d %H:%M:%S"
  clock: str = "%H:%M:%S"


LOG_TIME = LogTimeConfig()


@dataclass(frozen=True, slots=True)
class DebugConfig:
  path: str = "/data/log/cluster_debug.log"
  console_tags: frozenset[str] = frozenset({
    "[CLUSTER_START]", "[CLUSTER_MODE]", "[CLUSTER_MAIN]", "[CLUSTER_EXIT]", "[CLUSTER_RESTART]",
    "[CLUSTER_PROCESS_START]", "[CLUSTER_USB_H264_STAGE]", "[CLUSTER_USB_H264_ENCODER]",
  })
  console_suffixes: tuple[str, ...] = ("_ERROR]", "_WARN]", "_SUCCESS]")


DEBUG = DebugConfig()


@dataclass(frozen=True, slots=True)
class CrashConfig:
  path: str = "/data/log/cluster_crash.log"
  max_file_bytes: int = 256 * 1024
  max_record_bytes: int = 64 * 1024
  max_console_bytes: int = 8 * 1024
  max_summary_bytes: int = 1024
  max_heading_bytes: int = 1024
  truncation_marker: bytes = b"\n[Earlier traceback lines truncated]\n"
  shutdown_stages: frozenset[str] = frozenset({
    "launcher_finalize_begin", "launcher_finalize_end", "network_close_begin", "network_close_end",
    "native_stream_stop_begin", "native_stream_stop_end", "models_close_begin", "models_close_end",
  })


CRASH = CrashConfig()

CameraLogger = Callable[[str], None]

_log_lock = threading.Lock()
_log_handle: TextIO | None = None
_camera_logger: CameraLogger | None = None
_crash_lock = threading.Lock()
_crash_handle: BinaryIO | None = None
_fault_handler_enabled: bool = False


def console_log(message):
  """Flush diagnostics even when disk logging or swaglog is unavailable."""
  message = str(message).rstrip() + "\n"
  try:
    sys.stderr.write(message)
    sys.stderr.flush()
  except (OSError, ValueError, UnicodeError, AttributeError):
    try:
      os.write(2, message.encode("utf-8", errors="replace"))
    except OSError:
      pass


def _bounded_text(text: str, limit: int) -> str:
  if limit <= 0:
    return ""
  encoded = text.encode("utf-8", errors="replace")
  if len(encoded) <= limit:
    return text
  if limit <= len(CRASH.truncation_marker):
    return encoded[-limit:].decode("utf-8", errors="ignore")
  heading_size = min(CRASH.max_heading_bytes, limit // 4, limit - len(CRASH.truncation_marker) - 1)
  heading = encoded[:heading_size].partition(b"\n")[0]
  prefix = heading + CRASH.truncation_marker
  return prefix.decode("utf-8", errors="ignore") + encoded[-(limit - len(prefix)):].decode("utf-8", errors="ignore")


def _close_crash_log_unlocked():
  global _crash_handle, _fault_handler_enabled
  if _fault_handler_enabled:
    faulthandler.disable()
    _fault_handler_enabled = False
  handle = _crash_handle
  _crash_handle = None
  if handle is not None:
    with suppress(OSError):
      handle.close()


def _write_crash_record(record):
  """Keep two bounded files; faulthandler also writes to the active descriptor."""
  global _crash_handle, _fault_handler_enabled
  payload = _bounded_text(record, CRASH.max_record_bytes).encode("utf-8", errors="replace")
  with _crash_lock:
    try:
      path = Path(CRASH.path)
      if path.exists() and path.stat().st_size + len(payload) > CRASH.max_file_bytes:
        _close_crash_log_unlocked()
        path.replace(path.with_name(path.name + ".1"))
      handle = _crash_handle
      if handle is None:
        handle = path.open("ab", buffering=0)
        _crash_handle = handle
        try:
          faulthandler.enable(file=handle, all_threads=True)
          _fault_handler_enabled = True
        except (OSError, RuntimeError):
          pass
      handle.write(payload)
    except OSError:
      _close_crash_log_unlocked()


def initialize_crash_log():
  # Standard-library only: capture failures before core/native imports and the
  # process-local native-pool bootstrap. A normal exec closes this descriptor.
  record = (f"[{time.strftime(LOG_TIME.record)}] [CLUSTER_PROCESS_START] pid={os.getpid()} "
            + f"native_bootstrap={os.environ.get('CLUSTER_NATIVE_BOOTSTRAP', '0')}\n")
  console_log(record)
  _write_crash_record(record)


def record_shutdown_stage(stage):
  """Keep fixed teardown breadcrumbs beside fatal output across later starts."""
  if stage not in CRASH.shutdown_stages:
    raise ValueError("Unknown cluster shutdown stage")
  _write_crash_record(f"[{time.strftime(LOG_TIME.record)}] [CLUSTER_SHUTDOWN_STAGE] "
                      + f"pid={os.getpid()} mono={time.monotonic():.6f} stage={stage}\n")


def record_crash(error, stage):
  trace = traceback.TracebackException.from_exception(error)
  detail = "".join(trace.format())
  record = f"[{time.strftime(LOG_TIME.record)}] [CLUSTER_CRASH] stage={stage} pid={os.getpid()}\n{detail}"
  console_log(_bounded_text(record, CRASH.max_record_bytes))
  _write_crash_record(record)
  # Keep performance logs compact. The separate crash upload retains the stack.
  description = " ".join(_bounded_text(str(trace), CRASH.max_summary_bytes).splitlines())
  flog(f"[CLUSTER_CRASH] stage={stage} pid={os.getpid()} | {type(error).__name__}: {description}"
       + f" | crash_log={CRASH.path}")


def _failure_for_pid(pid: int) -> str:
  history = ""
  for filename in (CRASH.path + ".1", CRASH.path):
    try:
      with open(filename, "rb") as handle:
        handle.seek(max(0, os.fstat(handle.fileno()).st_size - CRASH.max_file_bytes))
        history += handle.read(CRASH.max_file_bytes).decode("utf-8", errors="replace")
    except OSError:
      continue
  marker = f"[CLUSTER_PROCESS_START] pid={pid} "
  start = history.rfind(marker)
  if start < 0:
    return ""
  session = history[start + len(marker):].split("[CLUSTER_PROCESS_START]", 1)[0]
  failure = max(session.rfind("[CLUSTER_CRASH]"), session.rfind("Fatal Python error:"))
  return _bounded_text(session[failure:].rstrip(), CRASH.max_console_bytes) if failure >= 0 else ""


def record_process_exit(pid: int, exit_code: int, expected_stop: bool = False) -> None:
  """Parent-side reporting also covers abort/segfault/SIGKILL without Python."""
  if exit_code < 0:
    try:
      reason = signal.Signals(-exit_code).name
    except ValueError:
      reason = f"signal_{-exit_code}"
  else:
    reason = "normal_exit" if exit_code == 0 else "error_exit"
  summary = (f"[CLUSTER_PROCESS_EXIT] pid={pid} exit_code={exit_code} reason={reason} "
             + f"manager_stop={int(expected_stop)} logs={DEBUG.path},{CRASH.path}")
  console_log(summary)
  abnormal = exit_code != 0 and not (expected_stop and exit_code in (-signal.SIGINT, -signal.SIGTERM))
  record = f"[{time.strftime(LOG_TIME.record)}] {summary}\n"
  if abnormal:
    record += f"[CLUSTER_CRASH] stage=process exit | pid={pid} exit_code={exit_code} reason={reason}\n"
    failure = _failure_for_pid(pid)
    # Python exceptions were already printed by the child. Native fatal stacks
    # went directly to its persistent faulthandler descriptor; print them now.
    if "Fatal Python error:" in failure:
      console_log(failure)
  # Do not call _write_crash_record in the manager: that installs faulthandler
  # for the *current* process. Its persistent handler belongs only to the child.
  # The stack is already in the crash file. Append only exit metadata to each
  # log, independently, so a missing path does not hide the reason elsewhere.
  for filename, lock in ((CRASH.path, _crash_lock), (DEBUG.path, _log_lock)):
    try:
      path = Path(filename)
      # Native stack output can end mid-line; separate the manager's record.
      payload = (("\n" if filename == CRASH.path else "") + record).encode("utf-8", errors="replace")
      with lock:
        if filename == CRASH.path and path.exists() and path.stat().st_size + len(payload) > CRASH.max_file_bytes:
          path.replace(path.with_name(path.name + ".1"))
        with path.open("ab", buffering=0) as handle:
          handle.write(payload)
    except OSError:
      pass


def close_crash_log():
  with _crash_lock:
    _close_crash_log_unlocked()


def _close_log_unlocked():
  global _log_handle
  handle = _log_handle
  _log_handle = None
  if handle is not None:
    with suppress(OSError):
      handle.close()


def initialize_log(camera_logger: CameraLogger | None = None) -> None:
  global _log_handle, _camera_logger
  with _log_lock:
    _camera_logger = camera_logger
    try:
      _close_log_unlocked()
      handle = open(DEBUG.path, "w", buffering=1, encoding="utf-8", errors="backslashreplace")
      _log_handle = handle
      handle.write(f"=== Cluster Session Started at {time.strftime(LOG_TIME.record)} ===\n")
    except OSError:
      _close_log_unlocked()


def flog(msg: str) -> None:
  global _log_handle
  line = f"[{time.strftime(LOG_TIME.clock)}] {msg}"
  tag = msg.partition("]")[0] + "]"
  if tag in DEBUG.console_tags or (tag.startswith("[CLUSTER") and tag.endswith(DEBUG.console_suffixes)):
    console_log(line)
  # A restart opens a fresh debug file. Preserve the 10 s C4 and 1 s Pi
  # reports in the same logMessage stream without copying scene data.
  camera_logger = _camera_logger
  if camera_logger is not None:
    camera_line = None
    if (tag in ("[CLUSTER_H264_CONNECTED]", "[CLUSTER_H264_BITRATE]", "[CLUSTER_H264_PERF]", "[CLUSTER_H264_SEND_PERF]", "[CLUSTER_H264_WIFI]")
        or (tag == "[CLUSTER_H264_PI_PERF]" and "camera_display_fps=" in msg)):
      camera_line = line
    elif tag in ("[CLUSTER_H264_DISCONNECTED]", "[CLUSTER_H264_ERROR]"):
      # Keep only the active worker name and omit peer-provided exception text.
      fields = line.split(" | ", 2)
      if len(fields) >= 2 and fields[1] in ("phase=scene_state", "phase=network_budget", "phase=receiver_feedback", "phase=video_transport"):
        camera_line = " | ".join(fields[:2])
    if camera_line is not None:
      # An optional drive logger must not interrupt presentation or local logging.
      with suppress(Exception):
        camera_logger(camera_line)
  with _log_lock:
    try:
      handle = _log_handle
      if handle is None:
        handle = open(DEBUG.path, "a", buffering=1, encoding="utf-8", errors="backslashreplace")
        _log_handle = handle
      handle.write(line + "\n")
    except OSError:
      _close_log_unlocked()


def close_log():
  global _camera_logger
  with _log_lock:
    _camera_logger = None
    _close_log_unlocked()

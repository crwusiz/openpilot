"""Save Python crash tracebacks and trigger the community log uploader."""
import datetime
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path

from openpilot.common.basedir import BASEDIR
from openpilot.common.log_paths import LOG_PATHS
from openpilot.common.swaglog import cloudlog


@dataclass(frozen=True, slots=True)
class CrashConfig:
  log_path: Path = LOG_PATHS.log_dir / 'tmux_error.log'
  upload_flag: Path = LOG_PATHS.log_dir / 'tmux_error.log.uploaded'
  upload_script: str = os.path.join(BASEDIR, 'scripts', 'log_upload.sh')
  upload_retry_interval_s: int = 60
  upload_timeout_s: int = 120
  timestamp_format: str = '[%Y-%m-%d %H:%M:%S]'
  token_time_format: str = '%y-%m-%d-%H:%M:%S'
  token_hash_length: int = 16


CRASH = CrashConfig()

_upload_process: subprocess.Popen | None = None


def log_version(path: str | None = None) -> str | None:
  """Identify contents, so touching or replacing an unchanged log cannot resend it."""
  try:
    with open(CRASH.log_path if path is None else path, 'rb') as log_file:
      if not log_file.read(1):
        return None
      log_file.seek(0)
      return f'sha256:{hashlib.file_digest(log_file, "sha256").hexdigest()}'
  except FileNotFoundError:
    return None


def is_uploaded(version: str) -> bool:
  try:
    return CRASH.upload_flag.read_text(encoding='utf-8') == version
  except FileNotFoundError:
    return False


def upload_token(snapshot: str, version: str) -> str:
  """Retry the same NAS name even if FTP succeeded but its acknowledgement was lost."""
  with open(snapshot, encoding='utf-8', errors='replace') as log_file:
    first_line = log_file.readline().strip()
  try:
    captured_at = datetime.datetime.strptime(first_line, CRASH.timestamp_format).strftime(CRASH.token_time_format)
  except ValueError:
    captured_at = 'crash'
  return f'{captured_at}-{version.removeprefix("sha256:")[:CRASH.token_hash_length]}'


def mark_uploaded(version: str) -> None:
  # A failed/interrupted flag write must not leave a partial success marker.
  with tempfile.TemporaryDirectory(dir=CRASH.upload_flag.parent, prefix='crash-sent-') as tmp:
    flag = Path(tmp) / 'uploaded'
    flag.write_text(version, encoding='utf-8')
    os.replace(flag, CRASH.upload_flag)


def start_upload() -> None:
  """Start one nonblocking attempt; flock also excludes other crash reporters."""
  global _upload_process
  try:
    if _upload_process is not None and _upload_process.poll() is None:
      return
    version = log_version()
    if version is None or is_uploaded(version):
      return
    _upload_process = subprocess.Popen(
      ['flock', '-n', str(LOG_PATHS.crash_upload_lock), sys.executable, '-m', 'openpilot.system.crash'],
      cwd=BASEDIR, stdin=subprocess.DEVNULL, start_new_session=True,
    )
  except Exception:
    cloudlog.exception('Failed to trigger FTP upload')


def upload_pending_log() -> None:
  """Called under flock. Record success for the exact log version uploaded."""
  try:
    version = log_version()
    if version is None or is_uploaded(version):
      return
    # Upload a stable snapshot even if another process reports a new crash.
    with tempfile.TemporaryDirectory(prefix='crash-upload-') as tmp:
      snapshot = os.path.join(tmp, CRASH.log_path.name)
      shutil.copyfile(CRASH.log_path, snapshot)
      if log_version(snapshot) != version or log_version() != version:
        return
      result = subprocess.run(
        ['bash', CRASH.upload_script, snapshot],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=CRASH.upload_timeout_s,
        env={**os.environ, 'LOG_UPLOAD_PREFIX': upload_token(snapshot, version)},
      )
    if result.returncode != 0:
      cloudlog.error(f'Crash log upload failed ({result.returncode}): {result.stdout}\n{result.stderr}')
      return
    # The version in the flag prevents an old upload from marking a new crash as sent.
    if log_version() == version:
      try:
        mark_uploaded(version)
      except Exception:
        cloudlog.exception('Crash log uploaded but success marker could not be saved; retry reuses the same remote name')
        return
    cloudlog.info('Crash log upload completed')
  except Exception:
    cloudlog.exception('Failed to upload crash log')


def capture_exception() -> None:
  """Call from an exception handler; reporting failures must not hide the crash."""
  cloudlog.exception("crash")

  try:
    # Atomic replacement prevents the uploader from reading a partial traceback.
    with tempfile.TemporaryDirectory(dir=CRASH.log_path.parent, prefix='crash-save-') as tmp:
      tmp_path = Path(tmp) / CRASH.log_path.name
      now = datetime.datetime.now()
      tmp_path.write_text(now.strftime(CRASH.timestamp_format) + "\n\n" + traceback.format_exc(), encoding='utf-8')
      os.replace(tmp_path, CRASH.log_path)
  except Exception:
    cloudlog.exception("Failed to save crash log")
    return

  start_upload()


if __name__ == '__main__':
  upload_pending_log()

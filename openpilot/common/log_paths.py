from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
import logging
import math
import os
from pathlib import Path
import shutil
import tempfile
import time


@dataclass(frozen=True, slots=True)
class LogPathsConfig:
  log_dir: Path = Path('/data/log')
  cluster_pull_state: Path = Path('/data/params/.cluster-git-pull')
  boot_id: Path = Path('/proc/sys/kernel/random/boot_id')
  # Detached uploaders and the new manager must keep locking the same files across a log reset.
  crash_upload_lock: Path = Path(tempfile.gettempdir()) / 'openpilot_crash_upload.lock'
  log_upload_lock: Path = Path(tempfile.gettempdir()) / 'openpilot_log_upload.lock'


LOG_PATHS = LogPathsConfig()


@dataclass(frozen=True, slots=True)
class LogResetConfig:
  timeout_s: float = 150.0
  lock_retry_s: float = 0.1


LOG_RESET = LogResetConfig()


def current_boot_id() -> str:
  return LOG_PATHS.boot_id.read_text(encoding='ascii').strip()


def read_cluster_pull_state(path: Path) -> list[str]:
  try:
    return path.read_text(encoding='ascii').split()
  except FileNotFoundError:
    return []


def clear_log_files() -> None:
  """Start a fresh manager session, including logs that were not uploaded."""
  try:
    state = read_cluster_pull_state(LOG_PATHS.cluster_pull_state)
    if len(state) == 4 and state[0] != current_boot_id():
      # The previous boot's log producers have stopped. The full reset also
      # acquires the upload locks before removing their outboxes.
      if state[3] == 'reboot':
        clear_all_logs()
      LOG_PATHS.cluster_pull_state.unlink(missing_ok=True)
  except (OSError, RuntimeError, UnicodeError):
    logging.getLogger(__name__).exception("Post-update log reset deferred until next manager start")
    return
  for path in LOG_PATHS.log_dir.iterdir():
    if path.is_file() or path.is_symlink():
      path.unlink(missing_ok=True)


@contextmanager
def _exclusive_lock(path: Path, deadline: float, *, create: bool = True):
  # Lazy import keeps normal manager startup and its tests portable. The full
  # update reset runs on Linux, where flock is also used by the upload scripts.
  import fcntl

  flags = os.O_RDWR | (os.O_CREAT if create else 0) | getattr(os, 'O_NOFOLLOW', 0)
  try:
    descriptor = os.open(path, flags, 0o600)
  except FileNotFoundError:
    if not create:
      yield
      return
    raise
  with os.fdopen(descriptor, 'r+') as lock:
    while True:
      try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
      except OSError as error:
        if error.errno not in (errno.EACCES, errno.EAGAIN):
          raise
        if time.monotonic() >= deadline:
          raise TimeoutError(f'Active log upload did not finish before reset: {path.name}') from error
        time.sleep(LOG_RESET.lock_retry_s)
    try:
      yield
    finally:
      fcntl.flock(lock, fcntl.LOCK_UN)


def clear_all_logs(timeout: float = LOG_RESET.timeout_s) -> None:
  """Explicit successful-update reset; ordinary manager starts retain outboxes."""
  if not math.isfinite(timeout) or timeout <= 0:
    raise ValueError('Log reset timeout must be finite and greater than zero')
  log_dir = LOG_PATHS.log_dir
  if log_dir.is_symlink():
    raise RuntimeError('Refusing to clear a symlinked log directory')
  log_dir.mkdir(parents=True, exist_ok=True)
  if log_dir.resolve() != log_dir.absolute():
    raise RuntimeError('Refusing to clear logs through a symlinked parent')
  deadline = time.monotonic() + timeout
  print('Log reset: waiting for crash, log upload, and pending collection locks...', flush=True)
  with ExitStack() as locks:
    # Keep this order: the detached crash worker holds its lock while invoking
    # log_upload.sh, which then holds the shared log-upload lock.
    locks.enter_context(_exclusive_lock(LOG_PATHS.crash_upload_lock, deadline))
    locks.enter_context(_exclusive_lock(LOG_PATHS.log_upload_lock, deadline))
    outbox = log_dir / '.cluster-pi-pending'
    if outbox.is_dir() and not outbox.is_symlink():
      # Previous running script versions do not know the shared lock. Their
      # reservation/job locks still protect snapshots and collectors until done.
      locks.enter_context(_exclusive_lock(outbox / 'reservation.lock', deadline))
      for job in sorted(outbox.glob('pending.*')):
        if job.is_dir() and not job.is_symlink():
          locks.enter_context(_exclusive_lock(job / 'lock', deadline, create=False))
    entries = list(log_dir.iterdir())
    for path in entries:
      if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
      else:
        shutil.rmtree(path)
  print(f'Log reset complete: removed {len(entries)} entries; kept {log_dir} and its permissions.', flush=True)


if __name__ == '__main__':
  import argparse
  import sys

  parser = argparse.ArgumentParser(description='Clear local logs after a successful Git Pull and stopped old session.')
  parser.add_argument('--clear-all', action='store_true', required=True)
  parser.add_argument('--timeout', type=float, default=LOG_RESET.timeout_s)
  options = parser.parse_args()
  try:
    clear_all_logs(options.timeout)
  except Exception as error:
    print(f'ERROR: Log reset failed: {error}', file=sys.stderr)
    sys.exit(1)

"""One user-initiated map download shared by the MICI UI and the dashboard."""
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from openpilot.selfdrive.navigation.offline_download import DownloadError, map_path, update_map


@dataclass(frozen=True, slots=True)
class JobConfig:
  root: Path = Path('/dev/shm' if sys.platform == 'linux' else tempfile.gettempdir())
  cache_seconds: float = 0.1
  error_seconds: float = 3.
  active: frozenset[str] = frozenset(('checking', 'downloading', 'verifying', 'cancelling'))


JOB = JobConfig()
log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MapStatus:
  state: str = 'idle'
  percent: int = 0
  version: str = ''
  error: str = ''
  backup: bool = False

  @property
  def active(self) -> bool:
    return self.state in JOB.active


def _try_lock(path: Path) -> BinaryIO | None:
  """The OS releases ownership even if a process dies during a transfer."""
  lock = path.open('a+b')
  try:
    if sys.platform == 'win32':
      import msvcrt
      msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
      import fcntl
      fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except (BlockingIOError, PermissionError):
    lock.close()
    return None
  return lock


class MapJob:
  def __init__(self, can_download: Callable[[], bool] = lambda: True):
    # Only the initiating client applies its restrictions to a shared download.
    self._can_download = can_download
    directory = JOB.root / ('openpilot-korea-map' + os.getenv('OPENPILOT_PREFIX', ''))
    self._lock = directory / 'worker.lock'
    self._status = directory / 'status.json'
    self._cached = (0., MapStatus())

  def _read(self) -> tuple[int, str, int, str, bool]:
    try:
      token, state, percent, error, backup = json.loads(self._status.read_bytes())
      return int(token), str(state), int(percent), str(error), bool(backup)
    except (FileNotFoundError, TypeError, ValueError):
      return 0, 'idle', 0, '', False

  def _publish(self, token: int, state: str, percent: int = 0, error: str = '', *, backup: bool = False):
    tmp = self._status.with_suffix('.tmp')
    tmp.write_text(json.dumps((token, state, percent, error, backup)), encoding='utf-8')
    tmp.replace(self._status)
    self._cached = (0., MapStatus())

  def _local_error(self, reason: str) -> MapStatus:
    result = MapStatus('error', error=reason)
    self._cached = (time.monotonic() + JOB.error_seconds, result)
    return result

  def status(self) -> MapStatus:
    now = time.monotonic()
    expires, cached = self._cached
    if now < expires:
      return cached
    try:
      result = self._snapshot()
    except OSError:
      return self._local_error('storage')
    self._cached = (now + JOB.cache_seconds, result)
    return result

  def _snapshot(self) -> MapStatus:
    token, state, percent, error, backup = self._read()
    if state in JOB.active:
      # Ignore abandoned progress instead of reporting a perpetually running job.
      if (lock := _try_lock(self._lock)) is not None:
        with lock:
          token, state, percent, error, backup = self._read()
          if state in JOB.active:
            state, percent, backup = 'idle', 0, False
      elif self._cancel_file(token).exists():
        state = 'cancelling'
    try:
      version = time.strftime('%Y-%m-%d', time.gmtime(map_path().stat().st_mtime))
    except FileNotFoundError:
      version = ''
    return MapStatus(state, percent, version, error, backup)

  def start(self) -> bool:
    if not self._can_download():
      return False
    lock = None
    try:
      self._lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
      lock = _try_lock(self._lock)
      if lock is None:
        return False
      token = time.monotonic_ns()
      self._publish(token, 'checking')
      threading.Thread(target=self._run, args=(lock, token), daemon=True, name='korea-map').start()
      return True
    except (OSError, RuntimeError) as exc:
      if lock is not None:
        lock.close()
      self._local_error('storage' if isinstance(exc, OSError) else 'failed')
      return False

  def _cancel_file(self, token: int) -> Path:
    # A late cancellation from another process must not affect a subsequent download.
    return self._status.with_name(f'{token}.cancel')

  def cancel(self):
    try:
      token, state, _, _, _ = self._read()
      if state in JOB.active:
        self._cancel_file(token).touch()
        self._cached = (0., MapStatus())
    except OSError:
      self._local_error('storage')

  def _run(self, lock: BinaryIO, token: int):
    cancel = self._cancel_file(token)
    percent = -1
    backup = False

    def on_backup():
      nonlocal backup
      backup = True
      self._publish(token, 'checking', backup=True)

    def progress(done: int, total: int):
      nonlocal percent
      current = done * 100 // total if total > 0 else 0
      if current != percent:
        percent = current
        self._publish(token, 'verifying' if percent == 100 else 'downloading', percent, backup=backup)

    def cancelled() -> bool:
      return not self._can_download() or cancel.exists()

    try:
      with lock:
        try:
          if os.path.isfile('/AGNOS'):
            from openpilot.common.realtime import drop_realtime
            drop_realtime()
          updated = update_map(progress, cancelled, on_backup=on_backup)
          self._publish(token, 'installed' if updated else 'current', 100, backup=backup)
        except DownloadError as exc:
          self._publish(token, 'error', error=exc.reason, backup=backup)
        except Exception:
          log.exception('Korea map download failed')
          self._publish(token, 'error', error='failed', backup=backup)
        finally:
          cancel.unlink(missing_ok=True)
    except OSError:
      self._local_error('storage')

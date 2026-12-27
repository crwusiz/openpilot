"""Install a Korean Shortbread MBTiles archive on an explicit offroad request."""
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import zipfile
import zlib
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from email.utils import formatdate, parsedate_to_datetime
from http.client import HTTPException, parse_headers
from io import BufferedIOBase
from pathlib import Path


@dataclass(frozen=True, slots=True)
class DownloadConfig:
  url: str = 'https://download.geofabrik.de/asia/south-korea/south-korea-shortbread-1.0.mbtiles'
  backup_url: str = 'https://data.bbbike.org/osm/mbtiles/region/asia/south-korea/south-korea.osm.mbtiles-shortbread.zip'
  backup_member: str = 'south-korea-mbtiles-shortbread/south-korea.mbtiles'
  approx_mb: int = 483
  backup_mb: int = 254
  max_bytes: int = 1024**3
  chunk_bytes: int = 256 * 1024
  cancel_interval: float = 0.1
  connect_timeout: int = 10
  stall_timeout: int = 20
  timeout: int = 1800
  # Keep loggerd/deleter.py's free-space thresholds while staging an update.
  reserve_bytes: int = 5 * 1024**3
  reserve_percent: int = 10


DOWNLOAD = DownloadConfig()
_lock = threading.Lock()


class DownloadError(Exception):
  def __init__(self, reason: str):
    super().__init__(reason)
    self.reason = reason


class SourceUnavailable(DownloadError):
  """A provider failed before any map data was accepted."""


def map_path() -> Path:
  if os.name == 'nt':
    # The standalone dashboard also runs on Windows without the device hardware modules.
    home = Path.home() / ('.comma' + os.getenv('OPENPILOT_PREFIX', ''))
  else:
    from openpilot.common.hardware import PC
    from openpilot.common.hardware.hw import Paths
    home = Path(Paths.comma_home() if PC else '/data')
  return home / 'navigation' / 'korea.mbtiles'


def _check_cancelled(cancelled: Callable[[], bool]):
  if cancelled():
    raise DownloadError('cancelled')


def _validate(path: Path, cancelled: Callable[[], bool]):
  from openpilot.selfdrive.navigation.offline_map import SHORTBREAD, decode_tile, street_lines

  # SQLite checks its pages but not the gzip checksums of the vector tiles.
  try:
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro&immutable=1', uri=True)) as db:
      db.execute('PRAGMA trusted_schema = OFF')
      db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, SHORTBREAD.max_tile_bytes)
      if db.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
        raise DownloadError('invalid')
      metadata = dict(db.execute('SELECT name, value FROM metadata'))
      if metadata.get('name') != 'Shortbread' or metadata.get('format') != 'pbf' or metadata.get('maxzoom') != str(SHORTBREAD.zoom):
        raise DownloadError('invalid')
      # Check actual street geometry at Seoul City Hall (TMS), not just the file name.
      sample = db.execute('SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=13970 AND tile_row=10039', (SHORTBREAD.zoom,)).fetchone()
      if not sample or next(street_lines(decode_tile(sample[0])), None) is None:
        raise DownloadError('invalid')
      check_at = 0.
      for (blob,) in db.execute('SELECT tile_data FROM tiles'):
        if time.monotonic() >= check_at:
          _check_cancelled(cancelled)
          check_at = time.monotonic() + DOWNLOAD.cancel_interval
        decode_tile(blob)
  except (sqlite3.Error, ValueError, TypeError) as exc:
    raise DownloadError('invalid') from exc


def _check_space(directory: Path, size: int):
  disk = shutil.disk_usage(directory)
  if disk.free - size < max(DOWNLOAD.reserve_bytes, disk.total * DOWNLOAD.reserve_percent // 100):
    raise DownloadError('storage')


def _unpack(package: Path, partial: Path, cancelled: Callable[[], bool]):
  # Read only the known database, never extract untrusted member paths or overwrite the live map.
  try:
    with zipfile.ZipFile(package) as archive:
      info = archive.getinfo(DOWNLOAD.backup_member)
      if not 0 < info.file_size <= DOWNLOAD.max_bytes or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise DownloadError('invalid')
      _check_space(partial.parent, info.file_size)
      with archive.open(info) as src, partial.open('xb') as out:
        while chunk := src.read(DOWNLOAD.chunk_bytes):
          _check_cancelled(cancelled)
          out.write(chunk)
        # Reading to EOF checks the ZIP entry's CRC.
        if out.tell() != info.file_size:
          raise DownloadError('invalid')
        out.flush()
        os.fsync(out.fileno())
  except (zipfile.BadZipFile, KeyError, EOFError, RuntimeError, zlib.error) as exc:
    raise DownloadError('invalid') from exc


def _download(url: str, partial: Path, installed: os.stat_result | None, progress: Callable[[int, int], None],
              cancelled: Callable[[], bool]) -> int | None:
  # Use the headers and bytes from one response. Separate HEAD and GETs can see different daily builds.
  cmd = ['curl', '-q', '--proto', '=https', '--silent', '--include', '--suppress-connect-headers',
         '--connect-timeout', str(DOWNLOAD.connect_timeout), '--speed-limit', '1024', '--speed-time', str(DOWNLOAD.stall_timeout),
         '--max-time', str(DOWNLOAD.timeout), '-A', 'openpilot-navigation/1.0']
  if installed:
    cmd += ['--header', 'If-Modified-Since: ' + formatdate(installed.st_mtime, usegmt=True)]
  try:
    proc = subprocess.Popen([*cmd, url], stdout=subprocess.PIPE, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
  except OSError as exc:
    raise DownloadError('network') from exc
  with proc:
    try:
      assert isinstance(proc.stdout, BufferedIOBase)
      status = proc.stdout.readline(1024).split()
      _check_cancelled(cancelled)
      if len(status) < 2 or not status[0].startswith(b'HTTP/'):
        raise SourceUnavailable('network')
      if installed and status[1] == b'304':
        return None
      if status[1] != b'200':
        raise SourceUnavailable('forbidden' if status[1] == b'403' else 'network')
      headers = parse_headers(proc.stdout)
      total = int(headers.get('Content-Length', '0'))
      modified = int(parsedate_to_datetime(headers.get('Last-Modified', '')).timestamp())
      if not 0 < total <= DOWNLOAD.max_bytes or modified <= 0:
        raise DownloadError('invalid')
      if installed and modified <= installed.st_mtime:
        return None
      _check_space(partial.parent, total)
      progress(0, total)
      received = 0
      check_at = 0.
      with partial.open('xb') as out:
        while data := proc.stdout.read1(DOWNLOAD.chunk_bytes):
          if time.monotonic() >= check_at:
            _check_cancelled(cancelled)
            check_at = time.monotonic() + DOWNLOAD.cancel_interval
          received += len(data)
          if received > total:
            raise DownloadError('invalid')
          out.write(data)
          progress(received, total)
        if proc.wait() or received != total:
          raise DownloadError('network')
        out.flush()
        os.fsync(out.fileno())
      return modified
    except (HTTPException, ValueError, OverflowError) as exc:
      raise DownloadError('invalid') from exc
    finally:
      if proc.poll() is None:
        proc.kill()


def _fetch_update(url: str, staged: Path, target: Path, progress: Callable[[int, int], None],
                  cancelled: Callable[[], bool]) -> int | None:
  # A weekly extract can predate an installed daily build. Compare the same
  # timestamp on both providers, including servers that ignore conditional GET.
  installed = target.stat() if target.is_file() else None
  modified = _download(url, staged, installed, progress, cancelled)
  if modified is not None:
    return modified
  # A matching timestamp does not rule out corruption after installation.
  assert installed is not None
  progress(installed.st_size, installed.st_size)
  try:
    _validate(target, cancelled)
  except DownloadError as exc:
    if exc.reason != 'invalid':
      raise
    _check_cancelled(cancelled)
    return _download(url, staged, None, progress, cancelled)
  _check_cancelled(cancelled)
  return None


def update_map(progress: Callable[[int, int], None], cancelled: Callable[[], bool] = lambda: False, *,
               on_backup: Callable[[], None] = lambda: None) -> bool:
  """Blocking worker entry point. Report received/total bytes and return False if already current."""
  if not _lock.acquire(blocking=False):
    raise DownloadError('busy')
  try:
    _check_cancelled(cancelled)
    target = map_path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    partial = target.with_suffix('.mbtiles.part')
    package = target.with_suffix('.zip.part')
    partial.unlink(missing_ok=True)  # A previous worker may have lost power.
    package.unlink(missing_ok=True)
    try:
      try:
        modified = _fetch_update(DOWNLOAD.url, partial, target, progress, cancelled)
      except SourceUnavailable:
        _check_cancelled(cancelled)
        on_backup()
        modified = _fetch_update(DOWNLOAD.backup_url, package, target, progress, cancelled)
        if modified is not None:
          _check_cancelled(cancelled)
          _unpack(package, partial, cancelled)
          package.unlink()
      if modified is None:
        return False
      _check_cancelled(cancelled)
      _validate(partial, cancelled)
      os.utime(partial, (modified, modified))
      _check_cancelled(cancelled)
      partial.replace(target)
      return True
    finally:
      partial.unlink(missing_ok=True)
      package.unlink(missing_ok=True)
  except OSError as exc:
    raise DownloadError('storage') from exc
  finally:
    _lock.release()

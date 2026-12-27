import gzip
import io
import os
import sqlite3
import zipfile
from contextlib import closing
from dataclasses import dataclass
from email.utils import formatdate
from unittest.mock import MagicMock, Mock

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.navigation import offline_download as download


@dataclass(frozen=True, slots=True)
class FixtureConfig:
  modified: int = 1_790_000_000


FIXTURE = FixtureConfig()


def archive(*, other_tile: bytes = gzip.compress(b''), name: str = 'Shortbread', column: int = 13970) -> bytes:
  def field(number: int, value: bytes):
    return bytes([number * 8 + 2, len(value)]) + value

  # One two-point residential road in a small MVT streets layer.
  feature = field(2, b'\x00\x00') + b'\x18\x02' + field(4, bytes([9, 0, 0, 10, 10, 10]))
  layer = field(1, b'streets') + field(2, feature) + field(3, b'kind') + field(4, field(1, b'residential'))
  with closing(sqlite3.connect(':memory:')) as db:
    db.execute('CREATE TABLE metadata (name TEXT, value TEXT)')
    db.executemany('INSERT INTO metadata VALUES (?,?)', [('name', name), ('format', 'pbf'), ('maxzoom', '14')])
    db.execute('CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)')
    db.executemany('INSERT INTO tiles VALUES (?,?,?,?)', [(14, column, 10039, gzip.compress(field(3, layer))), (14, column + 1, 10039, other_tile)])
    return db.serialize()


@pytest.fixture
def target(tmp_path, monkeypatch):
  path = tmp_path / 'navigation' / 'korea.mbtiles'
  monkeypatch.setattr(download, 'map_path', lambda: path)
  monkeypatch.setattr(download.shutil, 'disk_usage', lambda _: stub(total=32 * 1024**3, free=6 * 1024**3 - 1))
  return path


@pytest.fixture
def respond(monkeypatch):
  def reply(payload=b'', *, status=200, modified=FIXTURE.modified, size=None, code=0):
    date = formatdate(modified, usegmt=True)
    headers = f'HTTP/2 {status}\r\nLast-Modified: {date}\r\nContent-Length: {len(payload) if size is None else size}\r\n\r\n'
    proc = MagicMock(stdout=io.BytesIO(headers.encode() + payload))
    proc.wait.return_value = code
    proc.poll.return_value = None
    popen = Mock(return_value=proc)
    monkeypatch.setattr(download.subprocess, 'Popen', popen)
    return popen

  return reply


def test_first_install_and_update(target, respond):
  data = archive()
  progress = Mock()
  target.parent.mkdir()
  target.with_suffix('.mbtiles.part').write_bytes(b'interrupted')
  call = respond(data)
  assert download.update_map(progress)
  assert target.read_bytes() == data
  assert target.stat().st_mtime == FIXTURE.modified
  assert progress.call_args_list[0].args == (0, len(data))
  assert progress.call_args.args == (len(data), len(data))
  cmd = call.call_args.args[0]
  assert cmd[-1] == download.DOWNLOAD.url and download.DOWNLOAD.url.startswith('https://')
  assert '--connect-timeout' in cmd and '--max-time' in cmd and '--speed-time' in cmd

  call = respond(status=304)
  assert not download.update_map(progress)
  assert 'If-Modified-Since: ' + formatdate(FIXTURE.modified, usegmt=True) in call.call_args.args[0]
  respond(data, modified=FIXTURE.modified - 100)
  assert not download.update_map(progress)
  assert target.read_bytes() == data
  newer = archive(other_tile=gzip.compress(b'updated'))
  respond(newer, modified=FIXTURE.modified + 100)
  assert download.update_map(progress)
  assert target.read_bytes() == newer
  assert target.stat().st_mtime == FIXTURE.modified + 100


def test_corrupt_install_is_repaired_even_on_the_same_day(target, respond):
  target.parent.mkdir()
  target.write_bytes(b'truncated')
  os.utime(target, (FIXTURE.modified, FIXTURE.modified))
  data = archive()
  unchanged = respond(status=304).return_value
  call = respond(data)
  call.side_effect = [unchanged, call.return_value]
  assert download.update_map(Mock())
  assert target.read_bytes() == data
  assert len(call.call_args_list) == 2
  assert '--header' not in call.call_args.args[0]


def package(data: bytes, name: str = download.DOWNLOAD.backup_member) -> bytes:
  buf = io.BytesIO()
  with zipfile.ZipFile(buf, mode='w', compression=zipfile.ZIP_DEFLATED) as files:
    files.writestr('../outside.txt', 'never extract arbitrary paths')
    files.writestr(name, data)
  return buf.getvalue()


def backup_reply(respond, payload=b'', **kwargs):
  denied = respond(b'<html>Forbidden</html>', status=403).return_value
  call = respond(payload, **kwargs)
  call.side_effect = [denied, call.return_value]
  return call


def test_forbidden_switches_to_korean_shortbread_zip(target, respond):
  data = archive()
  zipped = package(data)
  call = backup_reply(respond, zipped)
  fallback, progress = Mock(), Mock()
  assert download.update_map(progress, on_backup=fallback)
  assert [request.args[0][-1] for request in call.call_args_list] == [download.DOWNLOAD.url, download.DOWNLOAD.backup_url]
  fallback.assert_called_once_with()
  assert target.read_bytes() == data and target.stat().st_mtime == FIXTURE.modified
  assert progress.call_args.args == (len(zipped), len(zipped))
  assert list(target.parent.iterdir()) == [target]
  assert not (target.parent.parent / 'outside.txt').exists()


def test_repair_attempt_denied_can_also_use_backup(target, respond):
  target.parent.mkdir()
  target.write_bytes(b'broken')
  os.utime(target, (FIXTURE.modified, FIXTURE.modified))
  data = archive()
  responses = [respond(status=304).return_value, respond(status=403).return_value, respond(status=304).return_value]
  call = respond(package(data))
  call.side_effect = [*responses, call.return_value]
  assert download.update_map(Mock())
  assert target.read_bytes() == data and target.stat().st_mtime == FIXTURE.modified
  assert [request.args[0][-1] for request in call.call_args_list] == [download.DOWNLOAD.url] * 2 + [download.DOWNLOAD.backup_url] * 2


@pytest.mark.parametrize('status', [200, 304])
def test_fallback_does_not_downgrade_a_newer_map(target, respond, status):
  data = archive()
  respond(data)
  assert download.update_map(Mock())
  call = backup_reply(respond, b'older package', status=status, modified=FIXTURE.modified - 100)
  assert not download.update_map(Mock())
  assert target.read_bytes() == data and target.stat().st_mtime == FIXTURE.modified
  assert all('--header' in request.args[0] for request in call.call_args_list)


@pytest.mark.parametrize(('payload', 'status', 'reason'), [
  (b'', 403, 'forbidden'), (b'', 503, 'network'), (b'not a zip', 200, 'invalid'), (package(b'not sqlite'), 200, 'invalid'),
  (package(archive(), '../korea.mbtiles'), 200, 'invalid'), (package(archive())[:-20], 200, 'invalid'),
])
def test_bad_backup_preserves_previous_map(target, respond, payload, status, reason):
  target.parent.mkdir()
  target.write_bytes(b'previous')
  os.utime(target, (FIXTURE.modified - 1, FIXTURE.modified - 1))
  call = backup_reply(respond, payload, status=status)
  with pytest.raises(download.DownloadError, match=reason):
    download.update_map(Mock())
  assert call.call_count == 2
  assert target.read_bytes() == b'previous'
  assert list(target.parent.iterdir()) == [target]


def test_backup_obeys_space_limit_and_cancellation_on_unpack(target, respond, monkeypatch):
  zipped = package(archive())
  backup_reply(respond, zipped)
  with pytest.raises(download.DownloadError, match='cancelled'):
    download.update_map(Mock(), lambda: target.with_suffix('.mbtiles.part').exists())
  assert not list(target.parent.iterdir())
  backup_reply(respond, zipped)
  disk = stub(total=32 * 1024**3, free=download.DOWNLOAD.reserve_bytes + len(zipped))
  monkeypatch.setattr(download.shutil, 'disk_usage', lambda _: disk)
  with pytest.raises(download.DownloadError, match='storage'):
    download.update_map(Mock())
  assert not list(target.parent.iterdir())


@pytest.mark.parametrize(('params', 'reason'), [
  ({'status': 302}, 'network'), ({'status': 304}, 'network'),
  ({'payload': b'bad data'}, 'invalid'), ({'payload': archive(name='wrong')}, 'invalid'),
  ({'payload': archive(column=1)}, 'invalid'), ({'payload': archive(other_tile=gzip.compress(b'')[:-1])}, 'invalid'),
  ({'payload': b'short', 'size': 100}, 'network'), ({'payload': b'overrun', 'size': 1}, 'invalid'),
  ({'payload': archive(), 'code': 28}, 'network'), ({'size': download.DOWNLOAD.max_bytes + 1}, 'invalid'),
  ({'size': download.DOWNLOAD.max_bytes}, 'storage'),
])
def test_failed_download_is_not_installed(target, respond, params, reason):
  respond(**params)
  with pytest.raises(download.DownloadError, match=reason):
    download.update_map(Mock())
  assert not list(target.parent.iterdir())


@pytest.mark.parametrize('failure', ['network', 'storage', 'invalid', 'cancelled'])
def test_update_failure_preserves_previous_map(target, respond, failure):
  target.parent.mkdir()
  target.write_bytes(b'previous')
  os.utime(target, (FIXTURE.modified - 1, FIXTURE.modified - 1))
  call = respond(archive(), code=28 if failure == 'network' else 0)
  if failure == 'storage':
    call = respond(size=download.DOWNLOAD.max_bytes)
  if failure == 'invalid':
    call = respond(archive(other_tile=b'damaged gzip'))
  progress = Mock()
  with pytest.raises(download.DownloadError, match=failure):
    download.update_map(progress, lambda: failure == 'cancelled' and progress.called)
  assert target.read_bytes() == b'previous'
  assert list(target.parent.iterdir()) == [target]
  call.return_value.kill.assert_called_once()


def test_no_network_when_cancelled_or_already_busy(target, respond):
  call = respond()
  with pytest.raises(download.DownloadError, match='cancelled'):
    download.update_map(Mock(), lambda: True)
  with download._lock, pytest.raises(download.DownloadError, match='busy'):
    download.update_map(Mock())
  call.assert_not_called()


def test_space_reserve_scales_with_large_drives(target, respond, monkeypatch):
  monkeypatch.setattr(download.shutil, 'disk_usage', lambda _: stub(total=128 * 1024**3, free=12 * 1024**3))
  respond(archive())
  with pytest.raises(download.DownloadError, match='storage'):
    download.update_map(Mock())
  assert not list(target.parent.iterdir())

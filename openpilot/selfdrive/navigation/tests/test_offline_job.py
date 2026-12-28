import os
import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.navigation import offline_job as jobs


@pytest.fixture
def shared(tmp_path, monkeypatch):
  target = tmp_path / 'korea.mbtiles'
  monkeypatch.setattr(jobs, 'map_path', lambda: target)
  monkeypatch.setattr(jobs, 'JOB', replace(jobs.JOB, root=tmp_path, cache_seconds=0.))
  parked = threading.Event()
  parked.set()
  return stub(owner=jobs.MapJob(parked.is_set), observer=jobs.MapJob(parked.is_set), parked=parked, path=target)


def wait_for(job, state):
  deadline = time.monotonic() + 5
  while (status := job.status()).state != state:
    assert time.monotonic() < deadline, status
    time.sleep(0.01)
  return status


def child(root, code):
  script = """
import os
import sys
from dataclasses import replace
from pathlib import Path
from openpilot.selfdrive.navigation import offline_job as jobs
jobs.JOB = replace(jobs.JOB, root=Path(sys.argv[1]))
jobs.map_path = lambda: jobs.JOB.root / 'korea.mbtiles'
job = jobs.MapJob()
"""
  subprocess.run([sys.executable, '-B', '-c', script + code, str(root)], check=True, timeout=10,
                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


@pytest.mark.parametrize('installed', [True, False])
@pytest.mark.parametrize('backup', [True, False])
def test_shared_progress_and_version(shared, monkeypatch, installed, backup):
  release = threading.Event()
  finish = threading.Event()

  def download(progress, cancelled, *, on_backup):
    assert not cancelled()
    if backup:
      on_backup()
    progress(3, 4)
    assert release.wait(5)
    progress(4, 4)
    assert finish.wait(5)
    shared.path.write_bytes(b'map')
    os.utime(shared.path, (1_704_067_200, 1_704_067_200))
    return installed

  monkeypatch.setattr(jobs, 'update_map', download)
  assert shared.owner.start()
  assert wait_for(shared.observer, 'downloading') == jobs.MapStatus('downloading', 75, backup=backup)
  assert not shared.observer.start()
  release.set()
  assert wait_for(shared.observer, 'verifying') == jobs.MapStatus('verifying', 100, backup=backup)
  finish.set()
  result = wait_for(shared.observer, 'installed' if installed else 'current')
  assert not result.active and result.version == '2024-01-01' and result.percent == 100 and result.backup == backup


def test_cancel_from_another_process(shared, monkeypatch):
  release = threading.Event()

  def download(progress, cancelled, *, on_backup):
    progress(1, 2)
    assert release.wait(10) and cancelled()
    raise jobs.DownloadError('cancelled')

  monkeypatch.setattr(jobs, 'update_map', download)
  assert shared.owner.start()
  wait_for(shared.observer, 'downloading')
  child(shared.path.parent, """
assert job.status() == jobs.MapStatus('downloading', 50)
assert not job.start()
job.cancel()
assert job.status().state == 'cancelling'
""")
  assert shared.owner.status().state == 'cancelling'
  release.set()
  assert wait_for(shared.observer, 'error').error == 'cancelled'


def test_dead_worker_releases_lock_and_old_cancel_is_ignored(shared, monkeypatch):
  child(shared.path.parent, """
job._lock.parent.mkdir()
lock = jobs._try_lock(job._lock)
assert lock is not None
job._publish(42, 'downloading', 50)
job.cancel()
os._exit(0)
""")
  assert shared.owner.status() == jobs.MapStatus()

  def download(progress, cancelled, *, on_backup):
    assert not cancelled()
    raise jobs.DownloadError('network')

  monkeypatch.setattr(jobs, 'update_map', download)
  assert shared.owner.start()
  assert wait_for(shared.observer, 'error').error == 'network'


@pytest.mark.parametrize('start_parked', [True, False])
def test_dashboard_download_continues_onroad(shared, monkeypatch, start_parked):
  dashboard = jobs.MapJob()
  release = threading.Event()

  def download(progress, cancelled, *, on_backup):
    progress(1, 2)
    assert release.wait(5)
    assert not cancelled()
    return True

  monkeypatch.setattr(jobs, 'update_map', download)
  if not start_parked:
    shared.parked.clear()
  assert dashboard.start()
  wait_for(shared.observer, 'downloading')
  shared.parked.clear()
  assert not shared.observer.start()
  release.set()
  assert wait_for(shared.observer, 'installed').percent == 100


def test_drive_transition_stops_device_initiated_download(shared, monkeypatch):
  def download(progress, cancelled, *, on_backup):
    progress(0, 1)
    deadline = time.monotonic() + 5
    while not cancelled():
      assert time.monotonic() < deadline
      time.sleep(0.01)
    raise jobs.DownloadError('cancelled')

  monkeypatch.setattr(jobs, 'update_map', download)
  shared.parked.clear()
  assert not shared.owner.start()
  shared.parked.set()
  assert shared.owner.start()
  wait_for(shared.observer, 'downloading')
  shared.parked.clear()
  assert wait_for(shared.observer, 'error').error == 'cancelled'


@pytest.mark.parametrize('method', ['start', 'cancel', 'status'])
def test_storage_errors_are_safe_for_both_clients(shared, monkeypatch, method):
  job = shared.owner
  job._lock.parent.mkdir()
  job._publish(123, 'checking')

  def fail(*args):
    raise PermissionError

  if method == 'cancel':
    monkeypatch.setattr(jobs.Path, 'touch', fail)
  else:
    monkeypatch.setattr(jobs, '_try_lock', fail)
  getattr(job, method)()
  assert job.status() == jobs.MapStatus('error', error='storage')

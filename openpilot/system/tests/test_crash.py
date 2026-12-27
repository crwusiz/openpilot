import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from openpilot.common import log_paths
from openpilot.system import crash


class TestCrash(unittest.TestCase):
  def setUp(self):
    self.temp_dir = tempfile.TemporaryDirectory()
    self.addCleanup(self.temp_dir.cleanup)
    self.log_dir = Path(self.temp_dir.name) / 'log'
    self.log_dir.mkdir()
    self.log_path = self.log_dir / 'tmux_error.log'
    self.flag_path = self.log_dir / 'tmux_error.log.uploaded'
    self.locationd_path = self.log_dir / 'tmux_locationd.log'
    self.locationd_flag = self.log_dir / 'tmux_locationd.log.uploaded'
    self.lock_path = Path(self.temp_dir.name) / 'tmux_error.log.lock'
    paths = replace(log_paths.LOG_PATHS, log_dir=self.log_dir, cluster_pull_state=self.log_dir.parent / 'cluster-pull-state',
                    crash_upload_lock=self.lock_path)
    self.enterContext(patch.object(log_paths, 'LOG_PATHS', paths))
    self.enterContext(patch.object(crash, 'LOG_PATHS', paths))
    self.enterContext(patch.object(crash, 'CRASH', replace(crash.CRASH, log_path=self.log_path, upload_flag=self.flag_path)))
    self.enterContext(patch.object(crash, '_upload_process', None))
    self.cloudlog = self.enterContext(patch.object(crash, 'cloudlog'))
    self.popen = self.enterContext(patch.object(crash.subprocess, 'Popen'))
    self.popen.return_value.poll.return_value = 0
    self.run = self.enterContext(patch.object(crash.subprocess, 'run'))
    self.run.return_value = subprocess.CompletedProcess([], 0, 'uploaded', '')

  @staticmethod
  def capture():
    try:
      raise RuntimeError('crash test: 오류')
    except RuntimeError:
      crash.capture_exception()

  def test_save_before_upload(self):
    def check_upload(*args, **kwargs):
      contents = self.log_path.read_text(encoding='utf-8')
      self.assertRegex(contents, r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]\n\nTraceback')
      self.assertIn('RuntimeError: crash test: 오류', contents)

    self.popen.side_effect = check_upload
    self.capture()
    self.cloudlog.exception.assert_called_once_with('crash')
    self.popen.assert_called_once_with(
      ['flock', '-n', str(self.lock_path), sys.executable, '-m', 'openpilot.system.crash'],
      cwd=crash.BASEDIR, stdin=subprocess.DEVNULL, start_new_session=True,
    )

  def test_missing_log_does_not_upload(self):
    crash.start_upload()
    crash.upload_pending_log()
    self.popen.assert_not_called()
    self.run.assert_not_called()

  def test_save_failure_does_not_upload_stale_log(self):
    self.log_path.write_text('old crash', encoding='utf-8')
    with patch.object(Path, 'write_text', side_effect=PermissionError('read only')):
      self.capture()
    self.assertEqual(self.log_path.read_text(encoding='utf-8'), 'old crash')
    self.popen.assert_not_called()
    self.cloudlog.exception.assert_any_call('Failed to save crash log')

  def test_upload_failure_keeps_log(self):
    self.popen.side_effect = OSError('cannot start flock')
    self.capture()
    self.assertIn('RuntimeError: crash test: 오류', self.log_path.read_text(encoding='utf-8'))
    self.cloudlog.exception.assert_any_call('Failed to trigger FTP upload')

  def test_running_upload_is_not_started_twice(self):
    self.log_path.write_text('pending', encoding='utf-8')
    self.popen.return_value.poll.return_value = None
    crash.start_upload()
    crash.start_upload()
    self.popen.assert_called_once()

  def test_success_sets_flag_and_skips_subsequent_uploads(self):
    self.log_path.write_text('pending', encoding='utf-8')

    def upload(args, **kwargs):
      self.assertEqual(args[:2], ['bash', os.path.join(crash.BASEDIR, 'scripts', 'log_upload.sh')])
      self.assertNotEqual(args[2], str(self.log_path))
      self.assertEqual(Path(args[2]).name, 'tmux_error.log')
      self.assertEqual(Path(args[2]).read_text(encoding='utf-8'), 'pending')
      return subprocess.CompletedProcess(args, 0, 'uploaded', '')

    self.run.side_effect = upload
    crash.upload_pending_log()
    self.assertEqual(self.flag_path.read_text(encoding='utf-8'), crash.log_version())
    crash.start_upload()
    crash.upload_pending_log()
    self.run.assert_called_once()
    self.popen.assert_not_called()

  def test_failure_leaves_pending_log_for_retry(self):
    self.log_path.write_text('pending', encoding='utf-8')
    self.run.return_value = subprocess.CompletedProcess([], 7, 'starting upload', 'connection refused')
    crash.upload_pending_log()
    self.assertFalse(self.flag_path.exists())
    self.cloudlog.error.assert_called_once()
    self.assertIn('connection refused', self.cloudlog.error.call_args.args[0])
    crash.start_upload()
    self.popen.assert_called_once()
    self.run.return_value = subprocess.CompletedProcess([], 0, '', '')
    crash.upload_pending_log()
    self.assertTrue(crash.is_uploaded(crash.log_version()))

  def test_timeout_or_launch_error_keeps_log_pending(self):
    self.log_path.write_text('pending', encoding='utf-8')
    for error in (subprocess.TimeoutExpired('bash', 120), FileNotFoundError('missing bash')):
      with self.subTest(error=error):
        self.run.side_effect = error
        crash.upload_pending_log()
        self.assertFalse(self.flag_path.exists())
        self.assertTrue(self.log_path.exists())
    self.assertEqual(self.cloudlog.exception.call_count, 2)

  def test_new_crash_is_not_suppressed_by_previous_success_flag(self):
    self.log_path.write_text('old crash', encoding='utf-8')
    crash.upload_pending_log()
    self.capture()
    self.assertFalse(crash.is_uploaded(crash.log_version()))
    self.popen.assert_called_once()

  def test_new_crash_during_upload_is_not_marked_as_uploaded(self):
    self.log_path.write_text('old crash', encoding='utf-8')

    def upload(args, **kwargs):
      self.capture()
      self.assertEqual(Path(args[2]).read_text(encoding='utf-8'), 'old crash')
      return subprocess.CompletedProcess(args, 0, '', '')

    self.run.side_effect = upload
    crash.upload_pending_log()
    self.assertFalse(self.flag_path.exists())
    self.assertIn('RuntimeError: crash test: 오류', self.log_path.read_text(encoding='utf-8'))
    self.run.side_effect = None
    crash.upload_pending_log()
    self.assertTrue(crash.is_uploaded(crash.log_version()))

  def test_old_flag_cannot_suppress_new_log(self):
    self.log_path.write_text('old crash', encoding='utf-8')
    old_version = crash.log_version()
    self.capture()
    # A previous uploader may write its flag after a new log was saved.
    self.flag_path.write_text(old_version, encoding='utf-8')
    self.assertTrue(self.log_path.exists())
    crash.upload_pending_log()
    self.assertTrue(crash.is_uploaded(crash.log_version()))

  def test_restart_cleans_uploaded_log_and_flag(self):
    self.log_path.write_text('old crash', encoding='utf-8')
    crash.upload_pending_log()
    log_paths.clear_log_files()
    self.assertFalse(self.log_path.exists())
    self.assertFalse(self.flag_path.exists())

  def test_restart_removes_failed_upload(self):
    self.log_path.write_text('pending', encoding='utf-8')
    log_paths.clear_log_files()
    self.assertFalse(self.log_path.exists())
    crash.start_upload()
    self.popen.assert_not_called()

  def test_restart_removes_orphan_flag(self):
    self.flag_path.write_text('old flag', encoding='utf-8')
    log_paths.clear_log_files()
    self.assertFalse(self.flag_path.exists())

  def test_restart_removes_files_regardless_of_extension(self):
    for name in ('traffic_debug.log.1', 'dump.txt', '.hidden', 'flag'):
      (self.log_dir / name).write_text('old', encoding='utf-8')
    self.lock_path.touch()
    log_paths.clear_log_files()
    self.assertEqual(list(self.log_dir.iterdir()), [])
    self.assertTrue(self.lock_path.exists())

  def test_missing_log_directory_does_not_hide_crash(self):
    self.log_dir.rmdir()
    self.capture()
    self.assertFalse(self.log_dir.exists())
    self.popen.assert_not_called()
    self.cloudlog.exception.assert_any_call('Failed to save crash log')

  def test_upload_finishing_after_cleanup_does_not_restore_log_or_flag(self):
    self.log_path.write_text('pending', encoding='utf-8')

    def upload(args, **kwargs):
      log_paths.clear_log_files()
      return subprocess.CompletedProcess(args, 0, '', '')

    self.run.side_effect = upload
    crash.upload_pending_log()
    self.assertFalse(self.log_path.exists())
    self.assertFalse(self.flag_path.exists())

  def test_reporting_failure_preserves_original_exception(self):
    self.popen.side_effect = OSError('cannot start flock')
    with self.assertRaisesRegex(ValueError, 'original crash'):
      try:
        raise ValueError('original crash')
      except ValueError:
        crash.capture_exception()
        raise

  def test_empty_log_does_not_upload(self):
    self.log_path.touch()
    crash.start_upload()
    crash.upload_pending_log()
    self.popen.assert_not_called()
    self.run.assert_not_called()

  def test_unchanged_contents_stay_uploaded_after_touch_and_atomic_replacement(self):
    self.log_path.write_text('same crash', encoding='utf-8')
    crash.upload_pending_log()
    version = crash.log_version()
    os.utime(self.log_path, ns=(1_000_000_000, 1_000_000_000))
    crash.start_upload()
    replacement = self.log_dir / 'replacement'
    replacement.write_text('same crash', encoding='utf-8')
    os.replace(replacement, self.log_path)
    crash.start_upload()
    crash.upload_pending_log()
    self.assertEqual(crash.log_version(), version)
    self.popen.assert_not_called()
    self.run.assert_called_once()

  def test_changed_contents_upload_even_when_size_and_timestamp_match(self):
    self.log_path.write_text('old crash', encoding='utf-8')
    crash.upload_pending_log()
    previous_stat = self.log_path.stat()
    self.log_path.write_text('new crash', encoding='utf-8')
    os.utime(self.log_path, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns))
    crash.start_upload()
    self.popen.assert_called_once()
    crash.upload_pending_log()
    self.assertEqual(self.run.call_count, 2)

  def test_missing_success_flag_retries_same_remote_name(self):
    self.log_path.write_text('[2026-10-21 03:57:30]\n\noriginal traceback', encoding='utf-8')
    crash.upload_pending_log()
    first_token = self.run.call_args.kwargs['env']['LOG_UPLOAD_PREFIX']
    self.assertRegex(first_token, r'^26-10-21-03:57:30-[0-9a-f]{16}$')
    self.flag_path.unlink()
    # A restarted uploader after a lost acknowledgement must overwrite the same
    # remote file, not create a new file for each manager's 60-second retry.
    crash.upload_pending_log()
    self.assertEqual(self.run.call_args.kwargs['env']['LOG_UPLOAD_PREFIX'], first_token)
    self.log_path.write_text('[2026-10-21 03:57:30]\n\nnew traceback', encoding='utf-8')
    crash.upload_pending_log()
    self.assertNotEqual(self.run.call_args.kwargs['env']['LOG_UPLOAD_PREFIX'], first_token)

  def test_flag_write_failure_keeps_stable_retry_name(self):
    self.log_path.write_text('pending crash', encoding='utf-8')
    with patch.object(crash, 'mark_uploaded', side_effect=PermissionError('read only')):
      crash.upload_pending_log()
    self.assertFalse(self.flag_path.exists())
    self.cloudlog.exception.assert_called_once_with(
      'Crash log uploaded but success marker could not be saved; retry reuses the same remote name',
    )
    token = self.run.call_args.kwargs['env']['LOG_UPLOAD_PREFIX']
    crash.upload_pending_log()
    self.assertEqual(self.run.call_args.kwargs['env']['LOG_UPLOAD_PREFIX'], token)
    self.assertTrue(crash.is_uploaded(crash.log_version()))

  def test_changed_snapshot_is_not_uploaded(self):
    self.log_path.write_text('pending crash', encoding='utf-8')
    def inconsistent_snapshot(source, destination):
      Path(destination).write_text('different contents', encoding='utf-8')
    with patch.object(crash.shutil, 'copyfile', side_effect=inconsistent_snapshot):
      crash.upload_pending_log()
    self.run.assert_not_called()
    self.assertFalse(self.flag_path.exists())

  def test_locationd_capture_runs_in_background(self):
    with patch.object(crash.threading, 'Thread') as thread:
      crash.capture_locationd_log()
    thread.assert_called_once_with(target=crash.save_locationd_log, name='locationd-log', daemon=True)
    thread.return_value.start.assert_called_once()
    self.run.assert_not_called()

  def test_locationd_capture_saves_console_without_overwriting_crash(self):
    self.log_path.write_text('original crash', encoding='utf-8')
    self.run.return_value = subprocess.CompletedProcess([], 0, 'locationd console output\n', '')
    crash.save_locationd_log()
    self.assertIn('locationdTemporaryError\n\nlocationd console output', self.locationd_path.read_text(encoding='utf-8'))
    self.assertEqual(self.log_path.read_text(encoding='utf-8'), 'original crash')
    self.assertEqual(self.run.call_args.args[0], ['tmux', 'capture-pane', '-p', '-t', '0', '-S', '-500'])
    self.popen.assert_called_once()

  def test_locationd_capture_failure_does_not_upload_stale_log(self):
    self.locationd_path.write_text('old console', encoding='utf-8')
    for error in (subprocess.TimeoutExpired('tmux', 5), subprocess.CalledProcessError(1, 'tmux'), FileNotFoundError('tmux')):
      with self.subTest(error=error):
        self.run.side_effect = error
        crash.save_locationd_log()
        self.assertEqual(self.locationd_path.read_text(encoding='utf-8'), 'old console')
        self.popen.assert_not_called()

  def test_locationd_upload_retries_and_marks_only_its_own_log(self):
    self.locationd_path.write_text('console snapshot', encoding='utf-8')
    self.run.return_value = subprocess.CompletedProcess([], 7, '', 'offline')
    crash.upload_pending_log(str(self.locationd_path), str(self.locationd_flag))
    self.assertFalse(self.locationd_flag.exists())
    # The existing manager retry also discovers logs without a Python exception.
    crash.start_upload()
    self.popen.assert_called_once()

    def upload(args, **kwargs):
      self.assertEqual(Path(args[2]).name, 'tmux_locationd.log')
      self.assertEqual(Path(args[2]).read_text(encoding='utf-8'), 'console snapshot')
      return subprocess.CompletedProcess(args, 0, '', '')

    self.run.side_effect = upload
    crash.upload_pending_log(str(self.locationd_path), str(self.locationd_flag))
    self.assertTrue(crash.is_uploaded(crash.log_version(str(self.locationd_path)), str(self.locationd_flag)))
    self.assertFalse(self.flag_path.exists())
    crash.start_upload()
    self.popen.assert_called_once()

  def test_new_locationd_capture_invalidates_upload_flag(self):
    self.locationd_path.write_text('old console', encoding='utf-8')
    crash.upload_pending_log(str(self.locationd_path), str(self.locationd_flag))
    crash.save_locationd_log()
    self.assertFalse(self.locationd_flag.exists())
    self.popen.assert_called_once()

  def test_locationd_log_changed_during_upload_stays_pending(self):
    self.locationd_path.write_text('old console', encoding='utf-8')

    def upload(args, **kwargs):
      self.locationd_path.write_text('new console', encoding='utf-8')
      return subprocess.CompletedProcess(args, 0, '', '')

    self.run.side_effect = upload
    crash.upload_pending_log(str(self.locationd_path), str(self.locationd_flag))
    self.assertFalse(self.locationd_flag.exists())


if __name__ == '__main__':
  unittest.main()

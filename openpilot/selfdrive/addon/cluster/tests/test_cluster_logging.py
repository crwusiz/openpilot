import faulthandler
import re
import signal
from dataclasses import replace

import pytest

from openpilot.selfdrive.addon.cluster import cluster_logging


def test_logger_reuses_session_handle(tmp_path, monkeypatch):
  log_path = tmp_path / "cluster_debug.log"
  monkeypatch.setattr(cluster_logging, "DEBUG", replace(cluster_logging.DEBUG, path=str(log_path)))

  cluster_logging.initialize_log()
  handle = cluster_logging._log_handle
  try:
    cluster_logging.flog("first")
    cluster_logging.flog("second")
    assert cluster_logging._log_handle is handle
  finally:
    cluster_logging.close_log()

  lines = log_path.read_text().splitlines()
  assert "Cluster Session Started" in lines[0]
  assert lines[1].endswith("first")
  assert lines[2].endswith("second")


@pytest.fixture
def crash_logs(tmp_path, monkeypatch):
  cluster_logging.close_log()
  cluster_logging.close_crash_log()
  monkeypatch.setattr(cluster_logging, "DEBUG", replace(cluster_logging.DEBUG, path=str(tmp_path / "cluster_debug.log")))
  monkeypatch.setattr(cluster_logging, "CRASH", replace(cluster_logging.CRASH, path=str(tmp_path / "cluster_crash.log")))
  try:
    yield tmp_path
  finally:
    cluster_logging.close_log()
    cluster_logging.close_crash_log()


def test_close_releases_both_handles_and_detaches_camera_logger(crash_logs):
  records = []
  cluster_logging.initialize_crash_log()
  cluster_logging.initialize_log(camera_logger=records.append)
  debug = cluster_logging._log_handle
  crash = cluster_logging._crash_handle
  assert debug is not None and not debug.closed
  assert crash is not None and not crash.closed

  cluster_logging.flog("[CLUSTER_H264_WIFI] power_save=disabled")
  cluster_logging.close_log()
  assert debug.closed and not crash.closed
  cluster_logging.close_crash_log()
  assert crash.closed
  cluster_logging.flog("[CLUSTER_H264_WIFI] power_save=restored")
  assert len(records) == 1 and records[0].endswith("power_save=disabled")
  assert "power_save=restored" in (crash_logs / "cluster_debug.log").read_text()


def test_camera_telemetry_survives_debug_reset_in_drive_logger(crash_logs):
  records = []
  cluster_logging.initialize_log(camera_logger=records.append)
  cluster_logging.flog("[CLUSTER_H264_CONNECTED] codec=h264")
  cluster_logging.flog("[CLUSTER_H264_PI_PERF] camera_display_fps=18.5 | camera_stalls_500ms=1")
  cluster_logging.flog("[CLUSTER_H264_BITRATE] action=adapt | to_bps=750000")
  cluster_logging.flog("[CLUSTER_H264_PI_PERF] recovery_reason=video_stale")
  cluster_logging.flog("[CLUSTER_H264_ERROR] connection failed")
  cluster_logging.flog("[CLUSTER_H264_ERROR] codec=h264 | phase=connect | private peer detail")
  cluster_logging.flog("[CLUSTER_H264_ERROR] codec=h264 | phase=scene_state | private peer detail")
  cluster_logging.flog("[CLUSTER_H264_DISCONNECTED] codec=h264 | phase=video_transport")
  cluster_logging.flog("[CLUSTER_H264_PERF] video_fps=20.00 | source_seq_gaps=0")
  cluster_logging.flog("[CLUSTER_H264_SEND_PERF] submitted_fps=20.00 | pacing=1")
  cluster_logging.close_log()
  cluster_logging.initialize_log()
  cluster_logging.flog("[CLUSTER_H264_CONNECTED] new session")
  assert len(records) == 7
  assert "camera_display_fps=18.5" in records[1]
  assert records[3].endswith("[CLUSTER_H264_ERROR] codec=h264 | phase=scene_state")
  assert records[4].endswith("[CLUSTER_H264_DISCONNECTED] codec=h264 | phase=video_transport")
  assert "video_fps=20.00 | source_seq_gaps=0" in records[5]
  assert "submitted_fps=20.00 | pacing=1" in records[6]
  assert "camera_display_fps" not in (crash_logs / "cluster_debug.log").read_text()


def test_unavailable_drive_logger_does_not_break_debug_file(crash_logs):
  def failed(_line):
    raise OSError
  cluster_logging.initialize_log(camera_logger=failed)
  cluster_logging.flog("[CLUSTER_H264_PI_PERF] camera_display_fps=19.9")
  assert "camera_display_fps=19.9" in (crash_logs / "cluster_debug.log").read_text()


def test_debug_log_preserves_utf8_and_escapes_undecodable_input(crash_logs):
  cluster_logging.initialize_log()
  for entry in ("첫 기록", "다시 열기"):
    cluster_logging.flog(f"{entry} \udcff")
    cluster_logging.close_log()
  content = (crash_logs / "cluster_debug.log").read_text(encoding="utf-8")
  for entry in ("첫 기록", "다시 열기"):
    assert f"{entry} \\udcff" in content


def test_failed_debug_write_closes_its_own_handle_before_retry(crash_logs, monkeypatch):
  class FailedLog:
    def write(self, _text):
      raise OSError("write failed")

    def close(self):
      assert cluster_logging._log_lock.locked()

  monkeypatch.setattr(cluster_logging, "_log_handle", FailedLog())
  cluster_logging.flog("failed")
  assert cluster_logging._log_handle is None
  cluster_logging.flog("recovered")
  assert (crash_logs / "cluster_debug.log").read_text().strip().endswith("recovered")


def test_python_crash_is_separate_from_debug_and_survives_fresh_sessions(crash_logs, capsys):
  cluster_logging.initialize_crash_log()
  cluster_logging.initialize_log()
  cluster_logging.close_log()  # Also exercise crash reporting with a closed session log.
  try:
    raise ImportError("native module unavailable")
  except ImportError as error:
    cluster_logging.record_crash(error, "cluster imports")
  cluster_logging.close_crash_log()
  summary = (crash_logs / "cluster_debug.log").read_text()
  assert "stage=cluster imports" in summary and "pid=" in summary
  assert "ImportError: native module unavailable" in summary
  assert f"crash_log={cluster_logging.CRASH.path}" in summary
  assert "Traceback (most recent call last)" not in summary
  assert "Traceback (most recent call last)" in capsys.readouterr().err

  for _ in range(3):
    cluster_logging.initialize_crash_log()
    cluster_logging.initialize_log()
    cluster_logging.close_log()
    cluster_logging.close_crash_log()

  session = (crash_logs / "cluster_debug.log").read_text()
  assert "Most recent previous cluster failure" not in session
  assert "stage=cluster imports" not in session
  assert "Traceback (most recent call last)" not in session
  assert "ImportError: native module unavailable" not in session
  assert "CLUSTER_PROCESS_START" not in session
  persistent = (crash_logs / "cluster_crash.log").read_text()
  assert persistent.count("ImportError: native module unavailable") == 1
  assert "Traceback (most recent call last)" in persistent


def test_crash_file_rotation_keeps_only_one_previous_bounded_file(crash_logs, monkeypatch):
  monkeypatch.setattr(cluster_logging, "CRASH", replace(cluster_logging.CRASH, max_file_bytes=4096, max_record_bytes=1024))
  cluster_logging.initialize_crash_log()
  for index in range(20):
    cluster_logging.record_crash(RuntimeError("x" * 2000 + f" final failure {index}"), "test")
  cluster_logging.close_crash_log()
  files = list(crash_logs.glob("cluster_crash.log*"))
  assert len(files) == 2
  assert all(path.stat().st_size <= 4096 for path in files)
  assert "final failure 19" in (crash_logs / "cluster_crash.log").read_text()


def test_crash_summary_survives_an_unprintable_exception(crash_logs):
  class BrokenMessage(Exception):
    def __str__(self):
      raise RuntimeError("format failed")

  cluster_logging.record_crash(BrokenMessage(), "test")
  assert "BrokenMessage" in (crash_logs / "cluster_debug.log").read_text()
  assert "BrokenMessage" in (crash_logs / "cluster_crash.log").read_text()


@pytest.mark.parametrize("limit", [0, 1, 8, 35, 36, 37, 38, 64])
def test_truncated_utf8_record_respects_small_byte_budgets(limit):
  text = "시작" * 20 + "\n" + "끝" * 200
  assert len(cluster_logging._bounded_text(text, limit).encode("utf-8")) <= limit


def test_fault_handler_has_live_persistent_descriptor(crash_logs):
  cluster_logging.initialize_crash_log()
  assert cluster_logging._fault_handler_enabled
  handle = cluster_logging._crash_handle
  assert handle is not None
  faulthandler.dump_traceback(file=handle)
  assert "test_cluster_logging.py" in (crash_logs / "cluster_crash.log").read_text()


def test_shutdown_stages_survive_debug_session_reset_without_logging_vehicle_data(crash_logs):
  cluster_logging.initialize_crash_log()
  handle = cluster_logging._crash_handle
  assert handle is not None
  for stage in sorted(cluster_logging.CRASH.shutdown_stages):
    cluster_logging.record_shutdown_stage(stage)
  cluster_logging.initialize_log()
  cluster_logging.close_log()
  cluster_logging.initialize_log()
  assert cluster_logging._crash_handle is handle and not handle.closed
  assert faulthandler.is_enabled()
  lines = (crash_logs / "cluster_crash.log").read_text().splitlines()[1:]
  assert len(lines) == len(cluster_logging.CRASH.shutdown_stages)
  pattern = (r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \[CLUSTER_SHUTDOWN_STAGE\] "
             + r"pid=\d+ mono=\d+\.\d{6} stage=([a-z_]+)")
  stages = set()
  for line in lines:
    match = re.fullmatch(pattern, line)
    assert match is not None, line
    stages.add(match.group(1))
  assert stages == cluster_logging.CRASH.shutdown_stages
  assert "CLUSTER_SHUTDOWN_STAGE" not in (crash_logs / "cluster_debug.log").read_text()


def test_shutdown_stages_use_bounded_rotation_and_reject_unknown_records(crash_logs, monkeypatch):
  monkeypatch.setattr(cluster_logging, "CRASH", replace(cluster_logging.CRASH, max_file_bytes=1024))
  cluster_logging.initialize_crash_log()
  for _ in range(40):
    cluster_logging.record_shutdown_stage("native_stream_stop_begin")
  files = list(crash_logs.glob("cluster_crash.log*"))
  assert len(files) == 2 and all(path.stat().st_size <= 1024 for path in files)
  before = {path.name: path.read_bytes() for path in files}
  with pytest.raises(ValueError, match="Unknown cluster shutdown stage"):
    cluster_logging.record_shutdown_stage("unknown vehicle contents\nFatal Python error")
  assert {path.name: path.read_bytes() for path in files} == before


def test_unwritable_shutdown_log_does_not_prevent_teardown(crash_logs, monkeypatch):
  monkeypatch.setattr(cluster_logging, "CRASH", replace(cluster_logging.CRASH, path=str(crash_logs / "missing/cluster_crash.log")))
  cluster_logging.record_shutdown_stage("launcher_finalize_begin")
  assert cluster_logging._crash_handle is None


def test_native_failure_is_preserved_without_copying_into_next_debug_session(crash_logs):
  trace = "Fatal Python error: Aborted\n" + "native frame\n" * 2000
  (crash_logs / "cluster_crash.log").write_text(trace)
  cluster_logging.initialize_crash_log()
  cluster_logging.initialize_log()
  cluster_logging.close_log()
  session = (crash_logs / "cluster_debug.log").read_text()
  assert "Most recent previous cluster failure" not in session
  assert "Fatal Python error: Aborted" not in session
  assert "native frame" not in session
  assert (crash_logs / "cluster_crash.log").read_text().startswith(trace)


def test_unwritable_crash_path_does_not_mask_original_failure(crash_logs, monkeypatch):
  monkeypatch.setattr(cluster_logging, "CRASH", replace(cluster_logging.CRASH, path=str(crash_logs / "missing" / "cluster_crash.log")))
  cluster_logging.initialize_crash_log()
  cluster_logging.record_crash(RuntimeError("original failure"), "test")
  assert "original failure" in (crash_logs / "cluster_debug.log").read_text()


def test_crash_prints_original_chained_error_to_terminal_even_when_both_logs_unwritable(crash_logs, monkeypatch, capsys):
  monkeypatch.setattr(cluster_logging, "DEBUG", replace(cluster_logging.DEBUG, path=str(crash_logs / "missing/cluster_debug.log")))
  monkeypatch.setattr(cluster_logging, "CRASH", replace(cluster_logging.CRASH, path=str(crash_logs / "missing/cluster_crash.log")))
  try:
    try:
      raise OSError("encoder device unavailable")
    except OSError as cause:
      raise RuntimeError("USB H.264 initialization failed") from cause
  except RuntimeError as error:
    cluster_logging.record_crash(error, "cluster startup or main loop")
  output = capsys.readouterr().err
  assert "[CLUSTER_CRASH] stage=cluster startup or main loop" in output
  assert "OSError: encoder device unavailable" in output
  assert "RuntimeError: USB H.264 initialization failed" in output


def test_important_events_flush_to_terminal_but_frame_performance_stays_in_file(crash_logs, capsys):
  cluster_logging.flog("[CLUSTER_START] transport=usb codec=h264")
  cluster_logging.flog("[CLUSTER_USB_H264_ERROR] hardware open failed")
  cluster_logging.flog("[CLUSTER_MAIN] Display mode changed; restarting cluster.")
  cluster_logging.flog("[CLUSTER_MAIN_PERF] fps=20")
  output = capsys.readouterr().err
  assert "transport=usb codec=h264" in output
  assert "hardware open failed" in output
  assert "restarting cluster" in output
  assert "CLUSTER_MAIN_PERF" not in output
  assert "CLUSTER_MAIN_PERF" in (crash_logs / "cluster_debug.log").read_text()


def test_parent_reports_native_signal_and_only_matching_pid_fatal_stack(crash_logs, capsys):
  (crash_logs / "cluster_crash.log").write_text(
    "[CLUSTER_PROCESS_START] pid=11 native_bootstrap=1\nFatal Python error: Aborted\nold native stack\n"
    + "[CLUSTER_PROCESS_START] pid=22 native_bootstrap=1\nFatal Python error: Aborted\ncurrent native stack\n")
  enabled = faulthandler.is_enabled()
  cluster_logging.record_process_exit(22, -signal.SIGABRT)
  output = capsys.readouterr().err
  assert "[CLUSTER_PROCESS_EXIT] pid=22" in output
  assert "reason=SIGABRT" in output
  assert "current native stack" in output
  assert "old native stack" not in output
  assert faulthandler.is_enabled() is enabled
  persistent = (crash_logs / "cluster_crash.log").read_text()
  assert "stage=process exit" in persistent
  assert persistent.count("current native stack") == 1
  collected = (crash_logs / "cluster_debug.log").read_text()
  assert "[CLUSTER_PROCESS_EXIT] pid=22" in collected and "reason=SIGABRT" in collected
  assert "current native stack" not in collected and "old native stack" not in collected
  assert "Fatal Python error" not in collected
  assert cluster_logging.CRASH.path in collected


def test_native_exit_summary_is_in_debug_without_a_cluster_restart(crash_logs):
  cluster_logging.initialize_log()
  cluster_logging.flog("last live cluster frame")
  cluster_logging.close_log()
  (crash_logs / "cluster_crash.log").write_text(
    "[CLUSTER_PROCESS_START] pid=321 native_bootstrap=1\n"
    + "Fatal Python error: Segmentation fault\nCurrent thread: native send_frame\n")
  cluster_logging.record_process_exit(321, -signal.SIGSEGV)
  collected = (crash_logs / "cluster_debug.log").read_text()
  assert collected.index("last live cluster frame") < collected.index("[CLUSTER_PROCESS_EXIT]")
  assert "pid=321" in collected and "reason=SIGSEGV" in collected
  assert "Fatal Python error: Segmentation fault" not in collected and "native send_frame" not in collected
  assert cluster_logging.CRASH.path in collected
  assert "native send_frame" in (crash_logs / "cluster_crash.log").read_text()


def test_full_native_trace_survives_exit_and_restart_but_terminal_output_stays_bounded(crash_logs, capsys):
  trace = ("Fatal Python error: Segmentation fault\nimportant early native frame\n"
           + "native worker frame\n" * 1100 + "last native frame\n")
  (crash_logs / "cluster_crash.log").write_text("[CLUSTER_PROCESS_START] pid=42 native_bootstrap=1\n" + trace)
  cluster_logging.record_process_exit(42, -signal.SIGSEGV)
  collected = (crash_logs / "cluster_debug.log").read_text()
  assert "important early native frame" not in collected and "last native frame" not in collected
  persistent = (crash_logs / "cluster_crash.log").read_text()
  assert "important early native frame" in persistent and "last native frame" in persistent
  assert persistent.count("Fatal Python error") == 1
  terminal = capsys.readouterr().err
  assert "Fatal Python error: Segmentation fault" in terminal
  assert len(terminal.encode()) < cluster_logging.CRASH.max_console_bytes + 1024
  cluster_logging.initialize_log()
  cluster_logging.close_log()
  next_session = (crash_logs / "cluster_debug.log").read_text()
  assert "important early native frame" not in next_session and "last native frame" not in next_session
  assert (crash_logs / "cluster_crash.log").read_text() == persistent


def test_parent_exit_metadata_starts_on_a_new_line_after_an_incomplete_native_stack(crash_logs):
  trace = "[CLUSTER_PROCESS_START] pid=4595 native_bootstrap=1\nFatal Python error: Segmentation fault\n  File "
  (crash_logs / "cluster_crash.log").write_text(trace)
  cluster_logging.record_process_exit(4595, -signal.SIGSEGV)
  persistent = (crash_logs / "cluster_crash.log").read_text()
  assert persistent.startswith(trace + "\n[")
  assert persistent.count("Fatal Python error") == 1
  assert "pid=4595 exit_code=-11 reason=SIGSEGV" in persistent


def test_python_summary_stays_on_one_line_without_large_or_chained_tracebacks(crash_logs, capsys):
  try:
    try:
      raise OSError("original native dependency error")
    except OSError as cause:
      raise RuntimeError("multiline failure\n" + "long detail " * 2000 + " end of error") from cause
  except RuntimeError as error:
    cluster_logging.record_crash(error, "test")
  summary = (crash_logs / "cluster_debug.log").read_text()
  assert len(summary.splitlines()) == 1
  assert len(summary.encode()) < 2048
  assert "RuntimeError: multiline failure" in summary
  assert "end of error" in summary
  assert "original native dependency error" not in summary
  assert "original native dependency error" in (crash_logs / "cluster_crash.log").read_text()
  assert "original native dependency error" in capsys.readouterr().err


@pytest.mark.parametrize("code,expected_stop,crash", [(0, False, False), (-signal.SIGINT, True, False),
                                                  (1, False, True), (-signal.SIGSEGV, False, True), (-9, True, True)])
def test_parent_reports_exit_without_needing_child_traceback(crash_logs, capsys, code, expected_stop, crash):
  cluster_logging.record_process_exit(123, code, expected_stop)
  output = capsys.readouterr().err
  assert "[CLUSTER_PROCESS_EXIT] pid=123" in output
  assert f"exit_code={code}" in output
  assert ("[CLUSTER_CRASH]" in (crash_logs / "cluster_crash.log").read_text()) is crash
  collected = (crash_logs / "cluster_debug.log").read_text()
  assert "[CLUSTER_PROCESS_EXIT] pid=123" in collected
  assert ("[CLUSTER_CRASH]" in collected) is crash


def test_parent_exit_is_visible_even_if_crash_log_cannot_be_written(crash_logs, monkeypatch, capsys):
  monkeypatch.setattr(cluster_logging, "CRASH", replace(cluster_logging.CRASH, path=str(crash_logs / "missing/cluster_crash.log")))
  cluster_logging.record_process_exit(123, 1)
  assert "exit_code=1 reason=error_exit" in capsys.readouterr().err
  assert "exit_code=1 reason=error_exit" in (crash_logs / "cluster_debug.log").read_text()


def test_unwritable_upload_log_does_not_prevent_persistent_crash_record(crash_logs, monkeypatch, capsys):
  monkeypatch.setattr(cluster_logging, "DEBUG", replace(cluster_logging.DEBUG, path=str(crash_logs / "missing/cluster_debug.log")))
  cluster_logging.record_process_exit(123, -signal.SIGSEGV)
  assert "reason=SIGSEGV" in capsys.readouterr().err
  assert "reason=SIGSEGV" in (crash_logs / "cluster_crash.log").read_text()


def test_unwritable_debug_log_does_not_prevent_python_crash_trace(crash_logs, monkeypatch, capsys):
  monkeypatch.setattr(cluster_logging, "DEBUG", replace(cluster_logging.DEBUG, path=str(crash_logs / "missing/cluster_debug.log")))
  try:
    raise ValueError("original Python failure")
  except ValueError as error:
    cluster_logging.record_crash(error, "test")
  persistent = (crash_logs / "cluster_crash.log").read_text()
  assert "Traceback (most recent call last)" in persistent
  assert "ValueError: original Python failure" in persistent
  assert "ValueError: original Python failure" in capsys.readouterr().err

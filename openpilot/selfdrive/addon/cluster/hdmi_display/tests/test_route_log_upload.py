import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.addon.cluster.hdmi_display.route_log_upload import current_route_log_targets


ROUTE = "00000105--83a6ca921e"
SCRIPTS = Path(__file__).resolve().parents[6] / "scripts"
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")


def segment(root, name, files=("rlog.zst", "qlog.zst")):
  folder = root / name
  folder.mkdir()
  for filename in files:
    (folder / filename).write_bytes(b"recorded")
  return folder


def test_c4_selector_uses_only_the_current_route_and_tracks_active_segments(tmp_path, monkeypatch):
  second = segment(tmp_path, ROUTE + "--2", ("rlog.bz2", "qlog.bz2"))
  tenth = segment(tmp_path, ROUTE + "--10")
  active = segment(tmp_path, ROUTE + "--11", ("rlog.zst", "qlog.zst", "rlog.lock"))
  segment(tmp_path, "00000104--b325846736--3")  # A newer directory is still irrelevant.
  partial = segment(tmp_path, ROUTE + "--15", ("rlog.zst", "qcamera.ts", "qlog.zst.partial"))
  empty = segment(tmp_path, ROUTE + "--16")
  (empty / "rlog.zst").write_bytes(b"")
  (empty / "qlog.zst").write_bytes(b"")
  segment(tmp_path, ROUTE + "--０")
  get = Mock(return_value=ROUTE)
  monkeypatch.setitem(sys.modules, "openpilot.common.params", stub(Params=lambda: stub(get=get)))

  assert current_route_log_targets(root=tmp_path) == ((second, tenth, partial), 1)
  get.assert_called_once_with("CurrentRoute")
  assert current_route_log_targets(tmp_path, ROUTE, include_recording=True) == ((second, tenth, partial, empty, active), 1)


@pytest.mark.parametrize("name", ["", "00000105", "../" + ROUTE, ROUTE + "--0", f"{ROUTE}/*"])
def test_missing_or_invalid_route_does_not_fall_back(tmp_path, name):
  segment(tmp_path, ROUTE + "--0")
  with pytest.raises(ValueError, match="Current drive route"):
    current_route_log_targets(root=tmp_path, route=name)
  assert current_route_log_targets(root=tmp_path / "missing", route=ROUTE) == ((), 0)


@pytest.fixture
def upload_command(tmp_path):
  if BASH is None:
    pytest.skip("Bash required for the route upload script")
  script = tmp_path / "realdata_upload.sh"
  script.write_bytes((SCRIPTS / script.name).read_text(encoding="utf-8").encode("utf-8"))
  (tmp_path / "ftp_upload_utils.sh").write_bytes(rb"""
readonly FTP_DEFAULT_DIR="tmux_log"
log() { printf '%s %s\n' "$1" "$2"; }
check_network() { echo 'Unexpected dependency on a GitHub probe' >&2; return 1; }
get_param() { printf '%s\n' "$1"; }
sleep() {
  if [[ $1 == 2 ]]; then return 0; fi
  if [[ $TEST_CLOSE == finish ]]; then
    printf 'CLOSED\n'
    rm -- "$TEST_RECORDING/rlog.lock"
  else
    SECONDS=$((SECONDS + 91))
  fi
}
ftp_upload_file() {
  printf 'UPLOAD %s\n' "$2"
  if [[ -n $TEST_INTERRUPT && ! -f "$TEST_RECORDING/attempt" ]]; then
    touch "$TEST_RECORDING/attempt"
    return "$TEST_INTERRUPT"
  fi
  if [[ ${TEST_CLOSE:-} == relock && $1 == "$TEST_RECORDING/qlog.zst" ]]; then
    touch "$TEST_RECORDING/rlog.lock"
  fi
  [[ ${1##*/} != "${TEST_FAIL_FILE:-}" ]]
}
""")

  def run(*paths, logs_only=True, fail_file="", wait_closed="", interrupt=""):
    args = ["--logs-only"] if logs_only else []
    if wait_closed:
      args.append("--wait-closed")
    return subprocess.run([BASH, script.as_posix(), *args, *(path.as_posix() for path in paths)],
                          capture_output=True, text=True, timeout=15,
                          env={**os.environ, "TEST_FAIL_FILE": fail_file, "TEST_CLOSE": wait_closed, "TEST_INTERRUPT": interrupt,
                               "TEST_RECORDING": paths[-1].as_posix()})
  return run


@pytest.mark.parametrize("code", ["6", "7", "18", "55", "56"])
def test_route_retries_interrupted_file_without_github(tmp_path, upload_command, code):
  folder = segment(tmp_path, ROUTE + "--26")
  result = upload_command(folder, interrupt=code)
  assert result.returncode == 0, result.stderr
  attempts = [line for line in result.stdout.splitlines() if line.startswith("UPLOAD ")]
  assert len(attempts) == 3 and attempts[0] == attempts[1]
  assert "uploaded=2 failed=0 skipped=0" in result.stdout


def test_dashboard_waits_for_locked_tail_and_reports_ftp_login_failure(tmp_path, upload_command):
  folder = segment(tmp_path, ROUTE + "--26", ("qlog.zst", "rlog.zst", "qcamera.ts", "rlog.lock"))
  result = upload_command(folder, logs_only=False, wait_closed="finish")
  assert result.returncode == 0 and "uploaded=3 failed=0 skipped=0" in result.stdout
  assert result.stdout.index("CLOSED") < result.stdout.index("UPLOAD ")
  result = upload_command(folder, logs_only=False, interrupt="67")
  assert result.returncode == 1 and "issue=transfer segment=26 curl=67" in result.stdout
  assert result.stdout.count("UPLOAD ") == 1


def test_combined_upload_sends_closed_segments_then_waits_for_tail(tmp_path, upload_command):
  complete = segment(tmp_path, ROUTE + "--0")
  tail = segment(tmp_path, ROUTE + "--1", ("rlog.zst", "qlog.zst", "rlog.lock", "qcamera.ts"))
  stalled = upload_command(complete, tail, wait_closed="timeout")
  assert stalled.returncode == 2 and "uploaded=2 failed=0 skipped=1" in stalled.stdout
  assert "issue=recording segment=1" in stalled.stdout
  assert f"/{tail.name}/" not in stalled.stdout
  closed = upload_command(complete, tail, wait_closed="finish")
  assert closed.returncode == 0, closed.stderr
  assert closed.stdout.index(f"/{complete.name}/qlog") < closed.stdout.index("CLOSED") < closed.stdout.index(f"/{tail.name}/rlog")
  assert "uploaded=4 failed=0 skipped=0" in closed.stdout and "qcamera.ts" not in closed.stdout


def test_combined_upload_reports_a_segment_with_no_usable_logs(tmp_path, upload_command):
  complete = segment(tmp_path, ROUTE + "--0")
  missing = segment(tmp_path, ROUTE + "--1", ("qcamera.ts", "rlog.zst.tmp", "qlog.zst"))
  (missing / "qlog.zst").write_bytes(b"")
  targets, recording = current_route_log_targets(tmp_path, ROUTE, include_recording=True)
  assert targets == (complete, missing) and recording == 0
  result = upload_command(*targets)
  assert result.returncode == 2
  assert "uploaded=2 failed=0 skipped=1" in result.stdout
  assert f"/{missing.name}/" not in result.stdout


def test_logs_only_upload_keeps_nas_layout_and_legacy_dashboard_mode(tmp_path, upload_command):
  folder = segment(tmp_path, ROUTE + "--0", ("rlog.zst", "qlog.zst", "qcamera.ts", "rlog.zst.tmp", "dcamera.hevc"))
  output = upload_command(folder)
  assert output.returncode == 0, output.stderr
  assert "ROUTE_LOG_UPLOAD_RESULT uploaded=2 failed=0 skipped=0" in output.stdout
  uploads = [line for line in output.stdout.splitlines() if line.startswith("UPLOAD ")]
  assert all(line.startswith("UPLOAD /tmux_log/") and f"_CarName_DongleId/{folder.name}/" in line for line in uploads)
  assert [line.rsplit("/", 1)[-1] for line in uploads] == ["qlog.zst", "rlog.zst"]

  dashboard = upload_command(folder, logs_only=False)
  assert dashboard.returncode == 0, dashboard.stderr
  assert f"/{folder.name}/qcamera.ts" in dashboard.stdout
  assert "ROUTE_LOG_UPLOAD_RESULT uploaded=3 failed=0 skipped=0" in dashboard.stdout
  assert ".tmp" not in dashboard.stdout and "dcamera" not in dashboard.stdout


def test_parked_upload_covers_the_whole_route_before_newest_raw_segment(tmp_path, upload_command):
  folders = [segment(tmp_path, ROUTE + f"--{i}") for i in (0, 1, 2)]
  result = upload_command(*folders)
  assert result.returncode == 0, result.stderr
  uploads = [line.rsplit("/", 2)[-2:] for line in result.stdout.splitlines() if line.startswith("UPLOAD ")]
  expected = [[folder.name, "qlog.zst"] for folder in folders]
  assert uploads == expected + [[folder.name, "rlog.zst"] for folder in reversed(folders)]
  changed = upload_command(*folders, wait_closed="relock")
  assert changed.returncode == 2 and "uploaded=5 failed=0 skipped=1" in changed.stdout
  assert f"/{folders[-1].name}/rlog.zst" not in changed.stdout


def test_dashboard_upload_does_not_report_success_for_missing_or_failed_recordings(tmp_path, upload_command):
  failed = segment(tmp_path, ROUTE + "--0", ("rlog.zst", "qlog.zst", "qcamera.ts"))
  missing = segment(tmp_path, ROUTE + "--1", ("qlog.zst",))
  locked = segment(tmp_path, ROUTE + "--2", ("rlog.zst", "qlog.zst", "rlog.lock"))
  good = segment(tmp_path, ROUTE + "--3", ("rlog.bz2", "qlog.bz2"))
  result = upload_command(failed, missing, locked, good, logs_only=False, fail_file="rlog.zst")
  assert result.returncode == 2
  assert "ROUTE_LOG_UPLOAD_RESULT uploaded=5 failed=2 skipped=1" in result.stdout
  assert f"Completed segment {failed.name}" not in result.stdout and "Route upload complete" not in result.stdout
  assert f"Completed segment {good.name}" in result.stdout
  assert f"/{locked.name}/" not in result.stdout
  result = upload_command(missing, locked, logs_only=False, fail_file="qlog.zst")
  assert result.returncode == 1 and "Route upload complete" not in result.stdout


def test_logs_only_reports_partial_or_total_failure_and_checks_pairs_again(tmp_path, upload_command):
  complete = segment(tmp_path, ROUTE + "--0", ("rlog.bz2", "qlog.bz2"))
  active = segment(tmp_path, ROUTE + "--1", ("rlog.zst", "qlog.zst", "rlog.lock"))
  incomplete = segment(tmp_path, ROUTE + "--2", ("rlog.zst", "qcamera.ts"))
  no_logs = segment(tmp_path, ROUTE + "--3", ("qcamera.ts",))

  partial = upload_command(complete, active, incomplete, no_logs, fail_file="qlog.bz2")
  assert partial.returncode == 2, partial.stderr
  assert "ROUTE_LOG_UPLOAD_RESULT uploaded=2 failed=2 skipped=2" in partial.stdout
  uploads = [line for line in partial.stdout.splitlines() if line.startswith("UPLOAD ")]
  assert len(uploads) == 3
  assert uploads[0].endswith(f"/{complete.name}/qlog.bz2")
  assert uploads[1].endswith(f"/{incomplete.name}/rlog.zst")
  assert uploads[2].endswith(f"/{complete.name}/rlog.bz2")
  failed = upload_command(active, no_logs)
  assert failed.returncode == 1
  assert "ROUTE_LOG_UPLOAD_RESULT uploaded=0 failed=0 skipped=2" in failed.stdout

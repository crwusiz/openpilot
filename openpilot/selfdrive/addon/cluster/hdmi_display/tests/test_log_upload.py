import ast
import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.addon.cluster.cluster_logging import CRASH
from openpilot.selfdrive.addon.cluster.hdmi_display.maintenance import ACTION, ClusterActions, run_command
from openpilot.selfdrive.addon.cluster.hdmi_display.route_log_upload import current_route_log_targets


ROOT = Path(__file__).resolve().parents[6]
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")
pytestmark = pytest.mark.skipif(not BASH, reason="Bash is needed to check cluster log uploads")


def _bash_path(path):
  path = Path(path).as_posix()
  return "/" + path[0].lower() + path[2:] if os.name == "nt" else path


@pytest.fixture
def sandbox(tmp_path):
  root = tmp_path / "checkout with spaces"
  scripts = root / "scripts"
  scripts.mkdir(parents=True)
  # Use only mocked FTP, so running this script cannot contact any server.
  for script in ("log_upload.sh", "realdata_upload.sh"):
    (scripts / script).write_text((ROOT / "scripts" / script).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
  (scripts / "ftp_upload_utils.sh").write_text('''FTP_HOST=mock
FTP_DEFAULT_DIR=logs
YELLOW='' NC=''
check_network() { return 0; }
log() { printf '%s: %s\\n' "$1" "$2"; }
get_param() {
  case "$1" in
    CarName) printf 'TEST_CAR' ;;
    DongleId) printf 'test-dongle' ;;
    ClusterEnable) printf '%s' "${MOCK_CLUSTER_ENABLE-1}" ;;
    ClusterDisplayTransport) printf '%s' "${MOCK_CLUSTER_TRANSPORT-network}" ;;
    *) printf 'Unknown' ;;
  esac
}
ftp_upload_file() {
  printf '%s\\n' "$2" >> "$MOCK_UPLOAD_NAMES"
  printf '%s\\n' "${*:3}" >> "$MOCK_UPLOAD_OPTIONS"
  if [[ ${MOCK_PARTIAL_C4:-} && ${1##*/} == cluster_debug.log ]]; then
    if [[ ! -f $MOCK_UPLOADED_DIR/cluster_debug.log || ${MOCK_ALWAYS_FAIL:-} == 1 ]]; then
      printf 'C4 dri' > "$MOCK_UPLOADED_DIR/cluster_debug.log"
      return "$MOCK_PARTIAL_C4"
    fi
  fi
  if [[ -n ${MOCK_LIVE_LOG:-} ]]; then
    local initial_bytes
    initial_bytes=$(wc -c < "$1")
    case "${MOCK_LIVE_CHANGE:-append}" in
      append) printf 'new driving records\\n' >> "$MOCK_LIVE_LOG" ;;
      truncate) printf 'reset\\n' > "$MOCK_LIVE_LOG" ;;
      rotate) mv -- "$MOCK_LIVE_LOG" "$MOCK_LIVE_LOG.1"; printf 'rotated\\n' > "$MOCK_LIVE_LOG" ;;
    esac
    if [[ $(wc -c < "$1") != "$initial_bytes" ]]; then
      printf 'curl: (18) Uploaded unaligned file size\\n' >&2
      return 1
    fi
  fi
  if [[ ${MOCK_UPLOAD_FAIL:-} == 1 ]]; then
    printf 'curl: (7) Failed to connect\\n' >&2
    return 1
  fi
  cp -- "$1" "$MOCK_UPLOADED_DIR/$(basename "$1")"
  chmod u+w "$MOCK_UPLOADED_DIR/$(basename "$1")"
  local archive_name
  archive_name=$(basename "$2")
  cp -- "$1" "$MOCK_UPLOADED_DIR/${archive_name//:/_}"
  chmod u+w "$MOCK_UPLOADED_DIR/${archive_name//:/_}"
  if [[ $(basename "$1") == cluster_debug.log && ${MOCK_INTERRUPT_C4:-} == 1 ]]; then exit 143; fi
  if [[ $(basename "$1") == cluster_pi_debug.log && ${MOCK_INTERRUPT_PI:-} == 1 ]]; then exit 143; fi
  if [[ $(basename "$1") == cluster_crash.log && ${MOCK_INTERRUPT_CRASH:-} == 1 ]]; then exit 143; fi
  if [[ $(basename "$1") == cluster_pi_debug.log && ${MOCK_FAIL_RETRY_ONLY:-} == 1 && ${*:3} == *'--max-time 10'* ]]; then
    printf 'mock FTP retry error\\n' >&2
    return 1
  fi
  if [[ $(basename "$1") == cluster_debug.log && ${MOCK_C4_UPLOAD_FAIL:-} == 1 ]]; then return 1; fi
  if [[ $(basename "$1") == driving_debug.log && ${MOCK_DRIVING_UPLOAD_FAIL:-} == 1 ]]; then return 1; fi
  if [[ $(basename "$1") == navi_tbt_debug.log && ${MOCK_TBT_UPLOAD_FAIL:-} == 1 ]]; then return 1; fi
  if [[ $(basename "$1") == cluster_pi_debug.log && ${MOCK_PI_UPLOAD_FAIL:-} == 1 ]]; then return 1; fi
  if [[ $(basename "$1") == cluster_crash.log && ${MOCK_CRASH_UPLOAD_FAIL:-} == 1 ]]; then return 1; fi
  if [[ $(basename "$1") == cluster_crash.log.1 && ${MOCK_ROTATED_CRASH_UPLOAD_FAIL:-} == 1 ]]; then return 1; fi
}
''', encoding="utf-8", newline="\n")
  collector = root / "openpilot/selfdrive/addon/cluster/hdmi_display/pi_log_collector.py"
  collector.parent.mkdir(parents=True)
  exporter = root / "openpilot/selfdrive/addon/dashboard/dashboard_driving_log.py"
  exporter.parent.mkdir()
  shutil.copyfile(ROOT / exporter.relative_to(root), exporter)
  shutil.copyfile(ROOT / "openpilot/selfdrive/addon/cluster/camera_metrics.py", collector.parent.parent / "camera_metrics.py")
  collector.write_text('''import argparse
import os
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument('--c4-log')
parser.add_argument('--output')
args = parser.parse_args()
if os.name == 'nt' and args.output.startswith('/'):
  args.output = args.output[1] + ':' + args.output[2:]
with Path(os.environ['MOCK_COLLECT_CALLS']).open('a') as calls:
  calls.write(args.c4_log + '\\n')
failed = os.environ.get('MOCK_COLLECT_FAIL') == '1'
content = 'Collection status: failed\\nFailure: SSH unavailable\\n' if failed else 'Collection status: ok\\n[CLUSTER_RX_PERF] display_fps=20\\n'
if os.environ.get('MOCK_COLLECT_SKIP') == '1':
  content = 'Collection status: skipped\\nSkip reason: USB transport only\\n'
Path(args.output).write_text(content)
raise SystemExit(1 if failed else 0)
''', encoding="utf-8", newline="\n")
  (tmp_path / "uploaded").mkdir()
  (tmp_path / "temporary files").mkdir()
  (tmp_path / "cluster_debug.log").write_text("C4 driving log\n", encoding="utf-8")
  (tmp_path / "navi_debug.log").write_text("2026-11-30 12:00:00.000 [INFO] navigation sample\n", encoding="utf-8")
  return root


def _upload_env(root):
  parent = root.parent
  return {"CLUSTER_PYTHON": Path(sys.executable).as_posix(),
          "MOCK_UPLOAD_NAMES": _bash_path(parent / "upload-names.txt"), "MOCK_UPLOADED_DIR": _bash_path(parent / "uploaded"),
          "MOCK_UPLOAD_OPTIONS": _bash_path(parent / "upload-options.txt"),
          "MOCK_COLLECT_CALLS": (parent / "collector-call.txt").as_posix(), "TMPDIR": _bash_path(parent / "temporary files")}


def _upload(root, filename="cluster_debug.log", *, driving_snapshot=None, **extra_env):
  parent = root.parent
  env = {**os.environ, **_upload_env(root), **extra_env}
  args = ["--driving", _bash_path(driving_snapshot)] if driving_snapshot is not None else []
  return subprocess.run([BASH, _bash_path(root / "scripts/log_upload.sh"), *args, _bash_path(parent / filename)],
                        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20, check=False)


def _temporary_work_files(root):
  # The shared upload/reset lock deliberately survives completed work so every
  # process continues to use the same inode. It contains no saved log contents.
  return [path for path in (root.parent / "temporary files").iterdir() if path.name != "openpilot_log_upload.lock"]


@pytest.mark.skipif(os.name == "nt", reason="Git Bash does not provide the Linux flock utility")
def test_active_reset_excludes_upload_before_snapshot_or_network(sandbox):
  lock = _bash_path(sandbox.parent / "temporary files/openpilot_log_upload.lock")
  holder = subprocess.Popen([BASH, "-c", 'exec flock -x "$1" bash -c \'printf "ready\\n"; read -r release\'', "lock-test", lock],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
  try:
    assert holder.stdout.readline().strip() == "ready"
    result = _upload(sandbox)
    assert result.returncode != 0
    assert "Log reset is in progress" in result.stdout
    assert not (sandbox.parent / "upload-names.txt").exists()
    assert not (sandbox.parent / ".cluster-pi-pending").exists()
  finally:
    holder.communicate("release\n", timeout=10)


def test_reset_lock_failure_does_not_snapshot_or_upload(sandbox):
  startup = sandbox.parent / "mock-lock.sh"
  startup.write_text('flock() { printf "lock %s\\n" "$*"; return 1; }\n', encoding="utf-8", newline="\n")
  result = _upload(sandbox, BASH_ENV=_bash_path(startup))
  assert result.returncode != 0
  assert "lock -s -w 5 7" in result.stdout
  assert "Log reset is in progress" in result.stdout
  assert not (sandbox.parent / "upload-names.txt").exists()
  assert not (sandbox.parent / ".cluster-pi-pending").exists()


def test_cluster_uploads_c4_driving_and_pi_with_identical_prefix_and_cleans_private_temp(sandbox):
  (sandbox.parent / "swaglog.1").write_text(
    '{"created":1796036400,"msg":{"event$s":"selfdrived.lagging","processing_max_ms$f":27.5}}\n', encoding="utf-8",
  )
  result = _upload(sandbox)
  assert result.returncode == 0, result.stderr
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert len(names) == 3
  assert names[0].endswith("_TEST_CAR_test-dongle_cluster_debug.log")
  prefix = names[0].removesuffix("cluster_debug.log")
  assert names[1:] == [prefix + "driving_debug.log", prefix + "cluster_pi_debug.log"]
  assert (sandbox.parent / "uploaded/cluster_debug.log").read_text() == "C4 driving log\n"
  driving = (sandbox.parent / "uploaded/driving_debug.log").read_text()
  assert "[NAVI] [INFO] navigation sample" in driving
  assert '[SELFDRIVED] [INFO] selfdrived.lagging {"processing_max_ms":27.5}' in driving
  assert "display_fps=20" in (sandbox.parent / "uploaded/cluster_pi_debug.log").read_text()
  assert "CLUSTER_PI_LOG_WARNING:" not in result.stdout
  assert not _temporary_work_files(sandbox)


@pytest.mark.parametrize("dashboard", [False, True])
def test_driving_upload_includes_current_segments_only_from_park_button(sandbox, monkeypatch, dashboard):
  primary = sandbox.parent / "cluster_debug.log"
  tbt = sandbox.parent / "navi_tbt_debug.log"
  tbt.write_bytes(b"2026-12-06 12:00:00.000 [INFO] [TBT] type=13 distance_m=3\n")
  for key, value in _upload_env(sandbox).items():
    monkeypatch.setenv(key, value)
  route = "00000001--0123456789"
  segment = sandbox / (route + "--0")
  segment.mkdir()
  for name in ("rlog.zst", "qlog.zst", "qcamera.ts", "rlog.lock"):
    (segment / name).write_bytes(b"recording")
  snapshot = "2026-12-06 12:00:00.000 [NAVI] [INFO] 주행\n"

  async def run_script(command, budget_s):
    cmd = [BASH, *(_bash_path(arg) if Path(arg).is_absolute() else arg for arg in command[1:])]
    if command[1].endswith("realdata_upload.sh"):
      assert not dashboard
      assert command[2:] == ["--logs-only", "--wait-closed", str(segment)]
      (segment / "rlog.lock").unlink()
    return await run_command(cmd, min(90.0, budget_s))

  async def press_button():
    def targets(**kwargs):
      assert not dashboard
      return current_route_log_targets(sandbox, **{"route": route, **kwargs})

    actions = ClusterActions(scripts=sandbox / "scripts", log_file=primary, park_check=lambda: True, runner=run_script,
                             segment_targets=targets)
    if dashboard:
      return await actions.upload_driving_log(snapshot)
    peer = "192.0.2.1"
    actions.submit(ACTION.park_upload, peer, "a" * 32, peer)
    await asyncio.gather(*actions.tasks)
    return actions.status(peer, peer)

  assert asyncio.run(press_button())["state"] == "succeeded"
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  prefix = names[0].removesuffix("driving_debug.log" if dashboard else primary.name)
  expected = sorted(prefix + name for name in (primary.name, "driving_debug.log", tbt.name, "cluster_pi_debug.log"))
  if dashboard:
    assert sorted(names) == expected
    assert (segment / "rlog.lock").exists()
  else:
    assert sorted(names[:-2]) == expected
    assert [name.split("/")[-2:] for name in names[-2:]] == [[segment.name, "qlog.zst"], [segment.name, "rlog.zst"]]
  uploaded = sandbox.parent / "uploaded"
  assert (uploaded / primary.name).read_bytes() == primary.read_bytes()
  assert (uploaded / tbt.name).read_bytes() == tbt.read_bytes()
  timeline = (uploaded / "driving_debug.log").read_text(encoding="utf-8")
  if dashboard:
    assert timeline == snapshot
  else:
    assert "navigation sample" in timeline
    assert "[NAVI_TBT] [INFO] [TBT] type=13 distance_m=3" in timeline
  assert "Collection status: ok" in (uploaded / "cluster_pi_debug.log").read_text(encoding="utf-8")


@pytest.fixture
def viewed_driving_snapshot(tmp_path):
  # The dashboard keeps the viewed export in a private directory, away from live companion logs.
  view = tmp_path / "dashboard snapshot" / "driving_debug.log"
  view.parent.mkdir()
  view.write_bytes(b"2026-12-07 12:01:00.000 [NAVI_TBT] [INFO] [TBT] type=13 distance_m=3\n")
  return view


@pytest.mark.parametrize("enabled,transport", [("1", "network"), ("1", "usb"), ("0", "network")])
def test_dashboard_uploads_viewed_driving_raw_tbt_and_cluster_with_pi_only_on_network(sandbox, viewed_driving_snapshot, enabled, transport):
  raw_tbt = sandbox.parent / "navi_tbt_debug.log"
  raw_tbt.write_bytes(b"2026-12-07 12:02:00.000 [INFO] [TBT] guidance stale age_s=5.0\n")
  (sandbox.parent / "cluster_crash.log").write_bytes(b"old cluster crash\n")
  (sandbox.parent / "cluster_crash.log.1").write_bytes(b"older cluster crash\n")
  result = _upload(sandbox, driving_snapshot=viewed_driving_snapshot, MOCK_CLUSTER_ENABLE=enabled, MOCK_CLUSTER_TRANSPORT=transport)
  assert result.returncode == 0, result.stderr + result.stdout
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  expected = ["driving_debug.log", "navi_tbt_debug.log", "cluster_debug.log"]
  pi_enabled = enabled == "1" and transport == "network"
  if pi_enabled:
    expected.append("cluster_pi_debug.log")
  prefix = next(name.removesuffix("driving_debug.log") for name in names if name.endswith("_driving_debug.log"))
  assert sorted(names) == sorted(prefix + name for name in expected)
  uploaded = sandbox.parent / "uploaded"
  assert (uploaded / "driving_debug.log").read_bytes() == viewed_driving_snapshot.read_bytes()
  assert (uploaded / raw_tbt.name).read_bytes() == raw_tbt.read_bytes()
  assert (uploaded / "cluster_debug.log").read_bytes() == (sandbox.parent / "cluster_debug.log").read_bytes()
  assert sandbox.parent.joinpath("collector-call.txt").exists() is pi_enabled


def test_dashboard_retries_original_viewed_driving_snapshot_without_live_cluster_log(sandbox, viewed_driving_snapshot):
  (sandbox.parent / "cluster_debug.log").unlink()
  tbt = sandbox.parent / "navi_tbt_debug.log"
  tbt.write_bytes(b"2026-12-07 12:02:00.000 [INFO] [TBT] guidance unavailable\n")
  original = viewed_driving_snapshot.read_bytes()
  first = _upload(sandbox, driving_snapshot=viewed_driving_snapshot, MOCK_CLUSTER_TRANSPORT="usb", MOCK_DRIVING_UPLOAD_FAIL="1")
  assert first.returncode != 0
  job, = (sandbox.parent / ".cluster-pi-pending").glob("pending.*")
  prefix = (job / "prefix").read_text().strip()
  tbt.unlink()
  viewed_driving_snapshot.write_bytes(b"Newer viewed export\n")
  second = _upload(sandbox, driving_snapshot=viewed_driving_snapshot, MOCK_CLUSTER_TRANSPORT="usb")
  assert second.returncode == 0, second.stderr + second.stdout
  uploaded = sandbox.parent / "uploaded"
  assert uploaded.joinpath(f"{prefix}_driving_debug.log".replace(":", "_")).read_bytes() == original
  assert uploaded.joinpath(f"{prefix}_navi_tbt_debug.log".replace(":", "_")).is_file()
  assert (uploaded / "driving_debug.log").read_bytes() == viewed_driving_snapshot.read_bytes()
  assert not (uploaded / "cluster_debug.log").exists()
  assert not job.exists()


def test_failed_driving_upload_retries_original_snapshot_with_same_prefix_without_pi(sandbox):
  first = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb", MOCK_DRIVING_UPLOAD_FAIL="1")
  assert first.returncode == 0
  assert "CLUSTER_LOG_WARNING: driving_debug.log" in first.stdout
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  prefix = job.joinpath("prefix").read_text().strip()
  original = job.joinpath("driving_debug.log").read_bytes()
  (sandbox.parent / "navi_debug.log").write_text("2026-11-30 12:01:00.000 [INFO] later navigation sample\n", encoding="utf-8")

  second = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert second.returncode == 0, second.stderr
  assert "CLUSTER_LOG_WARNING:" not in second.stdout
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert names.count(f"/logs/{prefix}_cluster_debug.log") == 1
  assert names.count(f"/logs/{prefix}_driving_debug.log") == 2
  assert (sandbox.parent / "uploaded" / f"{prefix}_driving_debug.log".replace(":", "_")).read_bytes() == original
  assert b"later navigation sample" in (sandbox.parent / "uploaded/driving_debug.log").read_bytes()
  assert not job.exists()


def test_failed_tbt_companion_retries_the_saved_log_with_the_same_c4_prefix(sandbox):
  live = sandbox.parent / "navi_tbt_debug.log"
  original = b"2026-12-06 12:00:00.000 [INFO] [NAVDY TBT] type=13 distance_m=3\n"
  live.write_bytes(original)
  live.with_suffix(".log.1").write_bytes(b"older navigation run\n")

  first = _upload(sandbox, MOCK_TBT_UPLOAD_FAIL="1")
  assert first.returncode == 0, first.stderr
  assert "CLUSTER_LOG_WARNING: navi_tbt_debug.log" in first.stdout
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  prefix = job.joinpath("prefix").read_text().strip()
  assert (job / live.name).read_bytes() == original
  assert job.joinpath("pi_uploaded").is_file()

  newer = b"2026-12-06 12:01:00.000 [INFO] [NAVDY ROUTE] points=1000\n"
  live.write_bytes(newer)
  retry = _upload(sandbox)
  assert retry.returncode == 0, retry.stderr
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert names.count(f"/logs/{prefix}_cluster_debug.log") == 1
  assert names.count(f"/logs/{prefix}_navi_tbt_debug.log") == 2
  assert all(not name.endswith("navi_tbt_debug.log.1") for name in names)
  archived = f"{prefix}_navi_tbt_debug.log".replace(":", "_")
  assert (sandbox.parent / "uploaded" / archived).read_bytes() == original
  assert (sandbox.parent / "uploaded" / live.name).read_bytes() == newer
  assert not job.exists()


def test_tbt_truncated_during_snapshot_is_omitted_from_upload(sandbox):
  sandbox.parent.joinpath("navi_tbt_debug.log").write_text("current navigation\n")
  startup = sandbox.parent / "truncate-tbt.sh"
  startup.write_text('''cp() {
  if [[ ${!#} == */.navi_tbt_debug.log.snapshot ]]; then : > "$2"; fi
  command cp "$@"
}
''', encoding="utf-8", newline="\n")
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb", BASH_ENV=_bash_path(startup))
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  prefix = names[0].removesuffix("cluster_debug.log")
  assert names == [prefix + "cluster_debug.log", prefix + "driving_debug.log"]


def test_failed_driving_collection_warns_and_keeps_cluster_uploads(sandbox):
  exporter = sandbox / "openpilot/selfdrive/addon/dashboard/dashboard_driving_log.py"
  exporter.write_text('print("partial export")\nraise SystemExit(1)\n', encoding="utf-8")
  result = _upload(sandbox)
  assert result.returncode == 0, result.stderr
  assert "CLUSTER_LOG_WARNING: Driving" in result.stdout
  assert not (sandbox.parent / "uploaded/driving_debug.log").exists()
  assert (sandbox.parent / "uploaded/cluster_debug.log").exists()
  assert (sandbox.parent / "uploaded/cluster_pi_debug.log").exists()
  assert not list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))


def test_interrupted_driving_collection_does_not_publish_incomplete_job(sandbox):
  startup = sandbox.parent / "interrupt-driving-copy.sh"
  startup.write_text('''chmod() {
  if [[ "${!#}" == *".driving_debug.log.snapshot" ]]; then
    printf 'partial' > "${!#}"
    exit 143
  fi
  command chmod "$@"
}
''', encoding="utf-8", newline="\n")
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb", BASH_ENV=startup.as_posix())
  assert result.returncode != 0
  assert not (sandbox.parent / "upload-names.txt").exists()
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  assert job.joinpath(".driving_debug.log.snapshot").read_bytes() == b"partial"

  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode == 0, result.stderr
  assert not job.exists()
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert len(names) == 2
  assert b"navigation sample" in (sandbox.parent / "uploaded/driving_debug.log").read_bytes()


def test_missing_live_cluster_log_still_retries_saved_driving_upload(sandbox):
  assert _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb", MOCK_DRIVING_UPLOAD_FAIL="1").returncode == 0
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  original = job.joinpath("driving_debug.log").read_bytes()
  sandbox.parent.joinpath("cluster_debug.log").unlink()

  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode != 0
  assert "Log file not found" in result.stdout
  assert not job.exists()
  assert sandbox.parent.joinpath("uploaded/driving_debug.log").read_bytes() == original


@pytest.mark.parametrize("enabled,transport", [("1", "network"), ("1", "usb"), ("0", "network"), ("0", "usb")])
def test_cluster_uploads_current_and_rotated_crash_as_unchanged_raw_companions(sandbox, enabled, transport):
  current, previous = b"Fatal Python error:\x00native\xff\n  File", b"older crash\r\n\x00\x80"
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(current)
  sandbox.parent.joinpath("cluster_crash.log.1").write_bytes(previous)
  result = _upload(sandbox, MOCK_CLUSTER_ENABLE=enabled, MOCK_CLUSTER_TRANSPORT=transport)
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  prefix = names[0].removesuffix("cluster_debug.log")
  assert names[1:3] == [prefix + "cluster_crash.log", prefix + "cluster_crash.log.1"]
  assert sandbox.parent.joinpath("uploaded/cluster_crash.log").read_bytes() == current
  assert sandbox.parent.joinpath("uploaded/cluster_crash.log.1").read_bytes() == previous
  pi_enabled = enabled == "1" and transport == "network"
  assert len(names) == (5 if pi_enabled else 4)
  assert sandbox.parent.joinpath("collector-call.txt").exists() is pi_enabled
  assert not list(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))
  assert "CLUSTER_LOG_WARNING:" not in result.stdout


def test_empty_rotated_crash_is_not_uploaded_or_snapshotted(sandbox):
  sandbox.parent.joinpath("cluster_crash.log.1").write_bytes(b"")
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert len(names) == 2 and names[0].endswith("_cluster_debug.log") and names[1].endswith("_driving_debug.log")
  assert not sandbox.parent.joinpath("uploaded/cluster_crash.log.1").exists()
  assert not list(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))


NORMAL_START = b"[2026-10-21 08:32:09] [CLUSTER_PROCESS_START] pid=7329 native_bootstrap=0\n"
NORMAL_EXIT = (b"[2026-10-21 09:15:30] [CLUSTER_PROCESS_EXIT] pid=7329 exit_code=0 reason=normal_exit "
               + b"manager_stop=1 logs=/data/log/cluster_debug.log,/data/log/cluster_crash.log\n")
NORMAL_SHUTDOWN = b"".join(("[2026-11-17 12:20:11] [CLUSTER_SHUTDOWN_STAGE] pid=7329 mono=123.500000 stage="
                            + stage + "\n").encode("ascii") for stage in sorted(CRASH.shutdown_stages))


def test_crash_classification_ignores_only_known_normal_records_and_preserves_bytes(sandbox):
  benign = [b"", b"\n \t\r\n", NORMAL_START + NORMAL_START.replace(b"bootstrap=0", b"bootstrap=1"),
            NORMAL_START + b"\n" + NORMAL_EXIT, NORMAL_EXIT.replace(b"manager_stop=1", b"manager_stop=0"),
            NORMAL_EXIT.replace(b"exit_code=0 reason=normal_exit", b"exit_code=-2 reason=SIGINT"),
            NORMAL_EXIT.replace(b"exit_code=0 reason=normal_exit", b"exit_code=-15 reason=SIGTERM"),
            NORMAL_SHUTDOWN, NORMAL_START + NORMAL_SHUTDOWN + NORMAL_EXIT,
            NORMAL_SHUTDOWN.replace(b"\n", b"\r\n"),
            (NORMAL_START + NORMAL_EXIT).replace(b"\n", b"\r\n")]
  diagnostic = [b"Fatal Python error: Segmentation fault\n", b"Traceback (most recent call last):\n",
                b"[CLUSTER_CRASH] stage=process exit", b"unknown failure\x00\xff\r\n", b"\x00", b"\xff",
                NORMAL_START + b"  File broken\n", NORMAL_START + b"torn native frame",
                NORMAL_START.replace(b"bootstrap=0", b"bootstrap=\x00"),
                NORMAL_START.replace(b"bootstrap=0", b"bootstrap=2"),
                NORMAL_EXIT.replace(b"exit_code=0 reason=normal_exit", b"exit_code=1 reason=error_exit"),
                NORMAL_EXIT.replace(b"exit_code=0 reason=normal_exit", b"exit_code=-9 reason=SIGKILL"),
                NORMAL_EXIT.replace(b"exit_code=0 reason=normal_exit", b"exit_code=-2 reason=SIGINT").replace(b"manager_stop=1", b"manager_stop=0"),
                NORMAL_SHUTDOWN + b"Fatal Python error: Aborted\nThread: native worker\n",
                NORMAL_SHUTDOWN[:-4], NORMAL_SHUTDOWN.replace(b"launcher_finalize_begin", b"unknown_stage"),
                NORMAL_SHUTDOWN.replace(b"mono=123.500000", b"mono=nan"),
                NORMAL_SHUTDOWN.replace(b"mono=123.500000", b"mono=-1.500000"),
                NORMAL_SHUTDOWN.replace(b"mono=123.500000", b"mono=123.5"),
                NORMAL_SHUTDOWN.replace(b"pid=7329", b"pid=-1"),
                NORMAL_SHUTDOWN.replace(b"stage=network_close_end", b"stage=network_close_end detail=unknown"),
                b"[2026-10-21 09:15:30] [CLUSTER_PROCESS_EX", b"\xff" * (300 * 1024),
                NORMAL_START + b"[CLUSTER_CRASH]" + b"x" * (300 * 1024)]
  script = sandbox / "scripts/log_upload.sh"
  source = script.read_text(encoding="utf-8")
  assert source.endswith('main "$@"\n')
  classifier = script.with_name("classify.sh")
  classifier.write_text(source.removesuffix('main "$@"\n') + '''
for filename in "$@"; do
  if crash_log_has_diagnostics "$filename"; then printf 'diagnostic\\n'; else printf 'benign\\n'; fi
done
''', encoding="utf-8", newline="\n")
  paths = []
  for index, content in enumerate(benign + diagnostic):
    path = sandbox.parent / f"classification-{index}.log"
    path.write_bytes(content)
    paths.append(path)
  result = subprocess.run([BASH, _bash_path(classifier), *map(_bash_path, paths)], capture_output=True,
                          text=True, encoding="utf-8", timeout=20, check=False)
  assert result.returncode == 0, result.stderr
  assert result.stdout.splitlines() == ["benign"] * len(benign) + ["diagnostic"] * len(diagnostic)
  assert [path.read_bytes() for path in paths] == benign + diagnostic


@pytest.mark.parametrize("transport", ["network", "usb"])
def test_normal_start_and_exit_crash_files_are_omitted_without_touching_originals(sandbox, transport):
  current = NORMAL_START + b"\n" + NORMAL_SHUTDOWN + NORMAL_EXIT
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(current)
  sandbox.parent.joinpath("cluster_crash.log.1").write_bytes(NORMAL_START)
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT=transport)
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert len(names) == (3 if transport == "network" else 2)
  assert not any("_cluster_crash.log" in name for name in names)
  assert sandbox.parent.joinpath("cluster_crash.log").read_bytes() == current
  assert sandbox.parent.joinpath("cluster_crash.log.1").read_bytes() == NORMAL_START
  assert not list(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))
  assert "CLUSTER_LOG_WARNING:" not in result.stdout


@pytest.mark.parametrize("suffix", [b"Fatal Python error: Aborted\nThread: native worker\n",
                                    b"[CLUSTER_SHUTDOWN_STAGE] pid=7329 mono=123.500000 stage=unknown\n",
                                    b"[2026-11-17 12:20:11] [CLUSTER_SHUTDOWN_STAGE] pid=7329 mono=123.5"])
def test_shutdown_breadcrumbs_do_not_hide_mixed_or_incomplete_crash_uploads(sandbox, suffix):
  content = NORMAL_START + NORMAL_SHUTDOWN + suffix
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(content)
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert len(names) == 3 and names[1].endswith("_cluster_crash.log")
  assert sandbox.parent.joinpath("uploaded/cluster_crash.log").read_bytes() == content
  assert sandbox.parent.joinpath("cluster_crash.log").read_bytes() == content


@pytest.mark.parametrize("filename", ["cluster_crash.log", "cluster_crash.log.1"])
def test_direct_startup_only_crash_upload_is_skipped_but_missing_file_is_an_error(sandbox, filename):
  missing = _upload(sandbox, filename=filename)
  assert missing.returncode == 1
  sandbox.parent.joinpath(filename).write_bytes(NORMAL_START)
  result = _upload(sandbox, filename=filename)
  assert result.returncode == 0, result.stderr
  assert not sandbox.parent.joinpath("upload-names.txt").exists()
  assert "Skipping cluster crash upload" in result.stdout


@pytest.mark.parametrize("saved_pi", [False, True])
def test_legacy_normal_crash_snapshot_is_finished_without_uploading_it_or_losing_pi(sandbox, saved_pi):
  job = sandbox.parent / ".cluster-pi-pending/pending.legacy"
  job.mkdir(parents=True)
  job.joinpath("prefix").write_text("original_saved_prefix\n")
  job.joinpath("lock").touch()
  job.joinpath("cluster_debug.log").write_text("saved C4\n")
  job.joinpath("c4_uploaded").touch()
  job.joinpath("cluster_crash.log").write_bytes(NORMAL_START + NORMAL_EXIT)
  report = b"Collection status: ok\noriginal Pi report\n"
  if saved_pi:
    job.joinpath("cluster_pi_debug.log").write_bytes(report)
    job.joinpath("collection_done").touch()
    job.joinpath("collection_status").write_text("0\n")
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert len(names) == 2 and names[0].endswith("_cluster_debug.log")
  assert job.exists() is saved_pi
  if saved_pi:
    assert job.joinpath("cluster_pi_debug.log").read_bytes() == report
    assert _upload(sandbox).returncode == 0
    assert sandbox.parent.joinpath("uploaded/original_saved_prefix_cluster_pi_debug.log").read_bytes() == report
    assert not job.exists()


def test_fallback_omits_normal_current_crash_but_uploads_rotated_native_failure(sandbox):
  sandbox.parent.joinpath(".cluster-pi-pending").write_text("unusable outbox")
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(NORMAL_START)
  sandbox.parent.joinpath("cluster_crash.log.1").write_bytes(b"native failure\x00\xff")
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert len(names) == 3 and names[1].endswith("_cluster_crash.log.1")
  assert sandbox.parent.joinpath("uploaded/cluster_crash.log.1").read_bytes() == b"native failure\x00\xff"


def test_tmux_retries_use_the_same_capture_identity_in_remote_filename(sandbox):
  sandbox.parent.joinpath("tmux_error.log").write_text("captured tmux failure\n")
  token = "26-10-21-03:57:30-abcdef0123456789"
  first = _upload(sandbox, filename="tmux_error.log", LOG_UPLOAD_PREFIX=token)
  second = _upload(sandbox, filename="tmux_error.log", LOG_UPLOAD_PREFIX=token)
  assert first.returncode == second.returncode == 0
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert names == [f"/logs/{token}_TEST_CAR_test-dongle_tmux_error.log"] * 2
  sandbox.parent.joinpath("navi_debug.log").write_text("navigation log\n")
  assert _upload(sandbox, filename="navi_debug.log", LOG_UPLOAD_PREFIX=token).returncode == 0
  assert token not in sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()[-1]


@pytest.mark.parametrize("token", ["../unsafe", "token\nextra", ""])
def test_invalid_tmux_capture_identity_uses_default_remote_filename(sandbox, token):
  sandbox.parent.joinpath("tmux_error.log").write_text("captured tmux failure\n")
  result = _upload(sandbox, filename="tmux_error.log", LOG_UPLOAD_PREFIX=token)
  assert result.returncode == 0, result.stderr
  name = sandbox.parent.joinpath("upload-names.txt").read_text().strip()
  assert name.startswith("/logs/") and name.endswith("_TEST_CAR_test-dongle_tmux_error.log")
  assert "unsafe" not in name and "extra" not in name


def test_crash_failure_keeps_snapshot_after_pi_success_and_retries_only_the_failed_file(sandbox):
  original = b"original native crash\x00\xff"
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(original)
  sandbox.parent.joinpath("cluster_crash.log.1").write_bytes(b"older crash")
  result = _upload(sandbox, MOCK_CRASH_UPLOAD_FAIL="1")
  assert result.returncode == 0
  assert "CLUSTER_LOG_WARNING:" in result.stdout
  job = next(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))
  prefix = job.joinpath("prefix").read_text().strip()
  assert job.joinpath("cluster_crash.log").read_bytes() == original
  assert job.joinpath("pi_uploaded").is_file()
  assert job.joinpath("cluster_crash.log.1.uploaded").is_file()
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(b"a later crash")
  assert _upload(sandbox).returncode == 0
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert names[5] == f"/logs/{prefix}_cluster_crash.log"
  assert names.count(f"/logs/{prefix}_cluster_pi_debug.log") == 1
  assert names.count(f"/logs/{prefix}_cluster_crash.log.1") == 1
  assert sandbox.parent.joinpath("uploaded", f"{prefix}_cluster_crash.log".replace(":", "_")).read_bytes() == original
  assert not job.exists()


@pytest.mark.parametrize("interrupt", ["MOCK_INTERRUPT_C4", "MOCK_INTERRUPT_CRASH", "MOCK_INTERRUPT_PI"])
def test_interrupted_upload_retries_the_original_raw_crash_with_original_prefix(sandbox, interrupt):
  original = b"native crash before cancellation\x00\xff"
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(original)
  assert _upload(sandbox, **{interrupt: "1"}).returncode != 0
  job = next(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))
  prefix = job.joinpath("prefix").read_text().strip()
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(b"replacement crash")
  result = _upload(sandbox)
  assert result.returncode == 0, result.stderr
  assert sandbox.parent.joinpath("uploaded", f"{prefix}_cluster_crash.log".replace(":", "_")).read_bytes() == original
  assert not job.exists()


def test_disabled_cluster_retries_saved_crash_without_collecting_or_retrying_saved_pi(sandbox):
  original = b"saved native failure\xff"
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(original)
  assert _upload(sandbox, MOCK_CRASH_UPLOAD_FAIL="1", MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  job = next(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))
  prefix = job.joinpath("prefix").read_text().strip()
  pi_report = job.joinpath("cluster_pi_debug.log").read_bytes()
  sandbox.parent.joinpath("cluster_crash.log").unlink()
  result = _upload(sandbox, MOCK_CLUSTER_ENABLE="0")
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert names[4] == f"/logs/{prefix}_cluster_crash.log"
  assert len(names) == 7 and names[5].endswith("_cluster_debug.log")
  assert job.joinpath("cluster_pi_debug.log").read_bytes() == pi_report
  assert not job.joinpath("pi_uploaded").exists()
  assert len(sandbox.parent.joinpath("collector-call.txt").read_text().splitlines()) == 1
  assert _upload(sandbox).returncode == 0
  assert not job.exists()


def test_completed_crash_job_left_after_cancellation_is_removed_under_its_lock(sandbox):
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(b"raw crash")
  assert _upload(sandbox, MOCK_CRASH_UPLOAD_FAIL="1").returncode == 0
  job = next(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))
  # The last FTP call succeeded and its marker was saved, then the process
  # stopped before remove_job. No upload is necessary to finish this job.
  job.joinpath("cluster_crash.log.uploaded").touch()
  sandbox.parent.joinpath("cluster_crash.log").unlink()
  assert _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb").returncode == 0
  assert not job.exists()
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert len(names) == 6 and names[-2].endswith("_cluster_debug.log")


def test_switch_to_usb_cleans_completed_driving_and_pi_batch_without_resending(sandbox):
  job = sandbox.parent / ".cluster-pi-pending/pending.finished"
  job.mkdir(parents=True)
  job.joinpath("prefix").write_text("previous_drive\n")
  for name in ("lock", "cluster_debug.log", "c4_uploaded", "driving_debug.log", "driving_debug.log.uploaded",
               "cluster_pi_debug.log", "pi_uploaded"):
    job.joinpath(name).touch()

  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode == 0, result.stderr
  assert not job.exists()
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert all("previous_drive" not in name for name in names)
  assert not sandbox.parent.joinpath("collector-call.txt").exists()


def test_usb_job_interrupted_before_raw_snapshot_retries_saved_c4_after_crash_source_disappeared(sandbox):
  job = sandbox.parent / ".cluster-pi-pending/pending.interrupted"
  job.mkdir(parents=True)
  job.joinpath("prefix").write_text("original_saved_prefix\n")
  job.joinpath("lock").touch()
  job.joinpath("cluster_debug.log").write_bytes(b"original saved C4 bytes\x00\xff")
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert len(names) == 3 and names[0] == "/logs/original_saved_prefix_cluster_debug.log"
  assert sandbox.parent.joinpath("uploaded/original_saved_prefix_cluster_debug.log").read_bytes() == b"original saved C4 bytes\x00\xff"
  assert not job.exists()
  assert not sandbox.parent.joinpath("collector-call.txt").exists()


@pytest.mark.parametrize("filename", ["cluster_crash.log", "navi_tbt_debug.log"])
def test_interrupted_raw_snapshot_does_not_publish_an_incomplete_batch(sandbox, filename):
  complete = b"complete diagnostic\x00\xff\nlast record\n"
  sandbox.parent.joinpath(filename).write_bytes(complete)
  startup = sandbox.parent / "interrupt-raw-copy.sh"
  startup.write_text('''cp() {
  if [[ "${!#}" == */."$MOCK_RAW_FILE".snapshot ]]; then
    printf 'partial' > "${!#}"
    exit 143
  fi
  command cp "$@"
}
export -f cp
''', encoding="utf-8", newline="\n")
  result = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb", BASH_ENV=_bash_path(startup), MOCK_RAW_FILE=filename)
  assert result.returncode != 0
  job = next(sandbox.parent.joinpath(".cluster-pi-pending").glob("pending.*"))
  prefix = job.joinpath("prefix").read_text().strip()
  assert job.joinpath(f".{filename}.snapshot").read_bytes() == b"partial"
  assert not job.joinpath("cluster_debug.log").exists()
  assert not job.joinpath(filename).exists()
  retry = _upload(sandbox, MOCK_CLUSTER_TRANSPORT="usb")
  assert retry.returncode == 0, retry.stderr
  assert not job.exists()
  assert sandbox.parent.joinpath("uploaded", filename).read_bytes() == complete
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  new_prefix = names[0].removesuffix("cluster_debug.log")
  assert new_prefix != f"/logs/{prefix}_"
  assert names == [new_prefix + name for name in ("cluster_debug.log", filename, "driving_debug.log")]


@pytest.mark.parametrize("fallback", ["outbox_unusable", "outbox_full", "reservation_busy", "job_creation_failed"])
def test_every_outbox_fallback_still_attempts_raw_crashes_with_matching_unique_prefix(sandbox, fallback):
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(b"raw crash\x00\xff")
  sandbox.parent.joinpath("cluster_crash.log.1").write_bytes(b"previous raw crash")
  sandbox.parent.joinpath("navi_tbt_debug.log").write_bytes(b"Navdy current log\n")
  outbox = sandbox.parent / ".cluster-pi-pending"
  env = {}
  if fallback == "outbox_unusable":
    outbox.write_text("not a directory\n")
  elif fallback == "outbox_full":
    for index in range(16):
      job = outbox / f"pending.saved{index}"
      job.mkdir(parents=True)
      job.joinpath("cluster_pi_debug.log").write_text("retained old report\n")
  else:
    mocks = sandbox.parent / "mock commands"
    mocks.mkdir()
    command = mocks / ("flock" if fallback == "reservation_busy" else "mktemp")
    if fallback == "reservation_busy":
      content = '#!/usr/bin/env bash\n[[ ${1:-} != -w ]]\n'
    else:
      content = '#!/usr/bin/env bash\nif [[ "$*" == *".cluster-pi-pending/pending."* ]]; then exit 1; fi\nexec /usr/bin/mktemp "$@"\n'
    command.write_text(content, encoding="utf-8", newline="\n")
    command.chmod(0o700)
    # Git Bash prepends its own executable directories to Windows PATH.
    # Prepend mocks after startup so an installed mktemp.exe is overridden too.
    startup = sandbox.parent / "mock-command-startup.sh"
    startup.write_text('export PATH="$MOCK_COMMAND_DIR:$PATH"\n', encoding="utf-8", newline="\n")
    env.update(BASH_ENV=startup.as_posix(), MOCK_COMMAND_DIR=_bash_path(mocks))
  result = _upload(sandbox, **env)
  assert result.returncode == 0, result.stderr
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  prefix = names[0].removesuffix("cluster_debug.log")
  assert names == [prefix + filename for filename in
                   ("cluster_debug.log", "cluster_crash.log", "cluster_crash.log.1", "navi_tbt_debug.log", "driving_debug.log")]
  assert "-" in prefix.rsplit("_TEST_CAR_test-dongle_", 1)[0]
  assert sandbox.parent.joinpath("uploaded/cluster_crash.log").read_bytes() == b"raw crash\x00\xff"
  assert sandbox.parent.joinpath("uploaded/navi_tbt_debug.log").read_bytes() == b"Navdy current log\n"
  assert not sandbox.parent.joinpath("collector-call.txt").exists()
  assert "CLUSTER_LOG_WARNING:" in result.stdout
  assert not _temporary_work_files(sandbox)


def test_fallback_c4_failure_is_not_reported_as_optional_companion_success(sandbox):
  sandbox.parent.joinpath(".cluster-pi-pending").write_text("unusable outbox")
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(b"native crash")
  result = _upload(sandbox, MOCK_C4_UPLOAD_FAIL="1")
  assert result.returncode == 1
  assert not sandbox.parent.joinpath("collector-call.txt").exists()
  assert not _temporary_work_files(sandbox)


def test_quick_fallback_uploads_use_different_names_and_warn_if_raw_retry_cannot_be_retained(sandbox):
  sandbox.parent.joinpath(".cluster-pi-pending").write_text("unusable outbox")
  sandbox.parent.joinpath("cluster_crash.log").write_bytes(b"native crash")
  first = _upload(sandbox, MOCK_CRASH_UPLOAD_FAIL="1")
  second = _upload(sandbox)
  assert first.returncode == second.returncode == 0
  assert "자동 재전송 사본은 남기지 못했습니다" in first.stdout
  names = sandbox.parent.joinpath("upload-names.txt").read_text().splitlines()
  assert names[0] != names[3]
  assert names[1] == names[0].removesuffix("cluster_debug.log") + "cluster_crash.log"
  assert names[4] == names[3].removesuffix("cluster_debug.log") + "cluster_crash.log"
  assert not _temporary_work_files(sandbox)


@pytest.mark.parametrize("enabled,transport", [("0", "network"), ("1", "usb"), ("0", "usb"),
                                             ("", "network"), ("1", ""), ("Unknown", "network"), ("1", "invalid")])
def test_disabled_or_non_network_cluster_uploads_c4_and_driving_without_collecting_pi(sandbox, enabled, transport):
  result = _upload(sandbox, MOCK_CLUSTER_ENABLE=enabled, MOCK_CLUSTER_TRANSPORT=transport)
  assert result.returncode == 0, result.stderr
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert len(names) == 2 and names[0].endswith("_cluster_debug.log") and names[1].endswith("_driving_debug.log")
  assert not (sandbox.parent / "collector-call.txt").exists()
  assert not list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  assert "CLUSTER_PI_LOG_WARNING:" not in result.stdout


@pytest.mark.parametrize("disabled", [{"MOCK_CLUSTER_ENABLE": "0"}, {"MOCK_CLUSTER_TRANSPORT": "usb"}])
def test_pi_pending_report_is_preserved_while_disabled_and_retried_when_network_enabled(sandbox, disabled):
  assert _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  original = job.joinpath("cluster_pi_debug.log").read_bytes()
  prefix = job.joinpath("prefix").read_text().strip()
  assert _upload(sandbox, **disabled).returncode == 0
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert len(names) == 5 and names[-2].endswith("_cluster_debug.log")
  assert job.joinpath("cluster_pi_debug.log").read_bytes() == original
  assert "retry_started" not in (job.parent / "history.log").read_text()
  assert len((sandbox.parent / "collector-call.txt").read_text().splitlines()) == 1
  assert _upload(sandbox).returncode == 0
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert names[5] == f"/logs/{prefix}_cluster_pi_debug.log"
  assert not list(job.parent.glob("pending.*"))


@pytest.mark.parametrize("enabled,transport,uploads", [("1", "network", True), ("0", "network", False), ("1", "usb", False)])
def test_direct_pi_log_upload_also_requires_enabled_network_cluster(sandbox, enabled, transport, uploads):
  (sandbox.parent / "cluster_pi_debug.log").write_text("Pi diagnostics\n")
  result = _upload(sandbox, filename="cluster_pi_debug.log", MOCK_CLUSTER_ENABLE=enabled, MOCK_CLUSTER_TRANSPORT=transport)
  assert result.returncode == 0, result.stderr
  assert (sandbox.parent / "upload-names.txt").exists() is uploads
  assert not (sandbox.parent / "collector-call.txt").exists()


def test_pi_collection_failure_uploads_failure_report_and_preserves_c4_success(sandbox):
  result = _upload(sandbox, MOCK_COLLECT_FAIL="1")
  assert result.returncode == 0, result.stderr
  assert "CLUSTER_PI_LOG_WARNING:" in result.stdout
  assert "Collection status: failed" in (sandbox.parent / "uploaded/cluster_pi_debug.log").read_text()
  assert len((sandbox.parent / "upload-names.txt").read_text().splitlines()) == 3
  assert not _temporary_work_files(sandbox)


def test_usb_collection_skip_uploads_explanation_without_warning(sandbox):
  result = _upload(sandbox, MOCK_COLLECT_SKIP="1")
  assert result.returncode == 0
  assert "CLUSTER_PI_LOG_WARNING:" not in result.stdout
  assert "Collection status: skipped" in (sandbox.parent / "uploaded/cluster_pi_debug.log").read_text()


def test_pi_sidecar_upload_failure_warns_but_c4_upload_remains_success(sandbox):
  result = _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1")
  assert result.returncode == 0
  assert "CLUSTER_PI_LOG_WARNING:" in result.stdout
  assert not _temporary_work_files(sandbox)


def test_failed_pi_upload_keeps_original_report_and_prefix_for_explicit_retry(sandbox):
  first = _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1")
  assert first.returncode == 0
  pending = list((sandbox.parent / ".cluster-pi-pending").glob("pending.*/cluster_pi_debug.log"))
  assert len(pending) == 1
  original = pending[0].read_text()
  prefix = pending[0].parent.joinpath("prefix").read_text().strip()
  second = _upload(sandbox, MOCK_COLLECT_FAIL="1")
  assert second.returncode == 0
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert names[3] == f"/logs/{prefix}_cluster_pi_debug.log"
  assert names[4] != names[0]  # A quick retry cannot overwrite the previous NAS files.
  assert (sandbox.parent / "uploaded" / f"{prefix}_cluster_pi_debug.log".replace(":", "_")).read_text() == original
  assert len((sandbox.parent / "collector-call.txt").read_text().splitlines()) == 2
  assert "display_fps=20" in original
  assert not list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))


@pytest.mark.parametrize("interrupt", ["MOCK_INTERRUPT_C4", "MOCK_INTERRUPT_PI"])
def test_interrupted_upload_retains_stable_pair_and_retries_with_bounded_ftp(sandbox, interrupt):
  result = _upload(sandbox, **{interrupt: "1"})
  assert result.returncode != 0
  pending = list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  assert len(pending) == 1
  original_c4 = pending[0].joinpath("cluster_debug.log").read_text()
  prefix = pending[0].joinpath("prefix").read_text().strip()
  assert pending[0].joinpath("cluster_pi_debug.log").is_file()
  (sandbox.parent / "cluster_debug.log").write_text("new drive\n")
  retry = _upload(sandbox)
  assert retry.returncode == 0, retry.stderr
  assert (sandbox.parent / "uploaded" / f"{prefix}_cluster_debug.log".replace(":", "_")).read_text() == original_c4
  assert (sandbox.parent / "uploaded" / f"{prefix}_cluster_pi_debug.log".replace(":", "_")).is_file()
  options = (sandbox.parent / "upload-options.txt").read_text().splitlines()
  assert any("--retry 0" in option and "--max-time 10" in option for option in options)
  assert not list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  history = (sandbox.parent / ".cluster-pi-pending/history.log").read_text()
  assert "retry_pi_uploaded" in history
  assert "new drive" not in history
  if interrupt == "MOCK_INTERRUPT_C4":
    assert "CLUSTER_PI_LOG_HISTORY:" in retry.stdout
    assert "CLUSTER_PI_LOG_WARNING:" not in retry.stdout


def test_pending_retry_failure_keeps_report_without_preventing_new_c4_upload(sandbox):
  assert _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  second = _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1")
  assert second.returncode == 0
  assert len(list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))) == 2
  assert "CLUSTER_PI_LOG_WARNING:" in second.stdout


def test_retry_preserves_completed_report_if_interrupted_before_shell_completion_marker(sandbox):
  assert _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  original = job.joinpath("cluster_pi_debug.log").read_text()
  prefix = job.joinpath("prefix").read_text().strip()
  job.joinpath("collection_done").unlink()
  job.joinpath("collection_status").chmod(0o600)
  job.joinpath("collection_status").unlink()
  retry = _upload(sandbox)
  assert retry.returncode == 0
  assert (sandbox.parent / "uploaded" / f"{prefix}_cluster_pi_debug.log".replace(":", "_")).read_text() == original
  assert "CLUSTER_PI_LOG_WARNING:" not in retry.stdout


def test_interrupted_atomic_report_temp_does_not_block_retry_or_consume_outbox_slot(sandbox):
  assert _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  # SIGKILL between NamedTemporaryFile.write and os.replace skips its finally.
  job.joinpath(".cluster_pi_debug.log.aborted").write_text("unfinished atomic report\n")
  retry = _upload(sandbox)
  assert retry.returncode == 0, retry.stderr
  assert not list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  assert len((sandbox.parent / "upload-names.txt").read_text().splitlines()) == 7


def test_retry_lock_open_does_not_hide_ftp_stderr(sandbox):
  assert _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  retry = _upload(sandbox, MOCK_FAIL_RETRY_ONLY="1")
  assert retry.returncode == 0, retry.stderr
  assert "mock FTP retry error" in retry.stderr
  assert "CLUSTER_PI_LOG_WARNING:" in retry.stdout


def test_retry_does_not_recreate_lock_removed_during_other_uploader_cleanup(sandbox):
  assert _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  report = job.joinpath("cluster_pi_debug.log").read_text()
  job.joinpath("lock").unlink()
  retry = _upload(sandbox)
  assert retry.returncode == 0, retry.stderr
  assert not job.joinpath("lock").exists()
  assert job.joinpath("cluster_pi_debug.log").read_text() == report
  # Retry must skip the disappearing job and upload the new files.
  assert len((sandbox.parent / "upload-names.txt").read_text().splitlines()) == 6


def test_retry_rechecks_job_removed_by_other_uploader_after_lock_open(sandbox):
  assert _upload(sandbox, MOCK_PI_UPLOAD_FAIL="1").returncode == 0
  job = next((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  mocks = sandbox.parent / "mock native commands"
  mocks.mkdir()
  flock = mocks / "flock"
  flock.write_text('''#!/usr/bin/env bash
if [[ ${1:-} == -n && -d "$MOCK_REMOVE_JOB" ]]; then
  rm -f -- "$MOCK_REMOVE_JOB"/*
  rmdir -- "$MOCK_REMOVE_JOB"
fi
exit 0
''', encoding="utf-8", newline="\n")
  flock.chmod(0o700)
  retry = _upload(sandbox, PATH=f"{_bash_path(mocks)}:/usr/bin:/bin", MOCK_REMOVE_JOB=_bash_path(job))
  assert retry.returncode == 0, retry.stderr
  assert not list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))
  assert len((sandbox.parent / "upload-names.txt").read_text().splitlines()) == 6


def test_outbox_job_limit_keeps_previous_reports_and_uploads_new_c4_with_warning(sandbox):
  outbox = sandbox.parent / ".cluster-pi-pending"
  for number in range(16):
    job = outbox / f"pending.saved{number}"
    job.mkdir(parents=True)
    job.joinpath("cluster_pi_debug.log").write_text(f"saved report {number}\n")
  result = _upload(sandbox)
  assert result.returncode == 0
  assert "CLUSTER_PI_LOG_WARNING:" in result.stdout
  assert "outbox_limit_skip_pi" in result.stdout
  assert not (sandbox.parent / "collector-call.txt").exists()
  assert len((sandbox.parent / "upload-names.txt").read_text().splitlines()) == 2
  for number in range(16):
    assert (outbox / f"pending.saved{number}/cluster_pi_debug.log").read_text() == f"saved report {number}\n"


@pytest.mark.parametrize("returncode, output, expected", [
  (0, "CLUSTER_PI_LOG_WARNING: Pi file saved for retry\n", "Pi file saved for retry"),
  (0, "both files uploaded\n", "Upload completed successfully"),
  (1, "C4 upload failed\n", "Upload failed"),
])
def test_c4_settings_upload_preserves_pi_warning_in_completion_dialog(returncode, output, expected):
  path = ROOT / "openpilot/selfdrive/ui/layouts/settings/community.py"
  parsed = ast.parse(path.read_text(encoding="utf-8"))
  helper = next(node for node in parsed.body if isinstance(node, ast.FunctionDef) and node.name == "execute_log_upload")
  layout = next(node for node in parsed.body if isinstance(node, ast.ClassDef) and node.name == "CommunityLayout")
  upload = next(node for node in layout.body if isinstance(node, ast.FunctionDef) and node.name == "_upload_log")
  result = subprocess.CompletedProcess([], returncode, output, "")
  runner = Mock(return_value=result)
  dialogs = []
  def dialog(message, _button, callback=None):
    value = stub(message=message, callback=callback)
    dialogs.append(value)
    return value
  namespace = {"subprocess": stub(run=runner), "Path": lambda _path: stub(exists=lambda: True),
               "ConfirmDialog": dialog, "tr": lambda text: text, "DialogResult": stub(CONFIRM=1),
               "gui_app": stub(push_widget=Mock()),
               "threading": stub(Thread=lambda target: stub(start=target))}
  exec(compile(ast.Module(body=[helper, upload], type_ignores=[]), str(path), "exec"), namespace)
  namespace["_upload_log"](None, "/data/log/cluster_debug.log", "cluster_debug.log")
  dialogs[0].callback(1)
  assert dialogs[-1].message == expected
  runner.assert_called_once()


@pytest.mark.parametrize("error", ["18", "55", "56"])
def test_interrupted_primary_restarts_the_same_snapshot_before_uploading_companions(sandbox, error):
  original = (sandbox.parent / "cluster_debug.log").read_bytes()
  result = _upload(sandbox, MOCK_PARTIAL_C4=error)
  assert result.returncode == 0, result.stdout + result.stderr
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert names[0] == names[1] and names[0].endswith("_cluster_debug.log")
  assert sum(name.endswith("_cluster_debug.log") for name in names) == 2
  assert any(name.endswith("_cluster_pi_debug.log") for name in names)
  assert (sandbox.parent / "uploaded/cluster_debug.log").read_bytes() == original
  assert "--retry 0" in (sandbox.parent / "upload-options.txt").read_text().splitlines()[1]
  assert not list((sandbox.parent / ".cluster-pi-pending").glob("pending.*"))


def test_repeated_interruption_keeps_original_and_defers_rest_of_batch(sandbox):
  original = (sandbox.parent / "cluster_debug.log").read_bytes()
  result = _upload(sandbox, MOCK_PARTIAL_C4="55", MOCK_ALWAYS_FAIL="1")
  assert result.returncode == 1 and "CLUSTER_LOG_WARNING:" in result.stdout
  first, second = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert first == second
  assert not (sandbox.parent / "collector-call.txt").exists()
  saved, = (sandbox.parent / ".cluster-pi-pending").glob("pending.*/cluster_debug.log")
  assert saved.read_bytes() == original


def test_failed_c4_upload_does_not_start_pi_collection(sandbox):
  result = _upload(sandbox, MOCK_C4_UPLOAD_FAIL="1")
  assert result.returncode == 1
  assert not (sandbox.parent / "collector-call.txt").exists()
  assert len((sandbox.parent / "upload-names.txt").read_text().splitlines()) == 1
  pending = list((sandbox.parent / ".cluster-pi-pending").glob("pending.*/cluster_debug.log"))
  assert len(pending) == 1
  assert pending[0].read_text() == "C4 driving log\n"


@pytest.mark.parametrize("filename", ["navi_debug.log", "driving_debug.log"])
def test_unrelated_log_upload_keeps_single_file_behavior(sandbox, filename):
  (sandbox.parent / filename).write_text("driving diagnostics\n")
  result = _upload(sandbox, filename=filename)
  assert result.returncode == 0
  assert not (sandbox.parent / "collector-call.txt").exists()
  name, = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert name.endswith(f"_TEST_CAR_test-dongle_{filename}")


@pytest.mark.parametrize("filename", ["traffic_debug.log", "navi_debug.log", "cruise_debug.log"])
@pytest.mark.parametrize("change", ["append", "truncate", "rotate"])
def test_live_log_changes_do_not_change_ftp_snapshot(sandbox, filename, change):
  original = b"original driving records\r\n\x00\xff\n"
  live = sandbox.parent / filename
  live.write_bytes(original)
  result = _upload(sandbox, filename, MOCK_LIVE_LOG=_bash_path(live), MOCK_LIVE_CHANGE=change)
  assert result.returncode == 0, result.stdout + result.stderr
  assert (sandbox.parent / "uploaded" / filename).read_bytes() == original
  names = (sandbox.parent / "upload-names.txt").read_text().splitlines()
  assert len(names) == 1 and names[0].endswith(f"_TEST_CAR_test-dongle_{filename}")
  expected = {"append": original + b"new driving records\n", "truncate": b"reset\n", "rotate": b"rotated\n"}
  assert live.read_bytes() == expected[change]
  if change == "rotate":
    assert live.with_name(filename + ".1").read_bytes() == original
  assert not _temporary_work_files(sandbox)


def test_live_log_ftp_failure_keeps_original_and_cleans_snapshot(sandbox):
  live = sandbox.parent / "traffic_debug.log"
  live.write_bytes(b"retained driving records\n")
  result = _upload(sandbox, live.name, MOCK_UPLOAD_FAIL="1")
  assert result.returncode != 0
  assert "curl: (7) Failed to connect" in result.stderr
  assert live.read_bytes() == b"retained driving records\n"
  assert not _temporary_work_files(sandbox)


@pytest.mark.parametrize("command", ["mktemp", "cp", "chmod"])
def test_live_log_snapshot_failure_prevents_ftp_and_cleans_temp(sandbox, command):
  live = sandbox.parent / "navi_debug.log"
  live.write_bytes(b"navigation records\n")
  startup = sandbox.parent / "snapshot-failure.sh"
  startup.write_text(f'{command}() {{ printf "mock snapshot failure\\n" >&2; return 1; }}\n', encoding="utf-8", newline="\n")
  result = _upload(sandbox, live.name, BASH_ENV=_bash_path(startup))
  assert result.returncode != 0
  assert "snapshot" in result.stdout
  assert not (sandbox.parent / "upload-names.txt").exists()
  assert live.read_bytes() == b"navigation records\n"
  assert not _temporary_work_files(sandbox)


def test_missing_collector_uploads_explanatory_sidecar_instead_of_blocking_c4(sandbox):
  (sandbox / "openpilot/selfdrive/addon/cluster/hdmi_display/pi_log_collector.py").unlink()
  result = _upload(sandbox)
  assert result.returncode == 0
  assert "CLUSTER_PI_LOG_WARNING:" in result.stdout
  assert "collector missing" in (sandbox.parent / "uploaded/cluster_pi_debug.log").read_text()

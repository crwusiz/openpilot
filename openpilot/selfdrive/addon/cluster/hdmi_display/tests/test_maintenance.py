import asyncio
import os
from pathlib import Path
import signal
import sys
from unittest.mock import AsyncMock, Mock, call

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.addon.cluster.hdmi_display.maintenance import ClusterActions
from openpilot.selfdrive.addon.cluster.hdmi_display import maintenance


PEER = "192.168.0.84"
TARGET = "b" * 40


@pytest.fixture
def actions(tmp_path):
  for name in ("pi_update.sh", "commit_compare.sh", "gitpull.sh", "log_upload.sh", "realdata_upload.sh", "cluster_debug.log"):
    (tmp_path / name).touch()
  return ClusterActions(tmp_path, runner=AsyncMock(return_value=(0, "done")),
                        commit_file=tmp_path / "CommitCompare", package_reader=lambda: "a" * 64,
                        log_file=tmp_path / "cluster_debug.log", park_check=Mock(return_value=True),
                        pull_state=tmp_path / "pending", boot_id=lambda: "boot-1", reboot=Mock(), reboot_check=Mock(return_value=None),
                        segment_targets=Mock(return_value=((tmp_path / "00000001--0123456789--0",), 0)))


def test_update_targets_only_the_connected_pi_and_retries_do_not_deploy_twice(actions):
  async def run():
    first = actions.submit("pi_update", PEER, "a" * 32, PEER)
    # A lost HTTP response followed by video disconnection retains the job.
    assert actions.submit("pi_update", PEER, "a" * 32, None) == first
    with pytest.raises(RuntimeError, match="already running"):
      actions.submit("commit_check", PEER, "b" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    actions.runner.assert_awaited_once_with(["bash", str(actions.scripts / "pi_update.sh"), PEER], 900.0)
    completed = actions.status(PEER, None)
    assert completed["state"] == "succeeded" and "reboot" in completed["message"].lower()
    assert "owner" not in completed
    assert actions.submit("pi_update", PEER, "a" * 32, None) == completed

  asyncio.run(run())


def test_stale_pi_receivers_cannot_start_touch_uploads(actions):
  with pytest.raises(ValueError, match="Unknown cluster action"):
    actions.submit("upload_logs", PEER, "b" * 32, PEER)
  assert actions.status(PEER, PEER) == {"state": "idle"}
  actions.runner.assert_not_called()


@pytest.mark.parametrize(("valid", "service", "gear", "age", "parked"), [
  (True, "carState", "park", 0.1, True),
  (True, "carState", "reverse", 0.1, False),
  (True, "carState", "drive", 0.1, False),
  (True, "carState", "park", 0.6, False),
  (True, "carState", "park", -0.1, False),
  (False, "carState", "park", 0.1, False),
  (True, "controlsState", "park", 0.1, False),
  (False, None, None, 0.0, False),
])
def test_car_is_parked_requires_latest_valid_car_state(monkeypatch, valid, service, gear, age, parked):
  socket = object()
  event = stub(valid=valid, which=lambda: service, logMonoTime=int((10.0 - age) * 1e9),
               carState=stub(gearShifter=gear)) if service else None
  messaging = stub(sub_sock=Mock(return_value=socket), recv_one=Mock(return_value=event))
  structs = stub(CarState=stub(GearShifter=stub(park="park")))
  monkeypatch.setitem(sys.modules, "openpilot.cereal", stub(messaging=messaging))
  monkeypatch.setitem(sys.modules, "opendbc.car", stub(structs=structs))
  monkeypatch.setattr(maintenance, "time", stub(monotonic=lambda: 10.0))

  assert maintenance.car_is_parked() is parked
  messaging.sub_sock.assert_called_once_with("carState", timeout=200, conflate=True)
  messaging.recv_one.assert_called_once_with(socket)


@pytest.mark.parametrize("action", maintenance.ACTION.park_actions)
def test_park_upload_cannot_run_without_fresh_gear_or_connected_pi(actions, action):
  async def run():
    with pytest.raises(PermissionError, match="Connected Orange Pi required"):
      actions.submit(action, "192.168.0.99", "a" * 32, PEER)
    actions.park_check.assert_not_called()
    actions.park_check.return_value = False
    job = actions.submit(action, PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, PEER)
    assert result["job_id"] == job["job_id"]
    assert result["state"] == "failed" and result["reason"] == "park_required"
    actions.park_check.assert_called_once_with()
    actions.segment_targets.assert_not_called()
    actions.runner.assert_not_called()

  asyncio.run(run())


@pytest.mark.parametrize(("exit_code", "skipped", "state", "reason"), [
  (0, 0, "succeeded", None),
  (0, 1, "warning", "open_segment_skipped"),
  (2, 0, "warning", "partial_upload"),
  (1, 0, "failed", "upload_failed"),
])
def test_segment_upload_uses_current_route_targets_logs_only_and_reports_result(actions, exit_code, skipped, state, reason):
  async def run():
    paths, _ = actions.segment_targets.return_value
    actions.segment_targets.return_value = paths, skipped
    actions.runner.return_value = exit_code, "command output"
    action = maintenance.ACTION.segment_upload
    first = actions.submit(action, PEER, "a" * 32, PEER)
    assert actions.submit(action, PEER, "a" * 32, None) == first
    await asyncio.gather(*actions.tasks)

    actions.runner.assert_awaited_once_with(["bash", str(actions.scripts / "realdata_upload.sh"), "--logs-only", str(paths[0])], 3600.0)
    result = actions.status(PEER, PEER)
    assert result["state"] == state and result.get("reason") == reason
    assert "command output" not in str(result)
  asyncio.run(run())


@pytest.mark.parametrize("route_known", [False, True])
def test_segment_upload_requires_current_route_and_closed_segments(actions, route_known):
  async def run():
    if route_known:
      actions.segment_targets.return_value = (), 1
    else:
      actions.segment_targets.side_effect = ValueError("Invalid current route")
    actions.submit(maintenance.ACTION.segment_upload, PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, PEER)
    assert result["state"] == "failed" and result["reason"] == ("no_closed_segments" if route_known else "no_current_route")
    actions.runner.assert_not_called()
  asyncio.run(run())


@pytest.mark.parametrize(("output", "state", "reason"), [
  ("uploaded", "succeeded", None), ("CLUSTER_PI_LOG_WARNING: retry", "warning", "pi_log_warning"),
  ("CLUSTER_PI_LOG_HISTORY: previous report sent", "succeeded", None),
  ("CLUSTER_LOG_WARNING: retry", "warning", "partial_upload"),
])
def test_park_upload_uses_fixed_cluster_log_and_deduplicates_retries(actions, output, state, reason):
  async def run():
    action = maintenance.ACTION.park_upload
    actions.runner.return_value = 0, output
    job = actions.submit(action, PEER, "a" * 32, PEER)
    assert actions.submit(action, PEER, "a" * 32, PEER) == job
    await asyncio.gather(*actions.tasks)
    actions.park_check.assert_called_once_with()
    actions.segment_targets.assert_called_once_with(include_recording=True)
    paths, _ = actions.segment_targets.return_value
    assert actions.runner.await_args_list == [
      call(["bash", str(actions.scripts / "log_upload.sh"), str(actions.log_file)], 240.0),
      call(["bash", str(actions.scripts / "realdata_upload.sh"), "--logs-only", str(paths[0])], 3600.0),
    ]
    result = actions.status(PEER, PEER)
    assert result["state"] == state and result.get("reason") == reason

  asyncio.run(run())


def test_park_upload_runs_snapshot_retries_even_when_the_live_log_is_missing(actions):
  async def run():
    actions.log_file.unlink()
    actions.runner.return_value = 1, "Log file not found"
    actions.submit(maintenance.ACTION.park_upload, PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    actions.park_check.assert_called_once_with()
    assert actions.runner.await_args_list[0] == call(["bash", str(actions.scripts / "log_upload.sh"), str(actions.log_file)], 240.0)
    assert actions.runner.await_count == 2
    assert actions.status(PEER, PEER)["state"] == "failed"
  asyncio.run(run())


@pytest.mark.parametrize(("issue", "reason"), [
  ("missing_rlog", "missing_rlog"), ("missing_qlog", "missing_qlog"), ("recording", "open_segment_skipped"),
  ("private", "partial_upload"),
])
def test_park_upload_records_only_the_fixed_summary(actions, caplog, issue, reason):
  async def run():
    text = f"private output\nROUTE_LOG_UPLOAD_RESULT uploaded=53 failed=1 skipped=0 issue={issue} segment=26 curl=0\n"
    actions.runner.side_effect = [(0, "ok"), (2, text)]
    actions.submit(maintenance.ACTION.park_upload, PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, None)
    assert result["state"] == "warning" and result["reason"] == reason
    assert "private" not in caplog.text and "private" not in str(result)
    assert ("segment=26" in caplog.text) == (issue != "private")
  with caplog.at_level("INFO", logger=maintenance.LOG.name):
    asyncio.run(run())


@pytest.mark.parametrize("summary,segments,state,reason", [
  ((1, "failed"), (0, "ok"), "warning", "summary_failed"),
  (TimeoutError(), (0, "ok"), "warning", "summary_failed"),
  ((0, "ok"), (2, "partial"), "warning", "partial_upload"),
  ((0, "ok"), TimeoutError(), "warning", "segments_failed"),
  ((0, "ok"), (1, "failed"), "warning", "segments_failed"),
  ((1, "failed"), (1, "failed"), "failed", "upload_failed"),
])
def test_both_stages_run_and_partial_failure_is_visible(actions, summary, segments, state, reason):
  async def run():
    actions.runner.side_effect = [summary, segments]
    actions.submit(maintenance.ACTION.park_upload, PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, None)
    assert actions.runner.await_count == 2
    assert (result["state"], result["reason"]) == (state, reason)
  asyncio.run(run())


@pytest.mark.parametrize("missing", [False, True])
def test_missing_drive_does_not_block_the_driving_summary(actions, missing):
  async def run():
    if missing:
      actions.segment_targets.side_effect = ValueError()
    else:
      actions.segment_targets.return_value = (), 0
    actions.submit(maintenance.ACTION.park_upload, PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, PEER)
    assert result["state"] == "warning" and result["summary_state"] == "succeeded"
    assert result["reason"] == ("no_current_route" if missing else "no_closed_segments")
    actions.runner.assert_awaited_once()
  asyncio.run(run())


@pytest.mark.parametrize("summary,state,reason", [
  ((0, "uploaded"), "succeeded", None),
  ((0, "CLUSTER_PI_LOG_WARNING: retry"), "warning", "pi_log_warning"),
  ((0, "CLUSTER_LOG_WARNING: retry"), "warning", "partial_upload"),
  ((1, "failed"), "failed", "summary_failed"),
  (TimeoutError(), "failed", "summary_failed"),
])
def test_dashboard_upload_reports_only_the_driving_log_result(actions, summary, state, reason):
  actions.runner.side_effect = [summary]
  result = asyncio.run(actions.upload_driving_log("주행"))
  assert (result["state"], result.get("reason")) == (state, reason)
  assert "segment_state" not in result
  actions.segment_targets.assert_not_called()
  actions.runner.assert_awaited_once()
  command, budget = actions.runner.await_args.args
  assert command[:3] == ["bash", str(actions.scripts / "log_upload.sh"), "--driving"]
  assert Path(command[3]).name == "driving_debug.log" and command[4:] == [str(actions.log_file)]
  assert budget == maintenance.ACTION.summary_upload_timeout_s


def test_dashboard_read_failure_does_not_start_any_upload(actions):
  read = AsyncMock(return_value=None)
  result = asyncio.run(actions.upload_driving_log(read))
  read.assert_awaited_once_with()
  assert (result["state"], result["reason"]) == ("failed", "summary_failed")
  actions.segment_targets.assert_not_called()
  actions.runner.assert_not_called()
  assert actions.active is None


@pytest.mark.parametrize("dashboard", [True, False])
def test_accepted_job_survives_disconnect_and_only_park_upload_pins_the_route(actions, dashboard):
  async def run():
    started, resume = asyncio.Event(), asyncio.Event()
    paths, _ = actions.segment_targets.return_value
    actions.segment_targets.return_value = paths, 1
    calls = []

    async def runner(command, _budget):
      calls.append(command)
      if len(calls) == 1:
        if dashboard:
          assert command[2] == "--driving" and await asyncio.to_thread(Path(command[3]).read_text, encoding="utf-8") == "주행"
        started.set()
        await resume.wait()
      return 0, "ok"

    actions.runner = runner
    if dashboard:
      browser = asyncio.create_task(actions.upload_driving_log("주행"))
    else:
      actions.submit(maintenance.ACTION.park_upload, PEER, "a" * 32, PEER)
    await asyncio.wait_for(started.wait(), timeout=3)
    actions.park_check.return_value = False
    actions.segment_targets.return_value = (), 0
    if dashboard:
      browser.cancel()
      with pytest.raises(asyncio.CancelledError):
        await browser
      actions.park_check.assert_not_called()
    else:
      assert actions.status(PEER, None)["phase"] == "driving_logs"
    with pytest.raises(RuntimeError):
      await actions.upload_driving_log("duplicate")
    with pytest.raises(RuntimeError):
      actions.submit(maintenance.ACTION.park_upload, PEER, "c" * 32, PEER)
    assert len(calls) == 1
    resume.set()
    await asyncio.gather(*actions.tasks)
    assert actions.active is None
    if dashboard:
      actions.segment_targets.assert_not_called()
      assert len(calls) == 1
    else:
      assert len(calls) == 2 and calls[1][2:] == ["--logs-only", "--wait-closed", str(paths[0])]
      assert actions.status(PEER, None)["state"] == "succeeded"
  asyncio.run(run())


@pytest.mark.parametrize("action, request_id", [("reboot_c4", "a" * 32), ("pi_update; reboot", "a" * 32),
                                               ("pi_update", "$(unsafe)"), ("pi_update", None)])
def test_unknown_commands_and_invalid_request_ids_never_start_a_process(actions, action, request_id):
  with pytest.raises(ValueError):
    actions.submit(action, PEER, request_id, PEER)
  actions.runner.assert_not_called()


def test_other_hotspot_clients_cannot_update_pi_or_read_its_job(actions):
  with pytest.raises(PermissionError):
    actions.submit("pi_update", "192.168.0.99", "a" * 32, PEER)
  with pytest.raises(PermissionError):
    actions.status("192.168.0.99", PEER)
  with pytest.raises(PermissionError):
    actions.status(None, None)
  assert actions.status(PEER, PEER) == {"state": "idle"}
  actions.runner.assert_not_called()


@pytest.mark.parametrize("error", [TimeoutError(), OSError("unavailable")])
def test_failed_jobs_release_the_busy_state_and_do_not_publish_command_output(actions, error):
  async def run():
    actions.runner.side_effect = error
    actions.submit("pi_update", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    assert actions.active is None
    assert actions.status(PEER, None)["state"] == "failed"
    actions.runner.side_effect = None
    actions.runner.return_value = 5, "private command output must not be returned"
    actions.submit("pi_update", PEER, "b" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, None)
    assert result["state"] == "failed" and "exit 5" in result["message"]
    assert "private command" not in str(result)
  asyncio.run(run())


def test_missing_scripts_do_not_report_success(actions):
  async def run():
    (actions.scripts / "pi_update.sh").unlink()
    actions.submit("pi_update", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    assert actions.status(PEER, PEER)["state"] == "failed"
    actions.runner.assert_not_called()
  asyncio.run(run())


def test_expired_command_kills_its_linux_process_group_including_ssh_children(monkeypatch):
  async def run():
    async def blocked_read(_size):
      await asyncio.Event().wait()
    process = stub(pid=12345, returncode=None, stdout=stub(read=blocked_read),
                   wait=AsyncMock(side_effect=[TimeoutError(), 0]))
    create = AsyncMock(return_value=process)
    kill = Mock()
    monkeypatch.setattr(maintenance.asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(maintenance, "os", stub(environ=os.environ, name="posix", killpg=kill))
    with pytest.raises(TimeoutError):
      await maintenance.run_command(["bash", "pi_update.sh", PEER], 0.001)
    assert kill.call_args_list[0].args == (12345, signal.SIGTERM)
    assert kill.call_args_list[1].args[0] == 12345
    assert create.call_args.kwargs["start_new_session"] is True
  asyncio.run(run())


def test_command_output_is_bounded_while_the_pipe_is_fully_drained(monkeypatch):
  async def run():
    chunks = [b"x" * 4096] * 20 + [b"latest error", b""]
    process = stub(returncode=0, stdout=stub(read=AsyncMock(side_effect=chunks)), wait=AsyncMock(return_value=0))
    create = AsyncMock(return_value=process)
    monkeypatch.setattr(maintenance.asyncio, "create_subprocess_exec", create)
    code, output = await maintenance.run_command(["bash", "log_upload.sh"], 1.0)
    assert code == 0 and len(output) == maintenance.ACTION.max_output_bytes
    assert output.endswith("latest error")
    assert process.stdout.read.await_count == len(chunks)
    assert create.call_args.kwargs["stderr"] == asyncio.subprocess.STDOUT
  asyncio.run(run())


@pytest.mark.parametrize("comparison, available, state", [
  ('"1234567" != "abcdef0"', True, "succeeded"), ('"1234567" == "1234567"', False, "succeeded"),
  (f'"{"a" * 40}" != "{"b" * 40}"', True, "succeeded"), (f'"{"a" * 40}" == "{"a" * 40}"', False, "succeeded"),
  ('"ERROR" != "ERROR"', False, "failed"), ('"1234567" != "1234567"', False, "failed"),
])
def test_git_pull_requires_successful_commit_check_with_different_commits(actions, comparison, available, state):
  async def run():
    with pytest.raises(ValueError, match="Check commits"):
      actions.submit("git_pull", PEER, "a" * 32, PEER)
    actions.commit_file.write_text(comparison)
    actions.submit("commit_check", PEER, "b" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, PEER)
    assert result["state"] == state and result["update_available"] is available
    assert result["c4_pi_sha256"] == "a" * 64
    assert result["commit_state"] == ("available" if available else "current" if state == "succeeded" else "failed")
    assert result.get("current_commit") == (comparison.split('"')[1] if state == "succeeded" else None)
    if available:
      actions.runner.side_effect = [(0, f"CLUSTER_GIT_READY={TARGET}\n"), (0, "CLUSTER_PI_SYNC=ready\n")]
      first = actions.submit("git_pull", PEER, "c" * 32, PEER)
      assert actions.submit("git_pull", PEER, "c" * 32, None) == first
      await asyncio.gather(*actions.tasks)
      assert actions.runner.await_args_list[-2].args == (["bash", str(actions.scripts / "gitpull.sh"), "--prepare-only"], 900.0)
      assert actions.runner.await_args.args[0] == ["bash", str(actions.scripts / "pi_update.sh"), PEER, "--sync-before-c4-reboot"]
      result = actions.status(PEER, PEER)
      assert result["state"] == "succeeded" and result["phase"] == "c4_reboot" and not result["update_available"]
      actions.reboot.assert_called_once_with()
    else:
      with pytest.raises(ValueError, match="Check commits"):
        actions.submit("git_pull", PEER, "c" * 32, PEER)
  asyncio.run(run())


@pytest.mark.parametrize(("failure", "phase", "reason"), [
  ("pull", "git_pull", "git_pull_failed"), ("missing_pull_marker", "git_pull", "git_pull_failed"),
  ("pi_unreachable", "pi_check", "pi_sync_failed"), ("pi_reboot_denied", "pi_update", "pi_sync_failed"),
  ("pi_timeout", "pi_check", "pi_sync_failed"), ("missing_ready", "pi_check", "pi_sync_failed"),
  ("c4_reboot_denied", "c4_reboot", "c4_reboot_failed"),
])
def test_failed_git_pull_can_retry_after_commit_check_at_same_head(actions, failure, phase, reason):
  async def run():
    actions.commit_file.write_text(f'"1234567" != "{TARGET}"')
    actions.submit("commit_check", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)

    async def command(argv, budget, on_output=None):
      if on_output is None:
        assert argv[-1] == "--prepare-only"
        if failure == "pull":
          return 1, ""
        return 0, "" if failure == "missing_pull_marker" else f"CLUSTER_GIT_READY={TARGET}\n"
      assert argv[-2:] == [PEER, "--sync-before-c4-reboot"]
      if failure == "pi_timeout":
        raise TimeoutError
      if failure == "pi_reboot_denied":
        on_output(b"CLUSTER_PI_SYNC=updating\n")
        assert actions.status(PEER, None)["phase"] == "pi_update"
      if failure in ("pi_unreachable", "pi_reboot_denied"):
        return 1, ""
      return 0, "" if failure == "missing_ready" else "CLUSTER_PI_SYNC=ready\n"

    actions.runner.side_effect = command
    if failure == "c4_reboot_denied":
      actions.reboot.side_effect = OSError
    actions.submit("git_pull", PEER, "b" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, PEER)
    assert (result["state"], result["phase"], result["reason"]) == ("failed", phase, reason)
    assert result["retry_pending"] and result["update_available"]
    assert actions.reboot.call_count == int(failure == "c4_reboot_denied")
    assert actions.pull_state.read_text().split()[-1] != "reboot"

    # A restarted dashboard can still offer the retry after the checkout has
    # reached its upstream revision. A different Pi cannot inherit the job.
    actions.checks.clear()
    actions.runner.side_effect = None
    actions.commit_file.write_text(f'"{TARGET}" == "{TARGET}"')
    for owner, expected in (("192.168.0.85", False), (PEER, True)):
      actions.submit("commit_check", owner, "c" * 32, owner)
      await asyncio.gather(*actions.tasks)
      result = actions.status(owner, owner)
      assert result["retry_pending"] is expected and result["update_available"] is expected

    checkout_complete = failure not in ("pull", "missing_pull_marker")
    prepare = [(0, TARGET), (0, "")] if checkout_complete else [(0, f"CLUSTER_GIT_READY={TARGET}")]
    actions.runner.reset_mock()
    actions.runner.side_effect = [*prepare, (0, "CLUSTER_PI_SYNC=ready")]
    actions.reboot.side_effect = None
    actions.submit("git_pull", PEER, "d" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    assert actions.status(PEER, None)["state"] == "succeeded"
    assert actions.pull_state.read_text().split() == ["boot-1", PEER, TARGET, "reboot"]
    assert any("--prepare-only" in c.args[0] for c in actions.runner.await_args_list) is not checkout_complete

  asyncio.run(run())


@pytest.mark.parametrize("phase", ["git_pull", "c4_reboot"])
def test_engaging_blocks_git_pull_before_checkout_or_before_hardware_reboot(actions, phase):
  async def run():
    actions.commit_file.write_text(f'"1234567" != "{TARGET}"')
    actions.submit("commit_check", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    actions.runner.reset_mock()
    actions.runner.side_effect = [(0, f"CLUSTER_GIT_READY={TARGET}"), (0, "CLUSTER_PI_SYNC=ready")]
    actions.reboot_check.side_effect = ["controls_engaged"] if phase == "git_pull" else [None, "controls_engaged"]
    actions.submit("git_pull", PEER, "b" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    assert actions.runner.await_count == (0 if phase == "git_pull" else 2)
    actions.reboot.assert_not_called()
    result = actions.status(PEER, None)
    assert (result["state"], result["phase"], result["reason"]) == ("failed", phase, "controls_engaged")
    assert result["update_available"]
  asyncio.run(run())


@pytest.mark.parametrize("accepted", [True, False])
def test_reboot_marker_with_or_without_an_accepted_manager_request(actions, monkeypatch, accepted):
  async def run():
    actions.pull_state.write_text(f"boot-1 {PEER} {TARGET} reboot")
    actions.commit_file.write_text(f'"{TARGET}" == "{TARGET}"')
    monkeypatch.setattr(maintenance, "device_reboot_pending", lambda: accepted)
    actions.submit("commit_check", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    check = actions.status(PEER, None)
    assert check["update_available"] is not accepted and check["retry_pending"] is not accepted
    assert actions.pull_state.read_text().split()[-1] == ("reboot" if accepted else "pi")
  asyncio.run(run())


def test_checkout_failure_after_fetching_newer_revision_can_retry_at_new_head(actions):
  async def run():
    actions.pull_state.write_text(f'boot-1 {PEER} {"0" * 40} pull')
    actions.commit_file.write_text(f'"{TARGET}" == "{TARGET}"')
    actions.submit("commit_check", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    assert actions.status(PEER, PEER)["update_available"]
    actions.runner.side_effect = [(0, f"CLUSTER_GIT_READY={TARGET}"), (0, "CLUSTER_PI_SYNC=ready")]
    actions.submit("git_pull", PEER, "b" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    assert "--prepare-only" in actions.runner.await_args_list[-2].args[0]
    assert actions.status(PEER, PEER)["state"] == "succeeded"
  asyncio.run(run())


@pytest.mark.parametrize(("started", "enabled", "expected"), [
  (False, None, None), (True, False, None), (True, True, "controls_engaged"),
  (None, None, "drive_state_unavailable"), (True, None, "drive_state_unavailable"),
])
def test_live_reboot_interlock_allows_offroad_and_disengaged(monkeypatch, started, enabled, expected):
  def receive(service):
    state = started if service == "deviceState" else enabled
    if state is None:
      return None
    payload = stub(started=state, enabled=state)
    return stub(valid=True, which=lambda: service, logMonoTime=1_000_000_000, **{service: payload})

  messaging = stub(sub_sock=lambda service, **kwargs: service, recv_one=receive)
  monkeypatch.setitem(sys.modules, "openpilot.cereal", stub(messaging=messaging))
  monkeypatch.setattr(maintenance.time, "monotonic", lambda: 1.1)
  assert maintenance.reboot_block_reason() == expected


@pytest.mark.parametrize("failure", ["command", "timeout", "invalid_result", "missing_result"])
def test_failed_recheck_clears_previously_available_update(actions, failure):
  async def run():
    actions.commit_file.write_text('"1234567" != "abcdef0"')
    actions.submit("commit_check", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    if failure == "command":
      actions.runner.return_value = 124, "Commit check failed: remote lookup timed out after 10 seconds."
    elif failure == "timeout":
      actions.runner.side_effect = TimeoutError()
    elif failure == "invalid_result":
      actions.commit_file.write_text('"ERROR" != "ERROR"')
    else:
      actions.commit_file.unlink()
    pending = actions.submit("commit_check", PEER, "b" * 32, PEER)
    assert pending["commit_state"] == "checking" and not pending["update_available"]
    assert "commit_compare" not in pending
    assert pending["current_commit"] == "1234567"
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, PEER)
    assert result["state"] == "failed" and not result["update_available"]
    assert result["commit_state"] == "failed" and "commit_compare" not in result
    assert result["current_commit"] == "1234567"
    with pytest.raises(ValueError, match="Check commits"):
      actions.submit("git_pull", PEER, "c" * 32, PEER)
  asyncio.run(run())


def test_unchanged_update_does_not_claim_a_reboot(actions):
  async def run():
    actions.runner.return_value = 0, "CLUSTER_PI_UNCHANGED: already current"
    actions.submit("pi_update", PEER, "a" * 32, PEER)
    await asyncio.gather(*actions.tasks)
    result = actions.status(PEER, PEER)
    assert result["unchanged"] and result["message"] == "Pi already up to date"
  asyncio.run(run())

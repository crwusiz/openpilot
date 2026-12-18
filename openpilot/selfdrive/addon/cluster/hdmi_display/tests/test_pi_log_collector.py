from io import BytesIO
import os
from pathlib import Path
import re
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display import pi_log_collector as collector


@pytest.fixture
def state(tmp_path, monkeypatch):
  log = tmp_path / "cluster_debug.log"
  log.write_text("[14:02:03] [CLUSTER_NETWORK_SUCCESS] Orange Pi connected from 192.168.0.84:59123.\n", encoding="utf-8")
  output = tmp_path / "cluster_pi_debug.log"
  monkeypatch.setattr(collector, "get_connected_pi_ip", lambda: None)
  monkeypatch.setattr(collector.shutil, "which", lambda _command: "/mock/ssh")
  monkeypatch.setattr(collector, "collect_c4_wifi", lambda _host, _env, _deadline: "status=mock_local_wifi")
  return log, output


def test_pi_report_does_not_duplicate_c4_crash_files_uploaded_separately(state, monkeypatch):
  log, output = state
  crash = log.parent / "cluster_crash.log"
  crash.write_text("[CLUSTER_CRASH] stage=bootstrap\nImportError: native backend unavailable\n", encoding="utf-8")
  original_open = Path.open

  def open_report_file(path, *args, **kwargs):
    assert path.name not in ("cluster_crash.log", "cluster_crash.log.1"), "C4 crash files are uploaded independently"
    return original_open(path, *args, **kwargs)

  monkeypatch.setattr(Path, "open", open_report_file)
  assert not collector.collect_pi_log(log, output, {"CLUSTER_PI_HOST": "bad-host"}, Mock())
  text = output.read_text(encoding="utf-8")
  assert "stage=bootstrap" not in text and "native backend unavailable" not in text
  assert "Collection status: failed" in text


def test_remote_snapshot_checks_asset_access_as_receiver_user():
  script = collector.REMOTE.script
  assert "NRestarts,User,Group" in script
  assert "/opt/cluster-receiver/assets/fonts" in script and "stat -c" in script
  assert 'runuser -u "$receiver_user" -- /usr/bin/python3 /opt/cluster-receiver/receiver_build.py' in script


def test_explicit_address_precedes_connected_address_and_previous_log(state, monkeypatch):
  log, _ = state
  monkeypatch.setattr(collector, "get_connected_pi_ip", lambda: "192.168.0.90")
  assert collector.resolve_host(log, {"CLUSTER_PI_HOST": "192.168.0.95"}) == ("192.168.0.95", "CLUSTER_PI_HOST")
  assert collector.resolve_host(log, {}) == ("192.168.0.90", "current connection")


@pytest.mark.parametrize("host", ["bad-host", "192.168.0.84;touch bad", "-oProxyCommand=bad", "999.2.3.4", "::1"])
def test_invalid_explicit_address_does_not_fall_back_or_start_ssh(state, host):
  log, output = state
  runner = Mock()
  assert not collector.collect_pi_log(log, output, {"CLUSTER_PI_HOST": host}, runner)
  runner.assert_not_called()
  assert "Collection status: failed" in output.read_text(encoding="utf-8")


def test_disconnected_upload_uses_last_valid_peer_in_bounded_log_tail(state):
  log, _ = state
  log.write_text("x" * collector.COLLECTION.max_c4_log_bytes + "\n"
                 + "[CLUSTER_NETWORK_SUCCESS] Orange Pi connected from 192.168.0.91:50000.\n"
                 + "[CLUSTER_NETWORK_SUCCESS] Orange Pi connected from 999.1.1.1:50000.\n", encoding="utf-8")
  assert collector.resolve_host(log, {}) == ("192.168.0.91", "last peer in C4 log")


def test_disconnected_long_drive_finds_connection_older_than_one_megabyte(state):
  log, _ = state
  with log.open("ab") as file:
    file.write(b"[CLUSTER_NETWORK_PERF] fps=60\n" * 40000)
  assert log.stat().st_size > 1024 * 1024
  assert collector.resolve_host(log, {}) == ("192.168.0.84", "last peer in C4 log")


def test_connection_record_split_at_backwards_chunk_boundary_is_found(state):
  log, _ = state
  record = b"[CLUSTER_NETWORK_SUCCESS] Orange Pi connected from 192.168.0.92:50000.\n"
  log.write_bytes(record + b"x" * (collector.COLLECTION.c4_log_chunk_bytes - 20))
  assert collector.resolve_host(log, {}) == ("192.168.0.92", "last peer in C4 log")


def test_address_scan_honors_byte_limit_and_shared_collection_deadline(state, monkeypatch):
  log, output = state
  with log.open("ab") as file:
    file.write(b"x" * (3 * collector.COLLECTION.c4_log_chunk_bytes))
  monkeypatch.setattr(collector.COLLECTION, "max_c4_log_bytes", 2 * collector.COLLECTION.c4_log_chunk_bytes)
  with pytest.raises(ValueError, match="No Orange Pi address"):
    collector.resolve_host(log, {})
  ticks = iter([100.0, 126.0, 126.0])
  monkeypatch.setattr(collector, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
  runner = Mock()
  assert not collector.collect_pi_log(log, output, {}, runner)
  runner.assert_not_called()
  assert "25 second collection deadline" in output.read_text(encoding="utf-8")


def test_definite_usb_only_log_writes_skipped_sidecar_without_ssh(state):
  log, output = state
  log.write_text("[CLUSTER_CONFIG] Transport: usb\n[CLUSTER_USB_PERF] fps=20\n", encoding="utf-8")
  runner = Mock()
  assert collector.collect_pi_log(log, output, {}, runner)
  runner.assert_not_called()
  assert "Collection status: skipped" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("header", ["Transport: network", "[CLUSTER_NETWORK_LISTEN] Waiting for Orange Pi"])
def test_usb_and_network_evidence_cannot_be_skipped_if_pi_never_connected(state, header):
  log, output = state
  log.write_text("Transport: usb\n" + header + "\n", encoding="utf-8")
  runner = Mock()
  assert not collector.collect_pi_log(log, output, {}, runner)
  runner.assert_not_called()
  assert "Collection status: failed" in output.read_text(encoding="utf-8")


def test_explicit_pi_address_still_collects_for_usb_log(state):
  log, output = state
  log.write_text("Transport: usb\n", encoding="utf-8")
  runner = Mock(return_value=collector.SSHResult(0, "Pi journal", ""))
  assert collector.collect_pi_log(log, output, {"CLUSTER_PI_HOST": "192.168.0.97"}, runner)
  assert runner.call_args.args[0][-2] == "192.168.0.97"


def test_missing_pi_address_writes_failure_report_without_network_activity(state):
  log, output = state
  log.write_text("USB cluster session\n", encoding="utf-8")
  runner = Mock()
  assert not collector.collect_pi_log(log, output, {}, runner)
  runner.assert_not_called()
  assert "set CLUSTER_PI_HOST" in output.read_text(encoding="utf-8")


def test_success_uses_9122_and_private_askpass_without_password_in_file_or_command(state):
  log, output = state
  calls = []
  password = 'private $() `value` with "quotes"'

  def runner(command, environ, timeout):
    calls.append((command, environ, timeout))
    askpass = Path(environ["SSH_ASKPASS"])
    assert askpass.is_file()
    assert password not in askpass.read_text(encoding="utf-8")
    assert password not in " ".join(command)
    assert environ["CLUSTER_PI_PASSWORD"] == password
    assert environ["SSH_ASKPASS_REQUIRE"] == "force"
    assert environ["DISPLAY"]
    if os.name == "posix":
      assert askpass.stat().st_mode & 0o777 == 0o700
    assert 0 < timeout <= 25
    return collector.SSHResult(0, "[CLUSTER_RX_PERF] display_fps=20.0\n", "")

  assert collector.collect_pi_log(log, output, {"CLUSTER_PI_PASSWORD": password}, runner)
  assert len(calls) == 1
  command, environ, _ = calls[0]
  assert command[command.index("-p") + 1] == "9122"
  assert command[command.index("-l") + 1] == "root"
  assert command[-2] == "192.168.0.84"
  assert command[-1] == collector.REMOTE.command
  assert "StrictHostKeyChecking=accept-new" in command
  assert not Path(environ["SSH_ASKPASS"]).exists()
  content = output.read_text(encoding="utf-8")
  assert "Collection status: ok" in content
  assert "display_fps=20.0" in content
  assert "C4 collection UTC:" in content
  assert "C4 monotonic uptime:" in content


@pytest.mark.parametrize("error", [
  "ssh: connect to host 192.168.0.84 port 9122: Connection refused\n",
  "ssh: connect to host 192.168.0.84 port 9122: Connection timed out\n",
  "Connection to 192.168.0.84 port 9122 timed out\n",
  "Connection closed by 192.168.0.84 port 9122\n",
  "Connection reset by 192.168.0.84 port 9122\n",
])
def test_transport_error_only_retries_port_22(state, error):
  log, output = state
  calls = []

  def runner(command, _env, _timeout):
    port = command[command.index("-p") + 1]
    calls.append(port)
    return collector.SSHResult(255, "", error) if port == "9122" else collector.SSHResult(0, "Pi journal", "")

  assert collector.collect_pi_log(log, output, {}, runner)
  assert calls == ["9122", "22"]
  report = output.read_text(encoding="utf-8")
  assert report.index(error.strip()) < report.index("retrying port 22") < report.index("Pi journal")


@pytest.mark.parametrize("interrupted", [True, False])
def test_fallback_keeps_redacted_primary_error_if_second_attempt_is_interrupted_or_fails(state, interrupted):
  log, output = state
  password = "private-value"
  primary = f"Connection reset by {password} port 9122"

  def runner(command, _env, _timeout):
    if command[command.index("-p") + 1] == "9122":
      return collector.SSHResult(255, "", f"{primary}\nunrelated stderr\n")
    if interrupted:
      raise KeyboardInterrupt
    return collector.SSHResult(255, "", f"ssh: connect to host {password} port 22: Connection timed out")

  env = {"CLUSTER_PI_PASSWORD": password}
  if interrupted:
    with pytest.raises(KeyboardInterrupt):
      collector.collect_pi_log(log, output, env, runner)
  else:
    assert not collector.collect_pi_log(log, output, env, runner)
  report = output.read_text(encoding="utf-8")
  assert password not in report and "unrelated stderr" not in report
  assert report.count("Connection reset by <redacted> port 9122") == 1
  if interrupted:
    assert "retrying port 22" in report and "Collection status: collecting" in report
  else:
    assert "host <redacted> port 22: Connection timed out" in report and "Collection status: failed" in report


@pytest.mark.parametrize("result", [
  collector.SSHResult(255, "", "root@pi: Permission denied (publickey,password)."),
  collector.SSHResult(255, "", "Permission denied (publickey,password).\nConnection reset by pi port 9122\n"),
  collector.SSHResult(255, "", "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"),
  collector.SSHResult(1, "service diagnostics", "journalctl: permission denied"),
  collector.SSHResult(-9, "partial diagnostics", "", timed_out=True),
])
def test_authentication_remote_or_deadline_failure_does_not_try_port_22(state, result):
  log, output = state
  runner = Mock(return_value=result)
  assert not collector.collect_pi_log(log, output, {}, runner)
  assert runner.call_count == 1
  assert "Collection status: failed" in output.read_text(encoding="utf-8")


def test_retry_shares_collection_deadline(state, monkeypatch):
  log, output = state
  ticks = iter([100.0, 101.0, 109.0, 112.0])
  monkeypatch.setattr(collector, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
  monkeypatch.setattr(collector, "get_connected_pi_ip", lambda: "192.168.0.84")
  timeouts = []

  def runner(command, _env, timeout):
    timeouts.append(timeout)
    return (collector.SSHResult(255, "", "Connection to pi port 9122 timed out\n") if len(timeouts) == 1
            else collector.SSHResult(0, "journal", ""))

  assert collector.collect_pi_log(log, output, {}, runner)
  assert timeouts == [24.0, 16.0]


@pytest.mark.parametrize("error", ["", "Connection reset by 192.168.0.84 port 9122\n"])
def test_authenticated_partial_collection_retries_same_port_and_keeps_attempts_separate(state, error):
  log, output = state
  calls = []
  partial = "--- Pi UTC wall clock ---\nfirst attempt\n--- Pi current boot ID ---\n"

  def runner(command, _env, _timeout):
    calls.append(command[command.index("-p") + 1])
    return collector.SSHResult(255, partial, error) if len(calls) == 1 else collector.SSHResult(0, "complete diagnostics", "")

  assert collector.collect_pi_log(log, output, {}, runner)
  assert calls == ["9122", "9122"]
  report = output.read_text(encoding="utf-8")
  assert "Collection status: ok" in report and "retrying same port 9122 once" in report
  assert "Interrupted remote diagnostics (separate attempt)" in report
  assert "first attempt" in report and "complete diagnostics" in report
  assert "retrying port 22" not in report


def test_retry_of_interrupted_remote_is_bounded_and_does_not_fall_back_to_22(state):
  log, output = state
  responses = iter([collector.SSHResult(255, collector.REMOTE.started_marker + "\npartial", ""),
                    collector.SSHResult(255, "", "ssh: connect to host pi port 9122: Connection refused\n")])
  calls = []

  def runner(command, _env, _timeout):
    calls.append(command[command.index("-p") + 1])
    return next(responses)

  assert not collector.collect_pi_log(log, output, {}, runner)
  assert calls == ["9122", "9122"]
  assert "Collection status: failed" in output.read_text(encoding="utf-8")


def test_interrupted_collection_on_fallback_port_retries_that_port_only(state):
  log, output = state
  responses = iter([collector.SSHResult(255, "", "ssh: connect to host pi port 9122: Connection refused\n"),
                    collector.SSHResult(255, collector.REMOTE.started_marker + "\npartial", ""),
                    collector.SSHResult(0, "complete", "")])
  calls = []

  def runner(command, _env, _timeout):
    calls.append(command[command.index("-p") + 1])
    return next(responses)

  assert collector.collect_pi_log(log, output, {}, runner)
  assert calls == ["9122", "22", "22"]


@pytest.mark.parametrize("error,timed_out", [
  ("Permission denied (publickey,password).", False),
  ("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", False),
  ("Host key verification failed.", False),
  ("", True),
])
def test_authentication_and_deadline_failures_never_retry_even_with_partial_output(state, error, timed_out):
  log, output = state
  runner = Mock(return_value=collector.SSHResult(255, collector.REMOTE.started_marker + "\npartial", error,
                                               timed_out=timed_out))
  assert not collector.collect_pi_log(log, output, {}, runner)
  assert runner.call_count == 1


@pytest.mark.parametrize("expires", [False, True])
def test_partial_retry_uses_only_remaining_collection_budget(state, monkeypatch, expires):
  log, output = state
  ticks = iter([100.0, 101.0, 125.0 if expires else 114.0, 125.0 if expires else 118.0])
  monkeypatch.setattr(collector, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
  monkeypatch.setattr(collector, "get_connected_pi_ip", lambda: "192.168.0.84")
  budgets = []

  def runner(_command, _env, timeout):
    budgets.append(timeout)
    return (collector.SSHResult(255, collector.REMOTE.started_marker + "\npartial", "") if len(budgets) == 1
            else collector.SSHResult(0, "complete", ""))

  assert collector.collect_pi_log(log, output, {}, runner) is not expires
  assert budgets == ([24.0] if expires else [24.0, 11.0])


def test_interrupted_output_is_redacted_before_utf8_truncation():
  password = "secret-value"
  result = collector._interrupted_output("가" * 4 + password + "가" * 100, password, 20)
  assert password not in result and "secret-" not in result
  assert "INTERRUPTED OUTPUT TRUNCATED" in result
  body = result.split("\n[INTERRUPTED OUTPUT TRUNCATED]")[0]
  assert len(body.encode("utf-8")) <= 20


def test_report_redacts_password_and_bounds_actual_utf8_file_size(state):
  log, output = state
  password = "secret-value"
  result = collector.SSHResult(0, "가" * collector.COLLECTION.max_output_bytes + password, password, truncated=True)
  assert collector.collect_pi_log(log, output, {"CLUSTER_PI_PASSWORD": password}, Mock(return_value=result))
  assert output.stat().st_size <= collector.COLLECTION.max_output_bytes
  content = output.read_text(encoding="utf-8")
  assert password not in content
  assert "<redacted>" in content
  assert "OUTPUT TRUNCATED" in content
  assert not list(output.parent.glob(".cluster_pi_debug.log.*"))


def test_collection_writes_progress_report_before_ssh_so_interruption_leaves_context(state):
  log, output = state

  def interrupted_runner(_command, _env, _timeout):
    content = output.read_text(encoding="utf-8")
    assert "Collection status: collecting" in content
    assert "Pi address: 192.168.0.84" in content
    raise KeyboardInterrupt

  with pytest.raises(KeyboardInterrupt):
    collector.collect_pi_log(log, output, {}, interrupted_runner)
  assert "Collection status: collecting" in output.read_text(encoding="utf-8")


def test_capture_drops_over_limit_data_but_drains_stdout():
  stream = BytesIO(b"abcdefghij")
  capture = collector._Capture(5)
  capture.read(stream)
  assert capture.text() == "abcde"
  assert capture.truncated
  assert stream.closed


def test_readonly_command_collects_journal_clock_renderer_and_filtered_wifi():
  command = collector.REMOTE.script
  assert collector.REMOTE.journal_script == shlex.split(command)[-1]
  assert "'--utc', '--no-pager', '--output=short-iso', '--reverse'" in collector.REMOTE.journal_script
  assert "cat /proc/sys/kernel/random/boot_id" in command
  assert " -b " not in command and "--since" not in command
  assert "date -u" in command and "cat /proc/uptime" in command
  assert "systemctl show cluster-navdy.service bluetooth.service" in command
  assert 'cat "$radio/soft"' in command and 'cat "$radio/hard"' in command
  assert "bluetoothctl show" in command and "Discoverable:" in command
  assert "journalctl --boot=0 -u cluster-navdy.service" in command
  assert r"--grep='\[NAVDY BT\]' -n 240" in command
  assert r"\1 [NAVDY BRIDGE PERF] /p' | cut -c1-768" in command
  assert "bluetoothctl devices" not in command
  assert "^SDL_(VIDEODRIVER|RENDER_DRIVER)=" in command
  assert "iw dev wlan0 get power_save" in command
  assert "signal:" in command and "tx bitrate:" in command
  assert "connection show" not in command
  assert "--show-secrets" not in command
  assert "systemctl restart" not in command
  assert "set power_save" not in command


@pytest.fixture
def remote_journal():
  # Exercise the exact standalone program sent to the Pi, without SSH or a
  # separate implementation of its filters in the tests.
  namespace = {"__name__": "remote_journal_test"}
  exec(collector.REMOTE.journal_script, namespace)
  return SimpleNamespace(**namespace)


@pytest.fixture
def remote_udp():
  namespace = {"__name__": "remote_udp_test"}
  exec(collector.REMOTE.udp_script, namespace)
  return SimpleNamespace(**namespace)


UDP_HEADER = "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode ref pointer drops\n"


def udp_row(inode, queue="00000000:00001000", drops="17"):
  return f"42: ABCDEF12:C0DE AABBCCDD:ABCD 07 {queue} 00:00000000 00000000 7777 0 {inode} 2 DEADBEEF12345678 {drops}\n"


def fake_udp_proc(tmp_path, links, ipv4="", ipv6=""):
  root = tmp_path / "123"
  (root / "fd").mkdir(parents=True)
  (root / "net").mkdir()
  mapping = {}
  for fd, target in enumerate(links):
    path = root / "fd" / str(fd)
    path.touch()
    mapping[str(path)] = target
  (root / "net/udp").write_text(UDP_HEADER + ipv4, encoding="ascii")
  (root / "net/udp6").write_text(UDP_HEADER.replace("rem_address", "remote_address") + ipv6, encoding="ascii")
  def readlink(path):
    target = mapping[str(Path(path))]
    if isinstance(target, OSError):
      raise target
    return target
  return root, readlink


def test_receiver_owned_udp_snapshot_matches_unique_fd_sockets_and_omits_private_fields(remote_udp, tmp_path):
  _root, readlink = fake_udp_proc(tmp_path, ["/dev/null", "socket:[123456789]", "socket:[123456789]", "socket:[987654321]"],
                                 ipv4=udp_row(999999999, drops="888") + udp_row(123456789),
                                 ipv6=udp_row(987654321, queue="00000000:000000AA", drops="5"))
  output = "\n".join(remote_udp.snapshot("123", tmp_path, readlink))
  assert "scope=receiver_owned_socket_lifetime; snapshot=collection_time" in output
  assert "socket_index=1 family=IPv4 rx_queue_bytes=4096 drops=17" in output
  assert "socket_index=2 family=IPv6 rx_queue_bytes=170 drops=5" in output
  assert output.endswith("status=ok") and output.count("socket_index=") == 2
  for secret in ("ABCDEF12", "C0DE", "AABBCCDD", "ABCD", "7777", "123456789", "987654321", "999999999", "DEADBEEF", "888"):
    assert secret not in output
  assert "inode=" not in output and "fd=" not in output and "uid=" not in output


@pytest.mark.parametrize("pid", ["", "0", "-1", "00123", "../123", "123;private", "١٢٣", "2147483648", "12345678901", 123])
def test_receiver_udp_snapshot_rejects_invalid_pid_without_reading_proc(remote_udp, tmp_path, pid):
  readlink = Mock(side_effect=AssertionError("invalid PID must not read links"))
  output = "\n".join(remote_udp.snapshot(pid, tmp_path, readlink))
  assert "status=unknown reason=invalid_receiver_pid" in output and "socket_count=0" not in output
  assert "private" not in output
  readlink.assert_not_called()


def test_receiver_udp_snapshot_reports_missing_fd_directory_as_unknown(remote_udp, tmp_path):
  output = "\n".join(remote_udp.snapshot("123", tmp_path))
  assert output.endswith("status=unknown reason=receiver_fd_unavailable") and "socket_count=0" not in output


def test_receiver_udp_snapshot_distinguishes_unavailable_table_and_true_zero(remote_udp, tmp_path):
  root, readlink = fake_udp_proc(tmp_path, ["socket:[123456789]"], ipv4=udp_row(222222222))
  assert remote_udp.snapshot("123", tmp_path, readlink)[-1] == "status=ok socket_count=0"
  (root / "net/udp6").unlink()
  output = "\n".join(remote_udp.snapshot("123", tmp_path, readlink))
  assert "IPv6_table_unavailable" in output and "status=unknown" in output and "socket_count=0" not in output


def test_receiver_udp_snapshot_reports_permissions_without_printing_exception_paths(remote_udp, tmp_path, monkeypatch):
  root, readlink = fake_udp_proc(tmp_path, [PermissionError("private-fd-path"), "socket:[123456789]"], ipv4=udp_row(123456789))
  original_open = Path.open
  def open_table(path, *args, **kwargs):
    if path == root / "net/udp6":
      raise PermissionError("private-table-path")
    return original_open(path, *args, **kwargs)
  monkeypatch.setattr(Path, "open", open_table)
  output = "\n".join(remote_udp.snapshot("123", tmp_path, readlink))
  assert "status=partial" in output and "fd_changed_or_unreadable" in output and "IPv6_table_unavailable" in output
  assert "rx_queue_bytes=4096 drops=17" in output and "private" not in output


@pytest.mark.parametrize("row", [udp_row(123456789, queue="private:bad"), udp_row(123456789, drops="-1"),
                                  udp_row(123456789, drops="private"), udp_row(123456789, drops="18446744073709551616"),
                                  udp_row(123456789).rsplit(" ", 1)[0] + "\n"])
def test_malformed_owned_udp_counters_are_unknown_not_zero(remote_udp, tmp_path, row):
  _root, readlink = fake_udp_proc(tmp_path, ["socket:[123456789]"], ipv4=row)
  output = "\n".join(remote_udp.snapshot("123", tmp_path, readlink))
  assert "rx_queue_bytes=unknown drops=unknown" in output and "status=partial" in output
  assert "IPv4_socket_counters_invalid" in output and "private" not in output


def test_unknown_udp_header_does_not_invent_empty_socket_count(remote_udp, tmp_path):
  root, readlink = fake_udp_proc(tmp_path, ["socket:[123456789]"], ipv4=udp_row(123456789))
  (root / "net/udp").write_text("drops rx_queue inode tx_queue\n" + udp_row(123456789), encoding="ascii")
  output = "\n".join(remote_udp.snapshot("123", tmp_path, readlink))
  assert "IPv4_header_unknown" in output and "status=unknown" in output and "socket_count=0" not in output


def test_receiver_fd_scan_is_bounded_and_never_claims_complete_zero(remote_udp, tmp_path):
  assert remote_udp.MAX_FDS == 1024
  remote_udp.snapshot.__globals__["MAX_FDS"] = 3
  _root, readlink = fake_udp_proc(tmp_path, ["/dev/null"] * 4)
  observe = Mock(side_effect=readlink)
  output = "\n".join(remote_udp.snapshot("123", tmp_path, observe))
  assert observe.call_count == 3
  assert "status=unknown reason=fd_scan_limit" in output and "socket_count=0" not in output


def test_receiver_udp_tables_and_socket_rows_are_bounded(remote_udp, tmp_path):
  assert remote_udp.MAX_TABLE_BYTES == 128 * 1024 and remote_udp.MAX_SOCKETS == 32
  root, readlink = fake_udp_proc(tmp_path, [f"socket:[{1000 + i}]" for i in range(40)],
                                 ipv4="".join(udp_row(1000 + i) for i in range(40)))
  output = "\n".join(remote_udp.snapshot("123", tmp_path, readlink))
  assert output.count("socket_index=") == 32 and "socket_row_limit" in output and "status=partial" in output
  with (root / "net/udp").open("a", encoding="ascii") as stream:
    stream.write("private " * remote_udp.MAX_TABLE_BYTES)
  output = "\n".join(remote_udp.snapshot("123", tmp_path, readlink))
  assert "IPv4_table_limit" in output and "private" not in output
  assert len(output.encode()) < 8 * 1024


@pytest.mark.parametrize("tag", ["CLUSTER_H264_UDP_BUFFER", "CLUSTER_HDMI_CAMERA_UPLOAD", "CLUSTER_UDP_LIMIT", "CLUSTER_H264_PREPARE"])
def test_udp_and_camera_layout_survive_the_reserved_startup_filter(remote_journal, tag):
  assert re.search(remote_journal.STARTUP_PATTERN, f"[{tag}] requested=1048576")


@pytest.mark.parametrize("available", [False, True])
def test_udp_snapshot_reads_stack_errors_and_limits_without_host_addresses(tmp_path, available):
  bash = Path("C:/Program Files/Git/bin/bash.exe") if os.name == "nt" else Path("/bin/bash")
  if not bash.is_file():
    pytest.skip("Bash is unavailable")
  if available:
    (tmp_path / "net").mkdir()
    (tmp_path / "net/snmp").write_text("Ip: InReceives\nIp: 99\n"
                                       + "Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors\n"
                                       + "Udp: 100 0 7 80 5 0\n", encoding="ascii")
    (tmp_path / "net/snmp6").write_text("Ip6InReceives 77\nUdp6InDatagrams 22\nUdp6RcvbufErrors 3\n"
                                        + "Udp6SndbufErrors 1\n", encoding="ascii")
    core = tmp_path / "sys/net/core"
    core.mkdir(parents=True)
    (core / "rmem_default").write_text("212992\n", encoding="ascii")
    (core / "rmem_max").write_text("4194304\n", encoding="ascii")
  script = collector.REMOTE.script
  begin = script.index("printf '\\n--- UDP stack counters")
  end = script.index("python3 -c", begin)
  fragment = script[begin:end].replace("/proc/net/snmp6", '"$CLUSTER_TEST_PROC/net/snmp6"')
  fragment = fragment.replace("/proc/net/snmp", '"$CLUSTER_TEST_PROC/net/snmp"')
  fragment = fragment.replace("/proc/sys/net/core", "$CLUSTER_TEST_PROC/sys/net/core")
  result = subprocess.run([str(bash), "-c", fragment], capture_output=True, text=True, encoding="utf-8", timeout=5,
                          env={**os.environ, "CLUSTER_TEST_PROC": tmp_path.as_posix()})
  assert result.returncode == 0 and not result.stderr
  assert "host-wide since boot" in result.stdout
  if available:
    assert "Udp: 100 0 7 80 5 0" in result.stdout and "Udp6RcvbufErrors 3" in result.stdout
    assert "rmem_default=212992" in result.stdout and "rmem_max=4194304" in result.stdout
    assert "Ip:" not in result.stdout and "Ip6InReceives" not in result.stdout


def journal_line(message, *, second=0, pid=123, source="python3"):
  return f"2026-10-26T09:02:{second:02d}+00:00 pi {source}[{pid}]: {message}"


def gpu_sudo_transaction(pid=123):
  return [journal_line(message, source="sudo", pid=pid) for message in (
    "pam_unix(sudo:session): session closed for user root",
    "pam_unix(sudo:session): session opened for user root(uid=0) by (uid=1000)",
    "orangepi : TTY=tty1 ; PWD=/opt/cluster-receiver ; USER=root ; "
    + "COMMAND=/usr/bin/head -c 4097 -- /sys/kernel/debug/pvr/status",
  )]


def decoder_warning(second=0, pid=123):
  return journal_line("2026-10-26 09:02:00,123 WARNING aiortc.codecs.h264: H264Decoder() failed to decode, "
                      + "skipping package: [Errno 1094995529] Invalid data found when processing input: "
                      + "'avcodec_send_packet()'", second=second, pid=pid)


@pytest.mark.parametrize("message", [
  "[CLUSTER_PATH_PIPELINE] mode=latest_completed",
  "[CLUSTER_SCENE_WORKERS] text_cache=isolated",
  "[CLUSTER_PATH_PIPELINE] worker failed; fallback",
])
def test_remote_journal_reserves_active_path_pipeline_and_worker_fallback(remote_journal, message):
  line = journal_line(message)
  assert re.search(remote_journal.STARTUP_PATTERN, line)
  assert re.search(remote_journal.LIFECYCLE_PATTERN, line)
  assert remote_journal.compact_journal([line]) == ([line], 0)


@pytest.mark.parametrize("query_ok", [True, False])
def test_repeated_video_recovery_cannot_evict_receiver_disconnect_reason(remote_journal, capsys, query_ok):
  noisy = [journal_line(f"[CLUSTER_H264_{event}]") for event in ("RECOVERY_REQUEST", "STALE", "RESUMED")] * 100
  stop = journal_line("[CLUSTER_H264_STOP] reason=TimeoutError")
  records = [*noisy, stop]

  def read_journal(arguments, _limit):
    if arguments[0] == "--grep=" + remote_journal.LIFECYCLE_PATTERN and query_ok:
      return [row for row in records if re.search(remote_journal.LIFECYCLE_PATTERN, row)][:160], 0, False
    if arguments[0] == "-n":
      return records, 0, False
    return [], 1, False

  remote_journal.main.__globals__["read_journal"] = read_journal
  assert remote_journal.main() == 0
  output = capsys.readouterr().out
  lifecycle = output.split("Receiver lifecycle events", 1)[1].split("Receiver recent performance", 1)[0]
  assert stop in lifecycle and "RECOVERY_REQUEST" not in lifecycle
  assert "RECOVERY_REQUEST" in output.split("Receiver recent performance", 1)[1]


def test_remote_journal_only_suppresses_complete_known_successful_gpu_reads(remote_journal):
  known = gpu_sudo_transaction()
  performance = journal_line("[CLUSTER_H264_RX_PERF] camera_display_fps=17")
  output, suppressed = remote_journal.compact_journal([known[0], performance, *known[1:]])
  assert output == [performance]
  assert suppressed == 3


@pytest.mark.parametrize("change", ["auth_failure", "other_command", "extra_error", "incomplete", "other_process"])
def test_remote_journal_keeps_auth_failures_unknown_errors_and_incomplete_reads(remote_journal, change):
  lines = gpu_sudo_transaction()
  if change == "auth_failure":
    lines[1] = journal_line("sudo: a password is required", source="sudo")
  elif change == "other_command":
    lines[2] = lines[2].replace("/usr/bin/head -c 4097 --", "/usr/bin/cat")
  elif change == "extra_error":
    lines.insert(1, journal_line("unexpected GPU reader failure", source="sudo"))
  elif change == "incomplete":
    lines.pop(0)
  else:
    lines = [line.replace("sudo[", "unknown[") for line in lines]
  assert remote_journal.compact_journal(lines) == (lines, 0)


def test_remote_journal_compacts_exact_decoder_runs_with_time_ranges_and_order(remote_journal):
  performance = journal_line("[CLUSTER_H264_RX_PERF] decoder_errors=3", second=4)
  unknown = journal_line("WARNING aiortc.codecs.h264: unexpected decoder error", second=2)
  lines = [decoder_warning(9), *gpu_sudo_transaction(), decoder_warning(8), decoder_warning(7),
           performance, decoder_warning(3), unknown, decoder_warning(1, pid=124), decoder_warning(0)]
  output, suppressed = remote_journal.compact_journal(lines)
  assert output[0] == lines[0]
  assert "decoder_warning_total=3" in output[1]
  assert "newest=2026-10-26T09:02:09" in output[1] and "oldest=2026-10-26T09:02:07" in output[1]
  assert output[2:] == [performance, decoder_warning(3), unknown, decoder_warning(1, pid=124), decoder_warning(0)]
  assert suppressed == 3


def test_remote_journal_compacts_current_aiortc_warning_and_preserves_distinct_errors(remote_journal):
  legacy = decoder_warning()
  current = legacy.replace("aiortc.codecs.h264: H264Decoder() failed to decode, skipping package",
                           "aiortc.rtcrtpreceiver: RTCRtpReceiver(video) failed to decode H264 frame")
  vp8 = current.replace("decode H264 frame", "decode VP8 frame")
  output, _ = remote_journal.compact_journal([legacy, current, current, vp8, current])
  assert output[:2] == [legacy, current]
  assert "decoder_warning_total=2" in output[2]
  assert output[3:] == [vp8, current]


def test_remote_journal_section_cap_keeps_complete_utf8_records_and_explicit_limits(remote_journal, capsys):
  remote_journal.emit_section("test", ["가나다", "last record"], 10, raw_limited=True, suppressed=3)
  output = capsys.readouterr().out
  assert "가나다\n" in output and "last record" not in output
  assert "SECTION LIMITED" in output and "SCAN LIMITED" in output
  assert "successful_gpu_sudo_lines_omitted=3" in output


def test_remote_journal_reads_are_byte_bounded_and_kill_only_its_journal_child(remote_journal, monkeypatch):
  process = SimpleNamespace(stdout=BytesIO(b"new\nold\n" + b"x" * 100), terminate=Mock(), kill=Mock(),
                            wait=Mock(return_value=-15))
  spawn = Mock(return_value=process)
  monkeypatch.setattr(remote_journal.subprocess, "Popen", spawn)
  lines, status, limited = remote_journal.read_journal(["-n", "20000"], 10)
  assert lines == ["new", "old"] and status == -15 and limited
  assert spawn.call_args.args[0] == remote_journal.BASE + ["-n", "20000"]
  assert spawn.call_args.kwargs["stdin"] == subprocess.DEVNULL
  assert process.stdout.closed
  process.terminate.assert_called_once()
  process.kill.assert_not_called()


@pytest.mark.parametrize("filter_status", [0, 1])
def test_remote_journal_reserves_startup_before_long_performance_tail(remote_journal, capsys, filter_status):
  startup = journal_line("[CLUSTER_RX_BUILD] source_sha256=installed-build", second=0)
  performance = journal_line("[CLUSTER_H264_RX_PERF] " + "camera_display_fps=17 " * 30, second=1)
  failures = [decoder_warning(3)] * 1000
  raw = [*gpu_sudo_transaction(), performance, *failures, *([performance] * 1000)]
  if filter_status:
    raw.append(startup)
  calls = []

  def read_journal(arguments, limit):
    calls.append((arguments, limit))
    if arguments[0] == "--grep=" + remote_journal.STARTUP_PATTERN:
      return ([startup] if filter_status == 0 else []), filter_status, False
    if arguments[0] == "--grep=" + remote_journal.SLOW_FRAME_PATTERN:
      return [], filter_status, False
    if arguments[0].startswith("--grep="):
      return [journal_line("[CLUSTER_RX_CONNECT] C4 retry") for _ in range(160)], filter_status, False
    return raw, 0, False

  remote_journal.main.__globals__["read_journal"] = read_journal
  assert remote_journal.main() == 0
  output = capsys.readouterr().out
  assert output.index("source_sha256=installed-build") < output.index("Receiver recent performance")
  assert "camera_display_fps=17" in output and "decoder_warning_total=1000" in output
  assert "session opened" not in output and "COMMAND=/usr/bin/head" not in output
  assert "JOURNAL SECTION LIMITED" in output
  assert len(output.encode()) < collector.COLLECTION.max_output_bytes - 48 * 1024
  assert calls == [(["--grep=" + remote_journal.STARTUP_PATTERN, "-n", "40"], 128 * 1024),
                   (["--grep=" + remote_journal.SLOW_FRAME_PATTERN, "-n", "20"], 32 * 1024),
                   (["--grep=" + remote_journal.LIFECYCLE_PATTERN, "-n", "160"], 256 * 1024),
                   (["-n", "20000"], 8 * 1024 * 1024)]


@pytest.mark.parametrize("filter_status", [0, 1])
def test_remote_journal_reserves_early_slow_frame_independent_of_lifecycle_and_recent_tail(remote_journal, capsys, filter_status):
  slow = journal_line("[CLUSTER_H264_SLOW_FRAME] render_ms=1655.0 | phase=first_path", second=0)
  startup = journal_line("[CLUSTER_RX_BUILD] source_sha256=installed-build", second=1)
  recovery = journal_line("[CLUSTER_H264_RECOVERY_REQUEST] reason=decoder_error", second=2)
  perf = journal_line("[CLUSTER_H264_RX_PERF] camera_display_fps=18", second=3)
  def read_journal(arguments, _limit):
    if arguments[0] == "--grep=" + remote_journal.STARTUP_PATTERN:
      return [startup], 0, False
    if arguments[0] == "--grep=" + remote_journal.SLOW_FRAME_PATTERN:
      return ([slow] if filter_status == 0 else []), filter_status, False
    if arguments[0] == "--grep=" + remote_journal.LIFECYCLE_PATTERN:
      return [recovery] * 160, 0, False
    # A functioning dedicated query can preserve an early slow frame that
    # is absent from BOTH normal retained sections on a long drive.
    return [perf] * 100 + ([slow] if filter_status else []), 0, False
  remote_journal.main.__globals__["read_journal"] = read_journal
  assert remote_journal.main() == 0
  output = capsys.readouterr().out
  slow_section = output.split("Receiver slow frame events", 1)[1].split("Receiver lifecycle events", 1)[0]
  assert slow in slow_section and "source_sha256" not in slow_section
  assert output.index("source_sha256=installed-build") < output.index("Receiver slow frame events")
  assert "slow-frame query unavailable" in output if filter_status else "slow-frame query unavailable" not in output
  assert not re.search(remote_journal.STARTUP_PATTERN, slow)


@pytest.mark.parametrize("payload_bytes", [10, 900])
def test_remote_slow_frame_reservation_has_separate_row_and_byte_limits(remote_journal, capsys, payload_bytes):
  slow = [journal_line("[CLUSTER_H264_SLOW_FRAME] index=" + str(index) + " | " + "x" * payload_bytes) for index in range(30)]
  def read_journal(arguments, _limit):
    if arguments[0] == "--grep=" + remote_journal.SLOW_FRAME_PATTERN:
      return slow, 0, False
    return [], 0, False
  remote_journal.main.__globals__["read_journal"] = read_journal
  assert remote_journal.main() == 0
  output = capsys.readouterr().out
  section = output.split("Receiver slow frame events", 1)[1].split("Receiver lifecycle events", 1)[0]
  assert section.count("[CLUSTER_H264_SLOW_FRAME]") <= 20
  assert len(section.encode()) < 17 * 1024
  if payload_bytes == 900:
    assert "JOURNAL SECTION LIMITED" in section
  else:
    assert section.count("[CLUSTER_H264_SLOW_FRAME]") == 20
    assert "index=20 |" not in section
  assert len(output.encode()) < collector.COLLECTION.max_output_bytes


def test_subprocess_timeout_kills_detached_session_and_preserves_bounded_partial_output(monkeypatch):
  process = SimpleNamespace(pid=123456, stdout=BytesIO(b"partial journal"), stderr=BytesIO(b"network unavailable"),
                            returncode=-9, wait=Mock(side_effect=[subprocess.TimeoutExpired("ssh", 1), -9]), kill=Mock())
  spawn = Mock(return_value=process)
  killpg = Mock()
  monkeypatch.setattr(collector.subprocess, "Popen", spawn)
  monkeypatch.setattr(collector.os, "killpg", killpg, raising=False)
  result = collector._run_ssh(["mock-ssh"], {}, 1.0)
  assert result.timed_out
  assert result.stdout == "partial journal"
  assert result.stderr == "network unavailable"
  assert spawn.call_args.kwargs["start_new_session"]
  assert spawn.call_args.kwargs["stdin"] == subprocess.DEVNULL
  assert killpg.called if os.name == "posix" else process.kill.called


@pytest.fixture
def local_wifi(monkeypatch, tmp_path):
  monkeypatch.setattr(collector.sys, "platform", "linux")
  monkeypatch.setattr(collector.shutil, "which", lambda command, **_kwargs: "/mock/" + command)
  # A mutable fake clock exercises budgets without issuing local/network I/O.
  clock = SimpleNamespace(now=100.0)
  monkeypatch.setattr(collector.time, "monotonic", lambda: clock.now)
  return clock, tmp_path


def test_c4_wifi_uses_route_device_and_rebuilds_only_private_numeric_fields(local_wifi):
  clock, sysfs = local_wifi
  statistics = sysfs / "wlan1" / "statistics"
  statistics.mkdir(parents=True)
  (statistics / "rx_bytes").write_text("1234567\n", encoding="ascii")
  (statistics / "rx_errors").write_text("0\n", encoding="ascii")
  (statistics / "tx_packets").write_text("bad-sensitive-value", encoding="ascii")
  calls = []
  private = "PrivateSSID-AB:CD:EF:00:11:22"

  def runner(command, environ, timeout):
    calls.append(command)
    assert "CLUSTER_PI_PASSWORD" not in environ
    assert environ["LC_ALL"] == "C"
    assert 0 < timeout <= min(0.4, 102.0 - clock.now)
    clock.now += 0.05
    if command[0] == "/mock/ip":
      output = '[{"dev":"wlan1","prefsrc":"192.168.77.40","dst":"192.168.77.118"}]'
    elif command[-1] == "power_save":
      output = "Power save: off\n"
    elif command[-1] == "link":
      output = (f"Connected to AB:CD:EF:00:11:22\n\tSSID: {private}\n\tfreq: 2447.0\n\tsignal: -42 dBm\n"
                + "\trx bitrate: 86.7 MBit/s VHT-MCS 8\n\ttx bitrate: 65.0 MBit/s\n")
    elif command[-1] == "info":
      output = f"Interface wlan1\n\taddr AB:CD:EF:00:11:22\n\tssid {private}\n\ttype managed\n\tchannel 8 (2447 MHz), width: 20 MHz\n"
    else:
      output = "Station AB:CD:EF:00:11:22 (on wlan1)\n\ttx retries: 12\n\ttx failed: 3\n\tsignal avg: -44 [-44] dBm\n\texpected throughput: 11.123Mbps\n"
    return collector.SSHResult(0, output, private)

  text = collector.collect_c4_wifi("192.168.77.118", {"CLUSTER_PI_PASSWORD": "sensitive"}, 125.0, runner, sysfs)
  assert calls[0] == ["/mock/ip", "-j", "route", "get", "192.168.77.118"]
  assert all(command[2] == "wlan1" for command in calls[1:])
  for expected in ("route_interface=wlan1", "power_save=off", "interface_type=managed", "freq_mhz=2447.0",
                   "channel_freq_mhz=2447", "signal_dbm=-42", "rx_bitrate_mbps=86.7", "tx_bitrate_mbps=65.0",
                   "station_1_tx_retries=12", "station_1_tx_failed=3", "station_1_signal_avg_dbm=-44",
                   "station_1_expected_throughput_mbps=11.123", "interface_rx_bytes=1234567", "interface_rx_errors=0"):
    assert expected in text
  for excluded in (private, "AB:CD", "192.168.", "prefsrc", "sensitive", "bad-sensitive-value"):
    assert excluded not in text
  assert len(text.encode()) <= collector.COLLECTION.max_local_wifi_bytes


@pytest.mark.parametrize("interface", ["../private", "wlan0/../../secret", "--help", "wlan0;id", "x" * 16, None])
def test_c4_wifi_rejects_unsafe_route_interfaces_before_iw_or_sysfs(local_wifi, interface):
  import json
  _, sysfs = local_wifi
  runner = Mock(return_value=collector.SSHResult(0, json.dumps([{"dev": interface}]), "private stderr"))
  text = collector.collect_c4_wifi("192.168.77.118", {}, 125.0, runner, sysfs)
  assert runner.call_count == 1
  assert "route_interface_unavailable" in text
  assert "private stderr" not in text


def test_c4_wifi_caps_anonymous_ap_stations_to_two(local_wifi):
  _, sysfs = local_wifi

  def runner(command, _env, _timeout):
    if command[0] == "/mock/ip":
      output = '[{"dev":"ap0"}]'
    elif command[-1] == "info":
      output = "\ttype AP\n\tchannel 1 (2412 MHz)\n"
    elif command[-1] == "dump":
      output = "".join(f"Station 00:11:22:33:44:{index:02x} (on ap0)\n\ttx retries: {index}\n" for index in range(4))
    else:
      output = "SSID: private\n"
    return collector.SSHResult(0, output, "")

  text = collector.collect_c4_wifi("192.168.77.118", {}, 125.0, runner, sysfs)
  assert "interface_type=AP" in text
  assert "anonymous_stations_observed=4" in text
  assert "station_1_tx_retries=0" in text and "station_2_tx_retries=1" in text
  assert "station_3" not in text and "additional_stations_omitted=1" in text
  assert "may not be the Pi" in text
  assert "00:11" not in text and "private" not in text


def test_c4_wifi_shares_two_second_local_budget_and_overall_deadline(local_wifi):
  clock, sysfs = local_wifi
  calls = []

  def runner(command, _env, timeout):
    calls.append(timeout)
    clock.now += timeout
    if command[0] == "/mock/ip":
      return collector.SSHResult(0, '[{"dev":"wlan0"}]', "")
    return collector.SSHResult(-9, "SSID: private", "private error", timed_out=True)

  text = collector.collect_c4_wifi("192.168.77.118", {}, 100.75, runner, sysfs)
  assert sum(calls) <= 0.75 and clock.now <= 100.75
  assert "command_status=timeout" in text and "local_deadline" in text
  assert "private" not in text


def test_c4_wifi_command_and_platform_failures_are_nonfatal(local_wifi, monkeypatch):
  _, sysfs = local_wifi
  runner = Mock(side_effect=FileNotFoundError("private command details"))
  text = collector.collect_c4_wifi("192.168.77.118", {}, 125.0, runner, sysfs)
  assert "command_status=unavailable" in text and "private" not in text
  monkeypatch.setattr(collector.sys, "platform", "win32")
  runner.reset_mock()
  assert collector.collect_c4_wifi("192.168.77.118", {}, 125.0, runner, sysfs) == "status=unsupported_platform"
  runner.assert_not_called()


def test_c4_wifi_metadata_precedes_pi_journal_and_survives_report_cap(state, monkeypatch):
  log, output = state
  monkeypatch.setattr(collector, "collect_c4_wifi", lambda _host, _env, _deadline: "power_save=off\nstation_1_tx_retries=10")
  runner = Mock(return_value=collector.SSHResult(0, "journal\n" * collector.COLLECTION.max_output_bytes, ""))
  assert collector.collect_pi_log(log, output, {}, runner)
  text = output.read_text(encoding="utf-8")
  assert text.index("C4 Wi-Fi snapshot") < text.index("Orange Pi diagnostics ---")
  assert "power_save=off" in text and "station_1_tx_retries=10" in text
  assert output.stat().st_size <= collector.COLLECTION.max_output_bytes


def test_local_command_capture_has_small_limits(monkeypatch):
  process = SimpleNamespace(pid=123456, stdout=BytesIO(b"a" * (collector.COLLECTION.max_local_command_bytes + 99)),
                            stderr=BytesIO(b"private" * 200), returncode=0, wait=Mock(return_value=0))
  monkeypatch.setattr(collector.subprocess, "Popen", Mock(return_value=process))
  result = collector._run_local(["mock-iw"], {}, 0.4)
  assert len(result.stdout) == collector.COLLECTION.max_local_command_bytes
  assert len(result.stderr) == 1024 and result.truncated


def test_local_wifi_timeouts_leave_remaining_deadline_for_pi_ssh(local_wifi, monkeypatch):
  clock, directory = local_wifi
  log, output = directory / "cluster_debug.log", directory / "cluster_pi_debug.log"
  log.write_text("", encoding="utf-8")
  monkeypatch.setattr(collector, "get_connected_pi_ip", lambda: "192.168.77.118")

  def local_runner(command, _env, timeout):
    clock.now += timeout
    if command[0] == "/mock/ip":
      return collector.SSHResult(0, '[{"dev":"wlan0"}]', "")
    return collector.SSHResult(-9, "SSID: private", "private timeout", timed_out=True)

  monkeypatch.setattr(collector, "_run_local", local_runner)
  ssh = Mock(return_value=collector.SSHResult(0, "Pi journal", ""))
  assert collector.collect_pi_log(log, output, {}, ssh)
  assert ssh.call_count == 1
  assert ssh.call_args.args[2] == pytest.approx(23.0)
  assert clock.now == pytest.approx(102.0)
  text = output.read_text(encoding="utf-8")
  assert "command_status=timeout" in text and "Collection status: ok" in text
  assert "Pi journal" in text and "private" not in text

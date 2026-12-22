import os
from pathlib import Path
import shutil
import subprocess

import pytest


REPO = Path(__file__).resolve().parents[4]
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")
pytestmark = pytest.mark.skipif(not BASH, reason="Bash is required to check launch dependency preparation")


def _run_launcher(tmp_path, source, command, *, check_status, network_status, install_status):
  function = "function install_addon_dependencies {" + source.split("function install_addon_dependencies {", 1)[1].split("function agnos_init", 1)[0]
  harness = function + '''
DIR="$PWD/checkout with spaces"
PARAMS_ROOT="$PWD/params with spaces"
start_boot_spinner() { printf 'START\n' >> "$MOCK_LOG"; }
stop_boot_spinner() { printf 'STOP\n' >> "$MOCK_LOG"; }
wait_for_network() {
  printf 'NETWORK <%s>\n' "$1" >> "$MOCK_LOG"
  return "$NETWORK_STATUS"
}
python3() {
  printf 'CALL' >> "$MOCK_LOG"
  printf '<%s>' "$@" >> "$MOCK_LOG"
  printf '\n' >> "$MOCK_LOG"
  if [[ ${!#} == --check ]]; then return "$CHECK_STATUS"; fi
  return "$INSTALL_STATUS"
}
''' + command
  script = tmp_path / "check.sh"
  script.write_text(harness, encoding="utf-8", newline="\n")
  log = tmp_path / "calls.log"
  result = subprocess.run([BASH, str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=15,
                          env=dict(os.environ, MOCK_LOG=str(log), CHECK_STATUS=str(check_status), NETWORK_STATUS=str(network_status),
                                   INSTALL_STATUS=str(install_status)))
  return result, log.read_text().splitlines()


@pytest.mark.parametrize("check_status,network_status,install_status,expected,install_calls", [
  (0, 1, 7, 0, 1),  # A ready cache needs neither the network nor the installer.
  (1, 0, 0, 0, 2),
  (1, 0, 7, 1, 2),
  (1, 1, 0, 1, 1),
])
def test_launcher_selects_dependencies_and_always_stops_spinner(tmp_path, check_status, network_status, install_status, expected, install_calls):
  source = (REPO / "launch_chffrplus.sh").read_text(encoding="utf-8")
  result, lines = _run_launcher(tmp_path, source, "install_addon_dependencies\n", check_status=check_status,
                                network_status=network_status, install_status=install_status)
  assert result.returncode == expected, result.stderr
  assert [line for line in lines if not line.startswith("CALL")] == (["START", "NETWORK <20>", "STOP"] if check_status else [])
  calls = [line for line in lines if line.startswith("CALL")]
  assert len(calls) == install_calls
  assert "/checkout with spaces/openpilot/selfdrive/addon/dependencies.py><selected><--params-root>" in calls[0]
  assert calls[0].endswith("/params with spaces/d><--check>")
  if len(calls) == 2:
    assert calls[1] == calls[0].removesuffix("<--check>")


@pytest.mark.parametrize("network_status,install_status,message", [
  (1, 0, "Network unavailable"),
  (0, 7, "Failed to prepare enabled addon dependencies"),
])
def test_optional_dependency_failure_continues_to_manager(tmp_path, network_status, install_status, message):
  source = (REPO / "launch_chffrplus.sh").read_text(encoding="utf-8")
  launch = source.split("function launch {", 1)[1]
  startup = launch[launch.index("\n  install_addon_dependencies"):].split("./manager.py", 1)[0] + "./manager.py\n"
  manager_dir = tmp_path / "checkout with spaces" / "openpilot/system/manager"
  manager_dir.mkdir(parents=True)
  for name, entry in (("build.py", "BUILD"), ("manager.py", "MANAGER")):
    script = manager_dir / name
    script.write_text(f'#!/usr/bin/env bash\nprintf "{entry}\\n" >> "$MOCK_LOG"\n', encoding="utf-8", newline="\n")
    script.chmod(0o755)

  result, lines = _run_launcher(tmp_path, source, 'cd "$DIR" || exit 1\n' + startup, check_status=1,
                                network_status=network_status, install_status=install_status)
  assert result.returncode == 0, result.stderr
  assert message in result.stderr
  assert "Addon dependencies not ready; continuing startup" in result.stderr
  assert lines[-3:] == ["STOP", "BUILD", "MANAGER"]


@pytest.mark.parametrize("agnos,route,dns,timeout,expected,calls", [
  (False, "", "down", "7", 0, []),
  (True, "", "ready", "1", 124, ["timeout 1", "route"]),
  (True, "default via 192.0.2.1 dev wlan0", "ready", "", 0, ["timeout 20", "route", "dns"]),
  (True, "default dev eth0", "retry", "7", 0, ["timeout 7", "route", "dns", "route", "dns"]),
  (True, "default dev wlan0", "down", "1", 124, ["timeout 1", "route", "dns"]),
])
def test_network_wait_checks_route_and_dns_only_on_agnos(agnos, route, dns, timeout, expected, calls):
  source = (REPO / "launch_chffrplus.sh").read_text(encoding="utf-8")
  function = "function wait_for_network {" + source.split("function wait_for_network {", 1)[1].split("function install_addon_dependencies", 1)[0]
  harness = function + '''
function [ { [[ $* == "-f /AGNOS ]" && $AGNOS == 1 ]]; }
timeout() { echo "timeout $1" >&2; command timeout "$@"; }
ip() {
  [[ $* == "-4 route show default" ]] || exit 2
  echo route >&2
  echo "$ROUTE"
}
getent() {
  [[ $* == "ahostsv4 pypi.org" ]] || exit 2
  echo dns >&2
  if [[ $DNS == down ]]; then command sleep 10; fi
  [[ $DNS == ready ]]
}
sleep() {
  [[ $1 == 1 ]] || exit 2
  if [[ $DNS == retry ]]; then DNS=ready; else command sleep 10; fi
}
export -f ip getent sleep
wait_for_network "$@"
'''
  result = subprocess.run([BASH, "-c", harness, "wait_test", *([timeout] if timeout else [])],
                          capture_output=True, text=True, timeout=15,
                          env=dict(os.environ, AGNOS=str(int(agnos)), ROUTE=route, DNS=dns))
  assert result.returncode == expected, result.stderr
  assert result.stderr.splitlines() == calls


def test_launch_script_has_valid_bash_syntax():
  result = subprocess.run([BASH, "-n", str(REPO / "launch_chffrplus.sh")], capture_output=True, text=True, timeout=15)
  assert result.returncode == 0, result.stderr

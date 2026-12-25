import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")
pytestmark = pytest.mark.skipif(not BASH, reason="Bash is needed to check Orange Pi scripts")


@pytest.fixture
def script_sandbox(tmp_path):
  scripts = tmp_path / "package with spaces" / "scripts"
  shutil.copytree(SCRIPTS, scripts)
  common = scripts / "common.sh"
  # Replace only the receiver boundary: run the actual wrappers without Python,
  # a DRM device, or any process that would draw on a developer's screen.
  with common.open("a", encoding="utf-8", newline="\n") as file:
    file.write('''
run_receiver() {
  printf 'driver=%s renderer=%s acceleration=%s\n' "${SDL_VIDEODRIVER:-}" "${SDL_RENDER_DRIVER:-}" "${SDL_FRAMEBUFFER_ACCELERATION:-}"
  printf 'argument=%s\n' "$@"
}
''')
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir()
  for command, contents in {
    "id": "case ${1:-} in -u) printf '0\\n';; -gn) printf 'orangepi\\n';; *) exit 0;; esac",
    "nmcli": '''case "$*" in
  *GENERAL.TYPE*) printf 'wifi\\n';;
  *GENERAL.CON-UUID*) printf '%s\\n' "${MOCK_ACTIVE_UUID:---}";;
  *DEVICE,TYPE*) printf 'wlan0:wifi\\n';;
  *) printf 'nmcli argument=%s\\n' "$@";;
esac''',
    "ip": "printf 'ip argument=%s\\n' \"$@\"",
    "iw": '''printf '%s\\n' "$*" >> "${IW_CALL_LOG:-iw.log}"
[[ ${MOCK_IW_ERROR:-} != 1 ]] || exit 1
[[ "$*" != *'get power_save' ]] || printf 'Power save: %s\\n' "${MOCK_IW_POWER:-off}"''',
    "systemctl": '''printf '%s\\n' "$*" >> "$SYSTEMCTL_CALL_LOG"
case "$1" in
  show) printf 'loaded\\n';;
  get-default) printf 'graphical.target\\n';;
  reset-failed)
    case ${MOCK_RESET_ERROR:-} in
      not-loaded)
        printf 'Failed to reset failed state of unit cluster-hdmi.service: Unit cluster-hdmi.service not loaded.\\n' >&2
        exit 1;;
      access-denied) printf 'Failed to reset failed state: Access denied\\n' >&2; exit 1;;
    esac;;
  enable|restart)
    if [[ ${MOCK_START_ERROR:-} == 1 ]]; then
      printf 'Service start failed\\n' >&2
      exit 1
    fi;;
esac''',
  }.items():
    path = bin_dir / command
    path.write_text("#!/usr/bin/env bash\n" + contents + "\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)
  return scripts, bin_dir


def _run_script(script_sandbox, name, *args, display=None, extra_env=None, timeout=10):
  scripts, bin_dir = script_sandbox
  # Relative paths also work under Git Bash on Windows without drive conversion.
  env = dict(os.environ, PATH="bin:/usr/bin:/bin")
  env.pop("DISPLAY", None)
  if display is not None:
    env["DISPLAY"] = display
  env.update(extra_env or {})
  # Git for Windows prepends its own tools to PATH on startup. Set the mock
  # command path inside Bash before executing the wrapper under test.
  return subprocess.run([BASH, "-c", 'export PATH="bin:/usr/bin:/bin"; exec bash "$@"', "script-test",
                         (scripts.relative_to(bin_dir.parent) / name).as_posix(), *args],
                        cwd=bin_dir.parent, env=env, capture_output=True, text=True, encoding="utf-8", timeout=timeout, check=False)


def test_desktop_requires_the_logged_in_session(script_sandbox):
  result = _run_script(script_sandbox, "run_desktop.sh")
  assert result.returncode == 1
  assert "terminal in the Orange Pi desktop" in result.stderr
  assert "driver=" not in result.stdout


def test_desktop_uses_software_and_preserves_cli_arguments(script_sandbox):
  result = _run_script(script_sandbox, "run_desktop.sh", "--width", "1920", "--rotation", "0", "--log-touch", display=":3")
  assert result.returncode == 0, result.stderr
  assert "driver=x11 renderer=software acceleration=0" in result.stdout
  assert result.stdout.splitlines()[1:] == ["argument=--width", "argument=1920", "argument=--rotation", "argument=0", "argument=--log-touch"]


def test_wifi_prompts_for_password_and_treats_ssid_as_one_argument(script_sandbox):
  ssid = "Android hotspot; $(touch unexpected-file)"
  result = _run_script(script_sandbox, "connect_wifi.sh", ssid, "wlan1")
  assert result.returncode == 0, result.stderr
  assert result.stdout.splitlines() == [
    "nmcli argument=--ask", "nmcli argument=device", "nmcli argument=wifi", "nmcli argument=connect",
    f"nmcli argument={ssid}", "nmcli argument=ifname", "nmcli argument=wlan1",
    "ip argument=-4", "ip argument=addr", "ip argument=show", "ip argument=dev", "ip argument=wlan1",
  ]
  assert not (script_sandbox[1].parent / "unexpected-file").exists()


@pytest.mark.parametrize("status, expected", [("connected", "2\n"), ("disconnected", "")])
def test_card_selection_skips_disconnected_hdmi_and_gpu_only_cards(tmp_path, status, expected):
  sysfs = tmp_path / "drm"
  for name, state in (("card0-HDMI-A-1", "disconnected"), ("card2-HDMI-A-1", status)):
    connector = sysfs / name
    connector.mkdir(parents=True)
    (connector / "status").write_text(state + "\n", encoding="utf-8")
  (sysfs / "card1").mkdir()
  result = subprocess.run([BASH, "-c", 'source "$1"; hdmi_card_index "$2"', "test", (SCRIPTS / "common.sh").as_posix(), "drm"],
                          cwd=tmp_path, capture_output=True, text=True, timeout=10, check=False)
  assert result.returncode == (0 if expected else 1), result.stderr
  assert result.stdout == expected


def _service_environment(script_sandbox):
  scripts, _ = script_sandbox
  # Redirect only filesystem boundaries to the sandbox. systemctl is a recorder,
  # so this verifies service actions without changing the host's boot settings.
  service = scripts / "service.sh"
  service.write_text(service.read_text(encoding="utf-8")
                     .replace("/opt/cluster-receiver", '"$PACKAGE_DIR"')
                     .replace("/var/lib/cluster-receiver", '"$TEST_STATE_DIR"')
                     .replace("/etc/systemd/system", '"$TEST_UNIT_DIR"'), encoding="utf-8", newline="\n")
  helper = scripts / "wifi_boot_setup.sh"
  helper.write_text(helper.read_text(encoding="utf-8")
                    .replace("TARGET=/opt/cluster-receiver", 'TARGET="$PACKAGE_DIR"')
                    .replace("WIFI_CONF=/etc/systemd/system/cluster-hdmi.service.d/wifi.conf",
                             'WIFI_CONF="$TEST_UNIT_DIR/cluster-hdmi.service.d/wifi.conf"')
                    .replace("WIFI_DISPATCHER=/etc/NetworkManager/dispatcher.d/90-cluster-wifi-power",
                             'WIFI_DISPATCHER="$TEST_DISPATCHER_DIR/90-cluster-wifi-power"'), encoding="utf-8", newline="\n")
  (scripts / "fan_setup.sh").write_text('printf "%s\\n" "$*" >> fan-setup.log\n', encoding="utf-8", newline="\n")
  (scripts / "udp_buffer_setup.sh").write_text('printf "%s\\n" "$*" >> udp-setup.log\n', encoding="utf-8", newline="\n")
  helper = scripts / "navdy_setup.sh"
  helper.write_text(helper.read_text(encoding="utf-8").replace("/etc/systemd/system/", '"$TEST_UNIT_DIR"/'),
                    encoding="utf-8", newline="\n")
  (scripts.parent / "cluster_receiver.py").touch()
  shutil.copyfile(SCRIPTS.parent / "cluster-hdmi.service", scripts.parent / "cluster-hdmi.service")
  shutil.copyfile(SCRIPTS.parent / "cluster-navdy.service", scripts.parent / "cluster-navdy.service")
  return {"TEST_STATE_DIR": "state with spaces", "TEST_UNIT_DIR": "units with spaces",
          "TEST_DISPATCHER_DIR": "NM dispatcher", "SYSTEMCTL_CALL_LOG": "systemctl.log", "CLUSTER_OS_PYTHON": "true"}


def test_service_enable_preserves_target_and_desktop_restores_it(script_sandbox):
  environment = _service_environment(script_sandbox)
  _, bin_dir = script_sandbox
  state = bin_dir.parent / environment["TEST_STATE_DIR"]
  units = bin_dir.parent / environment["TEST_UNIT_DIR"]
  log = bin_dir.parent / environment["SYSTEMCTL_CALL_LOG"]

  for _ in range(2):
    result = _run_script(script_sandbox, "service.sh", "enable", "receiver", extra_env=environment)
    assert result.returncode == 0, result.stderr
    assert (state / "previous-target").read_text() == "graphical.target\n"
  assert (units / "cluster-hdmi.service.d" / "account.conf").read_text() == "[Service]\nUser=receiver\nGroup=orangepi\n"
  for name in ("cluster-hdmi.service", "cluster-navdy.service"):
    assert "ExecStart=/usr/bin/python3.14 " in (units / name).read_text()
  assert "ExecStartPre=-+" in (units / "cluster-hdmi.service.d" / "wifi.conf").read_text()
  assert "Wants=cluster-navdy.service" in (units / "cluster-hdmi.service.d" / "navdy.conf").read_text()
  navdy = (units / "cluster-navdy.service").read_text()
  assert "PartOf=cluster-hdmi.service" in navdy
  assert "Wants=bluetooth.service orangepi-hardware-optimize.service" in navdy
  assert "orangepi-hardware-optimize.service" in next(line for line in navdy.splitlines() if line.startswith("After="))
  assert "ExecStartPre=-/usr/sbin/rfkill unblock bluetooth" in navdy
  actions = log.read_text().splitlines()
  assert actions.count("get-default") == 1
  assert actions.index("stop display-manager.service") < actions.index("enable --now cluster-hdmi.service")
  assert "set-default multi-user.target" in actions
  assert (bin_dir.parent / "fan-setup.log").read_text().splitlines() == ["install", "install"]

  result = _run_script(script_sandbox, "service.sh", "desktop", extra_env=environment)
  assert result.returncode == 0, result.stderr
  actions = log.read_text().splitlines()
  assert actions[-3:] == ["disable cluster-hdmi.service", "set-default graphical.target", "start display-manager.service"]
  assert (bin_dir.parent / "fan-setup.log").read_text().splitlines() == ["install", "install"]


@pytest.mark.parametrize("action", ["enable", "restart"])
def test_service_starts_when_reset_reports_unit_not_loaded(script_sandbox, action):
  environment = _service_environment(script_sandbox)
  environment["MOCK_RESET_ERROR"] = "not-loaded"
  result = _run_script(script_sandbox, "service.sh", action, extra_env=environment)
  assert result.returncode == 0, result.stderr
  assert "No loaded receiver state to reset" in result.stdout
  assert not result.stderr
  actions = (script_sandbox[1].parent / "systemctl.log").read_text().splitlines()
  start = "enable --now cluster-hdmi.service" if action == "enable" else "restart cluster-hdmi.service"
  assert start in actions
  assert actions[-1] == "status cluster-hdmi.service --no-pager"
  if action == "enable":
    assert actions.index(start) < actions.index("set-default multi-user.target")


@pytest.mark.parametrize("action", ["enable", "restart"])
def test_service_preserves_unexpected_reset_error(script_sandbox, action):
  environment = _service_environment(script_sandbox)
  environment["MOCK_RESET_ERROR"] = "access-denied"
  result = _run_script(script_sandbox, "service.sh", action, extra_env=environment)
  assert result.returncode != 0
  assert "Access denied" in result.stderr
  actions = (script_sandbox[1].parent / "systemctl.log").read_text().splitlines()
  assert not any(line.startswith(("enable ", "restart ", "set-default ")) for line in actions)


@pytest.mark.parametrize("action", ["enable", "restart"])
def test_service_start_errors_are_not_ignored_after_reset_is_skipped(script_sandbox, action):
  environment = _service_environment(script_sandbox)
  environment.update(MOCK_RESET_ERROR="not-loaded", MOCK_START_ERROR="1")
  result = _run_script(script_sandbox, "service.sh", action, extra_env=environment)
  assert result.returncode != 0
  assert "Service start failed" in result.stderr
  actions = (script_sandbox[1].parent / "systemctl.log").read_text().splitlines()
  assert not any(line.startswith("set-default ") for line in actions)
  assert actions[-1] != "status cluster-hdmi.service --no-pager"


def test_service_status_only_queries_enabled_and_running_state(script_sandbox):
  _, bin_dir = script_sandbox
  result = _run_script(script_sandbox, "service.sh", "status", extra_env={"SYSTEMCTL_CALL_LOG": "systemctl.log"})
  assert result.returncode == 0, result.stderr
  assert (bin_dir.parent / "systemctl.log").read_text().splitlines() == [
    "is-enabled cluster-hdmi.service", "status cluster-hdmi.service --no-pager",
  ]


@pytest.mark.parametrize("name", ["run_console.sh", "run_desktop.sh", "service.sh", "diagnose.sh", "ensure_wifi.sh", "wifi_power_save.sh"])
def test_help_needs_no_desktop_or_service_changes(script_sandbox, name):
  result = _run_script(script_sandbox, name, "--help")
  assert result.returncode == 0, result.stderr
  assert "Usage:" in result.stdout


def test_script_line_endings_and_bash_syntax():
  for script in sorted(SCRIPTS.glob("*.sh")):
    assert b"\r" not in script.read_bytes(), f"{script.name} must use LF line endings on Linux"
    result = subprocess.run([BASH, "-n", script.as_posix()], capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, f"{script.name}: {result.stderr}"


@pytest.fixture
def wifi_sandbox(script_sandbox):
  scripts, bin_dir = script_sandbox
  root = bin_dir.parent
  state = root / "wifi profiles"
  state.mkdir()
  ensure = scripts / "ensure_wifi.sh"
  ensure.write_text(ensure.read_text(encoding="utf-8")
                    .replace("LOCK_FILE=/run/lock/cluster-wifi.lock", 'LOCK_FILE="$TEST_WIFI_LOCK"'), encoding="utf-8", newline="\n")
  commands = {
    "flock": "exit 0",
    "nmcli": '''printf '%s\\n' "$*" >> "$NMCLI_CALL_LOG"
field=''
while [[ $# -gt 0 ]]; do
  case "$1" in
    --terse) shift;;
    --fields|--get-values) field=$2; shift 2;;
    --escape|--wait) shift 2;;
    *) break;;
  esac
done
case "$1 $2" in
  'device status') printf '%s\\n' "${MOCK_DEVICES:-wlan0:wifi}";;
  'device show')
    case "$field" in
      GENERAL.TYPE)
        if [[ "$3" == eth* ]]; then printf 'ethernet\\n'; else printf 'wifi\\n'; fi;;
      GENERAL.CON-UUID)
        if [[ -f "$NM_STATE/$3.active" ]]; then cat "$NM_STATE/$3.active"; else printf -- '--\\n'; fi;;
    esac;;
  'connection show')
    if [[ ${MOCK_NM_LIST_ERROR:-} == 1 ]]; then printf 'NetworkManager unavailable\\n' >&2; exit 10; fi
    if [[ $# == 2 ]]; then
      for file in "$NM_STATE"/*.type; do
        [[ -f "$file" ]] || continue
        uuid=${file##*/}; uuid=${uuid%.type}
        printf '%s:%s\\n' "$uuid" "$(< "$file")"
      done
    else
      case "$field" in
        802-11-wireless.ssid) cat "$NM_STATE/$4.ssid";;
        connection.interface-name) cat "$NM_STATE/$4.interface";;
      esac
    fi;;
  'connection add')
    if [[ ${MOCK_NM_ADD_ERROR:-} == 1 ]]; then printf 'Profile creation failed\\n' >&2; exit 1; fi
    uuid=00000000-0000-0000-0000-000000000099
    printf 'wifi\\n' > "$NM_STATE/$uuid.type"
    shift 2
    while [[ $# -gt 0 ]]; do
      case "$1" in
        ssid) printf '%s\\n' "$2" > "$NM_STATE/$uuid.ssid";;
        ifname) printf '%s\\n' "$2" > "$NM_STATE/$uuid.interface";;
        *) printf '%s\\n' "$2" > "$NM_STATE/$uuid.$1";;
      esac
      shift 2
    done;;
  'connection modify')
    uuid=$4; shift 4
    while [[ $# -gt 0 ]]; do
      printf '%s\\n' "$2" > "$NM_STATE/$uuid.$1"
      shift 2
    done;;
  'radio wifi') :;;
  *) printf 'Unexpected nmcli command\\n' >&2; exit 1;;
esac''',
  }
  for command, contents in commands.items():
    path = bin_dir / command
    path.write_text("#!/usr/bin/env bash\n" + contents + "\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)
  return script_sandbox, state, {"NM_STATE": state.name, "NMCLI_CALL_LOG": "nmcli.log", "TEST_WIFI_LOCK": "wifi.lock"}


def _wifi_profile(state, ssid="Android", interface="wlan0", kind="wifi", uuid="00000000-0000-0000-0000-000000000001"):
  for key, value in {"ssid": ssid, "interface": interface, "type": kind, "con-name": "Renamed hotspot"}.items():
    (state / f"{uuid}.{key}").write_text(value + "\n", encoding="utf-8")
  return uuid


def test_vehicle_wifi_is_saved_without_an_ap_and_repeated_setup_reuses_it(wifi_sandbox):
  sandbox, state, env = wifi_sandbox
  for _ in range(2):
    result = _run_script(sandbox, "ensure_wifi.sh", extra_env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "12345678" not in result.stdout + result.stderr
  assert len(list(state.glob("*.ssid"))) == 1
  uuid = "00000000-0000-0000-0000-000000000099"
  expected = {"ssid": "Android", "interface": "wlan0", "connection.autoconnect": "yes",
              "connection.autoconnect-priority": "100", "connection.autoconnect-retries": "0",
              "connection.permissions": "", "802-11-wireless.powersave": "2",
              "wifi-sec.key-mgmt": "wpa-psk", "wifi-sec.psk": "12345678", "wifi-sec.psk-flags": "0"}
  for key, value in expected.items():
    assert (state / f"{uuid}.{key}").read_text().rstrip("\n") == value
  log = (state.parent / "nmcli.log").read_text()
  assert log.count("connection add ") == 1
  assert log.count("connection modify ") == 1
  assert "connection up" not in log and "device wifi connect" not in log
  assert (state.parent / "iw.log").read_text().splitlines() == ["dev wlan0 set power_save off", "dev wlan0 get power_save"] * 2


def test_wifi_power_save_driver_error_preserves_the_profile_without_disconnect(wifi_sandbox):
  sandbox, state, env = wifi_sandbox
  result = _run_script(sandbox, "ensure_wifi.sh", extra_env=dict(env, MOCK_IW_ERROR="1"))
  assert result.returncode == 0, result.stdout + result.stderr
  assert "saved profile applies on reconnection" in result.stderr
  uuid = "00000000-0000-0000-0000-000000000099"
  assert (state / f"{uuid}.802-11-wireless.powersave").read_text() == "2\n"
  assert "connection up" not in (state.parent / "nmcli.log").read_text()


@pytest.mark.parametrize("interface", ["wlan0", "", "--"])
@pytest.mark.parametrize("kind", ["wifi", "802-11-wireless"])
def test_existing_wifi_profile_is_matched_by_ssid_and_keeps_other_settings(wifi_sandbox, interface, kind):
  sandbox, state, env = wifi_sandbox
  uuid = _wifi_profile(state, interface=interface, kind=kind)
  (state / f"{uuid}.ipv4.method").write_text("manual\n", encoding="utf-8")
  (state / f"{uuid}.wifi-sec.psk-flags").write_text("1\n", encoding="utf-8")
  result = _run_script(sandbox, "ensure_wifi.sh", extra_env=env)
  assert result.returncode == 0, result.stdout + result.stderr
  assert "profile reused" in result.stdout
  assert len(list(state.glob("*.ssid"))) == 1
  assert (state / f"{uuid}.con-name").read_text() == "Renamed hotspot\n"
  assert (state / f"{uuid}.ipv4.method").read_text() == "manual\n"
  assert (state / f"{uuid}.wifi-sec.psk-flags").read_text() == "1\n"


@pytest.mark.parametrize("ssid, interface, kind", [("Guest", "wlan0", "wifi"), ("Android", "wlan1", "wifi"), ("Android", "wlan0", "802-3-ethernet")])
def test_vehicle_wifi_does_not_replace_unrelated_profiles(wifi_sandbox, ssid, interface, kind):
  sandbox, state, env = wifi_sandbox
  uuid = _wifi_profile(state, ssid=ssid, interface=interface, kind=kind)
  result = _run_script(sandbox, "ensure_wifi.sh", extra_env=env)
  assert result.returncode == 0, result.stdout + result.stderr
  assert "profile saved" in result.stdout
  assert (state / f"{uuid}.ssid").read_text() == ssid + "\n"
  assert (state / f"{uuid}.interface").read_text() == interface + "\n"
  assert not (state / f"{uuid}.wifi-sec.psk").exists()


def test_vehicle_wifi_preserves_literal_credentials(wifi_sandbox):
  sandbox, state, env = wifi_sandbox
  ssid, password = "AP;$(touch gotcha)", "pass;$(touch gotcha)"
  env = dict(env, CLUSTER_WIFI_SSID=ssid, CLUSTER_WIFI_PASSWORD=password)
  result = _run_script(sandbox, "ensure_wifi.sh", "wlan1", extra_env=env)
  assert result.returncode == 0, result.stdout + result.stderr
  uuid = "00000000-0000-0000-0000-000000000099"
  assert (state / f"{uuid}.ssid").read_text() == ssid + "\n"
  assert (state / f"{uuid}.wifi-sec.psk").read_text() == password + "\n"
  assert not (state.parent / "gotcha").exists()
  assert password not in result.stdout + result.stderr


@pytest.mark.parametrize("failure", ["MOCK_NM_LIST_ERROR", "MOCK_NM_ADD_ERROR"])
def test_vehicle_wifi_reports_networkmanager_errors(wifi_sandbox, failure):
  sandbox, state, env = wifi_sandbox
  result = _run_script(sandbox, "ensure_wifi.sh", extra_env=dict(env, **{failure: "1"}))
  assert result.returncode != 0
  assert not list(state.glob("*.ssid"))
  assert "Automatic connection enabled" not in result.stdout


@pytest.mark.parametrize("nm_failure", [False, True])
def test_wifi_boot_setup_preserves_existing_receiver_and_account(wifi_sandbox, nm_failure):
  sandbox, _state, env = wifi_sandbox
  env.update(_service_environment(sandbox))
  root = sandbox[1].parent
  units = root / env["TEST_UNIT_DIR"]
  (units / "cluster-hdmi.service.d").mkdir(parents=True)
  unit = units / "cluster-hdmi.service"
  unit.write_text("[Service]\nUser=custom\nExecStart=custom display options\n", encoding="utf-8")
  account = units / "cluster-hdmi.service.d" / "account.conf"
  account.write_text("keep original account\n", encoding="utf-8")
  if nm_failure:
    env["MOCK_NM_LIST_ERROR"] = "1"
  result = _run_script(sandbox, "service.sh", "wifi", extra_env=env)
  assert (result.returncode != 0) == nm_failure, result.stdout + result.stderr
  assert unit.read_text() == "[Service]\nUser=custom\nExecStart=custom display options\n"
  assert account.read_text() == "keep original account\n"
  settings = (units / "cluster-hdmi.service.d" / "wifi.conf").read_text()
  assert "Wants=NetworkManager.service" in settings
  assert "After=NetworkManager.service" in settings
  assert "ExecStartPre=-+/usr/bin/timeout --kill-after=2s 10s /bin/bash " in settings
  assert "ensure_wifi.sh wlan0" in settings
  assert "wifi_power_save.sh" in settings
  assert "12345678" not in settings
  assert (root / "systemctl.log").read_text().splitlines() == ["daemon-reload", "start NetworkManager.service"]


def _write_checksums(directory):
  files = sorted(path for path in directory.rglob("*") if path.is_file() and path.name != "SHA256SUMS")
  (directory / "SHA256SUMS").write_text("".join(
    f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(directory).as_posix()}\n" for path in files
  ), encoding="utf-8", newline="\n")


@pytest.fixture
def update_sandbox(script_sandbox):
  scripts, bin_dir = script_sandbox
  root = bin_dir.parent
  updater = scripts / "update.sh"
  updater.write_text(updater.read_text(encoding="utf-8")
                     .replace("TARGET=/opt/cluster-receiver", 'TARGET="$TEST_TARGET_DIR"')
                     .replace("STATE=/var/lib/cluster-receiver/updates", 'STATE="$TEST_UPDATE_STATE_DIR"')
                     .replace("reboot_pending_file=/run/cluster-receiver-reboot-pending", 'reboot_pending_file="$TEST_REBOOT_PENDING"')
                     .replace("WIFI_CONF=/etc/systemd/system/cluster-hdmi.service.d/wifi.conf", 'WIFI_CONF="$TEST_WIFI_CONF"')
                     .replace("WIFI_DISPATCHER=/etc/NetworkManager/dispatcher.d/90-cluster-wifi-power",
                              'WIFI_DISPATCHER="$TEST_WIFI_DISPATCHER"')
                     .replace("/etc/systemd/system/cluster-hdmi.service", '"$TEST_UNIT_FILE"'), encoding="utf-8", newline="\n")
  environment = {
    "TEST_TARGET_DIR": "receiver with spaces", "TEST_UPDATE_STATE_DIR": "updates with spaces",
    "TEST_UNIT_FILE": "installed.service", "SYSTEMCTL_CALL_LOG": "systemctl.log",
    "TEST_REBOOT_PENDING": "cluster-receiver-reboot-pending",
    "MOCK_START_COUNT_FILE": "start-count", "MOCK_INVOCATION_COUNT_FILE": "invocation-count",
    "MOCK_WINDOWS_MODES": "1" if os.name == "nt" else "0",
    "TEST_WIFI_CONF": "unit dropins/wifi.conf", "TEST_WIFI_DISPATCHER": "NM dispatcher/90-cluster-wifi-power",
    "TEST_FAN_BOOT_FILE": "fan boot environment",
    "TEST_UDP_CONF": "unit dropins/udp-buffer.conf", "TEST_UDP_MAX_FILE": "udp-rmem-max",
    "TEST_NAVDY_UNIT": "unit dropins/installed-navdy.service", "TEST_NAVDY_CONF": "unit dropins/navdy.conf",
    "CLUSTER_OS_PYTHON": "preflight-python",
  }
  target = root / environment["TEST_TARGET_DIR"]
  incoming = root / "incoming with spaces"
  (root / environment["TEST_UDP_MAX_FILE"]).write_text("212992\n", encoding="ascii")
  for directory, label in ((target, "old"), (incoming, "new")):
    (directory / "scripts").mkdir(parents=True)
    for name in ("cluster_receiver.py", "hdmi_display.py"):
      (directory / name).write_text(f"# {label}\n", encoding="utf-8", newline="\n")
    for name in ("README.md", "requirements.txt", "cluster-hdmi.service"):
      (directory / name).write_text(label + "\n", encoding="utf-8", newline="\n")
    shutil.copyfile(scripts / "common.sh", directory / "scripts" / "common.sh")
  # The first update must work when the previously installed release has no
  # updater, and recovery must keep working after that release is restored.
  shutil.copyfile(updater, incoming / "scripts" / "update.sh")
  for name in ("control_socket.py", "hdmi_profiles.py", "display_controls.py", "texture_presenter.py", "touch_status.py",
               "receiver_build.py", "receiver_dependencies.py", "receiver_resources.py",
               "h264_receiver.py", "h264_protocol.py", "h264_jitter.py", "rtp_arrival.py", "h264_scene.py",
               "scene_layers.py", "camera_frame.py", "tbt_icons.py", "atc_labels.py", "path_worker.py",
               "cluster_renderer.py", "cluster_render_support.py", "model_render_support.py", "hud_render_support.py", "color_support.py",
               "navi_tbt_bridge.py", "navdy_pairing.py", "navdy_protocol.py", "navdy_confirmation.py"):
    (incoming / name).write_text("# current runtime dependency\n", encoding="utf-8", newline="\n")
  for name in ("ensure_wifi.sh", "wifi_boot_setup.sh", "wifi_power_save.sh", "prepare_h264.sh", "package_sources.sh"):
    shutil.copyfile(scripts / name, incoming / "scripts" / name)
  udp = scripts / "udp_buffer_setup.sh"
  (incoming / "scripts" / "udp_buffer_setup.sh").write_text(udp.read_text(encoding="utf-8")
    .replace("MAX_FILE=/proc/sys/net/core/rmem_max", 'MAX_FILE="$TEST_UDP_MAX_FILE"')
    .replace("UNIT_CONF=/etc/systemd/system/cluster-hdmi.service.d/udp-buffer.conf", 'UNIT_CONF="$TEST_UDP_CONF"')
    .replace("TARGET=/opt/cluster-receiver", 'TARGET="$TEST_TARGET_DIR"'), encoding="utf-8", newline="\n")
  shutil.copyfile(SCRIPTS.parent / "cluster-navdy.service", incoming / "cluster-navdy.service")
  navdy = scripts / "navdy_setup.sh"
  (incoming / "scripts" / "navdy_setup.sh").write_text(navdy.read_text(encoding="utf-8")
    .replace("UNIT_PATH=/etc/systemd/system/cluster-navdy.service", 'UNIT_PATH="$TEST_NAVDY_UNIT"')
    .replace("DROPIN_PATH=/etc/systemd/system/cluster-hdmi.service.d/navdy.conf", 'DROPIN_PATH="$TEST_NAVDY_CONF"'), encoding="utf-8", newline="\n")
  # Exercise the real updater transaction without changing host boot files.
  # The helper's own sysfs/device-tree behavior is tested separately.
  (incoming / "scripts" / "fan_setup.sh").write_text('''#!/usr/bin/env bash
set -euo pipefail
printf 'fan %s\\n' "$*" >> "$SYSTEMCTL_CALL_LOG"
case "$1" in
  snapshot)
    install -d -- "$2"
    [[ ! -f "$TEST_FAN_BOOT_FILE" ]] || cp -- "$TEST_FAN_BOOT_FILE" "$2/env"
    printf 'complete\\n' > "$2/state";;
  restore)
    [[ -f "$2/state" ]] || exit 0
    if [[ -f "$2/env" ]]; then cp -- "$2/env" "$TEST_FAN_BOOT_FILE"
    else rm -f -- "$TEST_FAN_BOOT_FILE"; fi;;
  install)
    printf 'fan minimum 60%%\\n' > "$TEST_FAN_BOOT_FILE"
    [[ ${MOCK_FAN_INSTALL_ERROR:-} != 1 ]];;
  *) exit 1;;
esac
''', encoding="utf-8", newline="\n")
  (incoming / "receiver_assets.txt").write_text("assets/fonts/NotoSansKR-Bold.ttf\nassets/icons/steer.png\n")
  for name in (incoming / "receiver_assets.txt").read_text().splitlines():
    path = incoming / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"new asset\x00\r\n")
  helper = incoming / "scripts" / "wifi_boot_setup.sh"
  helper.write_text(helper.read_text(encoding="utf-8")
                    .replace("TARGET=/opt/cluster-receiver", 'TARGET="$TEST_TARGET_DIR"')
                    .replace("WIFI_CONF=/etc/systemd/system/cluster-hdmi.service.d/wifi.conf", 'WIFI_CONF="$TEST_WIFI_CONF"')
                    .replace("WIFI_DISPATCHER=/etc/NetworkManager/dispatcher.d/90-cluster-wifi-power",
                             'WIFI_DISPATCHER="$TEST_WIFI_DISPATCHER"'), encoding="utf-8", newline="\n")
  (incoming / "new_module.py").write_text("# added in new release\n", encoding="utf-8")
  _write_checksums(incoming)
  (target / "local-settings.json").write_text('{"rotation":270}\n', encoding="utf-8")
  (root / "installed.service").write_text("keep custom ExecStart, User and Group\n", encoding="utf-8")
  (root / "account.conf").write_text("keep account drop-in\n", encoding="utf-8")
  for command, contents in {
    "systemctl": '''printf '%s\\n' "$*" >> "$SYSTEMCTL_CALL_LOG"
count=0
[[ ! -s "$MOCK_START_COUNT_FILE" ]] || read -r count < "$MOCK_START_COUNT_FILE"
case "$1" in
  show)
    case "$2" in
      --property=ActiveState) printf '%s\\n' "${MOCK_ACTIVE_STATE:-active}";;
      --property=InvocationID)
        if [[ ${MOCK_UNSTABLE_INVOCATION:-} == 1 && $count == 1 ]]; then
          reads=0
          [[ ! -s "$MOCK_INVOCATION_COUNT_FILE" ]] || read -r reads < "$MOCK_INVOCATION_COUNT_FILE"
          reads=$((reads + 1)); printf '%s\\n' "$reads" > "$MOCK_INVOCATION_COUNT_FILE"
          printf '%032x\\n' "$reads"
        else printf '%032x\\n' "$count"; fi;;
    esac;;
  start)
    count=$((count + 1)); printf '%s\\n' "$count" > "$MOCK_START_COUNT_FILE"
    if [[ ${MOCK_NEW_START_ERROR:-} == 1 && $count == 1 ]]; then exit 1; fi;;
  is-active)
    if [[ ${MOCK_ALL_RUNTIME_ERROR:-} == 1 || ( ${MOCK_NEW_RUNTIME_ERROR:-} == 1 && $count == 1 ) ]]; then exit 3; fi;;
esac''',
    "journalctl": '''printf 'journal %s\\n' "$*" >> "$SYSTEMCTL_CALL_LOG"
read -r count < "$MOCK_START_COUNT_FILE"
if [[ ${MOCK_MISSING_READY:-} == 1 && $count == 1 ]]; then
  printf 'No ready message in this invocation\\n'
else printf 'Cluster receiver ready\\nOrange Pi HDMI display ready\\n'; fi''',
    "preflight-python": '''cat > /dev/null
if [[ ${MOCK_NAVDY_DEPS_ERROR:-} == 1 && "$*" == *dbus.service* ]]; then exit 1; fi
if [[ ${MOCK_PREFLIGHT_ERROR:-} == 1 && ${1:-} == - ]]; then printf 'Python preflight failed\\n' >&2; exit 1; fi''',
    "bluetoothctl": "exit 0",
    "rfkill": "exit 0",
    "apt-get": "printf 'optional apt %s\\n' \"$*\" >> \"$SYSTEMCTL_CALL_LOG\"; exit 1",
    "sleep": "exit 0",
    "flock": "[[ ${MOCK_LOCK_ERROR:-} != 1 ]]",
    "install": '''if [[ -n ${MOCK_DIRECTORY_LOG:-} && ${1:-} == -d && ${3:-} == 755 ]]; then
  printf '%s\\n' "${!#}" >> "$MOCK_DIRECTORY_LOG"
fi
if [[ ${MOCK_COPY_ERROR:-} == 1 && "$*" == *"incoming with spaces/hdmi_display.py"* && "$*" == *".cluster-file."* ]]; then
  printf 'Simulated file copy failure\\n' >&2; exit 1
fi
if [[ ${MOCK_INTERRUPTED:-} == 1 && "$*" == *"incoming with spaces/hdmi_display.py"* && "$*" == *".cluster-file."* ]]; then
  kill -KILL "$PPID"
  exit 1
fi
if [[ -n ${MOCK_UPDATE_SIGNAL:-} && "$*" == *"incoming with spaces/hdmi_display.py"* && "$*" == *".cluster-file."* ]]; then
  kill -s "$MOCK_UPDATE_SIGNAL" "$PPID"
  exit 1
fi
if [[ ${MOCK_WINDOWS_MODES:-} == 1 ]]; then
  # Git Bash cannot represent owner-only Linux modes on all Windows ACLs.
  arguments=()
  for argument in "$@"; do
    if [[ "$argument" == 700 ]]; then arguments+=(755); else arguments+=("$argument"); fi
  done
  exec /usr/bin/install "${arguments[@]}"
fi
exec /usr/bin/install "$@"''',
  }.items():
    path = bin_dir / command
    path.write_text("#!/usr/bin/env bash\n" + contents + "\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)
  return script_sandbox, environment, target, incoming


def _update(update_sandbox, action="apply", extra_env=None, *, record_reboot=False, timeout=30):
  sandbox, environment, _target, incoming = update_sandbox
  environment = dict(environment, **(extra_env or {}))
  args = (action, incoming.name) if action == "apply" else (action,)
  if record_reboot:
    args += ("--record-reboot",)
  return _run_script(sandbox, "update.sh", *args, extra_env=environment, timeout=timeout)


@pytest.mark.parametrize("setup_error", [0, 1])
def test_gpu_reader_setup_runs_after_commit_and_cannot_undo_a_successful_update(update_sandbox, setup_error):
  sandbox, environment, target, _incoming = update_sandbox
  interpreter = sandbox[1] / "preflight-python"
  interpreter.write_text(interpreter.read_text().replace("cat > /dev/null", '''
if [[ ${2:-} == --install-gpu-access ]]; then
  if [[ -s "$TEST_UPDATE_STATE_DIR/latest" && ! -e "$TEST_UPDATE_STATE_DIR/recovery-needed" ]]; then
    printf 'gpu_setup_after_commit\\n' >> "$SYSTEMCTL_CALL_LOG"
  else printf 'gpu_setup_before_commit\\n' >> "$SYSTEMCTL_CALL_LOG"; exit 42; fi
  exit "${MOCK_GPU_SETUP_ERROR:-0}"
fi
cat > /dev/null'''), encoding="utf-8", newline="\n")
  result = _update(update_sandbox, extra_env={"MOCK_GPU_SETUP_ERROR": str(setup_error)})
  assert result.returncode == 0, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# new\n"
  calls = (sandbox[1].parent / environment["SYSTEMCTL_CALL_LOG"]).read_text().splitlines()
  assert calls[-1] == "gpu_setup_after_commit"
  assert ("GPU reader setup unavailable" in result.stderr) == bool(setup_error)


def test_remote_update_and_manual_rollback_preserve_configuration(update_sandbox):
  sandbox, environment, target, incoming = update_sandbox
  root = sandbox[1].parent
  (target / "__pycache__").mkdir()
  (target / "__pycache__" / "cluster_receiver.cpython-314.pyc").write_bytes(b"old cached bytecode")
  result = _update(update_sandbox)
  assert result.returncode == 0, result.stdout + result.stderr
  assert "Receiver apply complete" in result.stdout
  assert (target / "cluster_receiver.py").read_text() == "# new\n"
  assert (target / "model_render_support.py").read_bytes() == (incoming / "model_render_support.py").read_bytes()
  assert (target / "hud_render_support.py").read_bytes() == (incoming / "hud_render_support.py").read_bytes()
  assert (target / "color_support.py").read_bytes() == (incoming / "color_support.py").read_bytes()
  assert (target / "new_module.py").exists()
  assert not list((target / "__pycache__").glob("*.pyc"))
  assert (target / "local-settings.json").read_text() == '{"rotation":270}\n'
  assert (root / "installed.service").read_text() == "keep custom ExecStart, User and Group\n"
  assert (root / "account.conf").read_text() == "keep account drop-in\n"
  assert (root / environment["TEST_FAN_BOOT_FILE"]).read_text() == "fan minimum 60%\n"
  state = root / environment["TEST_UPDATE_STATE_DIR"]
  backup = state / (state / "latest").read_text().strip()
  assert (backup / "previous" / "cluster_receiver.py").read_text() == "# old\n"
  assert (state / "update.sh").exists()
  assert (state / "fan_setup.sh").exists()
  assert (state / "udp_buffer_setup.sh").exists()
  assert (state / "navdy_setup.sh").exists()
  assert (root / environment["TEST_UDP_MAX_FILE"]).read_text() == "1048576\n"
  assert (root / environment["TEST_UDP_CONF"]).exists()
  assert (root / environment["TEST_NAVDY_UNIT"]).read_bytes() == (incoming / "cluster-navdy.service").read_bytes()
  assert "Wants=cluster-navdy.service" in (root / environment["TEST_NAVDY_CONF"]).read_text()

  result = _update(update_sandbox, "rollback")
  assert result.returncode == 0, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  assert not (target / "model_render_support.py").exists()
  assert not (target / "hud_render_support.py").exists()
  assert not (target / "color_support.py").exists()
  assert not (target / "new_module.py").exists()
  assert not (target / "scripts" / "update.sh").exists()
  assert not (target / "scripts" / "fan_setup.sh").exists()
  assert not (target / "scripts" / "udp_buffer_setup.sh").exists()
  assert not (target / "scripts" / "navdy_setup.sh").exists()
  assert (root / environment["TEST_UDP_MAX_FILE"]).read_text() == "212992\n"
  assert not (root / environment["TEST_UDP_CONF"]).exists()
  assert not (root / environment["TEST_NAVDY_UNIT"]).exists()
  assert not (root / environment["TEST_NAVDY_CONF"]).exists()
  assert not (root / environment["TEST_FAN_BOOT_FILE"]).exists()
  assert (state / "update.sh").exists()
  # Recovery always has a standalone script outside the runtime directory.
  result = _run_script(sandbox, f"../../{environment['TEST_UPDATE_STATE_DIR']}/update.sh", "rollback", extra_env=environment, timeout=30)
  assert result.returncode == 0, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# new\n"
  assert (root / environment["TEST_FAN_BOOT_FILE"]).read_text() == "fan minimum 60%\n"
  assert (root / environment["TEST_UDP_MAX_FILE"]).read_text() == "1048576\n"
  assert (root / environment["TEST_UDP_CONF"]).exists()
  assert (root / environment["TEST_NAVDY_UNIT"]).exists()
  assert (root / environment["TEST_NAVDY_CONF"]).exists()
  calls = (root / "systemctl.log").read_text().splitlines()
  assert "daemon-reload" in calls
  assert not any(line.startswith(("enable", "disable", "set-default")) or "display-manager" in line for line in calls)
  assert all("_SYSTEMD_INVOCATION_ID=" in line for line in calls if line.startswith("journal "))


def test_failed_automatic_recovery_remembers_the_correct_backup(update_sandbox):
  sandbox, environment, target, _incoming = update_sandbox
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  result = _update(update_sandbox, extra_env={"MOCK_ALL_RUNTIME_ERROR": "1"})
  assert result.returncode == 75
  assert "Automatic recovery failed" in result.stderr
  assert (state / "recovery-needed").exists()
  assert not (state / "latest").exists()
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  result = _update(update_sandbox)
  assert result.returncode == 75
  assert "An earlier receiver update needs recovery" in result.stderr
  result = _update(update_sandbox, "recover")
  assert result.returncode == 0, result.stdout + result.stderr
  assert not (state / "recovery-needed").exists()
  assert (state / "latest").exists()
  assert (target / "cluster_receiver.py").read_text() == "# old\n"


def test_interrupted_update_can_restore_files_and_running_service(update_sandbox):
  sandbox, environment, target, _incoming = update_sandbox
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  result = _update(update_sandbox, extra_env={"MOCK_INTERRUPTED": "1"})
  assert result.returncode != 0
  assert (target / "cluster_receiver.py").read_text() == "# new\n"
  assert (state / "recovery-needed").exists()
  assert not (state / "latest").exists()
  result = _update(update_sandbox, "rollback", extra_env={"MOCK_ACTIVE_STATE": "inactive"})
  assert result.returncode == 0, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  assert not (target / "new_module.py").exists()
  assert not (state / "recovery-needed").exists()
  assert "start cluster-hdmi.service" in (sandbox[1].parent / "systemctl.log").read_text()


def test_interrupted_update_recovers_before_a_fresh_apply(update_sandbox):
  sandbox, environment, target, _incoming = update_sandbox
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  result = _update(update_sandbox, extra_env={"MOCK_INTERRUPTED": "1"})
  assert result.returncode != 0
  recovery_id = (state / "recovery-needed").read_text()
  result = _update(update_sandbox)
  assert result.returncode == 75
  assert (state / "recovery-needed").read_text() == recovery_id

  result = _update(update_sandbox, "recover", extra_env={"MOCK_ACTIVE_STATE": "inactive"})
  assert result.returncode == 0, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  assert not (state / "recovery-needed").exists()
  result = _update(update_sandbox)
  assert result.returncode == 0, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# new\n"


def test_recover_without_pending_update_preserves_the_successful_install(update_sandbox):
  sandbox, environment, target, _incoming = update_sandbox
  root = sandbox[1].parent
  state = root / environment["TEST_UPDATE_STATE_DIR"]
  result = _update(update_sandbox)
  assert result.returncode == 0, result.stdout + result.stderr
  latest = (state / "latest").read_bytes()
  version = (state / "version").read_bytes()
  published_version = (target / "receiver-version").read_bytes()
  calls = (root / "systemctl.log").read_text()
  backups = {path.name for path in state.iterdir() if path.is_dir()}

  result = _update(update_sandbox, "recover")
  assert result.returncode == 0, result.stdout + result.stderr
  assert "No interrupted receiver update needs recovery" in result.stdout
  assert (target / "cluster_receiver.py").read_text() == "# new\n"
  assert (state / "latest").read_bytes() == latest
  assert (state / "version").read_bytes() == version
  assert (target / "receiver-version").read_bytes() == published_version
  assert (root / "systemctl.log").read_text() == calls
  assert {path.name for path in state.iterdir() if path.is_dir()} == backups


def test_recovery_failure_keeps_original_recovery_target(update_sandbox):
  sandbox, environment, target, _incoming = update_sandbox
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  result = _update(update_sandbox, extra_env={"MOCK_ALL_RUNTIME_ERROR": "1"})
  assert result.returncode == 75
  recovery_id = (state / "recovery-needed").read_text()
  result = _update(update_sandbox, "recover", extra_env={"MOCK_ALL_RUNTIME_ERROR": "1"})
  assert result.returncode != 0
  assert (state / "recovery-needed").read_text() == recovery_id
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  assert not (state / "latest").exists()


def test_recover_respects_the_update_lock(update_sandbox):
  sandbox, environment, _target, _incoming = update_sandbox
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  result = _update(update_sandbox, extra_env={"MOCK_ALL_RUNTIME_ERROR": "1"})
  assert result.returncode == 75
  recovery_id = (state / "recovery-needed").read_text()
  calls = (sandbox[1].parent / "systemctl.log").read_text()
  result = _update(update_sandbox, "recover", extra_env={"MOCK_LOCK_ERROR": "1"})
  assert result.returncode != 0
  assert "Another receiver update is in progress" in result.stderr
  assert (state / "recovery-needed").read_text() == recovery_id
  assert (sandbox[1].parent / "systemctl.log").read_text() == calls


def test_recover_after_successful_automatic_restore_does_not_rollback_again(update_sandbox):
  sandbox, environment, target, _incoming = update_sandbox
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  result = _update(update_sandbox, extra_env={"MOCK_NEW_START_ERROR": "1"})
  assert result.returncode == 75
  assert not (state / "recovery-needed").exists()
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  calls = (sandbox[1].parent / "systemctl.log").read_text()
  result = _update(update_sandbox, "recover")
  assert result.returncode == 0, result.stdout + result.stderr
  assert (sandbox[1].parent / "systemctl.log").read_text() == calls
  result = _update(update_sandbox)
  assert result.returncode == 0, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# new\n"


@pytest.mark.parametrize("signal, expected_exit", [("HUP", 129), ("INT", 130), ("TERM", 143)])
def test_signal_interruption_keeps_exit_code_after_automatic_restore(update_sandbox, signal, expected_exit):
  _sandbox, _environment, target, _incoming = update_sandbox
  result = _update(update_sandbox, extra_env={"MOCK_UPDATE_SIGNAL": signal})
  assert result.returncode == expected_exit, result.stdout + result.stderr
  assert "Previous receiver files restored" in result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"


@pytest.mark.parametrize("failure", [
  "MOCK_NEW_START_ERROR", "MOCK_NEW_RUNTIME_ERROR", "MOCK_MISSING_READY", "MOCK_UNSTABLE_INVOCATION", "MOCK_COPY_ERROR", "MOCK_FAN_INSTALL_ERROR",
])
def test_failed_update_restores_previous_files_and_service(update_sandbox, failure):
  sandbox, environment, target, _incoming = update_sandbox
  result = _update(update_sandbox, extra_env={failure: "1"})
  assert result.returncode == 75
  assert "Previous receiver files restored" in result.stderr, result.stdout + result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  assert not (target / "new_module.py").exists()
  assert not (target / "scripts" / "update.sh").exists()
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  assert not (state / "latest").exists()
  assert not (state / "recovery-needed").exists()
  assert (state / "update.sh").exists()
  assert not (sandbox[1].parent / environment["TEST_FAN_BOOT_FILE"]).exists()
  if failure == "MOCK_FAN_INSTALL_ERROR":
    calls = (sandbox[1].parent / "systemctl.log").read_text().splitlines()
    assert calls.index("fan install") < calls.index("stop cluster-hdmi.service")
    assert calls.count("start cluster-hdmi.service") == 1


def test_failed_update_preserves_existing_fan_boot_settings(update_sandbox):
  sandbox, environment, _target, _incoming = update_sandbox
  boot = sandbox[1].parent / environment["TEST_FAN_BOOT_FILE"]
  boot.write_text("custom user overlays and boot settings\n", encoding="utf-8")
  result = _update(update_sandbox, extra_env={"MOCK_FAN_INSTALL_ERROR": "1"})
  assert result.returncode != 0
  assert "Previous receiver files restored" in result.stderr, result.stdout + result.stderr
  assert boot.read_text() == "custom user overlays and boot settings\n"


@pytest.mark.parametrize("failure", ["checksum", "path", "syntax", "MOCK_PREFLIGHT_ERROR", "MOCK_LOCK_ERROR"])
def test_invalid_update_does_not_stop_running_receiver(update_sandbox, failure):
  sandbox, _environment, target, incoming = update_sandbox
  extra_env = {}
  if failure == "checksum":
    (incoming / "cluster_receiver.py").write_text("# incomplete transfer\n", encoding="utf-8")
  elif failure == "path":
    with (incoming / "SHA256SUMS").open("a", encoding="utf-8") as file:
      file.write("0" * 64 + "  ../outside.py\n")
  elif failure == "syntax":
    (incoming / "scripts" / "common.sh").write_text("if\n", encoding="utf-8")
    _write_checksums(incoming)
  else:
    extra_env[failure] = "1"
  result = _update(update_sandbox, extra_env=extra_env)
  assert result.returncode != 0
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  log = sandbox[1].parent / "systemctl.log"
  assert not log.exists() or not any(line.startswith(("stop ", "start ")) for line in log.read_text().splitlines())


@pytest.mark.parametrize("helper", [
  "control_socket.py", "display_controls.py", "texture_presenter.py", "receiver_build.py", "receiver_resources.py",
  "requirements.txt", "receiver_dependencies.py",
  "h264_receiver.py", "h264_protocol.py", "h264_jitter.py", "rtp_arrival.py", "h264_scene.py", "scene_layers.py", "camera_frame.py", "path_worker.py",
  "tbt_icons.py", "atc_labels.py",
  "model_render_support.py", "hud_render_support.py", "color_support.py",
  "scripts/fan_setup.sh", "scripts/udp_buffer_setup.sh", "navdy_confirmation.py",
])
def test_incomplete_runtime_update_does_not_stop_running_receiver(update_sandbox, helper):
  sandbox, _environment, target, incoming = update_sandbox
  (incoming / helper).unlink()
  # A consistent manifest still cannot make an incomplete receiver installable.
  _write_checksums(incoming)
  result = _update(update_sandbox)
  assert result.returncode != 0
  assert "Payload is missing " + helper in result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  log = sandbox[1].parent / "systemctl.log"
  assert not log.exists() or not any(line.startswith(("stop ", "start ")) for line in log.read_text().splitlines())


def test_update_keeps_explicitly_stopped_service_stopped(update_sandbox):
  sandbox, _environment, target, _incoming = update_sandbox
  result = _update(update_sandbox, extra_env={"MOCK_ACTIVE_STATE": "inactive"})
  assert result.returncode == 0, result.stdout + result.stderr
  assert "leaving it stopped" in result.stdout
  assert (target / "cluster_receiver.py").read_text() == "# new\n"
  calls = (sandbox[1].parent / "systemctl.log").read_text().splitlines()
  assert not any(line.startswith("start ") for line in calls)


@pytest.mark.parametrize("previous_icon", ["1002.png", "day_2_tbt_guide2_color0.png"])
def test_update_and_rollback_restore_binary_assets_with_runtime(update_sandbox, previous_icon):
  _sandbox, _environment, target, incoming = update_sandbox
  old_font = target / "assets/fonts/Inter-Bold.ttf"
  old_font.parent.mkdir(parents=True)
  old_font.write_bytes(b"old font\x00\r\n")
  old_turn = target / "assets/nav_tbt/by_type" / previous_icon
  old_turn.parent.mkdir(parents=True)
  old_turn.write_bytes(b"old turn")
  old_names = ["assets/nav_tbt/direction_turn_left_day_current_white_64x62.png", "assets/nav_sdi/school_zone_day_252.png",
               "assets/nav_sdi/speed_bump_96.png"]
  for name in old_names:
    path = target / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(name.encode())
  unlisted = target / "assets/nav_sdi/school_zone_night_252.png"
  unlisted.write_bytes(b"unlisted")
  old_manifest = "\n".join(["assets/fonts/Inter-Bold.ttf", f"assets/nav_tbt/by_type/{previous_icon}", *old_names, ""])
  (target / "receiver_assets.txt").write_text(old_manifest)
  indicator_name = "assets/icons_mici/longitudinal/distance_4_green.png"
  indicator = incoming / indicator_name
  indicator.parent.mkdir(parents=True)
  indicator.write_bytes(b"new icon\x00\r\n")
  turn_name = "assets/nav_tbt/direction_turn_left.png"
  turn = incoming / turn_name
  turn.parent.mkdir(parents=True)
  turn.write_bytes(b"new turn")
  school_name = "assets/nav_sdi/school_zone.png"
  school = incoming / school_name
  school.parent.mkdir(parents=True)
  school.write_bytes(b"school zone")
  with (incoming / "receiver_assets.txt").open("a") as manifest:
    manifest.write(f"{indicator_name}\n{turn_name}\n{school_name}\n")
  _write_checksums(incoming)
  timeout = 180 if os.name == "nt" else 30
  result = _update(update_sandbox, timeout=timeout)
  assert result.returncode == 0, result.stdout + result.stderr
  new_font = target / "assets/fonts/NotoSansKR-Bold.ttf"
  assert new_font.read_bytes() == (incoming / "assets/fonts/NotoSansKR-Bold.ttf").read_bytes()
  assert (target / "receiver_assets.txt").read_text() == (incoming / "receiver_assets.txt").read_text()
  assert (target / "assets/icons/steer.png").exists()
  assert (target / indicator_name).read_bytes() == indicator.read_bytes()
  assert (target / turn_name).read_bytes() == turn.read_bytes()
  assert (target / school_name).read_bytes() == school.read_bytes()
  assert all(not (target / name).exists() for name in old_names)
  assert unlisted.read_bytes() == b"unlisted"
  assert not old_turn.parent.exists()
  result = _update(update_sandbox, "rollback", timeout=timeout)
  assert result.returncode == 0, result.stdout + result.stderr
  assert old_font.read_bytes() == b"old font\x00\r\n"
  assert (target / "receiver_assets.txt").read_text() == old_manifest
  assert old_turn.read_bytes() == b"old turn"
  assert all((target / name).read_bytes() == name.encode() for name in old_names)
  assert unlisted.read_bytes() == b"unlisted"
  assert not (target / school_name).exists()
  assert not (target / turn_name).exists()
  assert not new_font.exists()
  assert not (target / "assets/icons/steer.png").exists()
  assert not (target / indicator_name).exists()


def test_update_repairs_root_only_asset_ancestors_for_the_service_account(update_sandbox):
  sandbox, _environment, target, _incoming = update_sandbox
  directories = [target / "assets", target / "assets/fonts", target / "assets/icons"]
  for directory in directories:
    directory.mkdir(exist_ok=True)
    directory.chmod(0o700)
  result = _update(update_sandbox, extra_env={"MOCK_DIRECTORY_LOG": "directory-modes.log"}, timeout=180 if os.name == "nt" else 30)
  assert result.returncode == 0, result.stdout + result.stderr
  repaired = (sandbox[1].parent / "directory-modes.log").read_text().splitlines()
  # Check the actual installer boundary on Windows too, where chmod cannot
  # represent Linux directory traversal permissions.
  for directory in directories:
    assert directory.relative_to(sandbox[1].parent).as_posix() in repaired
    if os.name != "nt":
      assert directory.stat().st_mode & 0o777 == 0o755
  if os.name != "nt":
    assert (target / "assets/fonts/NotoSansKR-Bold.ttf").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("destination", [False, True])
def test_asset_directory_symlinks_are_rejected_before_service_stop(update_sandbox, destination):
  sandbox, _environment, target, incoming = update_sandbox
  outside = sandbox[1].parent / "outside fonts"
  if destination:
    outside.mkdir()
    (outside / "unchanged").write_text("keep")
    assets = target / "assets"
    assets.mkdir()
    fonts = assets / "fonts"
  else:
    fonts = incoming / "assets/fonts"
    fonts.rename(outside)
  try:
    fonts.symlink_to(outside, target_is_directory=True)
  except OSError:
    pytest.skip("Directory symlink creation is unavailable")
  result = _update(update_sandbox)
  assert result.returncode != 0
  assert "Unsafe" in result.stderr or "symlink" in result.stderr
  log = sandbox[1].parent / "systemctl.log"
  assert not log.exists() or "stop cluster-hdmi.service" not in log.read_text()
  if destination:
    assert (outside / "unchanged").read_text() == "keep"


def test_incompatible_system_python_preserves_running_receiver(update_sandbox):
  sandbox, environment, target, incoming = update_sandbox
  # Simulate an OS with the versioned executable installed alongside a different default.
  common = incoming / "scripts" / "common.sh"
  common.write_text(common.read_text(encoding="utf-8")
                    .replace(":-/usr/bin/python3.14}", ":-bin/preflight-python}")
                    .replace("/usr/bin/python3 -ef", "/bin/sh -ef"), encoding="utf-8", newline="\n")
  _write_checksums(incoming)
  result = _update(update_sandbox, extra_env={"CLUSTER_OS_PYTHON": ""})
  assert result.returncode != 0 and "Python 3.14.x" in result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  log = sandbox[1].parent / environment["SYSTEMCTL_CALL_LOG"]
  assert not log.exists() or "stop cluster-hdmi.service" not in log.read_text()


@pytest.mark.parametrize("drift", [0, 1])
def test_identical_receiver_checks_installed_versions_before_skipping(update_sandbox, drift):
  sandbox, environment, target, incoming = update_sandbox
  root = sandbox[1].parent
  state = root / environment["TEST_UPDATE_STATE_DIR"]
  state.mkdir(exist_ok=True)
  (state / "version").write_text("installed\n", encoding="ascii")
  (incoming / "scripts/prepare_h264.sh").write_text(
    'if [[ ${1:-} == --check ]]; then echo probe >> deps.log; exit "$DRIFT"; fi\necho repair >> deps.log\nexit 1\n',
    encoding="ascii", newline="\n",
  )
  _write_checksums(incoming)
  shutil.copytree(incoming, target, dirs_exist_ok=True)
  result = _update(update_sandbox, extra_env={"DRIFT": str(drift)})
  assert (root / "deps.log").read_text().splitlines() == (["probe", "repair"] if drift else ["probe"])
  assert ("CLUSTER_PI_UNCHANGED" in result.stdout) == (not drift)
  assert (result.returncode == 0) == (not drift)
  log = root / "systemctl.log"
  assert not log.exists() or "stop cluster-hdmi.service" not in log.read_text()


def test_missing_h264_dependencies_preserve_running_receiver_without_stop(update_sandbox):
  sandbox, _environment, target, incoming = update_sandbox
  (incoming / "scripts/prepare_h264.sh").write_text(
    '#!/bin/bash\nprintf "required_prepare\\n" >> "$SYSTEMCTL_CALL_LOG"\nexit 1\n', encoding="utf-8", newline="\n",
  )
  _write_checksums(incoming)
  result = _update(update_sandbox)
  assert result.returncode != 0
  assert "running receiver was preserved" in result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  calls = (sandbox[1].parent / "systemctl.log").read_text().splitlines()
  assert "required_prepare" in calls
  assert "stop cluster-hdmi.service" not in calls


def test_missing_navdy_dependencies_leave_previous_receiver_running_and_update_retryable(update_sandbox):
  sandbox, environment, target, _incoming = update_sandbox
  result = _update(update_sandbox, extra_env={"MOCK_NAVDY_DEPS_ERROR": "1"})
  assert result.returncode != 0
  assert "Bluetooth dependencies are unavailable; the running receiver was preserved" in result.stderr
  assert (target / "cluster_receiver.py").read_text() == "# old\n"
  root = sandbox[1].parent
  calls = (root / "systemctl.log").read_text().splitlines()
  assert "optional apt install -y --no-install-recommends bluez python3-dbus python3-gi rfkill" in calls
  assert "stop cluster-hdmi.service" not in calls
  assert not (root / environment["TEST_UPDATE_STATE_DIR"] / "version").exists()


def test_fan_boot_preparation_keeps_current_receiver_running(update_sandbox):
  sandbox, _environment, _target, _incoming = update_sandbox
  result = _update(update_sandbox)
  assert result.returncode == 0, result.stdout + result.stderr
  calls = (sandbox[1].parent / "systemctl.log").read_text().splitlines()
  assert calls.index("fan install") < calls.index("stop cluster-hdmi.service")
  assert calls.count("fan install") == 1


@pytest.mark.parametrize("failure", [None, "codec", "jitter"])
def test_dependency_check_probes_the_media_stack_before_updating(script_sandbox, failure):
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import receiver_dependencies as deps
  for module in deps.PACKAGE.modules.values():
    pytest.importorskip(module)
  scripts, bin_dir = script_sandbox
  for name in ("receiver_dependencies.py", "h264_jitter.py"):
    shutil.copyfile(SCRIPTS.parent / name, scripts.parent / name)
  versions = deps.versions()
  (scripts.parent / "requirements.txt").write_text("".join(f"{k}=={v}\n" for k, v in versions.items()), encoding="ascii")
  apt = bin_dir / "apt-get"
  apt.write_text("#!/bin/bash\necho called >> deps.log\nexit 1\n", encoding="utf-8", newline="\n")
  apt.chmod(0o755)
  if failure == "codec":
    # This installation imports normally but cannot negotiate H.264.
    (scripts.parent / "aiortc.py").write_text(
      f"__version__ = {versions['aiortc']!r}\n"
      + "from types import SimpleNamespace\nRTCRtpSender = SimpleNamespace(getCapabilities=lambda _: SimpleNamespace(codecs=[]))\n",
      encoding="ascii",
    )
  elif failure == "jitter":
    # Matching installed versions and a usable H.264 codec are not enough.
    with (scripts.parent / "h264_jitter.py").open("a", encoding="utf-8") as f:
      f.write("\ndef install_h264_jitter_recovery(receiver):\n  return None\n")
  result = _run_script(script_sandbox, "prepare_h264.sh", "--check", extra_env={"CLUSTER_OS_PYTHON": Path(sys.executable).as_posix()})
  assert (result.returncode == 0) == (failure is None), result.stderr
  assert not (bin_dir.parent / "deps.log").exists()
  if failure == "codec":
    assert "aiortc does not advertise H.264" in result.stderr
  elif failure == "jitter":
    assert "complete_idr unavailable" in result.stderr
  else:
    assert "recovery=complete_idr decode=ok" in result.stdout


def test_required_dependency_installer_fails_without_mutating_service(script_sandbox):
  _, bin_dir = script_sandbox
  for name, body in {
    "missing-deps-python": "exit 1",
    "apt-get": 'printf "%s\\n" "$*" >> deps.log; exit 1',
  }.items():
    path = bin_dir / name
    path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)
  result = _run_script(script_sandbox, "prepare_h264.sh", extra_env={"CLUSTER_OS_PYTHON": "missing-deps-python"})
  assert result.returncode != 0
  assert "Required H.264 dependencies are unavailable" in result.stderr
  calls = (bin_dir.parent / "deps.log").read_text()
  assert "python3-pip python3-pygame" in calls
  assert not (bin_dir.parent / "systemctl.log").exists()


def test_update_retires_old_modules_and_rollback_restores_the_previous_runtime(update_sandbox):
  _sandbox, _environment, target, _incoming = update_sandbox
  retired = ("cluster_protocol.py", "frame_stream.py", "tcp_diagnostics.py")
  for name in retired:
    (target / name).write_text(f"# previous {name}\n", encoding="utf-8")
  result = _update(update_sandbox)
  assert result.returncode == 0, result.stdout + result.stderr
  assert all(not (target / name).exists() for name in retired)
  assert (target / "control_socket.py").exists()
  result = _update(update_sandbox, "rollback")
  assert result.returncode == 0, result.stdout + result.stderr
  assert all((target / name).read_text() == f"# previous {name}\n" for name in retired)
  assert not (target / "control_socket.py").exists()


def test_repeated_update_skips_restart_and_preserves_version_and_backup(update_sandbox):
  sandbox, environment, target, incoming = update_sandbox
  first = _update(update_sandbox)
  assert first.returncode == 0, first.stdout + first.stderr
  state = sandbox[1].parent / environment["TEST_UPDATE_STATE_DIR"]
  version = (state / "version").read_text()
  timestamp, digest = version.split()
  assert len(timestamp) == 14 and timestamp.isdigit()
  assert digest == hashlib.sha256(b"".join(sorted((incoming / "SHA256SUMS").read_bytes().splitlines(keepends=True)))).hexdigest()
  assert (target / "receiver-version").read_text() == version
  backup = (state / "latest").read_text()
  calls = (sandbox[1].parent / "systemctl.log").read_text()
  before = (target / "cluster_receiver.py").stat().st_mtime_ns
  second = _update(update_sandbox)
  assert second.returncode == 0, second.stdout + second.stderr
  assert "CLUSTER_PI_UNCHANGED" in second.stdout
  assert (state / "version").read_text() == version
  assert (state / "latest").read_text() == backup
  assert (sandbox[1].parent / "systemctl.log").read_text() == calls
  assert (target / "cluster_receiver.py").stat().st_mtime_ns == before


def test_record_reboot_keeps_the_installed_package_digest_pending_on_retry(update_sandbox):
  sandbox, environment, target, incoming = update_sandbox
  root = sandbox[1].parent
  digest = hashlib.sha256(b"".join(sorted((incoming / "SHA256SUMS").read_bytes().splitlines(keepends=True)))).hexdigest()
  pending = root / environment["TEST_REBOOT_PENDING"]
  first = _update(update_sandbox, record_reboot=True, timeout=180 if os.name == "nt" else 30)
  assert first.returncode == 0, first.stdout + first.stderr
  assert pending.read_text().splitlines() == [digest]
  version = (target / "receiver-version").read_text()
  assert version.split()[1] == digest
  calls = (root / "systemctl.log").read_bytes()

  retry = _update(update_sandbox, record_reboot=True)
  assert retry.returncode == 0, retry.stdout + retry.stderr
  assert "CLUSTER_PI_UNCHANGED" in retry.stdout
  assert pending.read_text().splitlines() == [digest]
  assert (target / "receiver-version").read_text() == version
  assert (root / "systemctl.log").read_bytes() == calls


@pytest.mark.parametrize("installed_files_match", [True, False])
def test_record_reboot_repairs_legacy_public_version_only_for_matching_files(update_sandbox, installed_files_match):
  sandbox, environment, target, incoming = update_sandbox
  root = sandbox[1].parent
  state = root / environment["TEST_UPDATE_STATE_DIR"]
  state.mkdir()
  shutil.copytree(incoming, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns("SHA256SUMS"))
  (state / "version").write_text("20260101000000 legacy\n", encoding="ascii")
  if not installed_files_match:
    (target / "hdmi_display.py").write_bytes(b"# installed revision differs\n")
  result = _update(update_sandbox, extra_env={"MOCK_PREFLIGHT_ERROR": "1"}, record_reboot=True)
  public_version = target / "receiver-version"
  if installed_files_match:
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CLUSTER_PI_UNCHANGED" in result.stdout
    digest = hashlib.sha256(b"".join(sorted((incoming / "SHA256SUMS").read_bytes().splitlines(keepends=True)))).hexdigest()
    assert public_version.read_text().split()[1] == digest
    assert public_version.read_bytes() == (state / "version").read_bytes()
  else:
    assert result.returncode != 0
    assert not public_version.exists()
  assert not (root / environment["TEST_REBOOT_PENDING"]).exists()
  assert not (state / "latest").exists()
  calls = root / "systemctl.log"
  assert not calls.exists() or "stop cluster-hdmi.service" not in calls.read_text()


def test_unchanged_installed_file_is_not_rewritten_when_other_files_change(update_sandbox):
  _sandbox, _environment, target, incoming = update_sandbox
  same = target / "hdmi_display.py"
  same.write_bytes((incoming / "hdmi_display.py").read_bytes())
  os.utime(same, (1000000000, 1000000000))
  before = same.stat().st_mtime_ns
  result = _update(update_sandbox)
  assert result.returncode == 0, result.stdout + result.stderr
  assert same.stat().st_mtime_ns == before
  assert (target / "cluster_receiver.py").read_text() == "# new\n"

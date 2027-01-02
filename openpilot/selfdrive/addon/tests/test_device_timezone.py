import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[4]
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")
pytestmark = pytest.mark.skipif(not BASH, reason="Bash is needed to check the launcher timezone")


def _run(tmp_path, language="ko", *, zoneinfo=True, script='configure_device_timezone "params d"', **env):
  assert BASH is not None
  params = tmp_path / "params d"
  params.mkdir()
  if language is not None:
    (params / "LanguageSetting").write_bytes(language.encode())
  if zoneinfo:
    (tmp_path / "zones/Asia").mkdir(parents=True)
    (tmp_path / "zones/Asia/Seoul").touch()
  common = (ROOT / "scripts/common_utils.sh").read_text(encoding="utf-8")
  common = common.replace("/usr/share/zoneinfo/", "zones/").replace("/etc/localtime", "localtime")
  (tmp_path / "common.sh").write_text(common, encoding="utf-8", newline="\n")
  # No real mount, sudo, clock change, or network calls.
  mock = r'''
set -euo pipefail
source common.sh
findmnt() { printf '/ %s,nosuid\n' "${MODE:-ro}"; }
sudo() {
  echo "$*" >> calls
  case "$*" in
    "-n mount -o remount,rw /") [[ ${FAIL:-} != mount ]] ;;
    "-n timedatectl set-timezone "*)
      [[ ${FAIL:-} != write ]] || return 1
      if [[ ${FAIL:-} != verify ]]; then echo "$4" > current; fi ;;
    "-n mount -o remount,ro /") [[ ${FAIL:-} != restore ]] ;;
    *) return 1 ;;
  esac
}
timedatectl() { if [[ -f current ]]; then cat current; else echo "${START:-UTC}"; fi; }
timeout() { shift; "$@"; }
'''
  result = subprocess.run([BASH, "-c", mock + script + '\nbash -c \'echo "child=$TZ"\''], cwd=tmp_path, check=True,
                          capture_output=True, text=True, timeout=15, env={**os.environ, "TZ": "UTC", **env})
  calls = tmp_path / "calls"
  return result.stdout + result.stderr, calls.read_text().splitlines() if calls.exists() else []


@pytest.mark.parametrize("language", ["ko", "main_ko", "ko\r\n"])
def test_korean_boot_verifies_once_and_restores_read_only_root(tmp_path, language):
  output, calls = _run(tmp_path, language, script='configure_device_timezone "params d"\nconfigure_device_timezone "params d"')
  assert calls == ["-n mount -o remount,rw /", "-n timedatectl set-timezone Asia/Seoul", "-n mount -o remount,ro /"]
  assert "Device timezone verified: Asia/Seoul" in output and "child=Asia/Seoul" in output


@pytest.mark.parametrize("failure", ["write", "verify", "restore", "mount"])
def test_failed_system_change_keeps_process_time_without_false_success(tmp_path, failure):
  output, calls = _run(tmp_path, FAIL=failure)
  assert "child=Asia/Seoul" in output and "unverified" in output and "timezone verified" not in output
  assert calls[-1] == ("-n mount -o remount,rw /" if failure == "mount" else "-n mount -o remount,ro /")


@pytest.mark.parametrize("language", [None, "", "en", "fr"])
def test_no_new_locale_policy_for_other_devices(tmp_path, language):
  output, calls = _run(tmp_path, language)
  assert "child=UTC" in output and not calls


def test_writable_root_is_never_remounted(tmp_path):
  output, calls = _run(tmp_path, MODE="rw")
  assert "child=Asia/Seoul" in output and calls == ["-n timedatectl set-timezone Asia/Seoul"]


def test_launcher_and_separate_upload_share_the_same_timezone(tmp_path):
  launcher = (ROOT / "launch_chffrplus.sh").read_text(encoding="utf-8")
  assert launcher.index('configure_device_timezone "$PARAMS_ROOT/d"') < launcher.index("tmux capture-pane")
  ftp = (ROOT / "scripts/ftp_upload_utils.sh").read_text(encoding="utf-8")
  assert 'export_device_timezone "$PARAMS_DIR"' in ftp
  output, calls = _run(tmp_path, script='export_device_timezone "params d"')
  assert "child=Asia/Seoul" in output and not calls


def test_missing_zoneinfo_preserves_korean_midnight_and_utc_timestamps(tmp_path):
  script = '''
configure_device_timezone "params d"
date -d "@1798815600" +%y-%m-%d-%H:%M:%S
date -d "@1798815600" +%Y-%m-%d
date -u -d "@1798815600" +%FT%TZ
'''
  output, calls = _run(tmp_path, zoneinfo=False, script=script)
  assert "child=KST-9" in output and not calls
  assert "27-01-02-00:00:00" in output and "2027-01-02" in output and "2027-01-01T15:00:00Z" in output

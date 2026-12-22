#!/usr/bin/env bash

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null && pwd )"

source "$DIR/launch_env.sh"

function enable_ssh {
  local params_dir="$1"
  local setup_keys="${2:-/usr/comma/setup_keys}"

  mkdir -p "$params_dir" || return 1
  if [ ! -f "$params_dir/GithubSshKeys" ]; then
    cp "$setup_keys" "$params_dir/GithubSshKeys" || return 1
    printf openpilot > "$params_dir/GithubUsername" || return 1
  fi
  printf 1 > "$params_dir/SshEnabled" || return 1

  # AGNOS can remove the setup SSH parameters before starting this launcher.
  # Start the service explicitly so access does not depend on a watcher event.
  if ! sudo systemctl start ssh; then
    echo "Failed to start SSH; continuing startup" >&2
  fi
}

function wait_for_network {
  [ -f /AGNOS ] || return 0
  local limit="${1:-20}"
  (( limit > 0 )) || return 1

  # networkd stops NetworkManager. Bound the whole wait, including DNS for pip/uv.
  timeout "$limit" bash -c '
    until ip -4 route show default | grep -q "^default " && getent ahostsv4 pypi.org >/dev/null; do
      sleep 1
    done
  '
}

function install_addon_dependencies {
  local helper="$DIR/openpilot/selfdrive/addon/dependencies.py"
  local -a selection=(selected --params-root "$PARAMS_ROOT/d")
  if [ -f /AGNOS ]; then
    export ADDON_DEPS_ROOT="${ADDON_DEPS_ROOT:-/data/addon_deps}"
  fi
  if python3 "$helper" "${selection[@]}" --check; then
    return 0
  fi

  echo "Waiting for network before preparing addon dependencies..."
  start_boot_spinner
  if ! wait_for_network 20; then
    stop_boot_spinner
    echo "Network unavailable; skipping addon dependency install" >&2
    return 1
  fi

  echo "Preparing enabled addon dependency groups..."
  if ! python3 "$helper" "${selection[@]}"; then
    stop_boot_spinner
    echo "Failed to prepare enabled addon dependencies" >&2
    return 1
  fi
  stop_boot_spinner
}

function agnos_init {
  # TODO: move this to agnos
  sudo rm -f /data/etc/NetworkManager/system-connections/*.nmmeta
  rm -f /data/scons_cache/config.lock

  # set success flag for current boot slot
  sudo abctl --set_success

  # Check if AGNOS update is required
  if [ "$(< /VERSION)" != "$AGNOS_VERSION" ]; then
    AGNOS_PY="$DIR/openpilot/common/hardware/comma/agnos.py"
    MANIFEST="$DIR/openpilot/system/hardware/comma/agnos.json"
    if "$AGNOS_PY" --verify "$MANIFEST"; then
      sudo reboot
    fi
    while true; do
      "$DIR/openpilot/common/hardware/comma/updater" "$AGNOS_PY" "$MANIFEST"
    done
  fi
}

function launch {
  PARAMS_ROOT="/data/params"
  if [ -f /AGNOS ]; then
    enable_ssh "$PARAMS_ROOT/d" || echo "Failed to prepare SSH; continuing startup" >&2
  fi

  # Prepare the shared application log directory.
  if [ ! -d /data/log ]; then
    mkdir -p /data/log || return 1
  fi

  # Remove orphaned git lock if it exists on boot
  [ -f "$DIR/.git/index.lock" ] && rm -f "$DIR/.git/index.lock"

  # Check to see if there's a valid overlay-based update available. Conditions
  # are as follows:
  #
  # 1. The DIR init file has to exist, with a newer modtime than anything in
  #    the DIR Git repo. This checks for local development work or the user
  #    switching branches/forks, which should not be overwritten.
  # 2. The FINALIZED consistent file has to exist, indicating there's an update
  #    that completed successfully and synced to disk.

  if [ -f "${DIR}/.overlay_init" ]; then
    find "${DIR}/.git" -newer "${DIR}/.overlay_init" | grep -q '.' 2> /dev/null
    if [ $? -eq 0 ]; then
      echo "${DIR} has been modified, skipping overlay update installation"
    else
      if [ -f "${STAGING_ROOT}/finalized/.overlay_consistent" ]; then
        if [ ! -d /data/safe_staging/old_openpilot ]; then
          echo "Valid overlay update found, installing"
          LAUNCHER_LOCATION="${BASH_SOURCE[0]}"

          mv "$DIR" /data/safe_staging/old_openpilot
          mv "${STAGING_ROOT}/finalized" "$DIR"
          cd "$DIR"
          # releases before the openpilot/ move can't swap AGNOS on newer AGNOS, use ours
          [ ! -L system/hardware/tici/agnos.json ] && /data/safe_staging/old_openpilot/openpilot/common/hardware/comma/agnos.py --verify system/hardware/tici/agnos.json && sudo reboot

          echo "Restarting launch script ${LAUNCHER_LOCATION}"
          unset AGNOS_VERSION
          exec "${LAUNCHER_LOCATION}"
        else
          echo "openpilot backup found, not updating"
          # TODO: restore backup? This means the updater didn't start after swapping
        fi
      fi
    fi
  fi

  # handle pythonpath
  ln -sfn "$(pwd)" /data/pythonpath
  export PYTHONPATH="$PWD"

  # submodule package symlinks for PYTHONPATH imports on device.
  # on PC these come from editable installs via pyproject.toml / uv.
  ln -sfn msgq_repo/msgq msgq
  ln -sfn opendbc_repo/opendbc opendbc
  ln -sfn rednose_repo/rednose rednose
  ln -sfn teleoprtc_repo/teleoprtc teleoprtc
  ln -sfn tinygrad_repo/tinygrad tinygrad

  # hardware specific init
  if [ -f /AGNOS ]; then
    agnos_init
    # after agnos_init, the AGNOS updater needs NetworkManager. systemd-cat: errors go to the journal
    until setsid -w systemd-cat -t networkd python3 "$DIR/openpilot/system/networkd.py" < /dev/null; do sleep 1; done &
  fi

  # write tmux scrollback to a file
  tmux capture-pane -pq -S-1000 > /tmp/launch_log

  if [ ! -d "${PARAMS_ROOT}/crwusiz" ]; then
    mkdir -p ${PARAMS_ROOT}/crwusiz
  fi

  FINGERPRINTS="$DIR/opendbc/car/fingerprints.py"
  grep "HYUNDAI.HYUNDAI" "$FINGERPRINTS" | awk -F ': ' '{print $1}' | awk '{gsub(/^ +| +$/,"")}1' | sed 's/"//g' | sort > ${PARAMS_ROOT}/crwusiz/CarList_Hyundai
  grep "HYUNDAI.KIA" "$FINGERPRINTS" | awk -F ': ' '{print $1}' | awk '{gsub(/^ +| +$/,"")}1' | sed 's/"//g' | sort > ${PARAMS_ROOT}/crwusiz/CarList_Kia
  grep "HYUNDAI.GENESIS" "$FINGERPRINTS" | awk -F ': ' '{print $1}' | awk '{gsub(/^ +| +$/,"")}1' | sed 's/"//g' | sort > ${PARAMS_ROOT}/crwusiz/CarList_Genesis

  MANUFACTURER=$(cat ${PARAMS_ROOT}/d/SelectedManufacturer)
  if [ "${MANUFACTURER}" = "HYUNDAI" ]; then
    cp -f ${PARAMS_ROOT}/crwusiz/CarList_Hyundai ${PARAMS_ROOT}/crwusiz/CarList
  elif [ "${MANUFACTURER}" = "KIA" ]; then
    cp -f ${PARAMS_ROOT}/crwusiz/CarList_Kia ${PARAMS_ROOT}/crwusiz/CarList
  elif [ "${MANUFACTURER}" = "GENESIS" ]; then
    cp -f ${PARAMS_ROOT}/crwusiz/CarList_Genesis ${PARAMS_ROOT}/crwusiz/CarList
  else
    pushd ${PARAMS_ROOT}/crwusiz
    cat CarList_Hyundai CarList_Kia CarList_Genesis | sort -u > CarList
    popd
  fi

  # git remote branch list
  git branch -r | sed '1d' | sed -e 's/[/]//g' | sed -e 's/origin//g' | sort -r > ${PARAMS_ROOT}/crwusiz/GitBranchList

  # events language init
  LANG=$(cat ${PARAMS_ROOT}/d/LanguageSetting)
  GITSTAT=$(git status)

  # events.py 한글로 변경 및 파일이 교체된 상태인지 확인
  if [ "${LANG}" = "ko" ] && [[ ! "${GITSTAT}" == *"modified:   openpilot/selfdrive/selfdrived/events.py"* ]]; then
    cp -f $DIR/openpilot/selfdrive/selfdrived/events.py $DIR/scripts/add/events_en.py
    cp -f $DIR/scripts/add/events_ko.py $DIR/openpilot/selfdrive/selfdrived/events.py
  elif [ "${LANG}" = "en" ] && [[ "${GITSTAT}" == *"modified:   openpilot/selfdrive/selfdrived/events.py"* ]]; then
    cp -f $DIR/scripts/add/events_en.py $DIR/openpilot/selfdrive/selfdrived/events.py
  fi

  if [ "$(cat /data/params/d/AdbEnabled 2>/dev/null)" = "0" ]; then
    echo -n 1 > /data/params/d/AdbEnabled
  fi

  BOOT_SPINNER_PID=""

  start_boot_spinner() {
    python3 "$DIR/openpilot/system/manager/boot_spinner.py" &
    BOOT_SPINNER_PID=$!
  }

  stop_boot_spinner() {
    if [ -n "$BOOT_SPINNER_PID" ]; then
      kill "$BOOT_SPINNER_PID" 2>/dev/null || true
      wait "$BOOT_SPINNER_PID" 2>/dev/null || true
      BOOT_SPINNER_PID=""
    fi
  }

  trap stop_boot_spinner EXIT
  trap 'stop_boot_spinner; exit 1' INT TERM

  install_addon_dependencies || echo "Addon dependencies not ready; continuing startup" >&2

  # start manager
  cd "$DIR/openpilot/system/manager" || exit 1
  if [ -f "$DIR/prebuilt" ] && ! python3 ./check_params.py; then
    echo "Prebuilt parameter registry is out of date; rebuilding..."
    rm -f "$DIR/prebuilt" || exit 1
  fi
  if [ ! -f "$DIR/prebuilt" ]; then
    ./build.py || exit 1
  fi
  ./manager.py

  # if broken, keep on screen error
  while true; do sleep 1; done
}

launch

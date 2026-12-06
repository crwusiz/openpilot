#!/usr/bin/env bash
# Also saved with the staged updater to restore the system units after rollback.
set -euo pipefail
umask 077
UNIT_PATH=/etc/systemd/system/cluster-navdy.service
DROPIN_PATH=/etc/systemd/system/cluster-hdmi.service.d/navdy.conf
UNIT_NAME=cluster-navdy.service

fail() { printf '[CLUSTER_NAVDY] ERROR: %s\n' "$*" >&2; exit 1; }

dependencies_ready() {
  command -v bluetoothctl >/dev/null && command -v rfkill >/dev/null &&
    "${CLUSTER_OS_PYTHON:-/usr/bin/python3.14}" -c 'import dbus.service; from gi.repository import GLib' >/dev/null 2>&1
}

ensure_safe() {
  local path=$1 parent=${1%/*}
  [[ ! -L "$path" && ( ! -e "$path" || -f "$path" ) ]] || fail 'Unsafe unit file.'
  while [[ "$parent" == */* && -n "$parent" ]]; do
    [[ ! -L "$parent" && ( ! -e "$parent" || -d "$parent" ) ]] || fail 'Unsafe unit directory.'
    parent=${parent%/*}
  done
}

install_unit() {
  local source=$1 path=$2 temporary
  ensure_safe "$path"
  install -d -m 755 -- "${path%/*}"
  temporary=$(mktemp "${path%/*}/.cluster-navdy.XXXXXXXX")
  if ! install -m 644 -- "$source" "$temporary" || ! mv -f -- "$temporary" "$path"; then
    rm -f -- "$temporary"
    return 1
  fi
}

[[ $(id -u) == 0 ]] || fail 'Run with sudo or from a root shell.'
case ${1:-} in
  prepare)
    [[ $# == 1 ]] || fail 'prepare takes no arguments.'
    if ! dependencies_ready; then
      printf '[CLUSTER_NAVDY] Preparing Bluetooth dependencies.\n'
      timeout --kill-after=2s 90s apt-get update || true
      timeout --kill-after=2s 90s apt-get install -y --no-install-recommends bluez python3-dbus python3-gi rfkill || true
      dependencies_ready || fail 'Required Bluetooth dependencies are unavailable. Connect the Pi to the network and retry the receiver update.'
    fi
    ;;
  install)
    [[ $# == 2 && -f "$2/$UNIT_NAME" ]] || fail 'install requires an installed receiver directory.'
    install_unit "$2/$UNIT_NAME" "$UNIT_PATH"
    dropin=$(mktemp)
    trap 'rm -f -- "$dropin"' EXIT
    cat > "$dropin" <<'EOF'
[Unit]
Wants=cluster-navdy.service

[Service]
RuntimeDirectory=cluster-receiver
Environment=CLUSTER_NAVDY_PEER_FILE=/run/cluster-receiver/c4-address
EOF
    install_unit "$dropin" "$DROPIN_PATH"
    ;;
  snapshot)
    [[ $# == 2 && -n $2 && ! -e $2 && ! -L $2 ]] || fail 'snapshot requires an unused backup path.'
    ensure_safe "$UNIT_PATH"
    ensure_safe "$DROPIN_PATH"
    install -d -m 700 -- "$2"
    [[ ! -f "$UNIT_PATH" ]] || cp -p -- "$UNIT_PATH" "$2/unit"
    [[ ! -f "$DROPIN_PATH" ]] || cp -p -- "$DROPIN_PATH" "$2/dropin"
    printf 'complete\n' > "$2/state"
    ;;
  restore)
    [[ $# == 2 && -n $2 ]] || fail 'restore requires a backup path.'
    [[ -e $2 || -L $2 ]] || exit 0
    [[ ! -L $2 && -f "$2/state" && ! -L "$2/state" && $(< "$2/state") == complete ]] || fail 'Invalid unit backup.'
    ensure_safe "$UNIT_PATH"
    ensure_safe "$DROPIN_PATH"
    for name in unit dropin; do
      [[ ! -L "$2/$name" ]] || fail 'Unsafe unit backup.'
      path=$UNIT_PATH
      [[ $name == unit ]] || path=$DROPIN_PATH
      if [[ -f "$2/$name" ]]; then
        install_unit "$2/$name" "$path"
      else
        rm -f -- "$path"
      fi
    done
    ;;
  *) fail 'Usage: sudo bash scripts/navdy_setup.sh {prepare|install directory|snapshot directory|restore directory}';;
esac

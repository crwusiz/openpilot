#!/usr/bin/env bash

# ==============================================================================
# Common Colors
# ==============================================================================
readonly RED='\033[0;31m'
readonly GREEN='\033[0;32m'
readonly YELLOW='\033[1;33m'
readonly BLUE='\033[0;34m'
readonly BOLD='\033[1m'
readonly NC='\033[0m'

# ==============================================================================
# Common Functions
# ==============================================================================
log() {
  local level="$1"
  local msg="$2"
  local color=""
  local tag=""

  case "$level" in
    "INFO")    color="${BLUE}";   tag="   [INFO]";;
    "SUCCESS") color="${GREEN}";  tag="[SUCCESS]";;
    "WARNING") color="${YELLOW}"; tag="[WARNING]";;
    "ERROR")   color="${RED}";    tag="  [ERROR]";;
    *)         color="${NC}";     tag="[UNKNOWN]";;
  esac

  echo -e "${color}${tag}${NC} $(date '+%Y-%m-%d %H:%M:%S') - ${msg}"
}

# Apply the same local time to the launcher and to uploads started outside it.
# Leave other locales alone on startup. Git Pull supplies its existing default.
export_device_timezone() {
  local language="" zone="${2:-}"
  if [[ -r "$1/LanguageSetting" ]]; then
    language=$(<"$1/LanguageSetting")
  fi
  case "${language%$'\r'}" in
    ko|main_ko) zone=Asia/Seoul ;;
  esac
  [[ -n "$zone" ]] || return 1
  # Minimal images may omit the zoneinfo database. POSIX TZ reverses the sign.
  if [[ "$zone" == Asia/Seoul && ! -r "/usr/share/zoneinfo/$zone" ]]; then
    zone=KST-9
  fi
  export TZ="$zone"
}

device_timezone_matches() {
  [[ /etc/localtime -ef "/usr/share/zoneinfo/$TZ" ]] ||
    [[ $(timeout 2 timedatectl show -p Timezone --value 2>/dev/null) == "$TZ" ]]
}

write_device_timezone() (
  # AGNOS may mount / read-only. Restore only a mount we changed ourselves.
  local target options
  if read -r target options < <(findmnt -rn -o TARGET,VFS-OPTIONS -T /etc) &&
     [[ "$target" == / && ",$options," == *,ro,* ]]; then
    timeout 3 sudo -n mount -o remount,rw / || return 1
    trap 'timeout 3 sudo -n mount -o remount,ro / || { log ERROR "Failed to restore read-only root" >&2; exit 1; }' EXIT
  fi
  timeout 3 sudo -n timedatectl set-timezone "$TZ"
)

configure_device_timezone() {
  export_device_timezone "$@" || return 0
  if [[ "$TZ" == KST-9 ]]; then
    log WARNING "Missing Asia/Seoul zoneinfo. Using TZ=$TZ for openpilot and uploads." >&2
  elif device_timezone_matches || { write_device_timezone && device_timezone_matches; }; then
    log INFO "Device timezone verified: $TZ"
  else
    log WARNING "Device timezone unverified. Using TZ=$TZ for openpilot and uploads." >&2
  fi
}

check_network() {
  log "INFO" "Checking network connectivity for git operations..."
  local target_url="https://github.com"

  if curl -I -s -m 3 "$target_url" > /dev/null 2>&1; then
    log "SUCCESS" "Network connectivity confirmed ($target_url)"
    return 0
  else
    log "ERROR" "Network check failed. Cannot reach $target_url. Please check your connection."
    return 1
  fi
}

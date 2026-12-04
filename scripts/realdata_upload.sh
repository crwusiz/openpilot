#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
source "${SCRIPT_DIR}/ftp_upload_utils.sh"

process_segment() {
  local log_folder="$1"
  local current_idx="$2"
  local total_count="$3"

  local folder_name
  folder_name=$(basename "$log_folder")

  log "INFO" "Processing segment ${current_idx}/${total_count}: ${folder_name}"

  if (( logs_only )); then
    local -a locks=() rlogs=() qlogs=()
    local file
    shopt -s nullglob
    locks=("$log_folder"/*.lock)
    shopt -u nullglob
    for file in "$log_folder"/rlog.{zst,bz2}; do
      if [[ -f "$file" && -s "$file" && ! -L "$file" ]]; then rlogs+=("$file"); fi
    done
    for file in "$log_folder"/qlog.{zst,bz2}; do
      if [[ -f "$file" && -s "$file" && ! -L "$file" ]]; then qlogs+=("$file"); fi
    done
    if [[ -L "$log_folder" || ! -d "$log_folder" ]] ||
        (( ${#locks[@]} || ${#rlogs[@]} + ${#qlogs[@]} == 0 )); then
      log "WARNING" "Skipped active, incomplete or removed segment: ${folder_name}"
      skipped=$((skipped + 1))
      return 0
    fi

    if (( ${#rlogs[@]} == 0 || ${#qlogs[@]} == 0 )); then
      log "WARNING" "Only one log type is available: ${folder_name}"
      failed=$((failed + 1))
    fi
    local remote_dir="$remote_route/$folder_name"
    local fname
    for file in "${rlogs[@]}" "${qlogs[@]}"; do
      fname=${file##*/}
      if ftp_upload_file "$file" "${remote_dir}/${fname}" --max-time 180 --retry-max-time 180; then
        log "INFO" "Uploaded: ${fname}"
        uploaded=$((uploaded + 1))
      else
        log "WARNING" "Failed to upload: ${fname}"
        failed=$((failed + 1))
      fi
    done
    return 0
  fi

  if [ ! -d "$log_folder" ]; then
    log "WARNING" "Directory not found: $log_folder. Skipping..."
    return 1
  fi

  local today car_name dongle_id
  today=$(date +%Y-%m-%d)
  car_name=$(get_param "CarName")
  dongle_id=$(get_param "DongleId")

  local remote_base_dir="/${FTP_DEFAULT_DIR}/${today}_${car_name}_${dongle_id}/${folder_name}"

  # 1. Upload qcamera.ts
  if [ -f "${log_folder}/qcamera.ts" ]; then
    if ftp_upload_file "${log_folder}/qcamera.ts" "${remote_base_dir}/qcamera.ts"; then
      log "INFO" "Uploaded: qcamera.ts"
    else
      log "WARNING" "Failed to upload: qcamera.ts"
    fi
  fi

  # 2. Upload rlog files
  shopt -s nullglob
  for rlog in "${log_folder}"/rlog.*; do
    local fname
    fname=$(basename "$rlog")
    if ftp_upload_file "$rlog" "${remote_base_dir}/${fname}"; then
      log "INFO" "Uploaded: ${fname}"
    else
      log "WARNING" "Failed to upload: ${fname}"
    fi
  done

  # 3. Upload qlog files
  for qlog in "${log_folder}"/qlog.*; do
    local fname
    fname=$(basename "$qlog")
    if ftp_upload_file "$qlog" "${remote_base_dir}/${fname}"; then
      log "INFO" "Uploaded: ${fname}"
    else
      log "WARNING" "Failed to upload: ${fname}"
    fi
  done
  shopt -u nullglob

  log "SUCCESS" "Completed segment ${folder_name}"
}

main() {
  local logs_only=0
  if [[ ${1:-} == --logs-only ]]; then
    logs_only=1
    shift
  fi
  if [ $# -eq 0 ]; then
    echo -e "${YELLOW}Usage: $0 [--logs-only] <LOG_FOLDER1> [LOG_FOLDER2] ...${NC}"
    exit 1
  fi

  if ! check_network; then
    exit 1
  fi

  local total_segments=$#
  local current_segment=0
  local uploaded=0 failed=0 skipped=0 remote_route=""
  if (( logs_only )); then
    remote_route="/${FTP_DEFAULT_DIR}/$(date +%Y-%m-%d)_$(get_param "CarName")_$(get_param "DongleId")"
  fi

  log "INFO" "Starting route upload with ${total_segments} segments"

  for log_folder in "$@"; do
    current_segment=$((current_segment + 1))
    process_segment "$log_folder" "$current_segment" "$total_segments"
  done

  if (( logs_only )); then
    printf 'ROUTE_LOG_UPLOAD_RESULT uploaded=%s failed=%s skipped=%s\n' "$uploaded" "$failed" "$skipped"
    if (( uploaded == 0 )); then return 1; fi
    if (( failed > 0 || skipped > 0 )); then return 2; fi
  fi
  log "SUCCESS" "Route upload complete (${total_segments} segments processed)"
  exit 0
}

main "$@"

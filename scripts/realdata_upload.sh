#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
source "${SCRIPT_DIR}/ftp_upload_utils.sh"

record_issue() {
  if [[ $issue == none ]]; then
    issue="$1"
    segment="${2##*--}"
    [[ $segment =~ ^[0-9]+$ ]] || segment=unknown
    curl_status=${3:-0}
  fi
}

upload_result() {
  printf 'ROUTE_LOG_UPLOAD_RESULT uploaded=%s failed=%s skipped=%s issue=%s segment=%s curl=%s\n' \
    "$uploaded" "$failed" "$skipped" "$issue" "$segment" "$curl_status"
}

upload_segment_file() {
  local path="$1" folder="${1%/*}" name="${1##*/}"
  local status=0 target="$remote_route/${folder##*/}/$name" remaining deadline=$((SECONDS + 180))
  ftp_upload_file "$path" "$target" --connect-timeout 10 --max-time 180 --retry-max-time 180 || status=$?
  # Restart a closed file once on interrupted data streams or a short network outage.
  if [[ $status =~ ^(6|7|18|55|56)$ ]] && (( deadline - SECONDS > 5 )); then
    log "INFO" "Retrying ${folder##*/}/$name (curl $status)"
    sleep 2
    remaining=$((deadline - SECONDS))
    if (( remaining > 0 )) && [[ -s $path && ! -L $path && ! -L $folder ]] && ! compgen -G "$folder/*.lock" >/dev/null; then
      status=0
      ftp_upload_file "$path" "$target" --connect-timeout 10 --max-time "$remaining" --retry 0 || status=$?
    fi
  fi
  if (( status == 0 )); then
    log "INFO" "Uploaded: ${folder##*/}/$name"
    uploaded=$((uploaded + 1))
  else
    log "WARNING" "Failed to upload: ${folder##*/}/$name (curl $status)"
    record_issue transfer "$folder" "$status"
    failed=$((failed + 1))
    if [[ $status =~ ^(6|7|67)$ ]]; then
      # An unreachable server or refused login affects the whole batch.
      upload_result
      if (( uploaded > 0 )); then exit 2; fi
      exit 1
    fi
  fi
}

process_segment() {
  local log_folder="${1%/}"
  local current_idx="$2"
  local total_count="$3"

  local folder_name
  folder_name=$(basename "$log_folder")

  log "INFO" "Processing segment ${current_idx}/${total_count}: ${folder_name}"

  local -a locks=() rlogs=() qlogs=() cameras=()
  local file
  local failed_before=$failed
  shopt -s nullglob
  locks=("$log_folder"/*.lock)
  if (( wait_closed && ${#locks[@]} )); then
    # loggerd closes both writers before removing rlog.lock. Never read live files.
    if (( close_deadline == 0 )); then close_deadline=$((SECONDS + 90)); fi
    log "INFO" "Waiting for loggerd to finish: ${folder_name}"
    while (( ${#locks[@]} && SECONDS < close_deadline )); do
      sleep 1
      locks=("$log_folder"/*.lock)
    done
  fi
  shopt -u nullglob
  for file in "$log_folder"/rlog.{zst,bz2}; do
    if [[ -f "$file" && -s "$file" && ! -L "$file" ]]; then rlogs+=("$file"); fi
  done
  for file in "$log_folder"/qlog.{zst,bz2}; do
    if [[ -f "$file" && -s "$file" && ! -L "$file" ]]; then qlogs+=("$file"); fi
  done
  if (( !logs_only )) && [[ -f "$log_folder/qcamera.ts" && -s "$log_folder/qcamera.ts" && ! -L "$log_folder/qcamera.ts" ]]; then
    cameras+=("$log_folder/qcamera.ts")
  fi

  if [[ -L "$log_folder" || ! -d "$log_folder" ]] ||
      (( ${#locks[@]} || ${#rlogs[@]} + ${#qlogs[@]} + ${#cameras[@]} == 0 )); then
    log "WARNING" "Skipped active, incomplete or removed segment: ${folder_name}"
    if (( ${#locks[@]} )); then record_issue recording "$folder_name"; else record_issue missing "$folder_name"; fi
    skipped=$((skipped + 1))
    return 0
  fi
  if (( ${#rlogs[@]} == 0 || ${#qlogs[@]} == 0 )); then
    log "WARNING" "Incomplete rlog/qlog pair: ${folder_name}"
    if (( ${#rlogs[@]} == 0 )); then record_issue missing_rlog "$folder_name"; else record_issue missing_qlog "$folder_name"; fi
    failed=$((failed + 1))
  fi
  if (( logs_only )); then
    # Cover the full timeline with small qlogs first. An interrupted large
    # transfer should not also hide every event at the end of the drive.
    deferred_rlogs+=("${rlogs[@]}")
    rlogs=()
  fi
  for file in "${cameras[@]}" "${rlogs[@]}" "${qlogs[@]}"; do
    upload_segment_file "$file"
  done
  if (( !logs_only && failed == failed_before )); then
    log "SUCCESS" "Completed segment ${folder_name}"
  fi
}

main() {
  local logs_only=0 wait_closed=0 close_deadline=0
  if [[ ${1:-} == --logs-only ]]; then
    logs_only=1
    shift
  fi
  if [[ ${1:-} == --wait-closed ]]; then
    wait_closed=1
    shift
  fi
  if [ $# -eq 0 ]; then
    echo -e "${YELLOW}Usage: $0 [--logs-only] [--wait-closed] <LOG_FOLDER1> [LOG_FOLDER2] ...${NC}"
    exit 1
  fi

  # Use the actual FTP result. GitHub connectivity is unrelated to route uploads.
  local issue=none segment=unknown curl_status=0
  local total_segments=$#
  local current_segment=0
  local uploaded=0 failed=0 skipped=0 remote_route=""
  local -a deferred_rlogs=() locks=()
  remote_route="/${FTP_DEFAULT_DIR}/$(date +%Y-%m-%d)_$(get_param "CarName")_$(get_param "DongleId")"

  log "INFO" "Starting route upload with ${total_segments} segments"

  for log_folder in "$@"; do
    current_segment=$((current_segment + 1))
    process_segment "$log_folder" "$current_segment" "$total_segments"
  done

  # The parked uploader supplies segments in time order. Prioritize recent
  # raw evidence, and recheck files after the qlog pass and any close wait.
  local i file folder
  shopt -s nullglob
  for (( i=${#deferred_rlogs[@]}-1; i>=0; i-- )); do
    file=${deferred_rlogs[i]}
    folder=${file%/*}
    locks=("$folder"/*.lock)
    if [[ -L $folder || ! -d $folder || -L $file || ! -f $file || ! -s $file ]] || (( ${#locks[@]} )); then
      log "WARNING" "Skipped changed or active recording: ${folder##*/}/${file##*/}"
      record_issue changed "$folder"
      skipped=$((skipped + 1))
      continue
    fi
    upload_segment_file "$file"
  done
  shopt -u nullglob

  upload_result
  if (( uploaded == 0 )); then return 1; fi
  if (( failed > 0 || skipped > 0 )); then return 2; fi
  log "SUCCESS" "Route upload complete (${total_segments} segments processed)"
  exit 0
}

main "$@"

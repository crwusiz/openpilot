#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
source "${SCRIPT_DIR}/ftp_upload_utils.sh"

readonly LOG_BASE_DIR="/data/log"
readonly PI_OUTBOX_MAX_KIB=65536
readonly PI_OUTBOX_MAX_JOBS=16
readonly -a C4_CRASH_LOGS=(cluster_crash.log cluster_crash.log.1)
readonly -a C4_RAW_LOGS=("${C4_CRASH_LOGS[@]}" navi_tbt_debug.log)
readonly -a C4_BUNDLE_LOGS=("${C4_RAW_LOGS[@]}" driving_debug.log cluster_debug.log)

resolve_log_path() {
  if [[ "$1" == /* ]]; then printf '%s\n' "$1"
  else printf '%s/%s\n' "$LOG_BASE_DIR" "$(basename "$1")"; fi
}

upload_prefix() {
  printf '%s_%s_%s' "$(date +%y-%m-%d-%H:%M)" "$(get_param "CarName")" "$(get_param "DongleId")"
}

pi_log_upload_enabled() {
  [[ $(get_param "ClusterEnable") == 1 && $(get_param "ClusterDisplayTransport") == network ]]
}

crash_log_has_diagnostics() {
  local filename="$1" timestamp normal_records shutdown_stages status=0
  [[ -f $filename ]] || return 1
  timestamp='\[[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\]'
  # Ignore only complete, known benign records. Do not require an exception
  # marker: native stacks can be binary, truncated, or start in a rotated file.
  normal_records="^([[:blank:]]*|$timestamp \\[CLUSTER_PROCESS_START\\] pid=[0-9]+ native_bootstrap=[01]"
  normal_records+="|$timestamp \\[CLUSTER_PROCESS_EXIT\\] pid=[0-9]+ (exit_code=0 reason=normal_exit manager_stop=[01]"
  normal_records+="|exit_code=-2 reason=SIGINT manager_stop=1|exit_code=-15 reason=SIGTERM manager_stop=1)"
  normal_records+=" logs=/data/log/cluster_debug\\.log,/data/log/cluster_crash\\.log"
  shutdown_stages='launcher_finalize_(begin|end)|network_close_(begin|end)|native_stream_stop_(begin|end)|models_close_(begin|end)'
  normal_records+="|$timestamp \\[CLUSTER_SHUTDOWN_STAGE\\] pid=[0-9]+ mono=[0-9]+\\.[0-9]{6} stage=($shutdown_stages))"$'\r?'"$"
  LC_ALL=C grep -aEvq -- "$normal_records" "$filename" || status=$?
  if (( status == 1 )); then return 1; fi
  # Inspection errors must not silently discard a potentially useful crash.
  return 0
}

has_crash_logs() {
  local directory filename
  directory=$(dirname "$1")
  for filename in "${C4_CRASH_LOGS[@]}"; do
    if crash_log_has_diagnostics "$directory/$filename"; then return 0; fi
  done
  return 1
}

c4_raw_log_available() {
  [[ -f $1 ]] || return 1
  [[ ${1##*/} != navi_tbt_debug.log || ( -s $1 && ! -L $1 ) ]]
}

snapshot_c4_companions() {
  local log_path="$1" directory="$2" primary="$3" source filename temporary
  shift 3
  for filename in "$@"; do
    source="$(dirname "$log_path")/$filename"
    if ! c4_raw_log_available "$source"; then
      if [[ $filename == cluster_debug.log ]]; then
        printf '%s\n' 'CLUSTER_LOG_WARNING: cluster_debug.log를 찾지 못했습니다. 다른 로그 전송은 계속합니다.'
      fi
      continue
    fi
    # Publish only complete copies. A cancelled copy must never look like an
    # uploadable raw traceback on the next invocation.
    temporary="$directory/.$filename.snapshot"
    if cp -- "$source" "$temporary" && chmod 400 "$temporary"; then
      # Inspect the stable copy, never edit or truncate the live descriptor.
      if [[ -s $temporary || $filename == cluster_debug.log ]] && { [[ $filename != cluster_crash.log* ]] || crash_log_has_diagnostics "$temporary"; }; then
        if mv -- "$temporary" "$directory/$filename"; then continue; fi
      else
        rm -f -- "$temporary"
        continue
      fi
    fi
    rm -f -- "$temporary"
    printf 'CLUSTER_LOG_WARNING: %s 원본을 보관하지 못했습니다. 다른 로그 전송은 계속합니다.\n' "$filename"
  done
  if [[ $primary == cluster_debug.log ]]; then snapshot_driving_log "$(dirname "$log_path")" "$directory"; fi
}

snapshot_driving_log() {
  local log_dir="$1" directory="$2" exporter temporary
  exporter="${SCRIPT_DIR}/../openpilot/selfdrive/addon/dashboard/dashboard_driving_log.py"
  temporary="$directory/.driving_debug.log.snapshot"
  if "${CLUSTER_PYTHON:-python3}" "$exporter" "$log_dir" > "$temporary" &&
     [[ -s $temporary ]] && chmod 400 "$temporary" && mv -- "$temporary" "$directory/driving_debug.log"; then
    return 0
  fi
  rm -f -- "$temporary" || true
  printf '%s\n' 'CLUSTER_LOG_WARNING: Driving 로그를 수집하지 못했습니다. 다른 로그 전송은 계속합니다.'
}

upload_live_log() (
  umask 077
  local log_path directory snapshot
  log_path=$(resolve_log_path "$1")
  if [[ ! -f $log_path ]]; then
    log "ERROR" "Log file not found: $log_path"
    return 1
  fi
  directory=$(mktemp -d "${TMPDIR:-/tmp}/log-upload.XXXXXXXX") || {
    log "ERROR" "Could not create a temporary log snapshot."
    return 1
  }
  snapshot="$directory/$(basename "$log_path")"
  trap 'rm -f -- "$snapshot"; rmdir -- "$directory"' EXIT
  # curl sizes its input before transfer. Keep ongoing writes and rotation out
  # of the FTP request and its retries (otherwise curl can fail with error 18).
  if ! cp -- "$log_path" "$snapshot" || ! chmod 400 "$snapshot"; then
    log "ERROR" "Could not snapshot log file: $log_path"
    return 1
  fi
  upload_file "$snapshot" "${@:2}"
)

upload_file() {
  local local_file_path="$1"
  local_file_path=$(resolve_log_path "$local_file_path")
  local file_name
  file_name=$(basename "$local_file_path")

  if [ ! -f "$local_file_path" ]; then
    log "ERROR" "Log file not found: $local_file_path"
    return 1
  fi

  log "INFO" "Log file found: $local_file_path"

  local prefix=${2:-}
  if [[ -z "$prefix" ]]; then prefix=$(upload_prefix); fi
  local target_filename="${prefix}_${file_name}"
  local remote_path="/${FTP_DEFAULT_DIR}/${target_filename}"

  log "INFO" "Starting upload to ${FTP_HOST}..."
  log "INFO" "Target: $target_filename"

  local -a limits=(--max-time 30 --retry-max-time 60)
  if [[ ${3:-} == pi ]]; then
    # A single bounded attempt; a later user upload retries the saved original.
    limits=(--connect-timeout 8 --max-time 20 --retry 0)
  elif [[ ${3:-} == retry ]]; then
    limits=(--connect-timeout 5 --max-time "${4:-10}" --retry 0)
  fi
  local status=0 deadline=$((SECONDS + 60)) remaining
  ftp_upload_file "$local_file_path" "$remote_path" "${limits[@]}" || status=$?
  # A broken FTP data connection can leave a truncated primary under the final name.
  # Retry the immutable snapshot from byte zero, once, within the original retry budget.
  if [[ ${3:-} == primary && $status =~ ^(18|55|56)$ ]] && (( deadline - SECONDS > 5 )); then
    log "INFO" "Transfer interrupted (curl $status), retrying the same snapshot."
    sleep 2
    remaining=$((deadline - SECONDS))
    (( remaining <= 30 )) || remaining=30
    if (( remaining > 0 )); then
      status=0
      ftp_upload_file "$local_file_path" "$remote_path" --connect-timeout 5 --max-time "$remaining" --retry 0 || status=$?
    fi
  fi
  if (( status == 0 )); then
    log "SUCCESS" "Upload completed successfully."
    return 0
  else
    log "ERROR" "Upload failed (curl $status)."
    return 1
  fi
}

trace_upload() {
  # Keep only summaries, never remote stderr, SSH arguments or credentials.
  printf '%s job=%s phase=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(basename "$2")" "$3" >> "$1/history.log"
  if [[ $(wc -c < "$1/history.log") -gt 65536 ]]; then
    tail -n 200 "$1/history.log" > "$1/history.log.tmp.$$" && mv -- "$1/history.log.tmp.$$" "$1/history.log"
  fi
  printf 'CLUSTER_LOG_UPLOAD: job=%s phase=%s\n' "$(basename "$2")" "$3"
}

remove_job() {
  local outbox="$1" job="$2" temporary filename
  local -a companion_paths=()
  # Only remove known files in a directory created under this upload outbox.
  [[ $job == "$outbox"/pending.* && -d $job && ! -L $job ]] || return 1
  # SIGKILL can leave the collector's atomic-write temporary behind. Remove
  # only its known file pattern, so rmdir does not strand a completed job.
  for temporary in "$job"/.cluster_pi_debug.log.*; do
    [[ -f $temporary || -L $temporary ]] || continue
    rm -f -- "$temporary" || return 1
  done
  for filename in "${C4_BUNDLE_LOGS[@]}"; do
    companion_paths+=("$job/$filename" "$job/.$filename.snapshot" "$job/$filename.uploaded")
  done
  rm -f -- "${companion_paths[@]}" "$job/prefix" "$job/driving_primary" "$job/cluster_pi_debug.log" \
    "$job/c4_uploaded" "$job/pi_uploaded" "$job/collection_done" "$job/collection_status" "$job/lock"
  rmdir -- "$job"
}

job_complete() {
  local directory="$1" primary="$2" filename
  [[ -f $directory/c4_uploaded ]] || return 1
  for filename in "${C4_BUNDLE_LOGS[@]}"; do
    [[ $filename != "$primary" ]] || continue
    if [[ -f $directory/$filename && ! -f $directory/$filename.uploaded ]]; then return 1; fi
  done
  [[ ! -f $directory/cluster_pi_debug.log || -f $directory/pi_uploaded ]]
}

upload_c4_companions() {
  local directory="$1" prefix="$2" outbox="$3" primary="$4" mode="${5:-pi}" deadline="${6:-0}"
  local filename remaining phase status=0
  for filename in "${C4_BUNDLE_LOGS[@]}"; do
    [[ $filename != "$primary" ]] || continue
    [[ -f $directory/$filename && ! -f $directory/$filename.uploaded ]] || continue
    if [[ $filename == cluster_crash.log* ]] && ! crash_log_has_diagnostics "$directory/$filename"; then
      touch "$directory/$filename.uploaded"
      continue
    fi
    remaining=10
    if [[ $mode == retry ]]; then
      remaining=$((deadline - SECONDS))
      if (( remaining <= 0 )); then status=1; break; fi
      (( remaining <= 10 )) || remaining=10
    fi
    phase=${filename//./_}
    if upload_file "$directory/$filename" "$prefix" "$mode" "$remaining"; then
      touch "$directory/$filename.uploaded"
      [[ -z $outbox ]] || trace_upload "$outbox" "$directory" "${mode}_${phase}_uploaded"
    else
      status=1
      [[ -z $outbox ]] || trace_upload "$outbox" "$directory" "${mode}_${phase}_failed_saved"
      if [[ -n $outbox ]]; then
        printf 'CLUSTER_LOG_WARNING: %s 전송에 실패했습니다. 보관된 원본은 다음 Cluster 업로드에서 다시 전송합니다.\n' "$filename"
      else
        printf 'CLUSTER_LOG_WARNING: %s 전송에 실패했습니다.\n' "$filename"
      fi
    fi
  done
  return "$status"
}

upload_cluster_fallback() (
  local warning="$1" cluster_log="$2" prefix="$3" primary_path="$4" primary="${4##*/}" directory filename source
  shift 4
  directory=$(mktemp -d "${TMPDIR:-/tmp}/cluster-log-upload.XXXXXXXX") || directory=""
  prefix="$(date +%y-%m-%d-%H:%M:%S)-${directory##*.}-${BASHPID}_${prefix#*_}"
  if [[ -n $directory ]]; then
    trap '
      for filename in "${C4_BUNDLE_LOGS[@]}"; do
        rm -f -- "$directory/$filename" "$directory/.$filename.snapshot" "$directory/$filename.uploaded"
      done
      rmdir -- "$directory"
    ' EXIT
    snapshot_c4_companions "$cluster_log" "$directory" "$primary" "$@"
  fi
  upload_live_log "$primary_path" "$prefix" || return 1
  if [[ -n $directory ]]; then
    if ! upload_c4_companions "$directory" "$prefix" "" "$primary"; then
      printf '%s\n' 'CLUSTER_LOG_WARNING: 보관 공간을 사용할 수 없어 전송에 실패한 추가 로그의 자동 재전송 사본은 남기지 못했습니다.'
    fi
  else
    for filename in "$@"; do
      source="$(dirname "$cluster_log")/$filename"
      c4_raw_log_available "$source" || continue
      if [[ $filename == cluster_crash.log* ]] && ! crash_log_has_diagnostics "$source"; then continue; fi
      upload_live_log "$source" "$prefix" pi || \
        printf 'CLUSTER_LOG_WARNING: %s 전송 및 임시 사본 보관에 실패했습니다.\n' "$filename"
    done
    if [[ $primary == cluster_debug.log ]]; then
      printf '%s\n' 'CLUSTER_LOG_WARNING: 임시 보관 경로를 만들지 못해 Driving 로그를 수집하지 못했습니다.'
    fi
  fi
  printf '%s\n' "$warning"
)

upload_pi_log() {
  local c4_log="$1" prefix="$2" outbox="$3" directory="$4" sidecar collector status=0
  sidecar="$directory/cluster_pi_debug.log"
  collector="${SCRIPT_DIR}/../openpilot/selfdrive/addon/cluster/hdmi_display/pi_log_collector.py"
  trace_upload "$outbox" "$directory" collecting
  if [[ -f "$collector" ]]; then
    "${CLUSTER_PYTHON:-python3}" "$collector" --c4-log "$c4_log" --output "$sidecar" || status=$?
  else
    status=1
  fi
  if (( status != 0 )); then
    printf '%s\n' 'CLUSTER_PI_LOG_WARNING: C4 로그는 업로드됐지만 Pi 로그 수집에 실패했습니다. 실패 보고서를 함께 업로드합니다.'
  fi
  if [[ ! -s "$sidecar" ]]; then
    printf '=== Orange Pi cluster diagnostics ===\nCollection status: failed\nFailure: Pi collector missing or could not produce a log (exit %s).\n' "$status" > "$sidecar"
    status=1
    printf '%s\n' 'CLUSTER_PI_LOG_WARNING: Pi 진단 로그를 얻지 못해 실패 보고서를 준비했습니다.'
  elif (( status != 0 )) && ! grep -q '^Collection status: failed$' "$sidecar"; then
    printf '\nCollection status: failed\nFailure: Pi collector missing or interrupted before producing a complete log (exit %s).\n' "$status" >> "$sidecar"
  fi
  printf '%s\n' "$status" > "$directory/collection_status"
  touch "$directory/collection_done"
  chmod 400 "$sidecar" "$directory/collection_status"
  trace_upload "$outbox" "$directory" "collected_exit_$status"
  if upload_file "$sidecar" "$prefix" pi; then
    touch "$directory/pi_uploaded"
    trace_upload "$outbox" "$directory" pi_uploaded
    if (( status == 0 )); then
      log "SUCCESS" "C4 and Orange Pi logs uploaded with the same filename prefix."
    else
      printf '%s\n' 'CLUSTER_PI_LOG_WARNING: C4 로그와 Pi 실패 보고서는 업로드됐지만 Pi 진단 로그 수집에는 실패했습니다.'
    fi
  else
    trace_upload "$outbox" "$directory" pi_upload_failed_saved
    printf '%s\n' 'CLUSTER_PI_LOG_WARNING: C4 로그는 업로드됐지만 Pi 파일 전송은 실패했습니다. C4에 보관해 다음 Cluster 업로드에서 다시 전송합니다.'
  fi
  return 0
}

retry_pending() (
  local outbox="$1" pi_enabled="$2" job prefix primary remaining filename eligible count=0 deadline=$((SECONDS + 20))
  shopt -s nullglob
  for job in "$outbox"/pending.*; do
    (( count < 2 && SECONDS < deadline )) || break
    [[ -d $job && ! -L $job && -s $job/prefix ]] || continue
    # Older Cluster jobs use c4_uploaded for cluster_debug.log.
    primary=cluster_debug.log
    if [[ -f $job/driving_primary ]]; then primary=driving_debug.log; fi
    eligible=0
    for filename in "${C4_BUNDLE_LOGS[@]}"; do
      [[ $filename != "$primary" ]] || continue
      if [[ -f $job/$filename && ! -f $job/$filename.uploaded ]]; then eligible=1; fi
    done
    if [[ $pi_enabled == 1 && -s $job/cluster_pi_debug.log && ! -f $job/pi_uploaded ]]; then eligible=1; fi
    if [[ -f $job/$primary && ! -f $job/c4_uploaded ]]; then eligible=1; fi
    if [[ -f $job/.$primary.snapshot ]]; then eligible=1; fi
    if job_complete "$job" "$primary"; then eligible=1; fi
    (( eligible == 1 )) || continue
    # A still running collector/uploader keeps this lock across UI cancellation.
    # Never recreate a lock unlinked by a finishing uploader. If we opened its
    # old inode just before cleanup, recheck the files after acquiring the lock.
    { exec 9< "$job/lock"; } 2>/dev/null || continue
    if command -v flock >/dev/null 2>&1; then flock -n 9 || continue; fi
    [[ -d $job && -s $job/prefix ]] || continue
    if [[ -f $job/.$primary.snapshot && ! -f $job/$primary ]]; then
      # Collection stopped before publishing the primary snapshot. No part of
      # this upload reached FTP, so remove the unfinished job under its lock.
      remove_job "$outbox" "$job"
      continue
    fi
    # Older versions saved startup-only files too. Finish these snapshots
    # locally under their job lock; never manufacture a crash upload for them.
    for filename in "${C4_CRASH_LOGS[@]}"; do
      if [[ -f $job/$filename && ! -f $job/$filename.uploaded ]] && ! crash_log_has_diagnostics "$job/$filename"; then
        touch "$job/$filename.uploaded"
      fi
    done
    # A process can stop after writing the last success marker but before
    # cleanup. Such completed jobs still need their lock before removal.
    if job_complete "$job" "$primary"; then remove_job "$outbox" "$job"; continue; fi
    prefix=$(cat "$job/prefix")
    [[ $prefix != */* && $prefix != *$'\n'* && -n $prefix ]] || continue
    count=$((count + 1))
    trace_upload "$outbox" "$job" retry_started
    if [[ ! -f $job/c4_uploaded ]]; then
      remaining=$((deadline - SECONDS)); (( remaining > 0 )) || break
      (( remaining <= 10 )) || remaining=10
      if ! upload_file "$job/$primary" "$prefix" retry "$remaining"; then
        trace_upload "$outbox" "$job" retry_c4_failed_saved
        printf 'CLUSTER_LOG_WARNING: 보관된 이전 %s 전송에 실패했습니다. 다음 업로드에서 다시 시도합니다.\n' "$primary"
        continue
      fi
      touch "$job/c4_uploaded"
    fi
    upload_c4_companions "$job" "$prefix" "$outbox" "$primary" retry "$deadline" || true
    if [[ $pi_enabled == 1 && -s $job/cluster_pi_debug.log && ! -f $job/pi_uploaded ]]; then
      if [[ ! -f $job/collection_done ]]; then
        # The collector atomically writes its final report before the shell marks
        # completion. Keep that report intact if cancellation falls in between.
        if grep -Eq '^Collection status: (ok|skipped)$' "$job/cluster_pi_debug.log"; then
          printf '0\n' > "$job/collection_status"
        else
          if ! grep -q '^Collection status: failed$' "$job/cluster_pi_debug.log"; then
            printf '\nCollection status: failed\nFailure: previous collection was interrupted; retained original context, not recollected.\n' >> "$job/cluster_pi_debug.log"
          fi
          printf '1\n' > "$job/collection_status"
        fi
        touch "$job/collection_done"
      fi
      remaining=$((deadline - SECONDS)); (( remaining > 0 )) || break
      (( remaining <= 10 )) || remaining=10
      if upload_file "$job/cluster_pi_debug.log" "$prefix" retry "$remaining"; then
        touch "$job/pi_uploaded"
        trace_upload "$outbox" "$job" retry_pi_uploaded
        if [[ $(cat "$job/collection_status") != 0 ]]; then
          # A delivered failure report from a previous drive needs no further retry.
          printf '%s\n' 'CLUSTER_PI_LOG_HISTORY: 이전 Pi 수집 중단 보고서 전송 완료'
        fi
      else
        trace_upload "$outbox" "$job" retry_pi_failed_saved
        printf '%s\n' 'CLUSTER_PI_LOG_WARNING: 보관된 이전 Pi 파일 전송에 실패했습니다. 다음 업로드에서 다시 시도합니다.'
      fi
    fi
    if job_complete "$job" "$primary"; then remove_job "$outbox" "$job"; fi
  done
  for job in "$outbox"/pending.*; do
    if [[ -d $job && ! -L $job ]]; then
      primary=cluster_debug.log
      if [[ -f $job/driving_primary ]]; then primary=driving_debug.log; fi
      for filename in "${C4_BUNDLE_LOGS[@]}"; do
        [[ $filename != "$primary" ]] || continue
        if [[ -f $job/$filename && ! -f $job/$filename.uploaded ]]; then
          printf 'CLUSTER_LOG_WARNING: 아직 전송되지 않은 %s 사본을 C4에 보관 중입니다. 다음 Cluster 업로드에서 다시 시도합니다.\n' "$filename"
          return 0
        fi
      done
      if [[ $pi_enabled == 1 ]]; then
        printf '%s\n' 'CLUSTER_PI_LOG_WARNING: 아직 전송되지 않은 이전 Cluster 파일을 C4에 보관 중입니다. 다음 Cluster 업로드에서 다시 시도합니다.'
        return 0
      fi
    fi
  done
  return 0
)

upload_cluster() (
  umask 077
  local log_path="$1" prefix="$2" primary_path="${3:-$1}" outbox directory pending_kib snapshot_bytes filename bytes source
  local primary="${primary_path##*/}" pi_enabled=0 warning_prefix primary_snapshot
  local -a raw_logs=("${C4_RAW_LOGS[@]}")
  local -a pending_jobs
  if [[ $primary == driving_debug.log ]]; then raw_logs=(navi_tbt_debug.log cluster_debug.log); fi
  local -a fallback_args=("$log_path" "$prefix" "$primary_path" "${raw_logs[@]}")
  if pi_log_upload_enabled; then pi_enabled=1; fi
  warning_prefix=CLUSTER_LOG_WARNING
  if [[ $pi_enabled == 1 ]] && { [[ $primary == driving_debug.log ]] || ! has_crash_logs "$log_path"; }; then warning_prefix=CLUSTER_PI_LOG_WARNING; fi
  outbox="$(dirname "$log_path")/.cluster-pi-pending"
  if [[ -L $outbox ]] || ! mkdir -p -- "$outbox" || ! chmod 700 "$outbox"; then
    upload_cluster_fallback "$warning_prefix: 추가 로그 보관 경로를 만들지 못했습니다. 추가 C4 진단 로그는 별도 전송을 시도했으며 Pi 수집은 생략했습니다." \
      "${fallback_args[@]}" || return 1
    return 0
  fi
  retry_pending "$outbox" "$pi_enabled"
  if [[ ! -f $primary_path ]]; then
    log "ERROR" "Log file not found: $primary_path"
    return 1
  fi
  # Serialize only space reservation/snapshot creation, never the network work.
  exec 8> "$outbox/reservation.lock"
  if command -v flock >/dev/null 2>&1; then flock -w 2 8 || {
    exec 8>&-
    upload_cluster_fallback "$warning_prefix: 다른 로그 보관 작업이 진행 중입니다. 추가 C4 진단 로그는 별도 전송을 시도했으며 새 Pi 수집은 생략했습니다." \
      "${fallback_args[@]}" || return 1
    return 0
  }; fi
  shopt -s nullglob
  pending_jobs=("$outbox"/pending.*)
  snapshot_bytes=$(wc -c < "$primary_path") || return 1
  for filename in "${raw_logs[@]}"; do
    source="$(dirname "$log_path")/$filename"
    if c4_raw_log_available "$source"; then
      bytes=$(wc -c < "$source") || bytes=0
      snapshot_bytes=$((snapshot_bytes + bytes))
    fi
  done
  if ! read -r pending_kib _ < <(du -sk -- "$outbox"); then pending_kib=$PI_OUTBOX_MAX_KIB; fi
  # Reserve up to 1 MiB for the new driving export, 512 KiB for each in-flight
  # Pi report, and space for metadata/history.
  if (( ${#pending_jobs[@]} >= PI_OUTBOX_MAX_JOBS || pending_kib + (snapshot_bytes + 1023) / 1024 + (${#pending_jobs[@]} + 1) * 512 + 2048 >= PI_OUTBOX_MAX_KIB )); then
    exec 8>&-
    upload_cluster_fallback "$warning_prefix: 추가 로그 보관 한도에 도달했습니다. 이전 파일은 보존했고 추가 C4 진단 로그는 별도 전송을 시도했으며 새 Pi 수집은 생략했습니다." \
      "${fallback_args[@]}" || return 1
    trace_upload "$outbox" "$outbox" outbox_limit_skip_pi
    return 0
  fi
  directory=$(mktemp -d "$outbox/pending.XXXXXXXX") || {
    exec 8>&-
    upload_cluster_fallback "$warning_prefix: 추가 로그 보관을 준비하지 못했습니다. 추가 C4 진단 로그는 별도 전송을 시도했으며 Pi 수집은 생략했습니다." \
      "${fallback_args[@]}" || return 1
    return 0
  }
  exec 9> "$directory/lock"
  if command -v flock >/dev/null 2>&1; then flock -n 9 || return 1; fi
  # Minute-only names collide on quick retries. Give every file from this
  # upload the same unique token as its local pending directory.
  prefix="$(date +%y-%m-%d-%H:%M:%S)-${directory##*.}_${prefix#*_}"
  if [[ $primary == driving_debug.log ]]; then touch "$directory/driving_primary"; fi
  primary_snapshot="$directory/.$primary.snapshot"
  : > "$primary_snapshot"
  printf '%s\n' "$prefix" > "$directory/prefix"
  if [[ $pi_enabled == 1 ]]; then
    printf '=== Orange Pi cluster diagnostics ===\nCollection status: pending\nFailure: upload or collection has not completed.\n' > "$directory/cluster_pi_debug.log"
  fi
  if ! cp -- "$primary_path" "$primary_snapshot" || ! chmod 400 "$primary_snapshot"; then
    remove_job "$outbox" "$directory"
    return 1
  fi
  snapshot_c4_companions "$log_path" "$directory" "$primary" "${raw_logs[@]}"
  # The final primary filename makes the batch eligible for FTP retries.
  # Publish it only after all C4 companion snapshots have been attempted.
  if ! mv -- "$primary_snapshot" "$directory/$primary"; then
    remove_job "$outbox" "$directory"
    return 1
  fi
  chmod 400 "$directory/prefix"
  exec 8>&-
  trace_upload "$outbox" "$directory" c4_upload_started
  if ! upload_file "$directory/$primary" "$prefix" primary; then
    trace_upload "$outbox" "$directory" c4_upload_failed_saved
    printf 'CLUSTER_LOG_WARNING: %s 전송이 중단되어 원본을 보관했습니다. 다음 로그 업로드에서 다시 전송합니다.\n' "$primary"
    return 1
  fi
  touch "$directory/c4_uploaded"
  trace_upload "$outbox" "$directory" c4_uploaded
  upload_c4_companions "$directory" "$prefix" "$outbox" "$primary" || true
  if [[ $pi_enabled == 1 ]]; then
    upload_pi_log "$directory/cluster_debug.log" "$prefix" "$outbox" "$directory"
  fi
  if job_complete "$directory" "$primary"; then remove_job "$outbox" "$directory"; fi
  return 0
)

main() {
  # Shared for the entire snapshot/collection/upload lifecycle. The successful
  # Git Pull reset takes the exclusive lock before clearing pending directories.
  # Keep the lock outside /data/log so a reset never replaces its inode.
  if command -v flock >/dev/null 2>&1; then
    exec 7> "${TMPDIR:-/tmp}/openpilot_log_upload.lock"
    if ! flock -s -w 5 7; then
      log "ERROR" "Log reset is in progress. Retry log upload after restart."
      return 1
    fi
  fi
  if [ $# -eq 0 ]; then
    echo -e "${YELLOW}Usage: $0 <LOG_FILENAME> | --driving <DRIVING_SNAPSHOT> <CLUSTER_LOG>${NC}"
    exit 1
  fi

  local log_path prefix
  if [[ $1 == --driving ]]; then
    if [[ $# != 3 || ${2##*/} != driving_debug.log || ${3##*/} != cluster_debug.log ]]; then
      log "ERROR" "Expected --driving <driving_debug.log snapshot> <cluster_debug.log path>."
      return 1
    fi
    upload_cluster "$(resolve_log_path "$3")" "$(upload_prefix)" "$(resolve_log_path "$2")"
    return
  fi
  log_path=$(resolve_log_path "$1")
  prefix=$(upload_prefix)
  if [[ "$(basename "$log_path")" == tmux_error.log && ${LOG_UPLOAD_PREFIX:-} =~ ^[A-Za-z0-9:_-]+$ ]]; then
    # Automatic crash retries use the capture identity, not a new minute each
    # attempt. Keep the normal car/device grouping in the remote filename.
    prefix="${LOG_UPLOAD_PREFIX}_${prefix#*_}"
  fi
  if [[ "$(basename "$log_path")" == cluster_debug.log ]]; then
    upload_cluster "$log_path" "$prefix"
  elif [[ "$(basename "$log_path")" == cluster_pi_debug.log ]] && ! pi_log_upload_enabled; then
    log "INFO" "Skipping Orange Pi log upload: Network cluster is not enabled."
  elif [[ "$(basename "$log_path")" == cluster_crash.log || "$(basename "$log_path")" == cluster_crash.log.1 ]] && [[ -f $log_path ]] && ! crash_log_has_diagnostics "$log_path"; then
    log "INFO" "Skipping cluster crash upload: no crash diagnostics."
  else
    upload_live_log "$log_path" "$prefix"
  fi
}

main "$@"

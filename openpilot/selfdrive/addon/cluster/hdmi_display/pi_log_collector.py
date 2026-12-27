"""Collect bounded, read-only Orange Pi diagnostics for a C4 cluster upload."""
import argparse
from dataclasses import dataclass, field
from datetime import UTC, datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple

try:
  from .network_status import get_connected_pi_ip
except ImportError:
  from network_status import get_connected_pi_ip


@dataclass(frozen=True, slots=True)
class CollectionConfig:
  timeout_s: float = 25.0
  max_output_bytes: int = 512 * 1024
  max_stderr_bytes: int = 16 * 1024
  max_interrupted_output_bytes: int = 16 * 1024
  local_wifi_timeout_s: float = 2.0
  max_local_wifi_bytes: int = 4 * 1024
  max_local_command_bytes: int = 16 * 1024
  max_c4_log_bytes: int = 32 * 1024 * 1024
  c4_log_chunk_bytes: int = 64 * 1024
  c4_log_overlap_bytes: int = 256


COLLECTION = CollectionConfig()


@dataclass(frozen=True, slots=True)
class EvidenceConfig:
  peer_pattern: re.Pattern[str] = re.compile(r"\[CLUSTER_NETWORK_SUCCESS\] Orange Pi connected from ([0-9.]+):[0-9]+\.")
  network: re.Pattern[str] = re.compile(r"\[CLUSTER_NETWORK_|\bTransport:\s*network\b", re.IGNORECASE)
  usb: re.Pattern[str] = re.compile(r"\[CLUSTER_USB(?:_|\])|\bTransport:\s*usb\b", re.IGNORECASE)
  transport_errors: re.Pattern[str] = re.compile(
    r"^ssh: connect to host .* port 9122: (?:Connection refused|Connection timed out|Operation timed out|"
    + r"No route to host|Network is unreachable)|^Connection to .* port 9122 timed out$|"
    + r"^Connection (?:closed|reset) by .* port 9122$", re.MULTILINE,
  )
  auth_errors: re.Pattern[str] = re.compile(
    r"Permission denied|REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed|"
    + r"Too many authentication failures", re.IGNORECASE,
  )


EVIDENCE = EvidenceConfig()


@dataclass(frozen=True, slots=True)
class RemoteConfig:
  started_marker: str = "--- Pi UTC wall clock ---"
  askpass_script: str = """#!/bin/sh
case ${1:-} in
  *[Pp]assword:*) printf '%s\\n' "$CLUSTER_PI_PASSWORD";;
  *) exit 1;;
esac
"""
  # Run before SSH's byte cap: a long drive's successful GPU-stat reads and
  # identical decoder warnings must not displace the receiver's startup snapshot.
  # This standalone program uses only Python's standard library on the Pi.
  journal_script: str = r"""import re
import subprocess
import sys

LIFECYCLE_PATTERN = r'\[CLUSTER_(?!(?:[A-Z0-9_]*PERF|H264_(?:RECOVERY_REQUEST|STALE|RESUMED))\])'
SLOW_FRAME_PATTERN = r'\[CLUSTER_H264_SLOW_FRAME\]'
STARTUP_PATTERN = (r'\[CLUSTER_(RX_(BUILD|NATIVE|RUNTIME)|HDMI_(RENDERER|CAMERA_UPLOAD)|'
                   r'H264_(COMPOSITOR|PRESENT_POLICY|UDP_BUFFER|PREPARE)|PATH_PIPELINE|SCENE_WORKERS|UDP_LIMIT)\]')
RECORD = re.compile(r'^(\S+) (\S+) ([^\[\]:]+)(?:\[(\d+)\])?: (.*)$')
GPU_COMMAND = re.compile(
    r'^[a-z_][a-z0-9_-]*\$? : (?:TTY=[^;\n]* ; )?PWD=/opt/cluster-receiver ; '
    r'USER=root ; COMMAND=/usr/bin/head -c 4097 -- /sys/kernel/debug/pvr/status$')
GPU_OPEN = re.compile(
    r'^pam_unix\(sudo:session\): session opened for user root\(uid=0\) '
    r'by (?:[a-z_][a-z0-9_-]*)?\(uid=[0-9]+\)$')
GPU_CLOSE = 'pam_unix(sudo:session): session closed for user root'
DECODER = re.compile(
    r'^(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} )?WARNING aiortc\.'
    r'(codecs\.h264: H264Decoder\(\) failed to decode, skipping package|'
    r'rtcrtpreceiver: RTCRtpReceiver\(video\) failed to decode H264 frame): \[Errno 1094995529\] '
    r"Invalid data found when processing input: 'avcodec_send_packet\(\)'$")
BASE = ['journalctl', '-u', 'cluster-hdmi.service', '--utc', '--no-pager', '--output=short-iso', '--reverse']


def read_journal(arguments, limit):
    process = subprocess.Popen(BASE + arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    data = bytearray()
    limited = False
    try:
        while True:
            chunk = process.stdout.read(min(4096, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > limit:
                limited = True
                break
    finally:
        process.stdout.close()
        if limited:
            process.terminate()
        try:
            status = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            status = process.wait(timeout=1)
    if limited:
        # Drop an incomplete last record, retaining the newest complete lines.
        data = data[:limit].rsplit(b'\n', 1)[0]
    return data.decode('utf-8', errors='replace').splitlines(), status, limited


def compact_journal(lines):
    records = [RECORD.fullmatch(line) for line in lines]
    sudo = {}
    for index, record in enumerate(records):
        if record and record[3] == 'sudo' and record[4]:
            sudo.setdefault((record[2], record[4]), []).append(index)
    omitted = set()
    for indexes in sudo.values():
        messages = [records[index][5] for index in indexes]
        # Only a complete successful transaction for this exact read is noise.
        # Missing session records, auth failures and extra/unknown messages stay.
        if (len(messages) == 3 and sum(bool(GPU_COMMAND.fullmatch(msg)) for msg in messages) == 1
                and sum(bool(GPU_OPEN.fullmatch(msg)) for msg in messages) == 1
                and messages.count(GPU_CLOSE) == 1):
            omitted.update(indexes)
    output = []
    pending = []

    def flush():
        if not pending:
            return
        output.append(pending[0][0])
        if len(pending) > 1:
            newest, oldest = pending[0][1], pending[-1][1]
            prefix = pending[-1][0][:-len(oldest[5])]
            output.append(prefix + '[CLUSTER_JOURNAL_REPEAT] decoder_warning_total=' + str(len(pending))
                          + ' | newest=' + newest[1] + ' | oldest=' + oldest[1]
                          + ' | identical decoder warning; first message retained above')
        pending.clear()

    for index, (line, record) in enumerate(zip(lines, records)):
        if index in omitted:
            continue
        decoder = DECODER.fullmatch(record[5]) if record else None
        if decoder:
            if pending and (pending[-1][2] != decoder[1] or any(pending[-1][1][group] != record[group] for group in (2, 3, 4))):
                flush()
            pending.append((line, record, decoder[1]))
        else:
            flush()
            output.append(line)
    flush()
    return output, len(omitted)


def emit_section(title, lines, byte_limit, raw_limited=False, suppressed=0):
    print('\n--- ' + title + ' (UTC, newest first) ---')
    print('scope=bounded available journal boots; successful_gpu_sudo_lines_omitted=' + str(suppressed))
    used = 0
    for line in lines:
        size = len((line + '\n').encode('utf-8'))
        if used + size > byte_limit:
            print('[JOURNAL SECTION LIMITED: older records omitted]')
            break
        print(line)
        used += size
    if raw_limited:
        print('[JOURNAL SCAN LIMITED: newest complete records retained]')


def main():
    startup, startup_status, startup_limited = read_journal(
        ['--grep=' + STARTUP_PATTERN, '-n', '40'], 128 * 1024)
    slow, slow_status, slow_limited = read_journal(
        ['--grep=' + SLOW_FRAME_PATTERN, '-n', '20'], 32 * 1024)
    lifecycle, lifecycle_status, lifecycle_limited = read_journal(
        ['--grep=' + LIFECYCLE_PATTERN, '-n', '160'], 256 * 1024)
    # Older journalctl versions may lack --grep/PCRE. The recent pass remains
    # useful and supplies a bounded fallback without changing boot selection.
    recent, recent_status, recent_limited = read_journal(['-n', '20000'], 8 * 1024 * 1024)
    if startup_status != 0:
        startup = [line for line in recent if re.search(STARTUP_PATTERN, line)][:40]
        startup_limited = recent_limited
    if slow_status != 0:
        slow = [line for line in recent if re.search(SLOW_FRAME_PATTERN, line)][:20]
        slow_limited = recent_limited
        print('[CLUSTER_JOURNAL_FILTER] slow-frame query unavailable or empty; bounded recent fallback used')
    if lifecycle_status != 0:
        lifecycle = [line for line in recent if re.search(LIFECYCLE_PATTERN, line)][:160]
        lifecycle_limited = recent_limited
        print('[CLUSTER_JOURNAL_FILTER] lifecycle query unavailable or empty; bounded recent fallback used')
    lifecycle, lifecycle_sudo = compact_journal(lifecycle)
    recent, recent_sudo = compact_journal(recent)
    emit_section('Receiver startup and renderer', startup, 48 * 1024, startup_limited)
    # A slow frame near startup must survive later recovery messages and a
    # long performance tail. Reserve its own rows/bytes rather than taking
    # slots away from build/renderer records or expanding the global cap.
    emit_section('Receiver slow frame events', slow[:20], 16 * 1024, slow_limited)
    emit_section('Receiver lifecycle events', lifecycle, 64 * 1024, lifecycle_limited, lifecycle_sudo)
    emit_section('Receiver recent performance and errors', recent, 320 * 1024, recent_limited, recent_sudo)
    return 0 if recent_status == 0 or recent_limited else recent_status


if __name__ == '__main__':
    raise SystemExit(main())
"""
  udp_script: str = r"""import os
from pathlib import Path
import re
import sys

MAX_FDS = 1024
MAX_TABLE_BYTES = 128 * 1024
MAX_SOCKETS = 32
SOCKET_LINK = re.compile(r'socket:\[([0-9]{1,20})\]')
DECIMAL = re.compile(r'[0-9]{1,20}')
QUEUES = re.compile(r'[0-9A-Fa-f]{1,16}:([0-9A-Fa-f]{1,16})')


def snapshot(pid, proc_root='/proc', readlink=os.readlink):
    lines = ['--- Receiver-owned UDP socket counters ---',
             'scope=receiver_owned_socket_lifetime; snapshot=collection_time; anonymous_sockets=1']
    if not isinstance(pid, str) or not re.fullmatch(r'[1-9][0-9]{0,9}', pid) or int(pid) > 2147483647:
        return lines + ['status=unknown reason=invalid_receiver_pid']
    root = Path(proc_root) / pid
    owned = set()
    issues = set()
    try:
        with os.scandir(root / 'fd') as entries:
            for count, entry in enumerate(entries, 1):
                if entry.name.isascii() and entry.name.isdecimal():
                    try:
                        match = SOCKET_LINK.fullmatch(readlink(entry.path))
                    except OSError:
                        issues.add('fd_changed_or_unreadable')
                    else:
                        if match:
                            owned.add(int(match[1]))
                if count >= MAX_FDS:
                    issues.add('fd_scan_limit')
                    break
    except OSError:
        return lines + ['status=unknown reason=receiver_fd_unavailable']
    rows = []
    seen = set()
    for table, family in (('udp', 'IPv4'), ('udp6', 'IPv6')):
        try:
            with (root / 'net' / table).open('rb') as stream:
                data = stream.read(MAX_TABLE_BYTES + 1)
        except OSError:
            issues.add(family + '_table_unavailable')
            continue
        if len(data) > MAX_TABLE_BYTES:
            issues.add(family + '_table_limit')
            data = data[:MAX_TABLE_BYTES].rsplit(b'\n', 1)[0]
        try:
            records = data.decode('ascii').splitlines()
        except UnicodeError:
            issues.add(family + '_table_invalid')
            continue
        header = records[0].split() if records else []
        if (len(header) != 15 or header[:2] != ['sl', 'local_address'] or header[2] not in ('rem_address', 'remote_address')
                or header[3:] != ['st', 'tx_queue', 'rx_queue', 'tr', 'tm->when', 'retrnsmt', 'uid', 'timeout',
                                 'inode', 'ref', 'pointer', 'drops']):
            issues.add(family + '_header_unknown')
            continue
        for record in records[1:]:
            fields = record.split()
            if len(fields) < 10 or not DECIMAL.fullmatch(fields[9]):
                issues.add(family + '_row_invalid')
                continue
            inode = int(fields[9])
            if inode not in owned:
                continue
            if inode in seen:
                issues.add('socket_changed_during_snapshot')
                continue
            if len(rows) >= MAX_SOCKETS:
                issues.add('socket_row_limit')
                break
            seen.add(inode)
            queue = QUEUES.fullmatch(fields[4])
            valid = len(fields) == 13 and queue is not None and DECIMAL.fullmatch(fields[-1])
            if valid and int(fields[-1]) <= 18446744073709551615:
                rows.append((family, str(int(queue[1], 16)), fields[-1]))
            else:
                rows.append((family, 'unknown', 'unknown'))
                issues.add(family + '_socket_counters_invalid')
    for index, (family, queue, drops) in enumerate(rows, 1):
        lines.append('socket_index=' + str(index) + ' family=' + family + ' rx_queue_bytes=' + queue + ' drops=' + drops)
    if issues:
        lines.append('status=' + ('partial' if rows else 'unknown') + ' reason=' + ','.join(sorted(issues)))
    elif not rows:
        lines.append('status=ok socket_count=0')
    else:
        lines.append('status=ok')
    return lines


if __name__ == '__main__':
    print('\n'.join(snapshot(sys.argv[1] if len(sys.argv) == 2 else '')))
"""
  network_journal_script: str = r"""from datetime import datetime, timezone
import json
import os
import re
import shutil
import signal
import subprocess

RAW_LIMIT = 256 * 1024
SECTION_LIMIT = 8 * 1024
QUERY_ROWS = 128
OUTPUT_ROWS = 64
STATES = frozenset(('unknown', 'unmanaged', 'unavailable', 'disconnected', 'prepare', 'config', 'need-auth',
                    'ip-config', 'ip-check', 'secondaries', 'activated', 'deactivating', 'failed'))
SUPPLICANT_STATES = frozenset(('disconnected', 'inactive', 'interface_disabled', 'scanning', 'authenticating',
                              'associating', 'associated', '4way_handshake', 'group_handshake', 'completed'))
REASONS = frozenset(('none', 'unknown', 'now-managed', 'now-unmanaged', 'config-failed', 'ip-config-unavailable',
                     'ip-config-expired', 'no-secrets', 'supplicant-disconnect', 'supplicant-config-failed',
                     'supplicant-failed', 'supplicant-timeout', 'supplicant-available', 'dhcp-start-failed',
                     'dhcp-error', 'dhcp-failed', 'autoip-start-failed', 'autoip-error', 'autoip-failed',
                     'shared-start-failed', 'shared-failed', 'user-requested', 'carrier', 'connection-removed',
                     'new-activation', 'parent-changed', 'parent-managed-changed', 'ssid-not-found', 'sleeping',
                     'unmanaged', 'external-down', 'connection-assumed', 'connection-assumed-failed'))
NM_STATE = re.compile(r"device \(wlan0\): state change: ([a-z-]+) -> ([a-z-]+) "
                      r"\(reason '([a-z-]+)'(?:, (?:sys-iface-state|managed-type): '[a-z-]{1,32}')?\)$")
NM_SUPPLICANT = re.compile(r'device \(wlan0\): supplicant interface state: ([a-z0-9_-]+) -> ([a-z0-9_-]+)$')
MAC = r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}'
KERNEL_REASON = re.compile(r'wlan0: (deauthenticated|disassociated|deauthenticating|disassociating) from ' + MAC
                           + r'(?: by local choice)? \(Reason: ([0-9]{1,5})(?:=[A-Z0-9_]+)?\)$')
KERNEL_SIMPLE = (
    (re.compile(r'wlan0: [Cc]onnection to AP ' + MAC + r' lost$'), 'connection_lost'),
    (re.compile(r'wlan0: authenticate with ' + MAC + r'(?: \(local address=' + MAC + r'\))?$'), 'authenticating'),
    (re.compile(r'wlan0: authenticated$'), 'authenticated'),
    (re.compile(r'wlan0: associate with ' + MAC + r' \(try [0-9]{1,3}/[0-9]{1,3}\)$'), 'associating'),
    (re.compile(r'wlan0: associated$'), 'associated'),
    (re.compile(r'wlan0: authentication with ' + MAC + r' timed out$'), 'authentication_timeout'),
    (re.compile(r'wlan0: association with ' + MAC + r' timed out$'), 'association_timeout'),
    (re.compile(r'wlan0: beacon (?:loss|timeout)$'), 'beacon_loss'),
)
QUERIES = (
    ('networkmanager', ['-u', 'NetworkManager.service'], r'device \(wlan0\): (state change:|supplicant interface state:)'),
    ('kernel', ['_TRANSPORT=kernel'], r'wlan0: (deauthenticat|disassociat|authenticat|associat|[Cc]onnection to AP|beacon)'),
)


def read_events(arguments, pattern):
    timeout, journal = shutil.which('timeout'), shutil.which('journalctl')
    if timeout is None or journal is None:
        return [], 'required_tool_unavailable', False
    command = [timeout, '--signal=KILL', '1s', journal, '--utc', '--no-pager', '--output=json', '--reverse',
               *arguments, '--grep=' + pattern, '-n', str(QUERY_ROWS)]
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
    except OSError:
        return [], 'query_unavailable', False
    data, limited, read_failed = bytearray(), False, False
    status = None
    try:
        while True:
            chunk = process.stdout.read(min(4096, RAW_LIMIT + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > RAW_LIMIT:
                limited = True
                break
    except (OSError, ValueError):
        read_failed = True
    finally:
        try:
            process.stdout.close()
        except OSError:
            read_failed = True
        # Leave timeout alive to terminate its journal child at the deadline.
        # Killing only that supervisor at the byte cap could strand the child.
        try:
            status = process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (AttributeError, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                status = process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                read_failed = True
    if limited:
        data = data[:RAW_LIMIT].rsplit(b'\n', 1)[0] if b'\n' in data[:RAW_LIMIT] else b''
    result = ('query_read_failed' if read_failed else 'scan_limited' if limited else 'ok' if status == 0
              else 'query_timeout_or_killed' if status in (124, 137, -9) else 'query_unavailable_or_empty')
    return data.decode('utf-8', errors='replace').splitlines()[:QUERY_ROWS], result, limited


def event_fields(message, source):
    if source == 'networkmanager':
        state = NM_STATE.search(message)
        if state and state[1] in STATES and state[2] in STATES:
            reason = state[3] if state[3] in REASONS else 'unknown'
            return 'event=device_state from=' + state[1] + ' to=' + state[2] + ' reason=' + reason
        state = NM_SUPPLICANT.search(message)
        if state and state[1] in SUPPLICANT_STATES and state[2] in SUPPLICANT_STATES:
            return 'event=supplicant_state from=' + state[1] + ' to=' + state[2]
    elif source == 'kernel':
        match = KERNEL_REASON.fullmatch(message)
        if match and int(match[2]) <= 65535:
            return 'event=' + match[1] + ' reason_code=' + str(int(match[2]))
        for pattern, name in KERNEL_SIMPLE:
            if pattern.fullmatch(message):
                return 'event=' + name
    return None


def sanitize_record(line, source):
    try:
        record = json.loads(line)
        if not isinstance(record, dict) or not isinstance(record.get('MESSAGE'), str):
            return None
        timestamp = record.get('__REALTIME_TIMESTAMP')
        if not isinstance(timestamp, str) or re.fullmatch(r'[0-9]{1,20}', timestamp) is None:
            return None
        stamp = datetime.fromtimestamp(int(timestamp) / 1000000, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        fields = event_fields(record['MESSAGE'], source)
        if fields is None:
            return None
        boot = record.get('_BOOT_ID')
        boot_field = ' boot_id=' + boot.lower() if isinstance(boot, str) and re.fullmatch(r'[0-9a-fA-F]{32}', boot) else ''
        mono = record.get('__MONOTONIC_TIMESTAMP')
        mono_field = ' mono_s=' + f'{int(mono) / 1000000:.6f}' if isinstance(mono, str) and re.fullmatch(r'[0-9]{1,20}', mono) else ''
        return 'utc=' + stamp + ' source=' + source + ' interface=wlan0 ' + fields + boot_field + mono_field
    except (ValueError, TypeError, OverflowError, OSError, RecursionError):
        return None


def section(source, lines, status, raw_limited):
    # Count recognition separately from emission: a successful query whose
    # rows all use an unrecognized format must not look like an empty journal.
    rows = lines[:QUERY_ROWS]
    events = [event for line in rows if (event := sanitize_record(line, source)) is not None]
    prefix = '\n--- Pi Wi-Fi ' + source + ' transitions (UTC, newest first) ---\n'
    prefix += 'scope=bounded available journal boots; raw_messages_omitted=1\n'
    prefix += 'status=' + status + ' raw_scan_limited=' + str(int(raw_limited)) + '\n'
    marker = '[WIFI JOURNAL SECTION LIMITED: older events omitted]\n'
    for count in range(min(len(events), OUTPUT_ROWS), -1, -1):
        counters = ('source_rows=' + str(len(rows)) + ' matched_events=' + str(len(events))
                    + ' emitted_events=' + str(count) + ' ignored_rows=' + str(len(rows) - len(events))
                    + ' omitted_events=' + str(len(events) - count) + '\n')
        output = prefix + counters + ''.join(event + '\n' for event in events[:count])
        if count < len(events):
            output += marker
        if len(output.encode('utf-8')) <= SECTION_LIMIT:
            return output
    return ''  # Defensive if a changed budget cannot fit even fixed metadata.


def main():
    for source, arguments, pattern in QUERIES:
        lines, status, limited = read_events(arguments, pattern)
        print(section(source, lines, status, limited), end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
"""
  script: str = field(init=False, repr=False)
  command: str = field(init=False, repr=False)

  def __post_init__(self):
    script = r"""export LC_ALL=C SYSTEMD_COLORS=0
printf '%s\n' '--- Pi UTC wall clock ---'
date -u '+%Y-%m-%dT%H:%M:%SZ'
printf '\n--- Pi monotonic uptime ---\n'
cat /proc/uptime
printf '\n--- Pi current boot ID ---\n'
cat /proc/sys/kernel/random/boot_id
printf '\n--- Pi kernel ---\n'
uname -sr
printf '\n--- Pi fan boot configuration and active cooling levels ---\n'
if [ -r /boot/orangepiEnv.txt ]; then
  sed -n '/^user_overlays=/p' /boot/orangepiEnv.txt
fi
for levels in /sys/firmware/devicetree/base/soc*/pwm-fan/cooling-levels; do
  if [ -r "$levels" ]; then
    printf 'active_fan_cooling_levels[%s]=' "$levels"
    od -An -v --endian=big -tu4 "$levels"
  fi
done
for hwmon in /sys/class/hwmon/hwmon*; do
  [ -r "$hwmon/name" ] && [ "$(cat "$hwmon/name")" = pwmfan ] || continue
  printf 'fan_device=%s\n' "$hwmon"
  for field in pwm1 pwm1_enable fan1_input; do
    if [ -r "$hwmon/$field" ]; then printf '%s=' "$field"; cat "$hwmon/$field"; fi
  done
done
printf '\n--- Pi temperatures and thermal governors ---\n'
for zone in /sys/class/thermal/thermal_zone*; do
  [ -r "$zone/temp" ] || continue
  printf 'zone=%s ' "$zone"
  for field in type temp policy; do
    if [ -r "$zone/$field" ]; then printf '%s=' "$field"; tr '\n' ' ' < "$zone/$field"; fi
  done
  printf '\n'
done
printf '\n--- Receiver service state ---\n'
systemctl show cluster-hdmi.service \
  --property=ActiveState,SubState,MainPID,ExecMainStartTimestamp,ExecMainStartTimestampMonotonic,ExecMainStatus,NRestarts,User,Group
printf '\n--- Navdy Bluetooth services and adapter ---\n'
systemctl show cluster-navdy.service bluetooth.service orangepi-hardware-optimize.service \
  --property=Id,LoadState,ActiveState,SubState,Result,ExecMainStatus,NRestarts
for radio in /sys/class/rfkill/rfkill*; do
  [ -r "$radio/type" ] && [ "$(cat "$radio/type")" = bluetooth ] || continue
  printf 'bluetooth_rfkill=%s soft=%s hard=%s\n' "${radio##*/}" "$(cat "$radio/soft")" "$(cat "$radio/hard")"
done
for adapter in /sys/class/bluetooth/hci*; do
  if [ ! -d "$adapter" ]; then printf 'bluetooth_adapter=none\n'; break; fi
  printf 'bluetooth_adapter=%s\n' "${adapter##*/}"
done
if systemctl is-active --quiet bluetooth.service && command -v bluetoothctl >/dev/null 2>&1; then
  timeout 2s bluetoothctl show </dev/null | sed -n -E \
    '/^[[:space:]]*(Alias:|Powered:|Discoverable:|Pairable:|No default controller)/p'
fi
printf '\n--- Recent Navdy service journal (current boot, UTC) ---\n'
journalctl --boot=0 -u cluster-navdy.service --utc --no-pager --quiet --output=short-iso -n 40 \
  | sed -E 's/([[:xdigit:]]{2}[:-]){5}[[:xdigit:]]{2}/[address]/g; s/dev_([[:xdigit:]]{2}_){5}[[:xdigit:]]{2}/dev_[address]/g' \
  | cut -c1-512
printf '\n--- Navdy bridge traffic and CPU (current boot, UTC, newest first) ---\n'
timeout 2s journalctl --boot=0 -u cluster-navdy.service --utc --no-pager --quiet --output=short-iso --reverse \
  --grep='\[NAVDY BRIDGE PERF\]' -n 120 \
  | sed -nE 's/^([^ ]+) .*\[NAVDY BRIDGE PERF\] /\1 [NAVDY BRIDGE PERF] /p' | cut -c1-768
printf '\n--- Phone guidance received by Pi (current boot, UTC, newest first) ---\n'
timeout 2s journalctl --boot=0 -u cluster-navdy.service --utc --no-pager --quiet --output=short-iso --reverse \
  --grep='\[NAVDY BT\]' -n 240 \
  | sed -nE 's/^([^ ]+) .*\[NAVDY BT\] /\1 [NAVDY BT] /p' | cut -c1-256
printf '\n--- Installed receiver source (compare with CLUSTER_RX_BUILD startup snapshot) ---\n'
if [ -r /opt/cluster-receiver/receiver_build.py ] && command -v python3 >/dev/null 2>&1; then
  python3 /opt/cluster-receiver/receiver_build.py
else
  printf '%s\n' 'Receiver build helper unavailable; Pi update/restart cannot be verified from this snapshot.'
fi
printf '\n--- Receiver asset directory permissions ---\n'
stat -c '%A %a %U:%G %n' /opt/cluster-receiver /opt/cluster-receiver/assets \
  /opt/cluster-receiver/assets/fonts /opt/cluster-receiver/assets/icons \
  /opt/cluster-receiver/assets/fonts/NotoSansKR-Bold.ttf
printf '\n--- Receiver assets as the service account (compare with root snapshot) ---\n'
receiver_user=$(systemctl show cluster-hdmi.service --property=User --value)
receiver_user=${receiver_user:-root}
case "$receiver_user" in
  *[!a-zA-Z0-9_-]*) printf '%s\n' 'Unsupported receiver account name; service-account snapshot skipped.';;
  *) if [ "$(id -u)" = 0 ] && command -v runuser >/dev/null 2>&1; then
       runuser -u "$receiver_user" -- /usr/bin/python3 /opt/cluster-receiver/receiver_build.py
     elif [ "$(id -un)" = "$receiver_user" ]; then
       /usr/bin/python3 /opt/cluster-receiver/receiver_build.py
     else
       printf '%s\n' 'Service-account snapshot unavailable from this SSH account.'
     fi;;
esac
printf '\n--- Receiver SDL renderer settings ---\n'
pid=$(systemctl show cluster-hdmi.service --property=MainPID --value)
case "$pid" in
  ''|*[!0-9]*) pid='';;
  *) if [ "$pid" -gt 0 ] && [ -r "/proc/$pid/environ" ]; then
       tr '\000' '\n' < "/proc/$pid/environ" | grep -E '^SDL_(VIDEODRIVER|RENDER_DRIVER)='
     fi;;
esac
printf '\n--- Wi-Fi state (no SSID/profile/password) ---\n'
if command -v nmcli >/dev/null 2>&1; then
  nmcli --terse --fields GENERAL.STATE,GENERAL.TYPE device show wlan0
fi
ip -4 -o address show dev wlan0
if command -v iw >/dev/null 2>&1; then
  iw dev wlan0 get power_save
  iw dev wlan0 link | sed -n -E '/^[[:space:]]*(freq:|signal:|rx bitrate:|tx bitrate:)/p'
  printf '\n--- Wi-Fi station counters (since association; no peer address) ---\n'
  iw dev wlan0 station dump | sed -n -E \
    -e '/^[[:space:]]*(inactive time:|rx bytes:|rx packets:|tx bytes:|tx packets:)/p' \
    -e '/^[[:space:]]*(tx retries:|tx failed:|beacon loss:|beacon rx:|rx drop misc:)/p' \
    -e '/^[[:space:]]*(signal:|signal avg:|rx bitrate:|tx bitrate:|expected throughput:)/p'
fi
printf '\n--- Wi-Fi interface counters (since interface creation) ---\n'
for counter in rx_bytes rx_packets rx_errors rx_dropped tx_bytes tx_packets tx_errors tx_dropped; do
  if [ -r "/sys/class/net/wlan0/statistics/$counter" ]; then
    printf '%s=' "$counter"
    cat "/sys/class/net/wlan0/statistics/$counter"
  fi
done
printf '\n--- UDP stack counters (host-wide since boot; not specific to the receiver) ---\n'
if [ -r /proc/net/snmp ]; then
  sed -n '/^Udp:/p' /proc/net/snmp
fi
if [ -r /proc/net/snmp6 ]; then
  sed -n -E '/^Udp6(InDatagrams|NoPorts|InErrors|OutDatagrams|RcvbufErrors|SndbufErrors)[[:space:]]/p' /proc/net/snmp6
fi
printf '\n--- UDP receive buffer defaults and limits (bytes) ---\n'
for field in rmem_default rmem_max; do
  if [ -r "/proc/sys/net/core/$field" ]; then
    printf '%s=' "$field"
    cat "/proc/sys/net/core/$field"
  fi
done
""" + "python3 -c " + shlex.quote(self.udp_script) + ' "$pid"\n' \
      + "python3 -c " + shlex.quote(self.network_journal_script) + "\n" \
      + "python3 -c " + shlex.quote(self.journal_script) + "\n"
    object.__setattr__(self, "script", script)
    object.__setattr__(self, "command", "sh -c " + shlex.quote(script))


REMOTE = RemoteConfig()


class SSHResult(NamedTuple):
  returncode: int
  stdout: str
  stderr: str
  truncated: bool = False
  timed_out: bool = False


def _ipv4(value):
  return str(ipaddress.IPv4Address(value))


class USBOnlyLog(ValueError):
  """An explicitly USB-only log needs no Orange Pi connection."""


def resolve_host(c4_log, environ=None, deadline=None):
  environ = os.environ if environ is None else environ
  if environ.get("CLUSTER_PI_HOST"):
    return _ipv4(environ["CLUSTER_PI_HOST"]), "CLUSTER_PI_HOST"
  connected = get_connected_pi_ip()
  if connected is not None:
    return _ipv4(connected), "current connection"
  saw_usb = saw_network = False
  with Path(c4_log).open("rb") as file:
    file.seek(0, os.SEEK_END)
    position = file.tell()
    lower_bound = max(0, position - COLLECTION.max_c4_log_bytes)
    overlap = b""
    while position > lower_bound:
      if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError(f"Orange Pi diagnostics exceeded the {COLLECTION.timeout_s:g} second collection deadline")
      start = max(lower_bound, position - COLLECTION.c4_log_chunk_bytes)
      file.seek(start)
      chunk = file.read(position - start)
      text = (chunk + overlap).decode("utf-8", errors="replace")
      saw_usb |= EVIDENCE.usb.search(text) is not None
      saw_network |= EVIDENCE.network.search(text) is not None
      for match in reversed(list(EVIDENCE.peer_pattern.finditer(text))):
        try:
          return _ipv4(match.group(1)), "last peer in C4 log"
        except ValueError:
          continue
      overlap = chunk[:COLLECTION.c4_log_overlap_bytes]
      position = start
    if position == 0 and saw_usb and not saw_network:
      raise USBOnlyLog("C4 log contains only USB transport; Orange Pi diagnostics do not apply")
  raise ValueError("No Orange Pi address in current connection or C4 log; set CLUSTER_PI_HOST")


class _Capture:
  def __init__(self, limit):
    self.limit = limit
    self.data = bytearray()
    self.truncated = False

  def read(self, stream):
    while chunk := stream.read(4096):
      remaining = self.limit - len(self.data)
      self.data.extend(chunk[:max(0, remaining)])
      self.truncated |= len(chunk) > remaining
    stream.close()

  def text(self):
    return self.data.decode("utf-8", errors="replace")


def _run_ssh(command, environ, timeout, *, stdout_limit=COLLECTION.max_output_bytes, stderr_limit=COLLECTION.max_stderr_bytes):
  process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=environ, start_new_session=True)
  stdout, stderr = _Capture(stdout_limit), _Capture(stderr_limit)
  readers = [threading.Thread(target=capture.read, args=(stream,), daemon=True)
             for capture, stream in ((stdout, process.stdout), (stderr, process.stderr))]
  for reader in readers:
    reader.start()
  timed_out = False
  try:
    process.wait(timeout=timeout)
  except subprocess.TimeoutExpired:
    timed_out = True
    if os.name == "posix":
      try:
        os.killpg(process.pid, signal.SIGKILL)
      except ProcessLookupError:
        pass
    else:
      process.kill()
    process.wait(timeout=1.0)
  for reader in readers:
    reader.join(timeout=0.5)
  return SSHResult(process.returncode, stdout.text(), stderr.text(), stdout.truncated or stderr.truncated, timed_out)


def _run_local(command, environ, timeout):
  return _run_ssh(command, environ, timeout, stdout_limit=COLLECTION.max_local_command_bytes, stderr_limit=1024)


def _wifi_values(text, prefix=""):
  """Rebuild numeric fields only; never copy raw iw lines or peer identifiers."""
  patterns = [
    ("freq_mhz", r"freq:\s*(\d+(?:\.\d+)?)\s*$"),
    ("signal_dbm", r"signal:\s*(-?\d+)\s*(?:\[[^]]*\]\s*)?dBm\b"),
    ("signal_avg_dbm", r"signal avg:\s*(-?\d+)\s*(?:\[[^]]*\]\s*)?dBm\b"),
    ("rx_bitrate_mbps", r"rx bitrate:\s*(\d+(?:\.\d+)?)\s*MBit/s\b"),
    ("tx_bitrate_mbps", r"tx bitrate:\s*(\d+(?:\.\d+)?)\s*MBit/s\b"),
    ("expected_throughput_mbps", r"expected throughput:\s*(\d+(?:\.\d+)?)\s*Mbps\b"),
    ("inactive_ms", r"inactive time:\s*(\d+)\s*ms\b"),
  ]
  patterns += [(name.replace(" ", "_"), re.escape(name) + r":\s*(\d+)\s*$") for name in (
    "rx bytes", "rx packets", "tx bytes", "tx packets", "tx retries", "tx failed", "beacon loss", "beacon rx", "rx drop misc",
  )]
  values = {}
  for line in text.splitlines():
    for key, pattern in patterns:
      match = re.match(r"\s*" + pattern, line)
      if match:
        # Restrict numeric lengths as well as total output, even with bad drivers.
        value = match.group(1)
        if len(value) <= 24:
          values[prefix + key] = value
        break
  return [key + "=" + value for key, value in values.items()]


def collect_c4_wifi(host, environ, deadline, runner=None, sysfs_root=Path("/sys/class/net")):
  """Take a bounded local snapshot without SSID, MAC, IP or command stderr."""
  if sys.platform != "linux":
    return "status=unsupported_platform"
  runner = runner or _run_local
  local_deadline = min(deadline, time.monotonic() + COLLECTION.local_wifi_timeout_s)
  local_env = {"LC_ALL": "C", "PATH": environ.get("PATH", os.defpath)}
  rows = ["scope=collection_time; station peers are anonymous and may not be the Pi"]

  def run(command):
    remaining = local_deadline - time.monotonic()
    if remaining <= 0:
      rows.append("command_status=local_deadline")
      return None
    try:
      result = runner(command, local_env, min(0.4, remaining))
    except (OSError, ValueError, subprocess.SubprocessError):
      rows.append("command_status=unavailable")
      return None
    if result.timed_out:
      rows.append("command_status=timeout")
    elif result.returncode != 0:
      rows.append("command_status=unavailable")
    else:
      return result.stdout[:COLLECTION.max_local_command_bytes]
    return None

  def finish():
    return "\n".join(rows).encode("utf-8")[:COLLECTION.max_local_wifi_bytes].decode("utf-8", errors="ignore")

  ip = shutil.which("ip", path=local_env["PATH"])
  if ip is None:
    rows.append("status=route_tool_unavailable")
    return finish()
  route_text = run([ip, "-j", "route", "get", _ipv4(host)])
  try:
    routes = json.loads(route_text) if route_text else []
    interface = routes[0]["dev"]
    if not isinstance(interface, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,14}", interface) is None:
      raise ValueError("invalid route interface")
  except (ValueError, KeyError, IndexError, TypeError):
    rows.append("status=route_interface_unavailable")
    return finish()
  rows.append("route_interface=" + interface)
  iw = shutil.which("iw", path=local_env["PATH"])
  if iw is None:
    rows.append("iw_status=unavailable")
  else:
    power = run([iw, "dev", interface, "get", "power_save"])
    if power:
      match = re.fullmatch(r"\s*Power save:\s*(on|off)\s*", power)
      if match:
        rows.append("power_save=" + match.group(1))
    link = run([iw, "dev", interface, "link"])
    if link:
      rows += _wifi_values(link)
    info = run([iw, "dev", interface, "info"])
    if info:
      for line in info.splitlines():
        match = re.fullmatch(r"\s*type (managed|AP|P2P-client|P2P-GO|monitor|mesh point)\s*", line)
        if match:
          rows.append("interface_type=" + match.group(1))
        match = re.match(r"\s*channel \d+ \((\d{3,5}) MHz\)", line)
        if match:
          rows.append("channel_freq_mhz=" + match.group(1))
    stations = run([iw, "dev", interface, "station", "dump"])
    if stations:
      peers = re.split(r"(?m)^Station [^\n]*\n", stations)[1:]
      rows.append("anonymous_stations_observed=" + str(len(peers)))
      for index, peer in enumerate(peers[:2], 1):
        rows += _wifi_values(peer, prefix=f"station_{index}_")
      if len(peers) > 2:
        rows.append("additional_stations_omitted=1")
  # Fixed counter paths and validated interface names prevent path traversal.
  for counter in ("rx_bytes", "rx_packets", "rx_errors", "rx_dropped", "tx_bytes", "tx_packets", "tx_errors", "tx_dropped"):
    if time.monotonic() >= local_deadline:
      rows.append("counter_status=local_deadline")
      break
    try:
      with (Path(sysfs_root) / interface / "statistics" / counter).open("r", encoding="ascii") as file:
        value = file.read(32).strip()
      if re.fullmatch(r"[0-9]{1,24}", value):
        rows.append("interface_" + counter + "=" + value)
    except (OSError, UnicodeError):
      pass
  return finish()


def _write_report(output, content):
  output = Path(output)
  temporary = None
  try:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=output.parent,
                                     prefix=f".{output.name}.", delete=False) as file:
      temporary = Path(file.name)
      file.write(content)
    os.replace(temporary, output)
  finally:
    if temporary is not None:
      temporary.unlink(missing_ok=True)


def _interrupted_output(text, password, limit):
  if password:
    text = text.replace(password, "<redacted>")
  encoded = text.encode("utf-8")
  if len(encoded) <= limit:
    return text
  return encoded[:limit].decode("utf-8", errors="ignore") + "\n[INTERRUPTED OUTPUT TRUNCATED]"


def collect_pi_log(c4_log, output, environ=None, runner=None):
  """Always write a sidecar, including connection/permission failure details."""
  environ = dict(os.environ if environ is None else environ)
  runner = runner or _run_ssh
  started = time.monotonic()
  deadline = started + COLLECTION.timeout_s
  report = ["=== Orange Pi cluster diagnostics ===",
            "C4 collection UTC: " + datetime.now(UTC).isoformat(),
            "C4 monotonic uptime: " + f"{started:.3f}s",
            "C4 log: " + Path(c4_log).name]
  password = environ.get("CLUSTER_PI_PASSWORD", "orangepi")
  def save_progress():
    content = "\n".join(report + ["Collection status: collecting",
                                     "Failure: collection did not complete if this status remains."]) + "\n"
    if password:
      content = content.replace(password, "<redacted>")
    _write_report(output, content)

  # Atomic progress survives UI/process termination; final output replaces it.
  save_progress()
  result = None
  success = False
  skipped = False
  failure = None
  try:
    host, source = resolve_host(c4_log, environ, deadline=deadline)
    report += ["Pi address: " + host, "Address source: " + source]
    report += ["\n--- C4 Wi-Fi snapshot (no SSID/profile/MAC) ---", collect_c4_wifi(host, environ, deadline)]
    save_progress()
    user = environ.get("CLUSTER_PI_USER", "root")
    if re.fullmatch(r"[a-z_][a-z0-9_-]*\$?", user) is None:
      raise ValueError("Invalid CLUSTER_PI_USER")
    ssh = shutil.which("ssh")
    if ssh is None:
      raise OSError("OpenSSH client is unavailable on C4")
    identity = environ.get("CLUSTER_PI_IDENTITY")
    if identity and not Path(identity).is_file():
      raise ValueError("CLUSTER_PI_IDENTITY is not an existing key file")
    with tempfile.TemporaryDirectory(prefix="cluster-pi-log.") as directory:
      askpass = Path(directory) / "askpass"
      askpass.write_text(REMOTE.askpass_script, encoding="utf-8", newline="\n")
      askpass.chmod(0o700)
      ssh_env = {**environ, "CLUSTER_PI_PASSWORD": password, "SSH_ASKPASS": str(askpass),
                 "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": environ.get("DISPLAY") or ":0", "LC_ALL": "C"}
      port, retried_remote, remote_started = 9122, False, False
      while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
          raise TimeoutError(f"Orange Pi diagnostics exceeded the {COLLECTION.timeout_s:g} second collection deadline")
        command = [ssh, "-T", "-p", str(port), "-l", user,
                   "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=8",
                   "-o", "ConnectionAttempts=1", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=1",
                   "-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1", "-o", "LogLevel=ERROR"]
        if identity:
          command += ["-i", str(Path(identity).resolve())]
        command += [host, REMOTE.command]
        result = runner(command, ssh_env, remaining)
        report.append(f"SSH attempt: port={port} exit={result.returncode}")
        # The remote command's first stdout marker proves that authentication
        # and command startup succeeded. A later SSH exit 255 may be a brief
        # link interruption, including the empty-stderr failure seen on Nov 12.
        remote_started |= result.stdout.lstrip("\r\n").startswith(REMOTE.started_marker)
        if (remote_started and not retried_remote and result.returncode == 255 and not result.timed_out
            and not EVIDENCE.auth_errors.search(result.stderr)):
          retried_remote = True
          report.append(f"Remote diagnostics interrupted; retrying same port {port} once within collection deadline")
          if result.stdout:
            report += ["\n--- Interrupted remote diagnostics (separate attempt) ---",
                       _interrupted_output(result.stdout, password, COLLECTION.max_interrupted_output_bytes)]
          if result.stderr:
            report += ["\n--- Interrupted SSH diagnostics stderr ---",
                       _interrupted_output(result.stderr, password, COLLECTION.max_stderr_bytes)]
          save_progress()
          continue
        if (port == 9122 and not remote_started and result.returncode == 255 and not result.timed_out
            and not EVIDENCE.auth_errors.search(result.stderr) and (transport_error := EVIDENCE.transport_errors.search(result.stderr))):
          report.append("SSH transport error (port 9122): " + _interrupted_output(transport_error[0], password, COLLECTION.max_stderr_bytes))
          report.append("Port 9122 unavailable; retrying port 22")
          save_progress()
          result = None
          port = 22
          continue
        success = result.returncode == 0 and not result.timed_out
        if not success:
          failure = ("SSH/remote command exceeded collection deadline" if result.timed_out
                     else f"SSH/remote diagnostics failed (exit {result.returncode})")
        break
  except USBOnlyLog as error:
    skipped = success = True
    report.append("Skip reason: " + str(error))
  except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as error:
    failure = str(error)
  status = "skipped" if skipped else "ok" if success else "failed"
  report += [f"Collection status: {status}",
             f"Collection elapsed: {time.monotonic() - started:.2f}s"]
  if failure:
    report.append("Failure: " + failure)
  if result is not None:
    if result.stderr:
      report += ["\n--- SSH/remote diagnostics stderr ---", result.stderr]
    if result.stdout:
      report += ["\n--- Orange Pi diagnostics ---", result.stdout]
    if result.truncated:
      report.append("[OUTPUT TRUNCATED: collection output exceeded its byte limit]")
  content = "\n".join(report) + "\n"
  if password:
    content = content.replace(password, "<redacted>")
  encoded = content.encode("utf-8")
  if len(encoded) > COLLECTION.max_output_bytes:
    marker = b"\n[OUTPUT TRUNCATED: report exceeded its byte limit]\n"
    content = encoded[:COLLECTION.max_output_bytes - len(marker)].decode("utf-8", errors="ignore") + marker.decode()
  _write_report(output, content)
  return success


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--c4-log", type=Path, required=True)
  parser.add_argument("--output", type=Path, required=True)
  args = parser.parse_args()
  return 0 if collect_pi_log(args.c4_log, args.output) else 1


if __name__ == "__main__":
  raise SystemExit(main())

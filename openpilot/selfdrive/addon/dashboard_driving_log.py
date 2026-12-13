from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from heapq import heappush, heappushpop, nlargest
from io import BytesIO
import json
import os
from pathlib import Path
import re


MAX_SOURCE_BYTES = 2 * 1024**2
MAX_SWAGLOG_FILES = 180
MAX_SWAGLOG_BYTES = 12 * 1024**2
MAX_ENTRIES = 3000
MAX_PRIORITIZED_LAG_ENTRIES = 32
MAX_PRIORITIZED_CAN_ENTRIES = 32
MAX_PRIORITIZED_PANDA_ENTRIES = 32
MAX_PRIORITIZED_SPI_LOCK_ENTRIES = 16
MAX_PRIORITIZED_MISMATCH_ENTRIES = 8
MAX_OUTPUT_BYTES = 1024**2

_TEXT_SOURCES = {
  'NAVI': ('navi_debug.log',),
  'NAVI_TBT': ('navi_tbt_debug.log',),
  'CRUISE': ('cruise_debug.log',),
  'TRAFFIC': ('traffic_debug.log', 'traffic_debug.log.1', 'traffic_debug.log.2'),
}
_TEXT_LINE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) (\[[A-Z]+\] )(.*)$')
_SWAGLOG_NAME = re.compile(r'swaglog\.([0-9]+)')
_LAG_EVENT = 'selfdrived.lagging'
_LAG_FIELDS = frozenset({
  'loop_avg_ms', 'cpu_usage_percent', 'cpu_sample_age_ms',
  'car_state_receive_max_ms', 'processing_max_ms', 'car_state_timeouts',
  'card_lag_ms', 'card_lag_max_ms', 'car_state_publish_gap_max_ms', 'car_state_delivery_max_ms',
  'brake_pressed_at_receive_max', 'gas_pressed_at_receive_max', 'longitudinal_accel_at_receive_max',
  'brake_pressed', 'longitudinal_accel', 'can_valid', 'can_timeout', 'active_events',
})
_CAN_EVENT = 'card.can_fault'
_MISMATCH_EVENT = 'selfdrived.controls_mismatch'
_MISMATCH_FIELDS = frozenset({
  'panda_index', 'car_flags', 'panda_state_mono_ns', 'enabled', 'config_mismatch', 'mismatch_counter',
  'expected_model', 'expected_param', 'expected_alt', 'actual_model', 'actual_param', 'actual_alt',
  'controls_allowed', 'rx_checks_invalid', 'tx_blocked', 'heartbeat_lost', 'panda_faults',
})
_CAN_FIELDS = frozenset({
  'phase', 'boot_ns', 'duration_ms', 'can_valid', 'can_bus_timeout', 'radar_can_error',
  'receive_timeout', 'receive_timeout_count', 'can_batches', 'last_can_age_ms', 'parsers',
  'fault_start_boot_ns', 'steer_fault_temporary', 'steer_fault_boot_ns', 'motion_before_fault', 'motion_at_report',
  'control_edges', 'motion_at_steer_fault', 'steer_clear_boot_ns',
})
_CONTROL_FIELDS = frozenset({'can_boot_ns', 'cruise_available', 'cruise_enabled', 'brake', 'steer_fault_temporary', 'button', 'pressed'})
_MOTION_AT_REPORT_FIELDS = frozenset({
  'can_boot_ns', 'speed_kph', 'accel_mps2', 'steering_deg', 'steering_rate_dps', 'steering_torque',
  'brake', 'gas', 'steering_pressed', 'left_blinker', 'right_blinker', 'cruise_enabled', 'gear',
  'mdps_bus', 'mdps_boot_ns', 'mdps_lka_toi_fail', 'mdps_adas_aci_fault_lv2',
})
_PANDA_EVENT = 'pandad.can_diagnostic'
_SPI_LOCK_EVENT = 'pandad.spi_lock'
_SPI_LOCK_SUMMARY = 'SPI: lock diagnostic'
_BOOT_SECONDS = r'[0-9]{1,11}\.[0-9]{3}'
_ELAPSED_MS = r'[0-9]{1,14}\.[0-9]'
_COUNT = r'[0-9]{1,10}'
_SPI_OP = r'(?:bulk_read|bulk_write|control_read|control_write)'
_HEX_BYTE = r'0x[0-9a-f]{2}'
_PANDA_SUMMARIES = {
  ('spi.cc', _SPI_LOCK_SUMMARY): re.compile(
    rf'{_SPI_LOCK_SUMMARY} \| mono={_BOOT_SECONDS} \| start_mono={_BOOT_SECONDS}'
    + rf' \| op={_SPI_OP} \| endpoint={_HEX_BYTE} \| request={_HEX_BYTE}'
    + rf' \| mutex_ms=(?P<mutex>{_ELAPSED_MS}) \| flock_ms=(?P<flock>{_ELAPSED_MS}) \| hold_ms=(?P<hold>{_ELAPSED_MS})'
    + rf' \| observed=[01] \| owners={_COUNT} \| busy_ms={_ELAPSED_MS}'
    + rf' \| longest_op=(?:none|{_SPI_OP}) \| longest_endpoint={_HEX_BYTE} \| longest_request={_HEX_BYTE} \| longest_ms={_ELAPSED_MS}'
    + rf' \| bulk_read_ms={_ELAPSED_MS} \| bulk_write_ms={_ELAPSED_MS} \| control_read_ms={_ELAPSED_MS} \| control_write_ms={_ELAPSED_MS}'
  ),
  ('spi.cc', 'SPI: CAN TX diagnostic'): re.compile(
    rf'SPI: CAN TX diagnostic \| mono={_BOOT_SECONDS} \| first_mono={_BOOT_SECONDS} \| first_nack_mono={_BOOT_SECONDS}'
    + rf' \| acknowledged={_COUNT} \| expired={_COUNT} \| failed={_COUNT} \| nacks={_COUNT} \| silent={_COUNT}'
    + rf' \| uncertain={_COUNT} \| max_elapsed_ms={_ELAPSED_MS} \| max_lock_wait_ms={_ELAPSED_MS}'
  ),
  ('pandad.cc', 'sendcan queue diagnostic'): re.compile(
    rf'sendcan queue diagnostic \| mono={_BOOT_SECONDS} \| stale={_COUNT} \| future={_COUNT}'
    + rf' \| max_stale_age_ms={_ELAPSED_MS} \| max_future_ms={_ELAPSED_MS}'
  ),
  ('pandad.cc', 'CAN RX publish gap'): re.compile(
    rf'CAN RX publish gap \| mono={_BOOT_SECONDS} \| count={_COUNT} \| max_gap_ms={_ELAPSED_MS}'
    + rf' \| rx_ms={_ELAPSED_MS} \| publish_ms={_ELAPSED_MS} \| work_ms={_ELAPSED_MS} \| wait_ms={_ELAPSED_MS}'
    + rf' \| frames={_COUNT} \| valid=[01]'
  ),
}
_SWAGLOG_EVENTS = {
  _LAG_EVENT: ('[SELFDRIVED] [INFO]', _LAG_FIELDS),
  _CAN_EVENT: ('[CARD] [ERROR]', _CAN_FIELDS),
  _MISMATCH_EVENT: ('[SELFDRIVED] [ERROR]', _MISMATCH_FIELDS),
}


@dataclass(frozen=True)
class DrivingLogSnapshot:
  text: str
  entry_count: int


def _read_chunks(paths: Sequence[Path], byte_limit: int) -> list[bytes]:
  """Read recent bytes from newest to oldest and keep complete lines only."""
  chunks = []
  seen = set()
  for path in paths:
    if byte_limit <= 0:
      break
    try:
      # Use the same current TBT file as the standalone upload attachment.
      if not path.is_file() or (path.name == 'navi_tbt_debug.log' and path.is_symlink()):
        continue
      with path.open('rb') as log:
        stat = os.fstat(log.fileno())
        identity = (stat.st_dev, stat.st_ino)
        if stat.st_ino and identity in seen:
          continue  # The active file can move to a rotation name during this read.
        start = max(0, stat.st_size - byte_limit)
        if start:
          log.seek(start - 1)
          starts_with_partial_line = log.read(1) != b'\n'
        else:
          starts_with_partial_line = False
        data = log.read(stat.st_size - start)
        seen.add(identity)
    except OSError:
      continue

    byte_limit -= len(data)
    if starts_with_partial_line:
      data = data.partition(b'\n')[2]
    chunks.append(data[:data.rfind(b'\n') + 1])

  return chunks


def _text_entries(data: bytes, source: str) -> Iterator[tuple[str, str]]:
  timestamp = ''
  lines: list[str] = []
  for raw in BytesIO(data):
    line = raw.decode('utf-8', errors='replace').rstrip('\r\n')
    match = _TEXT_LINE.fullmatch(line)
    if match is None:
      if line.startswith('===') and 'Session Started' in line:
        if lines:
          yield timestamp, '\n'.join(lines)
          lines = []
      elif lines:
        lines.append(line)
      continue

    if lines:
      yield timestamp, '\n'.join(lines)
      lines = []

    timestamp, level, message = match.groups()
    if message.startswith('===') and 'Session Started' in message:
      continue
    try:
      datetime.fromisoformat(timestamp)
    except ValueError:
      continue
    lines = [f'{timestamp} [{source}] {level}{message}']

  if lines:
    yield timestamp, '\n'.join(lines)


def _swaglog_paths(path: Path) -> list[Path]:
  try:
    indexed = [(int(match[1]), file) for file in path.iterdir() if (match := _SWAGLOG_NAME.fullmatch(file.name))]
  except OSError:
    return []
  indexed.sort(reverse=True)
  return [file for _, file in indexed[:MAX_SWAGLOG_FILES]]


def _swaglog_entries(data: bytes) -> Iterator[tuple[str, str, str, float]]:
  for raw in BytesIO(data):
    if not (b'selfdrived.lagging' in raw or b'selfdrived.controls_mismatch' in raw or b'card.can_fault' in raw
            or b'SPI: CAN TX diagnostic' in raw or b'SPI: lock diagnostic' in raw
            or b'sendcan queue diagnostic' in raw or b'CAN RX publish gap' in raw):
      continue
    try:
      record = json.loads(raw)
    except (ValueError, RecursionError):
      continue
    if not isinstance(record, dict):
      continue
    msg = record.get('msg', record.get('msg$s'))
    priority_ms = 0.0
    if isinstance(msg, dict):
      event = msg.get('event$s', msg.get('event'))
      if not isinstance(event, str) or event not in _SWAGLOG_EVENTS:
        continue
      label, allowed_fields = _SWAGLOG_EVENTS[event]
      fields = {name: value for key, value in msg.items() if (name := key.split('$', 1)[0]) in allowed_fields}
      for field in ('motion_at_report', 'motion_at_steer_fault'):
        if isinstance(motion := fields.get(field), dict):
          fields[field] = {name: value for key, value in motion.items() if (name := key.split('$', 1)[0]) in _MOTION_AT_REPORT_FIELDS}
      if isinstance(edges := fields.pop('control_edges', None), list):
        fields['control_edges'] = [{name: value for key, value in edge.items() if (name := key.split('$', 1)[0]) in _CONTROL_FIELDS}
                                   for edge in edges if isinstance(edge, dict)]
      message = f'{event} {json.dumps(fields, separators=(",", ":"))}'
    elif isinstance(msg, str) and record.get('levelnum') == 40:
      filename = record.get('filename')
      summary = msg.partition(' | ')[0]
      pattern = _PANDA_SUMMARIES.get((Path(filename).name, summary)) if isinstance(filename, str) else None
      # Match the complete native summary so raw CAN payloads and unrelated
      # errors from the same source files cannot pass into the driving export.
      if pattern is None or (match := pattern.fullmatch(msg)) is None:
        continue
      event = _SPI_LOCK_EVENT if summary == _SPI_LOCK_SUMMARY else _PANDA_EVENT
      if event == _SPI_LOCK_EVENT:
        priority_ms = max(float(match[name]) for name in ('mutex', 'flock', 'hold'))
      label, message = '[PANDAD] [ERROR]', msg
    else:
      continue
    created = record.get('created')
    if type(created) not in (int, float):
      continue
    try:
      timestamp = datetime.fromtimestamp(created).isoformat(sep=' ', timespec='milliseconds')
    except (OverflowError, OSError, ValueError):
      continue

    yield event, timestamp, f'{timestamp} {label} {message}', priority_ms


def read_driving_log(log_dir: Path, swaglog_dir: Path) -> DrivingLogSnapshot:
  notes = [
    '# Driving diagnostics timeline (device local time)',
    f'# Text sources: latest {MAX_SOURCE_BYTES:,} bytes each across available files (traffic .log, .1 and .2).',
    f'# Swaglog scan: newest {MAX_SWAGLOG_FILES} rotations, up to {MAX_SWAGLOG_BYTES:,} bytes.',
    f'# Output: up to {MAX_ENTRIES:,} entries and {MAX_OUTPUT_BYTES:,} UTF-8 bytes.',
    (f'# Priority limits: {MAX_PRIORITIZED_LAG_ENTRIES} lag, {MAX_PRIORITIZED_CAN_ENTRIES} CAN fault, '
     + f'{MAX_PRIORITIZED_PANDA_ENTRIES} Panda RX/TX, {MAX_PRIORITIZED_SPI_LOCK_ENTRIES} SPI lock, '
     + f'{MAX_PRIORITIZED_MISMATCH_ENTRIES} controls mismatch.'),
  ]

  def text_entries():
    for source, filenames in _TEXT_SOURCES.items():
      chunks = _read_chunks([log_dir / name for name in filenames], MAX_SOURCE_BYTES)
      found = False
      for data in reversed(chunks):
        for entry in _text_entries(data, source):
          found = True
          yield entry
      if not found:
        notes.append(f'# {source}: ' + ('no complete entries' if chunks else 'missing or unreadable'))

  def swaglog_entries():
    chunks = _read_chunks(_swaglog_paths(swaglog_dir), MAX_SWAGLOG_BYTES)
    found_lag = False
    for data in reversed(chunks):
      for entry in _swaglog_entries(data):
        found_lag |= entry[0] == _LAG_EVENT
        yield entry
    if not found_lag:
      notes.append('# SELFDRIVED: ' + ('no lag entries in scanned files' if chunks else 'swaglog missing or unreadable'))

  def ranked_entries():
    for i, (stamp, text) in enumerate(text_entries()):
      yield False, stamp, False, i, text

    # Preserve the longest SPI stalls even if brief contention continues later in the drive.
    # Each other event type retains its most recent entries.
    priority_limits = {
      _LAG_EVENT: MAX_PRIORITIZED_LAG_ENTRIES,
      _CAN_EVENT: MAX_PRIORITIZED_CAN_ENTRIES,
      _PANDA_EVENT: MAX_PRIORITIZED_PANDA_ENTRIES,
      _SPI_LOCK_EVENT: MAX_PRIORITIZED_SPI_LOCK_ENTRIES,
      _MISMATCH_EVENT: MAX_PRIORITIZED_MISMATCH_ENTRIES,
    }
    retained = {event: [] for event in priority_limits}
    for i, (event, stamp, text, priority_ms) in enumerate(swaglog_entries()):
      entries = retained[event]
      entry = (priority_ms, stamp, i, text)
      if len(entries) < priority_limits[event]:
        heappush(entries, entry)
      else:
        _, stamp, index, text = heappushpop(entries, entry)
        yield False, stamp, True, index, text
    for entries in retained.values():
      for _, stamp, i, text in entries:
        yield True, stamp, True, i, text

  newest = nlargest(MAX_ENTRIES, ranked_entries())
  header = '\n'.join(notes) + '\n\n'
  body_budget = MAX_OUTPUT_BYTES - len(header.encode('utf-8'))
  available = body_budget
  selected = []
  for priority, stamp, from_swaglog, i, text in newest:
    size = len(text.encode('utf-8')) + 1
    if size > body_budget:
      continue
    if size > available:
      if priority:
        continue  # Try the remaining diagnostics and recent driving records.
      break
    available -= size
    selected.append((stamp, from_swaglog, i, text))

  return DrivingLogSnapshot(header + ''.join(text + '\n' for _, _, _, text in sorted(selected)), len(selected))


if __name__ == '__main__':
  import argparse
  import sys

  parser = argparse.ArgumentParser(description='Export the merged driving diagnostics log.')
  parser.add_argument('log_dir', type=Path)
  args = parser.parse_args()
  sys.stdout.buffer.write(read_driving_log(args.log_dir, args.log_dir).text.encode('utf-8'))

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from heapq import heappop, heappush, heappushpop, nlargest
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from types import MappingProxyType

if not __package__:  # scripts/log_upload.sh runs this file directly.
  sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from openpilot.selfdrive.addon.cluster.camera_metrics import CameraSummary


@dataclass(frozen=True, slots=True)
class ExportConfig:
  max_source_bytes: int = 2 * 1024**2
  max_swaglog_files: int = 180
  max_swaglog_bytes: int = 12 * 1024**2
  max_entries: int = 3000
  max_output_bytes: int = 1024**2


EXPORT = ExportConfig()


@dataclass(frozen=True, slots=True)
class PriorityConfig:
  lag: int = 32
  can: int = 32
  panda: int = 32
  spi_lock: int = 16
  tiles: int = 2
  map_inputs: int = 4
  atc: int = 16
  cluster_alerts: int = 6
  mismatch: int = 8


PRIORITY = PriorityConfig()


@dataclass(frozen=True, slots=True)
class EventConfig:
  lag: str = 'selfdrived.lagging'
  can: str = 'card.can_fault'
  panda: str = 'pandad.can_diagnostic'
  spi_lock: str = 'pandad.spi_lock'
  tiles: str = 'mapsd.tiles_unavailable'
  map_inputs: str = 'mapsd.input_status'
  atc: str = 'modeld.atc_status'
  mismatch: str = 'selfdrived.controls_mismatch'


EVENT = EventConfig()


@dataclass(frozen=True, slots=True)
class FieldsConfig:
  atc: frozenset[str] = frozenset({
    'state', 'reason', 'navigation', 'noo', 'requested', 'model', 'prep', 'available', 'armed', 'active', 'valid',
    'prep_source', 'prep_error', 'prep_code', 'prep_retry',
    'map', 'command', 'direction', 'desire', 'lat_active', 'rear', 'signals', 'signal_active', 'signal_sync', 'signal_block', 'lamp', 'ended',
    'tbt', 'tbt_source', 'tbt_turn', 'turn_limit_kph',
    'brake_pressed', 'gas_pressed', 'steering_pressed', 'blinker_stalk', 'cancel_button', 'cruise_cancel',
  })
  tiles: frozenset[str] = frozenset({'stage', 'reason', 'http_status', 'retry_seconds'})
  map_inputs: frozenset[str] = frozenset({
    'gps_fix', 'route', 'rendered', 'source', 'reason', 'satellites', 'first_fix_s', 'position', 'gps_state', 'vehicle_state',
  })
  lag: frozenset[str] = frozenset({
    'loop_avg_ms', 'cpu_usage_percent', 'cpu_sample_age_ms',
    'car_state_receive_max_ms', 'processing_max_ms', 'car_state_timeouts',
    'card_lag_ms', 'card_lag_max_ms', 'car_state_publish_gap_max_ms', 'car_state_delivery_max_ms',
    'brake_pressed_at_receive_max', 'gas_pressed_at_receive_max', 'longitudinal_accel_at_receive_max',
    'brake_pressed', 'longitudinal_accel', 'can_valid', 'can_timeout', 'active_events',
  })
  mismatch: frozenset[str] = frozenset({
    'panda_index', 'car_flags', 'panda_state_mono_ns', 'enabled', 'config_mismatch', 'mismatch_counter',
    'expected_model', 'expected_param', 'expected_alt', 'actual_model', 'actual_param', 'actual_alt',
    'controls_allowed', 'rx_checks_invalid', 'tx_blocked', 'heartbeat_lost', 'panda_faults',
  })
  can: frozenset[str] = frozenset({
    'phase', 'boot_ns', 'duration_ms', 'can_valid', 'can_bus_timeout', 'radar_can_error',
    'receive_timeout', 'receive_timeout_count', 'can_batches', 'last_can_age_ms', 'parsers',
    'fault_start_boot_ns', 'steer_fault_temporary', 'steer_fault_boot_ns', 'motion_before_fault', 'motion_at_report',
    'control_edges', 'motion_at_steer_fault', 'steer_clear_boot_ns',
  })
  control: frozenset[str] = frozenset({'can_boot_ns', 'cruise_available', 'cruise_enabled', 'brake', 'steer_fault_temporary', 'button', 'pressed'})
  motion: frozenset[str] = frozenset({
    'can_boot_ns', 'speed_kph', 'accel_mps2', 'steering_deg', 'steering_rate_dps', 'steering_torque',
    'brake', 'gas', 'steering_pressed', 'left_blinker', 'right_blinker', 'cruise_enabled', 'gear',
    'mdps_bus', 'mdps_boot_ns', 'mdps_lka_toi_fail', 'mdps_adas_aci_fault_lv2', 'mdps_warning_lamp', 'mdps_adas_active_lv2',
    'control_mono_ns', 'control_enabled', 'requested_angle_deg', 'lat_active', 'panda_index', 'panda_mono_ns',
    'tx_buffer_overflow', 'rx_buffer_overflow',
    'safety_tx_blocked', 'spi_error_count',
  })


FIELDS = FieldsConfig()


@dataclass(frozen=True, slots=True)
class PandaConfig:
  spi_lock_summary: str = 'SPI: lock diagnostic'
  boot_seconds: str = r'[0-9]{1,11}\.[0-9]{3}'
  elapsed_ms: str = r'[0-9]{1,14}\.[0-9]'
  count: str = r'[0-9]{1,10}'
  spi_op: str = r'(?:bulk_read|bulk_write|control_read|control_write)'
  hex_byte: str = r'0x[0-9a-f]{2}'
  summaries: Mapping[tuple[str, str], re.Pattern[str]] = field(init=False)

  def __post_init__(self):
    object.__setattr__(self, "summaries", MappingProxyType({
      ('spi.cc', self.spi_lock_summary): re.compile(
        rf'{self.spi_lock_summary} \| mono={self.boot_seconds} \| start_mono={self.boot_seconds}'
        + rf' \| op={self.spi_op} \| endpoint={self.hex_byte} \| request={self.hex_byte}'
        + rf' \| mutex_ms=(?P<mutex>{self.elapsed_ms}) \| flock_ms=(?P<flock>{self.elapsed_ms}) \| hold_ms=(?P<hold>{self.elapsed_ms})'
        + rf' \| observed=[01] \| owners={self.count} \| busy_ms={self.elapsed_ms}'
        + rf' \| longest_op=(?:none|{self.spi_op}) \| longest_endpoint={self.hex_byte} \| longest_request={self.hex_byte} \| longest_ms={self.elapsed_ms}'
        + rf' \| bulk_read_ms={self.elapsed_ms} \| bulk_write_ms={self.elapsed_ms} \| control_read_ms={self.elapsed_ms} \| control_write_ms={self.elapsed_ms}'
      ),
      ('spi.cc', 'SPI: CAN TX diagnostic'): re.compile(
        rf'SPI: CAN TX diagnostic \| mono={self.boot_seconds} \| first_mono={self.boot_seconds} \| first_nack_mono={self.boot_seconds}'
        + rf' \| acknowledged={self.count} \| expired={self.count} \| failed={self.count} \| nacks={self.count} \| silent={self.count}'
        + rf' \| uncertain={self.count} \| max_elapsed_ms={self.elapsed_ms} \| max_lock_wait_ms={self.elapsed_ms}'
      ),
      ('pandad.cc', 'sendcan queue diagnostic'): re.compile(
        rf'sendcan queue diagnostic \| mono={self.boot_seconds} \| stale={self.count} \| future={self.count}'
        + rf' \| max_stale_age_ms={self.elapsed_ms} \| max_future_ms={self.elapsed_ms}'
      ),
      ('pandad.cc', 'CAN RX publish gap'): re.compile(
        rf'CAN RX publish gap \| mono={self.boot_seconds} \| count={self.count} \| max_gap_ms={self.elapsed_ms}'
        + rf' \| rx_ms={self.elapsed_ms} \| publish_ms={self.elapsed_ms} \| work_ms={self.elapsed_ms} \| wait_ms={self.elapsed_ms}'
        + rf' \| frames={self.count} \| valid=[01]'
      ),
    }))


PANDA = PandaConfig()


@dataclass(frozen=True, slots=True)
class LogConfig:
  text_sources: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({
    'NAVI': ('navi_debug.log',),
    'NAVI_TBT': ('navi_tbt_debug.log',),
    'CRUISE': ('cruise_debug.log',),
    'TRAFFIC': ('traffic_debug.log', 'traffic_debug.log.1', 'traffic_debug.log.2'),
  }))
  text_line: re.Pattern[str] = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) (\[[A-Z]+\] )(.*)$')
  swaglog_name: re.Pattern[str] = re.compile(r'swaglog\.([0-9]+)')
  swaglog_events: Mapping[str, tuple[str, frozenset[str]]] = field(default_factory=lambda: MappingProxyType({
    EVENT.atc: ('[ATC] [INFO]', FIELDS.atc),
    EVENT.tiles: ('[MAPSD] [ERROR]', FIELDS.tiles),
    EVENT.map_inputs: ('[MAPSD] [INFO]', FIELDS.map_inputs),
    EVENT.lag: ('[SELFDRIVED] [INFO]', FIELDS.lag),
    EVENT.can: ('[CARD] [ERROR]', FIELDS.can),
    EVENT.mismatch: ('[SELFDRIVED] [ERROR]', FIELDS.mismatch),
  }))


LOG = LogConfig()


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
    match = LOG.text_line.fullmatch(line)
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
    indexed = [(int(match[1]), file) for file in path.iterdir() if (match := LOG.swaglog_name.fullmatch(file.name))]
  except OSError:
    return []
  indexed.sort(reverse=True)
  return [file for _, file in indexed[:EXPORT.max_swaglog_files]]


def _swaglog_entries(data: bytes, camera: CameraSummary) -> Iterator[tuple[str, str, str, float]]:
  for raw in BytesIO(data):
    if not (b'selfdrived.lagging' in raw or b'selfdrived.controls_mismatch' in raw or b'card.can_fault' in raw or b'mapsd.tiles_unavailable' in raw
            or b'modeld.atc_status' in raw or b'mapsd.input_status' in raw or b'SPI: CAN TX diagnostic' in raw or b'SPI: lock diagnostic' in raw
            or b'sendcan queue diagnostic' in raw or b'CAN RX publish gap' in raw or b'[CLUSTER_H264_' in raw):
      continue
    try:
      record = json.loads(raw)
    except (ValueError, RecursionError):
      continue
    if not isinstance(record, dict):
      continue
    created = record.get('created')
    if type(created) not in (int, float):
      continue
    try:
      timestamp = datetime.fromtimestamp(created).isoformat(sep=' ', timespec='milliseconds')
    except (OverflowError, OSError, ValueError):
      continue
    msg = record.get('msg', record.get('msg$s'))
    priority_ms = 0.0
    if isinstance(msg, dict):
      event = msg.get('event$s', msg.get('event'))
      if not isinstance(event, str) or event not in LOG.swaglog_events:
        continue
      label, allowed_fields = LOG.swaglog_events[event]
      fields = {name: value for key, value in msg.items() if (name := key.split('$', 1)[0]) in allowed_fields}
      if event == EVENT.atc:
        if 'prep_source' in fields and fields['prep_source'] not in ('local', 'saved', 'previous', 'onnx'):
          continue
        if 'prep_error' in fields and fields['prep_error'] not in (
          'usb', 'timeout', 'memory', 'space', 'signal', 'exit', 'assertion', 'io', 'invalid', 'runtime',
        ):
          continue
        if 'tbt' in fields and fields['tbt'] not in ('inactive', 'stale', 'route_mismatch', 'invalid_distance', 'unprotected', 'supported', 'unsupported'):
          continue
        if 'signal_block' in fields and fields['signal_block'] not in ('none', 'restoring', 'timeout', 'rejected', 'failed'):
          continue
        if 'state' not in fields or any(
          not (isinstance(value, str) and re.fullmatch('[a-z_]{1,24}', value))
          if key in ('state', 'reason', 'model', 'prep', 'tbt', 'signal_block', 'prep_source', 'prep_error')
          else not (type(value) in (bool, int) and 0 <= value <= 255) for key, value in fields.items()
        ):
          continue
        # Keep lamp/turn transitions first, then approach caps ahead of idle heartbeats.
        transition = (fields.get('direction') or fields.get('ended') or fields.get('signal_block') in ('timeout', 'rejected')
                      or fields.get('reason') == 'spas_failed')
        priority_ms = 2. if transition else float(bool(fields.get('turn_limit_kph')))
      if event == EVENT.map_inputs:
        if not all(type(fields.get(k)) is bool for k in ('gps_fix', 'route', 'rendered')) or fields.get('source', 'none') not in ('none', 'osm', 'remote'):
          continue
        if 'reason' in fields and fields['reason'] not in (
          'ready', 'no_gps', 'no_fix', 'no_route', 'invalid_fix', 'poor_accuracy', 'off_route', 'no_roads', 'retry', 'tile_error', 'render_error',
        ):
          continue
        if 'position' in fields and fields['position'] not in ('none', 'c4', 'vehicle'):
          continue
        if 'gps_state' in fields and fields['gps_state'] not in ('ready', 'no_gps', 'no_fix', 'invalid_fix', 'poor_accuracy'):
          continue
        if 'vehicle_state' in fields and fields['vehicle_state'] not in (
          'absent', 'stale', 'checking', 'ready', 'invalid', 'discontinuity', 'frozen', 'jump', 'canError',
        ):
          continue
        if 'satellites' in fields and (type(fields['satellites']) is not int or not 0 <= fields['satellites'] <= 127):
          continue
        if (wait := fields.get('first_fix_s')) is not None and (type(wait) is not int or not 0 <= wait <= 86400):
          continue
      if event == EVENT.tiles:
        # Never copy a URL, exception string or server response into the upload.
        if (fields.get('stage') not in ('token', 'metadata', 'range', 'osm')
            or fields.get('reason') not in ('http', 'tls', 'timeout', 'connection', 'unavailable', 'invalid_response')
            or type(fields.get('retry_seconds')) is not int
            or (fields.get('http_status') is not None and type(fields['http_status']) is not int)):
          continue
      for field in ('motion_at_report', 'motion_at_steer_fault'):
        if isinstance(motion := fields.get(field), dict):
          fields[field] = {name: value for key, value in motion.items() if (name := key.split('$', 1)[0]) in FIELDS.motion}
      if isinstance(edges := fields.pop('control_edges', None), list):
        fields['control_edges'] = [{name: value for key, value in edge.items() if (name := key.split('$', 1)[0]) in FIELDS.control}
                                   for edge in edges if isinstance(edge, dict)]
      message = f'{event} {json.dumps(fields, separators=(",", ":"))}'
    elif isinstance(msg, str) and record.get('levelnum') == 20:
      filename = record.get('filename')
      if isinstance(filename, str) and Path(filename).name == 'network_h264.py':
        camera.observe(timestamp, msg)
      continue
    elif isinstance(msg, str) and record.get('levelnum') == 40:
      filename = record.get('filename')
      summary = msg.partition(' | ')[0]
      pattern = PANDA.summaries.get((Path(filename).name, summary)) if isinstance(filename, str) else None
      # Match the complete native summary so raw CAN payloads and unrelated
      # errors from the same source files cannot pass into the driving export.
      if pattern is None or (match := pattern.fullmatch(msg)) is None:
        continue
      event = EVENT.spi_lock if summary == PANDA.spi_lock_summary else EVENT.panda
      if event == EVENT.spi_lock:
        priority_ms = max(float(match[name]) for name in ('mutex', 'flock', 'hold'))
      label, message = '[PANDAD] [ERROR]', msg
    else:
      continue
    yield event, timestamp, f'{timestamp} {label} {message}', priority_ms


def read_driving_log(log_dir: Path, swaglog_dir: Path) -> DrivingLogSnapshot:
  camera = CameraSummary()
  notes = [
    '# Driving diagnostics timeline (device local time)',
    f'# Text sources: latest {EXPORT.max_source_bytes:,} bytes each across available files (traffic .log, .1 and .2).',
    f'# Swaglog scan: newest {EXPORT.max_swaglog_files} rotations, up to {EXPORT.max_swaglog_bytes:,} bytes.',
    f'# Output: up to {EXPORT.max_entries:,} entries and {EXPORT.max_output_bytes:,} UTF-8 bytes.',
    (f'# Priority limits: {PRIORITY.lag} lag, {PRIORITY.can} CAN fault, '
     + f'{PRIORITY.panda} Panda RX/TX, {PRIORITY.spi_lock} SPI lock, '
     + f'{PRIORITY.mismatch} controls mismatch, {PRIORITY.tiles} map tile failures, {PRIORITY.atc} ATC status, '
     + f'{PRIORITY.map_inputs} map input states, {PRIORITY.cluster_alerts} cluster warning changes.'),
  ]

  def text_entries():
    for source, filenames in LOG.text_sources.items():
      chunks = _read_chunks([log_dir / name for name in filenames], EXPORT.max_source_bytes)
      found = False
      for data in reversed(chunks):
        for entry in _text_entries(data, source):
          found = True
          yield entry
      if not found:
        notes.append(f'# {source}: ' + ('no complete entries' if chunks else 'missing or unreadable'))

  def swaglog_entries():
    chunks = _read_chunks(_swaglog_paths(swaglog_dir), EXPORT.max_swaglog_bytes)
    found_lag = False
    for data in reversed(chunks):
      for entry in _swaglog_entries(data, camera):
        found_lag |= entry[0] == EVENT.lag
        yield entry
    if not found_lag:
      notes.append('# SELFDRIVED: ' + ('no lag entries in scanned files' if chunks else 'swaglog missing or unreadable'))

  def ranked_entries():
    cluster_alerts = []
    for i, (stamp, text) in enumerate(text_entries()):
      if '[NAVI CAN]' in text and '"alert_edges":' in text:
        heappush(cluster_alerts, (stamp, i, text))
        if len(cluster_alerts) <= PRIORITY.cluster_alerts:
          continue
        stamp, i, text = heappop(cluster_alerts)
      yield False, stamp, False, i, text
    for stamp, i, text in cluster_alerts:
      yield True, stamp, False, i, text

    # Preserve the longest SPI stalls even if brief contention continues later in the drive.
    # Each other event type retains its most recent entries.
    priority_limits = {
      EVENT.lag: PRIORITY.lag,
      EVENT.can: PRIORITY.can,
      EVENT.panda: PRIORITY.panda,
      EVENT.spi_lock: PRIORITY.spi_lock,
      EVENT.mismatch: PRIORITY.mismatch,
      EVENT.tiles: PRIORITY.tiles,
      EVENT.map_inputs: PRIORITY.map_inputs,
      EVENT.atc: PRIORITY.atc,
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

  newest = nlargest(EXPORT.max_entries, ranked_entries())
  header = '\n'.join(notes) + '\n'
  body_budget = EXPORT.max_output_bytes - len(header.encode('utf-8')) - 1
  # A partial upload can lose the tail. Keep the summary near the start,
  # without evicting a priority diagnostic or increasing the byte limit.
  if summary := camera.header():
    reserved = sum(len(text.encode('utf-8')) + 1 for priority, *_, text in newest if priority)
    if (size := len(summary.encode('utf-8'))) <= body_budget - reserved:
      header += summary
      body_budget -= size
  header += '\n'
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

  parser = argparse.ArgumentParser(description='Export the merged driving diagnostics log.')
  parser.add_argument('log_dir', type=Path)
  args = parser.parse_args()
  sys.stdout.buffer.write(read_driving_log(args.log_dir, args.log_dir).text.encode('utf-8'))

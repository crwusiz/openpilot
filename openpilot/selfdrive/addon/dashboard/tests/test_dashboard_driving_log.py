import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from openpilot.common.logging_extra import SwagLogFileFormatter
from openpilot.selfdrive.addon.dashboard import dashboard_driving_log


def write_log(root, name, content):
  (root / name).write_text(content, encoding='utf-8')


def test_standalone_exporter_works_outside_the_checkout(tmp_path):
  write_log(tmp_path, 'navi_debug.log', '2026-11-30 12:00:00.000 [INFO] navigation sample\n')
  script = Path(dashboard_driving_log.__file__).resolve()
  result = subprocess.run([sys.executable, '-I', str(script), '.'], cwd=tmp_path, capture_output=True, check=True, timeout=10)
  assert 'navigation sample' in result.stdout.decode('utf-8')


def swag_record(created, message):
  # logmessaged passes SwagFormatter's JSON to this disk formatter.
  return SwagLogFileFormatter(None).format(json.dumps({'created': created, 'level': 'INFO', 'msg': message}))


def test_vehicle_map_and_atc_hold_survive_export_without_coordinates(tmp_path):
  position = {'gps_fix': True, 'route': True, 'rendered': True, 'source': 'osm', 'position': 'vehicle',
              'gps_state': 'poor_accuracy', 'vehicle_state': 'ready', 'reason': 'ready'}
  atc = {'state': 'wait_receiver_gps', 'reason': 'wait_receiver_gps', 'armed': False, 'active': False, 'map': True, 'turn_limit_kph': 0}
  events = [('mapsd.input_status', position), ('modeld.atc_status', atc)]
  write_log(tmp_path, 'swaglog.0001', '\n'.join(swag_record(1700000000 + i, dict(fields, event=name, latitude=37., longitude=127.))
                                               for i, (name, fields) in enumerate(events)) + '\n')
  text = dashboard_driving_log.read_driving_log(tmp_path, tmp_path).text
  for name, fields in events:
    assert [json.loads(line.split(name + ' ')[1]) for line in text.splitlines() if name in line] == [fields]


def test_atc_export_distinguishes_unsupported_guidance_without_phone_text(tmp_path):
  message = {"event": "modeld.atc_status", "state": "no_guidance", "tbt_source": 0, "tbt_turn": 117, "tbt": "unsupported"}
  write_log(tmp_path, 'swaglog.0001', '\n'.join([swag_record(1700000000, {**message, "title": "private"}),
                                               swag_record(1700000001, {**message, "tbt": "private"})]))
  text = dashboard_driving_log.read_driving_log(tmp_path, tmp_path).text
  rows = [json.loads(line.split("modeld.atc_status ")[1]) for line in text.splitlines() if "[ATC] [INFO]" in line]
  assert len(rows) == 1 and rows[0]["tbt"] == "unsupported" and rows[0]["tbt_turn"] == 117
  assert "private" not in text


def test_atc_export_keeps_signal_failure_and_independent_speed_limit(tmp_path):
  message = {"event": "modeld.atc_status", "state": "spas_timeout", "signal_sync": True, "ended": True, "turn_limit_kph": 20}
  records = [swag_record(1700000000 + i, {**message, "signal_block": block})
             for i, block in enumerate(("timeout", "failed", "private", 1))]
  write_log(tmp_path, 'swaglog.0001', '\n'.join(records))
  text = dashboard_driving_log.read_driving_log(tmp_path, tmp_path).text
  rows = [json.loads(line.split("modeld.atc_status ")[1]) for line in text.splitlines() if "[ATC] [INFO]" in line]
  assert [row["signal_block"] for row in rows] == ["timeout", "failed"]
  assert all(row["turn_limit_kph"] == 20 and row["signal_sync"] for row in rows)


def test_atc_export_preserves_bounded_model_preparation_diagnostics(tmp_path):
  good = {"state": "no_model", "model": "missing", "prep": "compile_failed", "prep_source": "onnx",
          "prep_error": "usb", "prep_code": 1, "prep_retry": True}
  messages = [{**good, "stderr": "private"}, {**good, "prep_error": "private"}, {**good, "prep_source": "private"},
              {**good, "prep_code": "private"}, {**good, "prep_code": 999}]
  write_log(tmp_path, 'swaglog.0001', '\n'.join(swag_record(1700000000 + i, {"event": "modeld.atc_status", **msg})
                                               for i, msg in enumerate(messages)))
  text = dashboard_driving_log.read_driving_log(tmp_path, tmp_path).text
  assert "private" not in text
  assert [json.loads(line.split("modeld.atc_status ")[1]) for line in text.splitlines() if "[ATC] [INFO]" in line] == [good]


def test_atc_actions_survive_export_limits_without_raw_route_data(tmp_path, monkeypatch):
  monkeypatch.setattr(dashboard_driving_log, 'PRIORITY', replace(dashboard_driving_log.PRIORITY, atc=4))
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=4))
  records = [
    {"state": "approach", "turn_limit_kph": 42, "direction": 0},
    {"state": "turn", "desire": 2, "direction": 2, "signal_active": True, "turn_limit_kph": 20, "location": "private"},
    {"state": "canceled", "reason": "override", "ended": True, "brake_pressed": True, "cancel_button": False},
    *[{"state": "no_map", "command": 10, "map": False} for _ in range(5)],
    {"state": "no_map", "reason": "https://private"}, {"state": "turn", "lamp": {"value": "private"}},
  ]
  write_log(tmp_path, 'swaglog.0001', '\n'.join(swag_record(1700000000 + i, {"event": "modeld.atc_status", **row})
                                               for i, row in enumerate(records)))
  text = dashboard_driving_log.read_driving_log(tmp_path, tmp_path).text
  assert "private" not in text
  rows = [json.loads(line.split("modeld.atc_status ")[1]) for line in text.splitlines() if "[ATC] [INFO]" in line]
  assert [row["state"] for row in rows] == ["approach", "turn", "canceled", "no_map"]
  assert rows[1]["signal_active"] and rows[2]["ended"] and not rows[3]["map"]
  assert rows[2]["brake_pressed"] and not rows[2]["cancel_button"]
  assert rows[0]["turn_limit_kph"] == 42 and rows[1]["turn_limit_kph"] == 20


def test_driving_log_preserves_cluster_warning_transition_under_pressure(tmp_path, monkeypatch):
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=2))
  lines = ['2026-12-25 20:10:47.405 [INFO] [NAVI CAN] frames={"rx2:162":{"alert_edges":[{"can_boot_ns":25,"state":{"LSS":1}}]}}',
           '2026-12-25 20:10:48.000 [INFO] next', '2026-12-25 20:10:49.000 [INFO] newest']
  write_log(tmp_path, 'navi_debug.log', '\n'.join(lines) + '\n')
  text = dashboard_driving_log.read_driving_log(tmp_path, tmp_path).text
  assert '"LSS":1' in text and 'newest' in text and '[INFO] next' not in text


def native_record(created, filename, message, levelnum=40):
  return SwagLogFileFormatter(None).format(json.dumps({
    'created': created, 'filename': f'selfdrive/pandad/{filename}', 'levelnum': levelnum, 'msg': message,
  }))


def camera_report(clock, **changes):
  fields = {
    'codec': 'h264', 'transport': 'webrtc', 'camera_display_fps': 20, 'camera_display_gap_max_ms': 55,
    'camera_view_hidden': 0, 'park_page_visible': 0, 'screen_off': 0, 'camera_intervals': 20, 'camera_interval_sum_ms': 1000,
    'camera_gaps_100ms': 0, 'camera_gaps_250ms': 0, 'camera_stalls_500ms': 0, 'dropped_display': 10, 'skipped_rgb': 0,
    'pending_replaced_frames': 0, 'camera_yuv_frames': 20, 'camera_rgb_frames': 0, 'rtp_gap_max_ms': 100,
  }
  fields.update(changes)
  return f'[{clock}] [CLUSTER_H264_PI_PERF] ' + ' | '.join(f'{key}={value}' for key, value in fields.items())


def test_camera_summary_uses_completed_intervals_and_adjacent_counters_across_rotations(tmp_path):
  created = datetime.fromisoformat('2026-12-22 12:00:00').timestamp()
  first = camera_report('12:00:00', extra='private metadata')
  second = camera_report('12:00:01', camera_intervals=10, camera_interval_sum_ms=2000, camera_display_gap_max_ms=700,
                         camera_gaps_100ms=3, camera_gaps_250ms=2, camera_stalls_500ms=1, rtp_gap_max_ms=600,
                         dropped_display=11, camera_yuv_frames=10, pending_replaced_frames=1, yuv_stale_skipped=1)
  write_log(tmp_path, 'swaglog.0001', native_record(created, 'network_h264.py', first, 20) + '\n')
  write_log(tmp_path, 'swaglog.0002', '\n'.join((
    json.dumps({'created': created + 1, 'filename': 'network_h264.py', 'levelnum': 20, 'msg': second}),
    native_record(created + 2, 'network_h264.py', '[12:00:02] [CLUSTER_H264_ERROR] codec=h264 | phase=receiver_feedback', 20),
    native_record(created + 9, 'network_h264.py', '[12:00:09] [CLUSTER_H264_CONNECTED] codec=h264', 20),
    native_record(created + 10, 'network_h264.py', camera_report('12:00:10'), 20),
    native_record(created + 11, 'network_h264.py', camera_report('12:00:11', camera_view_hidden=1), 20),
    native_record(created + 12, 'network_h264.py', camera_report('12:00:12', dropped_display=99), 20),
    native_record(created + 13, 'pandad.cc', RX_SUMMARY),
  )) + '\n')
  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 1 and snapshot.text.index('# CLUSTER') < snapshot.text.index('[PANDAD]')
  assert '2026-12-22 12:00:00.000 to 2026-12-22 12:00:12.000 | reports=4 | incomplete=0' in snapshot.text
  assert 'intervals=70 | interval_s=5.00 | fps=14.00 | gaps_100ms=3 | gaps_250ms=2 | stalls_500ms=1' in snapshot.text
  assert 'stalls_500ms_per_min=12.00 | max_gap_ms=700.00' in snapshot.text
  assert 'post_decode_drops=2/12 (16.67%) | adjacent_reports=1/4' in snapshot.text
  assert 'rtp_gap_500ms_reports=1/4' in snapshot.text
  assert 'session_ends=1 | reconnect_report_gaps=1 | total_s=9 | max_s=9' in snapshot.text
  assert 'private metadata' not in snapshot.text and '[CLUSTER_H264' not in snapshot.text


def test_camera_summary_rejects_hidden_incomplete_and_unrelated_messages(tmp_path):
  created = datetime.fromisoformat('2026-12-22 12:00:00').timestamp()
  good = camera_report('12:00:00')
  rows = [native_record(created, 'other.py', good, 20), native_record(created, 'network_h264.py', good),
          native_record(created, 'network_h264.py', '[12:00:00] [CLUSTER_H264_PI_PERF] recovery_reason=waiting_for_rtp', 20)]
  for change in ({'screen_off': 1}, {'park_page_visible': 1}, {'camera_view_hidden': 1}, {'camera_intervals': 1.5},
                 {'camera_display_gap_max_ms': 'nan'}, {'camera_interval_sum_ms': 'inf'}, {'camera_gaps_250ms': 3},
                 {'camera_interval_sum_ms': '1e-322'}, {'camera_stalls_500ms': 1}, {'camera_intervals': 0}):
    rows.append(native_record(created, 'network_h264.py', camera_report('12:00:00', **change), 20))
  write_log(tmp_path, 'swaglog.0001', '\n'.join(rows) + '\n' + native_record(created, 'network_h264.py', good, 20))
  assert '# CLUSTER' not in dashboard_driving_log.read_driving_log(tmp_path, tmp_path).text


def test_camera_summary_keeps_reports_during_an_unfinished_gap(tmp_path):
  created = datetime.fromisoformat('2026-12-22 12:00:00').timestamp()
  stalled = camera_report('12:00:00', camera_display_fps=0, camera_display_gap_max_ms=0, camera_yuv_frames=0,
                          camera_intervals=0, camera_interval_sum_ms=0, rtp_gap_max_ms=850)
  write_log(tmp_path, 'swaglog.0001', native_record(created, 'network_h264.py', stalled, 20) + '\n')
  result = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert 'intervals=0 | interval_s=0.00 | fps=n/a' in result.text
  assert 'stalls_500ms_per_min=n/a | max_gap_ms=n/a' in result.text
  assert 'rtp_gap_500ms_reports=1/1' in result.text and 'post_decode_drops=' not in result.text


def test_camera_summary_never_displaces_a_priority_entry(tmp_path, monkeypatch):
  created = datetime.fromisoformat('2026-12-22 12:00:00').timestamp()
  write_log(tmp_path, 'swaglog.0001', native_record(created, 'pandad.cc', RX_SUMMARY) + '\n')
  baseline = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_output_bytes=len(baseline.text.encode('utf-8'))))
  write_log(tmp_path, 'swaglog.0002', native_record(created + 1, 'network_h264.py', camera_report('12:00:01'), 20) + '\n')
  result = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert len(result.text.encode('utf-8')) <= dashboard_driving_log.EXPORT.max_output_bytes
  assert result.entry_count == 1 and RX_SUMMARY in result.text and '# CLUSTER' not in result.text


SPI_SUMMARY = ('SPI: CAN TX diagnostic | mono=805.513 | first_mono=804.500 | first_nack_mono=804.502'
               + ' | acknowledged=3 | expired=1 | failed=0 | nacks=20 | silent=0 | uncertain=0'
               + ' | max_elapsed_ms=120.0 | max_lock_wait_ms=5.1')
QUEUE_SUMMARY = ('sendcan queue diagnostic | mono=805.551 | stale=20 | future=0'
                 + ' | max_stale_age_ms=1520.1 | max_future_ms=0.0')
RX_SUMMARY = ('CAN RX publish gap | mono=806.112 | count=2 | max_gap_ms=72.4'
              + ' | rx_ms=61.0 | publish_ms=0.3 | work_ms=0.1 | wait_ms=11.0 | frames=43 | valid=1')
SPI_LOCK = ('SPI: lock diagnostic | mono=805.513 | start_mono=804.500 | op=bulk_write | endpoint=0x03 | request=0x00'
            + ' | mutex_ms=950.0 | flock_ms=0.0 | hold_ms=63.0 | observed=1 | owners=7 | busy_ms=901.2'
            + ' | longest_op=control_read | longest_endpoint=0x00 | longest_request=0xd2 | longest_ms=130.5'
            + ' | bulk_read_ms=770.7 | bulk_write_ms=0.0 | control_read_ms=130.5 | control_write_ms=0.0')


def test_driving_log_exports_native_panda_summaries_with_fixed_fields(tmp_path):
  created = datetime.fromisoformat('2026-12-03 19:35:17.501').timestamp()
  entries = [
    native_record(created, 'spi.cc', SPI_SUMMARY),
    native_record(created + 0.1, 'pandad.cc', QUEUE_SUMMARY),
    native_record(created + 0.2, 'pandad.cc', RX_SUMMARY),
    native_record(created + 0.3, 'spi.cc', SPI_LOCK),
    native_record(created, 'spi.cc', SPI_LOCK + ' | payload=abcdef'),
    native_record(created, 'spi.cc', SPI_LOCK.replace('op=control_read', 'op=unknown')),
    native_record(created, 'pandad.cc', SPI_LOCK),
    native_record(created, 'spi.cc', SPI_SUMMARY + ' | payload=abcdef'),
    native_record(created, 'spi.cc', SPI_SUMMARY + '\nrogue line'),
    native_record(created, 'spi.cc', SPI_SUMMARY.replace('nacks=20', 'nacks=' + '9' * 11)),
    native_record(created, 'spi.cc', SPI_SUMMARY.replace('first_nack_mono=804.502', 'first_nack_mono=inf')),
    native_record(created, 'spi.cc', QUEUE_SUMMARY),
    native_record(created, 'spi.cc', RX_SUMMARY),
    native_record(created, 'pandad.cc', RX_SUMMARY.replace('valid=1', 'valid=2')),
    native_record(created, 'unrelated.cc', SPI_SUMMARY),
    native_record(created, 'spi.cc', SPI_SUMMARY, levelnum=20),
    native_record(created, 'spi.cc', 'SPI: transfer failed | payload=abcdef'),
  ]
  write_log(tmp_path, 'swaglog.0000000000', '\n'.join(entries) + '\n')

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 4
  assert [line for line in snapshot.text.splitlines() if ' [PANDAD] ' in line] == [
    f'2026-12-03 19:35:17.501 [PANDAD] [ERROR] {SPI_SUMMARY}',
    f'2026-12-03 19:35:17.601 [PANDAD] [ERROR] {QUEUE_SUMMARY}',
    f'2026-12-03 19:35:17.701 [PANDAD] [ERROR] {RX_SUMMARY}',
    f'2026-12-03 19:35:17.801 [PANDAD] [ERROR] {SPI_LOCK}',
  ]
  assert 'abcdef' not in snapshot.text and 'rogue line' not in snapshot.text


def test_native_panda_summaries_keep_independent_priority(tmp_path, monkeypatch):
  created = datetime.fromisoformat('2026-12-03 19:35:17').timestamp()
  write_log(tmp_path, 'navi_debug.log', '2026-12-03 19:35:17.750 [DEBUG] latest debug\n')
  write_log(tmp_path, 'swaglog.0000000000', '\n'.join((
    native_record(created - 1, 'spi.cc', SPI_SUMMARY),
    native_record(created - 2, 'pandad.cc', QUEUE_SUMMARY),
    swag_record(created - 3, {'event': 'card.can_fault', 'boot_ns': 301}),
    swag_record(created - 4, {'event': 'selfdrived.lagging', 'loop_avg_ms': 12.5}),
    native_record(created - 5, 'spi.cc', SPI_LOCK),
  )) + '\n')
  monkeypatch.setattr(dashboard_driving_log, 'PRIORITY', replace(dashboard_driving_log.PRIORITY, panda=1))
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=4))

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 4
  assert snapshot.text.index(SPI_LOCK) < snapshot.text.index('[SELFDRIVED]') < snapshot.text.index('[CARD]') < snapshot.text.index(SPI_SUMMARY)
  assert QUEUE_SUMMARY not in snapshot.text and 'latest debug' not in snapshot.text


def test_mismatch_preserves_expected_and_actual_panda_config_when_driving_log_is_full(tmp_path, monkeypatch):
  now = datetime.fromisoformat('2026-12-07 09:26:44').timestamp()
  mismatch = {'event': 'selfdrived.controls_mismatch', 'expected_param': 5277, 'actual_param': 1181,
              'rx_checks_invalid': False, 'controls_allowed': False, 'mismatch_counter': 0, 'unrelated': 'private'}
  write_log(tmp_path, 'swaglog.1', swag_record(now, mismatch) + '\n')
  write_log(tmp_path, 'navi_debug.log', '2026-12-07 09:26:45.000 [INFO] latest traffic info\n')
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=1))
  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  marker = '[SELFDRIVED] [ERROR] selfdrived.controls_mismatch '
  assert snapshot.entry_count == 1
  assert json.loads(snapshot.text.split(marker)[1]) == {k: v for k, v in mismatch.items() if k not in ('event', 'unrelated')}


def test_long_spi_lock_is_retained_when_shorter_stalls_follow(tmp_path, monkeypatch):
  now = datetime.fromisoformat('2026-12-10 14:56:26').timestamp()
  long_flock = SPI_LOCK.replace('flock_ms=0.0', 'flock_ms=6400.0')
  long_hold = SPI_LOCK.replace('hold_ms=63.0', 'hold_ms=1700.0')
  write_log(tmp_path, 'swaglog.1', '\n'.join(native_record(now + i, 'spi.cc', msg)
                                            for i, msg in enumerate((long_flock, long_hold, SPI_LOCK))) + '\n')
  monkeypatch.setattr(dashboard_driving_log, 'PRIORITY', replace(dashboard_driving_log.PRIORITY, spi_lock=2))
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=2))
  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 2
  assert snapshot.text.index(long_flock) < snapshot.text.index(long_hold)
  assert SPI_LOCK not in snapshot.text


def test_driving_log_merges_local_timestamps_and_typed_lag_event(tmp_path):
  second = '2026-11-25 15:17:25'
  local_time = datetime.fromisoformat(second).timestamp()
  write_log(tmp_path, 'navi_debug.log', f'{second}.450 [INFO] school zone ENTER\n  camera distance: 80\n')
  write_log(tmp_path, 'navi_tbt_debug.log', f'{second}.500 [INFO] [TBT] type=13 distance_m=3\n')
  write_log(tmp_path, 'cruise_debug.log', f'{second}.100 [DEBUG] SET target=60\n')
  write_log(tmp_path, 'traffic_debug.log', f'{second}.600 [INFO] current traffic update\n')
  write_log(tmp_path, 'traffic_debug.log.1', f'{second}.300 [INFO] previous traffic update\n')
  write_log(tmp_path, 'traffic_debug.log.2', f'{second}.050 [INFO] oldest traffic update\n')
  swaglog_dir = tmp_path / 'swaglog'
  swaglog_dir.mkdir()
  record = swag_record(local_time + .375, {
    'event': 'selfdrived.lagging',
    'loop_avg_ms': 12.5,
    'cpu_usage_percent': [14, 27, 30, 32, 96, 44, 0, 81],
    'cpu_sample_age_ms': 137.5,
    'car_state_timeouts': 2,
    'card_lag_max_ms': 18.5,
    'car_state_publish_gap_max_ms': 30.0,
    'car_state_delivery_max_ms': None,
    'brake_pressed_at_receive_max': True,
    'gas_pressed_at_receive_max': False,
    'longitudinal_accel_at_receive_max': -2.5,
    'brake_pressed': True,
    'active_events': ['selfdrivedLagging'],
  })
  write_log(swaglog_dir, 'swaglog.0000000000', record + '\n')

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, swaglog_dir)

  assert snapshot.entry_count == 7
  expected_order = [
    '[TRAFFIC] [INFO] oldest traffic update',
    '[CRUISE] [DEBUG] SET target=60',
    '[TRAFFIC] [INFO] previous traffic update',
    '[SELFDRIVED] [INFO] selfdrived.lagging',
    '[NAVI] [INFO] school zone ENTER',
    '  camera distance: 80',
    '[NAVI_TBT] [INFO] [TBT] type=13 distance_m=3',
    '[TRAFFIC] [INFO] current traffic update',
  ]
  offsets = [snapshot.text.index(message) for message in expected_order]
  assert offsets == sorted(offsets)
  lag_line = next(line for line in snapshot.text.splitlines() if '[SELFDRIVED]' in line)
  assert f'{second}.375' in lag_line
  payload = json.loads(lag_line.split('selfdrived.lagging ', 1)[1])
  assert payload['loop_avg_ms'] == 12.5
  assert payload['cpu_usage_percent'] == [14, 27, 30, 32, 96, 44, 0, 81]
  assert payload['cpu_sample_age_ms'] == 137.5
  assert payload['car_state_timeouts'] == 2
  assert payload['card_lag_max_ms'] == 18.5
  assert payload['car_state_publish_gap_max_ms'] == 30.0
  assert payload['car_state_delivery_max_ms'] is None
  assert payload['brake_pressed_at_receive_max'] is True
  assert payload['gas_pressed_at_receive_max'] is False
  assert payload['longitudinal_accel_at_receive_max'] == -2.5
  assert payload['brake_pressed'] is True
  assert payload['active_events'] == ['selfdrivedLagging']


def test_driving_log_skips_unrelated_and_malformed_messages(tmp_path):
  write_log(tmp_path, 'navi_debug.log', '\n'.join((
    'session banner outside log format',
    'orphan continuation',
    '2026-11-25 15:17:25.100 [INFO] complete navi entry',
    '2026-11-25 15:17:25.200 [INFO] incomplete live navi entry',
  )))
  write_log(tmp_path, 'traffic_debug.log.1', '2026-13-25 15:17:25.100 [INFO] invalid date\n')
  (tmp_path / 'cruise_debug.log').mkdir()  # Unreadable as a log file.
  created = datetime.fromisoformat('2026-11-25 15:17:25.300').timestamp()
  records = [
    'bad JSON mentioning selfdrived.lagging',
    swag_record(created, 'string mentions selfdrived.lagging'),
    swag_record(created, {'event': 'selfdrived.lagging_extra', 'unexpected': 'wrong event name'}),
    swag_record(created, {'event': 'card.can_fault_extra', 'unexpected': 'wrong CAN event name'}),
    swag_record(created, {'event': 'commIssue', 'unexpected': 'other fault'}),
    swag_record(float('nan'), {'event': 'selfdrived.lagging', 'unexpected': 'non-finite date'}),
    swag_record(float('inf'), {'event': 'selfdrived.lagging', 'unexpected': 'infinite date'}),
    swag_record(1e100, {'event': 'selfdrived.lagging', 'unexpected': 'out of range date'}),
    swag_record(created, {'event': 'selfdrived.lagging', 'loop_avg_ms': 13.4}),
  ]
  write_log(tmp_path, 'swaglog.0000000001', '\n'.join(records) + '\n')
  write_log(tmp_path, 'swaglog.0000000002',
            swag_record(created, {'event': 'selfdrived.lagging', 'unexpected': 'incomplete live swaglog entry'}))

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)

  assert snapshot.entry_count == 2
  assert '[NAVI] [INFO] complete navi entry' in snapshot.text
  assert '[SELFDRIVED] [INFO] selfdrived.lagging' in snapshot.text
  assert '13.4' in snapshot.text
  for excluded in ('banner', 'orphan', 'incomplete', 'invalid date', 'unexpected', 'wrong event', 'commIssue', 'bad JSON'):
    assert excluded not in snapshot.text


def test_driving_log_tail_and_entry_limits_keep_most_recent_records(tmp_path, monkeypatch):
  older_entry = '2026-11-25 15:17:25.100 [INFO] outside file tail\n'
  newest_entries = '\n'.join((
    '2026-11-25 15:17:25.200 [INFO] oldest retained navi record',
    '2026-11-25 15:17:25.400 [INFO] newest navi record',
    '',
  ))
  write_log(tmp_path, 'navi_debug.log', older_entry + newest_entries)
  write_log(tmp_path, 'cruise_debug.log', '2026-11-25 15:17:25.300 [INFO] latest cruise record\n')
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_source_bytes=len(newest_entries.encode('utf-8')) + 5))

  all_retained = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)

  assert all_retained.entry_count == 3
  assert 'outside file tail' not in all_retained.text

  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=2))
  latest = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)

  assert latest.entry_count == 2
  assert 'oldest retained navi record' not in latest.text
  assert latest.text.index('latest cruise record') < latest.text.index('newest navi record')


def test_large_priority_record_leaves_room_for_recent_driving_updates(tmp_path, monkeypatch):
  monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_output_bytes=1024))
  timestamp = '2026-11-25 15:17:25'
  created = datetime.fromisoformat(timestamp).timestamp()
  write_log(tmp_path, 'swaglog.1', '\n'.join(
    swag_record(created + offset, {'event': 'card.can_fault', 'parsers': [value]})
    for offset, value in ((1, 'x' * 380), (2, 'y' * 240))
  ) + '\n')
  write_log(tmp_path, 'navi_debug.log', f'{timestamp}.100 [INFO] short navigation update\n')

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 2
  assert len(snapshot.text.encode('utf-8')) <= 1024
  assert 'x' * 380 not in snapshot.text
  assert snapshot.text.index('short navigation update') < snapshot.text.index('y' * 240)


@pytest.mark.parametrize('limit', ['entries', 'bytes'])
def test_driving_log_keeps_lag_events_when_debug_records_fill_the_export(tmp_path, monkeypatch, limit):
  timestamp = '2026-11-26 19:30:05'
  created = datetime.fromisoformat(timestamp).timestamp()
  write_log(tmp_path, 'navi_debug.log', ''.join(
    f'{timestamp}.{ms:03d} [DEBUG] sample {ms} {"x" * 300}\n' for ms in (250, 500, 750)
  ))
  write_log(tmp_path, 'swaglog.0000000000', '\n'.join(
    swag_record(created - offset, {'event': 'selfdrived.lagging', 'loop_avg_ms': loop_ms})
    for offset, loop_ms in ((4, 11.5), (2, 12.5))
  ) + '\n')
  monkeypatch.setattr(dashboard_driving_log, 'PRIORITY', replace(dashboard_driving_log.PRIORITY, lag=1))
  if limit == 'entries':
    monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=2))
  else:
    monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_output_bytes=1000))

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)

  assert snapshot.entry_count == 2
  assert len(snapshot.text.encode('utf-8')) <= dashboard_driving_log.EXPORT.max_output_bytes
  assert '11.5' not in snapshot.text
  assert 'sample 500' not in snapshot.text
  assert snapshot.text.index('[SELFDRIVED]') < snapshot.text.index('sample 750')
  assert '12.5' in snapshot.text


@pytest.mark.parametrize('source', [None, 'osm', 'remote', 'none'])
def test_map_input_status_only_accepts_known_fields_and_sources(tmp_path, source):
  created = datetime.fromisoformat("2026-12-25 20:00:00").timestamp()
  fields = {"gps_fix": False, "route": True, "rendered": False}
  if source is not None:
    fields.update(source=source, reason='no_fix', satellites=3, first_fix_s=None if source == 'none' else 1405)
    fields.update(position='vehicle', gps_state='no_fix', vehicle_state='ready')
  event = dict(event="mapsd.input_status", latitude=37., detail="private", **fields)
  write_log(tmp_path, "swaglog.1", "\n".join(swag_record(created, item) for item in (
    event, dict(event, route="private"), dict(event, gps_fix=0), dict(event, source='private'), {"event": "mapsd.input_status"},
    dict(event, reason="private"), dict(event, satellites=-1), dict(event, satellites=True), dict(event, satellites=256),
    dict(event, first_fix_s=-1), dict(event, first_fix_s='private'), dict(event, first_fix_s=True),
    dict(event, position='private'), dict(event, gps_state='private'), dict(event, vehicle_state='private'),
  )) + "\n")
  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 1
  assert json.loads(snapshot.text.split("[MAPSD] [INFO] mapsd.input_status ", 1)[1]) == fields


def test_tile_diagnostics_exclude_signed_urls_and_exception_text(tmp_path):
  created = datetime.fromisoformat("2026-12-24 18:30:00").timestamp()
  fields = {"stage": "metadata", "reason": "http", "http_status": 403, "retry_seconds": 20}
  event = dict(event="mapsd.tiles_unavailable", url="private", detail="secret", **fields)
  write_log(tmp_path, "swaglog.1", "\n".join(swag_record(created, item) for item in (
    event, dict(event, reason="secret"), dict(event, stage="private"), dict(event, http_status="private"),
  )) + "\n")
  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 1
  assert "private" not in snapshot.text and "secret" not in snapshot.text
  assert json.loads(snapshot.text.split("mapsd.tiles_unavailable ", 1)[1]) == fields


def test_driving_log_exports_whitelisted_typed_can_fault_fields(tmp_path):
  created = datetime.fromisoformat('2026-12-03 12:34:56.750').timestamp()
  fields = {
    'phase': 'fault',
    'boot_ns': 2_000_000,
    'fault_start_boot_ns': 1_750_000,
    'steer_fault_temporary': True,
    'steer_fault_boot_ns': 1_980_000,
    'duration_ms': 250.0,
    'can_valid': False,
    'can_bus_timeout': True,
    'radar_can_error': False,
    'receive_timeout': True,
    'receive_timeout_count': 5,
    'can_batches': 0,
    'last_can_age_ms': 275.0,
    'parsers': [{'role': 'car', 'bus': 0, 'messages': [{'address': '0x123', 'timed_out': True}]}],
    'motion_before_fault': [{'before_ms': 150.0, 'speed_kph': 19.8, 'right_blinker': True, 'steering_rate_dps': 94.0}],
    'motion_at_report': {'can_boot_ns': 1_980_000, 'steering_rate_dps': 248.0, 'gear': 'reverse'},
    'control_edges': [{'can_boot_ns': 1_780_000, 'button': 'decelCruise', 'pressed': True, 'cruise_available': True}],
    'motion_at_steer_fault': {'can_boot_ns': 1_980_000, 'steering_rate_dps': 248.0, 'mdps_bus': 1, 'mdps_boot_ns': 1_970_000,
                              'mdps_lka_toi_fail': 0, 'mdps_adas_aci_fault_lv2': 4, 'mdps_warning_lamp': 0, 'mdps_adas_active_lv2': 1,
                              'lat_active': False, 'control_mono_ns': 1_975_000, 'panda_index': 0, 'panda_mono_ns': 1_940_000,
                              'tx_buffer_overflow': 0, 'rx_buffer_overflow': 0, 'safety_tx_blocked': 28, 'spi_error_count': 0},
    'steer_clear_boot_ns': 2_500_000,
  }
  typed = swag_record(created, {'event': 'card.can_fault', 'unrelated': 'ignored CAN field', **fields,
                                'control_edges': [{**fields['control_edges'][0], 'unrelated': 'ignored edge field'}, None],
                                'motion_at_steer_fault': {**fields['motion_at_steer_fault'], 'other': 'ignored'},
                                'motion_at_report': {**fields['motion_at_report'], 'unrelated': 'ignored motion field'}})
  untyped = json.dumps({'created': created + 1, 'msg': {'event': 'card.can_fault', 'phase': 'recovered'}})
  write_log(tmp_path, 'swaglog.0000000000', '\n'.join(
    (typed, untyped, ''),
  ))

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  lines = [line for line in snapshot.text.splitlines() if ' [CARD] [ERROR] card.can_fault ' in line]
  assert snapshot.entry_count == 2
  assert lines[0].startswith('2026-12-03 12:34:56.750 [CARD] [ERROR]')
  assert [json.loads(line.split('card.can_fault ', 1)[1]) for line in lines] == [fields, {'phase': 'recovered'}]


@pytest.mark.parametrize('limit', ['entries', 'bytes'])
def test_driving_log_keeps_latest_can_and_lag_entries_when_debug_records_fill_export(tmp_path, monkeypatch, limit):
  now = '2026-12-03 12:34:56'
  created = datetime.fromisoformat(now).timestamp()
  write_log(tmp_path, 'navi_debug.log', f'{now}.750 [DEBUG] latest sample {"x" * 410}\n')
  # Reverse the record order so scanning direction alone cannot determine priority.
  write_log(tmp_path, 'swaglog.0000000000', '\n'.join(
    swag_record(created - seconds, fields) for seconds, fields in (
      (1, {'event': 'card.can_fault', 'boot_ns': 301}),
      (2, {'event': 'selfdrived.lagging', 'loop_avg_ms': 12.5}),
      (3, {'event': 'card.can_fault', 'boot_ns': 303}),
      (4, {'event': 'selfdrived.lagging', 'loop_avg_ms': 11.5}),
      (5, {'event': 'card.can_fault', 'boot_ns': 305}),
    )
  ) + '\n')
  monkeypatch.setattr(dashboard_driving_log, 'PRIORITY', replace(dashboard_driving_log.PRIORITY, lag=1, can=2))
  if limit == 'entries':
    monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_entries=3))
  else:
    monkeypatch.setattr(dashboard_driving_log, 'EXPORT', replace(dashboard_driving_log.EXPORT, max_output_bytes=1000))

  snapshot = dashboard_driving_log.read_driving_log(tmp_path, tmp_path)
  assert snapshot.entry_count == 3
  assert len(snapshot.text.encode('utf-8')) <= dashboard_driving_log.EXPORT.max_output_bytes
  assert snapshot.text.index('"boot_ns":303') < snapshot.text.index('"loop_avg_ms":12.5') < snapshot.text.index('"boot_ns":301')
  assert '"boot_ns":305' not in snapshot.text
  assert '"loop_avg_ms":11.5' not in snapshot.text
  assert 'latest sample' not in snapshot.text


@pytest.mark.parametrize('create_dirs', [False, True])
def test_driving_log_can_be_empty(tmp_path, create_dirs):
  log_dir = tmp_path / 'logs'
  swaglog_dir = tmp_path / 'swaglog'
  if create_dirs:
    log_dir.mkdir()
    swaglog_dir.mkdir()

  snapshot = dashboard_driving_log.read_driving_log(log_dir, swaglog_dir)

  assert snapshot.entry_count == 0
  assert '# NAVI: missing or unreadable' in snapshot.text
  assert '# SELFDRIVED: swaglog missing or unreadable' in snapshot.text
  assert all(not line or line.startswith('# ') for line in snapshot.text.splitlines())

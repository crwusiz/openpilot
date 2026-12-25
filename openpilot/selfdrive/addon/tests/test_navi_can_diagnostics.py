from opendbc.car.can_definitions import CanData
from openpilot.selfdrive.addon.navi_can_diagnostics import NAVI_CAN, NaviCanDiagnostics


def test_navi_can_diagnostics_tracks_route_and_profile_by_source():
  diagnostics = NaviCanDiagnostics()
  route_active = bytes((0, 0, 0x40, 0, 0, 0, 0, 0))
  route_reset = bytes((0, 0, 0x80, 0, 0, 0, 0, 0))
  profile = ((37 << 13) | (18 << 53)).to_bytes(8, 'little')
  diagnostics.observe([
    CanData(0x4B9, route_active, 0),
    CanData(0x4BA, profile, 0),
    CanData(0x098, bytes(8) + profile, 1),
    CanData(0x098, bytes(8), 2),
    CanData(0x35, bytes(32), 0),
  ], 0)
  diagnostics.observe([CanData(0x4B9, route_reset, 2)], 500_000_000, outgoing=True)
  diagnostics.observe([
    CanData(0x4B9, route_reset, 0),
    CanData(0x4B9, route_reset, 0x82),
    CanData(0x4B9, route_reset, 0xC2),
  ], 1_000_000_000)

  assert diagnostics.report(NAVI_CAN.report_interval_ns - 1) is None
  report = diagnostics.report(NAVI_CAN.report_interval_ns)
  assert report['rx0:4b9'] == {
    'count': 2, 'payload_changes': 1, 'age_ms': 4000, 'max_gap_ms': 4000, 'route_states': [1, 2],
  }
  for source in ('tx', 'returned', 'rejected'):
    assert report[f'{source}2:4b9']['route_states'] == [2]
  assert report['rx0:4ba']['path_profile'] == [(37, 18)]
  assert report['rx1:098']['path_profile'] == [(37, 18)]
  assert 'path_profile' not in report['rx2:098']
  assert 'rx0:035' not in report


def test_navi_can_diagnostics_reports_a_missing_source_once():
  diagnostics = NaviCanDiagnostics()
  frame = CanData(0x4B4, bytes(8), 0)
  diagnostics.observe([frame], 0)

  assert diagnostics.report(NAVI_CAN.report_interval_ns)['rx0:4b4']['count'] == 1
  assert diagnostics.report(2 * NAVI_CAN.report_interval_ns)['rx0:4b4'] == {
    'count': 0, 'payload_changes': 0, 'age_ms': 10000, 'max_gap_ms': 10000,
  }
  assert diagnostics.report(3 * NAVI_CAN.report_interval_ns) is None

  diagnostics.observe([frame], 3 * NAVI_CAN.report_interval_ns)
  assert diagnostics.report(4 * NAVI_CAN.report_interval_ns)['rx0:4b4']['count'] == 1


def test_ccnc_display_report_retains_transient_faults_and_counter_history_by_source():
  diagnostics = NaviCanDiagnostics()

  def frame(counter, hdp, fault=0, bus=2):
    raw = (counter << 16) | (hdp << 188) | (fault << 243)
    return CanData(0x162, raw.to_bytes(32, 'little'), bus)

  diagnostics.observe([frame(255, 0), frame(0, 0, 2), frame(1, 0)], 0)
  diagnostics.observe([frame(255, 1, bus=0), frame(255, 1, bus=0), frame(1, 0, bus=0)], 0, outgoing=True)
  report = diagnostics.report(NAVI_CAN.report_interval_ns)
  rx = report['rx2:162']
  assert (rx['counter_repeats'], rx['counter_jumps'], rx['hdp_changes'], rx['faults']) == (0, 0, 0, {'HDP': [2]})
  tx = report['tx0:162']
  assert (tx['counter_repeats'], tx['counter_jumps'], tx['hdp_changes'], tx['hdp']) == (1, 1, 1, 0)
  diagnostics.observe([frame(1, 1)], NAVI_CAN.report_interval_ns + 1)
  rx = diagnostics.report(NAVI_CAN.report_interval_ns * 2)['rx2:162']
  assert (rx['counter_repeats'], rx['hdp_changes'], rx['faults']) == (1, 1, {})


def test_ccnc_records_companion_icons_and_transient_steering_warning():
  diagnostics = NaviCanDiagnostics()
  stock = (254 << 16) | (5 << 212) | (2 << 224) | (2 << 134) | (26 << 139) | (3 << 164)
  next_frame = (255 << 16) | (2 << 212) | (2 << 224)
  diagnostics.observe([CanData(0x161, raw.to_bytes(32, 'little'), 2) for raw in (stock, next_frame)], 0)
  rx = diagnostics.report(NAVI_CAN.report_interval_ns)['rx2:161']
  assert (rx['hda_icon'], rx['lfa_icon'], rx['icon_changes']) == (2, 2, 1)
  assert rx['hands_warnings'] == [{'alert2': 2, 'alert3': 26, 'sound2': 3}]


def test_ccnc_edges_distinguish_can_clock_and_tx_and_cross_report_boundary():
  diag = NaviCanDiagnostics()
  names = ("FCA", "LSS", "HDA", "DAS")
  codes = sum(1 << (213 + 3 * NAVI_CAN.ccnc_fault_names.index(name)) for name in names)
  active = codes.to_bytes(32, 'little')
  step = NAVI_CAN.report_interval_ns
  diag.observe([CanData(0x162, active, 2)], 10, can_boot_ns=100)
  diag.observe([CanData(0x162, active, 2)], 20, can_boot_ns=110)
  diag.observe([CanData(0x162, active, 0)], 30, outgoing=True)
  report = diag.report(step + 10)
  assert report is not None
  faults = dict.fromkeys(names, 1)
  assert report['rx2:162']['alert_edges'] == [{'can_boot_ns': 100, 'state': faults}]
  assert report['tx0:162']['alert_edges'] == [{'mono_ns': 30, 'state': faults}]
  diag.observe([CanData(0x162, bytes(32), 2)], step + 11, can_boot_ns=step + 111)
  report = diag.report(2 * step + 10)
  assert report is not None
  assert report['rx2:162']['alert_edges'] == [{'can_boot_ns': step + 111, 'state': {}}]


def test_ccnc_flapping_is_bounded_and_keeps_first_and_last_transition():
  diag = NaviCanDiagnostics()
  count = NAVI_CAN.max_alert_edges + 10
  for i in range(count):
    data = ((1 - i % 2) << 134).to_bytes(32, 'little')
    diag.observe([CanData(0x161, data, 2)], i, can_boot_ns=100 + i)
  report = diag.report(NAVI_CAN.report_interval_ns)
  assert report is not None
  rx = report['rx2:161']
  assert rx['missed_edges'] == 10 and len(rx['alert_edges']) == NAVI_CAN.max_alert_edges
  assert rx['alert_edges'][0] == {'can_boot_ns': 100, 'state': {'alert2': 1, 'alert3': 0}}
  assert rx['alert_edges'][-1] == {'can_boot_ns': 99 + count, 'state': {'alert2': 0, 'alert3': 0}}

from opendbc.car.can_definitions import CanData
from openpilot.selfdrive.addon.navi_can_diagnostics import NaviCanDiagnostics, REPORT_INTERVAL_NS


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

  assert diagnostics.report(REPORT_INTERVAL_NS - 1) is None
  report = diagnostics.report(REPORT_INTERVAL_NS)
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

  assert diagnostics.report(REPORT_INTERVAL_NS)['rx0:4b4']['count'] == 1
  assert diagnostics.report(2 * REPORT_INTERVAL_NS)['rx0:4b4'] == {
    'count': 0, 'payload_changes': 0, 'age_ms': 10000, 'max_gap_ms': 10000,
  }
  assert diagnostics.report(3 * REPORT_INTERVAL_NS) is None

  diagnostics.observe([frame], 3 * REPORT_INTERVAL_NS)
  assert diagnostics.report(4 * REPORT_INTERVAL_NS)['rx0:4b4']['count'] == 1

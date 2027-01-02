from concurrent.futures import Future
from unittest.mock import Mock

import pytest

from openpilot.common.testing import mutable_stub, stub
from openpilot.selfdrive.addon.cluster import cluster_tbt as tbt
from openpilot.selfdrive.navigation import offline_download


class Inputs(dict):
  def __init__(self):
    super().__init__(naviData=mutable_stub(active=1, currentRoadName=""),
                     gpsLocation=mutable_stub(longitude=127., latitude=36., speed=12., horizontalAccuracy=4., hasFix=True, bearingDeg=90.),
                     navVehiclePosition=mutable_stub(longitude=127., latitude=36., speed=12., status="ready"))
    self.valid = {"naviData": True, "gpsLocation": True, "gpsLocationExternal": False, "navVehiclePosition": False}
    self.alive = self.valid.copy()
    self.logMonoTime = dict.fromkeys(self.valid, 10_000_000_000)
    self.recv_time = dict.fromkeys(self.valid, 10.)


@pytest.fixture
def lookup(monkeypatch):
  submit = Mock(side_effect=lambda *_: Future())
  names = tbt.ClusterRoadName()
  monkeypatch.setattr(names._worker, "submit", submit)
  try:
    yield stub(sm=Inputs(), names=names, submit=submit)
  finally:
    names.close()


@pytest.mark.parametrize("value", ("", "  ", None, 7, "-", "미상", "null", "도로명 없음", "공주\u202e", "도로\n명", "가" * 129))
def test_unusable_phone_road_does_not_block_osm(lookup, value):
  lookup.sm["naviData"].currentRoadName = value
  assert not lookup.names.update(lookup.sm, 10., 1)
  lookup.submit.assert_called_once_with(tbt._lookup, 127., 36., 90.)
  lookup.names._pending.set_result("한밭대로")
  assert lookup.names.update(lookup.sm, 10.1, 1) == "한밭대로"
  assert lookup.sm["naviData"].currentRoadName == value


def test_phone_preempts_worker_and_late_result_is_discarded(lookup):
  names, sm = lookup.names, lookup.sm
  sm["naviData"].currentRoadName = "휴대폰 도로"
  assert names.update(sm, 10., 1) == "휴대폰 도로"
  lookup.submit.assert_not_called()
  sm["naviData"].currentRoadName = ""
  assert not names.update(sm, 10.1, 1)
  pending = names._pending
  assert not names.update(sm, 10.7, 1)
  lookup.submit.assert_called_once()
  sm["naviData"].currentRoadName = "새 도로"
  assert names.update(sm, 10.8, 1) == "새 도로"
  pending.set_result("이전 도로")
  sm["naviData"].active = 0
  assert not names.update(sm, 10.9, 1)
  assert lookup.submit.call_count == 2
  names._pending.set_result("지도 도로")
  assert names.update(sm, 11., 1) == "지도 도로"
  assert not names.update(sm, 12., 1)


def test_no_stale_name_across_route_change_outage_or_hidden_tbt(lookup):
  names, sm = lookup.names, lookup.sm
  assert not names.update(sm, 10., 1)
  names._pending.set_result("이전 도로")
  assert not names.update(sm, 10.1, 2)
  names._pending.set_result("현재 도로")
  assert names.update(sm, 10.2, 2) == "현재 도로"
  assert not names.update(sm, 10.3, None)
  assert not names.update(sm, 10.4, 2)
  names._pending.set_result("이전 도로")
  sm["gpsLocation"].hasFix = False
  assert not names.update(sm, 10.5, 2)
  sm.valid["navVehiclePosition"] = True
  assert not names.update(sm, 10.6, 2)  # No bearing on a first vehicle fix.
  sm.logMonoTime["navVehiclePosition"] = 11_000_000_000
  sm["navVehiclePosition"].longitude += .00015
  assert not names.update(sm, 11.1, 2)
  lookup.submit.assert_called_with(tbt._lookup, 127.00015, 36., pytest.approx(90.))


@pytest.mark.parametrize("lon, expected", [(127.00005, "한밭대로"), (127.001, "")])
def test_vehicle_handover_only_preserves_recent_nearby_heading(lookup, lon, expected):
  names, sm = lookup.names, lookup.sm
  assert not names.update(sm, 10., 1)
  names._pending.set_result("한밭대로")
  assert names.update(sm, 10.1, 1) == "한밭대로"
  sm["gpsLocation"].hasFix = False
  sm.valid["navVehiclePosition"] = True
  sm["navVehiclePosition"].longitude = lon
  assert names.update(sm, 10.5, 1) == expected
  if expected:
    lookup.submit.assert_called_with(tbt._lookup, lon, 36., 90.)
  else:
    lookup.submit.assert_called_once()
  assert not names.update(sm, 12., 1)


def test_map_job_failure_backs_off_but_does_not_delay_phone(lookup):
  names, sm = lookup.names, lookup.sm
  assert not names.update(sm, 10., 1)
  names._pending.set_exception(RuntimeError("lookup unavailable"))
  assert not names.update(sm, 10.1, 1)
  sm.logMonoTime["gpsLocation"] = 11_000_000_000
  assert not names.update(sm, 11., 1)
  lookup.submit.assert_called_once()
  sm["naviData"].currentRoadName = "한밭대로"
  assert names.update(sm, 11., 1) == "한밭대로"


def test_missing_or_corrupt_map_is_optional(tmp_path, monkeypatch):
  path = tmp_path / "korea.mbtiles"
  monkeypatch.setattr(offline_download, "map_path", lambda: path)
  assert tbt._lookup(127., 36., 90.) is None
  path.write_bytes(b"invalid")
  assert tbt._lookup(127., 36., 90.) is None
  assert tbt.road_text("한" * 31 + " 도로") == "한" * 31

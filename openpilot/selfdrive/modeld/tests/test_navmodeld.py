from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.cereal import log
from openpilot.selfdrive.modeld import navmodeld as daemon


class Messages(dict):
  update = Mock()
  def all_alive(self):
    return True

  def all_valid(self):
    return True


def test_manager_only_prepares_requested_n16_offroad():
  from openpilot.system.manager.process_config import managed_processes
  from openpilot.system.manager.process import PythonProcess
  process = managed_processes["navmodeld"]
  enabled = {"NavigationEnabled", "NavModelEnabled"}
  params = Mock(get_bool=enabled.__contains__)
  assert isinstance(process, PythonProcess) and process.module == daemon.__name__
  assert process.should_run(False, params, None)
  assert not process.should_run(True, params, None)
  for name in sorted(enabled):
    enabled.remove(name)
    assert not process.should_run(False, params, None)
    enabled.add(name)


@pytest.fixture
def job(monkeypatch):
  sm = Messages(deviceState=log.DeviceState.new_message(), pandaStates=[log.PandaState.new_message()])
  sm["pandaStates"][0].pandaType = "cuatro"
  sm["deviceState"].networkType = "wifi"
  params = Mock()
  params.get_bool.return_value = True
  monkeypatch.setattr(daemon, "chestnut_compiled", lambda: True)
  monkeypatch.setattr(daemon, "chestnut_present", lambda: True)
  monkeypatch.setattr(daemon.shutil, "disk_usage", lambda _: SimpleNamespace(free=12 * 1024**3, total=64 * 1024**3))
  return daemon.Preparation(params, sm)


@pytest.fixture
def prepare(monkeypatch):
  mock = Mock()
  monkeypatch.setattr(daemon, "prepare_nav_model", mock)
  return mock


@pytest.mark.parametrize("network,metered,allowed", [("wifi", True, False), ("cell5G", False, False), ("none", False, False),
                                                      ("wifi", False, True), ("ethernet", False, True)])
def test_download_network_guard_does_not_prevent_a_cached_build(job, network, metered, allowed):
  device = job.sm["deviceState"]
  device.networkType, device.networkMetered = network, metered
  job.check("compiling")
  if allowed:
    job.check("downloading")
    device.networkMetered = True
    job.next_check = 0.
  with pytest.raises(daemon.Pending, match="network"):
    job.check("downloading")


@pytest.mark.parametrize("case,reason", [
  ("started", "offroad"), ("ignition", "offroad"), ("unknown", "offroad"), ("stale", "offroad"), ("disabled", "offroad"),
  ("overheated", "cooling"), ("disconnected", "chestnut"), ("lfs", "stock_models"),
])
def test_prerequisite_missing(job, prepare, monkeypatch, case, reason):
  if case == "started":
    job.sm["deviceState"].started = True
  elif case == "ignition":
    job.sm["pandaStates"][0].ignitionCan = True
  elif case == "unknown":
    job.sm["pandaStates"][0].pandaType = "unknown"
  elif case == "stale":
    job.sm.all_alive = lambda: False
  elif case == "disabled":
    job.params.get_bool.side_effect = lambda key: key != "NavModelEnabled"
  elif case == "overheated":
    job.sm["deviceState"].thermalStatus = "overheated"
  elif case == "disconnected":
    monkeypatch.setattr(daemon, "chestnut_present", lambda: False)
  elif case == "lfs":
    monkeypatch.setattr(daemon, "chestnut_compiled", lambda: False)
  assert job.attempt() == daemon.PREP.retry_s
  assert job.state == reason
  prepare.assert_not_called()


def test_auto_retry_and_stop_on_success(job, prepare, monkeypatch):
  monkeypatch.setattr(daemon.shutil, "disk_usage", lambda _: SimpleNamespace(free=100, total=1000))
  prepare.side_effect = lambda progress: progress("compiling")
  assert job.attempt() == daemon.PREP.retry_s and job.state == "space"
  prepare.side_effect = ValueError("bad checksum")
  assert job.attempt() == daemon.PREP.failure_retry_s and job.state == "failed"
  prepare.side_effect = None
  assert not job.attempt() and job.state == "ready"
  job.params.put.assert_called_with("NavModelPrepState", "ready", block=True)

from dataclasses import replace
import errno
from unittest.mock import Mock, call

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.modeld import navmodeld as boot
from openpilot.selfdrive.modeld.nav_model_status import preparation_label


@pytest.fixture
def spinner(monkeypatch):
  widget = Mock()
  monkeypatch.setattr(boot, "Spinner", widget)
  return widget


@pytest.fixture
def params(monkeypatch, spinner):
  monkeypatch.setattr(boot, "chestnut_compiled", lambda: True)
  monkeypatch.setattr(boot, "chestnut_present", lambda: True)
  monkeypatch.setattr(boot.shutil, "disk_usage", lambda _: stub(free=12 * 1024**3, total=64 * 1024**3))
  return Mock(get_bool=Mock(side_effect={"NavigationEnabled": True}.__getitem__), get=Mock(return_value="main_ko"))


def build(_source, *, progress):
  for stage in ("checking", "source", "compiling", "testing", "verifying", "installing"):
    progress(stage)
  return boot.DEFAULT_OUTPUT


def last_state(params):
  return params.put.call_args.args[1]


def test_no_separate_offroad_worker():
  from openpilot.system.manager.process_config import managed_processes
  assert "navmodeld" not in managed_processes


@pytest.mark.parametrize("device,enabled,prepare_only,expected", [
  (True, True, False, 1), (True, False, False, 0), (False, True, False, 0), (True, True, True, 0),
])
def test_manager_prepares_on_device_before_starting_processes(monkeypatch, params, device, enabled, prepare_only, expected):
  from openpilot.system.manager import manager
  prepare = Mock(return_value=boot.DEFAULT_OUTPUT)
  monkeypatch.setattr(boot, "prepare_nav_model", prepare)
  params.get_bool.side_effect = lambda key: key == "NavigationEnabled" and enabled
  params.all_keys.return_value = []
  monkeypatch.setattr(manager, "AGNOS", device)
  monkeypatch.setattr(manager, "Params", lambda: params)
  monkeypatch.setattr(manager, "clear_log_files", Mock())
  monkeypatch.setattr(manager, "save_bootlog", Mock())
  monkeypatch.setattr(manager, "get_build_metadata", lambda: stub(release_channel=False))
  if prepare_only:
    monkeypatch.setenv("PREPAREONLY", "1")
  else:
    monkeypatch.delenv("PREPAREONLY", raising=False)

  # Stop before shared memory, registration or process creation can touch the real system.
  class StartIPC(Exception):
    pass
  monkeypatch.setattr(manager, "Paths", stub(shm_path=Mock(side_effect=StartIPC)))
  with pytest.raises(StartIPC):
    manager.manager_init()
  assert prepare.call_count == expected


def test_boot_needs_only_navigation_and_finishes_before_modeld(monkeypatch, params, spinner):
  prepare = Mock(side_effect=build)
  monkeypatch.setattr(boot, "prepare_nav_model", prepare)
  boot.prepare_at_boot(params)
  prepare.assert_called_once()
  # The strict get_bool fixture rejects any NOO, ignition, offroad or driving-state dependency.
  assert last_state(params) == "prepared"
  messages = [c.args[0] for c in spinner.return_value.update.call_args_list]
  assert any("1/4" in text for text in messages)
  assert any("2/4 tinygrad 빌드" in text for text in messages)
  assert any("3/4" in text for text in messages)
  spinner.return_value.close.assert_called_once()


def test_disabled_or_already_prepared_boot_has_no_compiler_or_spinner(monkeypatch, params, spinner):
  prepare = Mock(return_value=boot.DEFAULT_OUTPUT)
  monkeypatch.setattr(boot, "prepare_nav_model", prepare)
  params.get_bool.side_effect = {"NavigationEnabled": False}.__getitem__
  boot.prepare_at_boot(params)
  prepare.assert_not_called()
  params.put.assert_not_called()
  params.get_bool.side_effect = {"NavigationEnabled": True}.__getitem__
  boot.prepare_at_boot(params)
  assert last_state(params) == "prepared"
  spinner.assert_not_called()


@pytest.mark.parametrize("case,reason", [
  ("absent", "chestnut"), ("lfs", "stock_models"), ("low_disk", "space"), ("corrupt", "source_invalid"),
  ("error", "failed"), ("busy", "busy"), ("timeout", "timeout"),
])
def test_boot_continues_on_preparation_failure(monkeypatch, params, spinner, case, reason):
  prepare = Mock(side_effect=build)
  monkeypatch.setattr(boot, "prepare_nav_model", prepare)
  if case == "absent":
    monkeypatch.setattr(boot, "chestnut_present", lambda: False)
    monkeypatch.setattr(boot, "PREP", replace(boot.PREP, enumerate_s=0))
  elif case == "lfs":
    monkeypatch.setattr(boot, "chestnut_compiled", lambda: False)
  elif case == "low_disk":
    monkeypatch.setattr(boot.shutil, "disk_usage", lambda _: stub(free=100, total=1000))
  elif case == "corrupt":
    prepare.side_effect = boot.InvalidSource("bad ONNX")
  elif case == "error":
    prepare.side_effect = ValueError("checksum mismatch")
  elif case == "busy":
    prepare.side_effect = BlockingIOError()
  elif case == "timeout":
    monkeypatch.setattr(boot, "PREP", replace(boot.PREP, timeout_s=0))
  boot.prepare_at_boot(params)
  assert last_state(params) == reason
  if spinner.called:
    spinner.return_value.close.assert_called_once()


@pytest.mark.parametrize(("stage", "reason"), list(boot.BUILD_ERRORS.items()))
def test_failure_stage_survives_until_atc_reporting(monkeypatch, params, stage, reason):
  def fail(_source, *, progress):
    progress(stage)
    raise ValueError("not exposed in status")
  monkeypatch.setattr(boot, "prepare_nav_model", fail)
  boot.prepare_at_boot(params)
  assert last_state(params) == reason
  assert "실패" in preparation_label(reason, True)


def test_no_space_during_installation_is_reported(monkeypatch, params):
  monkeypatch.setattr(boot, "prepare_nav_model", Mock(side_effect=OSError(errno.ENOSPC, "full")))
  boot.prepare_at_boot(params)
  assert last_state(params) == "space"


def test_enumeration_and_heartbeat(monkeypatch, params, capsys):
  clock = [1.]
  monkeypatch.setattr(boot, "time", stub(monotonic=lambda: clock[0], sleep=lambda dt: clock.__setitem__(0, clock[0] + dt)))
  monkeypatch.setattr(boot, "chestnut_present", lambda: clock[0] >= 1.5)
  job = boot.Preparation(params)
  job.check("source")
  job.check("compiling")
  assert "Waiting for Chestnut" in capsys.readouterr().out
  calls = params.put.call_count
  clock[0] = 5.
  job.check("compiling")
  assert params.put.call_count == calls
  clock[0] = 8.
  job.check("compiling")
  assert last_state(params) == "compiling:7"
  assert "7초" in preparation_label(last_state(params), True)
  assert "7s" in capsys.readouterr().out
  monkeypatch.setattr(boot, "chestnut_present", lambda: False)
  clock[0] = 9.
  with pytest.raises(boot.Pending, match="chestnut"):
    job.check("compiling")


@pytest.mark.parametrize("active", ["ChestnutActive", "ChestnutLoading"])
def test_manual_job_cannot_use_a_busy_gpu(params, active):
  params.get_bool.side_effect = {"NavigationEnabled", active}.__contains__
  with pytest.raises(boot.Pending, match="busy"):
    boot.Preparation(params, manual=True).check("source")


@pytest.mark.parametrize("enabled,exists,broken,expected", [
  (True, True, False, "loaded"), (True, True, True, "load_failed"),
  (True, False, False, "missing"), (False, True, False, "disabled"),
])
def test_loader_uses_verified_model_or_stock_without_compiling(monkeypatch, params, enabled, exists, broken, expected):
  from openpilot.selfdrive.modeld import modeld
  monkeypatch.setattr(modeld, "wait_for_chestnut", Mock())
  monkeypatch.setattr(modeld, "NAV_MODEL_PATH", Mock(is_file=Mock(return_value=exists)))
  prepare = Mock(side_effect=AssertionError("No compilation in modeld"))
  monkeypatch.setattr(boot, "prepare_nav_model", prepare)
  nav, stock = Mock(navigation=True), Mock(navigation=False)
  if broken:
    nav.warmup.side_effect = ValueError("bad jit")
  factory = Mock(side_effect=lambda *_args, navigation=False: nav if navigation else stock)
  monkeypatch.setattr(modeld, "ModelState", factory)
  loaded, result = modeld.load_chestnut(params, 1344, 760, enabled)
  assert result == expected
  assert loaded is (nav if expected == "loaded" else stock)
  if enabled and exists:
    nav.warmup.assert_called_once()
    assert last_state(params) == ("load_failed" if broken else "ready")
  else:
    nav.warmup.assert_not_called()
    params.put.assert_not_called()
  if loaded is stock:
    assert factory.call_args == call(1344, 760, True)
    stock.warmup.assert_called_once()
  prepare.assert_not_called()


@pytest.mark.parametrize("enabled,exists", [(False, True), (True, False)])
@pytest.mark.parametrize("previous", ["loading", "ready", "load_failed"])
def test_stock_session_clears_previous_nav_load(monkeypatch, params, enabled, exists, previous):
  from openpilot.selfdrive.modeld import modeld
  monkeypatch.setattr(modeld, "wait_for_chestnut", Mock())
  monkeypatch.setattr(modeld, "NAV_MODEL_PATH", Mock(is_file=Mock(return_value=exists)))
  params.get.return_value = previous
  factory = Mock()
  monkeypatch.setattr(modeld, "ModelState", factory)
  loaded, state = modeld.load_chestnut(params, 1344, 760, enabled)
  assert loaded is factory.return_value and state == ("missing" if enabled else "disabled")
  params.remove.assert_called_once_with("NavModelPrepState")


@pytest.mark.parametrize("reason", ["source_invalid", "space", "failed", "timeout", "interrupted", *set(boot.BUILD_ERRORS.values())])
def test_rejected_artifact_does_not_hide_boot_failure(monkeypatch, params, reason):
  from openpilot.selfdrive.modeld import modeld
  monkeypatch.setattr(modeld, "wait_for_chestnut", Mock())
  monkeypatch.setattr(modeld, "NAV_MODEL_PATH", Mock(is_file=Mock(return_value=True)))
  params.get.return_value = reason
  factory = Mock()
  monkeypatch.setattr(modeld, "ModelState", factory)
  loaded, state = modeld.load_chestnut(params, 1344, 760, True)
  assert loaded is factory.return_value and state == "load_failed"
  factory.assert_called_once_with(1344, 760, True)
  loaded.warmup.assert_called_once()
  params.put.assert_not_called()
  params.remove.assert_not_called()

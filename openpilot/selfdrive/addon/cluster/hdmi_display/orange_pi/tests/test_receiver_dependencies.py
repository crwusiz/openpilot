from dataclasses import replace
from pathlib import Path
import subprocess
import sys

import pytest

from openpilot.common.testing import stub
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_jitter, receiver_dependencies as deps


@pytest.fixture
def pins(monkeypatch, tmp_path):
  values = deps.requirements()
  monkeypatch.setattr(deps, "PACKAGE", replace(deps.PACKAGE, directory=tmp_path, deps_root=tmp_path / "media packages"))
  monkeypatch.setattr(deps, "import_module", lambda _: stub(__version__=values["pygame"]))
  (tmp_path / "requirements.txt").write_text("".join(f"{k}=={v}\n" for k, v in values.items()), encoding="ascii")
  return values


def test_jitter_support_follows_the_receiver_pin_and_keeps_legacy_pcs(pins, tmp_path):
  legacy = {"1.14.0", "1.15.0", "1.17.2"}
  assert h264_jitter.JITTER.supported_versions == legacy | {pins["aiortc"]}
  req = tmp_path / "requirements.txt"
  req.write_text(req.read_text().replace(f"aiortc=={pins['aiortc']}", "aiortc==99.0.0"), encoding="ascii")
  assert h264_jitter._supported_versions() == legacy | {"99.0.0"}
  req.write_text("aiortc>=99", encoding="ascii")
  assert h264_jitter._supported_versions() == legacy
  req.unlink()
  assert h264_jitter._supported_versions() == legacy


@pytest.fixture
def media_pins(monkeypatch):
  aiortc = pytest.importorskip("aiortc")
  av = pytest.importorskip("av")
  pins = {"aiortc": aiortc.__version__, "av": av.__version__}
  monkeypatch.setattr(deps, "requirements", lambda: pins)
  return pins


@pytest.mark.parametrize("package", ["aiortc", "av"])
def test_jitter_check_rejects_stale_installs_even_for_supported_versions(media_pins, package):
  media_pins[package] = "99.0.0"
  with pytest.raises(RuntimeError, match=rf"Version mismatch: {package}=.* expected=99\.0\.0"):
    deps.check_jitter()


def test_jitter_check_decodes_the_recovered_picture(media_pins, capsys):
  if media_pins["aiortc"] not in h264_jitter.JITTER.supported_versions:
    pytest.skip("unsupported local aiortc version")
  rgb = deps.check_jitter()
  assert rgb.shape == (16, 16, 3) and not rgb.any()
  assert "recovery=complete_idr decode=ok" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["native", "deadline", "decode"])
def test_jitter_check_stops_an_incompatible_update(monkeypatch, media_pins, failure):
  from aiortc.codecs.h264 import H264Decoder
  monkeypatch.setattr(h264_jitter, "JITTER", replace(h264_jitter.JITTER, supported_versions=frozenset({media_pins["aiortc"]})))
  if failure == "native":
    monkeypatch.setattr(h264_jitter, "install_h264_jitter_recovery", lambda _: None)
  elif failure == "deadline":
    monkeypatch.setattr(h264_jitter.H264JitterRecovery, "_arm_deadline", lambda *_: None)
  else:
    monkeypatch.setattr(H264Decoder, "decode", lambda *_: [])
  reason = {"native": "complete_idr unavailable", "deadline": "IDR hold", "decode": "unexpected recovered"}[failure]
  with pytest.raises(RuntimeError, match=f"jitter check failed .*{reason}"):
    deps.check_jitter()


@pytest.mark.parametrize("invalid", ["", "aiortc>=1.17", "--extra-index-url option", "aiortc==1.4\naiortc==1.4",
                                     "aiortc==1.4; some-marker", "something==1.0"])
def test_missing_ambiguous_or_unsupported_pins_fail_before_install(pins, invalid, monkeypatch):
  (deps.PACKAGE.directory / "requirements.txt").write_text(invalid, encoding="ascii")
  monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("unexpected installation"))
  with pytest.raises(ValueError):
    deps.install()
  assert not deps.PACKAGE.deps_root.exists()


def test_cache_identity_changes_with_pins_and_reverts_on_rollback(pins, monkeypatch):
  path = deps.package_dir(pins)
  path.mkdir(parents=True)
  req = deps.PACKAGE.directory / "requirements.txt"
  content = req.read_text()
  req.write_text("# change order and comments\n" + "\n".join(reversed(content.upper().splitlines())), encoding="ascii")
  assert deps.package_dir(deps.requirements()) == path
  monkeypatch.setattr(sys, "path", sys.path.copy())
  req.write_text(content.replace(f"aiortc=={pins['aiortc']}", "aiortc==2.1.0"), encoding="ascii")
  deps.activate()
  assert str(path) not in sys.path
  req.write_text(content, encoding="ascii")
  deps.activate()
  assert sys.path[0] == str(path)


def test_version_mismatch_is_a_failure_even_with_importable_codec(pins, monkeypatch):
  monkeypatch.setattr(deps, "versions", lambda: dict(pins, aiortc="1.14.0", av="16.1.0"))
  with pytest.raises(RuntimeError, match=r"aiortc=1\.14\.0 expected=.*av=16\.1\.0 expected="):
    deps.check()


@pytest.mark.parametrize("drift", [True, False])
def test_installed_receiver_only_samples_once_per_process(pins, monkeypatch, drift):
  measured = []

  def versions():
    measured.append(True)
    return dict(pins, aiortc="0.0.0") if drift else pins

  monkeypatch.setattr(deps, "PACKAGE", replace(deps.PACKAGE, directory=Path("/opt/cluster-receiver")))
  monkeypatch.setattr(deps, "requirements", lambda: pins)
  monkeypatch.setattr(deps, "versions", versions)
  deps.repair_needed.cache_clear()
  try:
    assert deps.repair_needed() is drift
    assert deps.repair_needed() is drift
    assert measured == [True]
  finally:
    deps.repair_needed.cache_clear()


def test_ubuntu_sdl_is_never_replaced_by_a_wheel(pins, monkeypatch):
  monkeypatch.setattr(deps, "import_module", lambda _: stub(__version__="0.0.0"))
  with pytest.raises(RuntimeError, match="python3-pygame"):
    deps.install()
  assert not deps.PACKAGE.deps_root.exists()


@pytest.mark.parametrize("failure", ["pip", "probe", "rename", None])
def test_install_verifies_before_activation_and_preserves_previous_on_failure(pins, failure, monkeypatch):
  target = deps.package_dir(pins)
  target.mkdir(parents=True)
  (target / "marker").write_text("active")
  commands = []

  def run(cmd, *, check):
    assert check and (target / "marker").read_text() == "active"
    commands.append(cmd)
    if "install" in cmd:
      assert "--target" in cmd and "--only-binary=:all:" in cmd
      assert "--break-system-packages" not in cmd and all("pygame" not in arg for arg in cmd)
      assert set(cmd[cmd.index("--target") + 2:]) == {f"{k}=={v}" for k, v in pins.items() if k != "pygame"}
      if failure == "pip":
        raise subprocess.CalledProcessError(1, cmd)
      candidate = Path(cmd[cmd.index("--target") + 1])
      assert not candidate.exists() and candidate.parent.parent == deps.PACKAGE.deps_root
      candidate.mkdir()
      (candidate / "marker").write_text("validated")
    else:
      assert cmd[-2] == "check" and (Path(cmd[-1]) / "marker").read_text() == "validated"
      if failure == "probe":
        raise subprocess.CalledProcessError(1, cmd)

  rename = Path.rename

  def fail_publish(source, dest):
    if source.name == "packages" and dest == target:
      raise OSError("publish failed")
    return rename(source, dest)

  monkeypatch.setattr(subprocess, "run", run)
  if failure == "rename":
    monkeypatch.setattr(Path, "rename", fail_publish)
  if failure:
    with pytest.raises((subprocess.CalledProcessError, OSError)):
      deps.install()
  else:
    deps.install()
  assert len(commands) == (1 if failure == "pip" else 2)
  assert list(deps.PACKAGE.deps_root.iterdir()) == [target]
  assert (target / "marker").read_text() == ("active" if failure else "validated")

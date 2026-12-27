"""Identify the receiver sources at startup without importing display libraries."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class PackageConfig:
  build_files: tuple[str, ...] = (
    "control_socket.py", "cluster_receiver.py", "display_controls.py", "navdy_confirmation.py", "receiver_dependencies.py",
    "hdmi_display.py", "hdmi_profiles.py", "receiver_build.py", "receiver_resources.py", "texture_presenter.py", "touch_status.py",
    "h264_protocol.py", "h264_jitter.py", "rtp_arrival.py", "h264_receiver.py", "h264_scene.py", "scene_layers.py", "camera_frame.py", "path_worker.py",
    "tbt_icons.py",
    "cluster_renderer.py", "cluster_render_support.py", "model_render_support.py", "hud_render_support.py", "color_support.py", "receiver_assets.txt",
  )
  retired_files: frozenset[str] = frozenset({"cluster_protocol.py", "frame_stream.py", "tcp_diagnostics.py", "atc_labels.py"})
  max_assets: int = 256
  asset_path: re.Pattern[str] = re.compile(r"""assets/(?:
    fonts/[a-zA-Z0-9_-]+\.ttf
    |(?:icons|icons_mici/longitudinal)/[a-zA-Z0-9_-]+\.png
    |nav_sdi/(?:roadLlimit_speed|school_zone|speed_(?:bump|camera(?:_limit)?|signal_camera)|[a-z][a-z0-9]*(?:_[a-z0-9]+)*_[1-9][0-9]*)\.png
    |navigation/direction_[a-z_]+\.png
    |nav_tbt/(?:direction_[a-z][a-z0-9]*(?:_[a-z0-9]+)*|by_type/(?:1[0-9]{3}|day_2_tbt_guide(?:[1-9][0-9]{0,2}|85_1)_color0))\.png
  )""", re.VERBOSE)
  checkout_sources: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "cluster_renderer.py": "../../cluster_renderer.py",
    "cluster_render_support.py": "../../cluster_render_support.py",
    "model_render_support.py": "../../../../model_render_support.py",
    "hud_render_support.py": "../../../../hud_render_support.py",
    "color_support.py": "../../../../color_support.py",
  }))


PACKAGE = PackageConfig()


def _runtime_source(directory, name):
  bundled = directory / name
  if name in PACKAGE.checkout_sources and not (bundled.exists() or bundled.is_symlink()):
    return directory / PACKAGE.checkout_sources[name]
  return bundled


def _asset_root(directory):
  directory = directory.absolute()
  assets = directory / "assets"
  if assets.is_dir() or assets.is_symlink() or len(directory.parents) < 4:
    return directory
  return directory.parents[3]  # Full checkout keeps the shared files under selfdrive/assets.


def package_digest(directory=None):
  """Hash the same normalized package bytes as deploy.sh, including shared files."""
  directory = Path(__file__).resolve().parent if directory is None else Path(directory)
  sources = {name: directory / name for name in ("README.md", "requirements.txt", "receiver_assets.txt", "cluster-hdmi.service", "cluster-navdy.service")}
  for pattern in ("*.py", "scripts/*.sh"):
    for path in directory.glob(pattern):
      if path.name not in PACKAGE.retired_files:
        sources[path.relative_to(directory).as_posix()] = path
  for name in PACKAGE.checkout_sources:
    if name not in sources:
      sources[name] = _runtime_source(directory, name)
  asset_root = _asset_root(directory)
  assets = (directory / "receiver_assets.txt").read_text(encoding="ascii").splitlines()
  if not assets or len(assets) > PACKAGE.max_assets or len(set(assets)) != len(assets):
    raise ValueError("Invalid receiver asset manifest")
  for name in assets:
    if PACKAGE.asset_path.fullmatch(name) is None:
      raise ValueError("Invalid receiver asset path")
    sources[name] = asset_root / name
  entries = []
  for name, path in sources.items():
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
      raise ValueError("Unsafe receiver package path")
    data = path.read_bytes()
    if not name.startswith("assets/"):
      data = re.sub(rb"\r(?=\n|$)", b"", data)
    entries.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
  return hashlib.sha256("".join(sorted(entries)).encode("ascii")).hexdigest()


class ReceiverVersion:
  def __init__(self, directory=None):
    self.directory = Path(__file__).resolve().parent if directory is None else Path(directory)
    self._fallback = None

  def sample(self):
    try:
      path = self.directory / "receiver-version"
      if path.is_symlink():
        raise ValueError("Unsafe receiver version")
      value = path.read_text(encoding="ascii").strip()
      match = re.fullmatch(r"(\d{14}) ([a-f0-9]{64})", value)
      if match:
        return {"pi_version": match[1], "pi_package_sha256": match[2]}
    except (OSError, UnicodeError, ValueError):
      pass
    if self._fallback is None:
      try:
        digest = package_digest(self.directory)
        self._fallback = {"pi_version": digest[:12], "pi_package_sha256": digest}
      except (OSError, UnicodeError, ValueError):
        self._fallback = {}
    return dict(self._fallback)


def _asset_snapshot(directory):
  aggregate = hashlib.sha256()
  missing = []
  try:
    names = (directory / "receiver_assets.txt").read_text(encoding="utf-8").splitlines()
  except (OSError, UnicodeError):
    return "assets_sha256=unavailable | missing_assets=manifest"
  if not names or len(names) > PACKAGE.max_assets or len(set(names)) != len(names) or any(
    PACKAGE.asset_path.fullmatch(name) is None for name in names
  ):
    return "assets_sha256=unavailable | missing_assets=invalid_manifest"
  asset_root = _asset_root(directory)
  for name in names:
    path = asset_root / name
    try:
      if path.is_symlink() or any((asset_root / parent).is_symlink() for parent in Path(name).parents):
        raise OSError("unsafe asset path")
      digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
      digest = "missing_or_unreadable"
      missing.append(name)
    aggregate.update(f"{name}\0{digest}\n".encode())
  return f"assets_sha256={aggregate.hexdigest()} | asset_files={len(names)} | missing_assets={','.join(missing) or 'none'}"


def source_fingerprint(directory=None):
  directory = Path(__file__).resolve().parent if directory is None else Path(directory)
  aggregate = hashlib.sha256()
  files = []
  missing = []
  unreadable = []
  for name in PACKAGE.build_files:
    try:
      digest = hashlib.sha256(_runtime_source(directory, name).read_bytes()).hexdigest()
    except FileNotFoundError:
      digest = "missing"
      missing.append(name)
    except OSError:
      digest = "unreadable"
      unreadable.append(name)
    aggregate.update(f"{name}\0{digest}\n".encode())
    files.append(f"{name}:{digest[:12]}")
  return (f"source_sha256={aggregate.hexdigest()} | files={','.join(files)}"
          + f" | missing={','.join(missing) or 'none'} | unreadable={','.join(unreadable) or 'none'} | {_asset_snapshot(directory)}")


if __name__ == "__main__":
  print(source_fingerprint())

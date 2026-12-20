"""Use the media wheels selected by this receiver's pinned requirements."""

import hashlib
from functools import cache
from importlib import import_module, metadata
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace


PACKAGE = SimpleNamespace(
  directory=Path(__file__).resolve().parent,
  installed_dir=Path("/opt/cluster-receiver"),
  deps_root=Path("/opt/cluster-receiver-deps"),
  modules={"aiortc": "aiortc", "av": "av", "numpy": "numpy", "pillow": "PIL", "opencv-python-headless": "cv2", "pygame": "pygame"},
)


def requirements():
  pins = {}
  for raw in (PACKAGE.directory / "requirements.txt").read_text(encoding="utf-8").splitlines():
    line = raw.partition("#")[0].strip()
    if not line:
      continue
    match = re.fullmatch(r"([\w-]+)\s*==\s*(\d+(?:\.\d+)+)", line.lower())
    if not match or match[1] not in PACKAGE.modules or match[1] in pins:
      raise ValueError(f"Invalid or duplicate receiver requirement: {line}")
    pins[match[1]] = match[2]
  if pins.keys() != PACKAGE.modules.keys():
    raise ValueError(f"Missing receiver requirements: {sorted(PACKAGE.modules.keys() - pins.keys())}")
  return pins


def package_dir(pins):
  # Restoring the previous requirements selects its previous packages too.
  data = "\n".join(f"{key}=={pins[key]}" for key in sorted(pins))
  return PACKAGE.deps_root / f"{sys.implementation.cache_tag}-{hashlib.sha256(data.encode()).hexdigest()[:24]}"


def activate(path=None):
  if path is None:
    if not PACKAGE.deps_root.is_dir():
      return
    path = package_dir(requirements())
  if path.is_dir() and not path.is_symlink():
    sys.path.insert(0, str(path))


def versions():
  result = {}
  for name, module in PACKAGE.modules.items():
    version = import_module(module).__version__
    if module == "cv2":
      # cv2 omits the wheel build revision in __version__.
      try:
        wheel = metadata.version(name)
      except metadata.PackageNotFoundError:
        wheel = ""
      if wheel.rpartition(".")[0] == version:
        version = wheel
    result[name] = version
  return result


def check_versions():
  actual = versions()
  mismatch = [f"{name}={actual[name]} expected={version}" for name, version in requirements().items() if actual[name] != version]
  if mismatch:
    raise RuntimeError("Version mismatch: " + ", ".join(mismatch))
  return " | ".join(f"{name}={version}" for name, version in actual.items())


@cache
def repair_needed():
  # Sample the running Pi process once on the status worker. A successful
  # update restarts the service and therefore invalidates the result.
  if PACKAGE.directory != PACKAGE.installed_dir:
    return False
  log = logging.getLogger("cluster_receiver")
  try:
    log.info("[CLUSTER_H264_DEPS] %s", check_versions())
  except Exception as error:
    log.warning("[CLUSTER_H264_DEPS] repair needed: %s", error)
    return True
  return False


def check(path=None):
  activate(path)
  print("[CLUSTER_H264_DEPS]", check_versions())

  import cv2
  import pygame
  from aiortc import RTCRtpSender
  from av import CodecContext, VideoFrame
  from PIL import Image
  if __package__:
    from .h264_jitter import h264_offer_codecs
  else:
    from h264_jitter import h264_offer_codecs

  if not h264_offer_codecs(RTCRtpSender.getCapabilities("video").codecs):
    raise RuntimeError("aiortc does not advertise H.264 constrained baseline")
  CodecContext.create("h264", "r").open()
  rgb = VideoFrame(4, 4, "yuv420p").to_ndarray(format="rgb24")
  image = Image.fromarray(cv2.resize(rgb, (2, 2)))
  pygame.image.frombuffer(image.tobytes(), image.size, image.mode)


def check_system(pins):
  # The system SDL build provides KMSDRM. Keep it visible to the HDMI service.
  if import_module("pygame").__version__ != pins["pygame"]:
    raise RuntimeError(f"Ubuntu python3-pygame must match pygame=={pins['pygame']}")


def install():
  pins = requirements()
  check_system(pins)
  target = package_dir(pins)
  PACKAGE.deps_root.mkdir(mode=0o755, exist_ok=True)
  if PACKAGE.deps_root.is_symlink() or target.is_symlink():
    raise RuntimeError("Unsafe receiver dependency path")
  with tempfile.TemporaryDirectory(prefix=".prepare-", dir=PACKAGE.deps_root) as tmp:
    prepared = Path(tmp) / "packages"
    wheels = [f"{name}=={version}" for name, version in pins.items() if name != "pygame"]
    subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-input",
                    "install", "--progress-bar", "off", "--only-binary=:all:", "--ignore-installed", "--target", str(prepared), *wheels], check=True)
    # Use a fresh interpreter so cached imports cannot make a bad install pass.
    subprocess.run([sys.executable, "-I", "-B", __file__, "check", str(prepared)], check=True)
    previous = Path(tmp) / "previous"
    if target.exists():
      target.rename(previous)
    try:
      prepared.rename(target)
    except OSError:
      if previous.exists():
        previous.rename(target)
      raise


if __name__ == "__main__":
  sys.path.insert(0, str(PACKAGE.directory))
  try:
    if sys.argv[1:] == ["install"]:
      os.umask(0o022)
      install()
    elif sys.argv[1:] == ["system"]:
      import_module("pip")
      check_system(requirements())
    elif sys.argv[1:2] == ["check"] and len(sys.argv) in (2, 3):
      check(Path(sys.argv[2]) if len(sys.argv) == 3 else None)
    else:
      raise ValueError("Expected check, system or install")
  except Exception as error:
    sys.exit(f"[CLUSTER_H264_DEPS] {error}")

"""Use the media wheels selected by this receiver's pinned requirements."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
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
from types import MappingProxyType
from typing import cast


@dataclass(frozen=True, slots=True)
class PackageConfig:
  directory: Path = Path(__file__).resolve().parent
  installed_dir: Path = Path("/opt/cluster-receiver")
  deps_root: Path = Path("/opt/cluster-receiver-deps")
  modules: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "aiortc": "aiortc", "av": "av", "numpy": "numpy", "pillow": "PIL", "opencv-python-headless": "cv2", "pygame": "pygame",
  }))


PACKAGE = PackageConfig()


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


@dataclass(frozen=True, slots=True)
class _ProbeTransport:
  state: str = "connected"


async def _probe_jitter():
  """Exercise the real RTP receive path without a peer, camera or worker thread."""
  from aiortc import RTCDtlsTransport, RTCRtpReceiver
  from aiortc.codecs.h264 import H264Decoder
  from aiortc.rtcrtpparameters import RTCRtpCodecParameters
  from aiortc.rtp import RtpPacket
  if __package__:
    from .h264_jitter import JITTER, install_h264_jitter_recovery
  else:
    from h264_jitter import JITTER, install_h264_jitter_recovery

  # The offline probe only needs the transport state. It never starts DTLS.
  rtc = RTCRtpReceiver("video", cast(RTCDtlsTransport, _ProbeTransport()))
  recovery = install_h264_jitter_recovery(rtc)
  if recovery is None:
    raise RuntimeError("complete_idr unavailable (native jitter buffer selected)")
  try:
    if recovery.receiver is not rtc or recovery.nack is None:
      raise RuntimeError("missing jitter deadline or NACK handler")
    # Queue encoded pictures for synchronous inspection. No transport is started.
    rtc._RTCRtpReceiver__codecs[96] = RTCRtpCodecParameters(mimeType="video/H264", clockRate=90000, payloadType=96)
    rtc._RTCRtpReceiver__decoder_thread = object()
    queue = rtc._RTCRtpReceiver__decoder_queue
    # One black 16x16 baseline frame encoded with x264, SPS/PPS/IDR in a STAP-A.
    payload = bytes.fromhex("78 0013 6742c01fdde840000003004000000a23c60ce0 0004 68ce0fc8 000a 6588843a2628000902e0")
    first = RtpPacket(payload_type=96, sequence_number=65534, timestamp=0, marker=1, payload=payload)
    key = RtpPacket(payload_type=96, sequence_number=0, timestamp=9000, marker=1, payload=payload)
    recovery.clock = lambda: 0.0
    await rtc._handle_rtp_packet(first, arrival_time_ms=0)
    if queue.qsize() != 1 or queue.get_nowait()[1].timestamp != 0:
      raise RuntimeError("initial IDR did not reach the decoder")
    # Lose 65535 across sequence wrap and stop sending. Advance the repair
    # deadline explicitly so checks are deterministic even on a busy Pi.
    await rtc._handle_rtp_packet(key, arrival_time_ms=100)
    if hasattr(rtc, "_retry_feedback"):
      await rtc._retry_feedback()
    if not queue.empty() or recovery.nack.missing != {65535} or recovery._timer is None:
      raise RuntimeError("missing packet did not trigger NACK and IDR hold")
    recovery.clock = lambda: JITTER.repair_grace_s + 0.01
    recovery._cancel_timer()
    await recovery._flush(key)
    if recovery.deadline_releases != 1 or recovery.resyncs != 1 or queue.qsize() != 1:
      raise RuntimeError("complete IDR was not recovered after loss")
    _, encoded = queue.get_nowait()
    pictures = H264Decoder().decode(encoded)
    if len(pictures) != 1 or pictures[0].pts != 9000 or (pictures[0].width, pictures[0].height) != (16, 16):
      raise RuntimeError("unexpected recovered H.264 picture")
    return pictures[0].to_ndarray(format="rgb24")
  finally:
    recovery.close()


def check_jitter():
  import aiortc
  import av
  pins = requirements()
  for name, version in (("aiortc", aiortc.__version__), ("av", av.__version__)):
    if version != pins[name]:
      raise RuntimeError(f"Version mismatch: {name}={version} expected={pins[name]}")

  if __package__:
    from .h264_jitter import h264_offer_codecs
  else:
    from h264_jitter import h264_offer_codecs

  if not h264_offer_codecs(aiortc.RTCRtpSender.getCapabilities("video").codecs):
    raise RuntimeError("aiortc does not advertise H.264 constrained baseline")
  versions_used = f"aiortc={aiortc.__version__} av={av.__version__}"
  try:
    rgb = asyncio.run(_probe_jitter())
  except Exception as error:
    raise RuntimeError(f"H.264 jitter check failed ({versions_used}): {error}") from error
  print(f"[CLUSTER_H264_DEPS] {versions_used} recovery=complete_idr decode=ok")
  return rgb


def check(path=None):
  activate(path)
  print("[CLUSTER_H264_DEPS]", check_versions())

  import cv2
  import pygame
  from PIL import Image
  rgb = check_jitter()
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
    elif sys.argv[1:] == ["check-jitter"]:
      activate()
      check_jitter()
    elif sys.argv[1:2] == ["check"] and len(sys.argv) in (2, 3):
      check(Path(sys.argv[2]) if len(sys.argv) == 3 else None)
    else:
      raise ValueError("Expected check, check-jitter, system or install")
  except Exception as error:
    sys.exit(f"[CLUSTER_H264_DEPS] {error}")

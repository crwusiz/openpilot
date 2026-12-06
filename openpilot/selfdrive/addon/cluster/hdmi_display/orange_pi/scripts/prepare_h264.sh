#!/usr/bin/env bash
# Prepare mandatory dependencies before replacing or stopping the live receiver.
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_pi_python
ready() {
  PYGAME_HIDE_SUPPORT_PROMPT=1 "$PI_PYTHON" - <<'PY'
import cv2
import pygame
from aiortc import RTCRtpSender
from av import CodecContext, VideoFrame
from PIL import Image

if not any(c.mimeType.lower() == "video/h264" for c in RTCRtpSender.getCapabilities("video").codecs):
  raise SystemExit("aiortc does not advertise H.264")
CodecContext.create("h264", "r").open()
rgb = VideoFrame(4, 4, "yuv420p").to_ndarray(format="rgb24")
image = Image.fromarray(cv2.resize(rgb, (2, 2)))
pygame.image.frombuffer(image.tobytes(), image.size, image.mode)
PY
}
if ready >/dev/null 2>&1; then
  printf '[CLUSTER_H264_DEPS] Receiver dependencies are available.\n'
  exit 0
fi
if command -v apt-get >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1; then
  printf '[CLUSTER_H264_DEPS] Preparing required H.264 dependencies before receiver replacement.\n'
  timeout --kill-after=5s 120s apt-get update || true
  timeout --kill-after=5s 180s apt-get install -y --no-install-recommends \
    python3-aiortc python3-av python3-numpy python3-pil python3-opencv python3-pygame || true
fi
if ready; then
  printf '[CLUSTER_H264_DEPS] Receiver dependencies are available.\n'
else
  printf '[CLUSTER_H264_DEPS] ERROR: Required H.264 dependencies are unavailable; receiver replacement cancelled.\n' >&2
  exit 1
fi
exit 0

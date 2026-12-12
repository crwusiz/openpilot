from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_jitter import H264JitterRecovery, install_h264_jitter_recovery

aiortc = pytest.importorskip("aiortc")
from aiortc.codecs.h264 import H264Decoder, H264Encoder, h264_depayload
from aiortc.jitterbuffer import JitterBuffer
from aiortc.rtp import RtpPacket
import av


def packet(seq, timestamp, payload, marker=True):
  rtp = RtpPacket(sequence_number=seq & 0xffff, timestamp=timestamp & 0xffffffff, marker=marker, payload=payload)
  rtp._data = h264_depayload(payload)
  return rtp


def adapter(clock, capacity=128):
  return H264JitterRecovery(JitterBuffer(capacity=capacity, is_video=True), lambda: clock[0])


@pytest.fixture(scope="module")
def encoded_video():
  # The cluster sender uses a 20 Hz camera and prepends SPS/PPS to its IDR.
  encoder = av.CodecContext.create("libx264", "w")
  encoder.width, encoder.height, encoder.pix_fmt = 224, 160, "yuv420p"
  encoder.time_base, encoder.bit_rate = Fraction(1, 20), 900000
  encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "scenecut=0:keyint=5:min-keyint=5:repeat-headers=1:slices=1"}
  background = np.random.default_rng(99).integers(0, 255, (160, 224, 3), dtype=np.uint8)
  packetizer = H264Encoder()
  stream = []
  seq = 65511
  for index in range(45):
    pixels = np.roll(background, index, axis=1)
    pixels[:32, :32, :] = index * 3
    frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
    frame.pts = index
    encoded, = encoder.encode(frame)
    payloads, timestamp = packetizer.pack(encoded)
    stream.append([packet(seq + j, timestamp, data, j == len(payloads) - 1) for j, data in enumerate(payloads)])
    seq += len(payloads)
  return stream


def replay(stream, recover, *, loss_at=None, repair=False):
  clock = [0.0]
  native = JitterBuffer(capacity=512 if aiortc.__version__ == "1.17.2" else 128, is_video=True)
  jitter = H264JitterRecovery(native, lambda: clock[0]) if recover else native
  decoder = H264Decoder()
  presentation_times = []
  decoded = {}
  for index, packets in enumerate(stream):
    arrivals = list(packets)
    if index == loss_at:
      arrivals.pop(0)
    if repair and index == loss_at + 1:
      arrivals.append(stream[loss_at][0])
    for offset, item in enumerate(arrivals):
      clock[0] = index * 0.05 + offset * 0.00001
      _, frames = jitter.add(item)
      if frames is None:
        continue
      for encoded in frames if isinstance(frames, list) else [frames]:
        for frame in decoder.decode(encoded):
          presentation_times.append(clock[0])
          decoded[frame.pts // 4500] = frame.to_ndarray().tobytes()
  return max(np.diff(presentation_times)), decoded, getattr(jitter, "resyncs", 0)


@pytest.mark.parametrize("loss_at", (6, 7, 8, 9))
def test_missing_p_fragment_resumes_at_complete_idr_with_valid_decoded_pixels(encoded_video, loss_at):
  native_gap, _, _ = replay(encoded_video, False, loss_at=loss_at)
  expected = replay(encoded_video, False)[1]
  bounded_gap, decoded, resyncs = replay(encoded_video, True, loss_at=loss_at)
  assert resyncs == 1 and 10 in decoded
  assert all(frame not in decoded for frame in range(loss_at, 10))
  assert all(pixels == expected[frame] for frame, pixels in decoded.items())
  assert bounded_gap <= 0.301 and native_gap > bounded_gap + 0.15


@pytest.mark.parametrize("reordered", (False, True))
def test_healthy_and_promptly_repaired_streams_keep_every_native_frame(encoded_video, reordered):
  loss = 6 if reordered else None
  expected = replay(encoded_video, False, loss_at=loss, repair=reordered)
  assert replay(encoded_video, True, loss_at=loss, repair=reordered) == expected


def test_large_idr_with_reordered_marker_resumes_only_after_all_fragments_arrive():
  clock = [0.0]
  jitter = adapter(clock)
  base = 65530
  timebase = 0xffff8000
  for seq in (0, 1, 3, 4):
    # A missing frame before the IDR, and a sequence-number wrap inside it.
    clock[0] = seq * 0.05
    jitter.add(packet(base + seq, timebase + seq * 4500, b"\x61\xb0"))
  ts = timebase + 9 * 4500
  headers = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01"  # SPS and PPS in one STAP-A
  clock[0] = 0.45
  jitter.add(packet(base + 5, ts, headers, False))
  jitter.add(packet(base + 6, ts, b"\x7c\x85\xb0", False))
  for seq in range(7, 104):
    jitter.add(packet(base + seq, ts, b"\x7c\x05\xb0", False))
  jitter.add(packet(base + 105, ts, b"\x7c\x45\xb0"))
  assert jitter.resyncs == 0
  jitter.add(packet(base + 104, ts, b"\x7c\x05\xb0", False))
  assert jitter.resyncs == 1
  # A late original of the lost pre-IDR frame belongs to the discarded range.
  jitter.add(packet(base + 106, ts + 4500, b"\x61\xb0"))
  origin = jitter.native._origin
  pli, frames = jitter.add(packet(base + 2, timebase + 2 * 4500, b"\x61\xb0"))
  assert not pli and not frames and jitter.native._origin == origin


@pytest.mark.parametrize("payloads", (
  (b"\x65\xb0",),  # IDR without the encoder headers
  (b"\x67\xb0", b"\x65\xb0"),
  (b"\x67\xb0", b"\x68\xb0", b"\x61\xb0"),
  (b"\x67\xb0", b"\x68\xb0", b"\x7c\x05\xb0", b"\x7c\x45\xb0"),
  (b"\x67\xb0", b"\x68\xb0", b"\x7c\x85\xb0"),
))
def test_partial_headers_predicted_and_truncated_frames_cannot_skip_a_gap(payloads):
  clock = [0.0]
  jitter = adapter(clock)
  for seq in (0, 1, 3, 4):
    clock[0] = seq * 0.05
    jitter.add(packet(seq, seq * 4500, b"\x61\xb0"))
  clock[0] = 0.5
  for index, data in enumerate(payloads):
    jitter.add(packet(5 + index, 40500, data, index == len(payloads) - 1))
  assert jitter.resyncs == 0


def test_install_is_scoped_to_supported_unstarted_video_buffers(monkeypatch):
  receiver = SimpleNamespace(_RTCRtpReceiver__jitter_buffer=JitterBuffer(128, is_video=True))
  if aiortc.__version__ in ("1.14.0", "1.15.0", "1.17.2"):
    enabled = install_h264_jitter_recovery(receiver)
    assert isinstance(enabled, H264JitterRecovery)
    assert receiver._RTCRtpReceiver__jitter_buffer is enabled
  assert install_h264_jitter_recovery(SimpleNamespace(_RTCRtpReceiver__jitter_buffer=JitterBuffer(16))) is None
  monkeypatch.setattr(aiortc, "__version__", "unknown")
  original = JitterBuffer(128, is_video=True)
  untouched = SimpleNamespace(_RTCRtpReceiver__jitter_buffer=original)
  assert install_h264_jitter_recovery(untouched) is None and untouched._RTCRtpReceiver__jitter_buffer is original

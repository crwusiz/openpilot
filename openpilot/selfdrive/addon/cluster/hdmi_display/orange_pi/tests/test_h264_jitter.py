from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_jitter import H264JitterRecovery, install_h264_jitter_recovery

aiortc = pytest.importorskip("aiortc")
from aiortc.codecs.h264 import H264Decoder, H264Encoder, h264_depayload
from aiortc.jitterbuffer import JitterBuffer
from aiortc.rtcrtpreceiver import NackGenerator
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
  # The native single-frame API retains the last image until the first
  # packet of the next one. Flush it so we can compare every pixel.
  if not recover and hasattr(native, "_prefetch"):
    last = stream[-1][-1]
    stream = [*stream, [packet(last.sequence_number + 1, last.timestamp + 4500, b"\x61\xb0")]]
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
  expected = replay(encoded_video, False)[1]
  gap, decoded, resyncs = replay(encoded_video, True, loss_at=loss, repair=reordered)
  assert len(expected) == len(encoded_video)
  assert decoded == expected and resyncs == 0
  assert gap <= (0.101 if reordered else 0.051)


@pytest.mark.parametrize("arrival", ("header_last", "marker_first", "duplicate"))
def test_first_idr_reordering_across_sequence_wrap_keeps_every_picture(encoded_video, arrival):
  first = encoded_video[0]
  assert first[0].sequence_number > first[-1].sequence_number
  changed = {"header_last": [*first[1:], first[0]],
             "marker_first": list(reversed(first)),
             "duplicate": [first[-1], first[1], *first]}[arrival]
  expected = replay(encoded_video, False)[1]
  gap, decoded, _ = replay([changed, *encoded_video[1:]], True)
  assert decoded == expected
  assert gap <= 0.051


def test_missing_initial_header_cannot_feed_dependent_pictures_to_the_decoder(encoded_video):
  clock = [0.0]
  jitter = adapter(clock)
  for i, packets in enumerate(encoded_video[:6]):
    clock[0] = i * 0.05
    for p in packets[1:] if i == 0 else packets:
      _, frames = jitter.add(p)
      if i < 5:
        assert not frames
  frame = frames[0] if isinstance(frames, list) else frames
  assert frame.timestamp == encoded_video[5][0].timestamp
  assert not jitter.waiting_for_idr and not jitter.initial_fragments


def test_startup_keeps_only_bounded_fragments_of_the_same_source_and_timestamp():
  jitter = adapter([0.0], capacity=8)
  for seq in range(20):
    assert not jitter.add(packet(seq, 0, b"\x65\x11"))[1]
  other = packet(21, 9000, b"\x65\x22")
  other.ssrc += 1
  assert not jitter.add(other)[1]
  assert not jitter.add(packet(21, 4500, b"\x65\x33"))[1]
  assert len(jitter.initial_fragments) == 8
  headers = packet(20, 9000, b"\x78\x00\x02\x67\x01\x00\x02\x68\x01", False)
  assert not jitter.add(headers)[1]
  correct = packet(21, 9000, b"\x65\x44")
  frames = jitter.add(correct)[1]
  frame = frames[0] if isinstance(frames, list) else frames
  assert frame.data == headers._data + correct._data
  assert not jitter.initial_fragments


def test_complete_marker_releases_last_picture_and_measures_packet_and_picture_gaps():
  clock = [0.0]
  jitter = adapter(clock)
  headers = packet(65534, 0, b"\x78\x00\x02\x67\x01\x00\x02\x68\x01", False)
  first = packet(65535, 0, b"\x7c\x85\xb0", False)
  last = packet(0, 0, b"\x7c\x45\xb0")
  assert not jitter.add(headers)[1]
  assert not jitter.add(last)[1]
  frames = jitter.add(first)[1]
  frame = frames[0] if isinstance(frames, list) else frames
  assert frame.timestamp == 0 and frame.data == headers._data + first._data + last._data
  assert jitter.native._origin == 1
  assert not jitter.add(last)[1]
  clock[0] = 0.06
  assert not jitter.add(packet(1, 4500, b"\x7c\x81\x11", False))[1]
  clock[0] = 0.08
  assert jitter.add(packet(2, 4500, b"\x7c\x41\x22"))[1]
  stats = jitter.take_metrics()
  assert stats["rtp_gap_max_ms"] == pytest.approx(60)
  assert stats["jitter_output_gap_max_ms"] == pytest.approx(80)
  assert stats["jitter_marker_frames"] == (0 if isinstance(frames, list) else 2)
  assert jitter.take_metrics() == {**stats, "rtp_gap_max_ms": 0, "jitter_output_gap_max_ms": 0}
  clock[0] = 0.48
  assert jitter.add(packet(3, 9000, b"\x61\xb0"))[1]
  assert jitter.take_metrics()["rtp_gap_max_ms"] == pytest.approx(400)


def test_complete_idr_after_a_stall_does_not_wait_another_repair_interval(encoded_video):
  clock = [0.0]
  jitter = adapter(clock)
  for item in encoded_video[0]:
    _, frames = jitter.add(item)
  assert frames
  clock[0] = 0.4
  for item in encoded_video[5]:
    _, frames = jitter.add(item)
  frame = frames[0] if isinstance(frames, list) else frames
  assert frame.timestamp == encoded_video[5][0].timestamp
  assert jitter.resyncs == 1


@pytest.mark.parametrize("lost_packets", (128, 600))
def test_native_overflow_cannot_deliver_a_picture_from_a_broken_reference_chain(encoded_video, lost_packets):
  clock = [0.0]
  jitter = adapter(clock)
  stream = encoded_video
  for item in stream[0]:
    _, frames = jitter.add(item)
  assert frames
  first = stream[0][-1].sequence_number + lost_packets + 1
  emitted = []
  resets = 0
  for i in range(1, 8):
    clock[0] = 1.0 + i * 0.05
    for item in stream[i]:
      pli, frames = jitter.add(packet(first, item.timestamp, item.payload, item.marker))
      resets += int(pli)
      first += 1
      if frames:
        emitted.extend(frame.timestamp // 4500 for frame in (frames if isinstance(frames, list) else [frames]))
  assert resets >= 1
  assert emitted == [5, 6, 7]
  assert jitter.take_metrics()["jitter_broken_references"] == 4
  clock[0] += 0.2
  late = packet(stream[0][-1].sequence_number + 1, stream[1][0].timestamp, stream[1][0].payload, False)
  pli, frames = jitter.add(late)
  assert not pli and not frames and jitter.native._origin == first & 0xffff
  assert jitter.take_metrics()["jitter_late_discards"] == 1


def nack_adapter(clock):
  receiver = SimpleNamespace(_RTCRtpReceiver__jitter_buffer=JitterBuffer(128, is_video=True),
                             _RTCRtpReceiver__nack_generator=NackGenerator())
  recovery = install_h264_jitter_recovery(receiver)
  if recovery is None:
    pytest.skip("native adapter disabled for this aiortc version")
  recovery.clock = lambda: clock[0]
  return recovery, receiver._RTCRtpReceiver__nack_generator


def test_small_loss_requests_one_retry_per_packet_including_sequence_wrap():
  clock = [0.0]
  recovery, nack = nack_adapter(clock)
  assert not nack.add(packet(65534, 0, b"\x61\xb0"))
  assert nack.add(packet(0, 4500, b"\x61\xb0")) and nack.missing == {65535}
  clock[0] = 0.02
  assert not nack.add(packet(1, 4500, b"\x61\xb0"))
  clock[0] = 0.05
  assert nack.add(packet(2, 9000, b"\x61\xb0")) and nack.missing == {65535}
  assert nack.add(packet(4, 9000, b"\x61\xb0"))
  clock[0] = 0.1
  assert nack.add(packet(5, 13500, b"\x61\xb0")) and nack.missing == {3}
  clock[0] = 0.15
  assert not nack.add(packet(6, 18000, b"\x61\xb0"))
  assert recovery.take_metrics()["jitter_nack_retries"] == 2


@pytest.mark.parametrize("reason", ("repaired", "expired", "ssrc", "large", "resynced", "uncached"))
def test_no_retry_for_repaired_superseded_or_unrecoverable_packets(reason):
  clock = [0.0]
  recovery, nack = nack_adapter(clock)
  assert not nack.add(packet(10, 0, b"\x61\xb0"))
  seq = 16 if reason == "large" else 12
  assert nack.add(packet(seq, 4500, b"\x61\xb0"))
  if reason == "repaired":
    assert not nack.add(packet(11, 0, b"\x61\xb0"))
  if reason == "resynced":
    recovery.native._origin = seq
  if reason == "uncached":
    for seq in range(13, 107):
      assert not nack.add(packet(seq, 4500, b"\x61\xb0"))
  clock[0] = 0.2 if reason == "expired" else 0.05
  next_packet = packet(seq + 1, 9000, b"\x61\xb0")
  if reason == "ssrc":
    next_packet.ssrc = 2
  assert not nack.add(next_packet)
  assert recovery.nack_retries == 0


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


@pytest.mark.parametrize("restart", ("expired", "timestamp", "ssrc"))
def test_late_original_after_two_repairs_cannot_reset_the_live_stream(restart):
  clock = [0.0]
  jitter = adapter(clock)
  base, ts = 65530, 0xffff8000
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\xb0"
  assert jitter.add(packet(base, ts, key))[1]
  for offset, frame in ((52, 6), (104, 12)):
    clock[0] += 0.3
    assert jitter.add(packet(base + offset, ts + frame * 4500, key))[1]
  assert jitter.resyncs == 2
  clock[0] = 1.5
  original = packet(base + 1, ts + 4500, b"\x61\xb0")
  pli, frames = jitter.add(original)
  assert not pli and not frames and jitter.native._origin == (base + 105) & 0xffff
  assert jitter.take_metrics()["jitter_late_discards"] == 1
  assert jitter.add(packet(base + 105, ts + 13 * 4500, b"\x61\xb0"))[1]

  # A real sender restart must still reach the native buffer.
  if restart == "expired":
    clock[0] = 4.0
  elif restart == "timestamp":
    original.timestamp = (ts + 14 * 4500) & 0xffffffff
  else:
    original.ssrc += 1
  assert jitter.add(original)[0]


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

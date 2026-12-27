import asyncio
from fractions import Fraction

import numpy as np
import pytest

from openpilot.common.testing import mutable_stub, stub
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_jitter import (
  JITTER, H264JitterRecovery, h264_offer_codecs, install_h264_jitter_recovery,
)

aiortc = pytest.importorskip("aiortc")
from aiortc.codecs import base
from aiortc.codecs.h264 import H264Decoder, H264Encoder, h264_depayload
from aiortc.jitterbuffer import JitterBuffer
from aiortc.rtcrtpreceiver import NackGenerator
from aiortc.rtp import RtpPacket
import av


def test_offer_uses_one_payload_type_matching_c4_constrained_baseline():
  async def offer():
    pc = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
    try:
      transceiver = pc.addTransceiver("video", direction="recvonly")
      transceiver.setCodecPreferences(h264_offer_codecs(aiortc.RTCRtpSender.getCapabilities("video").codecs))
      return (await pc.createOffer()).sdp.splitlines()
    finally:
      await pc.close()

  lines = asyncio.run(offer())
  [payload] = next(line for line in lines if line.startswith("m=video ")).split()[3:]
  assert f"a=rtpmap:{payload} H264/90000" in lines
  fmt = next(line for line in lines if line.startswith(f"a=fmtp:{payload} ")).lower()
  assert "profile-level-id=42e01f" in fmt and "packetization-mode=1" in fmt
  assert f"a=rtcp-fb:{payload} nack" in lines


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
  # 1.18 requires an explicit RTP payload limit. Match the previous packetizer.
  options = {"config": base.EncoderConfig(max_payload_size=1300)} if hasattr(base, "EncoderConfig") else {}
  stream = []
  seq = 65511
  for index in range(45):
    pixels = np.roll(background, index, axis=1)
    pixels[:32, :32, :] = index * 3
    frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
    frame.pts = index
    encoded, = encoder.encode(frame)
    payloads, timestamp = packetizer.pack(encoded, **options)
    stream.append([packet(seq + j, timestamp, data, j == len(payloads) - 1) for j, data in enumerate(payloads)])
    seq += len(payloads)
  return stream


def replay(stream, recover, *, loss_at=None, repair=False):
  clock = [0.0]
  native = aiortc.RTCRtpReceiver("video", stub(state="connected"))._RTCRtpReceiver__jitter_buffer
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
          assert isinstance(frame, av.VideoFrame) and frame.pts is not None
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
  assert stats["rtp_contiguous_gap_max_ms"] == pytest.approx(60)
  assert jitter.take_metrics() == {**stats, "rtp_gap_max_ms": 0, "jitter_output_gap_max_ms": 0, "rtp_contiguous_gap_max_ms": 0}
  clock[0] = 0.48
  assert jitter.add(packet(3, 9000, b"\x61\xb0"))[1]
  assert jitter.take_metrics()["rtp_gap_max_ms"] == pytest.approx(400)


def test_arrival_pause_across_feedback_and_rtp_wrap_excludes_missing_packets_and_capture_gaps():
  clock = [0.]
  jitter = adapter(clock)
  jitter.add(packet(65535, 2**32 - 4500, b"\x61\xb0"))
  jitter.take_metrics()
  clock[0] = 0.62
  jitter.add(packet(0, 0, b"\x61\xb0"))
  clock[0] += 0.75
  jitter.add(packet(2, 4500, b"\x61\xb0"))
  clock[0] += 0.88
  jitter.add(packet(3, 94500, b"\x61\xb0"))
  stats = jitter.take_metrics()
  assert stats["rtp_gap_max_ms"] == pytest.approx(880)
  assert stats["rtp_contiguous_gap_max_ms"] == pytest.approx(620)
  assert (stats["gap_start_pts"], stats["gap_end_pts"]) == (2**32 - 4500, 0)
  assert "gap_start_pts" not in jitter.take_metrics()
  clock[0] += 0.5
  jitter.add(packet(4, 94500, b"\x61\xb0"))
  fields = jitter.take_metrics()
  assert fields["gap_start_pts"] == fields["gap_end_pts"] == 94500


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


@pytest.mark.parametrize("base", [0, 0xfffff000])
@pytest.mark.parametrize("repair", [False, True])
def test_stale_picture_in_resumed_burst_preserves_short_repair_without_restarting_stall(base, repair):
  clock = [0.0]
  jitter = adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  predicted = b"\x61\x01"
  assert jitter.add(packet(65534, base, key))[1]
  clock[0] = 0.6
  assert jitter.add(packet(65535, base + 4500, predicted))[1]
  assert not jitter.add(packet(1, base + 13500, key))[1]  # Missing sequence zero.
  assert jitter._repair_deadline() == pytest.approx(0.70)
  if repair:
    clock[0] = 0.68
    assert jitter.add(packet(0, base + 9000, predicted))[1]
  clock[0] = 0.71
  _, frames = jitter.add(packet(2, base + 18000, predicted))
  assert frames
  assert jitter.resyncs == int(not repair)
  assert jitter.take_metrics()["jitter_burst_releases"] == int(not repair)


@pytest.mark.parametrize("advance", [0, 54000, -4500])
def test_source_pause_or_clock_reset_keeps_full_repair_grace(advance):
  clock = [0.0]
  jitter = adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  assert jitter.add(packet(1, 9000, key))[1]
  clock[0] = 0.6
  assert jitter.add(packet(2, 9000 + advance, key))[1]
  assert not jitter.add(packet(4, 18000 + advance, key))[1]
  assert jitter._repair_deadline() == pytest.approx(0.75)


def test_repair_grace_recovers_at_normal_cadence_even_after_latency_step():
  clock = [0.0]
  jitter = adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  assert jitter.add(packet(0, 0, key))[1]
  for i in range(1, 9):
    clock[0] = 0.55 + i * 0.05
    assert jitter.add(packet(i, i * 4500, key))[1]
  assert not jitter.add(packet(10, 45000, key))[1]
  assert jitter._repair_deadline() == pytest.approx(clock[0] + 0.15)
  clock[0] += 0.12
  assert jitter.add(packet(9, 40500, key))[1]
  assert jitter.resyncs == 0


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


def _install(receiver):
  if aiortc.__version__ not in JITTER.supported_versions:
    pytest.skip("native adapter disabled for this aiortc version")
  recovery = install_h264_jitter_recovery(receiver)
  assert isinstance(recovery, H264JitterRecovery)
  assert receiver._RTCRtpReceiver__jitter_buffer is recovery
  return recovery


def nack_adapter(clock):
  receiver = mutable_stub(_RTCRtpReceiver__jitter_buffer=JitterBuffer(128, is_video=True),
                          _RTCRtpReceiver__nack_generator=NackGenerator())
  recovery = _install(receiver)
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
  assert nack.add(packet(4, 9000, b"\x61\xb0")) and nack.missing == {3}
  clock[0] = 0.1
  assert nack.add(packet(5, 13500, b"\x61\xb0")) and nack.missing == {3}
  clock[0] = 0.15
  assert not nack.add(packet(6, 18000, b"\x61\xb0"))
  assert recovery.take_metrics()["jitter_nack_retries"] == 2


def test_new_loss_never_reissues_the_previous_range_even_across_wrap():
  clock = [0.0]
  recovery, nack = nack_adapter(clock)
  assert not nack.add(packet(65530, 0, b"\x61\xb0"))
  assert nack.add(packet(65533, 4500, b"\x61\xb0")) and nack.missing == {65531, 65532}
  assert nack.add(packet(1, 4500, b"\x61\xb0")) and nack.missing == {65534, 65535, 0}
  assert recovery.take_metrics()["jitter_nack_suppressed"] == 2
  assert nack.pending is None
  # A repair arriving out of order is not a new loss.
  assert not nack.add(packet(65532, 4500, b"\x61\xb0"))
  assert nack.add(packet(3, 9000, b"\x61\xb0")) and nack.missing == {2}


def test_overloaded_repair_window_yields_to_fresh_pictures_then_recovers():
  clock = [0.0]
  recovery, nack = nack_adapter(clock)
  assert not nack.add(packet(0, 0, b"\x61\xb0"))
  assert nack.add(packet(9, 4500, b"\x61\xb0")) and nack.missing == set(range(1, 9))
  assert not nack.add(packet(11, 9000, b"\x61\xb0"))
  assert not nack.missing and nack.pending is None
  assert recovery.take_metrics()["jitter_nack_suppressed"] == 9
  recovery.native._origin = 11
  assert nack.add(packet(13, 13500, b"\x61\xb0")) and nack.missing == {12}
  clock[0] = 0.04
  assert nack.add(packet(14, 13500, b"\x61\xb0")) and nack.missing == {12}
  assert not nack.add(packet(15, 13500, b"\x61\xb0"))


@pytest.mark.parametrize("kind", [1, 5])
@pytest.mark.parametrize("lost", [9, 10, 12])
def test_single_live_slice_burst_requests_exactly_one_range_and_counts_fills_across_wrap(kind, lost):
  clock = [1.0]
  recovery, nack = nack_adapter(clock)
  start = 65531
  header = packet(start - 1, 0, b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x01")
  assert not nack.add(header)
  recovery.add(header)
  clock[0] += 0.05
  first = packet(start, 4500, bytes([0x7c, 0x80 | kind, 1]), False)
  assert not nack.add(first)
  recovery.add(first)
  tail = packet(start + lost + 1, 4500, bytes([0x7c, 0x40 | kind, 2]))
  assert nack.add(tail) and nack.pending is None
  expected = {(start + i) & 0xffff for i in range(1, lost + 1)}
  assert nack.missing == expected and recovery.take_metrics()["jitter_slice_nacks"] == 1
  initial = recovery.slice_pending
  assert initial is not None and isinstance(initial.missing, frozenset)
  recovery.add(tail)
  clock[0] += 0.035
  for seq in sorted(expected):
    assert recovery.take_metrics()["jitter_slice_fills"] == 0
    part = packet(seq, 4500, bytes([0x7c, kind, 3]), False)
    assert not nack.add(part)
    recovery.add(part)
  assert recovery.take_metrics()["jitter_slice_fills"] == 1
  assert recovery.slice_pending is None and initial.missing == expected
  # Another burst in the same second must not add load to a struggling link.
  first = packet(start + lost + 2, 9000, b"\x7c\x81\x01", False)
  assert not nack.add(first)
  recovery.add(first)
  assert not nack.add(packet(start + 2 * lost + 3, 9000, b"\x7c\x41\x02"))
  assert recovery.slice_nacks == 1 and recovery.nack_suppressed == lost


@pytest.mark.parametrize("reason", ["large", "earlier", "cross_frame", "other_sender", "other_type", "new_slice",
                                    "end", "different_nal", "no_ring", "stale", "waiting", "marker"])
def test_slice_repair_does_not_expand_the_general_repair_window(reason):
  recovery, nack = nack_adapter([1.0])
  recovery.last_picture_at = 0.6 if reason == "stale" else 0.98
  recovery.waiting_for_idr = reason == "waiting"
  if reason == "earlier":
    previous = packet(8, 0, b"\x7c\x81\x01", False)
    assert not nack.add(previous)
    recovery.add(previous)
  first = packet(10, 4500, b"\x7c\x41\x01" if reason == "end" else b"\x7c\x81\x01", reason == "marker")
  nack.add(first)
  if reason != "no_ring":
    recovery.add(first)
  payload = {"new_slice": b"\x7c\x81\x01", "different_nal": b"\x7c\x45\x01"}.get(reason, b"\x7c\x41\x01")
  tail = packet(24 if reason == "large" else 21, 9000 if reason == "cross_frame" else 4500, payload)
  tail.ssrc += int(reason == "other_sender")
  tail.payload_type += int(reason == "other_type")
  assert not nack.add(tail) and not nack.missing and nack.pending is None
  assert recovery.slice_nacks == 0


@pytest.mark.parametrize("stale", [True, False])
def test_late_burst_packets_do_not_count_as_timely_slice_repair(stale):
  clock = [1.0]
  recovery, nack = nack_adapter(clock)
  recovery.waiting_for_idr = False
  recovery.last_picture_at = 0.95
  first = packet(0, 4500, b"\x7c\x81\x01", False)
  nack.add(first)
  recovery.add(first)
  assert nack.add(packet(11, 4500, b"\x7c\x41\x01"))
  if stale:
    clock[0] += 0.2
  else:
    recovery.native._origin = 12
  for i in range(1, 11):
    part = packet(i, 4500, b"\x7c\x01\x01", False)
    assert not nack.add(part)
    recovery.add(part)
  assert recovery.slice_nacks == 1 and not recovery.slice_fills and recovery.slice_pending is None


@pytest.mark.parametrize("complete", [True, False])
def test_fragment_burst_repair_decodes_only_complete_reference_pictures(encoded_video, complete):
  stream = encoded_video[:13]
  expected = replay(stream, False)[1]
  clock = [0.0]
  recovery, nack = nack_adapter(clock)
  decoder = H264Decoder()
  decoded, requests = {}, []

  def receive(part):
    if nack.add(part):
      requests.append(nack.missing.copy())
    _, frames = recovery.add(part)
    for picture in frames if isinstance(frames, list) else ([frames] if frames else []):
      for frame in decoder.decode(picture):
        assert isinstance(frame, av.VideoFrame) and frame.pts is not None
        decoded[frame.pts // 4500] = frame.to_ndarray().tobytes()

  missing = stream[5][3:13]
  for i, parts in enumerate(stream):
    clock[0] = i * 0.05
    for part in parts:
      if i != 5 or part not in missing:
        receive(part)
    if i == 5:
      assert requests == [{part.sequence_number for part in missing}]
      assert 5 not in decoded
      clock[0] += 0.03
      for part in reversed(missing if complete else missing[1:]):
        receive(part)
  assert recovery.slice_nacks == 1 and recovery.slice_fills == int(complete)
  assert decoded == {i: pixels for i, pixels in expected.items() if complete or not 5 <= i < 10}


@pytest.mark.parametrize("slice_start", (b"\x65\x01", b"\x7c\x85\x01"))
def test_loss_ending_at_idr_start_requests_only_the_preceding_packet(slice_start):
  recovery, nack = nack_adapter([0.0])
  assert not nack.add(packet(65520, 0, b"\x61\x01"))
  assert nack.add(packet(0, 9000, slice_start, len(slice_start) == 2))
  assert nack.missing == {65535} and nack.pending is None
  assert not nack.add(packet(2, 9000, b"\x7c\x45\x01"))
  assert recovery.take_metrics()["jitter_idr_nacks"] == 1


@pytest.mark.parametrize("payload", (b"\x61\x01", b"\x7c\x81\x01", b"\x7c\x05\x01"))
def test_large_loss_does_not_replay_a_previous_group_or_long_fragment_run(payload):
  recovery, nack = nack_adapter([0.0])
  assert not nack.add(packet(0, 0, b"\x61\x01"))
  assert not nack.add(packet(14, 9000, payload, False))
  assert not nack.missing and nack.pending is None
  assert recovery.take_metrics()["jitter_idr_nacks"] == 0


def test_large_old_loss_still_allows_one_small_repair_inside_the_new_idr():
  clock = [0.0]
  recovery, nack = nack_adapter(clock)
  base = 65524
  assert not nack.add(packet(base, 0, b"\x61\x01"))
  assert not nack.add(packet(base + 10, 4500, b"\x61\x01"))
  # The IDR starts after the old missing range. Only request its two lost
  # fragments, even when the sequence wraps in the middle of the picture.
  assert not nack.add(packet(base + 11, 9000, b"\x7c\x85\x01", False))
  assert nack.add(packet(base + 14, 9000, b"\x7c\x05\x01", False))
  assert nack.missing == {0, 1} and nack.pending is None
  assert not nack.add(packet(base + 16, 9000, b"\x7c\x45\x01"))
  assert not nack.add(packet(base + 18, 13500, b"\x61\x01"))
  assert recovery.take_metrics()["jitter_idr_nacks"] == 1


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


@pytest.mark.parametrize("later_marker", [False, True])
def test_large_idr_with_reordered_marker_resumes_only_after_all_fragments_arrive(later_marker):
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
  if later_marker:
    jitter.add(packet(base + 106, ts + 4500, b"\x61\xb0"))
  assert jitter.resyncs == 0
  jitter.add(packet(base + 104, ts, b"\x7c\x05\xb0", False))
  assert jitter.resyncs == 1
  # A late original of the lost pre-IDR frame belongs to the discarded range.
  if not later_marker:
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
  receiver = mutable_stub(_RTCRtpReceiver__jitter_buffer=JitterBuffer(128, is_video=True))
  if aiortc.__version__ in JITTER.supported_versions:
    _install(receiver)
  assert install_h264_jitter_recovery(stub(_RTCRtpReceiver__jitter_buffer=JitterBuffer(16))) is None
  monkeypatch.setattr(aiortc, "__version__", "unknown")
  original = JitterBuffer(128, is_video=True)
  untouched = stub(_RTCRtpReceiver__jitter_buffer=original)
  assert install_h264_jitter_recovery(untouched) is None and untouched._RTCRtpReceiver__jitter_buffer is original


def test_incompatible_receiver_keeps_both_native_objects(monkeypatch):
  rtc = aiortc.RTCRtpReceiver("video", stub(state="connected"))
  native = rtc._RTCRtpReceiver__jitter_buffer
  nack = rtc._RTCRtpReceiver__nack_generator
  if hasattr(rtc, "_retry_feedback"):
    monkeypatch.setattr(native, "give_up", None)
  else:
    monkeypatch.setattr(nack, "add", None)
  assert install_h264_jitter_recovery(rtc) is None
  assert rtc._RTCRtpReceiver__jitter_buffer is native and rtc._RTCRtpReceiver__nack_generator is nack


def _rtc_receiver():
  from aiortc import RTCRtpReceiver
  from aiortc.rtcrtpparameters import RTCRtpCodecParameters
  rtc = RTCRtpReceiver("video", stub(state="connected"))
  recovery = _install(rtc)
  assert recovery.nack is not None and rtc._RTCRtpReceiver__nack_generator is recovery.nack
  assert recovery.loop is asyncio.get_running_loop()
  rtc._RTCRtpReceiver__codecs[0] = RTCRtpCodecParameters(mimeType="video/H264", clockRate=90000, payloadType=0)
  # Inspect the real decoder queue synchronously, with no network or worker.
  rtc._RTCRtpReceiver__decoder_thread = object()
  return rtc, recovery, rtc._RTCRtpReceiver__decoder_queue


def test_missing_fragment_is_requested_again_without_another_rtp_packet():
  async def run():
    rtc, recovery, _ = _rtc_receiver()
    requests = []
    retried = asyncio.Event()

    async def request(ssrc, missing):
      requests.append((ssrc, missing))
      if len(requests) == 2:
        retried.set()

    rtc._send_rtcp_nack = request
    try:
      for seq in (65534, 1):
        await rtc._handle_rtp_packet(packet(seq, 4500, b"\x61\xb0"), arrival_time_ms=100)
      assert requests == [(0, [0, 65535])]
      await rtc._handle_rtp_packet(packet(65535, 4500, b"\x61\xb0"), arrival_time_ms=101)
      await asyncio.wait_for(retried.wait(), timeout=1)
      if hasattr(rtc, "_retry_feedback"):
        # Simulate a native retry tick after its 200 ms interval.
        recovery.nack.native.last_request -= 0.25
        await rtc._retry_feedback()
      assert requests == [(0, [0, 65535]), (0, [0])]
      assert not recovery.nack.add(packet(2, 9000, b"\x61\xb0"))
      assert recovery.nack._timer is None and recovery.nack_retries == 1
    finally:
      recovery.close()

  asyncio.run(run())


@pytest.mark.skipif(not hasattr(aiortc.RTCRtpReceiver, "_retry_feedback"), reason="aiortc before periodic video feedback")
def test_feedback_timeout_discards_broken_references_until_an_idr():
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    now = 0.0
    recovery.clock = lambda: now
    key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
    predicted = b"\x61\x03"
    plis = []

    async def request(ssrc):
      plis.append(ssrc)

    rtc._send_rtcp_pli = request
    try:
      # Feedback can run before a usable first header establishes the ring origin.
      await rtc._handle_rtp_packet(packet(65532, 0, b"\x65\x02"), arrival_time_ms=0)
      await rtc._retry_feedback()
      assert recovery.native._origin is None and queue.empty() and not plis
      await rtc._handle_rtp_packet(packet(65533, 4500, key), arrival_time_ms=50)
      assert queue.get_nowait()[1].timestamp == 0
      await rtc._handle_rtp_packet(packet(65535, 13500, predicted), arrival_time_ms=150)
      await rtc._retry_feedback()
      assert queue.empty() and not plis and not recovery.waiting_for_idr

      # Expire a gap during silence. The following P picture lacks a reference.
      # An old duplicate is the last arrival before the timeout.
      await rtc._handle_rtp_packet(packet(65533, 4500, key), arrival_time_ms=160)
      assert recovery.late_discards == 1
      received, codec, last = rtc._RTCRtpReceiver__last_packet
      rtc._RTCRtpReceiver__last_packet = (received - 1.2, codec, last)
      now = 1.2
      await rtc._retry_feedback()
      assert queue.empty() and plis == [last.ssrc] and recovery.waiting_for_idr
      assert recovery.broken_references == 1 and recovery.native._origin == 0
      await rtc._handle_rtp_packet(packet(65534, 9000, predicted), arrival_time_ms=1300)
      assert recovery.late_discards == 2 and queue.empty()

      await rtc._handle_rtp_packet(packet(0, 18000, predicted), arrival_time_ms=1350)
      assert queue.empty() and recovery.waiting_for_idr
      # After a long stall an intact IDR can resume immediately.
      await rtc._handle_rtp_packet(packet(2, 27000, key), arrival_time_ms=1400)
      await rtc._handle_rtp_packet(packet(3, 31500, predicted), arrival_time_ms=1600)
      assert recovery.resyncs == 1 and not recovery.waiting_for_idr
      assert [queue.get_nowait()[1].timestamp for _ in range(queue.qsize())] == [22500, 27000]
    finally:
      recovery.close()

  asyncio.run(run())


@pytest.mark.parametrize("reason", ["repair", "resync", "close", "disabled", "replaced", "expired", "packet_retry"])
def test_timed_retry_rechecks_current_receiver_and_pending_range(reason):
  async def run():
    rtc, recovery, _ = _rtc_receiver()
    requests = []

    async def request(ssrc, missing):
      requests.append((ssrc, missing))

    rtc._send_rtcp_nack = request
    recovery.clock = lambda: 0.0
    nack = recovery.nack
    assert not nack.add(packet(10, 0, b"\x61\xb0"))
    assert nack.add(packet(12, 4500, b"\x61\xb0"))
    timer = nack._timer
    assert timer is not None
    if reason == "close":
      recovery.close()
      assert timer.cancelled()
    else:
      # Let the deadline fire, then change the stream before the task runs.
      timer.cancel()
      nack._wake()
      recovery.clock = lambda: 0.2 if reason == "expired" else 0.05
      if reason == "repair":
        assert not nack.add(packet(11, 0, b"\x61\xb0"))
      elif reason == "resync":
        recovery.native._origin = 12
      elif reason == "disabled":
        rtc._enabled = False
      elif reason == "replaced":
        rtc._RTCRtpReceiver__nack_generator = NackGenerator()
      elif reason == "packet_retry":
        assert nack.add(packet(13, 9000, b"\x61\xb0"))
    await asyncio.sleep(0)
    assert not requests
    assert recovery.nack_retries == int(reason == "packet_retry")
    recovery.close()

  asyncio.run(run())


def test_repaired_run_reaches_native_decoder_before_another_packet(encoded_video):
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    packets = [p for frame in encoded_video[:4] for p in frame]
    missing = packets.pop(len(encoded_video[0]))
    for item in [*packets, missing]:
      await rtc._handle_rtp_packet(item, arrival_time_ms=100)
    await asyncio.sleep(0)
    assert queue.qsize() == 4
    decoder = H264Decoder()
    decoded = {}
    while not queue.empty():
      codec, frame = queue.get_nowait()
      assert codec.mimeType == "video/H264"
      picture, = decoder.decode(frame)
      decoded[picture.pts // 4500] = picture.to_ndarray().tobytes()
    assert decoded == replay(encoded_video[:4], False)[1]
    assert recovery.drained_frames == (2 if recovery.frame_class else 0)
    assert recovery._timer is None
    recovery.close()

  asyncio.run(run())


def test_single_large_idr_can_bridge_a_loss_older_than_the_sender_cache_without_prefetch():
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    assert recovery.native.capacity >= 256
    key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
    await rtc._handle_rtp_packet(packet(65530, 0, key), arrival_time_ms=0)
    assert queue.get_nowait()[1].timestamp == 0
    # Omit 65531, then deliver one IDR spanning more than the old 128 slots.
    start = 65532
    fragments = [key[:9], b"\x7c\x85\xb0", *([b"\x7c\x05\xb0"] * 130), b"\x7c\x45\xb0"]
    for idx, data in enumerate(fragments):
      assert queue.empty()
      item = packet(start + idx, 9000, data, idx == len(fragments) - 1)
      await rtc._handle_rtp_packet(item, arrival_time_ms=10)
    assert recovery.resyncs == 1 and recovery._timer is None
    assert queue.get_nowait()[1].timestamp == 9000
    recovery.close()
  asyncio.run(run())


@pytest.mark.parametrize("lost, marker_ms", [(1, 80), (9, 10), (9, 80), (9, 175)])
def test_verified_idr_counts_wait_from_first_evidence_of_a_gap(lost, marker_ms):
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    now = 0.
    recovery.clock = lambda: now
    key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
    base = 65531
    await rtc._handle_rtp_packet(packet(base, 0, key), arrival_time_ms=0)
    assert queue.get_nowait()[1].timestamp == 0
    # Both sides of sequence wrap. The first fragment reveals the hole
    # and starts the NACK grace even when the marker is delayed.
    now = 0.01
    await rtc._handle_rtp_packet(packet(base + lost + 1, 9000, key[:9], False), arrival_time_ms=10)
    now = marker_ms / 1000
    marker = packet(base + lost + 2, 9000, b"\x65\x02")
    await rtc._handle_rtp_packet(marker, arrival_time_ms=marker_ms)
    if marker_ms < 160:
      assert recovery._repair_deadline() == pytest.approx(0.16)
      for instant in (0.159, 0.161):
        now = instant
        assert recovery._timer is not None and queue.empty()
        recovery._cancel_timer()
        await recovery._flush(marker)
    assert recovery._timer is None and recovery.deadline_releases == int(marker_ms < 160)
    assert queue.get_nowait()[1].timestamp == 9000 and queue.empty()
    assert recovery.history_releases == recovery.burst_releases == 0
    recovery.close()
  asyncio.run(run())


@pytest.mark.parametrize("lost,repair", [(12, False), (13, False), (18, True), (50, False)])
def test_unrequested_burst_shortens_only_the_wait_for_a_verified_idr(lost, repair):
  clock = [0.]
  recovery, nack = nack_adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  base = 65529

  def submit(seq, timestamp, payload, marker=True):
    part = packet(base + seq, timestamp, payload, marker)
    assert not nack.add(part)
    return recovery.add(part)[1]

  assert submit(0, 0, key)
  clock[0] = .01
  assert not submit(lost + 1, 4500, b"\x61\x03")
  clock[0] = .06
  assert not submit(lost + 2, 9000, key)
  if repair:
    clock[0] = .09
    for i in range(1, lost + 1):
      frames = submit(i, 4500, b"\x61\x03", False)
    first = frames[0] if isinstance(frames, list) else frames
    assert first.timestamp == 4500 and not recovery.resyncs
  else:
    clock[0] = .109
    assert not submit(lost + 3, 13500, b"\x7c\x81\x01", False)
    clock[0] = .111
    frames = submit(lost + 4, 13500, b"\x7c\x41\x02")
    if lost <= 12:
      assert not frames
    else:
      first = frames[0] if isinstance(frames, list) else frames
      assert first.timestamp == 9000 and recovery.resyncs == 1
  assert recovery.take_metrics()["jitter_unrequested_releases"] == int(lost > 12 and not repair)
  assert recovery.history_releases == recovery.burst_releases == 0


def test_unrequested_burst_timer_flushes_a_verified_idr_during_radio_silence():
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
    now = 0.
    recovery.clock = lambda: now
    try:
      await rtc._handle_rtp_packet(packet(65530, 0, key), arrival_time_ms=0)
      assert queue.get_nowait()[1].timestamp == 0
      now = .01
      marker = packet(8, 9000, key)
      await rtc._handle_rtp_packet(marker, arrival_time_ms=10)
      assert recovery._repair_deadline() == pytest.approx(.11)
      for instant in (.109, .111):
        now = instant
        assert queue.empty() and recovery._timer is not None
        recovery._cancel_timer()
        await recovery._flush(marker)
      assert recovery._timer is None and recovery.unrequested_releases == 1
      assert queue.get_nowait()[1].timestamp == 9000 and queue.empty()
    finally:
      recovery.close()
  asyncio.run(run())


def test_second_requested_gap_preserves_normal_repair_grace():
  clock = [0.]
  recovery, nack = nack_adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  for seq, ts, payload, at in ((0, 0, key, 0.), (14, 4500, b"\x61\x03", .01), (16, 9000, b"\x65\x02", .05), (17, 13500, key, .06)):
    clock[0] = at
    part = packet(seq, ts, payload)
    assert bool(nack.add(part)) == (seq == 16)
    recovery.add(part)
  assert recovery._repair_deadline() == pytest.approx(.16)
  assert recovery.unrequested_releases == 0


def test_large_reordered_run_can_still_repair_after_two_camera_periods():
  clock = [0.]
  recovery = adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  assert recovery.add(packet(0, 0, key))[1]
  clock[0] = 0.01
  assert not recovery.add(packet(10, 9000, key))[1]
  clock[0] = 0.13
  for i in range(1, 10):
    _, frames = recovery.add(packet(i, 4500, b"\x61\x03", marker=i == 9))
  first = frames[0] if isinstance(frames, list) else frames
  assert first.timestamp == 4500 and recovery.resyncs == 0


@pytest.mark.parametrize("repair_before_idr", [False, True])
def test_partial_slice_repair_keeps_original_history_deadline_across_wrap(repair_before_idr):
  clock = [0.]
  recovery, nack = nack_adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  base = 65530

  def receive(seq, pts, payload, marker=True):
    part = packet(base + seq, pts, payload, marker)
    nack.add(part)
    return recovery.add(part)[1]

  assert receive(0, 0, key)
  clock[0] = 0.02
  assert not receive(1, 4500, b"\x7c\x81\x01", False)
  assert not receive(12, 4500, b"\x7c\x41\x01")
  assert recovery.slice_nacks == 1
  if not repair_before_idr:
    assert not receive(13, 9000, key)
  clock[0] = 0.055
  for i in range(2, 11):  # the final fragment of the ten-packet gap is still absent
    assert not receive(i, 4500, b"\x7c\x01\x01", False)
  if repair_before_idr:
    assert not receive(13, 9000, key)
  clock[0] = 0.1
  for i in range(14, 98):
    assert not receive(i, 13500, b"\x61\x01", False)
  frames = receive(98, 13500, b"\x61\x01", False)
  first = frames[0] if isinstance(frames, list) else frames
  assert first.timestamp == 9000 and recovery.history_releases == 1 and not recovery.slice_fills


def test_later_packet_exhausts_sender_history_while_a_small_loss_is_pending():
  clock = [0.]
  recovery = adapter(clock, capacity=256)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  assert recovery.add(packet(65534, 0, key))[1]
  assert not recovery.add(packet(0, 9000, key))[1]
  clock[0] = 0.01
  assert not recovery.add(packet(94, 13500, b"\x61\x03"))[1]
  _, frames = recovery.add(packet(95, 18000, b"\x61\x03"))
  frame = frames[0] if isinstance(frames, list) else frames
  assert frame.timestamp == 9000
  assert recovery.resyncs == 1 and recovery.take_metrics()["jitter_history_releases"] == 1
  # A reordered original must not roll back the decoder after the jump.
  assert not recovery.add(packet(65535, 4500, b"\x61\x03"))[1]
  assert recovery.late_discards == 1


@pytest.mark.parametrize("field", ["ssrc", "payload_type"])
def test_other_stream_cannot_exhaust_repair_history(field):
  clock = [0.]
  recovery = adapter(clock, capacity=256)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  assert recovery.add(packet(65534, 0, key))[1]
  assert not recovery.add(packet(0, 9000, key))[1]
  clock[0] = 0.01
  other = packet(95, 18000, b"\x61\x03")
  setattr(other, field, getattr(other, field) + 1)
  assert not recovery.add(other)[1]
  clock[0] = 0.08
  _, frames = recovery.add(packet(65535, 4500, b"\x61\x03"))
  frame = frames[0] if isinstance(frames, list) else frames
  assert frame.timestamp == 4500
  assert recovery.resyncs == recovery.history_releases == 0


@pytest.mark.parametrize("finish", ["deadline", "first_idr", "repaired", "closed"])
def test_complete_keyframe_behind_loss_has_a_real_deadline_during_radio_silence(finish):
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
    base = 0xffffffff - 4500
    if finish == "first_idr":
      await rtc._handle_rtp_packet(packet(65534, base, b"\x61\x03"), arrival_time_ms=0)
      assert queue.empty() and recovery.waiting_for_idr
    else:
      await rtc._handle_rtp_packet(packet(65534, base, key), arrival_time_ms=0)
      assert queue.get_nowait()[1].timestamp == 0
    await rtc._handle_rtp_packet(packet(0, base + 9000, key), arrival_time_ms=50)
    assert queue.empty() and recovery._timer is not None
    if finish == "closed":
      recovery.close()
    elif finish == "repaired":
      await rtc._handle_rtp_packet(packet(65535, base + 4500, b"\x61\x03"), arrival_time_ms=60)
    await asyncio.sleep(0.19)
    assert recovery._timer is None
    assert recovery.deadline_releases == int(finish in ("deadline", "first_idr"))
    if finish == "first_idr":
      # The timer-released IDR must also unblock aiortc's own keyframe gate.
      await rtc._handle_rtp_packet(packet(1, base + 13500, b"\x61\x03"), arrival_time_ms=250)
    timestamps = [queue.get_nowait()[1].timestamp for _ in range(queue.qsize())]
    assert timestamps == {"closed": [], "repaired": [4500, 9000], "deadline": [9000], "first_idr": [0, 4500]}[finish]
    recovery.close()

  asyncio.run(run())


@pytest.mark.parametrize("contiguous", [False, True])
def test_repairing_one_of_two_holes_does_not_cancel_a_later_keyframe(contiguous):
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
    predicted = b"\x61\x03"
    # Two missing pictures. Repair the first, then no more RTP for the whole grace period.
    for n in ([0, 2, 4, 1] if contiguous else [0, 3, 4, 1]):
      await rtc._handle_rtp_packet(packet(100 + n, n * 4500, key if n in (0, 4) else predicted), arrival_time_ms=10)
    await asyncio.sleep(0.19)
    actual = [queue.get_nowait()[1].timestamp for _ in range(queue.qsize())]
    assert actual == ([0, 4500, 9000, 18000] if contiguous else [0, 4500, 18000])
    assert recovery.deadline_releases == 1
    recovery.close()
  asyncio.run(run())


@pytest.mark.parametrize("second", ["complete", "reordered", "truncated", "contiguous"])
def test_two_blocked_idrs_in_a_single_burst_do_not_strand_the_new_picture(second):
  async def run():
    rtc, recovery, queue = _rtc_receiver()
    key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
    base = 65532
    start = 0xffffe000
    packets = [packet(base, start, key), packet(base + 2, start + 9000, key)]
    if second == "contiguous":
      packets.append(packet(base + 3, start + 13500, b"\x61\x03"))
    fragments = [packet(base + 4, start + 18000, key[:9], False),
                 packet(base + 5, start + 18000, b"\x7c\x85\x03", False),
                 packet(base + 6, start + 18000, b"\x7c\x45\x03")]
    if second == "reordered":
      fragments.reverse()
    if second == "truncated":
      fragments.pop(1)
    for item in [*packets, *fragments]:
      await rtc._handle_rtp_packet(item, arrival_time_ms=100)
    await asyncio.sleep(0.19)
    actual = [queue.get_nowait()[1].timestamp for _ in range(queue.qsize())]
    assert actual[0] == 0 and actual == sorted(set(actual))
    if second == "contiguous":
      assert actual == [0, 9000, 13500, 18000]
    else:
      assert actual[-1] == (9000 if second == "truncated" else 18000)
    assert recovery._timer is None
    recovery.close()
  asyncio.run(run())


def test_new_loss_does_not_request_uncached_older_packets_again():
  clock = [0.0]
  recovery, nack = nack_adapter(clock)
  assert not nack.add(packet(65533, 0, b"\x61\xb0"))
  assert nack.add(packet(65535, 0, b"\x61\xb0"))
  for seq in range(96):
    assert not nack.add(packet(seq, 4500, b"\x61\xb0"))
  assert nack.add(packet(97, 9000, b"\x61\xb0"))
  assert nack.missing == {96}
  assert recovery.nack_retries == 0


@pytest.mark.parametrize("change", ["none", "ssrc", "timestamp", "expired"])
def test_late_duplicate_of_an_already_repaired_picture_does_not_restart_decoder(change):
  clock = [0.0]
  recovery = adapter(clock)
  key = b"\x78\x00\x02\x67\x01\x00\x02\x68\x01\x00\x02\x65\x02"
  recovery.add(packet(65533, 0, key))
  for i in range(1, 122):
    clock[0] = i * 0.01
    recovery.add(packet(65533 + i, i * 900, b"\x61\x03"))
  origin = recovery.native._origin
  late = packet(65534, 900 if change != "timestamp" else 901, b"\x61\x03")
  if change == "ssrc":
    late.ssrc += 1
  if change == "expired":
    clock[0] += 4
  pli, frames = recovery.add(late)
  if change == "none":
    assert not pli and not frames and recovery.native._origin == origin
    assert recovery.late_discards == 1 and not recovery.waiting_for_idr
  else:
    assert pli and recovery.waiting_for_idr

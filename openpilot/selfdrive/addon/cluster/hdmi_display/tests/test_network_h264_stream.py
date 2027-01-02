import asyncio
from dataclasses import replace
from fractions import Fraction
import importlib.util
from pathlib import Path
import sys
import struct
from unittest.mock import Mock, call

import pytest

from openpilot.common.testing import mutable_stub, stub


SPS, PPS, IDR, PFRAME = b"\x67\x42\x11", b"\x68\xce\x12", b"\x65\x88\x13", b"\x41\x99\x14"
START = b"\x00\x00\x00\x01"


@pytest.fixture
def sender(monkeypatch):
  class NackResponder:
    def __init__(self, max_size=512):
      self.max_size = max_size
      self._next = None

    def next(self):
      return self._next

    def set_next(self, handler):
      self._next = handler

  class Base:
    def __init__(self, *args, **kwargs):
      self.options = kwargs
      self.connection_stopped_event = asyncio.Event()
      self.logger = Mock()
      self.receiver_reports = []

    def _add_producer_tracks(self, remote_sdp=None):
      self.remote_sdp = remote_sdp

    def _update_receiver_report(self, camera_type, ssrc, message):
      self.receiver_reports.append((camera_type, ssrc, message))

    def _set_event(self, event):
      event.set()

    async def stop(self):
      self.stopped = True

  monkeypatch.setitem(sys.modules, "teleoprtc.stream", stub(
    RTCSessionDescription=stub, WebRTCAnswerStream=Base, RtcpNackResponder=NackResponder,
  ))
  spec = importlib.util.spec_from_file_location("cluster_h264_sender_under_test",
                                               Path(__file__).parents[1] / "network_h264_stream.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  monkeypatch.setattr(module, "flog", Mock())
  return module


@pytest.mark.parametrize("separator", [b"\x00\x00\x01", START])
def test_annexb_mixed_start_codes_are_separate_checked_nal_units(sender, separator):
  data = START + SPS + separator + PPS + b"\x00\x00\x01" + IDR
  normalized, keyframe = sender.normalize_access_unit(data)
  assert normalized == START + SPS + START + PPS + START + IDR
  assert keyframe
  assert sender.normalize_access_unit(START + PFRAME) == (START + PFRAME, False)


def test_emulation_prevention_payload_is_preserved_and_annexb_padding_is_removed(sender):
  unit = IDR + b"\x00\x00\x03\x01\x22"
  assert sender.normalize_access_unit(b"\x00" + START + unit + b"\x00\x00") == (START + unit, True)


def test_end_of_sequence_header_is_valid_elementary_h264(sender):
  assert sender.normalize_access_unit(START + b"\x0a") == (START + b"\x0a", False)


def test_real_h264_idr_and_dependent_frames_decode_identically_after_normalization(sender):
  av = pytest.importorskip("av")
  np = pytest.importorskip("numpy")
  encoder = av.CodecContext.create("libx264", "w")
  encoder.width, encoder.height, encoder.pix_fmt = 160, 96, "yuv420p"
  encoder.time_base, encoder.framerate = Fraction(1, 20), Fraction(20)
  encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "keyint=20:scenecut=0"}
  packets = []
  for index in range(12):
    pixels = np.random.default_rng(index).integers(0, 256, (96, 160, 3), dtype=np.uint8)
    frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
    frame.pts = index
    packets.extend(encoder.encode(frame))
  packets.extend(encoder.encode(None))
  original, normalized = av.CodecContext.create("h264", "r"), av.CodecContext.create("h264", "r")
  expected, actual, keyframes = [], [], []
  for packet in packets:
    data, keyframe = sender.normalize_access_unit(bytes(packet))
    keyframes.append(keyframe)
    expected.extend(original.decode(av.Packet(bytes(packet))))
    actual.extend(normalized.decode(av.Packet(data)))
  expected.extend(original.decode(None))
  actual.extend(normalized.decode(None))
  assert len(expected) == len(actual) == 12
  assert any(keyframes) and not all(keyframes)
  for before, after in zip(expected, actual, strict=True):
    np.testing.assert_array_equal(before.to_ndarray(format="rgb24"), after.to_ndarray(format="rgb24"))


@pytest.mark.parametrize("data", [b"", b"raw data", b"garbage" + START + IDR, START, START + START + IDR,
                                  START + b"\x65", START + b"\x80\x10", START + b"\x00\x10", START + b"\x7c\x10"])
def test_invalid_access_units_are_rejected_before_native_packetization(sender, data):
  with pytest.raises(ValueError):
    sender.normalize_access_unit(data)


def test_access_unit_byte_and_nal_budgets_are_bounded(sender, monkeypatch):
  monkeypatch.setattr(sender, "H264", replace(sender.H264, max_access_unit_bytes=80))
  with pytest.raises(ValueError, match="byte budget"):
    sender.normalize_access_unit(START + IDR + b"\x11" * 80)
  monkeypatch.setattr(sender, "H264", replace(sender.H264, max_nal_units=2))
  with pytest.raises(ValueError, match="too many"):
    sender.normalize_access_unit(START + SPS + START + PPS + START + IDR)


def test_rtp_time_follows_capture_intervals_and_rebases_a_camera_clock_restart(sender):
  clock = sender.CaptureClock()
  assert [clock.pts(eof, fallback) for eof, fallback in [
    (1_000_000_000, 90000), (1_050_000_000, 90001), (1_100_000_000, 180000),
  ]] == [0, 4500, 9000]
  assert clock.pts(100_000_000, 0) == 13500
  assert clock.pts(150_000_000, 0) == 18000


def test_absent_capture_time_uses_packet_pts(sender):
  clock = sender.CaptureClock()
  assert clock.pts(None, 1234) == 1234
  assert clock.pts(None, 5734) == 5734


class Packet(bytes):
  pts = 0


def make_tracks(packets, send_count):
  sent = []
  config = mutable_stub(start_timestamp=0xFFFFFFF0, timestamp=0)
  native = mutable_stub(closed=False, send_frame=Mock(side_effect=AssertionError("FrameInfo path must not be used")))
  native.is_open = lambda: not native.closed
  native.is_closed = lambda: native.closed

  def send(data):
    sent.append((bytes(data), config.timestamp))
    native.closed = len(sent) >= send_count
    return True

  native.send = Mock(side_effect=send)
  producer = mutable_stub(readyState="live", request_keyframe=Mock(), note_video_submission=Mock(), video_timestamp_eof=None)
  pending = iter(packets)

  async def receive():
    data, eof = next(pending)
    producer.video_timestamp_eof = eof
    return Packet(data)

  producer.recv = receive
  return producer, native, config, sent


def test_sender_uses_explicit_wrapping_capture_timestamp_and_checked_track_send(sender):
  producer, native, config, sent = make_tracks([(START + IDR, 1_000_000_000),
                                               (b"\x00\x00\x01" + PFRAME, 1_050_000_000)], 2)
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert sent == [(START + IDR, 0xFFFFFFF0), (START + PFRAME, (0xFFFFFFF0 + 4500) & 0xFFFFFFFF)]
  assert producer.note_video_submission.call_args_list == [call(True), call(False)]
  native.send_frame.assert_not_called()
  assert stream.connection_stopped_event.is_set()


def test_invalid_input_requests_idr_and_does_not_forward_dependent_pictures(sender):
  producer, native, config, sent = make_tracks([(START, 1_000_000_000), (START + PFRAME, 1_050_000_000),
                                               (START + SPS + START + PPS + START + IDR, 1_100_000_000)], 1)
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert [data for data, _pts in sent] == [START + SPS + START + PPS + START + IDR]
  producer.request_keyframe.assert_called_once()
  assert producer.note_video_submission.call_args_list == [call(False), call(False), call(True)]
  assert any("Invalid access unit" in call.args[0] for call in sender.flog.call_args_list)


def test_connection_closed_during_camera_wait_cannot_enter_native_send(sender):
  producer, native, config, sent = make_tracks([], 1)

  async def receive():
    native.closed = True
    return Packet(START + IDR)

  producer.recv = receive
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert not sent
  native.send.assert_not_called()
  assert stream.connection_stopped_event.is_set()


def test_native_send_exception_disconnects_the_session_and_surfaces_an_error(sender):
  producer, native, config, _sent = make_tracks([(START + IDR, 1_000_000_000)], 1)
  native.send.side_effect = RuntimeError("Track is not open")
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert stream.connection_stopped_event.is_set()
  assert any("[CLUSTER_H264_SEND_ERROR]" in call.args[0] for call in sender.flog.call_args_list)


def test_transient_native_send_false_keeps_the_session_and_live_dependent_pictures(sender):
  producer, native, config, sent = make_tracks([(START + IDR, 1_000_000_000),
                                               (START + PFRAME, 1_050_000_000), (START + PFRAME, 1_100_000_000)], 3)
  send = native.send.side_effect

  def intermittent(data):
    send(data)
    return len(sent) != 1

  native.send.side_effect = intermittent
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert [data for data, _pts in sent] == [START + IDR, START + PFRAME, START + PFRAME]
  assert producer.note_video_submission.call_args_list == [call(False), call(False), call(False)]
  producer.request_keyframe.assert_not_called()
  logs = [call.args[0] for call in sender.flog.call_args_list]
  assert any("[CLUSTER_H264_SEND_BACKPRESSURE]" in line for line in logs)
  assert any("[CLUSTER_H264_SEND_RECOVERED]" in line for line in logs)
  assert not any("[CLUSTER_H264_SEND_ERROR]" in line for line in logs)


def test_sustained_native_send_false_does_not_reset_an_open_session_or_force_keyframes(sender, monkeypatch):
  producer, native, config, sent = make_tracks([(START + PFRAME, index * 50_000_000) for index in range(1, 7)], 6)
  clock = [0.0]
  monkeypatch.setattr(sender, "time", stub(monotonic=lambda: clock[0]))
  receive, send = producer.recv, native.send.side_effect
  arrivals = iter([0.0, 0.9, 1.1, 2.1, 3.2, 3.3])

  async def receive_live():
    clock[0] = next(arrivals)
    # Yield just as a live camera does so signaling/feedback can keep running.
    await asyncio.sleep(0)
    return await receive()

  def intermittent(data):
    # The native bool reports a transport write, not delivery of the whole
    # access unit. Pi can still receive pictures throughout this interval.
    send(data)
    return len(sent) == 6

  producer.recv, native.send.side_effect = receive_live, intermittent
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert len(sent) == 6
  assert all(data == START + PFRAME for data, _pts in sent)
  producer.request_keyframe.assert_not_called()
  assert stream.connection_stopped_event.is_set()
  logs = [call.args[0] for call in sender.flog.call_args_list]
  assert sum("[CLUSTER_H264_SEND_BACKPRESSURE]" in line for line in logs) == 1
  assert sum("[CLUSTER_H264_SEND_RECOVERED]" in line for line in logs) == 1
  assert any("pause_ms=3300.0" in line for line in logs)
  assert not any("[CLUSTER_H264_SEND_ERROR]" in line for line in logs)


def test_sender_reports_actual_frame_peaks_idrs_and_request_deltas_even_during_false_writes(sender, monkeypatch):
  idr, large_p, small_p = START + IDR + b"\x11" * 1000, START + PFRAME + b"\x11" * 2000, START + PFRAME
  producer, native, config, sent = make_tracks([(idr, 1_000_000_000), (large_p, 1_050_000_000),
                                               (small_p, 1_100_000_000)], 3)
  clock = [0.0]
  monkeypatch.setattr(sender, "time", stub(monotonic=lambda: clock[0]))
  receive, send = producer.recv, native.send.side_effect
  arrivals = iter(((0.1, (1, 4, 1, 0)), (10.1, (2, 6, 1, 1)), (20.2, (3, 8, 2, 1))))

  async def receive_live():
    clock[0], stats = next(arrivals)
    producer.keyframe_requests, producer.keyframe_coalesced, producer.keyframe_deferred, producer.keyframe_deferred_satisfied = stats
    return await receive()

  def intermittent(data):
    send(data)
    clock[0] += 0.012 if len(sent) == 2 else 0.002
    return len(sent) != 2

  producer.recv, native.send.side_effect = receive_live, intermittent
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  logs = [call.args[0] for call in sender.flog.call_args_list if "[CLUSTER_H264_SEND_PERF]" in call.args[0]]
  assert len(logs) == 2
  assert f"max_access_unit_bytes={len(large_p)}" in logs[0]
  assert "send_gap_max_ms=10000.00 | send_call_max_ms=12.00" in logs[0]
  assert "send_gap_max_ms=10100.00 | send_call_max_ms=2.00" in logs[1]
  start, middle, end = (stamp for _, stamp in sent)
  assert stream.gap_submission_times(start, middle) == pytest.approx((10_000, 12))
  assert stream.gap_submission_times(middle, middle) == pytest.approx((0, 12))
  assert stream.gap_submission_times(middle, end) == pytest.approx((10_100, 12))
  for pair in ((middle, start), (True, 0), ([], end), (start, 2**32), (end, -1), (None, end), (start, end + 1)):
    assert stream.gap_submission_times(*pair) is None
  assert f"access_units=2 | idr_frames=1 | max_idr_bytes={len(idr)}" in logs[0]
  assert "idr_requests=2 | idr_coalesced=6 | idr_deferred=1 | idr_deferred_satisfied=1" in logs[0]
  assert f"max_access_unit_bytes={len(small_p)}" in logs[1]
  assert "access_units=1 | idr_frames=0 | max_idr_bytes=0" in logs[1]
  assert "idr_requests=1 | idr_coalesced=2 | idr_deferred=1 | idr_deferred_satisfied=0" in logs[1]
  producer.request_keyframe.assert_not_called()


def test_send_history_evicts_old_timing_after_rtp_wrap(sender):
  producer, native, config, sent = make_tracks([(START + IDR, 1_000_000_000 + 50_000_000 * i) for i in range(260)], 260)
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert len(stream._submission_times) == 256
  assert stream.gap_submission_times(sent[0][1], sent[1][1]) is None
  assert stream.gap_submission_times(sent[-2][1], sent[-1][1]) is not None


def test_sender_pressure_requires_recent_failed_writes_without_a_source_gap(sender, monkeypatch):
  producer, native, config, sent = make_tracks([(START + PFRAME, index * 50_000_000) for index in range(1, 7)], 6)
  receive, send = producer.recv, native.send.side_effect
  now = [0.0]
  arrivals = iter((0.0, 0.25, 0.375, 0.5, 0.625, 0.75))
  observed = []
  monkeypatch.setattr(sender, "time", stub(monotonic=lambda: now[0]))
  stream = sender.ClusterH264Stream("v=0", producer)

  async def receive_live():
    now[0] = next(arrivals)
    return await receive()

  def intermittent(data):
    observed.append(stream.get_send_pressure_age(now[0]))
    send(data)
    return len(sent) >= 5

  producer.recv, native.send.side_effect = receive_live, intermittent
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert observed == [None, None, 0.0, 0.125, 0.25, None]


def test_sender_cancellation_while_native_writes_are_false_stops_cleanly(sender, monkeypatch):
  monkeypatch.setattr(sender, "time", stub(monotonic=lambda: 0.0))
  async def scenario():
    producer, native, config, _sent = make_tracks([], 1)
    native.send.side_effect = None
    native.send.return_value = False
    waiting = asyncio.Event()
    received = False

    async def receive():
      nonlocal received
      if received:
        waiting.set()
        await asyncio.Event().wait()
      received = True
      return Packet(START + IDR)

    producer.recv = receive
    stream = sender.ClusterH264Stream("v=0", producer)
    task = asyncio.create_task(stream._send_track_loop(native, producer, config))
    await asyncio.wait_for(waiting.wait(), 1)
    assert not stream.connection_stopped_event.is_set()
    assert stream.get_send_pressure_age(0.125) == 0.0
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
    assert native.send.call_count == 1
    assert stream.get_send_pressure_age(0.125) is None
    assert stream.connection_stopped_event.is_set()
    assert not any("[CLUSTER_H264_SEND_ERROR]" in call.args[0] for call in sender.flog.call_args_list)

  asyncio.run(scenario())


def test_successful_transport_write_reports_separate_backpressure_recoveries(sender, monkeypatch):
  producer, native, config, sent = make_tracks([(START + PFRAME, index * 50_000_000) for index in range(1, 7)], 6)
  send = native.send.side_effect

  def intermittent(data):
    send(data)
    return len(sent) in (3, 6)

  native.send.side_effect = intermittent
  clock = [0.0]
  receive = producer.recv

  async def receive_live():
    clock[0] = (0.1, 0.9, 1.2, 2.5, 2.8, 3.1)[len(sent)]
    return await receive()

  producer.recv = receive_live
  monkeypatch.setattr(sender, "time", stub(monotonic=lambda: clock[0]))
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert len(sent) == 6
  logs = [call.args[0] for call in sender.flog.call_args_list]
  assert sum("[CLUSTER_H264_SEND_BACKPRESSURE]" in line for line in logs) == 2
  assert sum("[CLUSTER_H264_SEND_RECOVERED]" in line for line in logs) == 2
  assert not any("[CLUSTER_H264_SEND_ERROR]" in line for line in logs)


def test_native_track_closing_during_a_false_write_exits_without_an_idr_request(sender):
  producer, native, config, sent = make_tracks([(START + IDR, 1_000_000_000)], 1)
  send = native.send.side_effect

  def closed(data):
    send(data)
    return False

  native.send.side_effect = closed
  stream = sender.ClusterH264Stream("v=0", producer)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert len(sent) == 1
  producer.request_keyframe.assert_not_called()
  assert stream.connection_stopped_event.is_set()


@pytest.mark.parametrize(("count", "queue_age", "span"), [(1, 0, 0), (2, 0, 0), (4, 0, 2), (5, 0, 4), (21, 0, 20), (42, 0, 25),
                                                        (21, 0.025, 5), (21, 0.035, 0)])
def test_pacing_deadlines_are_per_frame_and_include_encoder_wait(sender, monkeypatch, count, queue_age, span):
  now, sent = [0.0], []
  packets = [bytes([index]) for index in range(count)]

  async def sleep(seconds):
    assert seconds >= 0
    now[0] += seconds

  def send(packet):
    sent.append((packet, now[0]))
    return packet == packets[-1]

  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  pacer = sender.RtpFramePacer(lambda _: packets, object())
  producer = stub(encoder_queue_age_s=queue_age, readyState="live")
  track = stub(send=send, is_open=lambda: True)
  result, elapsed = asyncio.run(pacer.send(track, producer, stub(sequence_number=7, timestamp=42), START + IDR))
  assert result and elapsed == pytest.approx(0)
  assert [packet for packet, _ in sent] == packets
  assert sent[0][1] == 0 and sent[-1][1] * 1000 == pytest.approx(span)
  assert pacer.max_batch == min(count, 2 if count <= 20 else 4)
  assert pacer.peak_1ms == (count if not span else pacer.max_batch)
  assert pacer.frames == int(bool(span)) and pacer.packets == count
  assert pacer.not_ready == count - 1
  assert pacer.next_sequence == count + 7
  pacer.reset_stats()
  assert pacer.packets == pacer.max_batch == pacer.frames == pacer.not_ready == 0
  assert pacer.peak_1ms == pacer.over4_1ms == pacer.overdue_frames == 0
  assert pacer.next_sequence == count + 7


@pytest.mark.parametrize("size,age,span_ms", [(8_000, 0, 14), (17_000, 0, 18), (20_500, 0, 25),
                                             (21_000, 0.014, 16), (21_000, 0.030, 0)])
def test_large_payload_uses_only_the_time_left_after_encoder_wait(sender, monkeypatch, size, age, span_ms):
  now, sleeps = [0.], []

  async def sleep(seconds):
    sleeps.append(seconds)
    now[0] += seconds

  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  track = stub(send=Mock(return_value=True), is_open=lambda: True)
  pacer = sender.RtpFramePacer(lambda _: [b"packet"] * 16, object())
  producer = stub(readyState="live", encoder_queue_age_s=age)
  asyncio.run(pacer.send(track, producer, stub(sequence_number=7, timestamp=42), bytes(size)))
  assert len(sleeps) == 7 and track.send.call_count == 16
  assert now[0] * 1000 == pytest.approx(span_ms)
  assert pacer.overdue_frames == int(span_ms == 0)


@pytest.mark.parametrize("action", ["close", "cancel", "late"])
def test_pacing_rechecks_shutdown_and_never_adds_missed_waits(sender, monkeypatch, action):
  now = [0.0]
  packets = [bytes([index]) for index in range(28)]
  track = stub(send=Mock(return_value=False), is_open=lambda: action != "close")

  async def sleep(seconds):
    if action == "cancel":
      raise asyncio.CancelledError
    if seconds:
      now[0] += 0.035

  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  pacer = sender.RtpFramePacer(lambda _: packets, object())
  send = pacer.send(track, stub(readyState="live"), stub(sequence_number=7, timestamp=42), START + IDR)
  if action == "cancel":
    with pytest.raises(asyncio.CancelledError):
      asyncio.run(send)
  elif action == "close":
    assert asyncio.run(send)[0] is None
  else:
    assert asyncio.run(send)[0] is False
    assert now[0] == 0.035 and pacer.late == 5
    assert pacer.overdue_frames == 1 and pacer.peak_1ms == 24
  assert track.send.call_count == (28 if action == "late" else 4)


@pytest.mark.parametrize("delay_at", ["packetize", "wake"])
def test_pacer_redistributes_late_slots_within_the_original_deadline(sender, monkeypatch, delay_at):
  now, sent, waits = [0.], [], []
  packets = [bytes([i]) for i in range(32)]

  def packetize(_):
    if delay_at == "packetize":
      now[0] += 0.010
    return packets

  async def sleep(seconds):
    now[0] += 0.011 if not waits and delay_at == "wake" else seconds
    waits.append(seconds)

  def send(packet):
    sent.append((packet, now[0]))
    return True

  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  pacer = sender.RtpFramePacer(packetize, object())
  track = stub(send=send, is_open=lambda: True)
  result, elapsed = asyncio.run(pacer.send(track, stub(readyState="live"),
                                         stub(sequence_number=65534, timestamp=7), START + IDR))
  assert result and elapsed == pytest.approx(0.010 if delay_at == "packetize" else 0)
  assert [p for p, _ in sent] == packets and pacer.next_sequence == 30
  assert sent[-1][1] == pytest.approx(0.025)
  assert len(waits) == 7 and min(waits) >= 0.001
  assert pacer.peak_1ms == pacer.max_batch == 4 and not pacer.overdue_frames


def test_late_small_frame_uses_spare_time_without_bursting_or_adding_latency_to_the_next_frame(sender, monkeypatch):
  now, sent = [0.0], []
  packets = [bytes([i]) for i in range(16)]

  async def sleep(seconds):
    # The first wakeup misses the small frame's 14 ms target, with 8 ms
    # still available within the 25 ms pacing budget.
    now[0] += seconds + (0.015 if len(sent) == 2 else 0.)

  def send(packet):
    sent.append((packet, now[0]))
    return True

  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  pacer = sender.RtpFramePacer(lambda _: packets, object())
  track = stub(send=send, is_open=lambda: True)
  result, _ = asyncio.run(pacer.send(track, stub(readyState="live"), stub(sequence_number=42, timestamp=7), START + PFRAME))
  assert result and [packet for packet, _ in sent] == packets
  assert pacer.peak_1ms == 4 and pacer.over4_1ms == 0
  assert 0.017 < now[0] <= 0.025 and pacer.next_sequence == 58


def test_pacing_reserves_wakeup_and_write_cost_before_the_last_batch(sender, monkeypatch):
  now = 0.

  async def sleep(seconds):
    nonlocal now
    if seconds:
      now += seconds + .00055

  def send(_packet):
    nonlocal now
    now += .00007
    return True

  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  pacer = sender.RtpFramePacer(lambda _: [b"packet"] * 56, object())
  track = stub(send=send, is_open=lambda: True)
  result, cpu = asyncio.run(pacer.send(track, stub(readyState="live"), stub(sequence_number=42, timestamp=7), START + IDR))
  assert result and cpu == pytest.approx(56 * .00007)
  assert now == pytest.approx(.025)
  assert pacer.peak_1ms == 4 and not pacer.overdue_frames


def test_one_ms_counts_span_frame_and_report_boundaries(sender, monkeypatch):
  now = [0.0]
  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  stream = sender.ClusterH264Stream("v=0", object())
  pacer = stream._pacer = sender.RtpFramePacer(lambda _: [b"packet"] * 2, object())
  track = stub(send=lambda _: True)
  for i, at in enumerate((0.0, 0.0004, 0.0009, 0.001, 0.002)):
    now[0] = at
    pacer.reset_stats()
    config = stub(sequence_number=i * 2, timestamp=i * 4500)
    asyncio.run(pacer.send(track, stub(readyState="live"), config, START + IDR))
    assert pacer.peak_1ms == [2, 4, 6, 6, 2][i]
    assert pacer.over4_1ms == [0, 0, 2, 2, 0][i]
  assert stream.gap_packet_burst([3, 4500, 4, 9000]) == (4, 5)
  assert stream.gap_packet_burst([3, 4501, 4, 9000]) is None


def test_nack_distance_uses_only_the_batches_already_submitted(sender, monkeypatch):
  stream = sender.ClusterH264Stream("v=0", object())
  config = mutable_stub(ssrc=123, sequence_number=65532, timestamp=42)
  stream._cluster_rtp_configs[123] = config

  def packetize(data):
    config.sequence_number = 8
    return [b"packet"] * 12

  async def sleep(_seconds):
    stream._update_receiver_report("road", 123, nack_packet(pairs=((65533, 0),)))
    distances.append(stream.get_cluster_rtcp_stats()["nack_distance_max"])

  distances = []
  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: 0.0))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  stream._pacer = sender.RtpFramePacer(packetize, object())
  track = stub(send=lambda _: True, is_open=lambda: True)
  asyncio.run(stream._pacer.send(track, stub(readyState="live"), config, START + IDR))
  assert distances == [0, 2, 4, 6, 8]
  assert stream._pacer.next_sequence == config.sequence_number == 8
  assert stream.gap_packet_write_ms([65535, 42, 0, 42]) == 0
  for invalid in (None, "1234", [1], [True, 42, 2, 42], [1, 2**32, 2, 42], [1, 42, 0, 42], [1, 41, 2, 42], [40, 42, 41, 42]):
    assert stream.gap_packet_write_ms(invalid) is None


def test_two_original_rtp_writes_are_matched_across_reports_and_pts_wrap(sender, monkeypatch):
  now = [0.0]
  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  pacer = sender.RtpFramePacer(lambda _: [b"packet"], object())
  track = stub(send=Mock(side_effect=[True, True, False]))
  producer = stub(readyState="live")
  for seq, pts in ((65535, 2**32 - 4500), (0, 0), (1, 4500)):
    asyncio.run(pacer.send(track, producer, stub(sequence_number=seq, timestamp=pts), START + IDR))
    pacer.reset_stats()
    now[0] += 0.05
  assert pacer.write_gap_ms([65535, 2**32 - 4500, 0, 0]) == pytest.approx(50)
  assert pacer.write_gap_ms([65535, 2**32 - 4500, 0, 0], end_at=0.151) == pytest.approx(151)
  assert pacer.write_gap_ms([0, 0, 1, 4500]) is None


@pytest.mark.parametrize(("size", "count"), [(1199, 1), (1200, 1), (1201, 2), (2397, 2), (2398, 3), (24001, 21)])
def test_fragments_account_for_fu_headers_without_a_tiny_marker(sender, size, count):
  unit = IDR.ljust(size, b"Z")
  parts = list(sender._h264_payloads(START + unit))
  assert len(parts) == count
  assert max(map(len, parts)) <= 1200
  assert max(map(len, parts)) - min(map(len, parts)) <= 1
  if count == 1:
    assert parts == [unit]
  else:
    assert all(part[0] == 0x7c for part in parts)
    assert [part[1] for part in parts] == [0x85] + [5] * (count - 2) + [0x45]
    assert b"".join(part[2:] for part in parts) == unit[1:]


def test_parameter_sets_only_share_a_packet_when_the_pair_fits(sender):
  pps = PPS.ljust(1192, b"X")
  prefix = START + SPS + START + pps
  assert list(sender._h264_payloads(prefix + START + IDR)) == [
    struct.pack("!BH", 0x78, len(SPS)) + SPS + struct.pack("!H", len(pps)) + pps, IDR,
  ]
  assert list(sender._h264_payloads(prefix + b"Y" + START + IDR)) == [SPS, pps + b"Y", IDR]
  assert list(sender._h264_payloads(START + SPS + START + IDR)) == [SPS, IDR]


def test_packetizer_failure_before_first_write_restores_original_track_for_whole_session(sender):
  producer, native, config, sent = make_tracks([(START + IDR, 1_000_000_000), (START + PFRAME, 1_050_000_000)], 2)
  config.sequence_number = 65535
  native.set_media_handler = Mock()
  original = object()

  def fail(_data):
    config.sequence_number = 8
    raise RuntimeError("native packetization failed")

  stream = sender.ClusterH264Stream("v=0", producer)
  stream._pacer = sender.RtpFramePacer(fail, original)
  asyncio.run(stream._send_track_loop(native, producer, config))
  assert config.sequence_number == 65535 and stream._pacer is None
  native.set_media_handler.assert_called_once_with(original)
  assert [payload for payload, _ in sent] == [START + IDR, START + PFRAME]


def test_disabled_pacer_uses_restored_track_without_reinstalling_handler(sender):
  packetize = Mock(side_effect=RuntimeError("packetization failed"))
  original = object()
  pacer = sender.RtpFramePacer(packetize, original)
  track = stub(set_media_handler=Mock(), send=Mock(side_effect=[True, False]))
  config = mutable_stub(sequence_number=42)

  assert asyncio.run(pacer.send(track, None, config, START + IDR))[0] is True
  assert asyncio.run(pacer.send(track, None, config, START + PFRAME))[0] is False
  packetize.assert_called_once_with(START + IDR)
  track.set_media_handler.assert_called_once_with(original)
  assert track.send.call_args_list == [call(START + IDR), call(START + PFRAME)]


@pytest.mark.parametrize("protect,age,repeat", [(True, 0.0, True), (False, 0.0, False), (True, 0.029, False)])
def test_keyframe_parameter_copy_preserves_original_sequences_and_repairs_one_loss(sender, monkeypatch, protect, age, repeat):
  rtc = pytest.importorskip("libdatachannel")
  packet = pytest.importorskip("aiortc.rtp").RtpPacket
  depayload = pytest.importorskip("aiortc.codecs.h264").h264_depayload
  config = rtc.RtpPacketizationConfig(234, "cluster", 101, 90000)
  config.sequence_number, config.timestamp = 65534, 123
  picture = START + SPS + START + PPS + START + IDR + b"Z" * 6200
  pacer = sender.RtpFramePacer(sender._native_packetizer(config), None)
  producer = stub(encoder_queue_age_s=age, readyState="live")
  now, sent = [0.0], []

  async def sleep(seconds):
    now[0] += seconds

  def send(raw):
    sent.append((now[0], raw))
    return True

  monkeypatch.setattr(sender, "time", stub(perf_counter=lambda: now[0]))
  monkeypatch.setattr(sender, "asyncio", stub(sleep=sleep))
  track = stub(send=send, is_open=lambda: True)
  assert asyncio.run(pacer.send(track, producer, config, picture, protect_header=protect))[0]
  assert pacer.parameter_copies == int(repeat)
  assert len(sent) == pacer.packets == 7 + int(repeat)
  assert config.sequence_number == pacer.next_sequence == 5
  assert pacer.max_batch == 2 and now[0] <= sender.RTP.max_span_s
  if repeat:
    assert sent[4][0] > sent[0][0] and sent[4][1] == sent[0][1]
    assert pacer.matched_writes([65534, 123, 65535, 123]) is None
    # Lose the header sent in the first batch and reorder the remaining packets.
    sent.pop(0)
  assert pacer.matched_writes([65535, 123, 0, 123]) is not None
  packets = sorted((packet.parse(raw) for _, raw in sent), key=lambda p: (p.sequence_number - 65534) & 0xffff)
  assert [p.sequence_number for p in packets] == [65534, 65535, 0, 1, 2, 3, 4]
  assert sum(p.marker for p in packets) == 1 and packets[-1].marker
  assert b"".join(depayload(p.payload) for p in packets) == picture
  pacer.reset_stats()
  assert pacer.parameter_copies == 0


def test_pacer_keeps_native_rtp_headers_fragmentation_and_sequence_wrap(sender):
  rtc = pytest.importorskip("libdatachannel")
  packet = pytest.importorskip("aiortc.rtp").RtpPacket
  depayload = pytest.importorskip("aiortc.codecs.h264").h264_depayload
  config = rtc.RtpPacketizationConfig(234, "cluster", 101, 90000)
  config.sequence_number, config.timestamp = 65534, 0xFFFFFFF0
  first = rtc.H264RtpPacketizer(rtc.NalUnit.Separator.LongStartSequence, config, 1200)
  reporter = rtc.RtcpSrReporter(config)
  first.add_to_chain(reporter)
  track = Mock()
  pacer = sender.RtpFramePacer.install(track, config, [first, reporter])
  assert pacer is not None and config.sequence_number == 65534
  track.set_media_handler.assert_called_once_with(reporter)
  seq = 65534
  for data in (START + SPS + START + PPS + START + IDR + b"Z" * 24000, START + PFRAME,
               START + PFRAME.ljust(1200, b"X"), START + PFRAME.ljust(1201, b"X"),
               START + IDR.ljust(1199, b"X") + b"\x00\x00\x03" + b"X" * 1195):
    packets = [packet.parse(raw) for raw in pacer.packetize(data)]
    assert b"".join(depayload(p.payload) for p in packets) == data
    assert all(len(p.payload) <= 1200 for p in packets)
    if data.startswith(START + SPS):
      assert packets[0].payload[0] & 31 == 24
      assert len(packets) == 22
    else:
      assert len(packets) == (1 if len(data) - len(START) <= 1200 else 2)
    for index, p in enumerate(packets):
      assert (p.payload_type, p.ssrc, p.timestamp) == (101, 234, config.timestamp)
      assert p.sequence_number == seq and bool(p.marker) == (index == len(packets) - 1)
      seq = (seq + 1) & 0xFFFF
    assert config.sequence_number == seq
    config.timestamp = (config.timestamp + 4500) & 0xFFFFFFFF


def test_native_chain_wrappers_are_released_only_after_stream_stop(sender):
  stream = sender.ClusterH264Stream("v=0", object())
  stream._native_video_handlers.append(object())
  asyncio.run(stream.stop())
  assert stream.stopped and stream._native_video_handlers == []


def test_only_cluster_nack_history_is_replaced_before_sending_and_all_wrappers_survive_until_stop(sender):
  stream = sender.ClusterH264Stream("v=0", object())
  old = sender.RtcpNackResponder()

  class Handler:
    def __init__(self, following):
      self.following = following

    def next(self):
      return self.following

    def set_next(self, following):
      self.following = following

  # Keep a downstream extension which is not another NACK responder.
  extension = Handler(None)
  old.set_next(extension)
  pli, reporter = Handler(old), Handler(None)
  reporter.set_next(pli)
  packetizer = Handler(reporter)
  config = stub(ssrc=123)
  stream._track_state = [(stub(get_media_handler=lambda: packetizer), None, config)]
  stream._add_producer_tracks("offer")
  replacement = pli.next()
  assert replacement is not old and isinstance(replacement, sender.RtcpNackResponder)
  assert replacement.max_size == sender.RTP.nack_history_packets == 96
  assert packetizer.next() is reporter and reporter.next() is pli and replacement.next() is extension
  assert old in stream._native_video_handlers and replacement in stream._native_video_handlers
  assert len(stream._native_video_handlers) == 6
  asyncio.run(stream.stop())
  assert stream.stopped and not stream._native_video_handlers and not stream._cluster_rtp_configs


@pytest.mark.parametrize("kind", ["absent", "root", "multiple"])
def test_unrecognized_native_chains_keep_their_original_repair_policy(sender, kind):
  nack = sender.RtcpNackResponder()
  if kind == "absent":
    handlers = [object()]
  elif kind == "root":
    handlers = [nack]
  else:
    handlers = [object(), nack, sender.RtcpNackResponder()]
  before = list(handlers)
  assert sender.ClusterH264Stream._configure_nack_history(handlers) is handlers
  assert handlers == before
  assert "action=keep_default" in sender.flog.call_args.args[0]


def test_recent_repairs_keep_real_receiver_frames_intact_after_obsolete_requests(sender):
  jitter = pytest.importorskip("aiortc.jitterbuffer")

  def packet(sequence):
    return stub(sequence_number=sequence & 0xFFFF, timestamp=(sequence // 10) * 4500,
                marker=sequence % 10 == 9, _data=bytes([sequence & 255]))

  def released(result):
    # Newer aiortc releases all frames completed by a packet in one batch.
    if result is None:
      return []
    return [frame.data for frame in result] if isinstance(result, list) else [result.data]

  def receive(history):
    receiver = jitter.JitterBuffer(capacity=128, is_video=True)
    for sequence in range(151):
      receiver.add(packet(sequence))
    # A repeat NACK for sequence 10 can arrive after the receiver has already
    # advanced past that frame. The old 512-packet cache still contains it.
    late_reset = receiver.add(packet(10))[0] if 150 - 10 < history else False
    frames, resets = [], 0
    for sequence in range(151, 171):
      reset, frame = receiver.add(packet(sequence))
      resets += reset
      frames.extend(released(frame))
    return late_reset, resets, frames

  original = receive(512)
  recent = receive(sender.RTP.nack_history_packets)
  assert original[0] and original[1] == 1 and len(original[2][0]) == 9
  assert not recent[0] and recent[1] == 0
  assert recent[2] == [bytes(range(150, 160)), bytes(range(160, 170))]

  receiver = jitter.JitterBuffer(capacity=128, is_video=True)
  for sequence in range(151):
    if sequence != 144:
      receiver.add(packet(sequence))
  assert 150 - 144 < sender.RTP.nack_history_packets
  reset, frame = receiver.add(packet(144))
  assert not reset and released(frame) == [bytes(range(140, 150))]


def rtcp_packet(packet_type, payload=b"", fmt=0, padding=0):
  assert (len(payload) + padding) % 4 == 0
  body = payload + (b"\x00" * (padding - 1) + bytes([padding]) if padding else b"")
  return struct.pack("!BBH", 0x80 | fmt | (0x20 if padding else 0), packet_type, len(body) // 4) + body


def nack_packet(media_ssrc=123, pairs=((100, 0),), padding=0):
  return rtcp_packet(205, struct.pack("!II", 456, media_ssrc)
                     + b"".join(struct.pack("!HH", *pair) for pair in pairs), fmt=1, padding=padding)


def test_compound_nacks_validate_ssrc_padding_bitmask_and_wrapping_sequences(sender):
  rr = rtcp_packet(201, struct.pack("!I", 456))
  foreign = nack_packet(999)
  current = nack_packet(pairs=((65534, 0b1011), (50, 0)), padding=4)
  assert sender.parse_nack_feedback(rr + foreign + current, 123) == (1, (65534, 65535, 0, 2, 50), None)
  assert sender.parse_nack_feedback(foreign, 123) == (0, (), None)
  assert sender.parse_nack_feedback(rr, 123) == (0, (), None)
  assert sender.parse_nack_feedback(rtcp_packet(205, b"\x00" * 8, fmt=15), 123) == (0, (), None)


@pytest.mark.parametrize("message", [
  b"", "not bytes", None, b"\x81\xcd\x00", b"\x81\xcd\x00\xff" + b"\x00" * 12,
  b"\x41" + nack_packet()[1:], b"\x81\x60" + nack_packet()[2:],
  nack_packet() + b"\x00", rtcp_packet(205, b"\x00" * 8, fmt=1),
  bytes([0xA1]) + nack_packet()[1:-1] + b"\x00",  # Claimed padding, count zero.
  nack_packet(padding=4)[:-1] + b"\xff",  # Padding cannot consume the header.
  nack_packet(padding=4) + nack_packet(),  # Padding belongs only to final block.
  nack_packet(padding=4)[:-1] + b"\x01",  # Leaves a non-FCI-aligned NACK body.
])
def test_malformed_nack_compounds_never_publish_partial_requests_or_raise(sender, message):
  assert sender.parse_nack_feedback(message, 123) == (0, (), "invalid")


def test_nack_byte_block_and_request_budgets_have_explicit_limited_results(sender):
  unknown = rtcp_packet(204, b"\x00" * 4)
  assert sender.parse_nack_feedback(unknown * sender.RTP.max_rtcp_blocks, 123) == (0, (), None)
  assert sender.parse_nack_feedback(unknown * (sender.RTP.max_rtcp_blocks + 1), 123) == (0, (), "limited")
  boundary = rtcp_packet(204, b"\x00" * (sender.RTP.max_rtcp_bytes - 4))
  assert sender.parse_nack_feedback(boundary, 123) == (0, (), None)
  assert sender.parse_nack_feedback(boundary + unknown, 123) == (0, (), "limited")
  pairs = [(0, 0xFFFF)] * 30 + [(10, 0), (20, 0)]
  packets, requests, status = sender.parse_nack_feedback(nack_packet(pairs=pairs), 123)
  assert packets == 1 and len(requests) == sender.RTP.max_nack_requests and status is None
  assert sender.parse_nack_feedback(nack_packet(pairs=[(0, 0xFFFF)] * 30 + [(1, 3)]), 123) == (0, (), "limited")


def test_request_distance_uses_public_config_and_wraps_without_claiming_future_packet_age(sender):
  stream = sender.ClusterH264Stream("v=0", object())
  config = mutable_stub(ssrc=123, sequence_number=3)
  stream._track_state = [(stub(get_media_handler=lambda: None), None, config)]
  stream._add_producer_tracks("remote SDP")
  assert stream.remote_sdp == "remote SDP"
  assert stream.get_cluster_rtcp_stats()["nack_distance_max"] is None
  message = nack_packet(pairs=((65534, 0b11), (2, 0), (65000, 0), (10, 0)))
  stream._update_receiver_report("road", 123, message)
  assert stream.receiver_reports == [("road", 123, message)]
  stats = stream.get_cluster_rtcp_stats()
  assert stats == {"nack_packets": 1, "nack_requested": 6, "nack_distance_ge100": 1,
                   "nack_distance_unavailable": 1, "rtcp_invalid": 0, "rtcp_limited": 0, "nack_distance_max": 538}
  # Counters are cumulative; only maximum distance resets between snapshots.
  assert stream.get_cluster_rtcp_stats() == {**stats, "nack_distance_max": None}
  config.sequence_number = 10
  stream._update_receiver_report("road", 123, nack_packet(pairs=((9, 0),)))
  assert stream.get_cluster_rtcp_stats() == {**stats, "nack_packets": 2, "nack_requested": 7, "nack_distance_max": 0}
  asyncio.run(stream.stop())
  assert not stream._cluster_rtp_configs


@pytest.mark.parametrize("sequence", [None, -1, 65536, True, "3"])
def test_unavailable_or_invalid_native_sequence_is_unknown_not_a_zero_distance(sender, sequence):
  stream = sender.ClusterH264Stream("v=0", object())
  if sequence is not None:
    stream._cluster_rtp_configs[123] = stub(sequence_number=sequence)
  stream._update_receiver_report("road", 123, nack_packet())
  stats = stream.get_cluster_rtcp_stats()
  assert stats["nack_requested"] == stats["nack_distance_unavailable"] == 1
  assert stats["nack_distance_max"] is None and stats["nack_distance_ge100"] == 0


def test_missing_rtp_config_does_not_borrow_pacer_sequence_for_nacks(sender):
  stream = sender.ClusterH264Stream("v=0", object())
  stream._pacer = stub(next_sequence=103)
  message = nack_packet(pairs=((100, 0b11),))
  stream._update_receiver_report("road", 123, message)
  stats = stream.get_cluster_rtcp_stats()
  assert stream.receiver_reports == [("road", 123, message)]
  assert stats["nack_packets"] == 1
  assert stats["nack_requested"] == stats["nack_distance_unavailable"] == 3
  assert stats["nack_distance_max"] is None


def test_rr_passthrough_and_malformed_feedback_do_not_change_request_counters(sender):
  stream = sender.ClusterH264Stream("v=0", object())
  rr = rtcp_packet(201, struct.pack("!I", 456))
  stream._update_receiver_report("road", 123, rr)
  stream._update_receiver_report("road", 123, nack_packet(999))
  invalid = nack_packet() + b"\x00"
  stream._update_receiver_report("road", 123, invalid)
  oversized = rtcp_packet(204, b"\x00" * sender.RTP.max_rtcp_bytes)
  stream._update_receiver_report("road", 123, oversized)
  assert [entry[2] for entry in stream.receiver_reports] == [rr, nack_packet(999), invalid]
  assert stream.get_cluster_rtcp_stats() == {"nack_packets": 0, "nack_requested": 0, "nack_distance_ge100": 0,
                                           "nack_distance_unavailable": 0, "rtcp_invalid": 1, "rtcp_limited": 1,
                                           "nack_distance_max": None}

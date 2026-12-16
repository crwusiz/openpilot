"""Cluster-only guards around the native WebRTC video sender.

Keep the existing ICE/SRTP, RTCP reports, PLI and NACK handlers. Validate and
normalize elementary H.264 before entering their native packetizer, and set
the RTP timestamp explicitly rather than crossing the FrameInfo binding.
"""

import asyncio
import re
import struct
import time
from collections import OrderedDict
from types import SimpleNamespace

from teleoprtc.stream import RTCSessionDescription, RtcpNackResponder, WebRTCAnswerStream

from openpilot.selfdrive.addon.cluster.cluster_logging import flog


H264 = SimpleNamespace(
  start_code=re.compile(b"\x00\x00\x00\x01|\x00\x00\x01"),
  max_access_unit_bytes=4 * 1024 * 1024,
  max_nal_units=256,
)

RTP = SimpleNamespace(
  clock_hz=90_000,
  frame_ticks=4_500,  # One camera period at 20 Hz.
  max_rtcp_bytes=8192,
  max_rtcp_blocks=64,
  max_nack_requests=512,
  # A late original-sequence retransmission can reset aiortc's video buffer
  # after it has advanced by 100 packets. Keep recent repairs, without sending
  # a much older reference chain back into an already recovered live stream.
  nack_history_packets=96,
  # Use only recent native write results. A source stall can leave the sender
  # waiting on recv() long after its last failed write.
  send_pressure_max_age_s=0.25,
  # Spread IDR bursts within the current camera period. Never queue a second
  # frame or pace data that's already been waiting in the encoder socket.
  burst_packets=4,
  burst_interval_s=0.004,
  max_span_s=0.020,
  queue_deadline_s=0.030,
  write_history=4096,  # Ring of send times only. No payloads.
)


def parse_nack_feedback(message, media_ssrc):
  """Return bounded observed requests, never a retransmission-success count.

  Validate the complete compound packet before publishing any NACK prefix.
  Foreign streams and other valid RTCP types remain uncounted.
  """
  if not isinstance(message, bytes) or not message:
    return 0, (), "invalid"
  if len(message) > RTP.max_rtcp_bytes:
    return 0, (), "limited"
  offset, blocks, packets = 0, 0, 0
  requested = []
  while offset < len(message):
    if blocks >= RTP.max_rtcp_blocks:
      return 0, (), "limited"
    if len(message) - offset < 4:
      return 0, (), "invalid"
    flags, packet_type, words = struct.unpack_from("!BBH", message, offset)
    end = offset + (words + 1) * 4
    if flags >> 6 != 2 or not 192 <= packet_type <= 223 or end > len(message):
      return 0, (), "invalid"
    payload_end = end
    if flags & 0x20:
      padding = message[end - 1]
      if end != len(message) or not 0 < padding <= end - offset - 4:
        return 0, (), "invalid"
      payload_end -= padding
    if packet_type == 205 and flags & 0x1F == 1:
      if payload_end - offset < 16 or (payload_end - offset - 12) % 4:
        return 0, (), "invalid"
      if struct.unpack_from("!I", message, offset + 8)[0] == media_ssrc:
        packets += 1
        for position in range(offset + 12, payload_end, 4):
          pid, mask = struct.unpack_from("!HH", message, position)
          if len(requested) + 1 + mask.bit_count() > RTP.max_nack_requests:
            return 0, (), "limited"
          requested.append(pid)
          requested.extend((pid + bit + 1) & 0xFFFF for bit in range(16) if mask & (1 << bit))
    offset = end
    blocks += 1
  return packets, tuple(requested), None


def normalize_access_unit(data):
  """Return checked long-start-code Annex B and whether it contains an IDR.

  The native packetizer is configured for four-byte start codes. Qualcomm
  buffers may contain both Annex B separator lengths; never bundle a short
  separator into another NAL's RTP payload. Empty/truncated units are rejected
  before native code sees them. This checks framing, not slice decodability.
  """
  if not data or len(data) > H264.max_access_unit_bytes:
    raise ValueError("H.264 access unit outside byte budget")
  units, keyframe, previous = [], False, None
  for count, match in enumerate(H264.start_code.finditer(data), 1):
    if count > H264.max_nal_units:
      raise ValueError("H.264 access unit has too many NAL units")
    if previous is None:
      if any(data[:match.start()]):
        raise ValueError("Unexpected bytes before H.264 start code")
    else:
      units.append(data[previous:match.start()].rstrip(b"\x00"))
    previous = match.end()
  if previous is None:
    raise ValueError("H.264 access unit has no Annex B start code")
  units.append(data[previous:].rstrip(b"\x00"))
  for unit in units:
    if not unit or unit[0] & 0x80 or not 1 <= (unit[0] & 0x1F) <= 23:
      raise ValueError("Empty, truncated or invalid elementary H.264 NAL unit")
    if len(unit) < 2 and (unit[0] & 0x1F) not in (10, 11):
      raise ValueError("Truncated elementary H.264 NAL unit")
    keyframe |= (unit[0] & 0x1F) == 5
  return b"".join(b"\x00\x00\x00\x01" + unit for unit in units), keyframe


class CaptureClock:
  """Use camera EOF intervals so event-loop stalls do not jitter RTP time."""

  def __init__(self):
    self.origin_ns = self.last_pts = None

  def pts(self, eof_ns, fallback):
    if type(eof_ns) is int and eof_ns > 0:
      if self.origin_ns is None:
        self.origin_ns = eof_ns
      value = (eof_ns - self.origin_ns) * RTP.clock_hz // 1_000_000_000
    else:
      value = int(fallback or 0)
    if self.last_pts is not None and value <= self.last_pts:
      # Rebase if the camera restarts its capture clock. Do not emit a
      # backwards/equal RTP timestamp or accelerate the replacement stream.
      value = self.last_pts + RTP.frame_ticks
      if type(eof_ns) is int and eof_ns > 0:
        self.origin_ns = eof_ns - value * 1_000_000_000 // RTP.clock_hz
    self.last_pts = value
    return value


def _native_packetizer(config):
  """Packetize on the sender loop. No Python callback runs on the ICE threads."""
  from libdatachannel import H264RtpPacketizer, NalUnit, PyMediaHandler, make_message_from_data

  class Collector(PyMediaHandler):
    def outgoing(self, messages, send):
      self.packets = [message.to_bytes() for message in messages]

  encoder = H264RtpPacketizer(NalUnit.Separator.LongStartSequence, config, 1200)
  collector = Collector()
  encoder.add_to_chain(collector)

  def packetize(data):
    collector.packets = None
    encoder.outgoing_chain([make_message_from_data(data)], lambda _message: None)
    packets, collector.packets = collector.packets, None
    if not packets:
      raise ValueError("Empty native RTP frame")
    return packets

  # Exercise fragmentation and sequence wrap locally before detaching the
  # track's packetizer. No probe is transmitted and the sequence is restored.
  sequence = config.sequence_number
  try:
    config.sequence_number = 0xFFFF
    probe = packetize(b"\x00\x00\x00\x01\x65" + b"X" * 2500)
    if len(probe) < 2 or config.sequence_number != len(probe) - 1:
      raise ValueError("Unexpected RTP sequence")
    for index, packet in enumerate(probe):
      flags, payload, seq, timestamp, ssrc = struct.unpack_from("!BBHII", packet)
      if (flags >> 6 != 2 or payload & 127 != config.payload_type or bool(payload & 128) != (index == len(probe) - 1)
          or seq != (index - 1) & 0xFFFF or timestamp != config.timestamp or ssrc != config.ssrc):
        raise ValueError("Unexpected RTP header")
  finally:
    config.sequence_number = sequence
  return packetize


class RtpFramePacer:
  """One outstanding access unit. Late slots are sent immediately, without accumulating delay."""

  def __init__(self, packetize, original):
    self.packetize = packetize
    self.original = original
    self.next_sequence = None
    self.writes = [None] * RTP.write_history
    self.reset_stats()

  def reset_stats(self):
    self.frames = self.packets = self.max_batch = self.late = self.not_ready = 0
    self.span = 0.0

  def write_gap_ms(self, endpoints):
    """Compare the original writes of two identified packets, including within one IDR."""
    if not isinstance(endpoints, list) or len(endpoints) != 4:
      return None
    if any(type(v) is not int or not 0 <= v < limit for v, limit in zip(endpoints, (65536, 2**32, 65536, 2**32), strict=True)):
      return None
    seq1, pts1, seq2, pts2 = endpoints
    if not 0 < ((seq2 - seq1) & 0xffff) < len(self.writes):
      return None
    a, b = self.writes[seq1 % len(self.writes)], self.writes[seq2 % len(self.writes)]
    if a is None or b is None or a[:2] != (seq1, pts1) or b[:2] != (seq2, pts2) or b[2] < a[2]:
      return None
    return (b[2] - a[2]) * 1000

  @classmethod
  def install(cls, track, config, handlers):
    try:
      from libdatachannel import H264RtpPacketizer, RtcpSrReporter
      if len(handlers) < 2 or not isinstance(handlers[0], H264RtpPacketizer) or not isinstance(handlers[1], RtcpSrReporter):
        raise ValueError("Unknown RTP chain")
      pacer = cls(_native_packetizer(config), handlers[0])
    except (ImportError, AttributeError, RuntimeError, TypeError, ValueError, struct.error) as error:
      flog(f"[CLUSTER_H264_PACING] enabled=0 | reason={error}")
      return None
    # Track.send now accepts RTP. Keep the original SR/PLI/NACK chain, ICE
    # transport and SRTP protection, including the shared RTP configuration.
    track.set_media_handler(handlers[1])
    flog(f"[CLUSTER_H264_PACING] enabled=1 | burst_packets={RTP.burst_packets} | max_span_ms={RTP.max_span_s * 1000:.0f}")
    return pacer

  async def send(self, track, producer, config, data):
    started = time.perf_counter()
    sequence = config.sequence_number
    try:
      packets = self.packetize(data)
    except (RuntimeError, TypeError, ValueError) as error:
      # Nothing has entered the transport yet. Restore the original native
      # path for this entire frame and the remainder of this session.
      config.sequence_number = sequence
      track.set_media_handler(self.original)
      self.packetize = None
      flog(f"[CLUSTER_H264_PACING] enabled=0 | reason={error}")
      return track.send(data) is not False, time.perf_counter() - started

    age = getattr(producer, "encoder_queue_age_s", 0.0)
    budget = max(0.0, min(RTP.max_span_s, RTP.queue_deadline_s - age))
    last_group = (len(packets) - 1) // RTP.burst_packets
    interval = min(RTP.burst_interval_s, budget / max(1, last_group))
    waited = 0.0
    batch = 0
    # The native packetizer allocates the whole sequence range up front.
    # Feedback polled between batches can only refer to packets already sent.
    self.next_sequence = sequence
    submitted = False
    timestamp = config.timestamp
    for index, packet in enumerate(packets):
      if index and index % RTP.burst_packets == 0 and interval:
        deadline = started + index // RTP.burst_packets * interval
        now = time.perf_counter()
        if deadline > now:
          await asyncio.sleep(deadline - now)
          if not track.is_open() or producer.readyState != "live":
            return None, 0.0
          waited += time.perf_counter() - now
          batch = 0
        else:
          self.late += 1
      submitted = track.send(packet) is not False
      seq = (sequence + index) & 0xffff
      self.writes[seq % len(self.writes)] = (seq, timestamp, time.perf_counter()) if submitted else None
      self.next_sequence = (sequence + index + 1) & 0xFFFF
      self.not_ready += not submitted
      batch += 1
      self.max_batch = max(self.max_batch, batch)
    elapsed = time.perf_counter() - started
    self.frames += int(waited > 0)
    self.packets += len(packets)
    self.span = max(self.span, elapsed)
    return submitted, elapsed - waited


class ClusterH264Stream(WebRTCAnswerStream):
  def __init__(self, offer_sdp, track):
    super().__init__(RTCSessionDescription(sdp=offer_sdp, type="offer"), consumed_camera_types=[], consume_audio=False,
                     video_producer_tracks=[track], audio_producer_tracks=[], should_add_data_channel=False)
    self._native_video_handlers = []
    self._pacer = None
    self._cluster_rtp_configs = {}
    self._submission_times = OrderedDict()
    self._cluster_rtcp_stats = dict.fromkeys(("nack_packets", "nack_requested", "nack_distance_ge100",
                                            "nack_distance_unavailable", "rtcp_invalid", "rtcp_limited"), 0)
    self._nack_distance_max = None
    self._failed_send_streak = None

  def _add_producer_tracks(self, remote_sdp=None):
    super()._add_producer_tracks(remote_sdp)
    # Retain the native chain's Python wrappers until this stream is closed,
    # including PLI callbacks. Shutdown still joins senders before closing ICE.
    for rtc_track, _producer, _config in self._track_state:
      self._cluster_rtp_configs[_config.ssrc] = _config
      handlers = []
      handler = rtc_track.get_media_handler()
      for _index in range(8):
        if handler is None:
          break
        handlers.append(handler)
        handler = handler.next()
      else:
        raise RuntimeError("Unexpected native H.264 media handler chain")
      self._native_video_handlers.extend(self._configure_nack_history(handlers))
      self._pacer = RtpFramePacer.install(rtc_track, _config, handlers)

  @staticmethod
  def _configure_nack_history(handlers):
    # Configure only this cluster's native chain, before connection/sending.
    # Preserve packetization, SR, PLI and any downstream handlers. Retain the
    # replaced wrapper until shutdown, just like all other native wrappers.
    indices = [index for index, handler in enumerate(handlers) if isinstance(handler, RtcpNackResponder)]
    if len(indices) != 1 or indices[0] == 0:
      flog("[CLUSTER_H264_NACK_POLICY] action=keep_default | reason=unrecognized_chain")
      return handlers
    index = indices[0]
    previous = handlers[index]
    replacement = RtcpNackResponder(max_size=RTP.nack_history_packets)
    if index + 1 < len(handlers):
      replacement.set_next(handlers[index + 1])
    handlers[index - 1].set_next(replacement)
    handlers[index] = replacement
    flog(f"[CLUSTER_H264_NACK_POLICY] cache_packets={RTP.nack_history_packets} | action=recent_repairs | native=1")
    return [*handlers, previous]

  def _update_receiver_report(self, camera_type, ssrc, message):
    packets, requested, status = parse_nack_feedback(message, ssrc)
    # The existing RR parser still receives its bounded ordinary messages,
    # including malformed prefixes it previously handled defensively.
    if isinstance(message, bytes) and len(message) <= RTP.max_rtcp_bytes:
      super()._update_receiver_report(camera_type, ssrc, message)
    if status is not None:
      self._cluster_rtcp_stats[f"rtcp_{status}"] += 1
      return
    self._cluster_rtcp_stats["nack_packets"] += packets
    self._cluster_rtcp_stats["nack_requested"] += len(requested)
    config = self._cluster_rtp_configs.get(ssrc)
    try:
      next_sequence = config.sequence_number
      if self._pacer is not None and self._pacer.next_sequence is not None:
        next_sequence = self._pacer.next_sequence
    except (AttributeError, RuntimeError, TypeError, ValueError):
      next_sequence = None
    available = type(next_sequence) is int and 0 <= next_sequence <= 0xFFFF
    for sequence in requested:
      distance = ((next_sequence - 1 - sequence) & 0xFFFF) if available else None
      if distance is None or distance >= 0x8000:
        self._cluster_rtcp_stats["nack_distance_unavailable"] += 1
      else:
        self._cluster_rtcp_stats["nack_distance_ge100"] += distance >= 100
        self._nack_distance_max = max(self._nack_distance_max or 0, distance)

  def get_cluster_rtcp_stats(self):
    """Cumulative request counters plus max observed distance since this call.

    Polling happens after native handling, so distance is not the age when
    retransmission was attempted, an RTT, or proof of a receiver reset.
    """
    snapshot = {**self._cluster_rtcp_stats, "nack_distance_max": self._nack_distance_max}
    self._nack_distance_max = None
    return snapshot

  def gap_submission_times(self, start_pts, end_pts):
    """Resolve a receiver's consecutive-packet gap against recent sends in this session."""
    if type(start_pts) is not int or type(end_pts) is not int or not (0 <= start_pts < 2**32 and 0 <= end_pts < 2**32):
      return None
    start, end = self._submission_times.get(start_pts), self._submission_times.get(end_pts)
    if start is None or end is None or end[0] < start[0]:
      return None
    return (end[0] - start[0]) * 1000, max(start[1], end[1]) * 1000

  def gap_packet_write_ms(self, endpoints):
    return self._pacer.write_gap_ms(endpoints) if self._pacer is not None else None

  def get_send_pressure_age(self, now):
    streak = self._failed_send_streak
    if streak is None or now - streak[1] >= RTP.send_pressure_max_age_s:
      return None
    # An isolated failed write is not sustained, even if the next AU is late.
    return streak[1] - streak[0]

  async def stop(self):
    await super().stop()
    self._pacer = None
    self._native_video_handlers.clear()
    self._cluster_rtp_configs.clear()

  async def _send_track_loop(self, rtc_track, producer_track, rtp_config):
    clock = CaptureClock()
    waiting_for_idr = False
    sent = invalid = gated = send_not_ready = 0
    access_units = idr_frames = max_access_unit_bytes = max_idr_bytes = 0
    last_send = None
    send_gap = send_elapsed = 0.0
    last_keyframe_stats = (0, 0, 0, 0)
    send_not_ready_at = None
    last_request = None
    note_submission = getattr(producer_track, "note_video_submission", lambda _submitted_idr: None)
    report_at = time.monotonic()
    flog("[CLUSTER_H264_SENDER] api=track_send | framing=validated_annexb4 | clock=camera_eof | rtcp=sr_pli_nack")
    try:
      while True:
        if not rtc_track.is_open():
          if rtc_track.is_closed():
            break
          await asyncio.sleep(0.01)
          continue
        packet = await producer_track.recv()
        # recv() can yield while a native connection is being closed.
        if not rtc_track.is_open() or producer_track.readyState != "live":
          break
        now = time.monotonic()
        try:
          data, keyframe = normalize_access_unit(bytes(packet))
        except ValueError as error:
          invalid += 1
          waiting_for_idr = True
          if last_request is None or now - last_request >= 1.0:
            flog(f"[CLUSTER_H264_SEND_WARN] Invalid access unit: {error}; requesting IDR | invalid={invalid}")
            producer_track.request_keyframe()
            last_request = now
          note_submission(False)
          continue
        if waiting_for_idr and not keyframe:
          gated += 1
          if last_request is None or now - last_request >= 1.0:
            producer_track.request_keyframe()
            last_request = now
          note_submission(False)
          continue
        waiting_for_idr = False
        access_units += 1
        max_access_unit_bytes = max(max_access_unit_bytes, len(data))
        if keyframe:
          idr_frames += 1
          max_idr_bytes = max(max_idr_bytes, len(data))
        pts = clock.pts(getattr(producer_track, "video_timestamp_eof", None), packet.pts)
        timestamp = (rtp_config.start_timestamp + pts) & 0xFFFFFFFF
        rtp_config.timestamp = timestamp
        # Time the native submission separately from intentional pacing.
        # A return value is not a delivery acknowledgement.
        send_started = time.monotonic()
        if self._pacer is None:
          submitted = rtc_track.send(data) is not False
          elapsed = time.monotonic() - send_started
        else:
          submitted, elapsed = await self._pacer.send(rtc_track, producer_track, rtp_config, data)
          if submitted is None:
            break
          if self._pacer.packetize is None:
            self._pacer = None
        send_elapsed = max(send_elapsed, elapsed)
        # Store timing only. At 20 Hz this covers 12.8 s of delayed feedback.
        self._submission_times[timestamp] = send_started, elapsed
        if len(self._submission_times) > 256:
          self._submission_times.popitem(last=False)
        if last_send is not None:
          send_gap = max(send_gap, send_started - last_send)
        last_send = send_started
        note_submission(submitted and keyframe)
        if not submitted:
          # The bool is the last RTP transport write's status, not the peer's
          # connection state. Even a sustained False streak can coexist with
          # live decoded video on the Pi. Recreating ICE from this bool turns
          # transport pressure into a multi-second display interruption. Real
          # failures still terminate through native closure/errors and the
          # receiver's decoded-video/control and C4 feedback timeouts.
          send_not_ready += 1
          if not rtc_track.is_open():
            break
          if send_not_ready_at is None:
            send_not_ready_at = now
            flog("[CLUSTER_H264_SEND_BACKPRESSURE] track_send=0 | action=keep_session")
          streak = self._failed_send_streak
          first = now if streak is None or now - streak[1] >= RTP.send_pressure_max_age_s else streak[0]
          self._failed_send_streak = (first, now)
          # Keep the live reference chain flowing, including P pictures. The
          # receiver requests an IDR if a packet was actually lost. A False
          # transport write alone must not create another burst of keyframes.
          await asyncio.sleep(0)
        else:
          if send_not_ready_at is not None:
            flog(f"[CLUSTER_H264_SEND_RECOVERED] pause_ms={(now - send_not_ready_at) * 1000:.1f} | "
                 + f"send_not_ready={send_not_ready}")
            send_not_ready_at = self._failed_send_streak = None
          sent += 1
        if now - report_at >= 10.0:
          pacing = "pacing=0"
          if self._pacer is not None:
            pace = self._pacer
            pacing = (f"pacing=1 | paced_frames={pace.frames} | rtp_packets={pace.packets} | "
                      + f"rtp_not_ready={pace.not_ready} | max_batch_packets={pace.max_batch} | "
                      + f"late_slots={pace.late} | frame_send_span_max_ms={pace.span * 1000:.2f}")
            pace.reset_stats()
          keyframe_stats = tuple(getattr(producer_track, name, 0) for name in
                                 ("keyframe_requests", "keyframe_coalesced", "keyframe_deferred", "keyframe_deferred_satisfied"))
          flog(f"[CLUSTER_H264_SEND_PERF] submitted_fps={sent / (now - report_at):.2f} | "
               + f"invalid={invalid} | idr_gated={gated} | send_not_ready={send_not_ready} | "
               + f"last_bytes={len(data)} | max_access_unit_bytes={max_access_unit_bytes} | "
               + f"access_units={access_units} | idr_frames={idr_frames} | max_idr_bytes={max_idr_bytes} | "
               + f"send_gap_max_ms={send_gap * 1000:.2f} | send_call_max_ms={send_elapsed * 1000:.2f} | {pacing} | "
               + f"idr_requests={keyframe_stats[0] - last_keyframe_stats[0]} | "
               + f"idr_coalesced={keyframe_stats[1] - last_keyframe_stats[1]} | "
               + f"idr_deferred={keyframe_stats[2] - last_keyframe_stats[2]} | "
               + f"idr_deferred_satisfied={keyframe_stats[3] - last_keyframe_stats[3]} | last_pts={pts} | clock=camera_eof")
          report_at, sent = now, 0
          access_units = idr_frames = max_access_unit_bytes = max_idr_bytes = 0
          send_gap = send_elapsed = 0.0
          last_keyframe_stats = keyframe_stats
    except asyncio.CancelledError:
      raise
    except Exception as error:
      flog(f"[CLUSTER_H264_SEND_ERROR] {type(error).__name__}: {error} | "
           + f"invalid={invalid} | idr_gated={gated} | send_not_ready={send_not_ready}")
      self.logger.exception("Error in cluster H.264 send loop")
    finally:
      self._failed_send_streak = None
      self._set_event(self.connection_stopped_event)

"""Release complete H.264 pictures promptly and recover small RTP gaps."""

import asyncio
import time
from collections import deque
from dataclasses import dataclass, replace

if __package__:
  from . import receiver_dependencies
else:
  import receiver_dependencies


def _supported_versions():
  # Keep previously verified PC installs working. Read the current receiver
  # pin once at startup, never on the RTP path.
  legacy = frozenset(("1.14.0", "1.15.0", "1.17.2"))
  try:
    return legacy | {receiver_dependencies.requirements()["aiortc"]}
  except (OSError, ValueError):
    return legacy


@dataclass(frozen=True, slots=True)
class JitterConfig:
  profile_level_id: str = "42e01f"
  packetization_mode: str = "1"
  rtp_clock_hz: int = 90_000
  contiguous_gap_s: float = 0.1
  timer_floor_s: float = 0.001
  repair_grace_s: float = 0.15
  burst_repair_s: float = 0.10  # Allow a retry and two camera periods on a recovering link.
  stale_frame_s: float = 0.25  # One group of five pictures at 20 Hz.
  nack_retry_s: float = 0.025  # Retry halfway through the 20 Hz frame period.
  max_retry_packets: int = 4
  max_outstanding_repairs: int = 8
  max_slice_gap: int = 12  # Up to three four-packet C4 batches in a single live FU-A.
  slice_nack_interval_s: float = 1.0
  repair_history: int = 96  # C4 retains this many RTP packets.
  reassembly_packets: int = 256  # Headroom for a burst of two GOPs, with zero prefetch.
  discard_ttl_s: float = 3.0  # Cover delayed originals across multiple keyframe recoveries.
  recent_packets: int = 2048  # Identities only; do not retain RTP payloads.
  supported_versions: frozenset[str] = _supported_versions()
  annex_b: bytes = b"\x00\x00\x00\x01"
  adjacent_pts_ticks: int = 6750  # One and a half frame periods at 90 kHz.


JITTER = JitterConfig()


def h264_offer_codecs(codecs):
  # C4 uses the first offered H.264 payload type and answers with constrained
  # baseline. Offering baseline first can leave aiortc routing a different PT.
  return [codec for codec in codecs if codec.mimeType.lower() == "video/h264"
          and str(codec.parameters.get("profile-level-id", "")).lower() == JITTER.profile_level_id
          and str(codec.parameters.get("packetization-mode")) == JITTER.packetization_mode][:1]


def _nal_types(data):
  return (nal[0] & 31 for nal in data.split(JITTER.annex_b) if nal)


def _valid_nals(kinds, *, independent):
  sps = pps = idr = predicted = False
  for kind in kinds:
    if kind == 7:
      sps = True
    elif kind == 8 and sps:
      pps = True
    elif kind == 5 and pps:
      idr = True
    elif kind == 1 and not independent:
      predicted = True
    elif kind not in (6, 9, 12):  # SEI, access unit delimiter, filler
      return False
  return idr != predicted


def _valid_picture(packets, *, independent):
  """Verify fragment boundaries and require an SPS/PPS-prefixed IDR after a gap."""
  kinds = []
  fragment = None
  for packet in packets:
    payload = packet.payload
    if len(payload) < 2:
      return False
    kind = payload[0] & 31
    if kind == 28:  # FU-A
      kind = payload[1] & 31
      if len(payload) < 3 or not 1 <= kind <= 23:
        return False
      if payload[1] & 0x80:
        if fragment is not None or payload[1] & 0x40:
          return False
        fragment = kind
      else:
        if fragment != kind:
          return False
        if payload[1] & 0x40:
          fragment = None
        continue
    elif fragment is not None:
      return False
    # aiortc has already validated and depayloaded the packet. A STAP-A may
    # contain both parameter sets, and even the complete IDR in a single RTP.
    if kind == 24:
      kinds.extend(_nal_types(packet._data))
    else:
      kinds.append(kind)
  return fragment is None and _valid_nals(kinds, independent=independent)


@dataclass(frozen=True, slots=True)
class _PendingSlice:
  ssrc: int
  payload_type: int
  timestamp: int
  first: int
  count: int
  since: float
  missing: frozenset[int]


class _NackRetry:
  """Let aiortc send one more request if a small loss survives its first NACK."""

  def __init__(self, native, recovery):
    self.native = native
    self.recovery = recovery
    self.missing = set()
    self.retried = set()
    self.last_idr_request = None
    self.last_slice_at = -float("inf")
    self.pending = None
    self._timer = self._task = None

  def _clear_pending(self):
    self.pending = None
    if self._timer is not None:
      self._timer.cancel()
      self._timer = None

  def close(self):
    self._clear_pending()
    if self._task is not None:
      self._task.cancel()

  def _wake(self):
    self._timer = None
    if self.pending is not None and self._task is None:
      self._task = self.recovery.loop.create_task(self._retry(self.pending))

  def retry(self):
    # aiortc 1.18 polls for repeat NACKs. Our one bounded retry runs at
    # 25 ms, before its 200 ms retry interval and the end of our repair grace.
    return False

  async def _retry(self, pending):
    try:
      receiver = self.recovery.receiver
      if (receiver is None or self.pending is not pending or not getattr(receiver, "_enabled", True)
          or receiver._RTCRtpReceiver__nack_generator is not self):
        return
      if self._select(self.recovery.clock(), pending[1]):
        await receiver._send_rtcp_nack(pending[1], sorted(self.missing))
    except OSError:
      pass
    finally:
      self._task = None

  def add(self, packet):
    previous_max = self.native.max_seq
    missed = self.native.add(packet)
    if not self.native.missing:
      self._clear_pending()
      self.retried.clear()
      return False
    now = self.recovery.clock()
    if not missed:
      if self.pending is None:
        return False
      started, ssrc = self.pending
      if packet.ssrc != ssrc:
        self._clear_pending()
        return False
      if now - started < JITTER.nack_retry_s:
        return False
    return self._select(now, packet.ssrc, packet if missed else None, previous_max)

  def _live_slice_gap(self, packet, previous_max, outstanding, now):
    # Several old holes and one contiguous gap in the current picture need
    # different treatment. Only the latter can be repaired with a single
    # bounded request, without repeating the previous chain or waiting longer.
    if (previous_max is None or outstanding != len(self.missing) or outstanding > JITTER.max_slice_gap
        or ((packet.sequence_number - previous_max) & 0xffff) != outstanding + 1
        or self.recovery.waiting_for_idr or self.recovery.last_picture_at is None
        or not 0 <= now - self.recovery.last_picture_at < JITTER.stale_frame_s
        or now - self.last_slice_at < JITTER.slice_nack_interval_s or self.last_idr_request == (packet.ssrc, packet.timestamp)):
      return False
    ring = self.recovery.native._packets
    prev = ring[previous_max % len(ring)]
    if (prev is None or prev.sequence_number != previous_max or prev.marker or prev.timestamp != packet.timestamp
        or prev.ssrc != packet.ssrc or prev.payload_type != packet.payload_type):
      return False
    left, right = prev.payload, packet.payload
    if len(left) < 3 or len(right) < 3 or left[0] != right[0] or right[0] & 31 != 28:
      return False
    kind = right[1] & 31
    return kind in (1, 5) and left[1] & 31 == kind and not left[1] & 0x40 and not right[1] & 0x80

  def _select(self, now, media_ssrc, packet=None, previous_max=None):
    if packet is None and (self.pending is None or now - self.pending[0] >= JITTER.repair_grace_s):
      self._clear_pending()
      return False

    # A keyframe may have advanced the decoder beyond a missing range.
    # Do not ask for that old chain again on the next unrelated loss.
    origin = self.recovery.native._origin
    self.missing = {seq for seq in self.native.missing if (origin is None or ((seq - origin) & 0xffff) < 0x8000)
                    and ((self.native.max_seq - seq) & 0xffff) < JITTER.repair_history}
    self._clear_pending()
    if not self.missing:
      return False
    if packet is not None:
      self.retried.intersection_update(self.missing)
      # The native generator reports *all* outstanding packets on each
      # new gap. Replaying the old list on a saturated link can crowd out
      # the next IDR. Request only the new range, with a bounded backlog.
      outstanding = len(self.missing)
      if previous_max is not None:
        self.missing = {seq for seq in self.missing if 0 < ((seq - previous_max) & 0xffff) < 0x8000}
      if outstanding > JITTER.max_outstanding_repairs and self._live_slice_gap(packet, previous_max, outstanding, now):
        self.last_slice_at = now
        self.recovery.slice_pending = _PendingSlice(
          ssrc=media_ssrc, payload_type=packet.payload_type, timestamp=packet.timestamp,
          first=(packet.sequence_number - outstanding) & 0xffff, count=outstanding,
          since=now, missing=frozenset(self.missing),
        )
        self.recovery.slice_nacks += 1
        if packet.payload[1] & 31 == 5:
          self.last_idr_request = media_ssrc, packet.timestamp
      elif outstanding > JITTER.max_outstanding_repairs:
        # A burst can take the parameter sets just before an IDR. Limit
        # recovery to the preceding packet at a slice start or a short
        # hole inside a fragmented slice. Send at most once per IDR.
        width = ((packet.sequence_number - previous_max - 1) & 0xffff) if previous_max is not None else 0
        single_burst = width > JITTER.max_slice_gap and width == outstanding == len(self.missing)
        payload = packet.payload
        kind = payload[0] & 31 if len(payload) >= 2 else None
        idr_fragment = kind == 28 and len(payload) >= 3 and payload[1] & 31 == 5
        if kind == 5 or (idr_fragment and payload[1] & 0x80):
          self.missing.intersection_update({(packet.sequence_number - 1) & 0xffff})
        elif not idr_fragment:
          self.missing.clear()
        picture = media_ssrc, packet.timestamp
        if 0 < len(self.missing) <= JITTER.max_retry_packets and self.last_idr_request != picture:
          self.last_idr_request = picture
          self.recovery.idr_nacks += 1
        else:
          self.missing.clear()
          if single_burst:
            # No packet in this new range was requested. Still allow two periods
            # for reordering before a verified, independent IDR may supersede it.
            self.recovery.unrequested = (media_ssrc, packet.payload_type, (packet.sequence_number - width) & 0xffff, width, now)
      self.recovery.nack_suppressed += outstanding - len(self.missing)
      if not self.missing:
        return False
      if outstanding <= JITTER.max_retry_packets:
        self.pending = now, media_ssrc
        # A quiet radio will not supply the next packet to drive the retry.
        if self.recovery.loop is not None and callable(getattr(self.recovery.receiver, "_send_rtcp_nack", None)):
          self._timer = self.recovery.loop.call_later(JITTER.nack_retry_s, self._wake)
    else:
      self.missing.difference_update(self.retried)
      if not self.missing:
        return False
      self.retried.update(self.missing)
      self.recovery.nack_retries += 1
    return True


class H264JitterRecovery:
  def __init__(self, native, clock=time.monotonic):
    self.native = native
    self.clock = clock
    self.receiver = self.loop = self._timer = self.nack = None
    self.drained_frames = self.deadline_releases = self.burst_releases = self.history_releases = 0
    self.missing_seq = None
    self.missing_since = 0.0
    self.pending_marker = None
    self.complete_marker = None
    self.discarded = deque(maxlen=16)
    self._received = [None] * JITTER.recent_packets
    self.waiting_for_idr = True
    self.initial_fragments = deque(maxlen=native.capacity)
    self.late_discards = self.broken_references = 0
    self.resyncs = self.idr_nacks = self.newer_idrs = 0
    self.slice_nacks = self.slice_fills = 0
    self.slice_pending: _PendingSlice | None = None
    self.unrequested = None
    self.unrequested_releases = 0
    self._unrequested_deadline = None
    self.marker_frames = self.nack_retries = self.nack_suppressed = 0
    self.last_packet_at = self.last_picture_at = None
    self._last_picture_pts = None
    self._picture_due_at = 0.0
    self._burst_until = 0.0
    self.last_packet_seq = self.last_packet_pts = self.last_packet_ssrc = None
    self.gap_timestamps = None
    self.arrival = None
    self.packet_gap = self.picture_gap = self.contiguous_gap = 0.0
    self.frame_class = None
    if getattr(native, "_prefetch", None) == 0:
      # 1.14/1.15 wait for a new timestamp. The batch API in 1.17+
      # already releases marked pictures and must retain its list result.
      from aiortc.jitterbuffer import JitterFrame
      self.frame_class = JitterFrame

  def take_metrics(self):
    fields = {"rtp_gap_max_ms": self.packet_gap * 1000, "jitter_output_gap_max_ms": self.picture_gap * 1000,
              "jitter_marker_frames": self.marker_frames, "jitter_nack_retries": self.nack_retries,
              "jitter_nack_suppressed": self.nack_suppressed,
              "jitter_slice_nacks": self.slice_nacks, "jitter_slice_fills": self.slice_fills,
              "jitter_idr_nacks": self.idr_nacks, "jitter_newer_idrs": self.newer_idrs,
              "jitter_late_discards": self.late_discards, "jitter_broken_references": self.broken_references,
              "jitter_drained_frames": self.drained_frames, "jitter_deadline_releases": self.deadline_releases,
              "jitter_burst_releases": self.burst_releases, "jitter_history_releases": self.history_releases,
              "jitter_unrequested_releases": self.unrequested_releases,
              "rtp_contiguous_gap_max_ms": self.contiguous_gap * 1000}
    if self.gap_timestamps is not None:
      fields["gap_start_pts"], fields["gap_end_pts"] = self.gap_timestamps
      self.gap_timestamps = None
    if self.arrival is not None:
      fields.update(self.arrival.take_metrics())
    self.packet_gap = self.picture_gap = self.contiguous_gap = 0.0
    return fields

  def add(self, packet, **kwargs):
    now = self.clock()
    if self.slice_pending is not None:
      self._track_slice(packet, now, self.slice_pending)
    if self.arrival is not None:
      self.arrival.packet(packet, now)
    if self.last_packet_at is not None:
      gap = now - self.last_packet_at
      self.packet_gap = max(self.packet_gap, gap)
      # Consecutive packets in the same or adjacent 20 Hz picture, allowing
      # clock jitter. For a pause, let C4 match both ends against its own
      # submission times without comparing wall clocks between devices.
      seq_delta = (packet.sequence_number - self.last_packet_seq) & 0xffff
      pts_delta = (packet.timestamp - self.last_packet_pts) & 0xffffffff
      if seq_delta == 1 and pts_delta <= JITTER.adjacent_pts_ticks and gap > self.contiguous_gap:
        self.contiguous_gap = gap
        if gap >= JITTER.contiguous_gap_s:
          self.gap_timestamps = self.last_packet_pts, packet.timestamp
    self.last_packet_seq, self.last_packet_pts, self.last_packet_ssrc = packet.sequence_number, packet.timestamp, packet.ssrc
    self.last_packet_at = now
    retained = self.complete_marker
    if self.native._origin is None:
      pli, frames = self._start(packet, now, **kwargs)
    else:
      pli, frames = self._add(packet, now, **kwargs)
    frames = self._check_references(now, pli, frames)
    if self.loop is not None and (pli or frames):
      self._cancel_timer()
      if not pli:
        ring = self.native._packets
        # Repairing the first of several gaps can release an older picture.
        # Preserve the independent picture still blocked by the next gap.
        if retained is not None and ring[retained.sequence_number % len(ring)] is retained:
          self.complete_marker = retained
        if self.complete_marker is not None or (self.frame_class and ring[self.native._origin % len(ring)] is not None):
          # Let aiortc enqueue its own picture before draining any more.
          self._schedule_flush(packet)
    return pli, frames

  def give_up(self, timestamp):
    """Handle aiortc 1.18's feedback tick when no new RTP drives the buffer."""
    origin = self.native._origin
    if origin is None:  # _start may still be waiting for the first header.
      return False, []
    pli, frames = self.native.give_up(timestamp)
    if not pli:
      return pli, frames
    now = self.clock()
    skipped = (self.native._origin - origin) & 0xffff
    # A late duplicate may have arrived last. Use the feedback clock that
    # actually expired the gap, so its delayed original cannot reset the ring.
    self._remember_discard(now, origin, skipped, self.last_packet_ssrc, timestamp, frames)
    self._cancel_timer()
    self.pending_marker = self.complete_marker = self.missing_seq = None
    return pli, self._check_references(now, pli, frames)

  def _check_references(self, now, pli, frames):
    if pli:
      # Native overflow can return a perfectly assembled P picture whose
      # references have been discarded. A decoder may conceal that loss
      # without reporting an error. C4 prefixes each IDR with SPS and PPS.
      self.waiting_for_idr = True
      self._last_picture_pts = None
      self._burst_until = 0.0
    if frames and self.waiting_for_idr:
      frames = self._resume_at_idr(frames)
    if frames:
      self._note_picture(now, frames[-1] if isinstance(frames, list) else frames)
    return frames

  def _note_picture(self, now, frame):
    if self.last_picture_at is not None:
      self.picture_gap = max(self.picture_gap, now - self.last_picture_at)
    # A queued picture can arrive hundreds of milliseconds late. Its RTP
    # timestamp tells us how far the camera actually advanced during the gap.
    # Only use relative time, before aiortc remaps timestamps for the decoder.
    due = now
    if self._last_picture_pts is not None and self.last_picture_at is not None:
      ticks = (frame.timestamp - self._last_picture_pts) & 0xffffffff
      # A lasting shift in network latency must not shorten repairs for the
      # rest of the drive. Limit the estimate to one GOP after a real pause.
      if now - self.last_picture_at >= JITTER.repair_grace_s:
        self._burst_until = now + JITTER.stale_frame_s
        self._picture_due_at = self.last_picture_at
      if now < self._burst_until and 0 < ticks < 0x80000000:
        due = min(now, self._picture_due_at + ticks / JITTER.rtp_clock_hz)
    self._picture_due_at = max(due, now - JITTER.stale_frame_s)
    self._last_picture_pts = frame.timestamp
    self.last_picture_at = now

  def _cancel_timer(self):
    if self._timer is not None:
      self._timer.cancel()
      self._timer = None

  def close(self):
    self._cancel_timer()
    if self.nack is not None:
      self.nack.close()
    self.receiver = self.loop = None

  def _arm_deadline(self, marker, now):
    if self.loop is None:
      return
    self._cancel_timer()
    self._timer = self.loop.call_later(max(JITTER.timer_floor_s, self._repair_deadline() - now), self._schedule_flush, marker)

  def _schedule_flush(self, packet):
    self._timer = self.loop.create_task(self._flush(packet))

  async def _flush(self, packet):
    """Release ready pictures on the receiver loop, even if the radio goes quiet."""
    self._timer = None
    receiver = self.receiver
    if (receiver is None or receiver._RTCRtpReceiver__jitter_buffer is not self
        or not receiver._RTCRtpReceiver__decoder_thread or not getattr(receiver, "_enabled", True)):
      return
    codec = receiver._RTCRtpReceiver__codecs.get(packet.payload_type)
    if codec is None or codec.mimeType.lower() != "video/h264":
      return

    def enqueue(frame):
      frame.timestamp = receiver._RTCRtpReceiver__timestamp_mapper.map(frame.timestamp)
      receiver._RTCRtpReceiver__decoder_queue.put_nowait((codec, frame))

    marker = self.complete_marker
    self._drain_ready(packet, enqueue)
    if (marker is None or marker.ssrc != packet.ssrc or marker.payload_type != packet.payload_type
        or self.native._packets[marker.sequence_number % self.native.capacity] is not marker):
      return
    now = self.clock()
    if now < self._repair_deadline():
      self.complete_marker = marker
      self._arm_deadline(marker, now)
      return
    # Revalidate the retained IDR after any partial repair, without
    # generating a new packet, NACK or sequence number.
    self.complete_marker = None
    pli, frames = self._check_marker(marker, now, False, None if self.frame_class else [], retained=True)
    frames = self._check_references(now, pli, frames)
    if frames:
      self.deadline_releases += 1
      # 1.18 gates decoding on a keyframe after loss or decoder errors.
      # Hand off the IDR in this same task before a later RTP can overtake it.
      if hasattr(receiver, "_handle_encoded_frames"):
        await receiver._handle_encoded_frames(codec, marker.ssrc, frames, pli_flag=pli)
        return
      for frame in frames if isinstance(frames, list) else (frames,):
        enqueue(frame)
      self._drain_ready(marker, enqueue)

  def _drain_ready(self, packet, enqueue):
    if self.frame_class is None or self.waiting_for_idr:
      return
    # The single-picture API can leave a contiguous run in the ring after
    # one delayed fragment repairs several pictures. Stop at the first hole.
    ring = self.native._packets
    for _ in range(len(ring)):
      first = ring[self.native._origin % len(ring)]
      if first is None or first.ssrc != packet.ssrc or first.payload_type != packet.payload_type:
        break
      marker = self._picture_tail(first)
      if marker is None:
        break
      frame = self._release_marker(marker, ((marker.sequence_number - first.sequence_number) & 0xffff) + 1)
      if frame is None:
        break
      self._note_picture(self.clock(), frame)
      enqueue(frame)
      self.drained_frames += 1

  def _picture_tail(self, first):
    ring = self.native._packets
    for offset in range(len(ring)):
      part = ring[(first.sequence_number + offset) % len(ring)]
      if part is None or part.timestamp != first.timestamp or part.ssrc != first.ssrc or part.payload_type != first.payload_type:
        return None
      if part.marker:
        return part
    return None

  def _start(self, packet, now, **kwargs):
    # The first sequence number fixes the native buffer's lower bound. An
    # IDR slice arriving before its SPS would permanently exclude the header.
    # Let an ordinary P picture establish the sequence, but never decode it
    # until _resume_at_idr has found the stream's first independent picture.
    if not packet._data.startswith(JITTER.annex_b) or not any(kind in (1, 7) for kind in _nal_types(packet._data)):
      self.initial_fragments.append(packet)
      return False, None if self.frame_class is not None else []

    pli, frames = self._add(packet, now, **kwargs)
    if self.initial_fragments:
      # Only replay later fragments of this exact picture, including across
      # sequence wrap. A whole lost first picture must not delay the next IDR.
      pending = {((p.sequence_number - packet.sequence_number) & 0xffff): p for p in self.initial_fragments
                 if p.ssrc == packet.ssrc and p.timestamp == packet.timestamp}
      self.initial_fragments.clear()
      for offset in sorted(pending):
        if frames or pli:
          break
        if 0 < offset < self.native.capacity:
          pli, frames = self._add(pending[offset], now, **kwargs)
    return pli, frames

  def _resume_at_idr(self, frames):
    batch = isinstance(frames, list)
    for i, frame in enumerate(frames if batch else (frames,)):
      if frame.data.startswith(JITTER.annex_b) and _valid_nals(_nal_types(frame.data), independent=True):
        self.waiting_for_idr = False
        return frames[i:] if batch else frame
      self.broken_references += 1
    return [] if batch else None

  def _release_marker(self, marker, count):
    if self.frame_class is None:
      return None
    ring, origin = self.native._packets, self.native._origin
    packets = [ring[(origin + i) % len(ring)] for i in range(count)]
    if (packets[-1] is not marker or any(p is None or p.timestamp != marker.timestamp or p.ssrc != marker.ssrc
                                         or (p.marker and p is not marker) for p in packets)
        or not _valid_picture(packets, independent=self.last_picture_at is None)):
      return None
    frame = self.frame_class(data=b"".join(p._data for p in packets), timestamp=marker.timestamp)
    self.native.remove(count)
    self.marker_frames += 1
    self.pending_marker = self.complete_marker = self.missing_seq = None
    return frame

  def _repair_deadline(self):
    due = self._normal_deadline()
    return due if self._unrequested_deadline is None else min(due, self._unrequested_deadline)

  def _normal_deadline(self):
    # A burst after radio silence can contain a whole new GOP. An intact
    # IDR can end an existing stall without another full repair timeout.
    due = self.missing_since + JITTER.repair_grace_s
    if self.last_picture_at is None:
      return due
    # A stale predecessor released in the same burst must not restart a
    # full grace period for a complete IDR. Keep the existing silence cap.
    burst_due = max(self.missing_since + JITTER.burst_repair_s, self._picture_due_at + JITTER.stale_frame_s)
    return min(due, self.last_picture_at + JITTER.stale_frame_s, burst_due)

  def _gap_started_at(self, marker, missing, end, now):
    # NACK processing starts with the first packet beyond the hole. A
    # paced or delayed IDR marker can arrive much later. Count the time
    # already spent waiting, keeping the full grace for reordered packets.
    ring, origin = self.native._packets, self.native._origin
    for i in range(missing + 1, end + 1):
      part = ring[(origin + i) % len(ring)]
      if part is not None and part.ssrc == marker.ssrc and part.payload_type == marker.payload_type:
        seen = self._received[part.sequence_number % JITTER.recent_packets]
        if seen is not None and seen[0] == (part.ssrc, part.sequence_number, part.timestamp):
          now = min(now, seen[1])
    return now

  def _track_slice(self, packet, now, pending: _PendingSlice):
    # Count a filled hole only while it is still in the live receive window.
    # RTP does not distinguish a late original from a retransmission.
    origin = self.native._origin
    if (origin is None or now - pending.since >= JITTER.repair_grace_s
        or ((pending.first - origin) & 0xffff) >= self.native.capacity):
      self.slice_pending = None
    elif (packet.ssrc == pending.ssrc and packet.payload_type == pending.payload_type and packet.timestamp == pending.timestamp
          and packet.sequence_number in pending.missing):
      if len(pending.missing) == 1:
        self.slice_fills += 1
        self.slice_pending = None
      else:
        self.slice_pending = replace(pending, missing=pending.missing - {packet.sequence_number})

  def _wait_for_repair(self, packet, now):
    # Only bypass the grace for an already verified independent picture.
    # A different stream cannot evict packets from this sender's cache.
    marker = self.complete_marker
    # A partially repaired burst must not buy a new wait for each remaining
    # fragment. Keep the original history bound until the entire hole fills.
    pending = self.slice_pending
    if (pending is not None and self.missing_seq is not None and ((self.missing_seq - pending.first) & 0xffff) < pending.count
        and packet.ssrc == pending.ssrc and packet.payload_type == pending.payload_type
        and (marker is None or (packet.ssrc == marker.ssrc and packet.payload_type == marker.payload_type))
        and JITTER.repair_history <= ((packet.sequence_number - pending.first) & 0xffff) < 0x8000):
      return False
    if (self.missing_seq is not None
        and (marker is None or (packet.ssrc == marker.ssrc and packet.payload_type == marker.payload_type))
        and JITTER.repair_history <= ((packet.sequence_number - self.missing_seq) & 0xffff) < 0x8000
        and self.native._packets[self.missing_seq % self.native.capacity] is None):
      return False
    return now < self._repair_deadline()

  def _remember_discard(self, now, origin, length, ssrc, timestamp, frames):
    self.discarded.append((now + JITTER.discard_ttl_s, origin, length, ssrc, timestamp, isinstance(frames, list)))

  def _add(self, packet, now, **kwargs):
    # A delayed original can be more than 100 packets behind even after
    # several successful repairs. Native aiortc treats it as a sender restart.
    while self.discarded and now >= self.discarded[0][0]:
      self.discarded.popleft()
    slot = packet.sequence_number % JITTER.recent_packets
    identity = packet.ssrc, packet.sequence_number, packet.timestamp
    if self.native._origin is not None and 0 < ((self.native._origin - packet.sequence_number) & 0xffff) < 0x8000:
      # A retransmission can finish the frame long before its original gets
      # here. An exact duplicate behind the read head is not a sender restart.
      seen = self._received[slot]
      if seen is not None and seen[0] == identity and 0 <= now - seen[1] < JITTER.discard_ttl_s:
        self.late_discards += 1
        return False, None if self.frame_class else []
      for _, origin, length, ssrc, timestamp, batch_api in self.discarded:
        if (packet.ssrc == ssrc and ((packet.sequence_number - origin) & 0xffff) < length
            and ((timestamp - packet.timestamp) & 0xffffffff) <= JITTER.rtp_clock_hz * JITTER.discard_ttl_s):
          self.late_discards += 1
          return False, [] if batch_api else None
    self._received[slot] = identity, now
    before = self.native._origin
    pli, frames = self.native.add(packet, **kwargs)
    if pli and before is not None:
      # The native ring may also advance on its own during a long outage.
      # Only a forward skip defines a retired range in this stream.
      skipped = (self.native._origin - before) & 0xffff
      if 0 < skipped < 0x8000:
        self._remember_discard(now, before, skipped, packet.ssrc, packet.timestamp, frames)
      else:
        self.discarded.clear()
        self._received = [None] * JITTER.recent_packets
        self._received[slot] = identity, now
    if frames or pli:
      self.pending_marker = self.complete_marker = self.missing_seq = None
    if frames:
      return pli, frames
    if packet.marker:
      self.pending_marker = packet
    marker = self.complete_marker or self.pending_marker
    retained = self.complete_marker is not None
    if retained:
      # An IDR can arrive during the repair grace. Recheck it as soon as
      # that grace expires without waiting for another group of pictures.
      if self._wait_for_repair(packet, now):
        return pli, frames
      self.complete_marker = None
    elif marker is None or (packet.timestamp, packet.ssrc) != (marker.timestamp, marker.ssrc):
      # A later frame's marker can arrive before an earlier IDR's final
      # repair. Look only at the contiguous tail of the repaired picture.
      marker = self._picture_tail(packet)
      if marker is None:
        return pli, frames

    return self._check_marker(marker, now, pli, frames, retained=retained, **kwargs)

  def _independent_start(self, marker, missing, end):
    # Scan backwards within this timestamp. A gap inside a fragmented IDR
    # cannot qualify: the tail lacks the parameter sets and slice start.
    ring, origin = self.native._packets, self.native._origin
    start = end
    while start > missing + 1:
      previous = ring[(origin + start - 1) % len(ring)]
      if (previous is None or previous.timestamp != marker.timestamp or previous.ssrc != marker.ssrc
          or previous.payload_type != marker.payload_type or previous.marker):
        break
      start -= 1
    if not _valid_picture((ring[(origin + i) % len(ring)] for i in range(start, end + 1)), independent=True):
      return None
    if any(earlier is not None and earlier.timestamp == marker.timestamp and earlier.ssrc == marker.ssrc
           for earlier in (ring[(origin + i) % len(ring)] for i in range(start))):
      return None
    return start

  def _check_marker(self, marker, now, pli, frames, *, retained=False, **kwargs):
    # Examine only a marked frame still held by the native jitter buffer.
    # A successful repair before the grace expires follows the native path.
    origin = self.native._origin
    ring = self.native._packets
    end = (marker.sequence_number - origin) & 0xffff
    if end >= len(ring) or ring[marker.sequence_number % len(ring)] is not marker:
      self.complete_marker = None
      return pli, frames
    missing = next((i for i in range(end) if ring[(origin + i) % len(ring)] is None), None)
    if missing is None:
      self.complete_marker = None
      return pli, self._release_marker(marker, end + 1) if frames is None else frames
    sequence = (origin + missing) & 0xffff
    if not retained and sequence != self.missing_seq:
      self.missing_seq = sequence
      self.missing_since = self._gap_started_at(marker, missing, end, now)

    start = self._independent_start(marker, missing, end)
    if start is None:
      return pli, frames
    if not retained:
      self._unrequested_deadline = None
      if self.unrequested is not None and self.last_picture_at is not None:
        ssrc, payload_type, first, count, since = self.unrequested
        offset = (sequence - first) & 0xffff
        if (marker.ssrc == ssrc and marker.payload_type == payload_type and 0 <= now - since < JITTER.repair_grace_s
            and offset < count
            # A second gap may have a live repair request. Keep its full grace.
            and all(ring[(origin + i) % len(ring)] is not None for i in range(missing + count - offset, end))):
          self._unrequested_deadline = since + JITTER.burst_repair_s
    # Retained markers have already reached a deadline or gone beyond
    # sender history. Rechecking just the older marker would restart a wait.
    if not retained and self._wait_for_repair(marker, now):
      self.complete_marker = marker
      self._arm_deadline(marker, now)
      return pli, frames

    early_unrequested = self._repair_deadline() <= now < self._normal_deadline()
    if early_unrequested:
      self.unrequested_releases += 1
    elif now < self._repair_deadline():
      self.history_releases += 1
    if retained:
      # During the grace period a burst can put another intact IDR beyond
      # a second hole. Native draining stops at that hole and the radio may
      # already be quiet. Recheck only on release, retaining contiguous runs.
      hole = None
      for i in range(end + 1, len(ring)):
        part = ring[(origin + i) % len(ring)]
        if part is None:
          hole = i
        elif hole is not None and part.marker and part.ssrc == marker.ssrc and part.payload_type == marker.payload_type:
          newer = self._independent_start(part, hole, i)
          if newer is not None:
            start, end, marker = newer, i, part
            hole = None
            self.newer_idrs += 1

    # Native reassembly owns the verified frame and all following packets.
    # Its add API returns a list in 1.17+ and a single frame or None in 1.14/1.15.
    self._remember_discard(now, origin, end + 1, marker.ssrc, marker.timestamp, frames)
    self.native.remove(start)
    self.resyncs += 1
    if (not early_unrequested and self.last_picture_at is not None
        and now < min(self.missing_since + JITTER.repair_grace_s, self.last_picture_at + JITTER.stale_frame_s)
        and now >= self._repair_deadline()):
      self.burst_releases += 1
    self.missing_seq = None
    self.pending_marker = None
    self.complete_marker = None
    next_pli, frames = self.native.add(marker, **kwargs)
    if frames is None:
      frames = self._release_marker(marker, end - start + 1)
    return pli or next_pli, frames


def install_h264_jitter_recovery(receiver):
  """Install only on a recognized, empty, per-session aiortc video buffer."""
  try:
    from aiortc import __version__
    from aiortc.jitterbuffer import JitterBuffer
    from aiortc.rtcrtpreceiver import NackGenerator, RTCRtpReceiver
  except ImportError:
    return None
  native = getattr(receiver, "_RTCRtpReceiver__jitter_buffer", None)
  if (__version__ not in JITTER.supported_versions or type(native) is not JitterBuffer or not getattr(native, "_is_video", False)
      or getattr(native, "_origin", False) is not None or not isinstance(getattr(native, "_packets", None), list)
      or len(native._packets) != getattr(native, "capacity", 0) or not callable(getattr(native, "remove", None))
      or not callable(getattr(native, "add", None))
      or (getattr(native, "_prefetch", None) != 0 and getattr(native, "_keep", None) != 0)):
    return None

  # A new pin alone cannot guarantee compatibility with aiortc's private
  # receiver API. Check the hooks before replacing either native object.
  nack = getattr(receiver, "_RTCRtpReceiver__nack_generator", None)
  nack_ready = (type(nack) is NackGenerator and getattr(nack, "max_seq", False) is None
                and isinstance(getattr(nack, "missing", None), (set, dict)) and not nack.missing and callable(getattr(nack, "add", None)))
  if type(receiver) is RTCRtpReceiver and not (
    nack_ready and isinstance(getattr(receiver, "_RTCRtpReceiver__codecs", None), dict)
    and callable(getattr(getattr(receiver, "_RTCRtpReceiver__timestamp_mapper", None), "map", None))
    and getattr(getattr(receiver, "_RTCRtpReceiver__decoder_queue", None), "maxsize", None) == 0
    and hasattr(receiver, "_RTCRtpReceiver__decoder_thread") and callable(getattr(receiver, "_send_rtcp_nack", None))
  ):
    return None
  if hasattr(receiver, "_retry_feedback") and not (
    callable(getattr(native, "give_up", None)) and callable(getattr(receiver, "_handle_encoded_frames", None))
  ):
    return None
  if native.capacity == 128 and getattr(native, "_prefetch", None) == 0:
    # Replace only an empty legacy ring. Capacity limits reordering, not playout.
    native = JitterBuffer(capacity=JITTER.reassembly_packets, prefetch=0, is_video=True)
  adapter = H264JitterRecovery(native)
  try:
    loop = asyncio.get_running_loop()
  except RuntimeError:
    loop = None
  adapter.arrival = getattr(loop, "rtp_arrival", None)
  if type(receiver) is RTCRtpReceiver and loop is not None:
    adapter.loop = loop
    adapter.receiver = receiver
  if nack_ready:
    receiver._RTCRtpReceiver__nack_generator = adapter.nack = _NackRetry(nack, adapter)
  receiver._RTCRtpReceiver__jitter_buffer = adapter
  return adapter

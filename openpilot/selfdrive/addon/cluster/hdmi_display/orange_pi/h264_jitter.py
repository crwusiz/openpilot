"""Resume the H.264 stream at a complete keyframe behind an unrepaired RTP gap."""

import time


REPAIR_GRACE_S = 0.15
SUPPORTED_VERSIONS = ("1.14.0", "1.15.0", "1.17.2")
ANNEX_B = b"\x00\x00\x00\x01"


def _is_independent_frame(packets):
  """Check the sender's SPS/PPS-prefixed IDR, including fragmented NAL boundaries."""
  sps = pps = idr = False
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
    kinds = ([nal[0] & 31 for nal in packet._data.split(ANNEX_B) if nal] if kind == 24 else (kind,))
    for nal_type in kinds:
      if nal_type == 7:
        sps = True
      elif nal_type == 8 and sps:
        pps = True
      elif nal_type == 5 and pps:
        idr = True
      elif nal_type not in (6, 9, 12):  # SEI, access unit delimiter, filler
        return False
  return idr and fragment is None


class H264JitterRecovery:
  def __init__(self, native, clock=time.monotonic):
    self.native = native
    self.clock = clock
    self.missing_seq = None
    self.missing_since = 0.0
    self.pending_marker = None
    self.complete_marker = None
    self.discarded = None
    self.resyncs = 0

  def add(self, packet, **kwargs):
    if self.discarded is not None:
      origin, length, marker, expires, batch_api = self.discarded
      if self.clock() >= expires:
        self.discarded = None
      elif (packet.ssrc == marker.ssrc and ((packet.sequence_number - origin) & 0xffff) < length
            and ((marker.timestamp - packet.timestamp) & 0xffffffff) <= 90000):
        # A delayed original from the discarded range can be >100 packets
        # behind. Older aiortc would interpret it as a sender restart.
        return False, [] if batch_api else None
    pli, frames = self.native.add(packet, **kwargs)
    if frames:
      self.missing_seq = None
      self.pending_marker = None
      self.complete_marker = None
      return pli, frames
    if packet.marker:
      self.pending_marker = packet
    marker = self.complete_marker or self.pending_marker
    if self.complete_marker is not None:
      # An IDR can arrive during the repair grace. Recheck it as soon as
      # that grace expires without waiting for another group of pictures.
      if self.clock() - self.missing_since < REPAIR_GRACE_S:
        return pli, frames
      self.complete_marker = None
    elif marker is None or (packet.timestamp, packet.ssrc) != (marker.timestamp, marker.ssrc):
      return pli, frames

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
      return pli, frames
    sequence = (origin + missing) & 0xffff
    now = self.clock()
    if sequence != self.missing_seq:
      self.missing_seq, self.missing_since = sequence, now

    # Scan backwards within this timestamp. A gap inside a fragmented IDR
    # cannot qualify: its remaining packets lack the SPS/PPS and slice start.
    start = end
    while start > missing + 1:
      previous = ring[(origin + start - 1) % len(ring)]
      if previous is None or previous.timestamp != marker.timestamp or previous.ssrc != marker.ssrc or previous.marker:
        break
      start -= 1
    if not _is_independent_frame(ring[(origin + i) % len(ring)] for i in range(start, end + 1)):
      return pli, frames
    if any(earlier is not None and earlier.timestamp == marker.timestamp and earlier.ssrc == marker.ssrc
           for earlier in (ring[(origin + i) % len(ring)] for i in range(start))):
      return pli, frames
    if now - self.missing_since < REPAIR_GRACE_S:
      self.complete_marker = marker
      return pli, frames

    # Native reassembly owns the verified frame and all following packets.
    # Its add API returns a list in 1.17 and a single frame or None in 1.14/1.15.
    self.discarded = origin, end + 1, marker, now + 1.0, isinstance(frames, list)
    self.native.remove(start)
    self.resyncs += 1
    self.missing_seq = None
    self.pending_marker = None
    self.complete_marker = None
    next_pli, frames = self.native.add(marker, **kwargs)
    return pli or next_pli, frames


def install_h264_jitter_recovery(receiver):
  """Install only on a recognized, empty, per-session aiortc video buffer."""
  try:
    from aiortc import __version__
    from aiortc.jitterbuffer import JitterBuffer
  except ImportError:
    return None
  native = getattr(receiver, "_RTCRtpReceiver__jitter_buffer", None)
  if (__version__ not in SUPPORTED_VERSIONS or type(native) is not JitterBuffer or not getattr(native, "_is_video", False)
      or getattr(native, "_origin", False) is not None or not isinstance(getattr(native, "_packets", None), list)
      or len(native._packets) != getattr(native, "capacity", 0) or not callable(getattr(native, "remove", None))):
    return None
  adapter = H264JitterRecovery(native)
  receiver._RTCRtpReceiver__jitter_buffer = adapter
  return adapter

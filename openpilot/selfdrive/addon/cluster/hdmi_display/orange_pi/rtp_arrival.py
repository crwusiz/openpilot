"""Drain short bursts on the Pi's dedicated media loop and time matching RTP packets."""

import asyncio
from asyncio import selector_events
import socket
import struct
import sys
import time
from types import SimpleNamespace

try:
  from .h264_protocol import GAP_PROBE
except ImportError:
  from h264_protocol import GAP_PROBE

# Limit each turn so a burst cannot starve ICE, control reads or the decoder.
ARRIVAL = SimpleNamespace(
  batch_packets=8,
  batch_s=0.001,
  max_datagram_bytes=65_535,
  rtp_header=struct.Struct("!xxHII"),
  timespec=struct.Struct("@ll"),
  # Linux aarch64/x86_64 use two 64-bit longs for SCM_TIMESTAMPNS.
  timestampns=getattr(socket, "SO_TIMESTAMPNS", 35),
  history=512,
  gap_threshold_s=0.1,
  stamp_ttl_s=10.0,
  max_clock_step_s=0.005,
  probe_interval_s=0.13,
  probe_timer_floor_s=0.005,
  probe_count=3,
)


class RtpArrival:
  """Keep only packet identities and times. Confirm each header after SRTP processing."""

  def __init__(self):
    self._stamps = [None] * ARRIVAL.history
    self._last = None
    self._last_state = None
    self._state_gap = self._states = 0
    self._peak = self._timed = self._seen = self.max_batch = 0
    self._fields = {}
    self.probe = None

  def received(self, data, ancillary):
    if len(data) < ARRIVAL.rtp_header.size or data[0] >> 6 != 2 or 192 <= data[1] <= 223:
      return
    for level, kind, value in ancillary:
      if level == socket.SOL_SOCKET and kind == ARRIVAL.timestampns and len(value) >= ARRIVAL.timespec.size:
        sec, ns = ARRIVAL.timespec.unpack_from(value)
        wall = time.time_ns()
        read = time.monotonic()
        age = (wall - sec * 1_000_000_000 - ns) / 1e9
        if 0 <= age < ARRIVAL.stamp_ttl_s and 0 <= ns < 1_000_000_000:
          identity = ARRIVAL.rtp_header.unpack_from(data)
          self._stamps[identity[0] % ARRIVAL.history] = identity, read - age, read, wall / 1e9 - read
        return

  def state(self, now):
    if self._last is not None:
      self._states += 1
      self._state_gap = max(self._state_gap, now - self._last_state)
      self._last_state = now

  def packet(self, packet, now):
    key = packet.sequence_number, packet.timestamp, packet.ssrc
    slot = key[0] % ARRIVAL.history
    stamp = self._stamps[slot]
    self._seen += 1
    if stamp is not None and stamp[0] == key and 0 <= now - stamp[2] < ARRIVAL.stamp_ttl_s:
      self._stamps[slot] = None
      self._timed += 1
    else:
      stamp = None
    if self._last is not None:
      before, prev, start = self._last
      gap = now - before
      if gap >= ARRIVAL.gap_threshold_s and gap > self._peak:
        self._peak = gap
        self._fields = {
          "rtp_gap_tcp_updates": self._states,
          "rtp_gap_tcp_max_ms": max(self._state_gap, now - self._last_state) * 1000,
        }
        if self.probe is not None:
          self._fields.update(self.probe.metrics())
        if prev[2] == key[2]:
          self._fields["rtp_gap_seq_step"] = (key[0] - prev[0]) & 0xffff
          self._fields["gap_packets"] = [prev[0], prev[1], key[0], key[1]]
          # A wall-clock step invalidates kernel timing for this pair.
          if stamp is not None and start is not None and abs(stamp[3] - start[3]) < ARRIVAL.max_clock_step_s and stamp[1] >= start[1]:
            self._fields.update(rtp_gap_kernel_ms=(stamp[1] - start[1]) * 1000,
                                rtp_gap_socket_wait_ms=(stamp[2] - stamp[1]) * 1000,
                                rtp_gap_dispatch_ms=(now - stamp[2]) * 1000,
                                rtp_gap_prev_wait_ms=(before - start[1]) * 1000)
    if self.probe is not None and self.probe.attempts:
      self.probe.reset()
    self._last = now, key, stamp
    self._last_state = now
    self._state_gap = self._states = 0

  def take_metrics(self):
    # Keep the previous packet and intervening TCP state across report boundaries.
    fields, self._fields = self._fields, {}
    fields.update(udp_read_batch_max=self.max_batch, udp_rtp_timed=self._timed, udp_rtp_seen=self._seen)
    self._peak = self._timed = self._seen = self.max_batch = 0
    return fields


class GapProbe:
  """Check two-way UDP progress during a video pause, without queuing an IDR."""

  @classmethod
  def start(cls, loop, control, token, visible):
    if not isinstance(token, str) or len(token) != 2 * GAP_PROBE.token_bytes or control.family != socket.AF_INET:
      return None
    try:
      key = bytes.fromhex(token)
      if len(key) != GAP_PROBE.token_bytes:
        return None
      return cls(loop, control.getpeername(), key, visible)
    except (OSError, ValueError, NotImplementedError):
      return None

  def __init__(self, loop, peer, key, visible):
    self.loop, self.visible = loop, visible
    self.arrival = loop.rtp_arrival
    self.key = key
    self.serial = 0
    self.reset()
    self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
      self.sock.setblocking(False)
      self.sock.connect(peer)
      self.loop.add_reader(self.sock.fileno(), self._receive)
    except Exception:
      self.sock.close()
      raise
    self.arrival.probe = self
    self.timer = self.loop.call_later(ARRIVAL.probe_interval_s, self._tick)

  def reset(self):
    self.attempts = self.sent = self.acks = 0
    self.pending = {}
    self.best_ms = None

  def _tick(self):
    now = time.monotonic()
    delay = ARRIVAL.probe_interval_s
    if self.arrival._last is not None and self.visible() and self.attempts < ARRIVAL.probe_count:
      age = now - self.arrival._last[0]
      if age < delay:
        delay -= age
      else:
        self.attempts += 1
        self.serial = (self.serial + 1) & 0xffffffff
        serial = self.serial.to_bytes(GAP_PROBE.serial_bytes, "big")
        try:
          self.sock.send(GAP_PROBE.query + self.key + serial)
        except OSError:
          pass
        else:
          self.pending[serial] = now
          self.sent += 1
    self.timer = self.loop.call_later(max(delay, ARRIVAL.probe_timer_floor_s), self._tick)

  def _receive(self):
    try:
      data = self.sock.recv(64)
    except OSError:
      return
    if data[:-GAP_PROBE.serial_bytes] == GAP_PROBE.reply + self.key:
      start = self.pending.pop(data[-GAP_PROBE.serial_bytes:], None)
      if start is not None:
        self.acks += 1
        elapsed = (time.monotonic() - start) * 1000
        self.best_ms = elapsed if self.best_ms is None else min(elapsed, self.best_ms)

  def metrics(self):
    result = {"rtp_gap_probe_sent": self.sent, "rtp_gap_probe_acks": self.acks}
    if self.acks:
      result["rtp_gap_probe_min_ms"] = self.best_ms
    return result

  def close(self):
    self.arrival.probe = None
    self.timer.cancel()
    self.loop.remove_reader(self.sock.fileno())
    self.sock.close()


_DatagramTransport = getattr(selector_events, "_SelectorDatagramTransport", None)


class _MediaDatagrams(_DatagramTransport or object):
  """CPython's normal datagram writer and lifecycle, with bounded reads on Linux."""

  def _read_ready(self):
    clock = self._loop.rtp_arrival
    deadline = time.monotonic() + ARRIVAL.batch_s
    for count in range(1, ARRIVAL.batch_packets + 1):
      if self._conn_lost or self._closing or not self.is_reading():
        break
      try:
        data, ancillary, _, addr = self._sock.recvmsg(ARRIVAL.max_datagram_bytes, socket.CMSG_SPACE(ARRIVAL.timespec.size))
      except (BlockingIOError, InterruptedError):
        break
      except OSError as exc:
        self._protocol.error_received(exc)
        break
      clock.received(data, ancillary)
      clock.max_batch = max(count, clock.max_batch)
      self._protocol.datagram_received(data, addr)
      if time.monotonic() >= deadline:
        break


class MediaEventLoop(asyncio.SelectorEventLoop):
  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    self.rtp_arrival = RtpArrival()

  def _make_datagram_transport(self, sock, protocol, address=None, waiter=None, extra=None):
    if (sys.platform == "linux" and ARRIVAL.timespec.size == 16 and hasattr(sock, "recvmsg")
        and hasattr(_DatagramTransport, "is_reading") and hasattr(self, "_ensure_fd_no_transport")):
      try:
        sock.setsockopt(socket.SOL_SOCKET, ARRIVAL.timestampns, 1)
      except OSError:
        pass
      else:
        self._ensure_fd_no_transport(sock)
        return _MediaDatagrams(self, sock, protocol, address, waiter, extra)
    return super()._make_datagram_transport(sock, protocol, address, waiter, extra)

"""Drain short bursts on the Pi's dedicated media loop and time matching RTP packets."""

import asyncio
from asyncio import selector_events
from collections import deque
from dataclasses import dataclass, field
import socket
import struct
import sys
import time
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING or __package__:
  from .h264_protocol import GAP_PROBE
  from .receiver_resources import GapInterfaceSampler
else:
  from h264_protocol import GAP_PROBE
  from receiver_resources import GapInterfaceSampler


# Limit each turn so a burst cannot starve ICE, control reads or the decoder.
@dataclass(frozen=True, slots=True)
class ArrivalConfig:
  batch_packets: int = 8
  batch_s: float = 0.001
  max_datagram_bytes: int = 65_535
  rtp_header: struct.Struct = field(default_factory=lambda: struct.Struct("!xxHII"))
  timespec: struct.Struct = field(default_factory=lambda: struct.Struct("@ll"))
  # Linux aarch64/x86_64 use two 64-bit longs for SCM_TIMESTAMPNS.
  timestampns: int = getattr(socket, "SO_TIMESTAMPNS", 35)
  rxq_ovfl: int = getattr(socket, "SO_RXQ_OVFL", 40)
  drop_counter: struct.Struct = field(default_factory=lambda: struct.Struct("=I"))
  history: int = 512
  gap_history: int = 64
  gap_threshold_s: float = 0.1
  stamp_ttl_s: float = 10.0
  max_clock_step_s: float = 0.005
  probe_interval_s: float = 0.13
  probe_timer_floor_s: float = 0.005
  probe_count: int = 3


ARRIVAL = ArrivalConfig()


class _PacketStamp(NamedTuple):
  identity: tuple[int, int, int]
  kernel: float
  read: float
  offset: float
  source: object | None
  drops: int


class RtpArrival:
  """Keep only packet identities and times. Confirm each header after SRTP processing."""

  def __init__(self):
    self._stamps: list[_PacketStamp | None] = [None] * ARRIVAL.history
    self._last: tuple[float, tuple[int, int, int], _PacketStamp | None] | None = None
    self._last_state = 0.0  # Set by each RTP packet before the interval is measured.
    self._state_gap = self._states = 0
    self._peak = self._timed = self._seen = self.max_batch = 0
    self._fields: dict[str, float | list[int]] = {}
    self._gaps: deque[tuple[float, float]] = deque(maxlen=ARRIVAL.gap_history)
    self._coverage_start = None
    self.probe = None

  def received(self, data, ancillary, source=None):
    if len(data) < ARRIVAL.rtp_header.size or data[0] >> 6 != 2 or 192 <= data[1] <= 223:
      return
    timestamp: tuple[int, int] | None = None
    # With SO_RXQ_OVFL enabled Linux omits the cmsg while the counter is zero.
    drops = 0
    for level, kind, value in ancillary:
      if level != socket.SOL_SOCKET:
        continue
      if kind == ARRIVAL.timestampns and len(value) >= ARRIVAL.timespec.size:
        timestamp = ARRIVAL.timespec.unpack_from(value)
      elif kind == ARRIVAL.rxq_ovfl:
        if len(value) >= ARRIVAL.drop_counter.size:
          drops = ARRIVAL.drop_counter.unpack_from(value)[0]
        else:
          source = None
    if timestamp is None:
      return
    sec, ns = timestamp
    wall = time.time_ns()
    read = time.monotonic()
    age = (wall - sec * 1_000_000_000 - ns) / 1e9
    if 0 <= age < ARRIVAL.stamp_ttl_s and 0 <= ns < 1_000_000_000:
      identity = ARRIVAL.rtp_header.unpack_from(data)
      self._stamps[identity[0] % ARRIVAL.history] = _PacketStamp(identity, read - age, read, wall / 1e9 - read, source, drops)

  def state(self, now: float):
    if self._last is not None:
      self._states += 1
      self._state_gap = max(self._state_gap, now - self._last_state)
      self._last_state = now

  def packet(self, packet, now: float):
    key: tuple[int, int, int] = packet.sequence_number, packet.timestamp, packet.ssrc
    slot = key[0] % ARRIVAL.history
    stamp = self._stamps[slot]
    self._seen += 1
    if stamp is not None and stamp.identity == key and 0 <= now - stamp.read < ARRIVAL.stamp_ttl_s:
      self._stamps[slot] = None
      self._timed += 1
    else:
      stamp = None
    if self._last is None or self._last[1][2] != key[2]:
      self._gaps.clear()
      self._coverage_start = now
    if self._last is not None:
      before, prev, start = self._last
      gap = now - before
      if gap >= ARRIVAL.gap_threshold_s and prev[2] == key[2]:
        if len(self._gaps) == self._gaps.maxlen:
          self._coverage_start = self._gaps[0][1]
        self._gaps.append((before, now))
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
          if stamp is not None and start is not None:
            if stamp.source is not None and stamp.source is start.source:
              dropped = (stamp.drops - start.drops) & 0xffffffff
              if dropped < 2**31:
                self._fields["rtp_gap_socket_drops"] = dropped
            # A wall-clock step invalidates kernel timing for this pair.
            if abs(stamp.offset - start.offset) < ARRIVAL.max_clock_step_s and stamp.kernel >= start.kernel:
              self._fields.update(rtp_gap_kernel_ms=(stamp.kernel - start.kernel) * 1000,
                                  rtp_gap_kernel_end_s=round(stamp.kernel, 3),
                                  rtp_gap_socket_wait_ms=(stamp.read - stamp.kernel) * 1000,
                                  rtp_gap_dispatch_ms=(now - stamp.read) * 1000,
                                  rtp_gap_prev_wait_ms=(before - start.kernel) * 1000)
              if self.probe is not None:
                self._fields.update(self.probe.interface_metrics(stamp.kernel))
    if self.probe is not None and self.probe.attempts:
      self.probe.reset()
    self._last = now, key, stamp
    self._last_state = now
    self._state_gap = self._states = 0

  def camera_gap_metrics(self, previous: float, decoded: float, displayed: float) -> dict[str, float]:
    """Match completed RTP gaps to the longest visible stall, across report boundaries."""
    if self._coverage_start is None or not self._coverage_start <= previous <= decoded <= displayed:
      return {}
    total = longest = count = 0
    resumed = None
    for start, end in self._gaps:
      if previous < end <= decoded:
        duration = end - max(previous, start)
        total += duration
        longest = max(longest, duration)
        count += 1
        resumed = end
    fields = {"camera_gap_rtp_count": count, "camera_gap_rtp_total_ms": total * 1000, "camera_gap_rtp_max_ms": longest * 1000,
              "camera_gap_decode_to_display_ms": (displayed - decoded) * 1000}
    if resumed is not None:
      fields["camera_gap_rtp_to_decode_ms"] = (decoded - resumed) * 1000
    return fields

  def take_metrics(self):
    # Keep the previous packet and intervening TCP state across report boundaries.
    fields, self._fields = self._fields, {}
    fields.update(udp_read_batch_max=self.max_batch, udp_rtp_timed=self._timed, udp_rtp_seen=self._seen)
    self._peak = self._timed = self._seen = self.max_batch = 0
    return fields


class GapProbe:
  """Check two-way UDP progress during a video pause, without queuing an IDR."""

  @classmethod
  def start(cls, loop, control, token, visible, *, interface=None):
    if not isinstance(token, str) or len(token) != 2 * GAP_PROBE.token_bytes or control.family != socket.AF_INET:
      return None
    try:
      key = bytes.fromhex(token)
      if len(key) != GAP_PROBE.token_bytes:
        return None
      return cls(loop, control.getpeername(), key, visible, interface=interface)
    except (OSError, ValueError, NotImplementedError):
      return None

  def __init__(self, loop, peer, key, visible, *, interface=None):
    self.loop, self.visible = loop, visible
    self.arrival = loop.rtp_arrival
    self.key = key
    self.serial = 0
    self.interface = GapInterfaceSampler(interface)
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
    self.first_probe = None
    self.probe_span_ms = None
    self.first_rtt_ms = None
    self.first_sample = self.last_sample = None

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
          if not self.sent:
            self.first_probe = self.serial, round(age * 1000, 2)
            self.first_sample = self.interface.request()
          elif self.sent == ARRIVAL.probe_count - 1 and self.first_probe is not None:
            self.probe_span_ms = round(age * 1000 - self.first_probe[1], 2)
            if self.first_sample is not None:
              self.last_sample = self.interface.request()
          self.pending[serial] = now
          self.sent += 1
    self.timer = self.loop.call_later(max(delay, ARRIVAL.probe_timer_floor_s), self._tick)

  def _receive(self):
    try:
      data = self.sock.recv(64)
    except OSError:
      return
    if data[:-GAP_PROBE.serial_bytes] == GAP_PROBE.reply + self.key:
      serial = data[-GAP_PROBE.serial_bytes:]
      start = self.pending.pop(serial, None)
      if start is not None:
        self.acks += 1
        elapsed = (time.monotonic() - start) * 1000
        if self.first_probe is not None and int.from_bytes(serial, "big") == self.first_probe[0]:
          self.first_rtt_ms = elapsed
        self.best_ms = elapsed if self.best_ms is None else min(elapsed, self.best_ms)

  def interface_metrics(self, until):
    changes = self.interface.delta(self.first_sample, self.last_sample, until)
    return {"rtp_pi_rx_" + key: value for key, value in changes.items()}

  def metrics(self):
    result = {"rtp_gap_probe_sent": self.sent, "rtp_gap_probe_acks": self.acks}
    if self.first_probe is not None:
      result["gap_probe_id"], result["gap_probe_delay_ms"] = self.first_probe
    if self.probe_span_ms is not None:
      result["rtp_probe_pi_span_ms"] = self.probe_span_ms
    if self.first_rtt_ms is not None:
      result["rtp_gap_probe_first_ms"] = self.first_rtt_ms
    if self.acks:
      result["rtp_gap_probe_min_ms"] = self.best_ms
    return result

  def close(self):
    self.arrival.probe = None
    self.timer.cancel()
    self.loop.remove_reader(self.sock.fileno())
    self.sock.close()


_DatagramTransport = getattr(selector_events, "_SelectorDatagramTransport", object)


class _MediaDatagrams(_DatagramTransport):
  """CPython's normal datagram writer and lifecycle, with bounded reads on Linux."""

  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    # Socket drop counters belong to this transport, even when ICE changes
    # sockets mid-stream. Kernel timestamps remain usable without the option.
    try:
      self._sock.setsockopt(socket.SOL_SOCKET, ARRIVAL.rxq_ovfl, 1)
    except OSError:
      self._drop_source = None
    else:
      self._drop_source = object()

  def _read_ready(self):
    clock = self._loop.rtp_arrival
    source = getattr(self, "_drop_source", None)
    space = socket.CMSG_SPACE(ARRIVAL.timespec.size) + socket.CMSG_SPACE(ARRIVAL.drop_counter.size)
    deadline = time.monotonic() + ARRIVAL.batch_s
    for count in range(1, ARRIVAL.batch_packets + 1):
      if self._conn_lost or self._closing or not self.is_reading():
        break
      try:
        data, ancillary, flags, addr = self._sock.recvmsg(ARRIVAL.max_datagram_bytes, space)
      except (BlockingIOError, InterruptedError):
        break
      except OSError as exc:
        self._protocol.error_received(exc)
        break
      clock.received(data, ancillary, None if flags & getattr(socket, "MSG_CTRUNC", 8) else source)
      clock.max_batch = max(count, clock.max_batch)
      self._protocol.datagram_received(data, addr)
      if time.monotonic() >= deadline:
        break


class MediaEventLoop(asyncio.SelectorEventLoop):
  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    self.rtp_arrival = RtpArrival()

  def _make_datagram_transport(self, sock, protocol, address=None, waiter=None, extra=None):
    ensure_free = getattr(self, "_ensure_fd_no_transport", None)
    if (sys.platform == "linux" and ARRIVAL.timespec.size == 16 and hasattr(sock, "recvmsg")
        and hasattr(_DatagramTransport, "is_reading") and callable(ensure_free)):
      try:
        sock.setsockopt(socket.SOL_SOCKET, ARRIVAL.timestampns, 1)
      except OSError:
        pass
      else:
        ensure_free(sock)
        return _MediaDatagrams(self, sock, protocol, address, waiter, extra)
    fallback = getattr(super(), "_make_datagram_transport", None)
    if fallback is None:
      raise NotImplementedError("Datagram transport unavailable")
    return fallback(sock, protocol, address, waiter, extra)

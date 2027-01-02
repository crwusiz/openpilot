#!/usr/bin/env python3
import argparse
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
import ipaddress
import logging
import os
import select
import signal
import socket
import stat
from threading import Condition, Thread
from time import monotonic, process_time
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_confirmation import GuidanceTitles
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import (
    COMMAND, LIVE, WIRE, compact_guidance, encode_frame, encode_header, encode_live, guidance_log_fields, guidance_title, live_body_fits, read_frame,
  )
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import cluster_guidance
elif __package__:
  from .navdy_confirmation import GuidanceTitles
  from .navdy_protocol import (
    COMMAND, LIVE, WIRE, compact_guidance, encode_frame, encode_header, encode_live, guidance_log_fields, guidance_title, live_body_fits, read_frame,
  )
  from .tbt_icons import cluster_guidance
else:
  from navdy_confirmation import GuidanceTitles
  from navdy_protocol import (
    COMMAND, LIVE, WIRE, compact_guidance, encode_frame, encode_header, encode_live, guidance_log_fields, guidance_title, live_body_fits, read_frame,
  )
  from tbt_icons import cluster_guidance


LOG = logging.getLogger("navi_tbt_bridge")


@dataclass(frozen=True, slots=True)
class BluezProfileConfig:
  service: str = "org.bluez"
  interface: str = "org.bluez.Profile1"
  path: str = "/org/openpilot/navdy"


BLUEZ_PROFILE = BluezProfileConfig()


@dataclass(frozen=True, slots=True)
class RelayConfig:
  navigation_apps: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({0: "TMAP", 1: "NAVER"}))
  forwarded: frozenset[int] = LIVE.controls | LIVE.commands
  offer_timeout_s: float = 0.75
  heartbeat_s: float = 2.0
  retry_s: float = 2.0
  io_timeout_s: float = 3.0
  close_timeout_s: float = 0.1
  max_pending_frames: int = 32
  max_pending_bytes: int = 2 * WIRE.max_frame_size
  send_chunk_bytes: int = 65_536
  stats_interval_s: float = 30.0
  source_switch_s: float = 2.0
  slow_read_s: float = 0.100
  read_history: int = 32


RELAY = RelayConfig()


@dataclass
class RelayTotals:
  # Keep counts across reporting windows. A send may finish after the
  # Bluetooth thread rotates its stats. Each field has a single writer.
  guidance_rx: int = 0
  guidance_status_zero: int = 0
  guidance_tx: int = 0
  guidance_expired: int = 0
  guidance_udp_errors: int = 0
  progress_oversize: int = 0


@dataclass
class RelayStats:
  started_at: float
  cpu_start: float
  relay_rx_bytes: int = 0
  guidance_saved_bytes: int = 0
  ignored_rx_bytes: int = 0
  image_rx_bytes: int = 0
  queue_peak: int = 0
  coalesced: int = 0
  slow_reads: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=RELAY.read_history))
  totals: RelayTotals = field(default_factory=RelayTotals)


def send_frame(conn, command, payload):
  if len(payload) <= RELAY.send_chunk_bytes:
    conn.sendall(encode_frame(command, payload))
  else:
    conn.sendall(encode_header(command, len(payload)))
    view = memoryview(payload)
    for offset in range(0, len(view), RELAY.send_chunk_bytes):
      conn.sendall(view[offset:offset + RELAY.send_chunk_bytes])


def endpoint_from_file(path, port):
  try:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
      if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return None
      return str(ipaddress.IPv4Address(stream.read(24).decode("ascii").strip())), port
  except (OSError, ValueError):
    return None


class _RelayLink:
  """One TCP session and its optional live datagram channel."""

  def __init__(self, conn):
    self.tcp = conn
    self.endpoint = conn.getpeername()
    self.started = monotonic()
    self.control = self.sequence = 0
    self.offer = b""
    self.key = None
    self.udp = None
    self.last_error_at = float("-inf")

  def close(self):
    if self.udp is not None:
      self.udp.close()
      self.udp = None

  def _check_offer(self):
    # An older C4 never writes back. Wait only during the first fraction
    # of a second after hello, then check for a late offer without blocking.
    while len(self.offer) < LIVE.offer.size:
      wait = max(0., self.started + RELAY.offer_timeout_s - monotonic())
      if not select.select([self.tcp], [], [], wait)[0]:
        return
      chunk = self.tcp.recv(LIVE.offer.size - len(self.offer))
      if not chunk:
        raise ConnectionError("C4 closed the guidance session")
      self.offer += chunk
    magic, key = LIVE.offer.unpack(self.offer)
    if magic != LIVE.magic:
      raise ConnectionError("unknown guidance protocol")
    self.key = key
    try:
      self.udp = socket.socket(self.tcp.family, socket.SOCK_DGRAM)
      self.udp.bind((self.tcp.getsockname()[0], 0))
      self.udp.setblocking(False)
    except OSError as exc:
      self.close()
      LOG.warning("[NAVDY LINK] UDP unavailable, keeping TCP guidance: %s", exc)
      return
    LOG.info("[NAVDY LINK] live=udp port=%d control=tcp", self.endpoint[1])

  def send(self, command, payload, received_at, stats):
    if command in LIVE.controls:
      send_frame(self.tcp, command, payload)
      self.control += 1
      return

    if self.key is None:
      self._check_offer()
    if monotonic() - received_at >= LIVE.max_age_s:
      if command == COMMAND.guidance:
        stats.totals.guidance_expired += 1
      return
    if self.udp is None or self.key is None:
      small = compact_guidance(payload) if command == COMMAND.guidance else payload
      stats.guidance_saved_bytes += len(payload) - len(small)
      send_frame(self.tcp, command, small)
      if command == COMMAND.guidance:
        stats.totals.guidance_tx += 1
      return

    # Only progress is forwarded verbatim. Large phone guidance is compacted
    # by encode_live and must always reach the guidance decoder.
    if command == COMMAND.progress and not live_body_fits(payload):
      stats.totals.progress_oversize += 1
      return

    self.sequence += 1
    try:
      elapsed_ms = round((received_at - self.started) * 1000)
      packet = encode_live(self.key, self.control, self.sequence, elapsed_ms, command, payload)
      self.udp.sendto(packet, self.endpoint)
      if command == COMMAND.guidance:
        stats.totals.guidance_tx += 1
        stats.guidance_saved_bytes += max(0, len(payload) - len(packet))
    except (ValueError, OSError) as exc:
      if command == COMMAND.guidance:
        stats.totals.guidance_udp_errors += 1
      # Never retry an old fix, enqueue it on TCP, or tear down the route.
      now = monotonic()
      if now - self.last_error_at >= RELAY.stats_interval_s:
        LOG.warning("[NAVDY LINK] dropped live update type=0x%04x reason=%s", command, type(exc).__name__)
        self.last_error_at = now


class NavdySession:
  def __init__(self, bt_socket, endpoint):
    self.bt_socket = bt_socket
    self.get_endpoint = endpoint if callable(endpoint) else lambda: endpoint
    self.changed = Condition()
    self.stopped = False
    self.forwarding = False
    self.reset_forwarding = False
    self.tcp_socket = None
    self.active = None
    self.route = None
    self.initial_guidance = None
    self.ever_forwarded = False
    self.pending = deque()
    self.pending_bytes = 0
    self.stats = RelayStats(monotonic(), process_time())
    self.last_guidance_key = None
    self.last_guidance_log = float("-inf")
    self.titles = GuidanceTitles()
    self.phone_started_at = None
    self.phone_guidance_at = None
    self.phone_source: tuple[int, int] | None = None
    self.stopped_source: tuple[float, int, int, int] | None = None
    self.phone_guidance_count = 0
    self.phone_progress_count = 0
    self.phone_route_count = 0
    self.worker = Thread(target=self.run, name="navdy-rfcomm", daemon=True)

  def _finish_writes(self):
    # Called under self.changed. The phone and TCP workers can observe the same disconnect.
    if self.tcp_socket is not None:
      with suppress(OSError):
        self.tcp_socket.shutdown(socket.SHUT_WR)
      self.tcp_socket = None

  def stop(self):
    with self.changed:
      self.stopped = True
      self._finish_writes()
      self.changed.notify_all()
    with suppress(OSError):
      self.bt_socket.shutdown(socket.SHUT_RDWR)

  def run(self):
    LOG.info("Navdy Bluetooth connected")
    forwarder = Thread(target=self.forward, name="navdy-tcp", daemon=True)
    forwarder.start()
    try:
      with self.bt_socket.makefile("rb") as stream:
        while (frame := read_frame(stream, commands=RELAY.forwarded, on_discard=self.record_discard,
                                  on_payload_read=self.record_payload_read)) is not None:
          command, payload = frame
          now = monotonic()
          self.stats.relay_rx_bytes += len(payload)
          self.queue_frame(command, payload, now)
          self.record_phone_frame(command, payload, now)
          self.report_traffic(now)
    except (OSError, ValueError, EOFError) as exc:
      if not self.stopped:
        LOG.warning("Navdy Bluetooth input ended: %s", exc)
    finally:
      self.stop()
      self.bt_socket.close()
      self.log_phone_end("disconnect", monotonic())
      self.report_traffic(monotonic(), final=True)
      LOG.info("Navdy Bluetooth disconnected")

  def record_phone_frame(self, command, payload, now):
    # Count original Bluetooth frames, including identical samples and updates coalesced for forwarding.
    if command == COMMAND.active:
      if payload == b"\x01" and self.phone_started_at is None:
        self.titles.clear()
        self.phone_started_at = now
        self.phone_guidance_at = None
        self.phone_guidance_count = self.phone_progress_count = self.phone_route_count = 0
        LOG.info("[NAVDY BT] event=start")
      elif payload == b"\x00":
        self.log_phone_end("stop", now)
    elif command == COMMAND.guidance:
      self.phone_guidance_count += 1
      self.phone_guidance_at = now
      if (caption := guidance_title(payload)) is not None:
        guide, title = caption
        assert guide.navi_type is not None
        turn, _, _ = cluster_guidance(guide.navi_type, guide.turn_type, guide.distance, guide.next_turn_type, guide.next_distance,
                                      unprotected_left=bool(guide.unprotected_left), guide_hint=guide.guide_hint)
        self.titles.update(now, guide.navi_type, turn, guide.distance, guide.destination_distance, title)
      else:
        self.titles.clear()
      self.log_guidance(payload, now, has_title=caption is not None)
    elif command == COMMAND.progress:
      self.phone_progress_count += 1
    elif command == COMMAND.route:
      self.titles.clear()
      self.phone_route_count += 1
      LOG.info("Navdy route frame points=%d bytes=%d", len(payload) // WIRE.route_point.size, len(payload))

  def log_phone_end(self, reason, now):
    self.titles.clear()
    self.stopped_source = None
    if self.phone_started_at is not None:
      duration = round((now - self.phone_started_at) * 1000)
      age = round((now - self.phone_guidance_at) * 1000) if self.phone_guidance_at is not None else -1
      LOG.info("[NAVDY BT] event=%s duration_ms=%d guidance_rx=%d progress_rx=%d route_rx=%d last_guidance_age_ms=%d",
               reason, duration, self.phone_guidance_count, self.phone_progress_count, self.phone_route_count, age)
      if reason == "stop" and self.phone_source is not None:
        self.stopped_source = (now, *self.phone_source, duration)
      self.phone_started_at = None
    self.phone_source = None

  def log_guidance(self, payload, now, *, has_title=False):
    fields = guidance_log_fields(payload)
    if fields:
      fields["has_title"] = int(has_title)
    self.stats.totals.guidance_rx += 1
    source, status = fields.get("naviType"), fields.get("eRgStatus")
    self.stats.totals.guidance_status_zero += status == 0
    # An idle app can start a new session immediately after the phone stops another one.
    # Correlate only the adjacent samples on this socket, without retaining any directions.
    stopped, self.stopped_source = self.stopped_source, None
    self.phone_source = None
    if self.phone_started_at is not None and source is not None and source in RELAY.navigation_apps and status is not None:
      self.phone_source = (source, status)
      if stopped is not None:
        end, old_source, old_status, duration = stopped
        if old_source != source and 0 <= now - end <= RELAY.source_switch_s:
          LOG.info("[NAVDY BT] event=source_switch from_type=%d from_status=%d from_duration_ms=%d to_type=%d to_status=%d gap_ms=%d "
                   + "from_app=%s to_app=%s", old_source, old_status, duration, source, status, round((now - end) * 1000),
                   RELAY.navigation_apps[old_source], RELAY.navigation_apps[source])
    # Changes in distance alone are covered by the periodic sample.
    key = {name: value for name, value in fields.items() if name not in ("m", "next_m")}
    if key == self.last_guidance_key and now - self.last_guidance_log < RELAY.stats_interval_s:
      return
    self.last_guidance_key, self.last_guidance_log = key, now
    if fields:
      app = RELAY.navigation_apps.get(source, "unknown") if source is not None else "unknown"
      LOG.info("[NAVDY BT] navi_type=%(naviType)s status=%(eRgStatus)s highway=%(nShowHighway)s roadcate=%(roadcate)s "
               + "count=%(nTBTListCount)s type=%(type)s distance_m=%(m)s next_type=%(next_type)s next_m=%(next_m)s bytes=%(bytes)s "
               + "has_road=%(has_road)d has_title=%(has_title)d app=%(app)s", {**fields, "bytes": len(payload), "app": app})
    else:
      LOG.info("[NAVDY BT] unavailable bytes=%d", len(payload))

  def record_payload_read(self, command, start, end):
    if command == COMMAND.guidance and end - start >= RELAY.slow_read_s:
      self.stats.slow_reads.append((end, end - start))

  def record_discard(self, command, size):
    self.stats.ignored_rx_bytes += size
    if command == COMMAND.tbt_image:
      self.stats.image_rx_bytes += size
    self.report_traffic(monotonic())

  def report_traffic(self, now, *, final=False):
    stats = self.stats
    elapsed = now - stats.started_at
    if elapsed <= 0 or (not final and elapsed < RELAY.stats_interval_s) or not (stats.relay_rx_bytes or stats.ignored_rx_bytes):
      return
    cpu_now = process_time()
    # Compare read windows with kernel RTP arrivals on the same Pi boot.
    timing = ""
    if stats.slow_reads:
      spans = ",".join(f"{round((now - end) * 1000)}/{round(duration * 1000)}" for end, duration in stats.slow_reads)
      timing = f" bt_end_s={now:.3f} bt_reads_ms={spans}"
    totals = stats.totals
    guidance = ""
    if totals.guidance_rx or totals.progress_oversize:
      guidance = (f" guidance_rx_total={totals.guidance_rx} guidance_status_zero_total={totals.guidance_status_zero}"
                  + f" guidance_tx_total={totals.guidance_tx} guidance_expired_total={totals.guidance_expired}"
                  + f" guidance_udp_errors_total={totals.guidance_udp_errors} progress_oversize_total={totals.progress_oversize}")
    LOG.info("[NAVDY BRIDGE PERF] window_s=%.2f relay_rx_bytes=%d ignored_rx_bytes=%d image_rx_bytes=%d coalesced=%d queue_peak=%d cpu_pct=%.2f"
             + " guidance_saved_bytes=%d%s%s",
             elapsed, stats.relay_rx_bytes, stats.ignored_rx_bytes, stats.image_rx_bytes,
             stats.coalesced, stats.queue_peak, 100 * (cpu_now - stats.cpu_start) / elapsed, stats.guidance_saved_bytes, guidance, timing)
    self.stats = RelayStats(now, cpu_now, totals=totals)

  def queue_frame(self, command, payload, now):
    with self.changed:
      if command == COMMAND.active:
        if payload not in (b"\x00", b"\x01"):
          return
        if self.active != payload:
          self.initial_guidance = None
          self.last_guidance_key = None
        self.active = payload
        if payload == b"\x00":
          self.route = self.initial_guidance = None
          self.pending.clear()
          self.pending_bytes = 0
      elif command == COMMAND.route:
        if self.route != payload:
          self.initial_guidance = None
          self.last_guidance_key = None
        self.route = payload
      elif command == COMMAND.guidance and not self.ever_forwarded:
        self.initial_guidance = (command, payload, now)
      if self.forwarding and not self.reset_forwarding:
        # Guidance and progress are current samples. If forwarding is behind,
        # retain only the latest of each inside the same route/active epoch.
        if command in LIVE.commands:
          for i in range(len(self.pending) - 1, -1, -1):
            previous, data, _ = self.pending[i]
            if previous not in LIVE.commands:
              break
            if previous == command:
              del self.pending[i]
              self.pending_bytes -= len(data)
              self.stats.coalesced += 1
              break
        if len(self.pending) >= RELAY.max_pending_frames or self.pending_bytes + len(payload) > RELAY.max_pending_bytes:
          self.reset_forwarding = True
        else:
          self.pending.append((command, payload, now))
          self.pending_bytes += len(payload)
          self.stats.queue_peak = max(self.stats.queue_peak, len(self.pending))
      self.changed.notify_all()

  def forward(self):
    last_failure_log = None
    while not self.stopped:
      endpoint = self.get_endpoint()
      if endpoint is None:
        with self.changed:
          self.changed.wait_for(lambda: self.stopped, timeout=RELAY.retry_s)
        continue
      try:
        with socket.create_connection(endpoint, timeout=RELAY.io_timeout_s) as conn:
          # A delayed start or route control would also delay matching UDP guidance.
          conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
          LOG.info("Connected to comma %s:%d", *endpoint)
          last_failure_log = None
          self.send_frames(conn, endpoint)
      except OSError as exc:
        now = monotonic()
        if not self.stopped and (last_failure_log is None or now - last_failure_log >= 30):
          LOG.warning("Comma %s:%d unavailable, retrying (%s)", *endpoint, exc)
          last_failure_log = now
      finally:
        with self.changed:
          self.forwarding = False
          self.reset_forwarding = False
          self.tcp_socket = None
          self.pending.clear()
          self.pending_bytes = 0
      with self.changed:
        self.changed.wait_for(lambda: self.stopped, timeout=RELAY.retry_s)

  def send_frames(self, conn, endpoint):
    with self.changed:
      if self.stopped:
        return
      snapshot = ((COMMAND.active, self.active), (COMMAND.route, self.route))
      guidance = self.initial_guidance
      self.initial_guidance = None
      self.ever_forwarded = self.forwarding = True
      self.tcp_socket = conn

    link = _RelayLink(conn)
    try:
      conn.sendall(encode_frame(COMMAND.heartbeat, b""))
      for command, payload in snapshot:
        if payload is not None:
          link.send(command, payload, link.started, self.stats)
      if guidance is not None:
        link.send(*guidance, self.stats)
      self._send_pending(link, endpoint)
    finally:
      link.close()
      with self.changed:
        self._finish_writes()
      # Only the TCP worker waits for EOF. Drain at most one late UDP offer so that
      # closing with unread data cannot reset an otherwise complete guidance stream.
      with suppress(OSError):
        deadline = monotonic() + RELAY.close_timeout_s
        remaining = LIVE.offer.size - len(link.offer)
        while remaining >= 0 and (timeout := deadline - monotonic()) > 0:
          conn.settimeout(timeout)
          chunk = conn.recv(remaining + 1)
          if not chunk:
            break
          remaining -= len(chunk)

  def _send_pending(self, link, endpoint):
    send_heartbeat_at = monotonic() + RELAY.heartbeat_s
    while True:
      with self.changed:
        self.changed.wait_for(lambda: self.stopped or self.reset_forwarding or self.pending,
                              timeout=max(0., send_heartbeat_at - monotonic()))
        if self.stopped:
          return
        if self.reset_forwarding:
          raise OSError("forwarding queue full")
        frame = self.pending.popleft() if self.pending else None
        if frame is not None:
          self.pending_bytes -= len(frame[1])

      if monotonic() >= send_heartbeat_at:
        if self.get_endpoint() != endpoint:
          return
        # A write may succeed after C4 has closed its side. Leave any late UDP offer for _check_offer.
        if select.select([link.tcp], [], [], 0)[0] and not link.tcp.recv(1, socket.MSG_PEEK):
          raise ConnectionError("C4 closed the guidance session")
        link.tcp.sendall(encode_frame(COMMAND.heartbeat, b""))
        send_heartbeat_at = monotonic() + RELAY.heartbeat_s
      if frame is not None:
        link.send(*frame, self.stats)


def run_bluez(endpoint, *, pair_on_first_boot=False):
  try:
    import dbus
    import dbus.service
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib
  except ImportError:
    LOG.exception("BlueZ bridge requires bluez, python3-dbus and python3-gi with /usr/bin/python3")
    return 1

  DBusGMainLoop(set_as_default=True)
  loop = GLib.MainLoop()
  pairing = None

  class Rejected(dbus.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"

  class NavdyProfile(dbus.service.Object):
    def __init__(self, bus, bluez_owner):
      super().__init__(bus, BLUEZ_PROFILE.path)
      self.bluez_owner = bluez_owner
      self.device = None
      self.session = None
      self.released = False

    def stop_session(self):
      if self.session is not None:
        self.session.stop()

    def bluez_released(self):
      self.released = True
      self.stop_session()
      loop.quit()

    @dbus.service.method(BLUEZ_PROFILE.interface, in_signature="", out_signature="", sender_keyword="sender")
    def Release(self, sender):
      if sender == self.bluez_owner:
        self.bluez_released()

    @dbus.service.method(BLUEZ_PROFILE.interface, in_signature="oha{sv}", out_signature="", sender_keyword="sender")
    def NewConnection(self, device, fd, _properties, sender):
      if sender != self.bluez_owner:
        raise Rejected("Only BlueZ can hand over a connection")
      if self.session is not None and not self.session.stopped:
        raise Rejected("A Navdy Bluetooth connection is already active")
      if pairing is not None:
        pairing.authorize_connection(device)
      file_descriptor = fd.take()
      try:
        bt_socket = socket.socket(fileno=file_descriptor)
      except OSError as exc:
        with suppress(OSError):
          os.close(file_descriptor)
        raise Rejected("Could not open the Navdy Bluetooth socket") from exc
      try:
        bt_socket.setblocking(True)
      except OSError as exc:
        bt_socket.close()
        raise Rejected("Could not configure the Navdy Bluetooth socket") from exc
      self.device = device
      self.session = NavdySession(bt_socket, endpoint)
      self.session.worker.start()
      if pairing is not None:
        pairing.remember(device)

    @dbus.service.method(BLUEZ_PROFILE.interface, in_signature="o", out_signature="", sender_keyword="sender")
    def RequestDisconnection(self, device, sender):
      if sender == self.bluez_owner and device == self.device:
        self.stop_session()

  try:
    bus = dbus.SystemBus()
    bus.start_service_by_name(BLUEZ_PROFILE.service)
    owner = bus.get_name_owner(BLUEZ_PROFILE.service)
    profile = NavdyProfile(bus, owner)
    manager = dbus.Interface(bus.get_object(BLUEZ_PROFILE.service, "/org/bluez"), "org.bluez.ProfileManager1")
    manager.RegisterProfile(BLUEZ_PROFILE.path, WIRE.uuid, {
      "Name": "Navdy Display",
      "Role": "server",
      "Channel": dbus.UInt16(0),  # BlueZ allocates a channel and advertises it with the profile UUID.
      "RequireAuthentication": dbus.Boolean(True),
      "RequireAuthorization": dbus.Boolean(True),
    })
  except dbus.DBusException:
    LOG.exception("Could not register the Navdy RFCOMM profile with bluetoothd")
    return 1

  if pair_on_first_boot:
    if TYPE_CHECKING or __package__:
      from .navdy_pairing import start_navdy_pairing
    else:
      from navdy_pairing import start_navdy_pairing
    try:
      pairing = start_navdy_pairing(bus, owner, dbus, GLib)
    except (dbus.DBusException, RuntimeError):
      LOG.exception("Could not prepare Navdy pairing")
      with suppress(dbus.DBusException):
        manager.UnregisterProfile(BLUEZ_PROFILE.path)
      return 1

    def interfaces_removed(path, interfaces):
      if path == pairing.adapter_path and "org.bluez.Adapter1" in interfaces:
        LOG.warning("Navdy Bluetooth adapter was removed: %s", path)
        profile.bluez_released()

    bus.add_signal_receiver(interfaces_removed, signal_name="InterfacesRemoved", dbus_interface="org.freedesktop.DBus.ObjectManager",
                            bus_name=owner)

  def bluez_owner_changed(_name, old_owner, new_owner):
    if old_owner == owner and new_owner != owner:
      profile.bluez_released()

  bus.add_signal_receiver(bluez_owner_changed, signal_name="NameOwnerChanged", arg0=BLUEZ_PROFILE.service,
                          dbus_interface="org.freedesktop.DBus", bus_name="org.freedesktop.DBus")
  for sig in (signal.SIGINT, signal.SIGTERM):
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, loop.quit)

  if callable(endpoint):
    LOG.info("Waiting for a paired phone and a C4 cluster peer")
  else:
    LOG.info("Waiting for a paired phone. Comma target %s:%d", *endpoint)
  try:
    loop.run()
  finally:
    profile.stop_session()
    if pairing is not None:
      pairing.close()
    if not profile.released:
      with suppress(dbus.DBusException):
        manager.UnregisterProfile(BLUEZ_PROFILE.path)
  if profile.released:
    LOG.error("BlueZ stopped or released the Navdy profile")
  return int(profile.released)


def main():
  parser = argparse.ArgumentParser(description="Relay Navdy controls and routes over TCP and live guidance over UDP.")
  target = parser.add_mutually_exclusive_group(required=True)
  target.add_argument("--comma-host", help="comma hostname or IPv4 address")
  target.add_argument("--comma-host-file", help="file containing the IPv4 peer found by the C4 cluster receiver")
  parser.add_argument("--pair-on-first-boot", action="store_true", help="set up the Navdy adapter and a limited first-time pairing window")
  parser.add_argument("--port", default=WIRE.port, type=int, help="comma TCP and UDP port (default: %(default)s)")
  args = parser.parse_args()
  if not 1 <= args.port <= 65535:
    parser.error("--port must be between 1 and 65535")
  logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
  if args.comma_host_file:
    def get_endpoint():
      return endpoint_from_file(args.comma_host_file, args.port)
    return run_bluez(get_endpoint, pair_on_first_boot=args.pair_on_first_boot)
  return run_bluez((args.comma_host, args.port), pair_on_first_boot=args.pair_on_first_boot)


if __name__ == "__main__":
  raise SystemExit(main())

#!/usr/bin/env python3
import argparse
from collections import deque
from contextlib import suppress
import ipaddress
import logging
import os
import signal
import socket
import stat
from threading import Condition, Thread
from time import monotonic

if __package__:
  from .navdy_protocol import (BRIDGE_HEARTBEAT, DEFAULT_PORT, FRAME_HEADER, MAX_FRAME_SIZE, NAVDY_ACTIVE, NAVDY_GUIDANCE,
                              NAVDY_PROGRESS, NAVDY_ROUTE, NAVDY_UUID, ROUTE_POINT, encode_frame, read_frame)
else:
  from navdy_protocol import (BRIDGE_HEARTBEAT, DEFAULT_PORT, FRAME_HEADER, MAX_FRAME_SIZE, NAVDY_ACTIVE, NAVDY_GUIDANCE,
                              NAVDY_PROGRESS, NAVDY_ROUTE, NAVDY_UUID, ROUTE_POINT, encode_frame, read_frame)


LOG = logging.getLogger("navi_tbt_bridge")
BLUEZ = "org.bluez"
PROFILE = "org.bluez.Profile1"
PROFILE_PATH = "/org/openpilot/navdy"
FORWARDED = frozenset((NAVDY_ACTIVE, NAVDY_GUIDANCE, NAVDY_ROUTE, NAVDY_PROGRESS))
LIVE_UPDATES = frozenset((NAVDY_GUIDANCE, NAVDY_PROGRESS))
HEARTBEAT_S = 2.0
RETRY_S = 2.0
IO_TIMEOUT_S = 3.0
LIVE_UPDATE_AGE_S = 1.0
MAX_PENDING_FRAMES = 32
MAX_PENDING_BYTES = 2 * MAX_FRAME_SIZE
SEND_CHUNK_BYTES = 65_536


def send_frame(conn, command, payload):
  if len(payload) <= SEND_CHUNK_BYTES:
    conn.sendall(encode_frame(command, payload))
  else:
    conn.sendall(FRAME_HEADER.pack(command, len(payload)))
    view = memoryview(payload)
    for offset in range(0, len(view), SEND_CHUNK_BYTES):
      conn.sendall(view[offset:offset + SEND_CHUNK_BYTES])


def endpoint_from_file(path, port):
  try:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
      if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return None
      return str(ipaddress.IPv4Address(stream.read(24).decode("ascii").strip())), port
  except (OSError, ValueError):
    return None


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
    self.worker = Thread(target=self.run, name="navdy-rfcomm", daemon=True)

  def stop(self):
    with self.changed:
      self.stopped = True
      conn = self.tcp_socket
      self.changed.notify_all()
    with suppress(OSError):
      self.bt_socket.shutdown(socket.SHUT_RDWR)
    if conn is not None:
      with suppress(OSError):
        conn.shutdown(socket.SHUT_RDWR)

  def run(self):
    LOG.info("Navdy Bluetooth connected")
    forwarder = Thread(target=self.forward, name="navdy-tcp", daemon=True)
    forwarder.start()
    last_guidance_log = None
    try:
      with self.bt_socket.makefile("rb") as stream:
        while (frame := read_frame(stream)) is not None:
          command, payload = frame
          now = monotonic()
          if command == NAVDY_ACTIVE and payload in (b"\x00", b"\x01") and payload != self.active:
            LOG.info("Navdy navigation active=%s", bool(payload[0]))
          elif command == NAVDY_ROUTE:
            LOG.info("Navdy route frame points=%d bytes=%d", len(payload) // ROUTE_POINT.size, len(payload))
          elif command == NAVDY_GUIDANCE and (last_guidance_log is None or now - last_guidance_log >= 10):
            LOG.info("Navdy guidance frame bytes=%d", len(payload))
            last_guidance_log = now
          if command in FORWARDED:
            self.queue_frame(command, payload, now)
    except (OSError, ValueError, EOFError) as exc:
      if not self.stopped:
        LOG.warning("Navdy Bluetooth input ended: %s", exc)
    finally:
      self.stop()
      self.bt_socket.close()
      LOG.info("Navdy Bluetooth disconnected")

  def queue_frame(self, command, payload, now):
    with self.changed:
      if command == NAVDY_ACTIVE:
        if payload not in (b"\x00", b"\x01"):
          return
        self.active = payload
        if payload == b"\x00":
          self.route = self.initial_guidance = None
          self.pending.clear()
          self.pending_bytes = 0
      elif command == NAVDY_ROUTE:
        self.route = payload
      elif command == NAVDY_GUIDANCE and not self.ever_forwarded:
        self.initial_guidance = (command, payload, now)
      if self.forwarding:
        if len(self.pending) >= MAX_PENDING_FRAMES or self.pending_bytes + len(payload) > MAX_PENDING_BYTES:
          self.reset_forwarding = True
        elif not self.reset_forwarding:
          self.pending.append((command, payload, now))
          self.pending_bytes += len(payload)
      self.changed.notify_all()

  def forward(self):
    last_failure_log = None
    while not self.stopped:
      endpoint = self.get_endpoint()
      if endpoint is None:
        with self.changed:
          self.changed.wait_for(lambda: self.stopped, timeout=RETRY_S)
        continue
      try:
        with socket.create_connection(endpoint, timeout=IO_TIMEOUT_S) as conn:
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
        self.changed.wait_for(lambda: self.stopped, timeout=RETRY_S)

  def send_frames(self, conn, endpoint):
    with self.changed:
      if self.stopped:
        return
      snapshot = ((NAVDY_ACTIVE, self.active), (NAVDY_ROUTE, self.route))
      guidance = self.initial_guidance
      self.initial_guidance = None
      self.ever_forwarded = self.forwarding = True
      self.tcp_socket = conn

    conn.sendall(encode_frame(BRIDGE_HEARTBEAT, b""))
    for command, payload in snapshot:
      if payload is not None:
        send_frame(conn, command, payload)
    if guidance is not None and monotonic() - guidance[2] < LIVE_UPDATE_AGE_S:
      send_frame(conn, guidance[0], guidance[1])

    send_heartbeat_at = monotonic() + HEARTBEAT_S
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
        conn.sendall(encode_frame(BRIDGE_HEARTBEAT, b""))
        send_heartbeat_at = monotonic() + HEARTBEAT_S
      if frame is not None:
        command, payload, received_at = frame
        if command not in LIVE_UPDATES or monotonic() - received_at < LIVE_UPDATE_AGE_S:
          send_frame(conn, command, payload)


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
      super().__init__(bus, PROFILE_PATH)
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

    @dbus.service.method(PROFILE, in_signature="", out_signature="", sender_keyword="sender")
    def Release(self, sender):
      if sender == self.bluez_owner:
        self.bluez_released()

    @dbus.service.method(PROFILE, in_signature="oha{sv}", out_signature="", sender_keyword="sender")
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

    @dbus.service.method(PROFILE, in_signature="o", out_signature="", sender_keyword="sender")
    def RequestDisconnection(self, device, sender):
      if sender == self.bluez_owner and device == self.device:
        self.stop_session()

  try:
    bus = dbus.SystemBus()
    owner = bus.get_name_owner(BLUEZ)
    profile = NavdyProfile(bus, owner)
    manager = dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.ProfileManager1")
    manager.RegisterProfile(PROFILE_PATH, NAVDY_UUID, {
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
    if __package__:
      from .navdy_pairing import start_navdy_pairing
    else:
      from navdy_pairing import start_navdy_pairing
    try:
      pairing = start_navdy_pairing(bus, owner, dbus, GLib)
    except (dbus.DBusException, RuntimeError):
      LOG.exception("Could not prepare Navdy pairing")
      with suppress(dbus.DBusException):
        manager.UnregisterProfile(PROFILE_PATH)
      return 1

  def bluez_owner_changed(_name, old_owner, new_owner):
    if old_owner == owner and new_owner != owner:
      profile.bluez_released()

  bus.add_signal_receiver(bluez_owner_changed, signal_name="NameOwnerChanged", arg0=BLUEZ,
                          dbus_interface="org.freedesktop.DBus", bus_name="org.freedesktop.DBus")
  for sig in (signal.SIGINT, signal.SIGTERM):
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, loop.quit)

  if callable(endpoint):
    LOG.info("Waiting for a paired nMirror2 device and a C4 cluster peer")
  else:
    LOG.info("Waiting for a paired nMirror2 device. Comma target %s:%d", *endpoint)
  try:
    loop.run()
  finally:
    profile.stop_session()
    if pairing is not None:
      pairing.close()
    if not profile.released:
      with suppress(dbus.DBusException):
        manager.UnregisterProfile(PROFILE_PATH)
  if profile.released:
    LOG.error("BlueZ stopped or released the Navdy profile")
  return int(profile.released)


def main():
  parser = argparse.ArgumentParser(description="Forward nMirror2 Navdy Bluetooth data to comma over TCP.")
  target = parser.add_mutually_exclusive_group(required=True)
  target.add_argument("--comma-host", help="comma hostname or IPv4 address")
  target.add_argument("--comma-host-file", help="file containing the IPv4 peer found by the C4 cluster receiver")
  parser.add_argument("--pair-on-first-boot", action="store_true", help="set up the Navdy adapter and a limited first-time pairing window")
  parser.add_argument("--port", default=DEFAULT_PORT, type=int, help="comma TCP port (default: %(default)s)")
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

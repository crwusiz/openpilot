#!/usr/bin/env python3
import argparse
import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navdy_protocol


@dataclass(frozen=True, slots=True)
class TcpConfig:
  listen_host: str = "0.0.0.0"
  backlog: int = 4
  frame_timeout_s: float = 10.0


TCP = TcpConfig()


@dataclass(frozen=True, slots=True)
class StatusConfig:
  publish_interval_s: float = 0.5
  guidance_timeout_s: float = 5.0
  route_resend_s: float = 10.0
  max_route_points: int = 65536
  hint_tail_tolerance_m: int = 2
  left_fork: int = 118
  unknown_guidance_age_s: float = -1.0
  unknown_turn_type: int = 0
  unknown_distance_m: int = -1


STATUS = StatusConfig()


@dataclass(frozen=True, slots=True)
class DebugConfig:
  log_path: str = "/data/log/navi_tbt_debug.log"
  interval_s: float = 5.0
  max_bytes: int = 1024 * 1024
  backup_count: int = 2


DEBUG = DebugConfig()

log = logging.getLogger("navi_tbt")


def _next_counter(value: int) -> int:
  return ((value + 1) & 0xffffffff) or 1


def _log_options(params, navigation: bool, previous):
  # initData is a startup snapshot. Record the requested settings separately
  # from modelV2, which reports what the running model actually used.
  try:
    options = (navigation, params.get_bool("NavModelEnabled"), params.get_bool("AutoTurnControl"))
  except (KeyError, OSError, RuntimeError, ValueError):
    return previous
  if options != previous:
    log.info("[TBT OPTIONS] navigation=%d nav_model=%d atc=%d", *options)
  return options


def _route_hint(route: bytes, tail: int) -> int | None:
  # Load numpy and read the local map only on a worker, never in the UDP callback.
  from openpilot.selfdrive.navigation.underpass import underpass_offset
  return underpass_offset(route, tail)


class NaviTbtController(asyncio.DatagramProtocol):
  connected: bool
  active: bool
  route: bytes
  route_source: int | None
  guidance: navdy_protocol.Guidance | None
  guidance_at: float | None
  pending_live: tuple[int, float, float, navdy_protocol.Guidance | None] | None
  arrival_time: int
  guidance_log_at: float
  error_log_at: float

  def __init__(self, publish=None, publish_route=None):
    self.publish = publish
    self.publish_route = publish_route
    self.published_route = None
    self.route_resend_at = 0.
    self.writer = None
    self.udp_ready = False
    self.seen_connection = False
    self.reset_session()

  def reset_session(self):
    self.connected = False
    self.peer_ip = None
    self.live_key = None
    self.hello_at = 0.0
    self.control_count = 0
    self.live_sequence = 0
    self.pending_live = None
    self.session_id = 0
    self.route_epoch = 0
    self.route_hints: dict[int, int | None] = {}
    self.guidance_seq = 0
    self.guidance_mono_time = 0
    self.active = False
    self.route = b""
    self.route_source = None
    self.guidance = None
    self.guidance_at = None
    self.arrival_time = 0
    self.guidance_log_at = float("-inf")
    self.error_log_at = float("-inf")

  def _advance_route_epoch(self):
    # The cluster can keep its last display until its existing timeout. Observers
    # must wait for a new guidance frame even if a whole reset occurred between publications.
    self.route_epoch = _next_counter(self.route_epoch)
    self.route_hints = {}
    self.guidance_mono_time = 0

  def receive(self, command: int, payload: bytes, now: float):
    # Count every TCP control, including repeats that leave routeEpoch unchanged.
    control = command in navdy_protocol.LIVE.controls
    old_epoch = self.route_epoch
    if control:
      self.control_count += 1
    try:
      self._receive(command, payload, now)
    except ValueError:
      if control:
        self.pending_live = None
        if command == navdy_protocol.COMMAND.route:
          self.route = b""
      self._advance_route_epoch()
      self._publish(now)
      raise
    if control:
      if old_epoch != self.route_epoch:
        if self.guidance is not None:
          # Invalidate the previous fix immediately, before applying any queued UDP guidance.
          self._publish(now)
        else:
          self._publish_route(now)
      self._apply_pending(now)

  def _receive(self, command: int, payload: bytes, now: float):
    if command == navdy_protocol.COMMAND.active:
      active = navdy_protocol.decode_active(payload)
      stopped = self.active and not active
      if self.active != active or (not active and self.route):
        self._advance_route_epoch()
      if self.active != active:
        log.info("[NAVDY ACTIVE] active=%d", active)
      self.active = active
      if not active:
        self.guidance = self.guidance_at = None
        if self.route:
          self.route = b""
          log.info("[NAVDY ROUTE] points=0")
        if stopped:
          self._publish(now)
    elif command == navdy_protocol.COMMAND.guidance:
      # A legacy relay sends guidance over TCP. A delayed fallback frame must
      # never overwrite a newer sample after the switch to datagrams.
      if not self.live_sequence:
        self._apply_guidance(navdy_protocol.decode_guidance(payload), now, now)
    elif command == navdy_protocol.COMMAND.route:
      if not payload or payload != self.route:
        route = navdy_protocol.decode_route(payload)
        if route != self.route or (not route and self.guidance_mono_time):
          self._advance_route_epoch()
        if route != self.route:
          self.route = route
          self.route_source = None
          log.info("[NAVDY ROUTE] points=%d", len(route) // navdy_protocol.WIRE.route_point.size)

  def datagram_received(self, data: bytes, addr):
    if self.live_key is None or addr[0] != self.peer_ip:
      return
    packet = navdy_protocol.decode_live(self.live_key, data)
    if packet is None:
      return
    control, sequence, elapsed_ms, command, body = packet
    if command != navdy_protocol.COMMAND.guidance or sequence <= self.live_sequence or control < self.control_count:
      return
    now = time.monotonic()
    # Use relative times from the TCP handshake. The two clocks need no shared epoch.
    sent_at = self.hello_at + elapsed_ms / 1000
    if now - sent_at >= navdy_protocol.LIVE.max_age_s:
      return
    try:
      guidance = navdy_protocol.unpack_live_guidance(body)
    except ValueError:
      return
    if not self.live_sequence:
      log.info("[NAVDY LINK] live=udp control=tcp")
    self.live_sequence = sequence
    # UDP can overtake a TCP route. Keep only the latest sample until its
    # corresponding control has arrived, retaining the original receipt time.
    self.pending_live = (control, min(sent_at, now), now, guidance)
    self._apply_pending(now)

  def _apply_pending(self, now: float):
    if self.pending_live is None:
      return
    control, sent_at, received_at, guidance = self.pending_live
    fresh = now - sent_at < navdy_protocol.LIVE.max_age_s
    if control > self.control_count and fresh:
      return
    self.pending_live = None
    if self.active and control == self.control_count and fresh:
      self._apply_guidance(guidance, received_at, now)

  def _apply_guidance(self, guidance: navdy_protocol.Guidance | None, received_at: float, now: float):
    previous = self.guidance
    if guidance is None:
      self._advance_route_epoch()
      if previous is not None:
        log.info("[TBT] guidance unavailable")
        self.guidance = None
        self._publish(now)
    elif self.active:
      # A route frame has no provider field. Bind it to its first fix, even across guidance timeouts.
      source = guidance.navi_type if guidance.navi_type is not None else -1
      wrong_source = bool(self.route) and self.route_source is not None and self.route_source != source
      if wrong_source:
        self.route = b""
      self.route_source = source if self.route else None
      # A gap can cross the timeout and recover before the next status tick.
      expired = self.guidance_at is not None and received_at - self.guidance_at >= STATUS.guidance_timeout_s
      if wrong_source or (self.guidance_mono_time and previous is not None and (expired or previous.navi_type != guidance.navi_type)):
        self._advance_route_epoch()
      self.guidance_seq = _next_counter(self.guidance_seq)
      self.guidance_mono_time = int(received_at * 1e9)
      if (previous is None or guidance.navi_type != previous.navi_type or guidance.turn_type != previous.turn_type or guidance.distance != previous.distance
          or guidance.next_turn_type != previous.next_turn_type or guidance.next_distance != previous.next_distance
          or guidance.unprotected_left != previous.unprotected_left
          or guidance.guide_hint != previous.guide_hint or guidance.next_guide_hint != previous.next_guide_hint
          or guidance.next_unprotected_left != previous.next_unprotected_left or now - self.guidance_log_at >= DEBUG.interval_s):
        log.info("[TBT] type=%d distance_m=%d next_type=%d next_m=%d destination_m=%d remaining_s=%s navi_type=%s "
                 + "guide_hint=%d next_guide_hint=%d unprotected_left=%s next_unprotected_left=%s",
                 guidance.turn_type, guidance.distance, guidance.next_turn_type, guidance.next_distance,
                 guidance.destination_distance, guidance.remaining_seconds, guidance.navi_type,
                 guidance.guide_hint, guidance.next_guide_hint, guidance.unprotected_left, guidance.next_unprotected_left)
        self.guidance_log_at = now
      self.guidance = guidance
      self.guidance_at = received_at
      # Anchor the ETA to the receipt time, even when the same frame is published repeatedly.
      self.arrival_time = int(time.time() - (now - received_at)) + guidance.remaining_seconds if guidance.remaining_seconds is not None else 0  # noqa: TID251
      self._publish(now)

  def _publish(self, now: float):
    if self.publish is not None:
      self.publish(self.status(now))
    self._publish_route(now)

  def _publish_route(self, now: float):
    # Keep coordinates out of the logged status. A restarted consumer gets the
    # current route on the next resend without waiting for another phone update.
    key = self.session_id, self.route_epoch
    if self.publish_route is None or (key == self.published_route and now < self.route_resend_at):
      return
    count = len(self.route) // navdy_protocol.WIRE.route_point.size
    usable = self.connected and self.active and 2 <= count <= STATUS.max_route_points
    self.publish_route({"sessionId": self.session_id, "routeEpoch": self.route_epoch, "points": self.route if usable else b""})
    self.published_route = key
    self.route_resend_at = now + STATUS.route_resend_s

  def _underpass_flags(self, guide: navdy_protocol.Guidance | None) -> tuple[bool, bool]:
    # Match each phone step independently. Once the phone advances, its old
    # entrance must never displace the new maneuver or change either distance.
    if guide is None or guide.navi_type != navdy_protocol.NAVER.source or not self.guidance_mono_time:
      return False, False

    current = following = False
    if guide.turn_type == STATUS.left_fork and not guide.guide_hint:
      offset = self.route_hints.get(guide.destination_distance - guide.distance)
      if offset is not None:
        current = not (guide.distance < guide.next_distance <= guide.distance + offset)
    if guide.next_turn_type == STATUS.left_fork and not guide.next_guide_hint and guide.next_distance > guide.distance:
      following = self.route_hints.get(guide.destination_distance - guide.next_distance) is not None
    return current, following

  async def _resolve_underpass(self):
    guide = self.guidance
    if (not self.connected or not self.active or not self.guidance_mono_time or guide is None
        or guide.navi_type != navdy_protocol.NAVER.source or self.route_source != guide.navi_type
        or not 2 <= len(self.route) // navdy_protocol.WIRE.route_point.size <= STATUS.max_route_points):
      return
    cache = self.route_hints
    for turn, distance, hint in ((guide.turn_type, guide.distance, guide.guide_hint),
                                 (guide.next_turn_type, guide.next_distance, guide.next_guide_hint)):
      tail = guide.destination_distance - distance
      if turn != STATUS.left_fork or hint or distance < guide.distance or tail <= 0 or tail in cache:
        continue
      try:
        resolved = await asyncio.to_thread(_route_hint, self.route, tail)
      except Exception as exc:
        # A missing or damaged optional map must not interrupt live phone guidance.
        log.warning("[TBT ICON] offline guidance unavailable: %s", type(exc).__name__)
        resolved = None
      if cache is not self.route_hints:
        return  # Reroute, timeout or disconnect while reading the tile.
      for delta in range(-STATUS.hint_tail_tolerance_m, STATUS.hint_tail_tolerance_m + 1):
        cache[tail + delta] = resolved
      if resolved is not None:
        log.info("[TBT ICON] source=osm type=%d underpass_offset_m=%d", turn, resolved)

  async def resolve_periodically(self):
    while True:
      await self._resolve_underpass()
      await asyncio.sleep(STATUS.publish_interval_s)

  def status(self, now: float) -> dict:
    age = STATUS.unknown_guidance_age_s if self.guidance_at is None else max(now - self.guidance_at, 0.0)
    guidance = self.guidance
    if guidance is not None and age >= STATUS.guidance_timeout_s:
      log.info("[TBT] guidance stale age_s=%.1f", age)
      if self.guidance_mono_time:
        self._advance_route_epoch()
      self.guidance = guidance = None
    current_underpass, next_underpass = self._underpass_flags(guidance)
    return {
      "connected": self.connected,
      "active": self.active,
      "guidanceValid": guidance is not None,
      "naviType": guidance.navi_type if guidance is not None and guidance.navi_type is not None else -1,
      "turnType": guidance.turn_type if guidance is not None else STATUS.unknown_turn_type,
      "distance": guidance.distance if guidance is not None else STATUS.unknown_distance_m,
      "nextTurnType": guidance.next_turn_type if guidance is not None else STATUS.unknown_turn_type,
      "unprotectedLeft": guidance is not None and guidance.unprotected_left is True,
      "nextUnprotectedLeft": guidance is not None and guidance.next_unprotected_left is True,
      "naverGuideHint": guidance.guide_hint if guidance is not None else 0,
      "nextNaverGuideHint": guidance.next_guide_hint if guidance is not None else 0,
      "naverUnderpass": current_underpass,
      "nextNaverUnderpass": next_underpass,
      "nextDistance": guidance.next_distance if guidance is not None else STATUS.unknown_distance_m,
      "destinationDistance": guidance.destination_distance if guidance is not None else STATUS.unknown_distance_m,
      "arrivalTime": self.arrival_time if guidance is not None else 0,
      "remainingSeconds": guidance.remaining_seconds if guidance is not None and guidance.remaining_seconds is not None else -1,
      "routePoints": len(self.route) // navdy_protocol.WIRE.route_point.size,
      "guidanceAge": age,
      "sessionId": self.session_id,
      "routeEpoch": self.route_epoch,
      "guidanceSeq": self.guidance_seq,
      "guidanceMonoTime": self.guidance_mono_time,
    }

  async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    if self.writer is not None:
      writer.close()
      return
    self.writer = writer
    peer = writer.get_extra_info("peername")[0]
    try:
      # Only the relay sends this frame. The phone's stream starts after it.
      hello = await asyncio.wait_for(reader.readexactly(navdy_protocol.WIRE.header.size), TCP.frame_timeout_s)
      if hello != navdy_protocol.WIRE.header.pack(navdy_protocol.COMMAND.heartbeat, 0):
        return
      self.hello_at = time.monotonic()
      self.peer_ip = peer
      self.session_id = secrets.randbits(64) or 1
      self.connected = self.seen_connection = True
      log.info("[NAVDY LINK] connected peer=%s", peer)
      if self.udp_ready:
        self.live_key = secrets.token_bytes(16)
        writer.write(navdy_protocol.LIVE.offer.pack(navdy_protocol.LIVE.magic, self.live_key))
        await writer.drain()
      while True:
        async with asyncio.timeout(TCP.frame_timeout_s):
          header = await reader.readexactly(navdy_protocol.WIRE.header.size)
          command, size = navdy_protocol.unpack_header(header)
          payload = await reader.readexactly(size)
        now = time.monotonic()
        if command == navdy_protocol.COMMAND.heartbeat and not payload:
          continue
        try:
          self.receive(command, payload, now)
        except ValueError as e:
          if now - self.error_log_at >= DEBUG.interval_s:
            log.warning("[NAVDY RX] discarded type=0x%04x reason=%s", command, e)
            self.error_log_at = now
    except (OSError, EOFError, TimeoutError, ValueError) as e:
      if self.connected:
        reason = "timeout" if isinstance(e, TimeoutError) else type(e).__name__
        log.info("[NAVDY LINK] disconnected peer=%s reason=%s", peer, reason)
    finally:
      was_connected = self.connected
      self.reset_session()
      self.writer = None
      writer.close()
      if was_connected:
        self._publish(time.monotonic())
      with suppress(OSError):
        await writer.wait_closed()

  async def publish_periodically(self):
    while True:
      if self.seen_connection:
        self._publish(time.monotonic())
      await asyncio.sleep(STATUS.publish_interval_s)


@asynccontextmanager
async def serve_controller(receiver: NaviTbtController, host: str, port: int):
  server = await asyncio.start_server(receiver.handle_client, host, port, backlog=TCP.backlog, start_serving=False)
  async with server:
    listener = server.sockets[0]
    address = listener.getsockname()[:2]
    udp = None
    try:
      udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: receiver, local_addr=address, family=listener.family)
      receiver.udp_ready = True
    except OSError as exc:
      log.warning("[NAVDY LINK] UDP unavailable, keeping TCP guidance: %s", exc)
    try:
      await server.start_serving()
      log.info("[NAVDY LINK] listening host=%s port=%d udp=%d", *address, receiver.udp_ready)
      yield address[1]
    finally:
      receiver.udp_ready = False
      if udp is not None:
        udp.close()
      if receiver.writer is not None:
        receiver.writer.close()


async def run_controller(publish, host: str, port: int, publish_route=None):
  receiver = NaviTbtController(publish, publish_route)
  async with serve_controller(receiver, host, port):
    await asyncio.gather(receiver.publish_periodically(), receiver.resolve_periodically())


def main():
  parser = argparse.ArgumentParser(description="Receive live guidance over UDP and route controls over TCP from the Orange Pi")
  parser.add_argument("--listen", default=TCP.listen_host)
  parser.add_argument("--port", type=int, default=navdy_protocol.WIRE.port, help="Shared TCP and UDP port")
  parser.add_argument("--log-file", default=DEBUG.log_path)
  args = parser.parse_args()
  logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
  log.setLevel(logging.INFO)

  from openpilot.cereal import messaging
  from openpilot.common.logging_extra import queued_file_logging
  from openpilot.common.params import Params

  params = Params()
  pm = messaging.PubMaster(["naviTbt", "naviTbtRoute"])
  options = None

  def publish(status):
    msg = messaging.new_message("naviTbt", valid=True)
    msg.naviTbt = status
    pm.send("naviTbt", msg)

  def publish_route(route):
    nonlocal options
    navigation = params.get_bool("NavigationEnabled")
    if navigation:
      msg = messaging.new_message("naviTbtRoute", valid=bool(route["points"]))
      msg.naviTbtRoute = route
      pm.send("naviTbtRoute", msg)
    options = _log_options(params, navigation, options)

  with queued_file_logging(log, args.log_file, mode="a", max_bytes=DEBUG.max_bytes, backup_count=DEBUG.backup_count), suppress(KeyboardInterrupt):
    asyncio.run(run_controller(publish, args.listen, args.port, publish_route))


if __name__ == "__main__":
  main()

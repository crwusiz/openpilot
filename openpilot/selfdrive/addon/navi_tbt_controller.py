#!/usr/bin/env python3
import argparse
import asyncio
import logging
import secrets
import time
from contextlib import suppress
from types import SimpleNamespace

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navdy_protocol


TCP = SimpleNamespace(
  listen_host="0.0.0.0",
  backlog=4,
  frame_timeout_s=10.0,
)

STATUS = SimpleNamespace(
  publish_interval_s=0.5,
  guidance_timeout_s=5.0,
  unknown_guidance_age_s=-1.0,
  unknown_turn_type=0,
  unknown_distance_m=-1,
)

DEBUG = SimpleNamespace(
  log_path="/data/log/navi_tbt_debug.log",
  interval_s=5.0,
  max_bytes=1024 * 1024,
  backup_count=2,
)

log = logging.getLogger("navi_tbt")


def _next_counter(value: int) -> int:
  return ((value + 1) & 0xffffffff) or 1


class NaviTbtController:
  connected: bool
  active: bool
  route: bytes
  guidance: navdy_protocol.Guidance | None
  guidance_at: float | None
  arrival_time: int
  guidance_log_at: float
  error_log_at: float

  def __init__(self):
    self.writer = None
    self.seen_connection = False
    self.reset_session()

  def reset_session(self):
    self.connected = False
    self.session_id = 0
    self.route_epoch = 0
    self.guidance_seq = 0
    self.guidance_mono_time = 0
    self.active = False
    self.route = b""
    self.guidance = None
    self.guidance_at = None
    self.arrival_time = 0
    self.guidance_log_at = float("-inf")
    self.error_log_at = float("-inf")

  def _advance_route_epoch(self):
    # The cluster can keep its last display until its existing timeout. Observers
    # must wait for a new guidance frame even if a whole reset occurred between publications.
    self.route_epoch = _next_counter(self.route_epoch)
    self.guidance_mono_time = 0

  def receive(self, command: int, payload: bytes, now: float):
    try:
      self._receive(command, payload, now)
    except ValueError:
      self._advance_route_epoch()
      raise

  def _receive(self, command: int, payload: bytes, now: float):
    if command == navdy_protocol.COMMAND.active:
      active = navdy_protocol.decode_active(payload)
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
    elif command == navdy_protocol.COMMAND.guidance:
      guidance = navdy_protocol.decode_guidance(payload)
      if guidance is None:
        self._advance_route_epoch()
        if self.guidance is not None:
          log.info("[TBT] guidance unavailable")
        self.guidance = None
      elif self.active:
        previous = self.guidance
        # A gap can cross the timeout and recover before the next status tick.
        expired = self.guidance_at is not None and now - self.guidance_at >= STATUS.guidance_timeout_s
        if self.guidance_mono_time and previous is not None and (expired or previous.navi_type != guidance.navi_type):
          self._advance_route_epoch()
        self.guidance_seq = _next_counter(self.guidance_seq)
        self.guidance_mono_time = int(now * 1e9)
        if (previous is None or guidance.turn_type != previous.turn_type or guidance.distance != previous.distance
            or guidance.next_turn_type != previous.next_turn_type or guidance.unprotected_left != previous.unprotected_left
            or guidance.guide_hint != previous.guide_hint or guidance.next_guide_hint != previous.next_guide_hint
            or guidance.next_unprotected_left != previous.next_unprotected_left or now - self.guidance_log_at >= DEBUG.interval_s):
          log.info("[TBT] type=%d distance_m=%d next_type=%d next_m=%d destination_m=%d remaining_s=%s navi_type=%s "
                   + "guide_hint=%d next_guide_hint=%d unprotected_left=%s next_unprotected_left=%s",
                   guidance.turn_type, guidance.distance, guidance.next_turn_type, guidance.next_distance,
                   guidance.destination_distance, guidance.remaining_seconds, guidance.navi_type,
                   guidance.guide_hint, guidance.next_guide_hint, guidance.unprotected_left, guidance.next_unprotected_left)
          self.guidance_log_at = now
        self.guidance = guidance
        self.guidance_at = now
        # Anchor the ETA to the receipt time, even when the same frame is published repeatedly.
        self.arrival_time = int(time.time()) + guidance.remaining_seconds if guidance.remaining_seconds is not None else 0  # noqa: TID251
    elif command == navdy_protocol.COMMAND.route:
      if not payload or payload != self.route:
        route = navdy_protocol.decode_route(payload)
        if route != self.route or (not route and self.guidance_mono_time):
          self._advance_route_epoch()
        if route != self.route:
          self.route = route
          log.info("[NAVDY ROUTE] points=%d", len(route) // navdy_protocol.WIRE.route_point.size)

  def status(self, now: float) -> dict:
    age = STATUS.unknown_guidance_age_s if self.guidance_at is None else max(now - self.guidance_at, 0.0)
    guidance = self.guidance
    if guidance is not None and age >= STATUS.guidance_timeout_s:
      log.info("[TBT] guidance stale age_s=%.1f", age)
      if self.guidance_mono_time:
        self._advance_route_epoch()
      self.guidance = guidance = None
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
      self.session_id = secrets.randbits(64) or 1
      self.connected = self.seen_connection = True
      log.info("[NAVDY LINK] connected peer=%s", peer)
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
      self.reset_session()
      self.writer = None
      writer.close()
      with suppress(OSError):
        await writer.wait_closed()


async def run_controller(publish, host: str, port: int):
  receiver = NaviTbtController()
  server = await asyncio.start_server(receiver.handle_client, host, port, backlog=TCP.backlog)
  log.info("[NAVDY LINK] listening host=%s port=%d", host, port)
  async with server:
    while True:
      if receiver.seen_connection:
        publish(receiver.status(time.monotonic()))
      await asyncio.sleep(STATUS.publish_interval_s)


def main():
  parser = argparse.ArgumentParser(description="Receive Navdy diagnostics and route from the Orange Pi")
  parser.add_argument("--listen", default=TCP.listen_host)
  parser.add_argument("--port", type=int, default=navdy_protocol.WIRE.port)
  parser.add_argument("--log-file", default=DEBUG.log_path)
  args = parser.parse_args()
  logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
  log.setLevel(logging.INFO)

  from openpilot.cereal import messaging
  from openpilot.common.logging_extra import queued_file_logging

  pm = messaging.PubMaster(["naviTbt"])

  def publish(status):
    msg = messaging.new_message("naviTbt", valid=True)
    msg.naviTbt = status
    pm.send("naviTbt", msg)

  with queued_file_logging(log, args.log_file, mode="a", max_bytes=DEBUG.max_bytes, backup_count=DEBUG.backup_count), suppress(KeyboardInterrupt):
    asyncio.run(run_controller(publish, args.listen, args.port))


if __name__ == "__main__":
  main()

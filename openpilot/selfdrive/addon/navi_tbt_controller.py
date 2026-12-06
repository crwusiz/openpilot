#!/usr/bin/env python3
import argparse
import asyncio
import logging
import time
from contextlib import suppress

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import (
  BRIDGE_HEARTBEAT, DEFAULT_PORT, FRAME_HEADER, NAVDY_ACTIVE, NAVDY_GUIDANCE, NAVDY_ROUTE, ROUTE_POINT,
  decode_active, decode_guidance, decode_route, unpack_header,
)


LOG_FILE = "/data/log/navi_tbt_debug.log"
FRAME_TIMEOUT = 10.0
GUIDANCE_TIMEOUT = 5.0
LOG_INTERVAL = 5.0
PUBLISH_INTERVAL = 0.5
log = logging.getLogger("navi_tbt")


class NaviTbtController:
  def __init__(self):
    self.writer = None
    self.seen_connection = False
    self.reset_session()

  def reset_session(self):
    self.connected = False
    self.active = False
    self.route = b""
    self.guidance = None
    self.guidance_at = None
    self.guidance_log_at = float("-inf")
    self.error_log_at = float("-inf")

  def receive(self, command: int, payload: bytes, now: float):
    if command == NAVDY_ACTIVE:
      active = decode_active(payload)
      if self.active != active:
        log.info("[NAVDY ACTIVE] active=%d", active)
      self.active = active
      if not active:
        self.guidance = self.guidance_at = None
        if self.route:
          self.route = b""
          log.info("[NAVDY ROUTE] points=0")
    elif command == NAVDY_GUIDANCE:
      guidance = decode_guidance(payload)
      if guidance is None:
        if self.guidance is not None:
          log.info("[NAVDY TBT] guidance unavailable")
        self.guidance = None
      elif self.active:
        if guidance != self.guidance or now - self.guidance_log_at >= LOG_INTERVAL:
          log.info("[NAVDY TBT] type=%d distance_m=%d", guidance.turn_type, guidance.distance)
          self.guidance_log_at = now
        self.guidance = guidance
        self.guidance_at = now
    elif command == NAVDY_ROUTE:
      if payload != self.route:
        route = decode_route(payload)
        if route != self.route:
          self.route = route
          log.info("[NAVDY ROUTE] points=%d", len(route) // ROUTE_POINT.size)

  def status(self, now: float) -> dict:
    age = -1.0 if self.guidance_at is None else max(now - self.guidance_at, 0.0)
    guidance = self.guidance
    if guidance is not None and age >= GUIDANCE_TIMEOUT:
      log.info("[NAVDY TBT] guidance stale age_s=%.1f", age)
      self.guidance = guidance = None
    return {
      "connected": self.connected,
      "active": self.active,
      "guidanceValid": guidance is not None,
      "turnType": guidance.turn_type if guidance is not None else 0,
      "distance": guidance.distance if guidance is not None else -1,
      "routePoints": len(self.route) // ROUTE_POINT.size,
      "guidanceAge": age,
    }

  async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    if self.writer is not None:
      writer.close()
      return
    self.writer = writer
    peer = writer.get_extra_info("peername")[0]
    try:
      # Only the relay sends this frame. The phone's stream starts after it.
      hello = await asyncio.wait_for(reader.readexactly(FRAME_HEADER.size), FRAME_TIMEOUT)
      if hello != FRAME_HEADER.pack(BRIDGE_HEARTBEAT, 0):
        return
      self.connected = self.seen_connection = True
      log.info("[NAVDY LINK] connected peer=%s", peer)
      while True:
        async with asyncio.timeout(FRAME_TIMEOUT):
          command, size = unpack_header(await reader.readexactly(FRAME_HEADER.size))
          payload = await reader.readexactly(size)
        now = time.monotonic()
        if command == BRIDGE_HEARTBEAT and not payload:
          continue
        try:
          self.receive(command, payload, now)
        except ValueError as e:
          if now - self.error_log_at >= LOG_INTERVAL:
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
  server = await asyncio.start_server(receiver.handle_client, host, port, backlog=4)
  log.info("[NAVDY LINK] listening host=%s port=%d", host, port)
  async with server:
    while True:
      if receiver.seen_connection:
        publish(receiver.status(time.monotonic()))
      await asyncio.sleep(PUBLISH_INTERVAL)


def main():
  parser = argparse.ArgumentParser(description="Receive Navdy diagnostics and route from the Orange Pi")
  parser.add_argument("--listen", default="0.0.0.0")
  parser.add_argument("--port", type=int, default=DEFAULT_PORT)
  parser.add_argument("--log-file", default=LOG_FILE)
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

  with queued_file_logging(log, args.log_file, mode="a", max_bytes=1024 * 1024, backup_count=2), suppress(KeyboardInterrupt):
    asyncio.run(run_controller(publish, args.listen, args.port))


if __name__ == "__main__":
  main()

# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2021 Matthieu Houdebine (mathoudebine)
# Adapted from turing-smart-screen-python's lcd_comm_turing_usb.py.
# https://github.com/mathoudebine/turing-smart-screen-python/
# Distributed under the GNU GPL version 3 or later, without any warranty.
"""Command framing required by the TURZX H.264 stream and PNG overlay."""

import struct
import time
from dataclasses import dataclass

from Crypto.Cipher import DES


@dataclass(frozen=True, slots=True)
class PacketConfig:
  header_bytes: int = 500
  wire_bytes: int = 512
  signature: bytes = b"\x1a\x6d"
  trailer: bytes = b"\xa1\x1a"
  cipher_key: bytes = b"slv3tuzx"
  ack: int = 0xC8


PACKET = PacketConfig()


def build_command_packet_header(command):
  packet = bytearray(PACKET.header_bytes)
  packet[0] = command
  packet[2:4] = PACKET.signature
  # The panel protocol requires wall-clock milliseconds since local midnight.
  now = time.time()  # noqa: TID251
  midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
  packet[4:8] = struct.pack("<I", int((now - midnight) * 1000))
  return packet


def encrypt_command_packet(data):
  if len(data) != PACKET.header_bytes:
    raise ValueError(f"TURZX command header must be {PACKET.header_bytes} bytes")
  key = PACKET.cipher_key
  padded = bytes(data) + bytes(-len(data) % DES.block_size)
  encrypted = DES.new(key, DES.MODE_CBC, key).encrypt(padded)
  packet = bytearray(PACKET.wire_bytes)
  packet[:len(encrypted)] = encrypted
  packet[-len(PACKET.trailer):] = PACKET.trailer
  return packet


def response_ok(response):
  return bool(response) and ((len(response) > 1 and response[1] == PACKET.ack) or (len(response) > 8 and response[8] == PACKET.ack))

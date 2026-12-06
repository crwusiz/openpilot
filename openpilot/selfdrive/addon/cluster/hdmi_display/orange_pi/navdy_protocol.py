import json
import struct
from dataclasses import dataclass
from typing import BinaryIO


NAVDY_UUID = "503b9411-7894-43fa-bc9d-ec62fe9c9d32"
DEFAULT_PORT = 3848
MAX_FRAME_SIZE = 10 * 1024 * 1024
FRAME_HEADER = struct.Struct("!HI")
ROUTE_POINT = struct.Struct("!ff")

NAVDY_ACTIVE = 0x0E
NAVDY_GUIDANCE = 0x10
NAVDY_ROUTE = 0x14
NAVDY_PROGRESS = 0x18
BRIDGE_HEARTBEAT = 0xFFFF


def unpack_header(header: bytes) -> tuple[int, int]:
  command, size = FRAME_HEADER.unpack(header)
  if size > MAX_FRAME_SIZE:
    raise ValueError("Navdy frame exceeds 10 MiB")
  return command, size


def _read_bytes(stream: BinaryIO, size: int) -> bytes:
  data = stream.read(size)
  if not data or len(data) == size:
    return data
  buffer = bytearray(data)
  while len(buffer) < size:
    chunk = stream.read(size - len(buffer))
    if not chunk:
      break
    buffer.extend(chunk)
  return bytes(buffer)


def read_frame(stream: BinaryIO) -> tuple[int, bytes] | None:
  header = _read_bytes(stream, FRAME_HEADER.size)
  if not header:
    return None
  if len(header) != FRAME_HEADER.size:
    raise EOFError("incomplete Navdy header")
  command, size = unpack_header(header)
  payload = _read_bytes(stream, size)
  if len(payload) != size:
    raise EOFError("incomplete Navdy payload")
  return command, payload


def encode_frame(command: int, payload: bytes) -> bytes:
  if len(payload) > MAX_FRAME_SIZE:
    raise ValueError("Navdy frame exceeds 10 MiB")
  return FRAME_HEADER.pack(command, len(payload)) + payload


@dataclass(frozen=True)
class Maneuver:
  turn_type: int
  distance: int


def _navdy_int(value) -> int | None:
  if type(value) is int:
    number = value
  elif isinstance(value, float) and value.is_integer():
    number = int(value)
  elif isinstance(value, str) and len(value) <= 12:
    try:
      number = int(value)
    except ValueError:
      return None
  else:
    return None
  return number if -2**31 <= number < 2**31 else None


def decode_guidance(payload: bytes) -> Maneuver | None:
  try:
    data = json.loads(payload.decode("utf-8"))
  except (ValueError, RecursionError) as e:
    raise ValueError("invalid Navdy guidance JSON") from e
  guidance = data.get("rgData") if isinstance(data, dict) else None
  if not isinstance(guidance, dict):
    raise ValueError("missing Navdy rgData")

  status = _navdy_int(guidance.get("eRgStatus"))
  remaining = _navdy_int(guidance.get("nGoPosDist"))
  point = guidance.get("stGuidePoint")
  if status is None or status <= 0 or remaining is None or remaining <= 0 or not isinstance(point, dict):
    return None
  turn_type = _navdy_int(point.get("nTBTTurnType"))
  distance = _navdy_int(point.get("nTBTDist"))
  if turn_type is None or turn_type <= 0 or distance is None or distance < 0:
    return None
  return Maneuver(turn_type, distance)


def decode_active(payload: bytes) -> bool:
  if payload not in (b"\x00", b"\x01"):
    raise ValueError("invalid Navdy active flag")
  return payload == b"\x01"


def decode_route(payload: bytes) -> bytes:
  if payload == b"\0" * 4:
    return b""
  if not payload or len(payload) % ROUTE_POINT.size:
    raise ValueError("invalid Navdy route length")
  if any(not (-90 <= latitude <= 90 and -180 <= longitude <= 180)
         for latitude, longitude in ROUTE_POINT.iter_unpack(payload)):
    raise ValueError("invalid Navdy route coordinate")
  return payload

import json
import struct
from collections.abc import Callable, Collection
from dataclasses import dataclass
from types import SimpleNamespace
from typing import BinaryIO


WIRE = SimpleNamespace(
  uuid="503b9411-7894-43fa-bc9d-ec62fe9c9d32",
  port=3848,
  max_frame_size=10 * 1024 * 1024,
  discard_chunk_size=64 * 1024,
  header=struct.Struct("!HI"),
  route_point=struct.Struct("!ff"),
)

COMMAND = SimpleNamespace(
  tbt_image=0x0B,  # Optional external guidance image (WebP).
  active=0x0E,
  guidance=0x10,
  route=0x14,
  progress=0x18,
  heartbeat=0xFFFF,
)


def unpack_header(header: bytes) -> tuple[int, int]:
  command, size = WIRE.header.unpack(header)
  if size > WIRE.max_frame_size:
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


def read_frame(stream: BinaryIO, *, commands: Collection[int] | None = None,
               on_discard: Callable[[int, int], None] | None = None) -> tuple[int, bytes] | None:
  while True:
    header = _read_bytes(stream, WIRE.header.size)
    if not header:
      return None
    if len(header) != WIRE.header.size:
      raise EOFError("incomplete Navdy header")
    command, size = unpack_header(header)
    if commands is None or command in commands:
      payload = _read_bytes(stream, size)
      if len(payload) != size:
        raise EOFError("incomplete Navdy payload")
      return command, payload

    # Drain unused payloads, including optional guidance images, without
    # allocating a full image on the Pi or losing the next frame boundary.
    remaining = size
    while remaining:
      count = len(stream.read(min(remaining, WIRE.discard_chunk_size)))
      if not count:
        raise EOFError("incomplete Navdy payload")
      remaining -= count
    if on_discard is not None:
      on_discard(command, size)


def encode_header(command: int, size: int) -> bytes:
  if size > WIRE.max_frame_size:
    raise ValueError("Navdy frame exceeds 10 MiB")
  return WIRE.header.pack(command, size)


def encode_frame(command: int, payload: bytes) -> bytes:
  return encode_header(command, len(payload)) + payload


@dataclass(frozen=True)
class Guidance:
  turn_type: int
  distance: int
  next_turn_type: int
  next_distance: int
  destination_distance: int
  remaining_seconds: int | None
  navi_type: int | None
  # None distinguishes missing instructions from an unrecognized or ordinary turn.
  unprotected_left: bool | None = None
  next_unprotected_left: bool | None = None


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


def _maneuver(point) -> tuple[int, int] | None:
  if not isinstance(point, dict):
    return None
  turn_type = _navdy_int(point.get("nTBTTurnType"))
  distance = _navdy_int(point.get("nTBTDist"))
  if turn_type is None or turn_type <= 0 or distance is None or distance < 0:
    return None
  return turn_type, distance


def _unprotected_left(source: int | None, point, turn_type: int) -> bool | None:
  # Guide 8 and ordinary left turns can both arrive as 12. Only accept
  # explicit instructions for this step, never a road or intersection name.
  if source != 1 or turn_type != 12 or not isinstance(point, dict):
    return None
  text = point.get("szTBTMainText")
  if not isinstance(text, str) or not text.strip():
    return None
  return len(text) <= 64 and "".join(text.split()) in (
    "비보호", "비보호좌회전", "좌회전(비보호)", "(비보호)좌회전",
  )


def decode_guidance(payload: bytes) -> Guidance | None:
  try:
    data = json.loads(payload.decode("utf-8"))
  except (ValueError, RecursionError) as e:
    raise ValueError("invalid Navdy guidance JSON") from e
  guidance = data.get("rgData") if isinstance(data, dict) else None
  if not isinstance(guidance, dict):
    raise ValueError("missing Navdy rgData")

  status = _navdy_int(guidance.get("eRgStatus"))
  remaining = _navdy_int(guidance.get("nGoPosDist"))
  point, following = guidance.get("stGuidePoint"), guidance.get("stGuidePointNext")
  current = _maneuver(point)
  if status is None or status <= 0 or remaining is None or remaining <= 0 or current is None:
    return None
  next_turn, next_distance = _maneuver(following) or (0, -1)
  seconds = _navdy_int(guidance.get("nGoPosTime"))
  source = _navdy_int(guidance.get("naviType"))
  return Guidance(*current, next_turn, next_distance, remaining, seconds if seconds is not None and seconds > 0 else None,
                  source, _unprotected_left(source, point, current[0]), _unprotected_left(source, following, next_turn))


def decode_active(payload: bytes) -> bool:
  if payload not in (b"\x00", b"\x01"):
    raise ValueError("invalid Navdy active flag")
  return payload == b"\x01"


def decode_route(payload: bytes) -> bytes:
  if payload == b"\0" * 4:
    return b""
  if not payload or len(payload) % WIRE.route_point.size:
    raise ValueError("invalid Navdy route length")
  if any(not (-90 <= latitude <= 90 and -180 <= longitude <= 180)
         for latitude, longitude in WIRE.route_point.iter_unpack(payload)):
    raise ValueError("invalid Navdy route coordinate")
  return payload

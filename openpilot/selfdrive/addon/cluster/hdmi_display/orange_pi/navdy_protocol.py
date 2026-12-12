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
  guide_hint: int = 0
  next_guide_hint: int = 0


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


# Only full instructions can resolve the different symbols sharing a turn.
_NAVER_INSTRUCTIONS = {
  11: {"분기도로진입": 54, "전방에분기도로진입": 54, "자동차전용도로진입": 75, "전방에자동차전용도로진입": 75},
  117: {"고가도로진입": 71, "고가차도진입": 71, "고가차로진입": 71, "지하차도진입": 73},
  118: {"왼쪽방향": 4, "좌측방향": 4, "고가도로진입": 62, "고가차도진입": 62, "고가차로진입": 62,
        "고가도로옆길": 63, "고가차도옆길": 63, "지하차도진입": 64, "지하차도옆길": 65},
  136: {"유턴": 22, "U턴": 22, "로터리에서유턴": 22, "로터리에서U턴": 22, "회전교차로에서유턴": 92, "회전교차로에서U턴": 92},
  # Of the numbered exits, only the 11 o'clock rotary and roundabout PNGs differ.
  141: {"회전교차로에서왼쪽11시방향": 97, "회전교차로11시방향": 97},
  142: {"직진": 21, "직진방향": 21, "로터리에서직진방향": 21, "회전교차로에서직진방향": 91},
  151: {"졸음쉼터": 86, "졸음쉼터진입": 86},
  249: {"하이패스전용": 122, "하이패스전용톨게이트": 122, "하이패스전용요금소": 122,
        "원톨링": 123, "원톨링톨게이트": 123, "원톨링요금소": 123},
}


def _naver_instruction(source: int | None, point, turn_type: int) -> tuple[bool | None, int]:
  if source != 1 or (turn_type != 12 and turn_type not in _NAVER_INSTRUCTIONS) or not isinstance(point, dict):
    return None, 0
  text = point.get("szTBTMainText")
  if not isinstance(text, str) or not text.strip():
    return None, 0
  # When the instruction is blank, build 504 copies the same name into all three fields.
  if text == point.get("szCrossName") == point.get("szRoadName"):
    return None, 0
  instruction = "".join(text.split()) if len(text) <= 64 else ""
  if turn_type == 12:
    return instruction in ("비보호", "비보호좌회전", "좌회전(비보호)", "(비보호)좌회전"), 0
  choices = _NAVER_INSTRUCTIONS[turn_type]
  if turn_type in (117, 118) and instruction not in choices:
    prefixes = ("오른쪽에", "오른쪽", "우측") if turn_type == 117 else ("왼쪽에", "왼쪽", "좌측")
    for prefix in prefixes:
      if instruction.startswith(prefix):
        instruction = instruction[len(prefix):]
        break
  return None, choices.get(instruction, 0)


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
  unprotected, hint = _naver_instruction(source, point, current[0])
  next_unprotected, next_hint = _naver_instruction(source, following, next_turn)
  return Guidance(*current, next_turn, next_distance, remaining, seconds if seconds is not None and seconds > 0 else None,
                  source, unprotected, next_unprotected, hint, next_hint)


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

import hmac
import json
import struct
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from time import monotonic
from types import MappingProxyType
from typing import BinaryIO


@dataclass(frozen=True, slots=True)
class WireConfig:
  uuid: str = "503b9411-7894-43fa-bc9d-ec62fe9c9d32"
  port: int = 3848
  max_frame_size: int = 10 * 1024 * 1024
  discard_chunk_size: int = 64 * 1024
  header: struct.Struct = field(default_factory=lambda: struct.Struct("!HI"))
  route_point: struct.Struct = field(default_factory=lambda: struct.Struct("!ff"))


WIRE = WireConfig()


@dataclass(frozen=True, slots=True)
class CommandConfig:
  tbt_image: int = 0x0B  # Optional external guidance image (WebP).
  active: int = 0x0E
  guidance: int = 0x10
  route: int = 0x14
  progress: int = 0x18
  heartbeat: int = 0xFFFF


COMMAND = CommandConfig()


# The C4 offers a fresh key on the TCP connection after the relay's hello.
# Only the Pi-to-C4 live packets use this format. The phone framing is unchanged.
@dataclass(frozen=True, slots=True)
class LiveConfig:
  magic: bytes = b"TBT1"
  offer: struct.Struct = field(default_factory=lambda: struct.Struct("!4s16s"))
  header: struct.Struct = field(default_factory=lambda: struct.Struct("!4sIQqH"))  # version, TCP control count, sequence, ms from hello, command
  guidance: struct.Struct = field(default_factory=lambda: struct.Struct("!7i?bbHH"))
  tag_size: int = 16
  max_packet_size: int = 1200
  max_age_s: float = 1.0
  controls: frozenset[int] = frozenset((COMMAND.active, COMMAND.route))
  commands: frozenset[int] = frozenset((COMMAND.guidance, COMMAND.progress))


LIVE = LiveConfig()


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
               on_discard: Callable[[int, int], None] | None = None,
               on_payload_read: Callable[[int, float, float], None] | None = None) -> tuple[int, bytes] | None:
  while True:
    header = _read_bytes(stream, WIRE.header.size)
    if not header:
      return None
    if len(header) != WIRE.header.size:
      raise EOFError("incomplete Navdy header")
    command, size = unpack_header(header)
    if commands is None or command in commands:
      # Exclude time spent idle between frames while waiting for a header.
      started = monotonic() if on_payload_read is not None else 0.
      payload = _read_bytes(stream, size)
      if len(payload) != size:
        raise EOFError("incomplete Navdy payload")
      if on_payload_read is not None:
        on_payload_read(command, started, monotonic())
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
@dataclass(frozen=True, slots=True)
class NaverConfig:
  source: int = 1
  max_instruction_chars: int = 64
  unprotected_left: tuple[str, ...] = ("비보호", "비보호좌회전", "좌회전(비보호)", "(비보호)좌회전")
  direction_prefixes: Mapping[int, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({
    117: ("오른쪽에", "오른쪽", "우측"), 118: ("왼쪽에", "왼쪽", "좌측"),
  }))
  instructions: Mapping[int, Mapping[str, int]] = field(default_factory=lambda: MappingProxyType({
    11: MappingProxyType({"분기도로진입": 54, "전방에분기도로진입": 54, "자동차전용도로진입": 75, "전방에자동차전용도로진입": 75}),
    117: MappingProxyType({"고가도로진입": 71, "고가차도진입": 71, "고가차로진입": 71, "지하차도진입": 73}),
    118: MappingProxyType({"왼쪽방향": 4, "좌측방향": 4, "고가도로진입": 62, "고가차도진입": 62, "고가차로진입": 62,
          "고가도로옆길": 63, "고가차도옆길": 63, "지하차도진입": 64, "지하차도옆길": 65}),
    136: MappingProxyType({"유턴": 22, "U턴": 22, "로터리에서유턴": 22, "로터리에서U턴": 22, "회전교차로에서유턴": 92, "회전교차로에서U턴": 92}),
    # Of the numbered exits, only the 11 o'clock rotary and roundabout PNGs differ.
    141: MappingProxyType({"회전교차로에서왼쪽11시방향": 97, "회전교차로11시방향": 97}),
    142: MappingProxyType({"직진": 21, "직진방향": 21, "로터리에서직진방향": 21, "회전교차로에서직진방향": 91}),
    151: MappingProxyType({"휴게소": 85, "휴게소진입": 85, "졸음쉼터": 86, "졸음쉼터진입": 86}),
    249: MappingProxyType({"하이패스전용": 122, "하이패스전용톨게이트": 122, "하이패스전용요금소": 122,
          "원톨링": 123, "원톨링톨게이트": 123, "원톨링요금소": 123}),
  }))


NAVER = NaverConfig()


def _naver_instruction(source: int | None, point, turn_type: int) -> tuple[bool | None, int]:
  if source != NAVER.source or (turn_type != 12 and turn_type not in NAVER.instructions) or not isinstance(point, dict):
    return None, 0
  text = point.get("szTBTMainText")
  if not isinstance(text, str) or not text.strip():
    return None, 0
  # When the instruction is blank, build 504 copies the same name into all three fields.
  if text == point.get("szCrossName") == point.get("szRoadName"):
    return None, 0
  instruction = "".join(text.split()) if len(text) <= NAVER.max_instruction_chars else ""
  if turn_type == 12:
    return instruction in NAVER.unprotected_left, 0
  choices = NAVER.instructions[turn_type]
  if turn_type == 151:
    # Builds 505 and 506 can send the facility name as the instruction.
    # Only disambiguate an existing stop, never promote an ordinary turn.
    return None, next((guide for suffix, guide in choices.items() if instruction.endswith(suffix)), 0)
  if turn_type in NAVER.direction_prefixes and instruction not in choices:
    for prefix in NAVER.direction_prefixes[turn_type]:
      if instruction.startswith(prefix):
        instruction = instruction[len(prefix):]
        break
  return None, choices.get(instruction, 0)


def _guidance_fields(payload: bytes) -> dict:
  try:
    data = json.loads(payload.decode("utf-8"))
  except (ValueError, RecursionError) as e:
    raise ValueError("invalid Navdy guidance JSON") from e
  guidance = data.get("rgData") if isinstance(data, dict) else None
  if not isinstance(guidance, dict):
    raise ValueError("missing Navdy rgData")
  return guidance


def _guidance_values(guidance: dict) -> Guidance | None:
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


def decode_guidance(payload: bytes) -> Guidance | None:
  return _guidance_values(_guidance_fields(payload))


def _naver_signpost(name: str, guide: Guidance) -> bool:
  # nMirror2 puts getDirections()/getNextRoadName() in the main text, but falls
  # back to a spoken instruction. Never display arbitrary instructions as places.
  if guide.guide_hint or guide.turn_type in (151, 152, 155, 156, 185, 201, 249):
    return False
  place = name.removesuffix(" 방면")
  return (2 <= len(place) <= 8 and all("가" <= c <= "힣" for c in place)
          and not place.startswith(("왼쪽", "오른쪽", "좌측", "우측", "전방", "잠시", "비보호", "안내"))
          and not place.endswith(("방향", "회전", "직진", "유턴", "진입", "옆길", "출구", "도착", "목적지", "도착지", "세요", "니다"))
          and place not in ("교량", "터널", "고가차도", "지하차도", "분기도로", "경유지", "회전교차로", "로터리", "톨게이트", "방면"))


def guidance_title(payload: bytes) -> tuple[Guidance, str] | None:
  """Extract only the current guide point for the local display, before numeric relay encoding."""
  if len(payload) > 64 * 1024:
    return None
  try:
    data = _guidance_fields(payload)
  except ValueError:
    return None
  guide = _guidance_values(data)
  if guide is None or guide.navi_type not in (0, 1) or guide.turn_type == 201:
    return None
  point = data["stGuidePoint"]
  # In Naver frames the two road fields can both describe the approach road.
  # A usable signpost is more informative. Preserve TMAP's junction-first order.
  order = ("szTBTMainText", "szCrossName", "szRoadName") if guide.navi_type == NAVER.source else ("szCrossName", "szRoadName", "szTBTMainText")
  for key in order:
    value = point.get(key)
    if not isinstance(value, str) or len(value) > 128:
      continue
    name = " ".join(value.split())
    if not name or not name.isprintable() or name in ("-", "없음", "null", "현재 안내", "다음 안내", "좌회전", "우회전", "직진", "유턴"):
      continue
    if any(name.removesuffix(" 방면") == data.get(field) for field in ("szGoalName", "szGoPosName")):
      continue
    if key == "szTBTMainText":
      junction = name.isalnum() and not name.isascii() and name.endswith(("JC", "JCT", "IC", "분기점", "나들목", "교차로"))
      if not junction and not (guide.navi_type == NAVER.source and _naver_signpost(name, guide)):
        continue
    return guide, name[:32]
  return None


def guidance_log_fields(payload: bytes) -> dict[str, int | None]:
  """Read only numeric phone fields, before validation or relay coalescing."""
  if len(payload) > 64 * 1024:
    return {}
  try:
    data = _guidance_fields(payload)
  except ValueError:
    return {}
  fields = {key: _navdy_int(data.get(key)) for key in ("naviType", "eRgStatus", "nShowHighway", "roadcate", "nTBTListCount")}
  road = data.get("szPosRoadName")
  fields["has_road"] = int(isinstance(road, str) and bool(road.strip()))
  for key, prefix in (("stGuidePoint", ""), ("stGuidePointNext", "next_")):
    point = data.get(key)
    fields[prefix + "type"] = _navdy_int(point.get("nTBTTurnType")) if isinstance(point, dict) else None
    fields[prefix + "m"] = _navdy_int(point.get("nTBTDist")) if isinstance(point, dict) else None
  return fields


def _pack_guidance(guide: Guidance | None) -> bytes:
  if guide is None:
    return b""  # The phone explicitly reported that no step is available.
  return LIVE.guidance.pack(guide.turn_type, guide.distance, guide.next_turn_type, guide.next_distance,
                            guide.destination_distance, guide.remaining_seconds or -1, guide.navi_type or 0, guide.navi_type is not None,
                            -1 if guide.unprotected_left is None else guide.unprotected_left,
                            -1 if guide.next_unprotected_left is None else guide.next_unprotected_left,
                            guide.guide_hint, guide.next_guide_hint)


def unpack_live_guidance(data: bytes) -> Guidance | None:
  if not data:
    return None
  if len(data) != LIVE.guidance.size:
    raise ValueError("invalid live guidance size")
  turn, dist, following, next_dist, total, seconds, source, has_source, left, next_left, hint, next_hint = LIVE.guidance.unpack(data)
  if (turn <= 0 or dist < 0 or total <= 0 or (seconds != -1 and seconds <= 0)
      or not ((following == 0 and next_dist == -1) or (following > 0 and next_dist >= 0))
      or left not in (-1, 0, 1) or next_left not in (-1, 0, 1)):
    raise ValueError("invalid live guidance fields")
  return Guidance(turn, dist, following, next_dist, total, seconds if seconds > 0 else None, source if has_source else None,
                  None if left == -1 else bool(left), None if next_left == -1 else bool(next_left), hint, next_hint)


def live_body_fits(body: bytes) -> bool:
  return LIVE.header.size + len(body) + LIVE.tag_size <= LIVE.max_packet_size


def encode_live(key: bytes, control: int, sequence: int, elapsed_ms: int, command: int, payload: bytes) -> bytes:
  if command not in LIVE.commands:
    raise ValueError("control frames require TCP")
  # Resolve instruction hints before discarding text and unused phone fields.
  body = _pack_guidance(decode_guidance(payload)) if command == COMMAND.guidance else payload
  if not live_body_fits(body):
    raise ValueError("live packet too large")
  data = LIVE.header.pack(LIVE.magic, control, sequence, elapsed_ms, command) + body
  return data + hmac.digest(key, data, "sha256")[:LIVE.tag_size]


def decode_live(key: bytes, packet: bytes) -> tuple[int, int, int, int, bytes] | None:
  if not LIVE.header.size + LIVE.tag_size <= len(packet) <= LIVE.max_packet_size:
    return None
  data, tag = packet[:-LIVE.tag_size], packet[-LIVE.tag_size:]
  if not hmac.compare_digest(tag, hmac.digest(key, data, "sha256")[:LIVE.tag_size]):
    return None
  magic, control, sequence, elapsed_ms, command = LIVE.header.unpack_from(data)
  if magic != LIVE.magic or command not in LIVE.commands or sequence == 0:
    return None
  return control, sequence, elapsed_ms, command, data[LIVE.header.size:]


def compact_guidance(payload: bytes) -> bytes:
  """Reduce Pi-to-C4 traffic while retaining the existing guidance wire format."""
  if not 1024 <= len(payload) <= 64 * 1024:
    return payload
  try:
    data = _guidance_fields(payload)
    original = _guidance_values(data)
    if original is None:
      return payload
    compact = {key: data[key] for key in ("naviType", "eRgStatus", "nGoPosDist", "nGoPosTime") if key in data}
    for key in ("stGuidePoint", "stGuidePointNext"):
      point = data.get(key)
      if isinstance(point, dict):
        compact[key] = {name: point[name] for name in ("nTBTTurnType", "nTBTDist", "szTBTMainText", "szCrossName", "szRoadName")
                        if name in point}
    small = json.dumps({"rgData": compact}, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    # Preserve every value read by the controller, including future fields
    # and the distinction between road names and explicit turn instructions.
    if len(small) < len(payload) and decode_guidance(small) == original:
      return small
  except (ValueError, RecursionError, OverflowError):
    pass
  return payload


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

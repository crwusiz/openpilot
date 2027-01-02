"""Bounded signaling and scene state; H.264 video itself travels over WebRTC."""
import json
import math
import secrets
import struct
import zlib
from dataclasses import astuple, dataclass, field


# Pi asks on the Wi-Fi broadcast address. The C4 replies only to the sender.
# Each search has its own token so replies from a previous attempt are ignored.
@dataclass(frozen=True, slots=True)
class DiscoveryConfig:
  query: bytes = b"OPCH-D1?"
  reply: bytes = b"OPCH-D1!"
  token_bytes: int = 12


DISCOVERY = DiscoveryConfig()


@dataclass(frozen=True, slots=True)
class GapProbeConfig:
  query: bytes = b"OPCH-P1?"
  reply: bytes = b"OPCH-P1!"
  token_bytes: int = 12
  serial_bytes: int = 4
  min_interval_s: float = 0.09


GAP_PROBE = GapProbeConfig()


@dataclass(frozen=True, slots=True)
class KindConfig:
  hello: int = 1
  offer: int = 2
  answer: int = 3
  state: int = 4
  feedback: int = 5
  error: int = 6
  state_zlib: int = 7
  prepare: int = 8
  state_delta_zlib: int = 9
  state_packed_zlib: int = 10


KIND = KindConfig()


@dataclass(frozen=True, slots=True)
class ControlConfig:
  magic: bytes = b"OPCH"
  header: struct.Struct = field(default_factory=lambda: struct.Struct("!4sBB2xII"))
  version: int = 1
  max_size: int = 64 * 1024
  max_fields: int = 96
  max_key_chars: int = 96
  max_array_items: int = 128
  max_value_depth: int = 7
  max_number: float = 1e30
  kinds: frozenset[int] = frozenset(astuple(KIND))


CONTROL = ControlConfig()


# A Linux feedback tick can contain kernel timestamps, probe counters, a
# completed display stall and a resource snapshot together. Older peers
# accept nested metrics and still use the top-level health and IDR fields.
@dataclass(frozen=True, slots=True)
class FeedbackConfig:
  details: frozenset[str] = frozenset((
    "camera_gap_rtp_count", "camera_gap_rtp_total_ms", "camera_gap_rtp_max_ms", "camera_gap_rtp_to_decode_ms",
    "camera_gap_decode_to_display_ms", "camera_delay_samples", "camera_extra_delay_sum_ms", "camera_extra_delay_max_ms",
    "camera_extra_delay_250ms", "camera_extra_delay_500ms", "camera_yuv_frames", "camera_rgb_frames",
    "yuv_stale_skipped",
    "jitter_output_gap_max_ms", "jitter_marker_frames", "jitter_nack_retries", "jitter_nack_suppressed", "jitter_idr_nacks",
    "jitter_newer_idrs", "jitter_late_discards", "jitter_broken_references", "jitter_drained_frames", "jitter_deadline_releases",
    "jitter_burst_releases", "jitter_history_releases", "jitter_unrequested_releases", "jitter_slice_nacks", "jitter_slice_fills",
    "hud_prepare_jobs", "hud_prepared", "hud_reused", "render_avg_ms", "display_avg_ms", "queue_wait_avg_ms",
    "rgb_convert_avg_ms", "rgb_dispatch_wait_avg_ms", "rgb_worker_avg_ms", "rgb_resume_wait_avg_ms",
    "pi_resource_age_ms", "pi_system_cpu_pct", "pi_cpu_pct", "pi_gpu_pct", "pi_wifi_freq_mhz", "pi_wifi_signal_dbm",
  ))
  essential: frozenset[str] = frozenset((
    "screen_off", "state_stale", "video_stale", "state_age_ms", "video_age_ms", "decode_age_ms", "latest_rtp_age_ms",
    "display_fps", "camera_display_fps", "camera_display_gap_max_ms", "camera_stalls_500ms", "camera_intervals",
    "camera_interval_sum_ms", "camera_gaps_100ms", "camera_gaps_250ms", "camera_view_hidden", "hidden_camera_fps",
    "park_page_visible", "decoded_fps", "decoder_errors", "keyframe_request", "recovery_reason",
  ))


FEEDBACK = FeedbackConfig()


@dataclass(frozen=True, slots=True)
class SceneConfig:
  path_keys: tuple[str, ...] = (
    "path_x", "path_y", "path_z", "model_frame_id", "velocity_x", "acceleration_x", "lane_lines", "lane_line_probs",
    "road_edges", "road_edge_stds", "leads", "radar_lead", "camera_height", "calib_transform",
  )
  park_weather_fields: tuple[str, ...] = ("code", "temperature_c", "max_c", "min_c", "dust_grade")
  state_freshness_s: float = 0.5
  dictionary_encoding: str = "zlib-prev"
  delta_encoding: str = "zlib-prev-d2"
  packed_encoding: str = "zlib-prev-d2b"
  # The packed stream is ordered and lossless. Reset at connection start
  # and every ten seconds at 20 Hz, avoiding a large TCP write every second.
  packed_reset_interval: int = 200
  delta_scale: int = 1000
  delta_limit: int = 1_000_000_000
  dictionary_reset_interval: int = 20


SCENE = SceneConfig()
DICTIONARY_ENCODINGS = (SCENE.dictionary_encoding, SCENE.delta_encoding, SCENE.packed_encoding)


@dataclass(frozen=True, slots=True)
class VideoConfig:
  max_output_width: int = 4096
  max_output_height: int = 2160
  max_decoded_dimension: int = 4096
  max_pixels: int = 4 * 1024 * 1024
  max_fps: int = 60


VIDEO = VideoConfig()


def discovery_query() -> bytes:
  return DISCOVERY.query + secrets.token_bytes(DISCOVERY.token_bytes)


def discovery_reply(query: bytes) -> bytes | None:
  if len(query) != len(DISCOVERY.query) + DISCOVERY.token_bytes or not query.startswith(DISCOVERY.query):
    return None
  return DISCOVERY.reply + query[len(DISCOVERY.query):]


def source_input_deadline(state, field, received_at):
  health = state.get("health", {})
  if field in state:
    age_ms = state[field]
  elif isinstance(health, dict) and field in health:
    age_ms = health[field]
  else:
    # Older snapshots only carry receiver-side freshness information.
    return math.inf
  if type(age_ms) not in (int, float) or not 0 <= age_ms <= SCENE.state_freshness_s * 1000:
    return -math.inf
  return received_at + SCENE.state_freshness_s - age_ms / 1000


def park_state_deadline(state, received_at, timeout=SCENE.state_freshness_s, *, parked=True):
  hud = state.get("hud")
  if not isinstance(hud, dict) or hud.get("parked") is not parked:
    return -math.inf
  return min(received_at + timeout, source_input_deadline(state, "car_state_age_ms", received_at))


def _check_value(value, depth=0):
  if depth > CONTROL.max_value_depth:
    raise ValueError("Cluster state nesting exceeds limit")
  if value is None or isinstance(value, bool):
    return
  if isinstance(value, (int, float)):
    if abs(value) > CONTROL.max_number or not math.isfinite(value):
      raise ValueError("Cluster state has invalid numeric data")
  elif isinstance(value, str):
    if len(value) > CONTROL.max_size:
      raise ValueError("Cluster control string exceeds limit")
  elif isinstance(value, list):
    if len(value) > CONTROL.max_array_items:
      raise ValueError("Cluster state array exceeds limit")
    can_inline = depth < CONTROL.max_value_depth
    max_number = CONTROL.max_number
    for item in value:
      # Model geometry consists mostly of flat numeric arrays. Check common
      # coordinates inline with the same depth, finite and magnitude limits.
      if can_inline and (type(item) is float or type(item) is int) and -max_number <= item <= max_number:
        continue
      _check_value(item, depth + 1)
  elif isinstance(value, dict):
    if len(value) > CONTROL.max_fields:
      raise ValueError("Cluster state object exceeds limit")
    for key, item in value.items():
      if not isinstance(key, str) or len(key) > CONTROL.max_key_chars:
        raise ValueError("Invalid cluster state field")
      _check_value(item, depth + 1)
  else:
    raise ValueError("Unsupported cluster control value")


def _decode_object(data):
  if not 0 < len(data) <= CONTROL.max_size:
    raise ValueError("Invalid cluster control size")
  try:
    payload = json.loads(data)
    if not isinstance(payload, dict):
      raise ValueError("Cluster control must be an object")
    return payload
  except (UnicodeError, RecursionError, OverflowError) as e:
    raise ValueError("Invalid cluster control JSON") from e


def decode_payload(data, *, kind=None):
  payload = _decode_object(data)
  _check_value(payload)
  if kind == KIND.feedback:
    details = payload.pop("diagnostics", None)
    if isinstance(details, dict):
      for key, value in details.items():
        if key in FEEDBACK.details and (value is None or type(value) in (int, float)):
          payload.setdefault(key, value)
  return payload


def pack_control(kind, payload, sequence=0):
  if kind not in CONTROL.kinds:
    raise ValueError("Unknown cluster control kind")
  if kind in (KIND.state_zlib, KIND.state_delta_zlib, KIND.state_packed_zlib):
    raise ValueError("Compressed cluster state must use pack_scene")
  if not isinstance(payload, dict):
    raise ValueError("Cluster control must be an object")
  if kind == KIND.feedback and len(payload) > CONTROL.max_fields and "diagnostics" not in payload:
    details = {key: value for key, value in payload.items() if key in FEEDBACK.details}
    if details:
      payload = {key: value for key, value in payload.items() if key not in details}
      payload["diagnostics"] = details
  _check_value(payload)
  return _pack_validated_control(kind, payload, sequence)


def _encode_validated_payload(payload):
  # Callers must validate the whole payload before entering this private
  # encoder. Keep the JSON and encoded-byte limits here for both send paths.
  data = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
  if not 0 < len(data) <= CONTROL.max_size:
    raise ValueError("Cluster control exceeds byte limit")
  return data


def _pack_encoded_control(kind, data, sequence):
  return CONTROL.header.pack(CONTROL.magic, CONTROL.version, kind, sequence & 0xFFFFFFFF, len(data)) + data


def _pack_validated_control(kind, payload, sequence):
  return _pack_encoded_control(kind, _encode_validated_payload(payload), sequence)


class SceneDictionary:
  """One ordered TCP direction per connection. Never reuse across sessions."""

  def __init__(self):
    self.previous = b""

  def remember(self, data):
    self.previous = bytes(data[-32768:])  # One DEFLATE window, including plain fallback snapshots.

  def compress(self, data, sequence, *, reset_interval=SCENE.dictionary_reset_interval):
    # Each packet remains an independently checksummed zlib stream. Refresh
    # periodically with no dictionary, including at connection/sequence reset.
    previous = self.previous if sequence % reset_interval else b""
    encoder = zlib.compressobj(level=5, zdict=previous)
    compressed = encoder.compress(data) + encoder.flush()
    self.remember(data)
    return compressed


def _path_deltas(values, bias=0):
  # The C4 has already rounded model samples to thousandths. Difference
  # adjacent steps along each axis, independently of any previous frame.
  result = []
  last = step = 0
  for value in values:
    current = round(value * SCENE.delta_scale)
    if abs(current) > SCENE.delta_limit or current / SCENE.delta_scale != value:
      raise ValueError("Path requires full precision")
    result.append(current - last - step + bias)
    last, step = current, current - last
  return result


def _path_samples(values, bias=0):
  result = []
  current = step = 0
  for delta in values:
    if type(delta) is not int:
      raise ValueError("Invalid path difference")
    step += delta - bias
    current += step
    if abs(current) > SCENE.delta_limit:
      raise ValueError("Invalid reconstructed path coordinate")
    result.append(current / SCENE.delta_scale)
  return result


def _map_path(state, transform):
  path = state["path"].copy()
  for key in ("path_x", "path_y", "path_z", "velocity_x", "acceleration_x"):
    if key in path:
      path[key] = transform(path[key])
  for key in ("lane_lines", "road_edges"):
    if key in path:
      path[key] = [[transform(axis) for axis in line] for line in path[key]]
  return {**state, "path": path}


def _pack_path(state):
  # Keep the JSON structure and all non-geometry fields. A zero byte cannot
  # occur in the encoded JSON. Store each axis as count, low bytes, high bytes.
  # Bias small signed differences so -128..127 share an all-zero high plane.
  body = bytearray()

  def axis(values):
    steps = _path_deltas(values, bias=128)
    try:
      words = struct.pack(f"<{len(steps)}h", *steps)
    except struct.error:
      # Highway velocities can start above 32.6 m/s. Widen just that axis
      # without losing precision or discarding the other packed coordinates.
      body.append(0x80 | len(steps))
      body.extend(struct.pack(f"<{len(steps)}i", *steps))
    else:
      body.append(len(steps))
      body.extend(words[::2])
      body.extend(words[1::2])
    return []

  metadata = _encode_validated_payload(_map_path(state, axis))
  return metadata + b"\0" + body


def _unpack_path(data):
  metadata, separator, body = data.partition(b"\0")
  if not separator:
    raise ValueError("Missing packed path")
  # Bound lane and edge counts before reading any axes from the binary tail.
  state = validate_scene(_decode_object(metadata))
  offset = 0

  def axis(empty):
    nonlocal offset
    if empty or offset >= len(body):
      raise ValueError("Invalid packed axis")
    wide, size = body[offset] & 0x80, body[offset] & 0x7F
    offset += 1
    end = offset + (4 if wide else 2) * size
    if size > 64 or end > len(body):
      raise ValueError("Invalid packed axis length")
    if wide:
      steps = struct.unpack_from(f"<{size}i", body, offset)
    else:
      words = bytearray(2 * size)
      words[::2], words[1::2] = body[offset:offset + size], body[offset + size:end]
      steps = struct.unpack(f"<{size}h", words)
    offset = end
    return _path_samples(steps, bias=128)

  restored = _map_path(state, axis)
  if offset != len(body):
    raise ValueError("Trailing packed path data")
  return validate_scene(restored)


def pack_scene(state, sequence=0, *, compression=None, dictionary=None):
  # validate_scene includes the same recursive numeric/nesting checks as
  # pack_control, plus geometry limits. Avoid walking every coordinate twice
  # on the C4's 20 Hz path while retaining the full checks before encoding.
  supported = (None, "zlib") if dictionary is None else DICTIONARY_ENCODINGS
  if compression not in supported:
    raise ValueError("Unsupported cluster state compression")
  validate_scene(state)
  if dictionary is not None and compression in (SCENE.delta_encoding, SCENE.packed_encoding) and state["path"].get("path_x"):
    binary = compression == SCENE.packed_encoding
    try:
      packed = _pack_path(state) if binary else _encode_validated_payload(_map_path(state, _path_deltas))
    except (ValueError, struct.error):
      pass  # Preserve extra precision and uncommon ranges in the original format.
    else:
      # Leave enough room for all 23 x 64 samples to expand back to decimal
      # JSON within the original control limit. Only advance the dictionary once.
      if len(packed) <= CONTROL.max_size // 2:
        if binary:
          compressed = dictionary.compress(packed, sequence, reset_interval=SCENE.packed_reset_interval)
          return _pack_encoded_control(KIND.state_packed_zlib, compressed, sequence)
        return _pack_encoded_control(KIND.state_delta_zlib, dictionary.compress(packed, sequence), sequence)
  data = _encode_validated_payload(state)
  if compression is not None:
    compressed = dictionary.compress(data, sequence) if dictionary is not None else zlib.compress(data, level=1)
    if len(compressed) < len(data):
      return _pack_encoded_control(KIND.state_zlib, compressed, sequence)
  return _pack_encoded_control(KIND.state, data, sequence)


def decode_state_payload(kind, data, *, dictionary=None, allow_deltas=False, allow_packed=False):
  """Decode one bounded state without increasing the JSON limit."""
  if kind == KIND.state_delta_zlib and (not allow_deltas or dictionary is None):
    raise ValueError("Differential state was not negotiated")
  if kind == KIND.state_packed_zlib and (not allow_packed or dictionary is None):
    raise ValueError("Packed state was not negotiated")
  if kind in (KIND.state_zlib, KIND.state_delta_zlib, KIND.state_packed_zlib):
    data = _decompress_state(data, dictionary)
  elif kind != KIND.state:
    raise ValueError("Expected cluster scene state")
  if kind in (KIND.state_delta_zlib, KIND.state_packed_zlib):
    if len(data) > CONTROL.max_size // 2:
      raise ValueError("Oversized differential scene")
    state = _unpack_path(data) if kind == KIND.state_packed_zlib else _map_path(validate_scene(_decode_object(data)), _path_samples)
  else:
    state = decode_payload(data)
  if dictionary is not None:
    dictionary.remember(data)
  return state


def _decompress_state(data, dictionary):
  if not 0 < len(data) <= CONTROL.max_size:
    raise ValueError("Invalid compressed cluster state size")
  try:
    decoder = zlib.decompressobj(zdict=dictionary.previous) if dictionary is not None else zlib.decompressobj()
    payload = decoder.decompress(data, CONTROL.max_size + 1)
  except zlib.error as error:
    raise ValueError("Invalid compressed cluster state") from error
  # No flush(): even malicious input may produce at most one byte beyond the
  # uncompressed budget. Reject unfinished, concatenated or trailing streams.
  if (len(payload) > CONTROL.max_size or not decoder.eof or decoder.unconsumed_tail or decoder.unused_data):
    raise ValueError("Invalid or oversized compressed cluster state")
  return payload


def unpack_control_header(data):
  magic, version, kind, sequence, size = CONTROL.header.unpack(data)
  if magic != CONTROL.magic or version != CONTROL.version or kind not in CONTROL.kinds:
    raise ValueError("Unsupported H.264 cluster protocol")
  if not 0 < size <= CONTROL.max_size:
    raise ValueError("Invalid cluster control size")
  return kind, sequence, size


def validate_scene(state):
  """Validate geometry before a remote state can allocate drawing buffers."""
  if (not isinstance(state, dict) or not isinstance(state.get("model_valid"), bool) or
      not isinstance(state.get("hud"), dict) or not isinstance(state.get("path"), dict)):
    raise ValueError("Invalid cluster scene")
  size = state.get("source_size")
  if size is not None and (not isinstance(size, list) or len(size) != 2 or
                           any(type(v) is not int or not 2 <= v <= 8192 for v in size)):
    raise ValueError("Invalid camera source dimensions")
  hud, path = state["hud"], state["path"]
  if "tbt_current_road" in state:
    road = state["tbt_current_road"]
    if not isinstance(road, str) or not 0 < len(road) <= 32 or not road.isprintable() or road != road.strip():
      raise ValueError("Invalid cluster road name")
  height = path.get("camera_height")
  if height is not None and (type(height) not in (int, float) or not 0.1 <= height <= 10.0):
    raise ValueError("Invalid cluster camera height")
  frame_id = path.get("model_frame_id")
  if frame_id is not None and (type(frame_id) is not int or not 0 <= frame_id <= 0xFFFFFFFF):
    raise ValueError("Invalid cluster model frame ID")
  for key in ("is_metric", "rotate_180"):
    if key in state and type(state[key]) is not bool:
      raise ValueError("Invalid cluster display option")
  for key, value in hud.items():
    if key == "tpms":
      if not isinstance(value, list) or len(value) != 4 or any(type(v) not in (float, int) for v in value):
        raise ValueError("Invalid tire data")
    elif key == "parked" and type(value) is not bool:
      raise ValueError("Invalid Park state")
    elif key == "park_utc_offset_s" and (type(value) is not int or not -86400 < value < 86400):
      raise ValueError("Invalid Park UTC offset")
    elif key in ("trip_distance_km", "trip_duration_s") and (type(value) not in (float, int) or not 0 <= value):
      raise ValueError("Invalid trip data")
    elif key == "park_weather_code" and value is not None and (type(value) is not int or not 0 <= value <= 99):
      raise ValueError("Invalid Park weather code")
    elif key == "park_weather_dust_grade" and value is not None and (type(value) is not int or not 0 <= value <= 3):
      raise ValueError("Invalid Park dust grade")
    elif key in ("park_weather_temperature_c", "park_weather_max_c", "park_weather_min_c") and value is not None and (
        type(value) not in (float, int) or not -100 <= value <= 100):
      raise ValueError("Invalid Park temperature")
    elif value is not None and type(value) not in (float, int, bool):
      raise ValueError("Invalid cluster HUD value")
  for key in ("path_x", "path_y", "path_z", "velocity_x", "acceleration_x", "lane_line_probs", "road_edge_stds"):
    values = path.get(key, [])
    if not isinstance(values, list) or len(values) > 64 or any(type(v) not in (float, int) for v in values):
      raise ValueError("Invalid cluster path coordinates")
  for key, limit in (("lane_lines", 4), ("road_edges", 2)):
    lines = path.get(key, [])
    if not isinstance(lines, list) or len(lines) > limit:
      raise ValueError("Invalid cluster line count")
    for line in lines:
      if not isinstance(line, list) or len(line) != 3:
        raise ValueError("Invalid cluster line")
      for coordinates in line:
        if not isinstance(coordinates, list) or len(coordinates) > 64 or any(type(v) not in (float, int) for v in coordinates):
          raise ValueError("Invalid cluster line coordinates")
      if len({len(axis) for axis in line}) != 1:
        raise ValueError("Cluster line axes differ in length")
  matrix = path.get("calib_transform")
  if matrix is not None and (not isinstance(matrix, list) or len(matrix) != 3 or any(
      not isinstance(row, list) or len(row) != 3 or any(type(v) not in (float, int) for v in row) for row in matrix)):
    raise ValueError("Invalid cluster calibration")
  leads = path.get("leads", [])
  if not isinstance(leads, list) or len(leads) > 2:
    raise ValueError("Invalid cluster leads")
  if "radar_lead" in path:
    leads = [*leads, path["radar_lead"]]
  for lead in leads:
    if not isinstance(lead, dict) or any(type(value) not in (bool, int, float) for value in lead.values()):
      raise ValueError("Invalid cluster lead data")
  if len({len(path.get(axis, [])) for axis in ("path_x", "path_y", "path_z")}) != 1:
    raise ValueError("Cluster path axes differ in length")
  if path.get("velocity_x") and len(path["velocity_x"]) != len(path.get("path_x", [])):
    raise ValueError("Cluster path velocities differ in length")
  _check_value(state)
  return state

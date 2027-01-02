import json
import math
import zlib

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import h264_protocol as wire


def scene():
  return {"model_valid": True, "hud": {"v_ego": 12.0, "tpms": [34, 34, 35, 35]},
          "path": {"path_x": [1, 2], "path_y": [0, 0], "path_z": [0, 0],
                   "calib_transform": [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}, "source_size": [1344, 760]}


def realistic_scene():
  state = scene()
  xs = [round(index * index / 10, 3) for index in range(33)]
  ys = [round(0.0008 * x * x, 3) for x in xs]
  zs = [round(-0.001 * x, 3) for x in xs]
  def line(offset):
    return [xs, [round(y + offset, 3) for y in ys], zs]
  state["hud"].update(enabled=True, lat_active=True, steering_angle=12.345, cruise_speed=100.0,
                      distance_level=3, wifi_strength=4, gps_satellites=12)
  state["path"].update(path_x=xs, path_y=ys, path_z=zs, model_frame_id=0xFFFFFFFF, acceleration_x=[round(1 - x / 20, 3) for x in xs],
                       velocity_x=[max(0.0, round(10 - x / 2, 3)) for x in xs],
                       lane_lines=[line(-3.6), line(-1.8), line(1.8), line(3.6)],
                       lane_line_probs=[0.51, 0.99, 0.98, 0.49], road_edges=[line(-4.2), line(4.2)],
                       road_edge_stds=[0.1, 0.2], camera_height=1.22,
                       leads=[{"present": True, "d_rel": 22.123, "v_rel": -1.456, "y_rel": 0.234}])
  state.update(is_metric=True, rotate_180=False, state_seq=123, video_frame_id=456,
                car_state_age_ms=3.21, model_age_ms=24.567)
  return state


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, 1.01e30, -1.01e30])
def test_inline_coordinate_checks_keep_numeric_and_nesting_limits(bad):
  state = realistic_scene()
  state["path"]["path_x"][-1] = bad
  with pytest.raises(ValueError, match="numeric data"):
    wire.pack_scene(state, compression=wire.SCENE.dictionary_encoding, dictionary=wire.SceneDictionary())


def test_float_arrays_at_the_depth_and_magnitude_limits():
  wire._check_value([0.0, -1e30, 1e30], depth=6)
  with pytest.raises(ValueError, match="nesting"):
    wire._check_value([0.0], depth=7)


def test_scene_wire_is_bounded_json_with_explicit_codec_magic():
  state = scene()
  packet = wire.pack_control(wire.KIND.state, state, 2**32 + 3)
  assert wire.unpack_control_header(packet[:16]) == (wire.KIND.state, 3, len(packet) - 16)
  assert packet[:4] == b"OPCH"
  assert wire.validate_scene(wire.decode_payload(packet[16:])) == state


def test_scene_preparation_uses_a_separate_bounded_control_kind():
  packet = wire.pack_control(wire.KIND.prepare, {"phase": "scene"})
  assert len(packet) < 64
  assert wire.unpack_control_header(packet[:16]) == (wire.KIND.prepare, 0, len(packet) - 16)
  assert wire.decode_payload(packet[16:]) == {"phase": "scene"}
  with pytest.raises(ValueError, match="scene state"):
    wire.decode_state_payload(wire.KIND.prepare, packet[16:])


def test_scene_packing_preserves_wire_bytes_and_checks_numeric_tree_once(monkeypatch):
  state = scene()
  expected = wire.pack_control(wire.KIND.state, state, 2**32 + 3)
  check_value = wire._check_value
  roots = []

  def checked(value, depth=0):
    if depth == 0:
      roots.append(value)
    return check_value(value, depth)

  monkeypatch.setattr(wire, "_check_value", checked)
  assert wire.pack_scene(state, 2**32 + 3) == expected
  assert roots == [state]


def test_negotiated_compression_is_lossless_and_smaller_for_real_lane_geometry():
  state = realistic_scene()
  legacy = wire.pack_scene(state, 2**32 + 7)
  assert legacy == wire.pack_control(wire.KIND.state, state, 2**32 + 7)
  compressed = wire.pack_scene(state, 2**32 + 7, compression="zlib")
  kind, sequence, size = wire.unpack_control_header(compressed[:wire.CONTROL.header.size])
  assert (kind, sequence, size) == (wire.KIND.state_zlib, 7, len(compressed) - wire.CONTROL.header.size)
  assert len(compressed) < len(legacy) / 2
  restored = wire.decode_state_payload(kind, compressed[wire.CONTROL.header.size:])
  assert restored == state
  assert wire.validate_scene(restored) == state
  assert wire.decode_state_payload(wire.KIND.state, legacy[wire.CONTROL.header.size:]) == restored


def test_previous_scene_dictionary_roundtrips_with_plain_reset_and_no_shared_connection_state():
  tx, rx = wire.SceneDictionary(), wire.SceneDictionary()
  header_size = wire.CONTROL.header.size
  for index in range(42):
    state = realistic_scene()
    state["hud"]["v_ego"] = 10 + index / 10
    if index == 20:
      state = {"model_valid": False, "hud": {}, "path": {}}
    packet = wire.pack_scene(state, index, compression=wire.SCENE.dictionary_encoding, dictionary=tx)
    kind, _, _ = wire.unpack_control_header(packet[:header_size])
    raw = bytearray(packet[header_size:])
    if index == 20:
      assert kind == wire.KIND.state
    elif index % 20 == 0:
      assert wire.decode_state_payload(kind, raw) == state
    elif index == 1:
      assert len(packet) < len(wire.pack_scene(state, index, compression="zlib")) / 2
      for other in (None, wire.SceneDictionary()):
        with pytest.raises(ValueError):
          wire.decode_state_payload(kind, raw, dictionary=other)
      with pytest.raises(ValueError):
        wire.decode_state_payload(kind, raw[:-1], dictionary=rx)
    restored = wire.decode_state_payload(kind, raw, dictionary=rx)
    assert restored == state
    assert tx.previous == rx.previous and isinstance(rx.previous, bytes)


def test_differential_scene_preserves_paths_and_dictionary_across_resets_and_fallbacks():
  tx, rx = wire.SceneDictionary(), wire.SceneDictionary()
  legacy = wire.SceneDictionary()
  size = previous_size = 0
  for i in range(43):
    original = realistic_scene()
    original["path"]["path_y"] = [round(y - i * 0.001, 3) for y in original["path"]["path_y"]]
    if i == 3:
      original["path"]["road_edges"][1][0][2] = 0.000123
    elif i == 17:
      original["path"]["velocity_x"][5] = 1e8
    elif i == 21:
      original["path"] = {}
    before = json.dumps(original)
    packet = wire.pack_scene(original, i, compression=wire.SCENE.delta_encoding, dictionary=tx)
    assert json.dumps(original) == before
    kind, sequence, length = wire.unpack_control_header(packet[:wire.CONTROL.header.size])
    assert (kind == wire.KIND.state_delta_zlib) == (i not in (3, 17, 21))
    assert i == sequence and length == len(packet) - wire.CONTROL.header.size
    data = packet[wire.CONTROL.header.size:]
    restored = wire.decode_state_payload(kind, data, dictionary=rx, allow_deltas=True)
    assert wire.validate_scene(restored) == original
    assert tx.previous == rx.previous
    size += len(packet)
    previous_size += len(wire.pack_scene(original, i, compression=wire.SCENE.dictionary_encoding, dictionary=legacy))
  assert size < previous_size


def test_packed_scene_preserves_every_axis_across_legacy_fallback_resets_and_sequence_wrap():
  tx, rx, legacy = wire.SceneDictionary(), wire.SceneDictionary(), wire.SceneDictionary()
  size = previous_size = 0
  for i in [*range(202), 0xFFFFFFFF, 0]:
    original = realistic_scene()
    original.update(state_seq=i, tbt_current_road="유성대로")
    original["path"]["path_y"] = [round(y - (i % 31) * .001, 3) for y in original["path"]["path_y"]]
    if i == 1:
      original["path"]["velocity_x"] = [round(36 - j * .01, 3) for j in range(33)]
    if i == 2:
      original["path"]["road_edges"][1][0][2] = .000123
    if i == 3:
      original["path"]["velocity_x"][0] = 1e8
    if i == 4:
      original["path"] = {}
    if i == 5:
      original["path"].update(velocity_x=[], lane_lines=[[[], [], []]], road_edges=[])
    if i == 6:
      original["path"] = {k: [round((j - 32) * .128, 3) for j in range(64)] for k in ("path_x", "path_y", "path_z")}
    before = json.dumps(original)
    packet = wire.pack_scene(original, i, compression=wire.SCENE.packed_encoding, dictionary=tx)
    assert json.dumps(original) == before
    kind, sequence, length = wire.unpack_control_header(packet[:wire.CONTROL.header.size])
    assert (kind == wire.KIND.state_packed_zlib) == (i not in (2, 3, 4))
    assert i == sequence and length == len(packet) - wire.CONTROL.header.size
    if i in (200, 0):
      rx = wire.SceneDictionary()
    restored = wire.decode_state_payload(kind, packet[wire.CONTROL.header.size:], dictionary=rx, allow_packed=True)
    assert wire.validate_scene(restored) == original
    assert tx.previous == rx.previous
    size += len(packet)
    previous_size += len(wire.pack_scene(original, i, compression=wire.SCENE.delta_encoding, dictionary=legacy))
  assert size < previous_size


def test_packed_scene_requires_negotiation_and_rejects_invalid_axes_before_remembering():
  tx, rx = wire.SceneDictionary(), wire.SceneDictionary()
  kind = wire.KIND.state_packed_zlib
  with pytest.raises(ValueError):
    wire.pack_control(kind, scene())
  with pytest.raises(ValueError):
    wire.pack_scene(scene(), compression=wire.SCENE.packed_encoding)
  packet = wire.pack_scene(scene(), compression=wire.SCENE.packed_encoding, dictionary=tx)
  data = packet[wire.CONTROL.header.size:]
  with pytest.raises(ValueError, match="not negotiated"):
    wire.decode_state_payload(kind, data, dictionary=rx, allow_deltas=True)
  with pytest.raises(ValueError, match="not negotiated"):
    wire.decode_state_payload(kind, data, allow_packed=True)
  assert wire.decode_state_payload(kind, data, dictionary=rx, allow_packed=True) == scene()
  original = rx.previous
  header, body = original.split(b"\0", 1)
  for damaged in (header, header + b"\0", original[:-1], original + b"\0", b" " * 32769,
                  header + b"\0\x41" + body[1:], header + b"\0\xc1" + body[1:],
                  header + b"\0\x82" + body[1:5], json.dumps(scene()).encode() + b"\0" + body,
                  header + b"\0\x01" + body[1:3] + body[5:]):
    with pytest.raises(ValueError):
      wire.decode_state_payload(kind, zlib.compress(damaged), dictionary=rx, allow_packed=True)
    assert rx.previous == original


def test_differential_scene_requires_negotiation_and_valid_bounded_integer_steps():
  dictionary = wire.SceneDictionary()
  with pytest.raises(ValueError, match="pack_scene"):
    wire.pack_control(wire.KIND.state_delta_zlib, scene())
  with pytest.raises(ValueError, match="negotiated"):
    wire.decode_state_payload(wire.KIND.state_delta_zlib, b"", dictionary=dictionary)
  with pytest.raises(ValueError, match="negotiated"):
    wire.decode_state_payload(wire.KIND.state_delta_zlib, b"", allow_deltas=True)
  for invalid in ([0, 0.5], [True, 0], [wire.SCENE.delta_limit, 0], {}, [1] * 65):
    state = scene()
    state["path"]["path_x"] = invalid
    data = zlib.compress(json.dumps(state).encode())
    with pytest.raises(ValueError):
      wire.decode_state_payload(wire.KIND.state_delta_zlib, data, dictionary=dictionary, allow_deltas=True)
    assert dictionary.previous == b""
  with pytest.raises(ValueError, match="Oversized"):
    wire.decode_state_payload(wire.KIND.state_delta_zlib, zlib.compress(b" " * 32769), dictionary=dictionary, allow_deltas=True)
  with pytest.raises(ValueError, match="byte limit"):
    wire.pack_scene({**scene(), "extra": "x" * 65535}, compression=wire.SCENE.delta_encoding, dictionary=dictionary)
  assert dictionary.previous == b""


def test_previous_scene_dictionary_is_bounded_and_requires_negotiated_encoding():
  tx = wire.SceneDictionary()
  state = {**scene(), "extra": "x" * 42000}
  with pytest.raises(ValueError):
    wire.pack_scene(state, compression="zlib", dictionary=tx)
  with pytest.raises(ValueError):
    wire.pack_scene(state, compression=wire.SCENE.dictionary_encoding)
  wire.pack_scene(state, compression=wire.SCENE.dictionary_encoding, dictionary=tx)
  previous = tx.previous
  assert len(previous) == 32768
  with pytest.raises(ValueError):
    wire.pack_scene({**state, "extra": "x" * 65536}, compression=wire.SCENE.dictionary_encoding, dictionary=tx)
  assert tx.previous == previous


def test_compression_checks_numeric_tree_once_and_encodes_json_once(monkeypatch):
  state = realistic_scene()
  check_value, dumps = wire._check_value, wire.json.dumps
  roots, encoded = [], []
  def checked(value, depth=0):
    if depth == 0:
      roots.append(value)
    return check_value(value, depth)
  def encode(*args, **kwargs):
    encoded.append(args[0])
    return dumps(*args, **kwargs)
  monkeypatch.setattr(wire, "_check_value", checked)
  monkeypatch.setattr(wire.json, "dumps", encode)
  wire.pack_scene(state, compression="zlib")
  assert roots == encoded == [state]


@pytest.mark.parametrize("compression", ["gzip", "ZLIB", True, False, 1])
def test_unknown_compression_is_rejected(compression):
  with pytest.raises(ValueError, match="compression"):
    wire.pack_scene(scene(), compression=compression)


def test_generic_json_control_packer_cannot_emit_an_uncompressed_zlib_state():
  with pytest.raises(ValueError, match="pack_scene"):
    wire.pack_control(wire.KIND.state_zlib, scene())


def test_compression_falls_back_to_plain_state_when_not_smaller(monkeypatch):
  state = scene()
  legacy = wire.pack_scene(state, 123)
  monkeypatch.setattr(wire.zlib, "compress", lambda data, *, level: data + b"overhead")
  assert wire.pack_scene(state, 123, compression="zlib") == legacy


def test_small_scene_uses_real_plain_fallback_when_zlib_adds_overhead():
  state = {"model_valid": False, "hud": {}, "path": {}}
  assert wire.pack_scene(state, 11, compression="zlib") == wire.pack_scene(state, 11)


@pytest.mark.parametrize("compression", [None, "zlib"])
def test_encoded_json_budget_is_checked_before_compression(compression):
  state = scene()
  state["extra"] = "a" * wire.CONTROL.max_size
  with pytest.raises(ValueError, match="byte limit"):
    wire.pack_scene(state, compression=compression)


def test_compressed_state_accepts_exact_uncompressed_boundary():
  state = scene()
  state["extra"] = ""
  overhead = len(wire.pack_scene(state)) - wire.CONTROL.header.size
  state["extra"] = "x" * (wire.CONTROL.max_size - overhead)
  plain = wire.pack_scene(state)
  assert len(plain) - wire.CONTROL.header.size == wire.CONTROL.max_size
  compressed = wire.pack_scene(state, compression="zlib")
  kind, _, size = wire.unpack_control_header(compressed[:wire.CONTROL.header.size])
  assert kind == wire.KIND.state_zlib and size < wire.CONTROL.max_size
  assert wire.decode_state_payload(kind, compressed[wire.CONTROL.header.size:]) == state


@pytest.mark.parametrize("payload", [
  b"", b"plain JSON", zlib.compress(b"{}")[:-1], zlib.compress(b"{}")[:3],
  zlib.compress(b"{}") + b"\x00", zlib.compress(b"{}") + zlib.compress(b"{}"),
  zlib.compress(b""), zlib.compress(b"[]"), zlib.compress(b'{"x":NaN}'),
  zlib.compress(b" " * (wire.CONTROL.max_size + 1)),
  zlib.compress(b" " * (wire.CONTROL.max_size * 32)), b"x" * (wire.CONTROL.max_size + 1),
], ids=["empty", "plain", "truncated-tail", "truncated-header", "trailing-byte", "concatenated", "empty-json",
        "non-object-json", "nonfinite-json", "overflow-one", "bomb", "compressed-input-overflow"])
def test_bad_or_unbounded_compressed_state_is_rejected(payload):
  with pytest.raises(ValueError):
    wire.decode_state_payload(wire.KIND.state_zlib, payload)
  dictionary = wire.SceneDictionary()
  dictionary.remember(b"prior")
  with pytest.raises(ValueError):
    wire.decode_state_payload(wire.KIND.state_zlib, payload, dictionary=dictionary)
  assert dictionary.previous == b"prior"


@pytest.mark.parametrize("kind", [wire.KIND.hello, wire.KIND.offer, wire.KIND.answer, wire.KIND.feedback, wire.KIND.error, 8])
def test_state_decoder_rejects_other_control_kinds(kind):
  with pytest.raises(ValueError, match="scene state"):
    wire.decode_state_payload(kind, b"{}")


@pytest.mark.parametrize("state", [None, [], {"model_valid": True, "hud": {}, "path": None}])
def test_local_scene_packer_rejects_non_scene_objects(state):
  with pytest.raises(ValueError):
    wire.pack_scene(state)


@pytest.mark.parametrize("mutation", [
  lambda s: s["hud"].update(v_ego=math.nan),
  lambda s: s["path"].update(path_x=[math.inf, 2]),
  lambda s: s["path"].update(acceleration_x=[math.nan, 0]),
  lambda s: s["path"].update(velocity_x=[math.inf, 0]),
  lambda s: s["path"].update(calib_transform=[[math.inf, 0, 0]] * 3),
  lambda s: s.update(counter=10**400),
  lambda s: s.update(extra=[0] * 129),
  lambda s: s.update(extra={str(i): 0 for i in range(97)}),
  lambda s: s.update(extra=[[[[[[[[0]]]]]]]]),
  lambda s: s.update({"x" * 97: 0}),
  lambda s: s.update(extra="x" * wire.CONTROL.max_size),
  lambda s: s.update(extra="한" * 11000),
])
def test_local_scene_packer_retains_recursive_and_encoded_byte_budgets(mutation):
  state = scene()
  mutation(state)
  with pytest.raises(ValueError):
    wire.pack_scene(state)


@pytest.mark.parametrize("payload", [
  b"[]", b"null", b"{}\xff", b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e999}', b'{"x":' + b'[' * 140 + b'0' + b']' * 140 + b'}',
])
def test_malformed_or_nonfinite_control_is_rejected(payload):
  with pytest.raises((ValueError, json.JSONDecodeError)):
    wire.decode_payload(payload)


@pytest.mark.parametrize("kind,size", [(0, 1), (255, 1), (wire.KIND.state, 0), (wire.KIND.state, 65537), (wire.KIND.offer, 2**32 - 1)])
def test_invalid_header_is_rejected_before_allocating_payload(kind, size):
  with pytest.raises(ValueError):
    wire.unpack_control_header(wire.CONTROL.header.pack(wire.CONTROL.magic, 1, kind, 0, size))


@pytest.mark.parametrize("payload", [{"sdp": "x" * 65536}, {"x": [0] * 129}, {"x": math.nan}, {"x": 10**400}])
def test_oversize_or_bad_local_control_is_not_encoded(payload):
  with pytest.raises(ValueError):
    wire.pack_control(wire.KIND.offer, payload)


@pytest.mark.parametrize("mutation", [
  lambda s: s.update(source_size=[8193, 760]), lambda s: s.update(source_size=[1344.0, 760]),
  lambda s: s["path"].update(path_x=[0] * 65), lambda s: s["path"].update(lane_lines=[[[0], [0], [0]]] * 5),
  lambda s: s["path"].update(acceleration_x=[0] * 65), lambda s: s["path"].update(acceleration_x=["invalid"]),
  lambda s: s["path"].update(velocity_x=[0]), lambda s: s["path"].update(velocity_x=["invalid", 0]),
  lambda s: s["path"].update(model_frame_id=True), lambda s: s["path"].update(model_frame_id=1.0),
  lambda s: s["path"].update(model_frame_id=-1), lambda s: s["path"].update(model_frame_id=2**32),
  lambda s: s["path"].update(lane_lines=[[[0], [0, 1], [0]]]),
  lambda s: s["path"].update(calib_transform=[[1, 0], [0, 1]]),
  lambda s: s["path"].update(leads=[{"present": "yes"}]), lambda s: s["hud"].update(tpms=[1] * 100),
  lambda s: s["path"].update(radar_lead=[]), lambda s: s["path"].update(radar_lead={"d_camera": "invalid"}),
  lambda s: s["path"].update(camera_height=[1]), lambda s: s["path"].update(camera_height="1"),
])
def test_remote_geometry_cannot_expand_drawing_allocations(mutation):
  state = scene()
  mutation(state)
  with pytest.raises(ValueError):
    wire.validate_scene(state)
  with pytest.raises(ValueError):
    wire.pack_scene(state)


def test_unknown_source_geometry_is_explicit_and_valid_for_bootstrap():
  state = scene()
  state.update(source_size=None, model_valid=False)
  assert wire.validate_scene(state) is state


@pytest.mark.parametrize("hud", [
  {"parked": 1}, {"park_utc_offset_s": 86400}, {"park_weather_dust_grade": 4},
  {"park_weather_code": False}, {"park_weather_max_c": "18"}, {"trip_duration_s": -1},
])
def test_park_hud_rejects_invalid_fields(hud):
  state = scene()
  state["hud"].update(hud)
  with pytest.raises(ValueError):
    wire.pack_scene(state)

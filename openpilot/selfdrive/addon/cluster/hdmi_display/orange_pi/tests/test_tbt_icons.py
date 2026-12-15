import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.tbt_icons import (
  NAVER_DISPLAY_CODES, NAVER_GUIDES_BY_TURN, NAVER_TURN_LABELS, TBT_IMAGE_BY_CODE, cluster_guidance, tbt_symbol,
)


# Independent forward conversion from build 504. Each row starts at the
# indicated TurnPointType.getValue(), skipping gaps in the 6.13.2.2 enum.
FORWARD_RANGES = {
  1: (11, 12, 13, 118, 117, 14, 15, 12),
  11: (16, 12, 17, 18, 13, 19),
  21: (142, 136, 137, 138, 139, 140, 141, 142, 131, 132, 133, 134, 135, 136),
  41: (75, 73, 121, 121, 122, 122, 152, 155, 156),
  50: (103, 106, 113, 116, 11, 120, 119, 102, 105, 112, 115),
  61: (7, 118, 118, 118, 118, 101, 104, 111, 114, 6),
  71: (117, 124, 117, 123, 11, 112, 111, 116, 115, 114),
  81: (44, 43, 11),
  85: (151, 151, 185, 201),
  91: (142, 136, 137, 138, 139, 140, 141, 142, 131, 132, 133, 134, 135, 136),
  111: (11, 51, 52, 53),
  121: (249, 249, 249),
}


def test_all_naver_guides_resolve_in_both_wire_formats_and_both_slots():
  expected = {start + i: turn for start, turns in FORWARD_RANGES.items() for i, turn in enumerate(turns)}
  actual = [(guide, turn) for turn, guides in NAVER_GUIDES_BY_TURN.items() for guide in guides]
  assert len(actual) == len(expected) == 96 and dict(actual) == expected
  assert set(NAVER_DISPLAY_CODES) == set(expected.values())
  assert len(NAVER_DISPLAY_CODES) == 57
  for guide, turn in expected.items():
    for code in (turn, 1000 + guide):
      current, following, leg = cluster_guidance(1, code, 250, code, 450)
      assert current == following and leg == 200
      assert current in TBT_IMAGE_BY_CODE or current in NAVER_TURN_LABELS, (guide, code)
      assert tbt_symbol(code, naver=True) == tbt_symbol(current, naver=True) is not None
      assert cluster_guidance(0, code, 250, code, 450) == (code, code, 450)


def test_legacy_only_codes_do_not_supply_an_unrelated_naver_symbol():
  for turn in (74, 76, 153, 154):
    assert tbt_symbol(turn, naver=True) is None
    assert tbt_symbol(turn, naver=False) == TBT_IMAGE_BY_CODE[turn]


@pytest.mark.parametrize(("turn", "image"), [
  (103, "highway_entrance_straight"), (106, "highway_exit_straight"),
  (113, "urban_expressway_entrance_straight"), (116, "urban_expressway_exit_straight"),
])
def test_straight_ramps_in_current_and_next_guidance(turn, image):
  for source in (0, 1):
    current, following, distance = cluster_guidance(source, turn, 150, turn, 400)
    assert distance == (250 if source else 400)
    for icon in (current, following):
      assert tbt_symbol(icon, naver=source == 1) == f"nav_tbt/direction_{image}.png"


@pytest.mark.parametrize(("turn", "image"), [
  (11, "turn_straight"), (14, "turn_uturn"), (16, "turn_8_oclock"), (17, "turn_11_oclock"),
  (18, "turn_1_oclock"), (19, "turn_4_oclock"), (43, "merge_right"), (44, "merge_left"),
  (51, "turn_straight"), (52, "keep_left"), (53, "keep_right"),
  (101, "highway_entrance_right"), (102, "highway_entrance_left"), (103, "highway_entrance_straight"),
  (104, "highway_exit_right"), (105, "highway_exit_left"), (106, "highway_exit_straight"),
  (111, "urban_expressway_entrance_right"), (112, "urban_expressway_entrance_left"), (113, "urban_expressway_entrance_straight"),
  (114, "urban_expressway_exit_right"), (115, "urban_expressway_exit_left"), (116, "urban_expressway_exit_straight"),
  (121, "tunnel_entrance"), (152, "service_area_dining"), (155, "ferry_board"), (156, "ferry_exit"),
  (185, "waypoint_ko"), (201, "destination_ko"), (249, "tollgate"),
  *((130 + hour, f"rotary_exit_{hour}_oclock") for hour in range(1, 13)),
])
def test_naver_image_for_converted_turn(turn, image):
  assert TBT_IMAGE_BY_CODE[NAVER_DISPLAY_CODES[turn]] == f"nav_tbt/direction_{image}.png"


def test_incompatible_hints_do_not_change_turns_or_override_native_codes():
  assert cluster_guidance(1, 12, 10, 12, 30, guide_hint=8, next_guide_hint=8) == (1002, 1002, 20)
  assert cluster_guidance(1, 117, 10, 118, 30, guide_hint=64, next_guide_hint=73) == (117, 118, 20)
  assert cluster_guidance(1, 1071, 10, 1086, 30, guide_hint=73, next_guide_hint=85) == (1071, 1086, 20)
  assert cluster_guidance(1, 117, 10, 118, 9, guide_hint=71, next_guide_hint=64) == (1071, 0, -1)
  assert cluster_guidance(0, 117, 10, 118, 30, guide_hint=71, next_guide_hint=64) == (117, 118, 30)

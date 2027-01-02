"""Cluster TBT image paths relative to selfdrive/assets and the received codes that use each image."""
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType


# Builds 504 through 506 group the same 96 Naver guides by nTBTTurnType.
# The first guide supplies the default symbol, except for the mixed left fork.
@dataclass(frozen=True, slots=True)
class NaverConfig:
  guides_by_turn: Mapping[int, tuple[int, ...]] = field(default_factory=lambda: MappingProxyType({
    6: (70,), 7: (61,),
    11: (1, 54, 75, 83, 111), 12: (2, 8, 12), 13: (3, 15), 14: (6,), 15: (7,), 16: (11,), 17: (13,), 18: (14,), 19: (16,),
    43: (82,), 44: (81,),
    51: (112,), 52: (113,), 53: (114,),
    73: (42,), 75: (41,),
    101: (66,), 102: (57,), 103: (50,),
    104: (67,), 105: (58,), 106: (51,),
    111: (68, 77), 112: (59, 76), 113: (52,),
    114: (69, 80), 115: (60, 79), 116: (53, 78),
    117: (5, 71, 73), 118: (4, 62, 63, 64, 65),
    119: (56,), 120: (55,), 121: (43, 44), 122: (45, 46),
    123: (74,), 124: (72,),
    131: (29, 99), 132: (30, 100), 133: (31, 101),
    134: (32, 102), 135: (33, 103), 136: (34, 104, 22, 92),
    137: (23, 93), 138: (24, 94), 139: (25, 95),
    140: (26, 96), 141: (27, 97), 142: (28, 98, 21, 91),
    151: (85, 86), 152: (47,), 155: (48,), 156: (49,),
    185: (87,), 201: (88,), 249: (121, 122, 123),
  }))
  # Guides without a dedicated PNG use a compatible packaged symbol. The 1000
  # offset distinguishes native guide numbers from converted and legacy turns.
  icon_aliases: Mapping[int, int] = field(default_factory=lambda: MappingProxyType({
    1043: 1044,  # Tunnel
    1046: 1045,  # Bridge
    1047: 1085,  # Rest area entrance
    1061: 7, 1070: 6,  # Left and right forks
    1075: 1052, 1076: 1059, 1077: 1068,  # Motorway entrances
    1078: 1053, 1079: 1060, 1080: 1069,  # Motorway exits
    1083: 1001,  # Through a split and merge
    1112: 1001, 1113: 1041, 1114: 1042,  # Lane guidance
  }))
  turn_labels: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({1007: "P턴", 1045: "교량"}))
  display_codes: Mapping[int, int] = field(init=False)

  def __post_init__(self):
    object.__setattr__(self, "display_codes", MappingProxyType({
      turn: self._default_icon(turn, guides[0]) for turn, guides in self.guides_by_turn.items()
    }))

  def guide_icon(self, guide: int) -> int:
    native = 1000 + guide
    return self.icon_aliases.get(native, native)

  def _default_icon(self, turn: int, guide: int) -> int:
    # A general left fork is common to all five possibilities for 118.
    if turn == 118:
      return turn
    native = self.guide_icon(guide)
    # Keep existing HUD codes when they already select the same asset.
    if turn in TBT.image_by_code and TBT.image_by_code[turn] == TBT.image_by_code.get(native):
      return turn
    return native


@dataclass(frozen=True, slots=True)
class TbtConfig:
  codes_by_image: Mapping[str, tuple[int, ...]] = field(default_factory=lambda: MappingProxyType({
    # Turn, fork, ramp and rotary groups from the legacy guidance protocol.
    "navigation/direction_turn_straight.png": (11,),
    "navigation/direction_turn_left.png": (12,),
    "navigation/direction_turn_right.png": (13,),
    "navigation/direction_turn_uturn.png": (14,),
    "navigation/direction_turn_sharp_left.png": (16,),
    "navigation/direction_turn_sharp_right.png": (19,),
    "navigation/direction_turn_slight_right.png": (18,),
    "navigation/direction_fork_left.png": (7, 17, 44, 75, 76, 118),
    "navigation/direction_fork_right.png": (6, 43, 73, 74, 123, 124),
    "navigation/direction_off_ramp_slight_left.png": (102, 105, 112, 115),
    "navigation/direction_off_ramp_slight_right.png": (111, 114),
    "navigation/direction_rotary_slight_right.png": (131, 132),
    "navigation/direction_rotary_right.png": (133,),
    "navigation/direction_rotary_sharp_right.png": (134, 135),
    "navigation/direction_rotary_sharp_left.png": (136, 137, 138),
    "navigation/direction_rotary_left.png": (139,),
    "navigation/direction_rotary_slight_left.png": (140, 141),
    "navigation/direction_rotary_straight.png": (142,),
    "navigation/direction_flag.png": (201,),
    "navigation/direction_tollgate.png": (153, 154, 249),
    # Naver artwork. Some converted codes share an image with a native guide code.
    "nav_tbt/direction_turn_straight.png": (1001,),
    "nav_tbt/direction_turn_left.png": (1002,),
    "nav_tbt/direction_turn_right.png": (1003,),
    "nav_tbt/direction_turn_slight_left.png": (1004,),
    "nav_tbt/direction_turn_slight_right.png": (117, 1005),  # 1 o'clock. Code 117 also represents guides 71 and 73.
    "nav_tbt/direction_turn_uturn.png": (1006,),
    "nav_tbt/direction_turn_unprotected_left_ko.png": (1008,),
    "nav_tbt/direction_turn_8_oclock.png": (1011,),
    "nav_tbt/direction_turn_9_oclock.png": (1012,),
    "nav_tbt/direction_turn_11_oclock.png": (1013,),
    "nav_tbt/direction_turn_1_oclock.png": (1014,),
    "nav_tbt/direction_turn_3_oclock.png": (1015,),
    "nav_tbt/direction_turn_4_oclock.png": (1016,),
    "nav_tbt/direction_rotary_straight.png": (1021,),
    "nav_tbt/direction_rotary_uturn.png": (1022,),
    "nav_tbt/direction_rotary_exit_7_oclock.png": (1023,),
    "nav_tbt/direction_rotary_exit_8_oclock.png": (1024,),
    "nav_tbt/direction_rotary_exit_9_oclock.png": (1025,),
    "nav_tbt/direction_rotary_exit_10_oclock.png": (1026,),
    "nav_tbt/direction_rotary_exit_11_oclock.png": (1027,),
    "nav_tbt/direction_rotary_exit_12_oclock.png": (1028,),
    "nav_tbt/direction_rotary_exit_1_oclock.png": (1029,),
    "nav_tbt/direction_rotary_exit_2_oclock.png": (1030,),
    "nav_tbt/direction_rotary_exit_3_oclock.png": (1031,),
    "nav_tbt/direction_rotary_exit_4_oclock.png": (1032,),
    "nav_tbt/direction_rotary_exit_5_oclock.png": (1033,),
    "nav_tbt/direction_rotary_exit_6_oclock.png": (1034,),
    "nav_tbt/direction_keep_left.png": (1041,),
    "nav_tbt/direction_keep_right.png": (1042,),
    "nav_tbt/direction_tunnel_entrance.png": (121, 1044),  # Both highway and ordinary road tunnel entrances.
    "nav_tbt/direction_ferry_board.png": (1048,),
    "nav_tbt/direction_ferry_exit.png": (1049,),
    "nav_tbt/direction_highway_entrance_straight.png": (103, 1050),
    "nav_tbt/direction_highway_exit_straight.png": (106, 1051),
    "nav_tbt/direction_urban_expressway_entrance_straight.png": (113, 1052),
    "nav_tbt/direction_urban_expressway_exit_straight.png": (116, 1053),
    "nav_tbt/direction_fork_entrance_straight.png": (1054,),
    "nav_tbt/direction_overpass_entrance_straight.png": (1055,),
    "nav_tbt/direction_underpass_entrance_straight.png": (119, 1056),  # Underpass entrance
    "nav_tbt/direction_highway_entrance_left.png": (1057,),
    "nav_tbt/direction_highway_exit_left.png": (1058,),
    "nav_tbt/direction_urban_expressway_entrance_left.png": (1059,),
    "nav_tbt/direction_urban_expressway_exit_left.png": (1060,),
    "nav_tbt/direction_overpass_entrance_left.png": (1062,),
    "nav_tbt/direction_overpass_side_road_left.png": (1063,),
    "nav_tbt/direction_underpass_entrance_left.png": (1064,),
    "nav_tbt/direction_underpass_side_road_left.png": (1065,),
    "nav_tbt/direction_highway_entrance_right.png": (101, 1066),  # Highway entrance
    "nav_tbt/direction_highway_exit_right.png": (104, 1067),  # Highway exit
    "nav_tbt/direction_urban_expressway_entrance_right.png": (1068,),
    "nav_tbt/direction_urban_expressway_exit_right.png": (1069,),
    "nav_tbt/direction_overpass_entrance_right.png": (1071,),
    "nav_tbt/direction_overpass_side_road_right.png": (1072,),
    "nav_tbt/direction_underpass_entrance_right.png": (1073,),
    "nav_tbt/direction_underpass_side_road_right.png": (1074,),
    "nav_tbt/direction_merge_left.png": (1081,),
    "nav_tbt/direction_merge_right.png": (1082,),
    "nav_tbt/direction_service_area_dining.png": (151, 1085),  # Service area. Code 151 also represents guide 86 (rest stop).
    "nav_tbt/direction_drowsiness_rest_area.png": (1086,),
    "nav_tbt/direction_waypoint_ko.png": (1087,),
    "nav_tbt/direction_destination_ko.png": (1088,),
    "nav_tbt/direction_roundabout_straight.png": (1091,),
    "nav_tbt/direction_roundabout_uturn.png": (1092,),
    "nav_tbt/direction_roundabout_exit_7_oclock.png": (1093,),
    "nav_tbt/direction_roundabout_exit_8_oclock.png": (1094,),
    "nav_tbt/direction_roundabout_exit_9_oclock.png": (1095,),
    "nav_tbt/direction_roundabout_exit_10_oclock.png": (1096,),
    "nav_tbt/direction_roundabout_exit_11_oclock.png": (1097,),
    "nav_tbt/direction_roundabout_exit_12_oclock.png": (1098,),
    "nav_tbt/direction_roundabout_exit_1_oclock.png": (1099,),
    "nav_tbt/direction_roundabout_exit_2_oclock.png": (1100,),
    "nav_tbt/direction_roundabout_exit_3_oclock.png": (1101,),
    "nav_tbt/direction_roundabout_exit_4_oclock.png": (1102,),
    "nav_tbt/direction_roundabout_exit_5_oclock.png": (1103,),
    "nav_tbt/direction_roundabout_exit_6_oclock.png": (1104,),
    "nav_tbt/direction_straight_at_turn.png": (1111,),
    "nav_tbt/direction_tollgate.png": (1121,),
    "nav_tbt/direction_tollgate_hi_pass.png": (1122,),
    "nav_tbt/direction_tollgate_one_tolling.png": (1123,),
  }))
  image_by_code: Mapping[int, str] = field(init=False)

  def __post_init__(self):
    object.__setattr__(self, "image_by_code", MappingProxyType({
      code: path for path, codes in self.codes_by_image.items() for code in codes
    }))

  @property
  def text_symbols(self) -> frozenset[str]:
    return frozenset((*NAVER.turn_labels.values(), *TMAP.turn_labels.values()))


TBT = TbtConfig()


# TMAP 10.14.3 uses nTBTTurnType directly for both ic_tbt_1_st and ic_tbt_2_nd.
# 117/118 finish pointing straight ahead. Only 18/17 end on a diagonal.
@dataclass(frozen=True, slots=True)
class TmapConfig:
  codes_by_image: Mapping[str, tuple[int, ...]] = field(default_factory=lambda: MappingProxyType({
    "nav_tbt/direction_keep_right.png": (6, 43, 73, 74, 117),
    "nav_tbt/direction_keep_left.png": (7, 44, 75, 76, 118),
    "navigation/direction_turn_straight.png": (11, 51, 52, 53, 54, 55, 248, 249),
    "navigation/direction_turn_left.png": (12,),
    "navigation/direction_turn_right.png": (13,),
    "navigation/direction_turn_uturn.png": (14,),
    "navigation/direction_turn_sharp_left.png": (16,),
    "navigation/direction_turn_slight_left.png": (17,),
    "navigation/direction_turn_slight_right.png": (18,),
    "navigation/direction_turn_sharp_right.png": (19,),
    "nav_tbt/direction_highway_entrance_right.png": (101,),
    "nav_tbt/direction_highway_entrance_left.png": (102,),
    "nav_tbt/direction_highway_entrance_straight.png": (103,),
    "nav_tbt/direction_highway_exit_right.png": (104,),
    "nav_tbt/direction_highway_exit_left.png": (105,),
    "nav_tbt/direction_highway_exit_straight.png": (106,),
    "nav_tbt/direction_urban_expressway_entrance_right.png": (111,),
    "nav_tbt/direction_urban_expressway_entrance_left.png": (112,),
    "nav_tbt/direction_urban_expressway_entrance_straight.png": (113,),
    "nav_tbt/direction_urban_expressway_exit_right.png": (114,),
    "nav_tbt/direction_urban_expressway_exit_left.png": (115,),
    "nav_tbt/direction_urban_expressway_exit_straight.png": (116,),
    "nav_tbt/direction_underpass_entrance_straight.png": (119,),
    "nav_tbt/direction_overpass_entrance_straight.png": (120,),
    "nav_tbt/direction_tunnel_entrance.png": (121,),
    "nav_tbt/direction_underpass_side_road_right.png": (123,),
    "nav_tbt/direction_overpass_side_road_right.png": (124,),
    **{f"nav_tbt/direction_roundabout_exit_{hour}_oclock.png": (130 + hour,) for hour in range(1, 13)},
    "nav_tbt/direction_service_area_dining.png": (151, 152),
    "nav_tbt/direction_tollgate.png": (153, 154),
    "navigation/direction_depart_straight.png": (200,),
    "nav_tbt/direction_destination_ko.png": (201,),
  }))
  turn_labels: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({15: "P턴", **{184 + i: f"경유{i}" for i in range(1, 6)}}))
  image_by_code: Mapping[int, str] = field(init=False)

  def __post_init__(self):
    object.__setattr__(self, "image_by_code", MappingProxyType({
      code: path for path, codes in self.codes_by_image.items() for code in codes
    }))


TMAP = TmapConfig()
NAVER = NaverConfig()


def _naver_display_code(turn: int) -> int | None:
  if turn >= 1000:
    return NAVER.icon_aliases.get(turn, turn)
  return NAVER.display_codes.get(turn)


def tbt_symbol(turn: int, *, navi_type: int) -> str | None:
  if navi_type == 0:
    return TMAP.turn_labels.get(turn) or TMAP.image_by_code.get(turn)
  if navi_type != 1:
    return TBT.image_by_code.get(turn)
  # Accept both resolved HUD codes and older HUDs forwarding converted turns.
  # Unknown Naver turns must not borrow unrelated legacy symbols.
  icon = _naver_display_code(turn)
  if icon is None:
    return None
  return NAVER.turn_labels.get(icon) or TBT.image_by_code.get(icon)


def _naver_icon(turn: int, unprotected_left: bool, guide_hint: int) -> int:
  if turn == 12:
    return 1008 if unprotected_left else NAVER.display_codes[turn]
  if guide_hint and guide_hint in NAVER.guides_by_turn.get(turn, ()):
    return NAVER.guide_icon(guide_hint)
  return _naver_display_code(turn) or turn


def cluster_guidance(navi_type: int, turn: int, distance: int, next_turn: int, next_distance: int, *,
                     unprotected_left: bool = False, next_unprotected_left: bool = False,
                     guide_hint: int = 0, next_guide_hint: int = 0) -> tuple[int, int, int]:
  if navi_type not in (0, 1):
    return turn, next_turn, next_distance
  if navi_type == 1:
    turn = _naver_icon(turn, unprotected_left, guide_hint)
    next_turn = _naver_icon(next_turn, next_unprotected_left, next_guide_hint)
  # Both apps measure from the vehicle. Only the cluster shows the second leg.
  if next_turn <= 0 or distance < 0 or next_distance < distance:
    return turn, 0, -1
  return turn, next_turn, next_distance - distance


def naver_km(distance: int, *, following: bool = False) -> str:
  # Subtracting two independently rounded phone distances can move the same
  # leg by a metre. Prefer the upper label at that boundary (3249/3250 -> 3.3).
  upper = distance + int(following)
  if upper >= 99_950:
    return f"{(upper + 500) // 1000} km"
  return f"{(upper + 50) // 100 / 10:.1f} km"


def display_guidance(nav) -> tuple[int, int, int]:
  """Only fill missing Naver icon hints. Both steps and distances come from the phone."""
  hint = nav.naverGuideHint or (64 if getattr(nav, "naverUnderpass", False) else 0)
  next_hint = nav.nextNaverGuideHint or (64 if getattr(nav, "nextNaverUnderpass", False) else 0)
  return cluster_guidance(nav.naviType, nav.turnType, nav.distance, nav.nextTurnType, nav.nextDistance,
                          unprotected_left=nav.unprotectedLeft, next_unprotected_left=nav.nextUnprotectedLeft,
                          guide_hint=hint, next_guide_hint=next_hint)

"""Cluster TBT image paths relative to selfdrive/assets and the received codes that use each image."""

# Some Naver turn codes overlap with legacy codes for different road layouts.
NAVER_DISPLAY_CODES = {
  12: 1002,  # Left turn, including variants sent with the same left-turn code.
  13: 1003,  # Right turn.
  123: 1074,  # Right side road beside an underpass.
  124: 1072,  # Right side road beside an overpass.
  201: 1088,  # Destination.
}

TBT_CODES_BY_IMAGE = {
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
  "nav_tbt/direction_turn_straight_day_current_white_40x65.png": (1001,),
  "nav_tbt/direction_turn_left_day_current_white_64x62.png": (1002,),
  "nav_tbt/direction_turn_right_day_current_white_64x62.png": (1003,),
  "nav_tbt/direction_turn_slight_left_day_current_white_50x64.png": (1004,),
  "nav_tbt/direction_turn_slight_right_day_current_white_50x64.png": (117, 1005),  # 1 o'clock. Code 117 also represents guides 71 and 73.
  "nav_tbt/direction_turn_uturn_day_current_white_58x64.png": (1006,),
  "nav_tbt/direction_turn_unprotected_left_ko_day_current_white_blue_62x63.png": (1008,),
  "nav_tbt/direction_turn_8_oclock_day_current_white_58x62.png": (1011,),
  "nav_tbt/direction_turn_9_oclock_day_current_white_64x62.png": (1012,),
  "nav_tbt/direction_turn_11_oclock_day_current_white_48x63.png": (1013,),
  "nav_tbt/direction_turn_1_oclock_day_current_white_49x63.png": (1014,),
  "nav_tbt/direction_turn_3_oclock_day_current_white_64x62.png": (1015,),
  "nav_tbt/direction_turn_4_oclock_day_current_white_58x62.png": (1016,),
  "nav_tbt/direction_rotary_straight_day_current_white_42x70.png": (1021,),
  "nav_tbt/direction_rotary_uturn_day_current_white_60x67.png": (1022,),
  "nav_tbt/direction_rotary_exit_7_oclock_day_current_white_60x72.png": (1023,),
  "nav_tbt/direction_rotary_exit_8_oclock_day_current_white_70x59.png": (1024,),
  "nav_tbt/direction_rotary_exit_9_oclock_day_current_white_70x59.png": (1025,),
  "nav_tbt/direction_rotary_exit_10_oclock_day_current_white_68x63.png": (1026,),
  "nav_tbt/direction_rotary_exit_11_oclock_day_current_white_57x71.png": (1027,),
  "nav_tbt/direction_rotary_exit_12_oclock_day_current_white_43x70.png": (1028,),
  "nav_tbt/direction_rotary_exit_1_oclock_day_current_white_50x71.png": (1029,),
  "nav_tbt/direction_rotary_exit_2_oclock_day_current_white_63x63.png": (1030,),
  "nav_tbt/direction_rotary_exit_3_oclock_day_current_white_69x53.png": (1031,),
  "nav_tbt/direction_rotary_exit_4_oclock_day_current_white_65x55.png": (1032,),
  "nav_tbt/direction_rotary_exit_5_oclock_day_current_white_54x62.png": (1033,),
  "nav_tbt/direction_rotary_exit_6_oclock_day_current_white_62x67.png": (1034,),
  "nav_tbt/direction_keep_left_day_current_white_44x70.png": (1041,),
  "nav_tbt/direction_keep_right_day_current_white_44x70.png": (1042,),
  "nav_tbt/direction_tunnel_entrance_day_current_grayscale_68x60.png": (121, 1044),  # Both highway and ordinary road tunnel entrances.
  "nav_tbt/direction_ferry_board_day_current_grayscale_58x69.png": (1048,),
  "nav_tbt/direction_ferry_exit_day_current_grayscale_58x70.png": (1049,),
  "nav_tbt/direction_highway_entrance_straight_day_current_blue_red_59x66.png": (1050,),
  "nav_tbt/direction_highway_exit_straight_day_current_blue_red_59x66.png": (1051,),
  "nav_tbt/direction_urban_expressway_entrance_straight_day_current_blue_red_59x66.png": (1052,),
  "nav_tbt/direction_urban_expressway_exit_straight_day_current_blue_red_59x66.png": (1053,),
  "nav_tbt/direction_fork_entrance_straight_day_current_grayscale_64x66.png": (1054,),
  "nav_tbt/direction_overpass_entrance_straight_day_current_grayscale_67x65.png": (1055,),
  "nav_tbt/direction_underpass_entrance_straight_day_current_grayscale_68x68.png": (119, 1056),  # Underpass entrance
  "nav_tbt/direction_highway_entrance_left_day_current_blue_red_70x70.png": (1057,),
  "nav_tbt/direction_highway_exit_left_day_current_blue_red_70x70.png": (1058,),
  "nav_tbt/direction_urban_expressway_entrance_left_day_current_blue_red_70x70.png": (1059,),
  "nav_tbt/direction_urban_expressway_exit_left_day_current_blue_red_70x70.png": (1060,),
  "nav_tbt/direction_overpass_entrance_left_day_current_grayscale_65x64.png": (1062,),
  "nav_tbt/direction_overpass_side_road_left_day_current_grayscale_67x60.png": (1063,),
  "nav_tbt/direction_underpass_entrance_left_day_current_grayscale_66x68.png": (1064,),
  "nav_tbt/direction_underpass_side_road_left_day_current_grayscale_67x66.png": (1065,),
  "nav_tbt/direction_highway_entrance_right_day_current_blue_red_69x70.png": (101, 1066),  # Highway entrance
  "nav_tbt/direction_highway_exit_right_day_current_blue_red_69x70.png": (104, 1067),  # Highway exit
  "nav_tbt/direction_urban_expressway_entrance_right_day_current_blue_red_69x70.png": (1068,),
  "nav_tbt/direction_urban_expressway_exit_right_day_current_blue_red_69x70.png": (1069,),
  "nav_tbt/direction_overpass_entrance_right_day_current_grayscale_65x64.png": (1071,),
  "nav_tbt/direction_overpass_side_road_right_day_current_grayscale_68x62.png": (1072,),
  "nav_tbt/direction_underpass_entrance_right_day_current_grayscale_66x65.png": (1073,),
  "nav_tbt/direction_underpass_side_road_right_day_current_grayscale_67x66.png": (1074,),
  "nav_tbt/direction_merge_left_day_current_grayscale_63x60.png": (1081,),
  "nav_tbt/direction_merge_right_day_current_grayscale_63x60.png": (1082,),
  "nav_tbt/direction_service_area_dining_day_current_blue_52x52.png": (151, 1085),  # Service area. Code 151 also represents guide 86 (rest stop).
  "nav_tbt/direction_drowsiness_rest_area_day_current_blue_52x52.png": (1086,),
  "nav_tbt/direction_waypoint_ko_day_current_gray_49x64.png": (1087,),
  "nav_tbt/direction_destination_ko_day_current_red_49x64.png": (1088,),
  "nav_tbt/direction_roundabout_straight_day_current_white_42x70.png": (1091,),
  "nav_tbt/direction_roundabout_uturn_day_current_white_60x67.png": (1092,),
  "nav_tbt/direction_roundabout_exit_7_oclock_day_current_white_60x72.png": (1093,),
  "nav_tbt/direction_roundabout_exit_8_oclock_day_current_white_70x59.png": (1094,),
  "nav_tbt/direction_roundabout_exit_9_oclock_day_current_white_70x59.png": (1095,),
  "nav_tbt/direction_roundabout_exit_10_oclock_day_current_white_68x63.png": (1096,),
  "nav_tbt/direction_roundabout_exit_11_oclock_day_current_white_57x71.png": (1097,),
  "nav_tbt/direction_roundabout_exit_12_oclock_day_current_white_43x70.png": (1098,),
  "nav_tbt/direction_roundabout_exit_1_oclock_day_current_white_50x71.png": (1099,),
  "nav_tbt/direction_roundabout_exit_2_oclock_day_current_white_63x63.png": (1100,),
  "nav_tbt/direction_roundabout_exit_3_oclock_day_current_white_69x53.png": (1101,),
  "nav_tbt/direction_roundabout_exit_4_oclock_day_current_white_65x55.png": (1102,),
  "nav_tbt/direction_roundabout_exit_5_oclock_day_current_white_54x62.png": (1103,),
  "nav_tbt/direction_roundabout_exit_6_oclock_day_current_white_62x67.png": (1104,),
  "nav_tbt/direction_straight_at_turn_day_current_white_40x65.png": (1111,),
  "nav_tbt/direction_tollgate_day_current_blue_71x72.png": (1121,),
  "nav_tbt/direction_tollgate_hi_pass_day_current_blue_71x72.png": (1122,),
  "nav_tbt/direction_tollgate_one_tolling_day_current_blue_71x72.png": (1123,),
}

TBT_IMAGE_BY_CODE = {code: path for path, codes in TBT_CODES_BY_IMAGE.items() for code in codes}


def cluster_guidance(navi_type: int, turn: int, distance: int, next_turn: int, next_distance: int) -> tuple[int, int, int]:
  if navi_type != 1:
    return turn, next_turn, next_distance
  current_icon = NAVER_DISPLAY_CODES.get(turn, turn)
  # Both Naver guide points report distance from the vehicle.
  if next_turn <= 0 or distance < 0 or next_distance < distance:
    return current_icon, 0, -1
  return current_icon, NAVER_DISPLAY_CODES.get(next_turn, next_turn), next_distance - distance

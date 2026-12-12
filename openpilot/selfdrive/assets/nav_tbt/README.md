# 클러스터 길안내 아이콘

네이버지도 Android 6.13.2.2에서 추출한 길안내 그림을 안내 종류별로 보관한다. [원본 안내 번호별 미리보기](preview.png)에서 도안을 확인할 수 있다.

## 파일명과 표시 용도

기본 파일은 안내 종류로 이름을 짓고, 진회색 화살표에는 `_dark`를 붙인다. 예를 들어 회전교차로 12시 출구에는 [흰색 화살표](direction_rotary_exit_12_oclock.png)와 [진회색 화살표](direction_rotary_exit_12_oclock_dark.png)가 있다. [비보호 좌회전](direction_turn_unprotected_left_ko_dark.png)은 화살표만 진회색이고 파란 표식은 그대로다.

비보호 좌회전·경유지·도착지는 글자 언어에 따라 `_ko`와 `_en`으로 구분한다. 휴게소는 식사 표식과 커피 표식을 따로 보관한다.

## 클러스터가 사용하는 그림

클러스터는 기본 파일 중 79개를 사용한다. 비보호 좌회전·경유지·도착지에는 한국어 도안을, 휴게소에는 식사 표식을 사용한다. 전체 수신 코드와 파일 경로는 [코드·이미지 대응표](../../addon/cluster/hdmi_display/orange_pi/tbt_icons.py)에서 확인할 수 있다.

| 안내 | 수신 코드 | 클러스터 이미지 |
| --- | --- | --- |
| 좌측으로 진행 | 네이버 `75`, `1041` | [왼쪽으로 이동 후 직진](direction_keep_left.png) |
| 우측으로 진행 | 네이버 `73`, `1042` | [오른쪽으로 이동 후 직진](direction_keep_right.png) |
| 고가도로 진입 | 네이버 `120`, `1055` | [고가도로 입구](direction_overpass_entrance_straight.png) |
| 비보호 좌회전 | 네이버 `12`에 비보호 안내가 명시된 경우, `1008` | [비보호 좌회전](direction_turn_unprotected_left_ko.png) |
| 1시 방향 | `117`, `1005` | [오른쪽 대각선 화살표](direction_turn_slight_right.png) |
| 지하차도 진입 | `119`, `1056` | [지하차도 입구](direction_underpass_entrance_straight.png) |
| 지하차도 오른쪽 옆길 | 네이버 `123`, `1074` | [지하차도 오른쪽 옆길](direction_underpass_side_road_right.png) |
| 고가도로 오른쪽 옆길 | 네이버 `124`, `1072` | [고가도로 오른쪽 옆길](direction_overpass_side_road_right.png) |
| 목적지 도착 | 네이버 `201`, `1088` | [빨간 도착 표식](direction_destination_ko.png) |
| 고속도로 오른쪽 출구 | `104`, `1067` | [오른쪽 출구 표식](direction_highway_exit_right.png) |
| 휴게소 | `151`, `1085` | [휴게소 식사 표식](direction_service_area_dining.png) |

길 안내 전송 앱의 빌드 496·497은 원본 안내 번호에 1000을 더해 보낸다. 빌드 503에서는 원본 5·71·73이 모두 `117`로, 휴게소(85)와 졸음쉼터(86)가 모두 `151`로 수신된다. 대응표에 없는 코드가 들어오면 클러스터는 거리와 기본 위치 핀을 표시한다. 안내 번호별 의미는 [네이버 지도 경로 안내 코드 표](https://api-fin.ncloud-docs.com/docs/ai-naver-mapsdirections15-driving)에서도 확인할 수 있다.

새 그림을 클러스터에 적용할 때는 이 폴더에 PNG를 넣고 수신 코드를 대응표에 등록한 뒤 [Pi 배포 목록](../../addon/cluster/hdmi_display/orange_pi/receiver_assets.txt)에 경로를 추가한다.

빌드 504의 네이버 안내(`naviType=1`)에서는 좌측 대각선과 좌측 고가·지하차도 안내(원본 4·62·63·64·65)가 모두 `118`로 전달된다. 클러스터는 이 코드에 공통 좌측 분기 그림을 사용한다. 원본 번호를 전달하는 형식에서는 `1064`로 왼쪽 지하차도 진입을 구분할 수 있다. 다음 안내 거리에는 차량에서 각 안내 지점까지의 거리 차이를 표시한다. 예를 들어 719 m와 859 m가 수신되면 다음 안내는 140 m다.

네이버 안내에서 일반 좌회전과 비보호 좌회전은 모두 `12`로 수신될 수 있다. 현재와 다음 안내의 `szTBTMainText`에 비보호 지시가 명시된 경우에만 해당 칸에 비보호 표식을 붙인다. 문구가 누락되면 일반 좌회전을 표시한다. 네이버의 10 km 이상 거리는 화면에서만 km 단위로 반올림한다. 남은 시간은 수신한 `remainingSeconds`를 분 단위로 반올림하고 1~59초는 1분으로 표시한다.

주행 사진과 대조할 때는 rlog의 `naviTbt`에서 `naviType`, `turnType`, `nextTurnType`, `distance`, `nextDistance`를 확인한다. 두 거리는 송신기가 보낸 값으로 기록한다. 안내 문구 원문을 저장하지 않고 `unprotectedLeft`, `nextUnprotectedLeft`에 각 칸의 비보호 지시 인식 여부만 기록한다. 같은 시각의 단속·보호구역 코드는 `naviData.camType`에서 확인할 수 있다. 두 메시지는 qlog에도 초당 한 번씩 기록한다.

네이버 코드 `12`의 경우 `navi_tbt_debug.log`의 `unprotected_left`와 `next_unprotected_left`에서 문구 수신 여부도 구분한다. `None`은 유효한 문구 없음, `False`는 문구가 있으나 비보호 지시 미인식, `True`는 비보호 지시 인식을 뜻한다.

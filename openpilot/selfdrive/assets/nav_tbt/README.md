# 클러스터 길안내 아이콘

이 폴더에는 네이버지도 Android 6.13.2.2의 길안내 그림 249개가 PNG로 들어 있다. 같은 안내의 변형은 파일명 앞부분이 같아 이름순으로 정렬하면 나란히 보인다.

## 파일명 읽기

`direction_turn_slight_right_day_current_white_50x64.png`는 주간 주행 화면에서 현재 안내에 쓰는 흰색 오른쪽 대각선 화살표다. PNG 캔버스는 모두 72×72픽셀이고, 마지막 `50x64`는 투명 여백을 제외한 그림의 가로와 세로다.

| 원본 표기 | 새 표기 | 원본 앱에서의 용도 | 오른쪽 대각선 화살표 예시 |
| --- | --- | --- | --- |
| `day_2` | `day_current` | 주간 주행 화면의 현재 안내 | [흰색 50×64](direction_turn_slight_right_day_current_white_50x64.png) |
| `day_5` | `day_detail` | 주간 경로 상세 화면 | [진회색 37×51](direction_turn_slight_right_day_detail_dark_gray_37x51.png) |
| `night_5` | `night_detail` | 야간 경로 상세 화면 | [흰색 37×51](direction_turn_slight_right_night_detail_white_37x51.png) |

`blue_red`는 고속도로 표식의 파랑·빨강, `grayscale`은 도로 구조를 그린 무채색 도안을 뜻한다. 비보호 좌회전, 경유지, 도착지는 그림 속 글자에 따라 `ko`와 `en`을 붙였다. 휴게소처럼 세 화면에서 같은 그림을 쓰는 경우도 화면별 파일을 각각 보관한다.

## 클러스터가 사용하는 그림

클러스터는 이 폴더의 `day_current` 그림 79개를 사용한다. 비보호 좌회전·경유지·도착지에는 한국어 도안을, 휴게소에는 식사 표식을 선택한다. 전체 수신 코드와 실제 파일 경로는 [코드·이미지 대응표](../../addon/cluster/hdmi_display/orange_pi/tbt_icons.py)에 있다.

| 안내 | 수신 코드 | 클러스터 이미지 |
| --- | --- | --- |
| 1시 방향 | `117`, `1005` | [오른쪽 대각선 화살표](direction_turn_slight_right_day_current_white_50x64.png) |
| 지하차도 진입 | `119`, `1056` | [지하차도 입구](direction_underpass_entrance_straight_day_current_grayscale_68x68.png) |
| 지하차도 오른쪽 옆길 | 네이버 `123`, `1074` | [지하차도 오른쪽 옆길](direction_underpass_side_road_right_day_current_grayscale_67x66.png) |
| 고가도로 오른쪽 옆길 | 네이버 `124`, `1072` | [고가도로 오른쪽 옆길](direction_overpass_side_road_right_day_current_grayscale_68x62.png) |
| 목적지 도착 | 네이버 `201`, `1088` | [빨간 도착 표식](direction_destination_ko_day_current_red_49x64.png) |
| 고속도로 오른쪽 출구 | `104`, `1067` | [오른쪽 출구 표식](direction_highway_exit_right_day_current_blue_red_69x70.png) |
| 휴게소 | `151`, `1085` | [휴게소 식사 표식](direction_service_area_dining_day_current_blue_52x52.png) |

길 안내 전송 앱의 빌드 496·497은 원본 안내 번호에 1000을 더해 보낸다. 빌드 503에서는 원본 5·71·73이 모두 `117`로, 휴게소(85)와 졸음쉼터(86)가 모두 `151`로 수신된다. 대응표에 없는 코드가 들어오면 클러스터는 거리와 기본 위치 핀을 표시한다. 안내 번호별 의미는 [네이버 지도 경로 안내 코드 표](https://api-fin.ncloud-docs.com/docs/ai-naver-mapsdirections15-driving)에서도 확인할 수 있다.

새 그림을 클러스터에 적용할 때는 이 폴더에 PNG를 넣고 수신 코드를 대응표에 등록한 뒤 [Pi 배포 목록](../../addon/cluster/hdmi_display/orange_pi/receiver_assets.txt)에 경로를 추가한다.

빌드 504의 네이버 안내(`naviType=1`)에서는 좌측 대각선과 좌측 고가·지하차도 안내(원본 4·62·63·64·65)가 모두 `118`로 전달된다. 클러스터는 이 코드에 공통 좌측 분기 그림을 사용한다. 원본 번호를 전달하는 형식에서는 `1064`로 왼쪽 지하차도 진입을 구분할 수 있다. 다음 안내 거리에는 차량에서 각 안내 지점까지의 거리 차이를 표시한다. 예를 들어 719 m와 859 m가 수신되면 다음 안내는 140 m다.

주행 사진과 대조할 때는 rlog의 `naviTbt`에서 `naviType`, `turnType`, `nextTurnType`, `distance`, `nextDistance`를 확인한다. 두 거리는 송신기가 보낸 값으로 기록한다. 같은 시각의 단속·보호구역 코드는 `naviData.camType`에서 확인할 수 있다. 두 메시지는 qlog에도 초당 한 번씩 기록한다.

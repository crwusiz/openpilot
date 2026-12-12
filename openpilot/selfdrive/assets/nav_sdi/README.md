# 클러스터 도로 안전 안내 표지

네이버지도 Android 6.13.2.2의 `split_config.xxhdpi.apk` 안에 있는 `res/drawable-xxhdpi-v4/`에서 추출했다. WebP는 원본 크기와 투명도를 유지해 PNG로 저장했다.

| 안내 | PNG | 원본 리소스 | 크기 |
| --- | --- | --- | --- |
| 일반 도로 제한속도 | [공용 표지](roadLlimit_speed.png) | 주간 제한속도 단속 표지에서 카메라 그림을 지운 도안. 클러스터가 현재 제한속도 숫자를 중앙에 표시한다. | 252×252 |
| 속도 단속 · 중앙 카메라 | [speed_camera.png](speed_camera.png) | `mapds_navigation_sign_board_speedcam_unknown.webp` | 252×252 |
| 속도 단속 · 제한속도 표시용 | [speed_camera_limit.png](speed_camera_limit.png) | `mapds_navigation_sign_board_speedcam.webp` | 252×252 |
| 신호·속도 단속 | [speed_signal_camera.png](speed_signal_camera.png) | `mapds_navigation_sign_board_speedsignalcam.webp` | 252×252 |
| 어린이 보호구역 | [school_zone.png](school_zone.png) | `mapds_navigation_sign_board_schoolzone.webp` | 252×252 |
| 과속방지턱 | [speed_bump.png](speed_bump.png) | `mapds_navigation_route_pole_speed_bump_s.png`의 방지턱 기호와 어린이 보호구역 표지 테두리 | 252×252 |

클러스터 좌측 두 번째 열의 상단에는 제한속도와 남은 거리가 표시된다. 신호·과속 안내는 숫자 위에 작은 신호등을, 이동식·박스형·구간단속은 작은 카메라를 표시한다. 중단에는 [기존 카메라 그림](../icons/speed_camera.png)과 단속 종류를 표시한다.

어린이보호구역과 과속방지턱은 같은 삼각 테두리와 흰색 바탕을 쓴다.

## 수신 코드와 화면 표시

아래 숫자는 외부 안내에서 수신한 `naviData.camType`이다. 원본 지도 리소스에는 별도 번호 체계가 있다. 클러스터와 일반 주행 HUD는 주야간에 같은 도안을 사용하고, 구분할 수 있는 단속 종류는 표지 아래에 표시한다.

| 수신 코드 또는 차량 신호 | 표시 |
| --- | --- |
| `0` / `1` | 신호등 도안과 ‘신호·과속’. 12월 11일 한밭대로의 신호·과속 지점은 `1`로 수신됐다. 같은 코드의 속도 전용 고정식 카메라도 이 표시를 공유한다. |
| `7` / `8` | 이동식 / 박스형 |
| `2`, `3`, `4` 또는 활성 구간단속 | 구간 |
| `75` / `76` | 각각 ‘후면’ / ‘후면 신호·과속’ |
| `86`, `87`, `88`, `89` | 후면 구간단속. ‘구간’으로 표기 |
| `20` / `21` | 보호구역 시작 / 종료. 시작 시 어린이 삼각 표지와 ‘어린이보호’를 표시한다. 송신 빌드 504는 노인보호구역도 같은 시작 코드로 전송한다. |
| 차량의 어린이보호구역 신호 | 어린이 삼각 표지와 ‘어린이보호’ |
| `22` 또는 차량의 방지턱 신호 | 방지턱 삼각 표지와 ‘과속방지턱’ |

단속 코드가 확인되지 않으면 클러스터 상단에는 일반 제한속도 표지를, 중단에는 기존 카메라 그림과 ‘단속’ 문구를 쓴다. 수신 코드가 `0`이어도 유효한 단속 안내가 없으면 카메라를 표시하지 않는다.

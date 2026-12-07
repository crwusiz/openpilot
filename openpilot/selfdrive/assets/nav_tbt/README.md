# 네이버지도 차량 길안내 아이콘

네이버지도 Android 6.13.2.2 (`com.nhn.android.nmap`)에서 추출한 차량 TBT 원본과 네트워크 클러스터용 아이콘이다. [원본 미리보기](preview.png)의 숫자는 네이버 `guide` 번호다.

nMirror는 네이버 `TurnPointType.getValue()`에 1000을 더한 값을 `rgData.stGuidePoint.nTBTTurnType`으로 보낸다. 클러스터용 [by_type](by_type)의 PNG 파일명은 로그에 찍히는 수신 번호와 같다. 예를 들어 좌회전은 [1002.png](by_type/1002.png), 도착은 [1088.png](by_type/1088.png), 일반 요금소는 [1121.png](by_type/1121.png)다.

| 폴더 | 출처 | 내용 |
| --- | --- | --- |
| `by_type` | 아래 원본의 PNG 사본 | 수신 번호별 79개. 어두운 HUD에 밝게 보이는 `day_2` 도안을 사용하며 1008·1087·1088은 한국어 도안 |
| `drawable-mdpi-v4` | `base.apk` | 72×72 기본 도안 80종. 각각 `day_2`, `day_5`, `night_5` 세 벌 |
| `drawable-ko-mdpi-v4` | `base.apk` | 72×72 한국어 비보호 좌회전(8), 경유(87), 도착(88). 테마별 3개 |
| `drawable-xxhdpi-v4` | `split_config.xxhdpi.apk` | 216×216 아랍어 경유·도착 표식 2개 (`_ar`) |

| 그림에 표시된 안내 | 네이버 파일의 `guide` 번호 |
| --- | --- |
| 직진, 좌회전, 우회전, 완만한 좌·우회전, 유턴 | 1, 2, 3, 4, 5, 6 |
| 회전교차로와 출구 방향 | 21–34, 91–104 |
| 휴게소(식사·휴식 도안), 졸음쉼터(P 표식) | 85_1, 85_2, 86 |
| 경유, 도착 | 87, 88 |
| 일반 요금소, 하이패스, AUTO | 121, 122, 123 |

수신 번호 1085는 휴게소를 뜻한다. nMirror가 이 번호 하나에 식사 표식을 사용하므로 클러스터도 `guide85_1`을 사용한다. 새 네이버 도안을 추가할 때는 `by_type/<수신 번호>.png`를 만들고 [Pi 배포 목록](../../addon/cluster/hdmi_display/orange_pi/receiver_assets.txt)에 경로를 한 줄 추가한다. 등록되지 않은 번호에는 거리와 중립 핀이 표시된다.

# C4 + Chestnut에서 Navdy와 N16 사용하기

이 브랜치의 NOO는 길안내를 N16 주행 모델에 입력한다. ATC는 여기에 방향지시등과 회전·차로변경 요청을 추가한다. 두 기능은 기본으로 꺼져 있다. ATC만 꺼도 N16은 경로에 반응할 수 있다. 화면에 길안내만 표시하려면 **Navigation**만 켠다.

## 기기 준비

**Navigation을 켜고 C4를 재부팅한다.** NOO와 ATC가 꺼져 있어도 N16을 준비한다. 기본 모델 빌드가 끝난 뒤 매니저 초기화 단계에서 한 번 확인한다. `prebuilt` 부팅도 같은 경로를 거친다. 별도의 네트워크 다운로드나 기어·시동 신호 대기는 없다.

1. Git LFS로 `openpilot/selfdrive/modeld/models/`의 `big_nav_driving_supercombo.onnx`(814,591,107바이트), 기본 Chestnut 모델과 두 해상도의 big warp 파일을 받는다. 기기 설치·업데이트 때 LFS 원본을 받을 네트워크가 필요하다.
2. 첫 빌드 때는 Chestnut 전원과 USB 연결을 유지한다. 기기의 부팅 화면과 터미널의 `[N16]`에서 원본 확인, tinygrad 빌드, 추론·파일 검증, 설치 단계와 경과 시간을 볼 수 있다. 컴파일 중에는 약 5초마다 갱신한다. 빌드가 완료되거나 중단되면 일반 시작 절차가 계속된다.
3. 결과 파일은 같은 폴더의 `big_nav_driving_tinygrad.safetensors`와 `big_nav_driving_tinygrad.safetensors.json`이다. 원본 해시, tinygrad 버전, 결과 파일의 크기·해시와 입력 규격을 확인한다. 유효한 파일은 재사용하고, 누락·손상 또는 호환성 변경이 있으면 다시 빌드한다.
4. 주행 프로세스가 시작되면 검증한 N16을 불러오고 워밍업한다. 대시보드 **TOGGLES → Navigation**에서 빌드 결과와 실제 로드 상태를 확인한다. 실패하면 기본 모델을 사용한다. 원인을 해결한 뒤 재부팅하면 다시 확인한다.

C4에서 원본만 확인하려면 다음 명령을 사용한다. LFS 포인터만 남았거나 크기·체크섬이 다르면 설치한 브랜치의 LFS 원본을 확인한다.

```sh
cd /data/openpilot
python3 -m openpilot.selfdrive.modeld.prepare_nav_model --verify
```

`--verify`를 생략하면 진행 중인 준비 작업이나 모델 상태를 확인한다. Chestnut을 사용 중인 모델이 없고 Navigation이 켜져 있으면 같은 로컬 준비 절차를 실행할 수 있다. `--onnx /경로/파일.onnx`로 동일한 원본을 직접 지정할 수 있다. 실행 중인 주행 모델은 교체하지 않는다.

## 설정과 확인

C4의 **Settings → community**, 대화면의 **Community → Toggle**, 대시보드의 **TOGGLES → Navigation**에서 같은 설정을 변경할 수 있다. NOO와 ATC는 주행 중에도 다음 모델 프레임부터 변경을 반영한다. 설정을 켜도 경로와 센서 등 각 기능의 작동 조건이 충족되어야 요청이 시작된다.

Navigation이 켜져 있고 검증된 N16이 준비되어 있으면 주행 시작 시 N16을 한 번 로드한다. 주행 중에는 모델을 교체하지 않는다. NOO를 끄면 경로·지도 입력과 해당 이력을 지우고 ATC 요청도 중단한다. ATC만 끄면 경로 입력은 유지된다. 같은 지점에서 이미 시작한 ATC 요청은 다시 켜도 반복하지 않는다.

| 설정 | 동작 |
| --- | --- |
| Navigation | Navdy 안내가 활성화되면 우선 사용한다. 휴대폰 안내를 종료하면 comma connect 목적지를 사용할 수 있다. |
| NOO · N16 | Navigation과 준비된 Chestnut 모델이 필요하다. 인식한 TBT는 지도가 없어도 모델에 전달된다. |
| Auto Turn Control | NOO와 CAN-FD SPAS Blinkers가 모두 필요하다. SPAS 설정 변경 시 재시작 안내를 따른다. |

길안내 패널의 `N16`은 NOO를 켜고 경로 입력을 기다리는 상태, `NOO`는 경로 입력 사용, `ATC`는 방향지시등 요청 또는 기동 요청 중을 뜻한다. `NOO off`가 보이면 모델 유효 상태, Chestnut 연결, 준비 파일과 modeld 로그를 확인한다. 모델 검증 또는 로드가 실패하면 기본 모델로 돌아간다. 지도 문제는 패널의 GPS fix, Route, Map frames 표시를 순서대로 확인한다.

기본 모델로 복귀하려면 Navigation을 끈 뒤 기기를 재시작한다. 저장된 ONNX와 빌드 결과는 그대로 둔다.

## ATC가 요청하는 동작

- Navdy가 보내는 네이버와 일부 TMAP 회전·분기 코드, 남은 거리와 경로 좌표가 필요하다. GPS와 인증된 comma 지도 타일을 사용해 같은 경로의 지도가 갱신되어야 한다. comma connect 경로에는 ATC가 동작하지 않는다.
- 지원되는 현대차그룹 CAN-FD CCNC 차량에서 전방 및 측후방 감지 정보, 순정 사각지대 경고, SPAS 응답과 실제 방향지시등 점등을 확인한다. 방향지시등이 확인된 뒤 최소 1초가 지나야 주행 모델에 기동을 요청한다.
- 좌·우회전은 시속 35 km 미만에서 해당 방향의 바깥 차로로 판단되고 회전 지점까지 20 m 이내일 때 요청한다. 비보호 좌회전으로 표시된 안내와 미지원 코드는 제외한다.
- 우측 분기·출구에서는 시속 50 km 이상이고 흰색 점선과 옆 차로 상태가 확인될 때 한 지점당 한 번만 우측 차로변경을 요청한다. 좌측 자동 차로변경과 ATC 전용 감속은 구현하지 않았다.
- 운전자의 조향·페달·방향지시등 개입, 신호 손실 또는 위험 감지 시 ATC 요청을 거둔다. 대시보드 주행 로그에서 [ATC] 항목을 확인한다. 원본 센서 유효 상태와 램프 응답은 rlog의 atcSensors에도 기록된다.

실차에서 검증되지 않은 실험 기능이다. 기동 요청 또는 해제만으로 차량의 실제 궤적이나 정지가 보장되지 않는다. 운전자가 교통신호, 보행자, 주변 차와 속도를 직접 확인하고 즉시 조향·제동할 수 있어야 한다. 먼저 정차 상태에서 연결과 표시를 확인하고, 주행 검증은 통제된 폐쇄 환경에서 진행한다.


## 주행 로그에서 확인하기

- [TBT OPTIONS]는 사용자가 선택한 설정이다. [ATC] modeld.atc_status는 모델의 실제 상태를 기록한다. 방향이나 요청이 바뀌면 즉시, 그 밖의 조건은 1초 간격으로 확인하며 같은 상태는 30초 간격으로 요약한다.
- prep은 부팅 준비와 로드 상태, model은 이번 주행의 실제 모델이다. `prep=prepared`는 빌드 확인 완료, `prep=ready`는 워밍업 완료를 뜻한다. disabled는 Navigation 꺼짐, missing은 준비 파일 없음, load_failed는 검증·로드 실패, loaded는 N16 로드 완료, small·fallback은 소형 모델 사용을 뜻한다.
- requested는 ATC 스위치, available은 로드된 모델과 차량 구성의 지원 여부, armed는 제어기의 스위치 조건 충족 여부다. active는 유효한 모델 메시지에 ATC 방향 요청이 들어간 상태다. 실제 점등과 차량의 기동 완료는 구분해서 확인한다.
- no_model, unsupported, no_guidance, no_map 순으로 모델, 지원 차량, 안내, 지도를 확인한다.
- [MAPSD] mapsd.input_status는 N16이 로드되지 않아도 최근 2초 이내 유효한 GPS 위치(gps_fix), 경로 좌표 수신(route), 지도 출력(rendered)을 기록한다. 위치 좌표는 포함하지 않는다. 지도 타일 요청 실패 시 mapsd.tiles_unavailable에서 요청 단계와 HTTP 상태를 확인한다.
- wait_lamp와 signal은 방향등 확인 과정, turn과 lane_change는 실제 모델 요청이다. direction은 없음 0, 좌측 1, 우측 2다. signal_active는 SPAS 세션, lamp는 차량 램프 상태다. ended는 요청이 종료된 시점이고 reason은 해당 프레임의 판단이다.

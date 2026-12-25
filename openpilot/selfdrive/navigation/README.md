# C4 + Chestnut에서 Navdy와 N16 사용하기

이 브랜치의 NOO는 길안내를 N16 주행 모델에 입력한다. ATC는 여기에 방향지시등과 회전·차로변경 요청을 추가한다. 두 기능은 기본으로 꺼져 있다. ATC만 꺼도 N16은 경로에 반응할 수 있다. 화면에 길안내만 표시하려면 **Navigation**만 켠다.

## 기기 준비

**Navigation과 NOO · N16을 함께 켜면 시동이 꺼진 오프로드에서 C4가 준비를 시작한다.** 이전 `.pkl`과 `.pkl.json`은 사용하지 않는다. 검증된 ONNX 캐시는 그대로 재사용한다.

1. C4에 이 브랜치와 고정된 서브모듈을 설치한다. Git LFS로 기본 Chestnut 모델 `big_driving_tinygrad.safetensors`와 1344×760, 1928×1208 두 해상도의 `big_driving_warp_*_tinygrad.safetensors`를 받는다. 기존 prebuilt를 쓰는 기기도 새로 빌드한다.
2. 주차 상태에서 기기를 오프로드 모드로 두고 Chestnut의 전원과 USB 연결을 확인한다. ONNX 원본과 컴파일 결과를 모두 저장할 공간이 필요하다. 기기가 비과금 Wi-Fi 또는 유선으로 판정한 경우에만 자동으로 다운로드한다. 핫스팟도 비과금으로 인식될 수 있어 휴대폰 데이터가 사용될 수 있다.
3. 대시보드 **TOGGLES → Navigation → NOO · N16** 아래에서 확인, 다운로드, 컴파일, 설치, 준비 완료 상태를 확인한다. 빌드 중에는 전원과 오프로드 상태를 유지한다. 온도·저장 공간·연결이 충족되지 않으면 대기한다. 시동이 켜지거나 옵션을 끄면 준비를 중단하며 다음 오프로드에서 조건을 다시 확인한다. 완료 후 다음 주행 시작 시 검증된 모델을 로드한다.

로컬 파일로 준비하거나 수동 재빌드가 필요한 경우에는 오프로드에서 C4 터미널로 아래 명령을 사용할 수 있다. 자동 준비와 수동 명령은 동시에 컴파일하지 않는다. 명령을 직접 실행하면 네트워크 종류와 관계없이 필요한 원본을 받는다.

```sh
cd /data/openpilot
python3 -m openpilot.selfdrive.modeld.prepare_nav_model
```

검증된 캐시가 없으면 [GitHub Releases의 N16 모델](https://github.com/crwusiz/openpilot/releases/tag/nav-model-n16) 약 815 MB를 받아 크기와 SHA-256을 검사한 뒤 `/data/models/big_nav_driving_supercombo.onnx`에 저장한다. GitHub 다운로드나 검증이 실패하면 [comma의 동일한 원본](https://huggingface.co/commaai/openpilot_driving_models/tree/eed9e515dccd5aa9be969a2d6c57eb469174a97d/96244b1f-6c4e-4adc-848d-eccd0b44b182/12800)을 시도한다. 이미 파일이 있으면 명령에 `--onnx /경로/파일.onnx`를 붙여 네트워크 없이 검증하고 캐시에 저장할 수 있다.

저장소 밖에 보관한 원본이 검증을 통과하면 다운로드 없이 사용한다. 컴파일에 실패해도 캐시는 남는다. 캐시가 없거나 파일 크기 또는 SHA-256이 달라진 경우에만 다시 내려받는다.

[comma의 nav-model-integration](https://github.com/commaai/openpilot/tree/afbf2e547e9319e2eb9f515e1e4330af63705cec)과 이 브랜치의 tinygrad 버전이 달라 기기에서 다시 컴파일한다. 결과는 `openpilot/selfdrive/modeld/models/`에 `big_nav_driving_tinygrad.safetensors`와 검증용 `big_nav_driving_tinygrad.safetensors.json`으로 저장된다. 기본 모델은 유지된다. tinygrad가 바뀌거나 두 파일 중 하나가 없어지면 다시 준비한다.

## 설정과 확인

C4의 **Settings → community**, 대화면의 **Community → Toggle**, 대시보드의 **TOGGLES → Navigation**에서 같은 설정을 변경할 수 있다. NOO와 ATC는 주행 중에도 다음 모델 프레임부터 변경을 반영한다. 설정을 켜도 경로와 센서 등 각 기능의 작동 조건이 충족되어야 요청이 시작된다.

Chestnut에 검증된 N16이 설치되어 있으면 토글 상태와 관계없이 주행 시작 시 N16을 한 번 로드한다. 주행 중에는 모델을 교체하지 않는다. NOO를 끄면 경로·지도 입력과 해당 이력을 지우고 ATC 요청도 중단한다. ATC만 끄면 경로 입력은 유지된다. 같은 지점에서 이미 시작한 ATC 요청은 다시 켜도 반복하지 않는다.

| 설정 | 동작 |
| --- | --- |
| Navigation | Navdy 안내가 활성화되면 우선 사용한다. 휴대폰 안내를 종료하면 comma connect 목적지를 사용할 수 있다. |
| NOO · N16 | Navigation과 준비된 Chestnut 모델이 필요하다. 인식한 TBT는 지도가 없어도 모델에 전달된다. |
| Auto Turn Control | NOO와 CAN-FD SPAS Blinkers가 모두 필요하다. SPAS 설정 변경 시 재시작 안내를 따른다. |

길안내 패널의 `N16`은 NOO를 켜고 경로 입력을 기다리는 상태, `NOO`는 경로 입력 사용, `ATC`는 방향지시등 요청 또는 기동 요청 중을 뜻한다. `NOO off`가 보이면 모델 유효 상태, Chestnut 연결, 준비 파일과 modeld 로그를 확인한다. 모델 검증 또는 로드가 실패하면 기본 모델로 돌아간다. 지도 문제는 패널의 GPS fix, Route, Map frames 표시를 순서대로 확인한다.

기본 모델로 복귀하려면 NOO · N16을 끈 뒤 오프로드에서 `openpilot/selfdrive/modeld/models/big_nav_driving_tinygrad.safetensors`를 다른 이름으로 옮긴 뒤 다음 주행을 시작한다. ONNX 캐시는 그대로 둔다. N16 컴파일은 오프로드에서만 가능하다.

## ATC가 요청하는 동작

- Navdy가 보내는 네이버와 일부 TMAP 회전·분기 코드, 남은 거리와 경로 좌표가 필요하다. GPS와 인증된 comma 지도 타일을 사용해 같은 경로의 지도가 갱신되어야 한다. comma connect 경로에는 ATC가 동작하지 않는다.
- 지원되는 현대차그룹 CAN-FD CCNC 차량에서 전방 및 측후방 감지 정보, 순정 사각지대 경고, SPAS 응답과 실제 방향지시등 점등을 확인한다. 방향지시등이 확인된 뒤 최소 1초가 지나야 주행 모델에 기동을 요청한다.
- 좌·우회전은 시속 35 km 미만에서 해당 방향의 바깥 차로로 판단되고 회전 지점까지 20 m 이내일 때 요청한다. 비보호 좌회전으로 표시된 안내와 미지원 코드는 제외한다.
- 우측 분기·출구에서는 시속 50 km 이상이고 흰색 점선과 옆 차로 상태가 확인될 때 한 지점당 한 번만 우측 차로변경을 요청한다. 좌측 자동 차로변경과 ATC 전용 감속은 구현하지 않았다.
- 운전자의 조향·페달·방향지시등 개입, 신호 손실 또는 위험 감지 시 ATC 요청을 거둔다. 대시보드 주행 로그에서 [ATC] 항목을 확인한다. 원본 센서 유효 상태와 램프 응답은 rlog의 atcSensors에도 기록된다.

실차에서 검증되지 않은 실험 기능이다. 기동 요청 또는 해제만으로 차량의 실제 궤적이나 정지가 보장되지 않는다. 운전자가 교통신호, 보행자, 주변 차와 속도를 직접 확인하고 즉시 조향·제동할 수 있어야 한다. 먼저 정차 상태에서 연결과 표시를 확인하고, 주행 검증은 통제된 폐쇄 환경에서 진행한다.


## 주행 로그에서 확인하기

- [TBT OPTIONS]는 사용자가 선택한 설정이다. [ATC] modeld.atc_status는 모델의 실제 상태를 기록한다. 방향이나 요청이 바뀌면 즉시, 그 밖의 조건은 1초 간격으로 확인하며 같은 상태는 30초 간격으로 요약한다.
- prep은 오프로드 준비 결과, model은 이번 주행의 실제 로드 결과다. missing은 준비 파일 없음, load_failed는 검증·로드 실패, loaded는 N16 로드 완료, small·fallback은 소형 모델 사용을 뜻한다.
- requested는 ATC 스위치, available은 로드된 모델과 차량 구성의 지원 여부, armed는 제어기의 스위치 조건 충족 여부다. active는 유효한 모델 메시지에 ATC 방향 요청이 들어간 상태다. 실제 점등과 차량의 기동 완료는 구분해서 확인한다.
- no_model, unsupported, no_guidance, no_map 순으로 모델, 지원 차량, 안내, 지도를 확인한다.
- [MAPSD] mapsd.input_status는 N16이 로드되지 않아도 최근 2초 이내 유효한 GPS 위치(gps_fix), 경로 좌표 수신(route), 지도 출력(rendered)을 기록한다. 위치 좌표는 포함하지 않는다. 지도 타일 요청 실패 시 mapsd.tiles_unavailable에서 요청 단계와 HTTP 상태를 확인한다.
- wait_lamp와 signal은 방향등 확인 과정, turn과 lane_change는 실제 모델 요청이다. direction은 없음 0, 좌측 1, 우측 2다. signal_active는 SPAS 세션, lamp는 차량 램프 상태다. ended는 요청이 종료된 시점이고 reason은 해당 프레임의 판단이다.

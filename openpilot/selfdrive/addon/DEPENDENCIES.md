# Addon 의존성 설치

`launch_chffrplus.sh`는 C4의 저장된 옵션을 읽어 사용하는 그룹만 준비합니다. `requirements.txt`는 모든 기능을 수동 설치할 때 쓰는 모음이며 부팅 설치에는 사용하지 않습니다. PC에서는 실행할 기능의 그룹 파일을 선택해 설치합니다.

| 사용 기능 | 설치 그룹 | 패키지 목록 |
| --- | --- | --- |
| 대시보드 | dashboard | [NiceGUI, ansi2html](dashboard/requirements-dashboard.txt) |
| USB H.264 | cluster-render + cluster-usb | [OpenCV, Pillow](cluster/requirements-cluster-render.txt), [PyUSB](cluster/requirements-cluster-usb.txt) |
| Network H.264의 C4 송신기 | cluster-h264 | [libdatachannel-py](cluster/requirements-cluster-h264.txt), 저장소의 teleoprtc 사용 |
| cluster 꺼짐 | 없음 | cluster 그룹을 설치하지 않음 |

`cluster-render` 그룹의 OpenCV·Pillow는 C4에서 USB 화면을 합성할 때 사용합니다. NumPy와 USB 벤더의 DES 암호화에 쓰는 PyCryptodome은 기본 Python 환경을 사용합니다. C4는 AGNOS에 포함된 PyCryptodome을, PC는 openpilot의 uv 환경에 설치된 PyCryptodome을 사용합니다. `cluster-usb`는 시작 전에 `Crypto.Cipher.DES`를 import할 수 있는지 확인합니다. USB의 네이티브 libusb도 기기 환경에 필요합니다.

USB H.264는 C4의 V4L2 하드웨어 인코더와 저장소 빌드에서 생성한 전용 네이티브 라이브러리를 사용합니다. USB H.264 선택 때문에 Network 전용 `cluster-h264`나 Pi의 aiortc/PyAV를 설치하지 않습니다. 지원되지 않는 기기나 빌드에서는 인코더 오류를 터미널과 로그에 표시합니다. USB와 Network 모두 H.264 전용이며 코덱 선택 파라미터는 없습니다.

manager는 `dashboard/dashboard.py`를 항상 실행하므로 기본적으로 dashboard 그룹을 준비합니다. 기존 manager 옵션인 환경변수 `BLOCK=dashboard`를 설정하면 실행과 설치를 모두 제외합니다. 예를 들어 `launch_env.sh`에 `export BLOCK=dashboard`를 설정할 수 있습니다. 다른 프로세스도 제외 중이라면 쉼표 목록을 유지합니다. 이 설정을 제거한 뒤 다시 시작하면 대시보드를 사용할 수 있습니다.

C4에서 업데이트 후 네트워크 연결이 늦거나 부팅 중 설치가 실패해도 manager는 계속 시작합니다. 대시보드가 의존성 검사에 실패하면 **오프로드에서만** dashboard 그룹을 다시 준비합니다. 실패가 반복되면 재시도 간격을 30초부터 최대 5분까지 늘립니다. 설치 중 주행을 시작하면 설치를 취소하고 다음 오프로드까지 기다립니다. 터미널에 `[dashboard]`로 최초 실패 원인을, `[addon dependencies]`로 재시도 결과를 표시합니다. `Ready: dashboard`가 표시되면 재부팅 없이 웹 서버를 시작합니다.

AGNOS에서는 `/data/addon_deps/<그룹>`에 설치하고, 해당 기능의 프로세스에만 경로를 추가합니다. PC에서는 사용자 캐시의 Python ABI별 디렉터리를 사용합니다. `ADDON_DEPS_ROOT`로 위치를 바꿀 수 있습니다. 시스템 환경에 정확한 버전이 이미 있고 import에 성공하면 추가 설치를 생략합니다. 저장된 그룹은 요구 파일·Python ABI 해시와 import 검사를 통과하면 재설치하지 않습니다. 기존 공용 디렉터리나 시스템 패키지는 자동 삭제하지 않습니다.

부팅 후 처음 USB/Network 출력으로 바꿔 필요한 그룹이 없다면 cluster가 **오프로드 상태에서만** 설치를 진행합니다. 주행 중에는 준비를 기다리며, 이미 설치된 모드는 바로 실행합니다. 설치 중 주행을 시작하거나 선택을 바꾸면 설치를 취소하고 완성되지 않은 파일을 사용하지 않습니다. 실패 시 이전 그룹을 보존하고 오프로드에서 재시도합니다. 진행 내용은 `cluster_debug.log`의 `[CLUSTER_DEPS_*]`에서 확인합니다.

수동 점검·준비는 C4 저장소 루트에서 실행합니다.

```bash
python3 openpilot/selfdrive/addon/dependencies.py selected --check
python3 openpilot/selfdrive/addon/dependencies.py selected
```

두 번째 명령은 선택된 그룹의 설치를 수행하므로 오프로드에서 사용합니다. 자동 부팅 설치는 manager 시작 전에 실행합니다.

Orange Pi는 별도 환경입니다. C4에 aiortc·PyAV·pygame을 추가하지 않습니다. Pi H.264에는 aiortc/PyAV, NumPy, Pillow, OpenCV가 필요하며 기존 `pi_update.sh`와 Pi 설치 스크립트가 OS 패키지를 준비합니다. Pi 화면 출력에는 pygame을 사용합니다. 필수 모듈 준비에 실패하면 기존 수신기를 중지하거나 교체하지 않습니다.

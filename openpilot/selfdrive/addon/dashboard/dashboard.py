#!/usr/bin/env python3
import asyncio
import codecs
import errno
import html as html_lib
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

if not __package__:  # manager starts dashboard.py from this directory.
  base_dir = str(Path(__file__).resolve().parents[4])
  if base_dir not in sys.path:
    sys.path.insert(0, base_dir)

from openpilot.selfdrive.addon.dependencies import DependencyError, activate_groups, retry_activation_offroad

try:
  activate_groups(("dashboard",))
except DependencyError as error:
  # Only the managed device process can wait for a late network connection.
  if __name__ != "__main__" or os.getenv("MANAGER_DAEMON") != "dashboard" or not Path("/AGNOS").is_file():
    raise
  from openpilot.common.params import Params

  print(f"[dashboard] {error}. Waiting for offroad dependency setup.", flush=True)
  retry_activation_offroad(("dashboard",), partial(Params().get_bool, "IsOffroad"))

import requests
from ansi2html import Ansi2HTMLConverter
from fastapi import Request
from fastapi.responses import JSONResponse
from nicegui import app, binding, ui

from openpilot.common.linux import LinuxSystemStats
from openpilot.selfdrive.addon.cluster.hdmi_display.maintenance import ACTION, ClusterActions
from openpilot.selfdrive.addon.cluster.hdmi_display.network_status import get_connected_pi_ip
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.hdmi_profiles import PROFILE, normalize_hdmi_profile
from openpilot.selfdrive.addon.cluster.hdmi_display.route_log_upload import ROUTE_LOG
from openpilot.selfdrive.addon.dashboard.dashboard_driving_log import read_driving_log
from openpilot.selfdrive.addon.dashboard.dashboard_drives import render_tab_drives
from openpilot.selfdrive.addon.dashboard.dashboard_mount import MountAdjustment
from openpilot.selfdrive.addon.dashboard.dashboard_mount_stream import MountSensorStream, get_mount_sensor_stream
from openpilot.selfdrive.addon.dashboard.drive_video import DriveVideoLibrary, create_drive_video_router
from openpilot.selfdrive.modeld.nav_model_status import preparation_label
from openpilot.selfdrive.navigation.offline_download import DOWNLOAD
from openpilot.selfdrive.navigation.offline_job import MapJob, MapStatus


# ── 환경 설정 및 유틸리티 ───────────────────────────────────────
@dataclass(frozen=True, slots=True)
class ServerConfig:
  host: str = "0.0.0.0"
  port: int = 7000
  cpu_cores: tuple[int, ...] = (0, 1, 2)
  port_release_timeout_s: float = 3.0
  port_poll_interval_s: float = 0.1
  max_action_bytes: int = 1024


SERVER = ServerConfig()


@dataclass(frozen=True, slots=True)
class PathsConfig:
  scripts: str = "/data/openpilot/scripts"
  params: str = "/data/params/crwusiz"
  realdata: Path = Path('/data/media/0/realdata')
  video_cache: Path = Path('/data/dashboard/cache/drive-video')


PATHS = PathsConfig()


@dataclass(frozen=True, slots=True)
class SettingsConfig:
  no_selection: str = "[ Not Selected ]"
  manufacturer_lists: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "HYUNDAI": "CarList_Hyundai", "KIA": "CarList_Kia", "GENESIS": "CarList_Genesis",
  }))
  pi_status_interval_s: float = 1.0
  nav_status_interval_s: float = 1.0
  map_status: Mapping[str, tuple[str, str]] = field(default_factory=lambda: MappingProxyType({
    "checking": ("Checking for updates…", "업데이트 확인 중…"),
    "downloading": ("Downloading · {}%", "다운로드 중 · {}%"),
    "verifying": ("Verifying map…", "지도 검증 중…"),
    "cancelling": ("Cancelling…", "취소 중…"),
    "installed": ("Map installed", "지도 설치 완료"),
    "current": ("Up to date", "최신 지도입니다."),
  }))
  map_errors: Mapping[str, tuple[str, str]] = field(default_factory=lambda: MappingProxyType({
    "forbidden": ("Map server denied the download (HTTP 403). Try again later.", "지도 서버가 다운로드를 거부했습니다(HTTP 403). 잠시 후 다시 시도하세요."),
    "network": ("Check your connection and try again.", "네트워크 연결을 확인하고 다시 시도하세요."),
    "storage": ("Free up storage and try again.", "저장 공간을 확보하고 다시 시도하세요."),
    "invalid": ("Map verification failed.", "지도 파일을 검증하지 못했습니다."),
    "busy": ("Another download is in progress.", "다른 다운로드가 진행 중입니다."),
    "cancelled": ("Download cancelled.", "다운로드를 취소했습니다."),
  }))
  toggle_groups: Mapping[str, tuple[tuple[str, str, str, str], ...]] = field(default_factory=lambda: MappingProxyType({
    "Default": (
      ("PcmCruiseEnable", "PcmCruise",
       "Engage and disengage openpilot with the vehicle's cruise control.",
       "차량의 순정 크루즈 컨트롤에 맞춰 openpilot 주행 보조를 시작하거나 해제합니다."),
      ("CruiseStateControl", "Cruise State Controls",
       "When openpilot controls acceleration and braking, it also turns cruise control on or off and adjusts the set speed.",
       "openpilot이 가속과 제동을 제어할 때 크루즈를 켜거나 끄고 설정 속도도 조절합니다."),
      ("IsHda2", "CANFD HDA2",
       "Use HDA2 steering messages on CANFD vehicles and detect cut-ins with the corner radars.",
       "CANFD 차량에서 HDA2 조향 메시지를 사용하고 코너 레이더로 끼어드는 차량을 감지합니다."),
      ("CameraSccEnable", "CameraSCC",
       "Let openpilot control acceleration and braking with the harness connected to the HDA1 camera or HDA2 ADAS module.",
       "하네스를 HDA1 카메라 또는 HDA2 ADAS 모듈에 연결한 차량에서 openpilot이 가속과 제동을 제어합니다."),
      ("RadarTrackEnable", "Radar Track",
       "Use radar tracks to detect vehicles ahead. When openpilot controls acceleration and braking, this may disable automatic emergency braking (AEB).",
       "레이더 추적 정보로 앞차를 감지합니다. openpilot이 가속과 제동을 제어할 때 자동 긴급 제동(AEB)이 비활성화될 수 있습니다."),
      ("AlphaLongitudinalEnabled", "Alpha Longitudinal",
       "Use experimental openpilot acceleration and braking on supported vehicles. This may disable automatic emergency braking (AEB).",
       "지원 차량에서 openpilot의 실험적 가속·제동 제어를 사용합니다. 자동 긴급 제동(AEB)이 비활성화될 수 있습니다."),
    ),
    "Hardware": (
      ("CabinCameraHardwareMissing", "Cabin Camera Hardware Missing",
       "Use only if the cabin camera is missing or faulty. This turns off camera-based driver monitoring.",
       "실내 카메라가 없거나 고장 난 경우에만 사용하세요. 카메라를 이용한 운전자 모니터링이 중단됩니다."),
      ("LanguageSetting", "Language (en/ko)",
       "Turn off for English or on for Korean in toggle descriptions and Camera, Drives and Logs buttons. Toggle names stay in English.",
       "끄면 토글 설명과 카메라·주행영상·로그 버튼이 영어로, 켜면 한국어로 표시됩니다. 토글 이름은 항상 영어입니다."),
    ),
    "Cluster": (
      ("ClusterEnable", "Cluster",
       "Show the driving view on an external display via USB or Orange Pi HDMI.",
       "USB 또는 Orange Pi HDMI를 통해 외부 디스플레이에 주행 화면을 표시합니다."),
      ("ClusterShowTbt", "TBT Guidance Display",
       "Show the current maneuver, next maneuver and remaining distance on the Orange Pi HDMI display.",
       "Orange Pi HDMI 화면에 현재 안내, 다음 안내와 남은 거리를 표시합니다."),
    ),
    "Navigation": (
      ("NavigationEnabled", "Navigation",
       "Show Navdy or comma connect directions. Reboot to build N16 on Chestnut from the bundled ONNX. Later boots reuse the verified model.",
       "Navdy 또는 comma connect 경로를 표시합니다. 재부팅 시 Chestnut에서 동봉된 ONNX로 N16을 빌드하고, 이후에는 검증된 모델을 재사용합니다."),
      ("NavModelEnabled", "NOO · N16",
       "Pass route guidance to the loaded N16 model. Turning off stops route input and ATC.",
       "불러온 N16 모델에 경로 안내를 전달합니다. 끄면 경로 입력과 ATC가 중단됩니다."),
      ("CanfdBlinkerControl", "CANFD SPAS Blinkers",
       "Control turn signals during lane changes on supported vehicles. Changes take effect the next time you start the vehicle.",
       "지원 차량에서 차로 변경 시 방향지시등을 제어합니다. 다음 시동부터 적용됩니다."),
      ("CanfdBlinkerSync", "Panda SPAS Sync (Experimental)",
       "IONIQ 5 PE Camera SCC only. Requires CANFD SPAS Blinkers and compatible Panda firmware. Bench test before use. Applies at next start.",
       "아이오닉 5 PE Camera SCC 전용입니다. CANFD SPAS Blinkers와 호환 Panda 펌웨어가 필요합니다. 벤치 검증 후 사용하세요. 다음 시동부터 적용됩니다."),
      ("AutoTurnControl", "Auto Turn Control",
       "Request left or right turns and rightward lane changes along the route. Requires NOO, Navdy, a map and CANFD SPAS Blinkers. Applies immediately.",
       "경로에 따라 좌·우회전과 우측 차로 변경을 요청합니다. NOO, Navdy, 지도와 CANFD SPAS Blinkers가 필요합니다. 변경은 즉시 적용됩니다."),
    ),
  }))


SETTINGS = SettingsConfig()


@dataclass(frozen=True, slots=True)
class CameraConfig:
  options: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({"ROAD": "road", "DRIVER": "driver", "WIDE": "wideRoad"}))
  stream_path: str = '/api/camera/stream'
  webrtcd_url: str = 'http://127.0.0.1:5001'
  start_timeout_s: float = 10.0
  schema_timeout_s: int = 1
  schema_poll_interval_s: float = 0.1
  request_timeout_s: tuple[int, int] = (2, 35)  # webrtcd bounds answer creation at 30 seconds.
  max_sdp_size: int = 128 * 1024
  json_overhead_bytes: int = 1024
  stop_javascript: str = '''
  if (window.dashboardCameraSession) {
    window.dashboardCameraSession.stop();
    window.dashboardCameraSession = null;
  }
  document.querySelectorAll('[id^="dashboard-camera-"][id$="-status"]').forEach(status => {
    status.innerText = 'Stopped';
    status.dataset.state = 'idle';
  });
'''


CAMERA = CameraConfig()


@dataclass(frozen=True, slots=True)
class CommandConfig:
  max_output_chars: int = 100_000
  read_chunk_bytes: int = 4096
  terminate_timeout_s: int = 3


COMMAND = CommandConfig()


@dataclass(frozen=True, slots=True)
class LogsConfig:
  directory: Path = Path('/data/log')
  preview_bytes: int = 256 * 1024
  driving_debug: str = 'Driving Debug'
  terminal_interval_s: float = 1.0
  tmux_timeout_s: int = 5
  tmux_preview_lines: int = 100
  tmux_save_lines: int = 500

  @property
  def tmux_path(self) -> Path:
    return self.directory / 'tmux_console.log'

  @property
  def files(self) -> Mapping[str, Path]:
    return MappingProxyType({
      "CAN Missing": self.directory / 'can_missing.log',
      "CAN Timeout": self.directory / 'can_timeout.log',
      "Tmux Error": self.directory / 'tmux_error.log',
      "Tmux Console": self.tmux_path,
    })


LOGS = LogsConfig()


@dataclass(frozen=True, slots=True)
class DeviceConfig:
  image_url: str
  metrics_interval_s: float = 1.0
  mount_interval_s: float = 0.1
  mount_ready_timeout_ns: int = 5_000_000_000
  mount_target_tolerance_deg: float = 0.3
  pose_visual_gain: float = 4.0
  pose_visual_limit_deg: float = 28.0
  mount_idle_status: str = '시동을 켜고 정차한 뒤, 장치를 움직이기 전에 기준을 잡으세요.'
  elevated_cpu_percent: int = 70
  high_cpu_percent: int = 90


CAMERA_STREAM_LOCK = asyncio.Lock()
CLUSTER_ACTIONS = ClusterActions()
DRIVE_VIDEOS = DriveVideoLibrary(PATHS.realdata, PATHS.video_cache)
app.include_router(create_drive_video_router(DRIVE_VIDEOS))
# The angled comma four product image from https://www.comma.ai/media.
DEVICE = DeviceConfig(image_url=app.add_static_file(
  local_file=Path(__file__).resolve().parents[2] / 'assets' / 'images' / 'comma-four-angled.webp',
  url_path='/assets/comma-four-angled.webp',
))


async def _read_request_body(request: Request, limit: int) -> bytearray | None:
  body = bytearray()
  async for chunk in request.stream():
    if len(body) + len(chunk) > limit:
      return None
    body.extend(chunk)
  return body


@app.get(ACTION.path)
async def cluster_action_status(request: Request):
  client_address = request.client
  peer = client_address.host if client_address is not None else None
  try:
    return JSONResponse(CLUSTER_ACTIONS.status(peer, get_connected_pi_ip()))
  except PermissionError:
    return JSONResponse({'error': 'connected_pi_required'}, status_code=403)


@app.post(ACTION.path)
async def cluster_action_submit(request: Request):
  client_address = request.client
  peer = client_address.host if client_address is not None else None
  try:
    body = await _read_request_body(request, SERVER.max_action_bytes)
    if body is None:
      return JSONResponse({'error': 'request_too_large'}, status_code=413)
    payload = json.loads(body)
    if not isinstance(payload, dict) or set(payload) != {'action', 'request_id'}:
      raise ValueError('Invalid action request')
    result = CLUSTER_ACTIONS.submit(payload['action'], peer, payload['request_id'], get_connected_pi_ip())
    return JSONResponse(result, status_code=202)
  except PermissionError:
    return JSONResponse({'error': 'connected_pi_required'}, status_code=403)
  except (ValueError, TypeError, UnicodeError):
    return JSONResponse({'error': 'invalid_action'}, status_code=400)
  except RuntimeError:
    return JSONResponse({'error': 'busy'}, status_code=409)


def _request_camera_stream(cameras: list[str], sdp: str) -> tuple[int, dict]:
  """Signal through loopback; manager owns the offroad camera processes."""
  if params.get_bool('IsOffroad'):
    params.put_bool('IsLiveStreaming', True)
  deadline = time.monotonic() + CAMERA.start_timeout_s
  # Loopback signaling must not be sent through an HTTP_PROXY from the environment.
  with requests.Session() as session:
    session.trust_env = False
    while True:
      try:
        if session.get(f'{CAMERA.webrtcd_url}/schema', timeout=CAMERA.schema_timeout_s).ok:
          break
      except requests.RequestException:
        pass
      if time.monotonic() >= deadline:
        return 503, {'error': 'Camera streaming service did not start. Try again after checking device status.'}
      time.sleep(CAMERA.schema_poll_interval_s)
    try:
      response = session.post(f'{CAMERA.webrtcd_url}/stream', json={
        'sdp': sdp, 'cameras': cameras, 'enabled': True,
        'bridge_services_in': [], 'bridge_services_out': [],
      }, timeout=CAMERA.request_timeout_s)
      if not response.ok:
        return 502, {'error': f'Camera stream negotiation failed (service HTTP {response.status_code}).'}
      answer = response.json()
      if not isinstance(answer, dict) or answer.get('type') != 'answer' or not isinstance(answer.get('sdp'), str) or not answer['sdp']:
        return 502, {'error': 'Camera streaming service returned an invalid answer.'}
      return 200, {'sdp': answer['sdp'], 'type': 'answer'}
    except requests.Timeout:
      return 504, {'error': 'Camera stream negotiation timed out.'}
    except (requests.RequestException, ValueError):
      return 502, {'error': 'Camera streaming service could not complete negotiation.'}


@app.post(CAMERA.stream_path)
async def camera_stream(request: Request):
  """Same-origin video-only proxy; never expose webrtcd's control bridge."""
  raw = await _read_request_body(request, CAMERA.max_sdp_size + CAMERA.json_overhead_bytes)
  if raw is None:
    return JSONResponse({'error': 'Camera request is too large.'}, status_code=413)
  try:
    body = json.loads(raw)
  except (ValueError, UnicodeDecodeError):
    return JSONResponse({'error': 'Invalid camera request.'}, status_code=400)
  cameras = body.get('cameras') if isinstance(body, dict) else None
  if (not isinstance(cameras, list) or not 1 <= len(cameras) <= len(CAMERA.options)
      or any(camera not in CAMERA.options.values() for camera in cameras)
      or len(set(cameras)) != len(cameras)
      or not isinstance(body.get('sdp'), str) or not body['sdp'].startswith('v=0')
      or len(body['sdp']) > CAMERA.max_sdp_size):
    return JSONResponse({'error': 'Provide valid cameras and a video offer.'}, status_code=400)
  # Serialize restarts so an earlier slow startup cannot replace the new session.
  async with CAMERA_STREAM_LOCK:
    if await request.is_disconnected():
      return JSONResponse({'error': 'Camera viewer disconnected.'}, status_code=499)
    status, answer = await asyncio.to_thread(_request_camera_stream, cameras, body['sdp'])
  return JSONResponse(answer, status_code=status)

def _dashboard_port_available() -> bool:
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
      sock.bind((SERVER.host, SERVER.port))
    except OSError as bind_error:
      if bind_error.errno != errno.EADDRINUSE:
        raise
      return False
  return True

def _is_dashboard_process(process: Path) -> bool:
  argv = (process / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
  if len(argv) < 2 or not re.fullmatch(rb'python(?:\d+(?:\.\d+)*)?', os.path.basename(argv[0])):
    return False
  if argv[1] == b'-m' and len(argv) > 2 and argv[2] in (b'openpilot.selfdrive.addon.dashboard', b'openpilot.selfdrive.addon.dashboard.dashboard'):
    return True
  script = Path(os.fsdecode(argv[1]))
  return script.name == 'dashboard.py' and (process / 'cwd' / script).resolve() == Path(__file__).resolve()


def _prepare_dashboard_port(proc_root: Path = Path('/proc')):
  """Reclaim a stale Linux listener before starting NiceGUI."""
  if _dashboard_port_available():
    return

  print(f"[dashboard] Checking listener on port {SERVER.port}.", flush=True)
  # Resolve listening socket inodes through /proc without requiring fuser/lsof.
  inodes = set()
  for table in (proc_root / 'net/tcp', proc_root / 'net/tcp6'):
    if not table.exists():
      continue
    for line in table.read_text().splitlines()[1:]:
      fields = line.split()
      if fields[3] == '0A' and int(fields[1].rsplit(':', 1)[1], 16) == SERVER.port:
        inodes.add(f'socket:[{fields[9]}]')

  if inodes:
    for process in proc_root.iterdir():
      if not process.name.isdigit() or int(process.name) == os.getpid():
        continue
      try:
        for fd in (process / 'fd').iterdir():
          try:
            owns_port = os.readlink(fd) in inodes
          except OSError:
            continue
          if owns_port:
            if not _is_dashboard_process(process):
              raise RuntimeError(f"[dashboard] Port {SERVER.port} is in use by PID {process.name}.")
            print(f"[dashboard] Stopping previous dashboard PID {process.name}.", flush=True)
            os.kill(int(process.name), signal.SIGKILL)
            break
      except (FileNotFoundError, ProcessLookupError, PermissionError):
        # Processes can exit during inspection; inaccessible listeners are
        # reported by the final bind check below.
        continue

  deadline = time.monotonic() + SERVER.port_release_timeout_s
  while not _dashboard_port_available():
    if time.monotonic() >= deadline:
      raise RuntimeError(f"[dashboard] Cannot release port {SERVER.port}; check the listener's process permissions.")
    time.sleep(SERVER.port_poll_interval_s)
  print(f"[dashboard] Port {SERVER.port} released; starting dashboard.", flush=True)

class _ParamsBackend(Protocol):
  def get(self, key: str, /) -> object: ...
  def get_bool(self, key: str, /) -> bool: ...
  def put(self, key: str, value: str, /, block: bool = False) -> None: ...
  def put_bool(self, key: str, value: bool, /, block: bool = False) -> None: ...
  def remove(self, key: str, /) -> None: ...


class MockParams(_ParamsBackend):
  """Synchronous in-memory settings for PCs without openpilot's native Params."""

  def __init__(self):
    self.data: dict[str, object] = {}

  def get(self, key: str) -> object:
    return self.data.get(key)

  def get_bool(self, key: str) -> bool:
    return bool(self.data.get(key, False))

  def put(self, key: str, value: str, block: bool = False) -> None:
    _ = block  # Memory writes complete immediately.
    self.data[key] = value

  def put_bool(self, key: str, value: bool, block: bool = False) -> None:
    _ = block
    self.data[key] = value

  def remove(self, key: str) -> None:
    self.data.pop(key, None)


def _create_params() -> _ParamsBackend:
  try:
    from openpilot.common.params import Params
    return Params()
  except ImportError:
    return MockParams()


params: _ParamsBackend = _create_params()
MAP_JOB = MapJob()

def get_list_from_file(path: str | Path) -> list[str]:
  try:
    return [line.strip() for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]
  except FileNotFoundError:
    return []


def get_param_text(key: str, default: str = "") -> str:
  value = params.get(key)
  if isinstance(value, bytes):
    value = value.decode('utf-8', errors='replace')
  return str(value) if value else default


def _is_korean() -> bool:
  return get_param_text("LanguageSetting", "en").removeprefix("main_") == "ko"


@binding.bindable_dataclass
class DashboardLanguage:
  korean: bool = field(default_factory=_is_korean)

  def button(self, en: str, ko: str, on_click: Callable, css_class: str):
    button = ui.button(color=None).classes(f'custom-btn {css_class}')
    button.bind_text_from(self, 'korean', lambda korean: ko if korean else en)
    return button.on_click(on_click)


def _select_manufacturer(manufacturer: str | None):
  directory = Path(PATHS.params)
  if manufacturer is None:
    cars = sorted({car for filename in SETTINGS.manufacturer_lists.values() for car in get_list_from_file(directory / filename)})
  else:
    path = directory / SETTINGS.manufacturer_lists[manufacturer]
    cars = get_list_from_file(path)
    if not cars:
      raise ValueError(f"{manufacturer} 차종 목록이 없거나 비어 있습니다.")

  if cars:
    with TemporaryDirectory(dir=directory) as staging:
      car_list = Path(staging) / 'CarList'
      car_list.write_text(''.join(f'{car}\n' for car in cars), encoding='utf-8')
      car_list.replace(directory / 'CarList')
  if manufacturer is None or get_param_text("SelectedCar") not in cars:
    params.remove("SelectedCar")
  if manufacturer is None:
    params.remove("SelectedManufacturer")
  else:
    params.put("SelectedManufacturer", manufacturer, block=True)


def _parse_commit_compare(output: str) -> tuple[str, str, str] | None:
  match = re.fullmatch(r'"([0-9a-f]{7,40})"\s+(==|!=)\s+"([0-9a-f]{7,40})"', output.strip())
  if match is None:
    return None
  local_commit, operator, remote_commit = match.groups()
  if (local_commit == remote_commit) != (operator == "=="):
    return None
  return local_commit, operator, remote_commit


def get_orange_pi_status_text(*, korean: bool) -> str:
  if not params.get_bool("ClusterEnable") or get_param_text("ClusterDisplayTransport", "usb") != "network":
    return ("Cluster를 켜고 Network 모드를 선택하면 Orange Pi의 IP 주소를 확인할 수 있습니다." if korean else
            "Turn on Cluster and select Network to see the Orange Pi IP address.")
  ip = get_connected_pi_ip()
  if not ip:
    return "Orange Pi 연결 대기 중" if korean else "Waiting for Orange Pi to connect"
  return f"Orange Pi 연결됨 · IP: {ip}" if korean else f"Orange Pi connected · IP: {ip}"


def _script_command(path: str, args: list[str] | None = None) -> list[str]:
  interpreter = "bash" if Path(path).suffix == '.sh' else sys.executable
  return [interpreter, path, *(args or [])]


def _subprocess_env() -> dict[str, str]:
  env = os.environ.copy()
  env.pop('TMUX', None)
  env.pop('TMUX_PANE', None)
  return env


async def _run_command(command: list[str], on_output: Callable[[str], None] | None = None) -> tuple[int, str]:
  """Read both output streams without blocking the UI or sharing temporary files."""
  process = await asyncio.create_subprocess_exec(
    *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    start_new_session=True, env=_subprocess_env(),
  )
  output = ""
  decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
  try:
    stdout = process.stdout
    if stdout is None:
      raise RuntimeError('Command output pipe was not created')
    while chunk := await stdout.read(COMMAND.read_chunk_bytes):
      output = (output + decoder.decode(chunk))[-COMMAND.max_output_chars:]
      if on_output is not None:
        on_output(output)
    output = (output + decoder.decode(b'', final=True))[-COMMAND.max_output_chars:]
    return await process.wait(), output
  finally:
    if process.returncode is None:
      try:
        process.terminate()
      except ProcessLookupError:
        pass
      try:
        await asyncio.wait_for(process.wait(), timeout=COMMAND.terminate_timeout_s)
      except TimeoutError:
        try:
          process.kill()
        except ProcessLookupError:
          pass
        await process.wait()


def _get_error_summary(output: str) -> str:
  """Prefer command errors over progress meters and wrapper messages."""
  lines = [line.strip() for line in output.replace('\r', '\n').splitlines() if line.strip()]
  if not lines:
    return "Unknown error"
  command_errors = [line for line in lines if line.lower().startswith(('curl:', 'fatal:', 'error:', 'ssh:'))]
  return (command_errors[-1] if command_errors else lines[-1])[:300]


def _get_log_upload_warning(path: str, output: str) -> str | None:
  if Path(path).name != 'log_upload.sh':
    return None
  prefixes = ('CLUSTER_PI_LOG_WARNING:', 'CLUSTER_LOG_WARNING:')
  warnings = [line.strip().split(':', 1)[1].strip() for line in output.splitlines() if line.strip().startswith(prefixes)]
  return '; '.join(dict.fromkeys(warnings))[:600] if warnings else None


async def run_script_async(name: str, path: str, args: list[str] | None = None, show_modal: bool = False,
                           on_error: Callable[[str], None] | None = None) -> int:
  command = _script_command(path, args)
  if not show_modal:
    ui.notify(f"[{name}] 진행 중...", type='info', position='top')
    try:
      return_code, output = await _run_command(command)
      if return_code == 0:
        warning = _get_log_upload_warning(path, output)
        if warning:
          ui.notify(f"[{name}] {warning}", type='warning', position='top')
        else:
          ui.notify(f"[{name}] 완료", type='positive', position='top')
      else:
        error = _get_error_summary(output)
        if on_error is not None:
          on_error(error)
        ui.notify(f"[{name}] 에러: {error}", type='negative', position='top')
      return return_code
    except Exception as script_error:
      if on_error is not None:
        on_error(str(script_error) or type(script_error).__name__)
      ui.notify(f"[{name}] 실행 실패: {script_error}", type='negative', position='top')
      return 1

  with ui.dialog().classes('command-dialog') as dialog, ui.card().classes('command-card'):
    with ui.row().classes('command-header'):
      ui.label(f'실행 중: {name}').classes('command-title')
      close_btn = ui.button(icon='close', on_click=dialog.close, color=None).props('flat round dense').classes('btn-close hidden')
    log_container = ui.html().classes('command-output')

  dialog.on_value_change(lambda event: dialog.delete() if not event.value else None)
  converter = Ansi2HTMLConverter(inline=True, dark_bg=True)
  viewer_id = f'modalLogViewer-{dialog.id}'
  header = f"🚀 [{datetime.now().strftime('%H:%M:%S')}] {name} 작업을 시작합니다...\n\n"

  def render_output(text: str):
    nonlocal output
    output = text
    if dialog.is_deleted:
      return
    log_container.content = (
      f'<div class="log-viewer" id="{viewer_id}">'
      + f'{converter.convert(header + output, full=False)}</div>'
    )
    _ = ui.run_javascript(f'var v=document.getElementById("{viewer_id}");if(v)v.scrollTop=v.scrollHeight;')

  output = ""
  render_output(output)
  dialog.value = True
  try:
    return_code, output = await _run_command(command, render_output)
    if return_code == 0:
      warning = _get_log_upload_warning(path, output)
      if warning:
        output += f"\n⚠️ [{datetime.now().strftime('%H:%M:%S')}] {warning}\n"
      else:
        # gitpull.sh starts the update in tmux and owns the restart sequence.
        message = "tmux에서 업데이트를 시작했습니다." if Path(path).name == "gitpull.sh" else "성공적으로 완료되었습니다."
        output += f"\n✅ [{datetime.now().strftime('%H:%M:%S')}] {message}\n"
    else:
      if on_error is not None:
        on_error(_get_error_summary(output))
      output += f"\n❌ 오류가 발생하여 중단되었습니다. (Exit Code: {return_code})\n"
    return return_code
  except Exception as modal_error:
    if on_error is not None:
      on_error(str(modal_error) or type(modal_error).__name__)
    output += f"\n❌ 실행 실패: {modal_error}\n"
    return 1
  finally:
    if not dialog.is_deleted:
      close_btn.classes(remove='hidden')
      render_output(output + "\n[ 우측 상단의 'X' 버튼을 누르거나 창 바깥을 클릭하여 닫아주세요. ]")

def reset_calibration():
  for p in ["CalibrationParams", "LiveTorqueParameters", "LiveParametersV2", "LiveDelay"]:
    params.remove(p)
  params.put_bool("OnroadCycleRequested", True, block=True)
  ui.notify("캘리브레이션 초기화 요청 완료!", type='positive', position='top')


def _read_device_position() -> tuple[float, float] | None:
  try:
    raw = params.get('CalibrationParams')
  except OSError:
    return None
  if not isinstance(raw, bytes) or not raw:
    return None

  try:
    from capnp import KjException
    from openpilot.cereal import log
  except ImportError:
    return None

  try:
    with log.Event.from_bytes(raw) as event:
      if not event.valid or event.which() != 'extrinsicsCalibration':
        return None
      calibration = event.extrinsicsCalibration
      if calibration.calStatus != log.ExtrinsicsCalibration.Status.calibrated or len(calibration.rpyCalib) != 3:
        return None
      roll, pitch, yaw = calibration.rpyCalib
  except (KjException, ValueError):
    return None

  if not all(math.isfinite(value) for value in (roll, pitch, yaw)):
    return None
  return math.degrees(pitch), math.degrees(yaw)


async def get_tmux_capture(lines: int = LOGS.tmux_preview_lines) -> str:
  resize = ["tmux", "resize-window", "-t", "0", "-x", "250", "-y", "100"]
  capture = ["tmux", "capture-pane", "-pe", "-t", "0", "-S", f"-{lines}"]
  for command in (resize, capture):
    return_code, output = await asyncio.wait_for(_run_command(command), timeout=LOGS.tmux_timeout_s)
    if return_code:
      raise RuntimeError(_get_error_summary(output))
  return output


async def save_tmux_log() -> Path:
  content = await get_tmux_capture(lines=LOGS.tmux_save_lines)
  await asyncio.to_thread(LOGS.tmux_path.write_text, content, encoding='utf-8')
  return LOGS.tmux_path


@dataclass
class Route:
  name: str
  paths: list[Path] = field(default_factory=list)
  modified: float = 0.0


def route_upload_detail(output: bytes, korean: bool) -> str:
  # Only the fixed result record can be shown to clients. Never forward curl stderr or remote paths.
  match = ROUTE_LOG.result_pattern.search(output.decode("utf-8", errors="replace"))
  if not match:
    return ''
  uploaded, failed, skipped, issue, segment, status = match.groups()
  counts = (f'전송 {uploaded}건, 실패 {failed}건, 제외 {skipped}건' if korean else
            f'{uploaded} uploaded, {failed} failed, {skipped} skipped')
  if issue == 'none':
    return counts
  reason = {
    'recording': ('기록 중', 'still recording'), 'missing': ('기록 없음', 'missing files'),
    'missing_rlog': ('rlog 없음', 'missing rlog'), 'missing_qlog': ('qlog 없음', 'missing qlog'),
    'changed': ('기록 변경', 'recording changed'), 'transfer': (f'전송 실패 (curl {status})', f'transfer failed (curl {status})'),
  }[issue][0 if korean else 1]
  if segment == 'unknown':
    return f'{counts} · {reason}'
  where = f'{segment}번 구간' if korean else f'segment {segment}'
  return f'{counts} · {where} {reason}'


def get_routes(root: Path) -> list[Route]:
  routes: dict[str, Route] = {}
  try:
    entries = list(root.iterdir())
  except FileNotFoundError:
    return []
  for entry in entries:
    route_name, _, segment = entry.name.rpartition('--')
    if '--' not in route_name or not segment.isdecimal():
      continue
    try:
      if not entry.is_dir():
        continue
      modified = entry.stat().st_mtime
    except FileNotFoundError:
      continue  # loggerd/deleter may remove a segment while the page is loading.
    route = routes.setdefault(route_name, Route(route_name))
    route.paths.append(entry)
    route.modified = max(route.modified, modified)
  for route in routes.values():
    route.paths.sort(key=lambda path: int(path.name.rsplit('--', 1)[1]))
  return sorted(routes.values(), key=lambda candidate: candidate.modified, reverse=True)


def apply_styles():
  ui.add_css(Path(__file__).with_name('dashboard_styles.css'))
  ui.add_css(Path(__file__).with_name('button_styles.css'))


# ── 탭별 렌더링 함수들 ─────────────────────────────────────

def render_status_card(title: str, value: str, icon: str, card_class: str):
  ui.html(
    f'<div class="pill-card {card_class}"><div class="pill-card-icon">{icon}</div>'
    + f'<div class="pill-card-text">{title}<div class="pill-card-value">{html_lib.escape(value)}</div></div></div>'
  )

@dataclass
class _CommitCheckState:
  running: bool = False
  failed: bool = False
  error: str = ""


def render_tab_functions():
  client = ui.context.client
  commit_state = _CommitCheckState()

  @ui.refreshable
  def functions_content():
    with ui.column().classes('functions-panel'):
      with ui.element('div').classes('functions-grid'):
        m_opts = [SETTINGS.no_selection, *SETTINGS.manufacturer_lists]
        c_m = get_param_text("SelectedManufacturer", m_opts[0])
        if c_m not in m_opts:
          c_m = m_opts[0]

        def on_m_change(event):
          try:
            _select_manufacturer(None if event.value == SETTINGS.no_selection else event.value)
          except (OSError, ValueError) as e:
            ui.notify(f"제조사 변경 실패: {e}", type='negative', position='top')
          _ = functions_content.refresh()

        ui.select(m_opts, value=c_m, label='🌐 Manufacturer', on_change=on_m_change).classes('dashboard-select')

        c_opts = [SETTINGS.no_selection, *get_list_from_file(f"{PATHS.params}/CarList")]
        c_c = get_param_text("SelectedCar", c_opts[0])
        if c_c not in c_opts:
          c_c = c_opts[0]
        def on_c_change(event):
          if event.value == SETTINGS.no_selection:
            params.remove("SelectedCar")
          elif event.value in get_list_from_file(f"{PATHS.params}/CarList"):
            params.put("SelectedCar", event.value, block=True)
          else:
            ui.notify("현재 제조사의 차종 목록에서 다시 선택해주세요.", type='warning', position='top')
          _ = functions_content.refresh()
        ui.select(c_opts, value=c_c, label='🚗 Car Model', on_change=on_c_change).classes('dashboard-select')

        b_opts = [SETTINGS.no_selection, *get_list_from_file(f"{PATHS.params}/GitBranchList")]
        c_b = get_param_text("SelectedBranch", b_opts[0])
        if c_b not in b_opts:
          c_b = b_opts[0]
        def on_b_change(event):
          if event.value != SETTINGS.no_selection:
            params.put("SelectedBranch", event.value, block=True)
          else:
            params.remove("SelectedBranch")
          _ = functions_content.refresh()
        ui.select(b_opts, value=c_b, label='🌿 Git Branch', on_change=on_b_change).classes('dashboard-select')

      commit_output = get_param_text("CommitCompare")
      comparison = _parse_commit_compare(commit_output)
      if commit_state.running:
        commit_info, card_cls, icon = "Checking...", "card-warning", "🔍"
      elif commit_state.failed:
        commit_info = f"Check failed. {commit_state.error or 'Try again.'}"
        card_cls, icon = "card-danger", "❌"
      elif comparison is not None:
        local_commit, operator, remote_commit = comparison
        commit_info = f'"{local_commit[:7]}" {operator} "{remote_commit[:7]}"'
        card_cls, icon = ("card-success", "✅") if operator == "==" else ("card-danger", "⚠️")
      elif commit_output:
        commit_info, card_cls, icon = "Invalid comparison. Check again.", "card-danger", "❌"
      else:
        commit_info, card_cls, icon = "Check required", "card-warning", "🔍"

      with ui.element('div').classes('functions-grid update-actions'):
        async def do_check_updates():
          if commit_state.running:
            return
          commit_state.running = True
          commit_state.failed = True
          commit_state.error = ""
          _ = functions_content.refresh()

          def record_error(message: str):
            commit_state.error = message

          try:
            # Refresh deletes the clicked button's slot; notifications need a stable parent.
            with client:
              return_code = await run_script_async("Commit Check", f"{PATHS.scripts}/commit_compare.sh", on_error=record_error)
              comparison_result = _parse_commit_compare(get_param_text("CommitCompare"))
              commit_state.failed = return_code != 0 or comparison_result is None
              if return_code != 0 and not commit_state.error:
                commit_state.error = f"Update check exited with code {return_code}."
              if return_code == 0 and comparison_result is None:
                commit_state.error = "비교 결과를 읽을 수 없습니다. 다시 확인해주세요."
                ui.notify("[Commit Check] 비교 결과가 올바르지 않습니다. 다시 확인해주세요.", type='negative', position='top')
          finally:
            commit_state.running = False
            _ = functions_content.refresh()

        check_button = ui.button('CHECK UPDATES', on_click=do_check_updates, color=None).classes('custom-btn btn-check')
        if commit_state.running:
          check_button.disable()

        render_status_card("UPDATE STATUS", commit_info, icon, card_cls)

      if comparison is not None and comparison[1] == "!=" and not commit_state.running and not commit_state.failed:
        with ui.element('div').classes('functions-grid update-actions'):
          async def do_git_pull():
            current_comparison = _parse_commit_compare(get_param_text("CommitCompare"))
            if commit_state.running or commit_state.failed or current_comparison is None or current_comparison[1] != "!=":
              ui.notify("커밋 상태를 다시 확인한 뒤 업데이트해주세요.", type='warning', position='top')
              _ = functions_content.refresh()
              return
            await run_script_async("Git Pull", f"{PATHS.scripts}/gitpull.sh", show_modal=True)
            _ = functions_content.refresh()

          ui.button('GIT PULL NOW', on_click=do_git_pull, color=None).classes('custom-btn btn-pull')
          render_status_card("NEW UPDATE AVAILABLE", "Please pull the latest changes.", "⚠️", "card-warning")

      with ui.element('div').classes('functions-grid power-actions'):
        async def do_restart():
          await run_script_async("Restart", f"{PATHS.scripts}/restart.sh")

        ui.button('RESTART', on_click=do_restart, color=None).classes('custom-btn btn-restart')
        ui.button('REBOOT', on_click=lambda: subprocess.Popen(["sudo", "reboot"], start_new_session=True), color=None).classes('custom-btn btn-reboot')

  functions_content()

def _device_angle_labels(position: tuple[float, float] | None) -> tuple[str, str]:
  if position is None:
    return '—', '—'
  pitch, yaw = (round(angle, 1) for angle in position)
  pitch_direction = ' 아래' if pitch > 0 else ' 위' if pitch < 0 else ''
  yaw_direction = ' 왼쪽' if yaw > 0 else ' 오른쪽' if yaw < 0 else ''
  return f'{abs(pitch):.1f}°{pitch_direction}', f'{abs(yaw):.1f}°{yaw_direction}'


def _device_position_html(position: tuple[float, float] | None, *, live: bool = False, relative: bool = False) -> str:
  camera = ''
  pitch_text, yaw_text = _device_angle_labels(position)
  pitch_turn = yaw_turn = ''
  pitch_adjustment = yaw_adjustment = ''
  reference_label = '정면 기준'
  measured_label = '저장된 자세'
  status = '표시할 보정 각도가 없습니다.'
  aligned = live and not relative and position is not None and all(abs(a) <= DEVICE.mount_target_tolerance_deg for a in position)
  pitch_range = '<span class="device-position-range" title="권장 장착 범위">위 5° / 아래 9° 이내</span>'
  yaw_range = '<span class="device-position-range" title="권장 장착 범위">좌우 4° 이내</span>'
  if relative:
    pitch_range = yaw_range = ''
    reference_label = '시작 자세'
    measured_label = '현재 변화량'
    status = '시작 자세 대비 변화량 · 저장된 보정값이 있어야 목표 방향을 안내할 수 있습니다.'
  elif live:
    reference_label = '목표 자세 (0° / 0°)'
    measured_label = '현재 장착 추정'
    status = (f'목표 자세에 근접했습니다. 두 축 모두 ±{DEVICE.mount_target_tolerance_deg}° 이내입니다.'
              if aligned else '보정값 + 센서 변화량 · 모형 기울기 확대')

  if position is not None:
    pitch, yaw = position
    # CSS uses screen coordinates. Amplify the displayed pose while keeping the readouts in real degrees.
    limit = DEVICE.pose_visual_limit_deg
    visual_pitch = max(-limit, min(limit, -DEVICE.pose_visual_gain * pitch))
    visual_yaw = max(-limit, min(limit, -DEVICE.pose_visual_gain * yaw))
    camera = f'''
      <img class="device-camera-posed" src="{DEVICE.image_url}" alt="" draggable="false"
           style="--pitch: {visual_pitch:.1f}deg; --yaw: {visual_yaw:.1f}deg">
    '''
    if not relative:
      pitch_adjustment = yaw_adjustment = '목표에 근접' if live else '기준 방향'
      threshold = DEVICE.mount_target_tolerance_deg if live else 0.0
      if abs(pitch) > threshold:
        direction, arrow, label = ('up', '↑', '위로') if pitch > 0 else ('down', '↓', '아래로')
        pitch_turn = f' data-turn="{direction}"'
        pitch_move = f'{abs(pitch):.1f}° 기울이세요.' if live else '기울이기'
        pitch_adjustment = f'<span>{arrow}</span> 기기를 {label} {pitch_move}'
      if abs(yaw) > threshold:
        direction, arrow, label = ('right', '→', '오른쪽으로') if yaw > 0 else ('left', '←', '왼쪽으로')
        yaw_turn = f' data-turn="{direction}"'
        yaw_move = f'{abs(yaw):.1f}° 돌리세요.' if live else '돌리기'
        yaw_adjustment = f'<span>{arrow}</span> 기기를 {label} {yaw_move}'
    if not live:
      status = '저장 보정값 기준 · 모형 기울기 확대 표시'

  return f'''
    <div class="device-position-grid{' device-position-aligned' if aligned else ''}">
      <div aria-hidden="true">
        <div class="device-orientation-scene">
          <div class="device-axis-line device-axis-line-yaw"></div>
          <div class="device-axis-line device-axis-line-pitch"></div>
          <img class="device-camera-guide" src="{DEVICE.image_url}" alt="" draggable="false">
          {camera}
          <div class="device-orbit device-orbit-yaw"{yaw_turn}></div>
          <div class="device-orbit device-orbit-pitch"{pitch_turn}></div>
          <span class="device-axis-tag device-axis-tag-yaw">YAW</span>
          <span class="device-axis-tag device-axis-tag-pitch">PITCH</span>
        </div>
        <div class="device-orientation-legend">
          <span><i></i>{reference_label}</span>
          <span><i class="measured"></i>{measured_label}</span>
        </div>
      </div>
      <div>
        <dl class="device-position-readings">
          <div class="device-reading-pitch">
            <dt>Pitch · 상하 회전 {pitch_range}</dt>
            <dd class="device-position-value">{pitch_text}</dd>
            <dd class="device-position-adjustment">{pitch_adjustment}</dd>
          </div>
          <div class="device-reading-yaw">
            <dt>Yaw · 좌우 회전 {yaw_range}</dt>
            <dd class="device-position-value">{yaw_text}</dd>
            <dd class="device-position-adjustment">{yaw_adjustment}</dd>
          </div>
        </dl>
        <p class="device-position-status">{status}</p>
      </div>
    </div>
  '''


@dataclass
class DeviceMountSession:
  stream: MountSensorStream
  estimator: MountAdjustment
  calibration: tuple[float, float] | None
  started_ns: int = field(default_factory=time.monotonic_ns)
  after_accel_ns: int = field(init=False)
  after_gyro_ns: int = field(init=False)
  has_reference: bool = False

  def __post_init__(self):
    self.after_accel_ns = self.after_gyro_ns = self.started_ns


def _device_cpu_html(usage: dict[int, float] | None) -> str:
  if usage is None:
    return '<div class="device-cpu-status">CPU 부하 데이터를 읽을 수 없습니다.</div>'
  if not usage:
    return '<div class="device-cpu-status">CPU 부하 측정 중…</div>'

  rows = []
  for core, percent in usage.items():
    load = 'high' if percent >= DEVICE.high_cpu_percent else 'elevated' if percent >= DEVICE.elevated_cpu_percent else 'normal'
    rows.append(f'''
      <div class="device-cpu-row">
        <span aria-hidden="true">CPU {core}</span>
        <div class="device-cpu-meter" role="meter" aria-label="CPU {core}"
             aria-valuemin="0" aria-valuemax="100" aria-valuenow="{percent:.1f}">
          <div class="device-cpu-fill" data-load="{load}" style="--cpu-usage: {percent:.1f}%"></div>
        </div>
        <span class="device-cpu-percent" aria-hidden="true">{percent:.1f}%</span>
      </div>''')
  return '<div class="device-cpu-grid">' + ''.join(rows) + '</div>'


def render_tab_device(tabs):
  client = ui.context.client
  lock = asyncio.Lock()
  view_generation = 0
  saved_position = None
  displayed_position = (None, False, False)
  mount = None
  pending_start = None
  cpu_stats = None

  def update_position(position, *, live=False, relative=False):
    nonlocal displayed_position
    if position is not None:
      position = round(position[0], 1), round(position[1], 1)
    if (position, live, relative) != displayed_position and not position_panel.is_deleted:
      position_panel.content = _device_position_html(position, live=live, relative=relative)
      displayed_position = position, live, relative

  def update_saved_position(position):
    nonlocal saved_position
    if position_panel.is_deleted:
      return
    saved_position = position
    if mount is None:
      update_position(position)
    elif mount.calibration is not None and position is None:
      finish_mount('저장된 보정값을 확인할 수 없어 조정을 종료했습니다. 기준을 다시 잡으세요.')

  def read_device_metrics(stats: LinuxSystemStats | None):
    position = _read_device_position()
    if sys.platform == 'linux':
      try:
        if stats is None:
          return position, LinuxSystemStats(), {}
        return position, stats, stats.cpu_usage_percent_by_core() or None
      except (OSError, ValueError):
        pass
    return position, None, None

  async def refresh_device():
    nonlocal cpu_stats
    if not timer.active or lock.locked():
      return
    generation = view_generation
    async with lock:
      position, stats, usage = await asyncio.to_thread(read_device_metrics, cpu_stats)
      if generation == view_generation and not cpu_panel.is_deleted:
        cpu_stats = stats
        cpu_panel.content = _device_cpu_html(usage)
        update_saved_position(position)

  def finish_mount(status=DEVICE.mount_idle_status):
    nonlocal mount, pending_start
    pending_start = None
    if mount is not None:
      mount = None
      live_timer.deactivate()
    if not position_panel.is_deleted:
      start_button.enable()
      stop_button.set_visibility(False)
      saved_row.set_visibility(False)
      mount_status.set_text(status)
      update_position(saved_position)

  async def start_mount():
    nonlocal mount, pending_start
    if not timer.active or position_panel.is_deleted or mount is not None or pending_start is not None:
      return
    # A stop, tab change or disconnect can cancel a start while the Params read is in flight.
    request = pending_start = object()
    start_button.disable()
    stop_button.set_visibility(True)
    mount_status.set_text('저장된 보정값을 확인하는 중입니다.')
    async with lock:
      if pending_start is not request:
        return
      calibration = await asyncio.to_thread(_read_device_position)
      if pending_start is not request or position_panel.is_deleted:
        return
      update_saved_position(calibration)
      try:
        stream = get_mount_sensor_stream()
      except (ImportError, OSError, RuntimeError):
        finish_mount('장착 조정용 센서를 열 수 없습니다.')
        return
      pending_start = None
      mount = DeviceMountSession(stream, MountAdjustment(), calibration)
      pitch, yaw = _device_angle_labels(calibration)
      saved_angles.set_text(f'Pitch {pitch} · Yaw {yaw}' if calibration is not None else '보정값 없음')
      saved_row.set_visibility(True)
      mount_status.set_text('기준 잡는 중 · 기기를 잠시 움직이지 마세요.')
      live_timer.activate()

  def refresh_mount():
    if mount is None or tabs.value != 'DEVICE':
      return
    try:
      samples = mount.stream.read(mount.after_accel_ns, mount.after_gyro_ns, started_ns=mount.started_ns)
      position = None
      if samples is not None:
        accel, gyro = samples
        if accel:
          mount.after_accel_ns = accel[-1][0]
        if gyro:
          mount.after_gyro_ns = gyro[-1][0]
        position = mount.estimator.update(accel, gyro)
    except RuntimeError as error:
      finish_mount(str(error))
      return
    except (ValueError, OSError):
      finish_mount('센서 입력이 끊겼거나 불안정합니다. 기준을 다시 잡으세요.')
      return

    if position is None:
      if mount.has_reference:
        finish_mount('차량 상태 또는 센서 입력이 끊겼습니다. 기준을 다시 잡으세요.')
      elif time.monotonic_ns() - mount.started_ns >= DEVICE.mount_ready_timeout_ns:
        finish_mount('기준 자세를 잡지 못했습니다. 시동과 정차 상태를 확인하고 기기를 잠시 고정하세요.')
      return

    if not mount.has_reference:
      mount.has_reference = True
      mount_status.set_text('조정 중 · Yaw는 시작 자세를 기준으로 추정하며 시간이 지나면 오차가 쌓일 수 있습니다.')
    pitch, yaw = position
    if mount.calibration is not None:
      start_pitch, start_yaw = mount.calibration
      pitch += start_pitch
      yaw = math.remainder(yaw + start_yaw, 360.0)
    update_position((pitch, yaw), live=True, relative=mount.calibration is None)

  async def reset_position():
    if not timer.active:
      return
    generation = view_generation
    async with lock:
      if not timer.active or generation != view_generation or position_panel.is_deleted:
        return
      try:
        engaged = params.get_bool('IsEngaged')
      except OSError:
        ui.notify('주행 보조 상태를 확인할 수 없습니다.', type='warning', position='top')
        return
      if engaged:
        ui.notify('주행 보조를 해제한 뒤 보정을 초기화하세요.', type='warning', position='top')
        return
      finish_mount()
      reset_calibration()
      update_saved_position(None)

  with ui.column().classes('device-panel'):
    with ui.column().classes('device-cpu-panel'):
      ui.label('CPU 코어별 부하').classes('section-title')
      cpu_panel = ui.html(_device_cpu_html({})).props('id="device-cpu"')
    with ui.column().classes('device-position-panel'):
      with ui.row().classes('device-panel-title'):
        ui.label('Device Position').classes('section-title')
        ui.button('RESET CALIBRATION', icon='restart_alt', on_click=reset_position, color=None).props('outline dense').classes('btn-calibration')
      with ui.row().classes('device-mount-controls'):
        ui.label('장착 조정 모드').classes('device-mount-label')
        start_button = ui.button('기준 잡기', icon='adjust', on_click=start_mount, color=None).props('dense').classes('btn-mount-start')
        stop_button = ui.button('조정 종료', on_click=lambda: finish_mount(), color=None).props('dense outline').classes('btn-mount-stop')
        stop_button.set_visibility(False)
        mount_status = ui.label(DEVICE.mount_idle_status).classes('device-mount-status').props('role=status')
      position_panel = ui.html(_device_position_html(None)).props('id="device-position"')
      with ui.row().classes('device-saved-position') as saved_row:
        ui.label('저장된 보정값').classes('device-saved-label')
        saved_angles = ui.label('Pitch — · Yaw —')
      saved_row.set_visibility(False)

  timer = ui.timer(DEVICE.metrics_interval_s, refresh_device, active=tabs.value == 'DEVICE' and client.has_socket_connection)
  live_timer = ui.timer(DEVICE.mount_interval_s, refresh_mount, active=False)

  def sync_device_activity():
    nonlocal cpu_stats, view_generation
    visible = tabs.value == 'DEVICE' and client.has_socket_connection
    if visible == timer.active:
      return
    if visible:
      timer.activate()
      return refresh_device()
    view_generation += 1
    timer.deactivate()
    cpu_stats = None
    cpu_panel.content = _device_cpu_html({})
    finish_mount()

  tabs.on_value_change(sync_device_activity)
  client.on_connect(sync_device_activity)
  client.on_disconnect(sync_device_activity)


def nav_preparation_text(korean):
  if not params.get_bool("NavigationEnabled"):
    return ""
  return "N16 · " + preparation_label(get_param_text("NavModelPrepState"), korean)


def _map_status_text(status: MapStatus, korean: bool) -> str:
  if status.state == "error":
    return SETTINGS.map_errors.get(status.error, ("Download failed.", "다운로드에 실패했습니다."))[int(korean)]
  if status.backup and status.state == "current":
    return "BBBike 지도 확인 완료 · 설치된 지도를 유지합니다." if korean else "Checked BBBike. Keeping the installed map."
  message = SETTINGS.map_status.get(status.state, ("", ""))[int(korean)].format(status.percent)
  return f"BBBike · {message}" if status.backup and message else message


def _render_offline_map(korean: bool, tabs):
  job = MAP_JOB

  def refresh():
    if panel.is_deleted:
      return
    status = job.status()
    version.set_text(status.version or ("미설치" if korean else "Not installed"))
    message = _map_status_text(status, korean)
    notice.set_text(message)
    notice.set_visibility(bool(message))
    notice.props('data-state="error"' if status.state == "error" and status.error != "cancelled" else 'data-state="info"')
    progress.set_value(status.percent / 100)
    progress.set_visibility(status.state in ("downloading", "verifying"))
    if status.state == "error":
      start.set_text("재시도" if korean else "Retry")
    elif status.version:
      start.set_text("업데이트" if korean else "Update")
    else:
      start.set_text("다운로드" if korean else "Download")
    start.set_visibility(not status.active)
    start.set_enabled(not status.active)
    cancel.set_visibility(status.active)
    cancel.set_enabled(status.active and status.state != "cancelling")

  def download():
    if start.enabled:
      job.start()
    refresh()

  def stop():
    if cancel.enabled:
      job.cancel()
    refresh()

  with ui.element("section").classes("nav-map-panel") as panel:
    with ui.column().classes("nav-map-copy"):
      with ui.row().classes("nav-map-heading"):
        ui.icon("map")
        ui.label("한국 오프라인 지도" if korean else "South Korea offline map").classes("toggle-name")
        version = ui.label().classes("nav-map-version")
      size = f"{DOWNLOAD.backup_mb}–{DOWNLOAD.approx_mb} MB"
      ui.label(f"TBT 화면과 N16·ATC의 도로 지도 입력에 사용합니다. 약 {size} · Wi-Fi 권장" if korean else
               f"Used for the TBT display and N16/ATC road maps. ~{size} · Wi-Fi recommended").classes("toggle-description")
      notice = ui.label().props('role="status"').classes("nav-map-status")
      progress = ui.linear_progress(show_value=False, size="6px").props('rounded').classes("nav-map-progress")
      with ui.row().classes("nav-map-credits"):
        ui.link("© OpenStreetMap 기여자 (ODbL)" if korean else "© OpenStreetMap contributors (ODbL)",
                "https://www.openstreetmap.org/copyright", new_tab=True)
        ui.link("Geofabrik", "https://download.geofabrik.de/", new_tab=True)
        ui.link("BBBike", "https://data.bbbike.org/osm/region/asia/south-korea/", new_tab=True)
    start = ui.button(on_click=download, color=None).classes("custom-btn btn-pull")
    cancel = ui.button("취소" if korean else "Cancel", on_click=stop, color=None).classes("custom-btn btn-stop")
  refresh()
  ui.timer(SETTINGS.nav_status_interval_s, lambda: refresh() if tabs is None or tabs.value == "TOGGLES" else None)


def render_tab_toggles(tabs=None, language: DashboardLanguage | None = None):
  groups = list(SETTINGS.toggle_groups)
  group = ui.toggle(groups, value=groups[0]).props('unelevated aria-label="Toggle groups"').classes('toggle-groups')
  content = ui.column().classes('toggle-list')

  def toggles_content():
    korean = _is_korean()
    if language is not None:
      language.korean = korean
    content.clear()
    with content:
      for key, toggle_label, en, ko in SETTINGS.toggle_groups[group.value]:
        if key == "LanguageSetting":
          init_val = korean
        elif key == "ClusterShowTbt":
          init_val = params.get(key) is not False
        else:
          init_val = params.get_bool(key)

        def on_change(event, k=key, label=toggle_label):
          if k == "LanguageSetting":
            params.put(k, "ko" if event.value else "en", block=True)
            message = "Language · 한국어" if event.value else "Language · English"
          else:
            params.put_bool(k, event.value, block=True)
            message = f"{label} {'ON' if event.value else 'OFF'}"
          ui.notify(message, position='bottom', group='dashboard-toggle', timeout=1200)
          if k in ("LanguageSetting", "ClusterEnable"):
            toggles_content()

        with ui.row().classes('toggle-row'):
          ui.switch(value=init_val, on_change=on_change).props(f'aria-label="{toggle_label}"').classes('custom-toggle')
          with ui.column().classes('toggle-copy'):
            ui.label(toggle_label).classes('toggle-name')
            ui.label(ko if korean else en).classes('toggle-description')

        if key == "NavigationEnabled":
          preparation = ui.label(nav_preparation_text(korean)).classes('toggle-hint')
          ui.timer(SETTINGS.nav_status_interval_s, lambda label=preparation: label.set_text(nav_preparation_text(korean)))

        if key == "ClusterEnable" and init_val:
          transport = get_param_text("ClusterDisplayTransport", "usb")
          if transport not in ("network", "usb"):
            transport = "usb"

          def on_transport_change(event):
            if event.value not in ("network", "usb"):
              return
            params.put("ClusterDisplayTransport", event.value, block=True)
            ui.notify(f"Cluster display transport: {event.value} (Cluster restarting)", position='bottom', group='cluster-restart')
            toggles_content()

          ui.select(
            {"network": "Network (Orange Pi HDMI)", "usb": "USB (TURZX Display)"},
            value=transport,
            label="Cluster display transport",
            on_change=on_transport_change,
          ).classes('dashboard-select')
          ui.label('H.264 영상을 전송합니다. 출력 방식을 변경하면 Cluster가 재시작됩니다. 필요한 패키지는 오프로드 상태에서 준비됩니다.' if korean else
                   'Streams H.264 video. Changing the output restarts Cluster. Required packages are prepared while offroad.').classes('toggle-hint')

          if transport == "network":
            profile = normalize_hdmi_profile(get_param_text("ClusterHdmiProfile", PROFILE.default))

            def on_hdmi_profile_change(event):
              if not isinstance(event.value, str) or event.value not in PROFILE.sizes:
                return
              if event.value == normalize_hdmi_profile(get_param_text("ClusterHdmiProfile", PROFILE.default)):
                return
              params.put("ClusterHdmiProfile", event.value, block=True)
              ui.notify(f"HDMI monitor: {event.value} (Cluster restarting)", position='bottom', group='cluster-restart')
              toggles_content()

            ui.select(
              {"1920x480": "8.8″ · 1920×480", "1920x720": "10.3″ · 1920×720"},
              value=profile,
              label="HDMI monitor",
              on_change=on_hdmi_profile_change,
            ).classes('dashboard-select')
            ui.label('모니터를 변경하면 Cluster가 재시작되고 새 해상도가 적용됩니다.' if korean else
                     'Changing the monitor restarts Cluster and applies the new resolution.').classes('toggle-hint')

        if key == "ClusterEnable":
          pi_status = ui.label(get_orange_pi_status_text(korean=korean)).classes('pi-status')

          def refresh_pi_status(status_label=pi_status):
            if tabs is None or tabs.value == 'TOGGLES':
              status_label.set_text(get_orange_pi_status_text(korean=korean))

          ui.timer(SETTINGS.pi_status_interval_s, refresh_pi_status)

      if group.value == "Navigation":
        _render_offline_map(korean, tabs)

  group.on_value_change(toggles_content)
  toggles_content()

def _read_log_preview(path: Path) -> tuple[str, bool]:
  with path.open('rb') as log_file:
    start = max(0, log_file.seek(0, os.SEEK_END) - LOGS.preview_bytes)
    log_file.seek(start)
    data = log_file.read(LOGS.preview_bytes)
  if start:
    # The preview may begin inside a UTF-8 character.
    offset = 0
    while offset < min(len(data), 3) and data[offset] & 0xc0 == 0x80:
      offset += 1
    data = data[offset:]
  return data.decode('utf-8', errors='replace'), bool(start)


def render_tab_logs(tabs, language: DashboardLanguage | None = None):
  language = language or DashboardLanguage()
  converter = Ansi2HTMLConverter(inline=True, dark_bg=True)
  log_read_lock = asyncio.Lock()
  driving_snapshot: str | None = None
  with ui.column().classes('logs-panel'):
    with ui.column().classes('log-section'):
      ui.label('📂 Route Data Upload').classes('section-title route-title')
      route_map: dict[str, Route] = {}
      route_status = ui.label('Loading routes...').classes('route-status')
      with ui.element('div').classes('log-controls') as route_controls:
        sel_route = ui.select({}, label="Select Route to Upload").classes('route-selector')

        async def upload_route():
          route = route_map.get(sel_route.value)
          if route is None or not upload_button.enabled:
            return
          targets = [str(path) for path in route.paths]
          upload_button.disable()
          try:
            # Keep the independent uploader writable if the browser disconnects during a long drive upload.
            with TemporaryFile() as output:
              process = await asyncio.create_subprocess_exec(
                *_script_command(f"{PATHS.scripts}/realdata_upload.sh", ['--wait-closed', *targets]),
                start_new_session=True, env=_subprocess_env(), stdout=output,
              )
              if not upload_button.is_deleted:
                message = (f"{route.name} 전송 중 ({len(targets)}구간)" if language.korean else
                           f"Uploading {route.name} ({len(targets)} segments)")
                ui.notify(message, type='info', position='top')
              code = await process.wait()
              output.seek(max(0, output.seek(0, 2) - 2048))
              detail = route_upload_detail(output.read(), language.korean)
            if upload_button.is_deleted:
              return
            if code == 0:
              level, message = 'positive', '주행 데이터 전송 완료' if language.korean else 'Route upload complete'
            elif code == 2:
              level, message = 'warning', '주행 데이터 일부 미전송' if language.korean else 'Incomplete upload'
            else:
              level, message = 'negative', '주행 데이터 전송 실패' if language.korean else 'Route upload failed'
            ui.notify(f"{message} ({route.name})" + (f" · {detail}" if detail else ''), type=level, position='top')
          except OSError as upload_error:
            if not upload_button.is_deleted:
              ui.notify(f"Failed to start upload: {upload_error}", type='negative', position='top')
          finally:
            if not upload_button.is_deleted:
              upload_button.enable()

        upload_button = language.button('ROUTE UPLOAD', '주행 데이터 업로드', upload_route, 'btn-route')
      route_controls.set_visibility(False)
      route_scan = asyncio.Lock()

      async def refresh_routes(event):
        nonlocal route_map
        if event.value != 'LOGS' or route_scan.locked():
          return
        async with route_scan:
          try:
            routes = await asyncio.to_thread(get_routes, PATHS.realdata)
            status = '⚠️ No uploadable routes found.'
            if not routes and not await asyncio.to_thread(PATHS.realdata.exists):
              status = f'Path not found: {PATHS.realdata}'
          except OSError as error:
            routes = []
            status = f'Cannot read routes: {error}'
          if route_controls.is_deleted or tabs.value != 'LOGS':
            return
          route_map = {route.name: route for route in routes}
          options = {
            route.name: f"[{datetime.fromtimestamp(route.modified).strftime('%Y-%m-%d %H:%M')}] {route.name} ({len(route.paths)} segs)"
            for route in routes
          }
          selected = sel_route.value if sel_route.value in options else next(iter(options), None)
          sel_route.set_options(options, value=selected)
          route_status.set_text(status)
          route_status.set_visibility(not routes)
          route_controls.set_visibility(bool(routes))

      tabs.on_value_change(refresh_routes)

    with ui.column().classes('log-section'):
      ui.label('📄 System Logs').classes('section-title logs-title')
      with ui.element('div').classes('log-controls'):
        sel_log = ui.select([LOGS.driving_debug, *LOGS.files], value=LOGS.driving_debug, label="Select Log File").classes('log-selector')

        async def view_log():
          await load_log(sel_log.value)

        async def load_log(name):
          nonlocal driving_snapshot
          async with log_read_lock:
            try:
              if name == LOGS.driving_debug:
                snapshot = await asyncio.to_thread(read_driving_log, LOGS.directory, LOGS.directory)
                content = snapshot.text
                count = f'{snapshot.entry_count:,} entries'
              else:
                path = LOGS.files[name]
                if path == LOGS.tmux_path:
                  path = await save_tmux_log()
                content, truncated = await asyncio.to_thread(_read_log_preview, path)
                count = f'{len(content.splitlines())} lines'
                if truncated:
                  count += f' (latest {LOGS.preview_bytes // 1024} KiB)'
            except (OSError, RuntimeError, TimeoutError) as log_read_error:
              if not viewer_container.is_deleted and name == sel_log.value:
                driving_snapshot = None
                viewer_container.content = f'<div class="log-error-message">❌ {html_lib.escape(str(log_read_error))}</div>'
                message = '파일을 불러오지 못했습니다.' if language.korean else 'Could not load the file.'
                status_container.content = f'<div class="log-statusbar log-error">⚠️ {message}</div>'
              return
            if viewer_container.is_deleted or name != sel_log.value:
              return content
            if name == LOGS.driving_debug:
              driving_snapshot = content
              viewer_container.content = html_lib.escape(content)
            else:
              viewer_container.content = converter.convert(content, full=False)
            status_container.content = f'<div class="log-statusbar">📄 {name} | {count} | {len(content):,} chars</div>'
            _ = viewer_container.client.run_javascript('var v=document.getElementById("logContainer");if(v)v.scrollTop=v.scrollHeight;')
            return content

        async def upload_log():
          if sel_log.value == LOGS.driving_debug:
            if not log_upload_button.enabled:
              return
            log_upload_button.disable()
            try:
              # Hand off before reading the files. Closing the page must not
              # drop an accepted upload while its first preview is loading.
              request = driving_snapshot if driving_snapshot is not None else partial(load_log, LOGS.driving_debug)
              ui.notify('주행 로그를 전송합니다.', type='info', position='top')
              result = await CLUSTER_ACTIONS.upload_driving_log(request)
              if not log_upload_button.is_deleted:
                status, level = {'succeeded': ('완료', 'positive'), 'warning': ('일부 누락', 'warning'),
                                 'failed': ('실패', 'negative')}[result['state']]
                ui.notify(f'주행 로그 전송 {status}', type=level, position='top')
            except RuntimeError:
              if not log_upload_button.is_deleted:
                ui.notify('다른 작업이 진행 중입니다. 완료 후 다시 시도해 주세요.', type='warning', position='top')
            finally:
              if not log_upload_button.is_deleted:
                log_upload_button.enable()
            return

          path = LOGS.files[sel_log.value]
          try:
            if path == LOGS.tmux_path:
              path = await save_tmux_log()
          except (OSError, RuntimeError, TimeoutError) as log_capture_error:
            ui.notify(f"❌ Failed to capture tmux: {log_capture_error}", type='negative', position='top')
            return
          await run_script_async("Log Upload", f"{PATHS.scripts}/log_upload.sh", args=[str(path)])

        language.button('VIEW', '보기', view_log, 'btn-view')
        log_upload_button = language.button('UPLOAD', '업로드', upload_log, 'btn-upload')

        def change_log():
          nonlocal driving_snapshot
          driving_snapshot = None

        sel_log.on_value_change(change_log)

      with ui.element('div').classes('log-viewer').props('id="logContainer"'):
        viewer_container = ui.html()
        hint = ui.label().bind_text_from(language, 'korean', lambda ko: '파일을 선택한 후 보기 버튼을 눌러주세요.' if ko else 'Select a file and press View.')
      with ui.element('div').classes('log-status'):
        status_container = ui.html()
        idle = ui.label().classes('log-statusbar').bind_text_from(language, 'korean', lambda ko: '📂 대기 중...' if ko else '📂 Waiting...')
      hint.bind_visibility_from(status_container, 'content', value='')
      idle.bind_visibility_from(status_container, 'content', value='')

def render_tab_terminal(tabs):
  conv = Ansi2HTMLConverter(inline=True, dark_bg=True)
  update_lock = asyncio.Lock()
  last_capture: tuple[bool, str] | None = None
  lines = 0

  with ui.column().classes('terminal-panel'):
    with ui.element('div').classes('log-viewer').props('id="termContainer"'):
      viewer = ui.html('Loading...')
    statusbar = ui.html('<div class="log-statusbar">Loading...</div>').classes('log-status')

  async def update_terminal():
    nonlocal last_capture, lines
    if update_lock.locked() or tabs.value != 'TERMINAL':
      return
    async with update_lock:
      if getattr(viewer, 'is_deleted', False) or viewer.parent_slot is None:
        return

      capture_failed = False
      try:
        content = await get_tmux_capture()
      except (OSError, RuntimeError, TimeoutError) as capture_error:
        capture_failed = True
        content = str(capture_error) or 'Tmux capture timed out'
      if tabs.value != 'TERMINAL' or getattr(viewer, 'is_deleted', False) or viewer.parent_slot is None:
        return
      changed = last_capture != (capture_failed, content)
      if capture_failed:
        if not changed:
          return
        viewer.content = f'<div class="log-error-message">❌ {html_lib.escape(content)}</div>'
        statusbar.content = '<div class="log-statusbar log-error">⚠️ tmux 세션을 찾을 수 없습니다.</div>'
      else:
        if changed:
          lines = len(content.splitlines())
          viewer.content = conv.convert(content, full=False)
        now_str = datetime.now().strftime("%H:%M:%S")
        statusbar.content = f'<div class="log-statusbar">🖥️ Tmux Session | {lines} lines | 🔄 Updated: {now_str}</div>'

      if not changed:
        return
      last_capture = (capture_failed, content)
      js_code = """
      var container = document.getElementById("termContainer");
      if (container) {
          // 사용자가 화면 맨 밑에서 50px 이내 영역에 스크롤을 위치시켰는지 판별
          var isAtBottom = (container.scrollHeight - container.clientHeight - container.scrollTop) <= 50;
          var currentScroll = container.scrollTop;

          // 약간의 딜레이(DOM 변경 적용시간) 후 스크롤을 보정
          setTimeout(function() {
              if (isAtBottom) {
                  container.scrollTop = container.scrollHeight;
              } else if (container.scrollTop !== currentScroll) {
                  container.scrollTop = currentScroll; // 기존 위치 고정 (튀는 현상 방지)
              }
          }, 50);
      }
      """
      _ = ui.run_javascript(js_code)

  ui.timer(LOGS.terminal_interval_s, update_terminal)

def _camera_start_javascript(korean: bool = False) -> str:
  script = r'''
    (async () => {
      if (window.dashboardCameraSession) window.dashboardCameraSession.stop();
      const cameras = __CAMERAS__;
      const korean = __KOREAN__;
      const session = {pc: null, stopped: false, controller: new AbortController(), panels: new Map()};
      window.dashboardCameraSession = session;
      const current = () => window.dashboardCameraSession === session && !session.stopped;
      const update = (camera, message, state = 'idle') => {
        const panel = session.panels.get(camera);
        if (!current() || !panel) return;
        panel.status.innerText = message;
        panel.status.dataset.state = state;
      };
      const updateAll = (message, state) => cameras.forEach(camera => update(camera, message, state));
      session.stop = (message = 'Stopped') => {
        if (session.stopped) return;
        session.stopped = true;
        session.controller.abort();
        if (session.pc) session.pc.close();
        for (const panel of session.panels.values()) {
          if (panel.stream) panel.stream.getTracks().forEach(track => track.stop());
          if (panel.video.srcObject === panel.stream) panel.video.srcObject = null;
          if (panel.video.onplaying === panel.onplaying) panel.video.onplaying = null;
          if (panel.video.onwaiting === panel.onwaiting) panel.video.onwaiting = null;
          if (window.dashboardCameraSession === session && message !== null) {
            panel.status.innerText = message;
            panel.status.dataset.state = 'idle';
          }
        }
        session.panels.clear();
      };
      try {
        // NiceGUI updates the HTML and executes this code in the same batch.
        await new Promise(resolve => requestAnimationFrame(resolve));
        if (!current()) return;
        for (const camera of cameras) {
          const video = document.getElementById(`dashboard-camera-${camera}-video`);
          const status = document.getElementById(`dashboard-camera-${camera}-status`);
          if (!video || !status) throw new Error('Camera panels did not initialize.');
          const panel = {video, status, stream: null};
          panel.onplaying = () => update(camera, '● Stream Active', 'active');
          panel.onwaiting = () => update(camera, 'Waiting for video...');
          video.onplaying = panel.onplaying;
          video.onwaiting = panel.onwaiting;
          session.panels.set(camera, panel);
        }
        updateAll('Initializing...');
        if (typeof RTCPeerConnection === 'undefined') throw new Error('This browser does not support WebRTC.');
        const pc = new RTCPeerConnection({iceServers: []});
        session.pc = pc;
        const transceiverCameras = new Map();
        cameras.forEach(camera => transceiverCameras.set(pc.addTransceiver('video', {direction: 'recvonly'}), camera));
        pc.ontrack = event => {
          if (!current()) { event.track.stop(); return; }
          const cameraPrefix = event.track.id.split(':')[0];
          const camera = cameras.includes(cameraPrefix) ? cameraPrefix : transceiverCameras.get(event.transceiver);
          const panel = session.panels.get(camera);
          if (!panel || event.track.kind !== 'video') { event.track.stop(); return; }
          if (panel.stream) panel.stream.getTracks().forEach(track => track.stop());
          // Each panel must contain only its own track even if the remote stream groups cameras.
          panel.stream = new MediaStream([event.track]);
          panel.video.srcObject = panel.stream;
          update(camera, 'Waiting for video...');
          panel.video.play().catch(() => update(camera, 'Tap Play to view the camera.'));
        };
        pc.onconnectionstatechange = () => {
          if (!current()) return;
          if (pc.connectionState === 'failed') {
            updateAll(korean ? '연결에 실패했습니다. 네트워크를 확인한 후 카메라 보기 (웹) 버튼을 다시 누르세요.'
              : 'Connection failed. Check the network and press CAMERA VIEW (WEB) again.', 'error');
            session.stop(null);
          } else if (pc.connectionState === 'disconnected') {
            updateAll('Connection interrupted. Waiting to reconnect...', 'disconnected');
          } else if (pc.connectionState === 'closed') {
            updateAll(korean ? '영상이 종료되었습니다. 카메라 보기 (웹) 버튼을 눌러 다시 연결하세요.'
              : 'Stream ended. Press CAMERA VIEW (WEB) to reconnect.');
          }
        };
        const offer = await pc.createOffer();
        if (!current()) return;
        if (!/a=rtpmap:\d+ H264\/90000/i.test(offer.sdp)) throw new Error('This browser does not offer H.264 video.');
        await pc.setLocalDescription(offer);
        if (!current()) return;
        await new Promise((resolve, reject) => {
          let timer;
          const cleanup = () => {
            clearTimeout(timer);
            pc.removeEventListener('icegatheringstatechange', changed);
            session.controller.signal.removeEventListener('abort', aborted);
          };
          const changed = () => {
            if (pc.iceGatheringState === 'complete') { cleanup(); resolve(); }
          };
          const aborted = () => { cleanup(); reject(new Error('Stream stopped.')); };
          pc.addEventListener('icegatheringstatechange', changed);
          session.controller.signal.addEventListener('abort', aborted);
          timer = setTimeout(() => { cleanup(); reject(new Error('Network candidate discovery timed out. Try again.')); }, 10000);
          if (session.controller.signal.aborted) aborted();
          else changed();
        });
        if (!current()) return;
        updateAll('Starting cameras...');
        const timer = setTimeout(() => session.controller.abort(), 50000);
        let answer;
        try {
          const response = await fetch('__STREAM_PATH__', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({sdp: pc.localDescription.sdp, cameras}),
            signal: session.controller.signal,
          });
          answer = await response.json();
          if (!response.ok) throw new Error(answer.error || `Stream request failed: ${response.status}`);
        } finally {
          clearTimeout(timer);
        }
        if (!current()) return;
        updateAll('Connecting...');
        await pc.setRemoteDescription(answer);
      } catch (error) {
        if (!current()) return;
        const timeout = korean ? '카메라 요청 시간이 초과되었습니다. 카메라 보기 (웹) 버튼을 다시 누르세요.'
          : 'Camera request timed out. Press CAMERA VIEW (WEB) to retry.';
        updateAll(error.name === 'AbortError' ? timeout : error.message, 'error');
        session.stop(null);
      }
    })();
  '''
  return (script.replace('__CAMERAS__', json.dumps(list(CAMERA.options.values())))
                .replace('__STREAM_PATH__', CAMERA.stream_path)
                .replace('__KOREAN__', json.dumps(korean)))


def render_tab_camera(tabs, language: DashboardLanguage | None = None):
  language = language or DashboardLanguage()

  def change_tab(event):
    if event.previous_value == 'CAMERA':
      _ = ui.run_javascript(CAMERA.stop_javascript)

  tabs.on_value_change(change_tab)

  with ui.column().classes('camera-panel'):
    def start_stream():
      _ = ui.run_javascript(_camera_start_javascript(language.korean))

    def show_device():
      params.put_bool("CameraPreview", True, block=True)
      ui.notify("장치 화면에 카메라 보기를 요청했습니다. 중지 또는 장치의 Close 버튼으로 종료할 수 있습니다." if language.korean else
                "Camera preview requested. Press STOP here or Close on the device to exit.", type='info', position='top')

    def stop_stream():
      _ = ui.run_javascript(CAMERA.stop_javascript)
      params.put_bool("CameraPreview", False, block=True)

    with ui.element('div').classes('camera-controls'):
      language.button('CAMERA VIEW (WEB)', '카메라 보기 (웹)', start_stream, 'btn-camera-web')
      language.button('CAMERA VIEW (DEVICE)', '카메라 보기 (장치)', show_device, 'btn-camera')
      language.button('STOP', '중지', stop_stream, 'btn-stop')

    cards = ''.join(
      f'<div class="camera-card camera-card-{camera}">'
      + f'<div class="camera-card-title"><span class="camera-card-index">{index:02d}</span>{title}</div>'
      + '<div class="camera-video-wrap">'
      + f'<video id="dashboard-camera-{camera}-video" autoplay playsinline muted controls></video>'
      + f'<div id="dashboard-camera-{camera}-status" class="camera-status">Ready</div>'
      + '</div></div>'
      for index, (title, camera) in enumerate(CAMERA.options.items(), start=1)
    )
    ui.html(f'<div class="camera-grid">{cards}</div>').classes('camera-preview')

# ── 메인 앱 구동 (Main) ──────────────────────────────────────
@ui.page('/')
def main_page():
  ui.dark_mode().enable()
  apply_styles()
  language = DashboardLanguage()

  with ui.row().classes('dashboard-header'):
    with ui.row().classes('dashboard-brand'):
      ui.html('<div class="dashboard-title">Openpilot<br><span>Dashboard</span></div>')
      ui.button(icon='refresh', on_click=lambda: ui.run_javascript('window.location.reload()'), color=None).classes('refresh-btn')

    with ui.tabs().props('align="right"').classes('tabs-custom') as tabs:
      ui.tab('FUNCTIONS', icon='rocket')
      ui.tab('DEVICE', icon='devices')
      ui.tab('TOGGLES', icon='toggle_on')
      ui.tab('CAMERA', icon='photo_camera')
      ui.tab('DRIVES', icon='video_library')
      ui.tab('LOGS', icon='list_alt')
      ui.tab('TERMINAL', icon='terminal')

  with ui.tab_panels(tabs, value='FUNCTIONS').classes('dashboard-panels'):
    with ui.tab_panel('FUNCTIONS'):
      render_tab_functions()
    with ui.tab_panel('DEVICE'):
      render_tab_device(tabs)
    with ui.tab_panel('TOGGLES'):
      render_tab_toggles(tabs, language)
    with ui.tab_panel('CAMERA'):
      render_tab_camera(tabs, language)
    with ui.tab_panel('DRIVES'):
      render_tab_drives(tabs, language)
    with ui.tab_panel('LOGS'):
      render_tab_logs(tabs, language)
    with ui.tab_panel('TERMINAL'):
      render_tab_terminal(tabs)

def main():
  from openpilot.common.realtime import set_core_affinity

  set_core_affinity(list(SERVER.cpu_cores))
  _prepare_dashboard_port()
  ui.run(host=SERVER.host, port=SERVER.port, title="Openpilot Dashboard", show=False, reload=False)


if __name__ in {"__main__", "__mp_main__"}:
  main()

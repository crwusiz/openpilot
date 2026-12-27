"""Labels for offline ATC replay."""
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class LabelConfig:
  status: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "idle": "대기", "excluded": "제외", "observe": "관찰", "blocked": "차단",
    "unknown": "미확인", "canceled": "취소", "manual": "수동",
    "automatic": "자동",
  }))
  title: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "none": "안내 대기", "forkRight": "우측 분기", "exitRight": "우측 출구",
    "forkLeft": "좌측 분기", "exitLeft": "좌측 출구", "turnRight": "우회전",
    "turnLeft": "좌회전", "unprotectedLeft": "비보호 좌회전", "other": "기타 안내",
  }))


LABEL = LabelConfig()


@dataclass(frozen=True, slots=True)
class ReasonConfig:
  none: str = ""
  disconnected: str = "내비 연결 끊김"
  inactive: str = "길안내 꺼짐"
  no_guidance: str = "안내 없음"
  stale: str = "안내 만료"
  invalid: str = "안내 오류"
  source: str = "미지원 내비"
  other: str = "대상 안내 아님"
  left: str = "좌측 수동 전용"
  turn: str = "회전 관찰 전용"
  route: str = "경로 변경"
  distance: str = "거리 불일치"
  passed: str = "지점 통과"
  car: str = "차량 정보 지연"
  control: str = "제어 정보 지연"
  model: str = "모델 정보 지연"
  radar: str = "레이더 지연"
  radar_error: str = "레이더 오류"
  can: str = "차량 통신 오류"
  gear: str = "D단 아님"
  steer_fault: str = "조향 오류"
  lat: str = "조향 비활성"
  speed: str = "50 km/h 미만"
  brake: str = "브레이크 조작"
  gas: str = "가속 페달 조작"
  cancel: str = "취소 버튼"
  steering: str = "운전자 조향"
  counter: str = "반대 조향"
  lever: str = "레버 조작"
  hazard: str = "양쪽 방향등"
  lamp: str = "방향등 켜짐"
  change: str = "차로변경 중"
  manual: str = "운전자 차로변경"
  bsd: str = "우측 사각지대"
  front: str = "우측 전방 근접"
  rear: str = "우측 후방 근접"
  solid: str = "우측 실선"
  line: str = "흰 점선 아님"
  missing_line: str = "우측 차선 미확인"
  edge: str = "도로 경계 근접"
  space: str = "우측 공간 미확인"
  coverage: str = "후방 감시 미확인"
  need: str = "변경 필요성 미확인"
  freshness: str = "센서 시각 미확인"
  clock: str = "시각 불일치"
  waiting: str = "안내 수신 대기"
  approach: str = "접근 전"
  prior: str = "같은 지점 재진입"
  lag: str = "안내 수신 지연"
  line_hold: str = "직전 실선"
  control_cancel: str = "제어 취소 요청"
  signal_request: str = "방향등 요청"
  change_request: str = "차로변경 요청"
  turn_request: str = "회전 요청"


REASON = ReasonConfig()

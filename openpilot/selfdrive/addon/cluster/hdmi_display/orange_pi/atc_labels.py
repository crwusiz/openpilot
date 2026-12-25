"""Shared observer labels. The Orange Pi scene protocol only allows numeric HUD fields."""
from types import SimpleNamespace

# These orders are wire IDs. Append new entries, never reuse an old position.
LABEL = SimpleNamespace(
  status={
    "idle": "대기", "excluded": "제외", "observe": "관찰", "blocked": "차단",
    "unknown": "미확인", "canceled": "취소", "manual": "수동",
    "automatic": "자동",
  },
  title={
    "none": "안내 대기", "forkRight": "우측 분기", "exitRight": "우측 출구",
    "forkLeft": "좌측 분기", "exitLeft": "좌측 출구", "turnRight": "우회전",
    "turnLeft": "좌회전", "unprotectedLeft": "비보호 좌회전", "other": "기타 안내",
  },
)
REASON = SimpleNamespace(
  none="", disconnected="내비 연결 끊김", inactive="길안내 꺼짐", no_guidance="안내 없음",
  stale="안내 만료", invalid="안내 오류", source="미지원 내비", other="대상 안내 아님",
  left="좌측 수동 전용", turn="회전 관찰 전용", route="경로 변경", distance="거리 불일치",
  passed="지점 통과", car="차량 정보 지연", control="제어 정보 지연", model="모델 정보 지연",
  radar="레이더 지연", radar_error="레이더 오류", can="차량 통신 오류", gear="D단 아님",
  steer_fault="조향 오류", lat="조향 비활성", speed="50 km/h 미만", brake="브레이크 조작",
  gas="가속 페달 조작", cancel="취소 버튼", steering="운전자 조향", counter="반대 조향",
  lever="레버 조작", hazard="양쪽 방향등", lamp="방향등 켜짐", change="차로변경 중",
  manual="운전자 차로변경", bsd="우측 사각지대", front="우측 전방 근접", rear="우측 후방 근접",
  solid="우측 실선", line="흰 점선 아님", missing_line="우측 차선 미확인", edge="도로 경계 근접",
  space="우측 공간 미확인", coverage="후방 감시 미확인", need="변경 필요성 미확인",
  freshness="센서 시각 미확인", clock="시각 불일치", waiting="안내 수신 대기",
  approach="접근 전", prior="같은 지점 재진입", lag="안내 수신 지연", line_hold="직전 실선",
  control_cancel="제어 취소 요청",
  signal_request="방향등 요청", change_request="차로변경 요청", turn_request="회전 요청",
)

WIRE = SimpleNamespace(
  states=tuple(LABEL.status),
  titles=tuple(LABEL.title.values()),
  reasons=tuple(vars(REASON).values()),
)


def encode_atc(atc):
  return {
    "atc_state": WIRE.states.index(atc["state"]),
    "atc_kind": WIRE.titles.index(atc["title"]),
    "atc_reason": WIRE.reasons.index(atc["reason"]),
    "atc_distance": atc["distance"],
  }


def decode_atc(hud):
  if "atc_state" not in hud:
    return None
  state, kind, reason, distance = (hud.get(key) for key in ("atc_state", "atc_kind", "atc_reason", "atc_distance"))
  if not (all(type(n) is int for n in (state, kind, reason, distance)) and 0 <= state < len(WIRE.states)
          and 0 <= kind < len(WIRE.titles) and 0 <= reason < len(WIRE.reasons) and -1 <= distance <= 2**31 - 1):
    return None
  return {"state": WIRE.states[state], "status": LABEL.status[WIRE.states[state]], "title": WIRE.titles[kind],
          "reason": WIRE.reasons[reason], "distance": distance}

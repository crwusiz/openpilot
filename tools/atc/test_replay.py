import json

import pytest
import zstandard as zstd

from openpilot.cereal import log
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.atc_labels import REASON
from tools.atc import replay

START_NS = 1_000_000_000


def event(ms, name, *, valid=True, **fields):
  msg = log.Event.new_message(logMonoTime=START_NS + ms * 1_000_000, valid=valid)
  payload = msg.init(name)
  for key, value in fields.items():
    setattr(payload, key, value)
  return msg.to_bytes()


def guidance(ms, turn=6, distance=135):
  return event(ms, "naviTbt", connected=True, active=True, guidanceValid=True, naviType=1, turnType=turn,
               distance=distance, guidanceAge=0.0, sessionId=1, routeEpoch=1, guidanceSeq=1, guidanceMonoTime=START_NS + ms * 1_000_000)


def test_replay_reorders_without_using_future_inputs(tmp_path, monkeypatch):
  path = tmp_path / "rlog"
  path.write_bytes(event(90, "carControl", latActive=False) + event(50, "modelV2") +
                   event(0, "carState") + event(30, "carControl", latActive=True) +
                   event(20, "radarState", valid=False) + event(100, "carState"))
  snapshots = []
  original = replay.ATCObserver.update

  def capture(self, now, messages, stamps, valid):
    snapshots.append((now, dict(stamps), dict(valid), getattr(messages.get("carControl"), "latActive", None)))
    return original(self, now, messages, stamps, valid)

  monkeypatch.setattr(replay.ATCObserver, "update", capture)
  _, summary = replay.replay(path)
  assert snapshots[0] == (START_NS, {"carState": START_NS}, {"carState": True}, None)
  assert [active for _, _, _, active in snapshots] == [None, None, True, True, False, False]
  assert all(max(stamps.values()) <= now for now, stamps, _, _ in snapshots)
  assert snapshots[1][2]["radarState"] is False
  assert summary["services"]["radarState"] == {"messages": 1, "invalid": 1}
  assert summary["services"]["naviTbt"]["messages"] == 0
  assert not summary["points"]


def test_short_control_cancel_and_final_radar_are_observed_at_receipt(tmp_path):
  path = tmp_path / "rlog"
  path.write_bytes(
    event(0, "carState", canValid=True, vEgo=18., gearShifter="drive", rightLaneLine=10) +
    event(1, "carControl", latActive=True) + event(2, "modelV2") + guidance(3) +
    event(4, "carControl", latActive=True, cruiseControl={"cancel": True}) +
    event(5, "carControl", latActive=True, cruiseControl={"cancel": False}) +
    event(6, "radarState", leadRight={"present": True, "dRel": -3., "vRel": 1.})
  )
  rows, summary = replay.replay(path)
  assert [(row["t"], row["service"], row["state"]) for row in rows[-3:]] == [
    (.004, "carControl", "blocked"), (.005, "carControl", "unknown"), (.006, "radarState", "blocked"),
  ]
  assert REASON.control_cancel in rows[-3]["reasons"]
  assert REASON.control_cancel not in rows[-2]["reasons"]
  assert REASON.rear in rows[-1]["reasons"]
  point, = summary["points"]
  assert point["first_canceled"] is None
  assert {REASON.rear, REASON.control_cancel} <= set(point["reasons"])
  assert point["last_seen"]["t"] == .006


def test_driver_cancel_button_latches_after_release(tmp_path):
  path = tmp_path / "rlog"
  car = {"canValid": True, "vEgo": 18., "gearShifter": "drive", "rightLaneLine": 10}
  path.write_bytes(
    event(0, "carState", **car) + guidance(1) +
    event(10, "carState", **car, buttonEvents=[{"type": "cancel", "pressed": True}]) +
    event(20, "carState", **car, buttonEvents=[{"type": "cancel", "pressed": False}]) +
    event(25, "carControl", latActive=True, cruiseControl={"cancel": False})
  )
  rows, summary = replay.replay(path)
  point, = summary["points"]
  assert point["first_canceled"]["t"] == .01
  assert point["last_seen"]["state"] == "canceled" and point["last_seen"]["t"] == .025
  assert REASON.cancel in rows[-1]["reasons"] and REASON.control_cancel not in point["reasons"]


def test_full_schema_multiframe_and_raw_paths_match(tmp_path):
  first = event(0, "carState", canValid=True, vEgo=19.0) + event(10, "carControl", latActive=True) + event(20, "modelV2")
  second = (guidance(30) + event(40, "carState", canValid=True, vEgo=19.0, rightBlinkerStalkCount=1, blinkerLever=1) +
            event(70, "modelV2", meta={"laneChangeState": "laneChangeStarting", "laneChangeDirection": "right"}))
  raw, compressed = tmp_path / "rlog", tmp_path / "rlog.zst"
  raw.write_bytes(first + second)
  compressed.write_bytes(zstd.compress(first) + zstd.compress(second))
  rows, summary = replay.replay(compressed)
  assert replay.replay(raw) == (rows, summary)
  assert summary["origin_ns"] == START_NS
  assert summary["trace_rows"] == len(rows)
  point, = summary["points"]
  assert point["first_candidate"]["t"] == .03
  assert point["first_lever"]["direction"] == "right"
  assert point["first_manual_start"]["direction"] == "right"
  assert (point["candidate_to_lever_s"], point["candidate_to_start_s"]) == (.01, .04)
  assert REASON.gear in point["reasons"] and REASON.gear not in point["unknowns"]
  assert REASON.radar in point["unknowns"] and REASON.radar not in point["reasons"]
  assert [row["t"] for row in rows if row["manual_start"]] == [.07]
  assert [row["t"] for row in rows if row["lever"]] == [.04]


def test_automatic_request_has_its_own_timing_and_no_manual_start(tmp_path):
  path = tmp_path / "rlog"
  meta = {"navModel": True, "navMapValid": True, "navCommand": 23, "atcDirection": "right"}
  path.write_bytes(guidance(0) + event(20, "modelV2", meta=meta) +
                   event(80, "modelV2", meta=dict(meta, laneChangeState="laneChangeStarting", laneChangeDirection="right",
                                                  desire="laneChangeRight")))
  rows, summary = replay.replay(path)
  point, = summary["points"]
  assert point["first_atc_signal"]["t"] == .02
  assert point["first_atc_request"]["t"] == .08
  assert point["first_atc_request"]["phase"] == "change"
  assert point["first_manual_start"] is None and point["candidate_to_start_s"] is None
  assert not any(row["manual_start"] for row in rows)


def test_cli_jsonl_debounces_and_preserves_korean(tmp_path, capsys):
  path = tmp_path / "rlog"
  path.write_bytes(guidance(0, turn=13) + b"".join(event(ms, "carState") for ms in range(10, 601, 10)))
  trace, report = tmp_path / "trace.jsonl", tmp_path / "points.json"
  replay.main([str(path), "-o", str(trace), "--summary", str(report)])
  lines = trace.read_text(encoding="utf-8").splitlines()
  rows = [json.loads(line) for line in lines]
  summary = json.loads(report.read_text(encoding="utf-8"))
  assert 2 <= len(rows) < 10
  assert any(row["t"] >= .50 for row in rows)
  assert any("가" <= c <= "힣" for c in lines[0])
  assert summary["points"][0]["first_candidate"] is None
  replay.main([str(path)])
  captured = capsys.readouterr()
  assert captured.out.splitlines() == lines
  assert json.loads(captured.err) == summary


def test_guidance_only_and_empty_logs(tmp_path):
  path = tmp_path / "rlog"
  path.write_bytes(guidance(0, turn=104))
  rows, summary = replay.replay(path)
  row, = rows
  assert row["t"] == 0 and row["kind"] == "exitRight" and row["state"] == "unknown"
  point, = summary["points"]
  assert point["candidate_to_lever_s"] is None and point["candidate_to_start_s"] is None
  assert REASON.car in point["unknowns"]
  for data in (b"", event(0, "controlsState")):
    path.write_bytes(data)
    with pytest.raises(ValueError):
      replay.replay(path)


def test_invalid_inputs_do_not_overwrite_logs(tmp_path):
  path = tmp_path / "rlog.zst"
  data = zstd.compress(guidance(0))
  path.write_bytes(data)
  with pytest.raises(SystemExit):
    replay.main([str(path), "-o", str(path)])
  assert path.read_bytes() == data
  path.write_bytes(data + data[:-1])
  output = tmp_path / "trace.jsonl"
  with pytest.raises(SystemExit):
    replay.main([str(path), "-o", str(output)])
  assert not output.exists()

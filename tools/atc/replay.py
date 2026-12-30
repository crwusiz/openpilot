"""Replay one local rlog segment through the read-only ATC observer.

Run from the repository root with python -m tools.atc.replay rlog.zst -o trace.jsonl --summary points.json
Times in seconds are relative to the first monitored service in this segment.
A candidate is the first matching right fork or exit, including distant or
blocked instructions. ATC requests require explicit model attribution.
Missing timings are null.
"""

import argparse
import json
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

import fastcapnp as capnp
import zstandard as zstd

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.atc_observer import OBSERVER, ROUTE, ATCObserver, ATCResult


@dataclass(frozen=True, slots=True)
class TraceConfig:
  interval_ns: int = 500_000_000
  time_precision: int = 9


TRACE = TraceConfig()


def read_log(path: Path) -> bytes:
  data = path.read_bytes()
  if not data:
    raise ValueError("Empty log")
  if path.suffix.lower() != ".zst" and not data.startswith(zstd.FRAME_HEADER):
    return data

  # Some segments contain more than one frame. Reject a truncated final
  # frame even when the preceding frame ended at a valid event boundary.
  frames = []
  while data:
    decoder = zstd.ZstdDecompressor().decompressobj()
    frames.append(decoder.decompress(data))
    if not decoder.eof:
      raise ValueError("Truncated zstd frame")
    data = decoder.unused_data
  return b"".join(frames)


def record_point(point: dict, result: ATCResult, t: float) -> None:
  marker: dict = {"t": t, "distance": result.distance, "state": result.state}
  if not point:
    point.update(point_id=result.point_id, turn_type=result.turn_type, kind=result.kind, title=result.title, direction=result.direction,
                 first_seen=marker, first_candidate=None, first_observe=None, first_lever=None, first_manual_start=None,
                 first_atc_signal=None, first_atc_request=None,
                 candidate_to_lever_s=None, candidate_to_start_s=None, first_canceled=None, reasons=[], unknowns=[])
  point["last_seen"] = marker
  if result.kind in ROUTE.right_candidates and point["first_candidate"] is None:
    point["first_candidate"] = marker
  if result.state == "observe" and point["first_observe"] is None:
    point["first_observe"] = marker
  if result.atc_phase:
    key = "first_atc_signal" if result.atc_phase == "signal" else "first_atc_request"
    if point[key] is None:
      point[key] = {**marker, "phase": result.atc_phase, "direction": result.direction}
  if result.lever and point["first_lever"] is None:
    point["first_lever"] = {**marker, "direction": result.lever}
    if point["first_candidate"]:
      point["candidate_to_lever_s"] = round(t - point["first_candidate"]["t"], TRACE.time_precision)
  if result.manual_start and point["first_manual_start"] is None:
    point["first_manual_start"] = {**marker, "direction": result.manual_direction}
    if point["first_candidate"]:
      point["candidate_to_start_s"] = round(t - point["first_candidate"]["t"], TRACE.time_precision)
  if result.state == "canceled" and point["first_canceled"] is None:
    point["first_canceled"] = marker
  for key, values in (("reasons", result.reasons), ("unknowns", result.unknowns)):
    for value in values:
      if value not in point[key]:
        point[key].append(value)


def replay(path: Path) -> tuple[list[dict], dict]:
  # Keep the backing buffer alive while Cap'n Proto readers reference it.
  data = read_log(path)
  events = []
  for event in log.Event.read_multiple_bytes(data):
    try:
      name = event.which()
    except capnp.KjException:
      # More recent schemas can include unrelated, unknown union members.
      continue
    if name in OBSERVER.services:
      events.append((event.logMonoTime, name, event.valid, getattr(event, name)))
  if not events:
    raise ValueError("No monitored services in the log")
  events.sort(key=lambda item: item[0])  # preserve recorded order at equal timestamps
  origin = events[0][0]
  observer = ATCObserver()
  messages, stamps, valid = {}, {}, {}
  counts, invalid = Counter(), Counter()
  rows, points = [], {}
  previous = None
  last_emit = 0
  for now, name, is_valid, payload in events:
    counts[name] += 1
    invalid[name] += int(not is_valid)
    messages[name], stamps[name], valid[name] = payload, now, is_valid
    # Only debounce emitted rows. Short control requests and the last radar
    # observation may have no corresponding vehicle or model update.
    result = observer.update(now, messages, stamps, valid)
    t = (now - origin) / 1e9
    if result.point_id:
      record_point(points.setdefault(result.point_id, {}), result, t)
    signature = (result.point_id, result.state, result.kind, result.turn_type, result.reasons, result.unknowns, result.lamp)
    periodic = result.point_id and now - last_emit >= TRACE.interval_ns
    if signature == previous and not (periodic or result.lever or result.manual_start):
      continue
    previous, last_emit = signature, now
    rows.append({"logMonoTime": now, "t": t, "service": name, "title": result.title, "status": result.status, **asdict(result)})

  return rows, {
    "origin_ns": origin,
    "services": {name: {"messages": counts[name], "invalid": invalid[name]} for name in OBSERVER.services},
    "trace_rows": len(rows),
    "points": list(points.values()),
  }


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("rlog", type=Path, help="Local rlog or rlog.zst")
  parser.add_argument("-o", "--output", type=Path, help="UTF-8 JSONL trace (default stdout)")
  parser.add_argument("--summary", type=Path, help="UTF-8 JSON point summary (default stderr)")
  args = parser.parse_args(argv)
  try:
    paths = [args.rlog]
    for dest in (args.output, args.summary):
      if dest is not None:
        if any(dest.resolve() == src.resolve() or (dest.exists() and src.exists() and dest.samefile(src)) for src in paths):
          parser.error("Input, trace and summary paths must be distinct")
        paths.append(dest)
    rows, summary = replay(args.rlog)
    trace = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows)
    report = json.dumps(summary, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    for dest, stream, content in ((args.output, sys.stdout, trace), (args.summary, sys.stderr, report)):
      if dest is None:
        stream.buffer.write(content.encode("utf-8"))
      else:
        dest.write_text(content, encoding="utf-8", newline="\n")
  except (OSError, ValueError, capnp.KjException, zstd.ZstdError) as exc:
    parser.error(str(exc))


if __name__ == "__main__":
  main()

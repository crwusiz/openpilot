"""Compare Orange Pi road-camera presentation against the 2026-12-11 driving clip."""

import argparse
from collections import Counter
from collections.abc import Iterable
from datetime import time
from math import isfinite
from pathlib import Path
import re
from statistics import median


# Per-report median and longest completed camera-to-camera interval from the
# C4 feedback log, using the same clock filter as --window (inclusive).
BASELINE_WINDOW = "2026-12-11 15:59:31 to 16:00:27"
BASELINE_REPORTS = 57
BASELINE_FPS = 8.99
BASELINE_GAP_MS = 2744.31
STAGES = (("RTP", "rtp_gap_max_ms"), ("reassembly", "jitter_output_gap_max_ms"), ("decode", "decoded_gap_max_ms"),
          ("TCP state", "state_gap_max_ms"))
REPORT = re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[CLUSTER_H264_PI_PERF\] ")


def clock_time(value: str) -> str:
  try:
    clock = time.fromisoformat(value)
  except ValueError as exc:
    raise argparse.ArgumentTypeError("use a 24-hour time as HH:MM:SS") from exc
  if value != clock.strftime("%H:%M:%S"):
    raise argparse.ArgumentTypeError("use a 24-hour time as HH:MM:SS")
  return value


def number(fields: dict[str, str], key: str) -> float | None:
  try:
    value = float(fields[key])
  except (KeyError, ValueError):
    return None
  return value if isfinite(value) and value >= 0 else None


def compare(lines: Iterable[str], window: tuple[str, str] | None = None) -> str:
  rates = []
  longest_gap = 0.0
  longest_clock = None
  stage_peaks = {}
  stage_reports, stage_pauses = Counter(), Counter()
  previous = {}
  pauses = long_pauses = 0
  counted_stalls = counted_reports = 0
  intervals = gaps_100 = gaps_250 = interval_reports = 0
  interval_ms = 0.0
  display_delay = None
  peak_display_age = None
  hidden = invalid = mode_reports = 0
  yuv_frames = rgb_frames = 0
  for line in lines:
    match = REPORT.match(line)
    if match is None:
      if "[CLUSTER_H264_CONNECTED]" in line:
        previous = {}
      continue
    if window is not None:
      start, end = window
      clock = match[1]
      if (start <= end and not start <= clock <= end) or (start > end and end < clock < start):
        previous = {}
        continue
    fields = dict(field.split("=", 1) for field in line[match.end():].strip().split(" | ") if "=" in field)
    if "camera_display_fps" not in fields and "recovery_reason" in fields:
      continue  # Recovery events interleave with periodic performance reports.
    view_hidden = number(fields, "camera_view_hidden")
    legacy_hidden = "camera_view_hidden" not in fields and (number(fields, "hidden_camera_fps") or 0) > 0
    if (view_hidden == 1 or fields.get("park_page_visible") == "1" or fields.get("screen_off") == "1"
        or legacy_hidden):
      hidden += 1
      previous = {}
      continue
    rate = number(fields, "camera_display_fps")
    gap = number(fields, "camera_display_gap_max_ms")
    if (rate is None or gap is None or fields.get("screen_off") != "0" or fields.get("park_page_visible") != "0"
        or ("camera_view_hidden" in fields and view_hidden != 0)):
      invalid += 1
      previous = {}
      continue
    rates.append(rate)
    if gap > longest_gap:
      longest_gap, longest_clock = gap, match[1]
    pauses += gap >= 500
    long_pauses += gap >= 1000
    stalls = number(fields, "camera_stalls_500ms")
    if stalls is not None and stalls.is_integer():
      counted_stalls += int(stalls)
      counted_reports += 1
    count, total_ms = number(fields, "camera_intervals"), number(fields, "camera_interval_sum_ms")
    short, medium = number(fields, "camera_gaps_100ms"), number(fields, "camera_gaps_250ms")
    if (count is not None and short is not None and medium is not None and total_ms is not None
        and count.is_integer() and short.is_integer() and medium.is_integer() and medium <= short <= count
        and (total_ms > 0) == (count > 0)):
      intervals += int(count)
      interval_ms += total_ms
      gaps_100 += int(short)
      gaps_250 += int(medium)
      interval_reports += 1
    delay = number(fields, "camera_decode_to_display_max_ms")
    if delay is not None and (display_delay is None or delay > display_delay):
      display_delay = delay
    current = {}
    for name, key in STAGES:
      value = number(fields, key)
      if value is None:
        continue
      current[name] = value
      if value > stage_peaks.get(name, (0, None))[0]:
        stage_peaks[name] = value, match[1]
      if gap >= 500:
        # The gap can finish at the decoder one report before presentation.
        # Allow one camera period for the difference at a 20 Hz source.
        stage_reports[name] += 1
        stage_pauses[name] += max(value, previous.get(name, 0)) >= 450
    previous = current
    age = number(fields, "camera_display_age_ms")
    if age is not None and (peak_display_age is None or age > peak_display_age):
      peak_display_age = age
    yuv = number(fields, "camera_yuv_frames")
    rgb = number(fields, "camera_rgb_frames")
    if yuv is not None and rgb is not None and yuv.is_integer() and rgb.is_integer():
      yuv_frames += int(yuv)
      rgb_frames += int(rgb)
      mode_reports += 1
  if not rates:
    raise ValueError(f"No eligible camera reports in the selected C4 log/window (hidden {hidden}, incomplete {invalid}).")

  rate = median(rates)
  gap_result = f"{longest_gap:.2f} ms ({longest_gap - BASELINE_GAP_MS:+.2f} ms)" if longest_gap else "no completed interval"
  mode = "unavailable"
  if mode_reports:
    total = yuv_frames + rgb_frames
    share = f"{100 * yuv_frames / total:.1f}%" if total else "n/a"
    mode = f"{share} YUV ({yuv_frames} YUV, {rgb_frames} RGB, {mode_reports}/{len(rates)} reports with counts)"
  current_window = "entire file" if window is None else " to ".join(window)
  rows = [
    f"Reference: {BASELINE_WINDOW} ({BASELINE_REPORTS} eligible reports; the old log has no separate touch-menu flag)",
    f"Comparison: {current_window} ({len(rates)} eligible reports, {hidden} hidden, {invalid} incomplete)",
    f"Median camera display FPS: {BASELINE_FPS:.2f} -> {rate:.2f} ({rate - BASELINE_FPS:+.2f} fps)",
    f"Longest completed camera display gap: {BASELINE_GAP_MS:.2f} ms -> {gap_result}" + (f" at {longest_clock}" if longest_clock else ""),
    f"Reports with a completed display gap >= 500 ms: {pauses}/{len(rates)} ({pauses/len(rates):.2%})",
    f"Reports with a completed display gap >= 1000 ms: {long_pauses}/{len(rates)} ({long_pauses/len(rates):.2%})",
  ]
  if intervals:
    rows.append(f"Camera FPS over completed intervals: {1000 * intervals / interval_ms:.2f} "
                + f"({intervals} intervals, {interval_reports}/{len(rates)} reports with counts)")
    rows.append(f"Camera intervals >= 100 ms: {gaps_100} ({gaps_100/intervals:.2%}), >= 250 ms: {gaps_250} ({gaps_250/intervals:.2%})")
  if counted_reports:
    rows.append(f"Completed camera stalls >= 500 ms: {counted_stalls} ({counted_reports}/{len(rates)} reports with counts)")
  if display_delay is not None:
    rows.append(f"Longest decode-to-display time on Pi: {display_delay:.2f} ms")
  for name, (value, clock) in stage_peaks.items():
    rows.append(f"Longest completed {name} gap: {value:.2f} ms at {clock}")
  if stage_reports:
    counts = ", ".join(f"{name} {stage_pauses[name]}/{total}" for name, total in stage_reports.items())
    rows.append(f"Display gaps >= 500 ms with a stage gap >= 450 ms in the same or preceding report: {counts}")
  if peak_display_age is not None and (not longest_gap or peak_display_age > longest_gap):
    rows.append(f"Sampled gap still in progress: at least {peak_display_age:.2f} ms since the last camera presentation.")
  rows.append(f"Presented camera frames by path: {mode}")
  rows.append("Time windows use C4 feedback receipt time. Completed gaps are recorded on the next camera presentation.")
  return "\n".join(rows)


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("log", type=Path, help="C4 cluster_debug.log with per-second Pi feedback")
  parser.add_argument("--window", nargs=2, metavar=("START", "END"), type=clock_time,
                      help="inclusive C4 log times (HH:MM:SS); default is the entire drive log")
  args = parser.parse_args()
  try:
    with args.log.open(encoding="utf-8", errors="replace") as lines:
      result = compare(lines, tuple(args.window) if args.window else None)
  except (OSError, ValueError) as exc:
    parser.exit(1, f"{exc}\n")
  print(result)


if __name__ == "__main__":
  main()

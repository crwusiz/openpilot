"""Shared, dependency-free camera metrics for dashboard exports and offline comparisons."""

from collections import Counter
from dataclasses import dataclass, field
from math import isfinite
import re
from typing import NamedTuple


REPORT = re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[CLUSTER_H264_PI_PERF\] ")
CONNECTION = re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[CLUSTER_H264_(?:CONNECTED\]|(?:DISCONNECTED|ERROR)\] codec=h264 \| "
                        + r"phase=(scene_state|network_budget|receiver_feedback|video_transport)\b)")


def _seconds(clock: str) -> int:
  hour, minute, second = map(int, clock.split(":"))
  return hour * 3600 + minute * 60 + second


@dataclass
class CameraSessions:
  """Keep reconnection time separate from completed camera intervals."""
  starts: int = 0
  endings: Counter[str] = field(default_factory=Counter)
  reconnect_s: list[int] = field(default_factory=list)
  report_gap_s: list[int] = field(default_factory=list)
  _ended: int | None = None
  _last_visible: int | None = None
  _waiting: bool = False

  def boundary(self):
    self._ended = self._last_visible = None
    self._waiting = False

  def connection(self, clock: str, phase: str | None):
    now = _seconds(clock)
    if phase:
      if self._ended is None:  # Several workers can report the same teardown.
        self.endings[phase] += 1
        self._ended = now
      self._waiting = False
    else:
      self.starts += 1
      if self._ended is not None:
        self.reconnect_s.append((now - self._ended) % 86400)
        self._waiting = True
        self._ended = None
      else:
        self.boundary()

  def visible(self, clock: str):
    now = _seconds(clock)
    if self._waiting and self._last_visible is not None:
      self.report_gap_s.append((now - self._last_visible) % 86400)
    self.boundary()
    self._last_visible = now


def number(fields: dict[str, str], key: str, *, minimum=0) -> float | None:
  try:
    value = float(fields[key])
  except (KeyError, ValueError, TypeError, OverflowError):
    return None
  return value if isfinite(value) and value >= minimum else None


def counter(fields: dict[str, str], key: str) -> int | None:
  value = number(fields, key)
  return int(value) if value is not None and value.is_integer() and value <= 1e9 else None


class CameraIntervals(NamedTuple):
  count: int
  total_ms: float
  gaps_100: int
  gaps_250: int


def interval_counts(fields: dict[str, str]) -> CameraIntervals | None:
  count = counter(fields, "camera_intervals")
  total_ms = number(fields, "camera_interval_sum_ms")
  short, medium = counter(fields, "camera_gaps_100ms"), counter(fields, "camera_gaps_250ms")
  if (count is None or total_ms is None or short is None or medium is None or not medium <= short <= count
      or (total_ms > 0) != (count > 0) or (count and total_ms < 0.01) or total_ms > 1e9):
    return None
  return CameraIntervals(count, total_ms, short, medium)


@dataclass
class DisplayDrops:
  """Count observed Pi frame outcomes after decoding, independent of the target FPS."""
  queued: int = 0
  skipped: int = 0
  replaced: int = 0
  shown: int = 0
  reports: int = 0

  def observe(self, clock, fields, previous, current):
    # Only these two counters are session totals. A hidden view, filter
    # boundary or reconnect clears previous in the caller.
    queued = counter(fields, "dropped_display")
    skipped = counter(fields, "skipped_rgb")
    if queued is None or skipped is None:
      return
    now = _seconds(clock)
    current["drops"] = now, queued, skipped
    if "drops" not in previous:
      return
    last, old_queued, old_skipped = previous["drops"]
    # Feedback is nominally 1 Hz, with whole-second C4 receipt times.
    if (now - last) % 86400 > 2 or queued < old_queued or skipped < old_skipped:
      return
    replaced = counter(fields, "pending_replaced_frames")
    yuv, rgb = counter(fields, "camera_yuv_frames"), counter(fields, "camera_rgb_frames")
    if replaced is None or yuv is None or rgb is None:
      return
    # yuv_stale_skipped already contributes to dropped_display.
    self.queued += queued - old_queued
    self.skipped += skipped - old_skipped
    self.replaced += replaced
    self.shown += yuv + rgb
    self.reports += 1

  @property
  def dropped(self):
    return self.queued + self.skipped + self.replaced

  def summary(self, eligible):
    dropped = self.dropped
    total = dropped + self.shown
    share = f"{dropped / total:.2%}" if total else "n/a"
    return (f"Pi post-decode drops: {dropped}/{total} observed outcomes ({share}), queue {self.queued}, "
            + f"RGB skipped {self.skipped}, pending replaced {self.replaced}, displayed {self.shown} "
            + f"({self.reports}/{eligible} visible reports with adjacent counters)")


@dataclass
class CameraSummary:
  """Compact, numeric-only summary of the scanned portion of the C4 log."""
  sessions: CameraSessions = field(default_factory=CameraSessions)
  drops: DisplayDrops = field(default_factory=DisplayDrops)
  previous: dict = field(default_factory=dict)
  first: str = ""
  last: str = ""
  reports: int = 0
  incomplete: int = 0
  intervals: int = 0
  interval_ms: float = 0.0
  gaps_100: int = 0
  gaps_250: int = 0
  stalls: int = 0
  max_gap_ms: float = 0.0
  rtp_reports: int = 0
  rtp_pauses: int = 0

  def observe(self, stamp: str, message: str):
    if match := CONNECTION.match(message):
      self.sessions.connection(match[1], match[2])
      self.previous = {}
      return
    match = REPORT.match(message)
    if match is None or "camera_display_fps=" not in message:
      return
    fields = dict(part.split("=", 1) for part in message[match.end():].split(" | ") if "=" in part)
    previous, self.previous = self.previous, {}
    if any(fields.get(name) != "0" for name in ("camera_view_hidden", "park_page_visible", "screen_off")):
      self.sessions.boundary()
      return
    counts = interval_counts(fields)
    stalls = counter(fields, "camera_stalls_500ms")
    gap = number(fields, "camera_display_gap_max_ms")
    if (counts is None or stalls is None or stalls > counts.gaps_250 or gap is None or gap > counts.total_ms
        or number(fields, "camera_display_fps") is None):
      self.incomplete += 1
      self.sessions.boundary()
      return

    self.sessions.visible(match[1])
    self.drops.observe(match[1], fields, previous, self.previous)
    self.first = self.first or stamp
    self.last = stamp
    self.reports += 1
    self.intervals += counts.count
    self.interval_ms += counts.total_ms
    self.gaps_100 += counts.gaps_100
    self.gaps_250 += counts.gaps_250
    self.stalls += stalls
    self.max_gap_ms = max(self.max_gap_ms, gap)
    if (rtp := number(fields, "rtp_gap_max_ms")) is not None:
      self.rtp_reports += 1
      self.rtp_pauses += rtp >= 500

  def header(self) -> str:
    if not self.reports:
      return ""
    # Feedback may still arrive during a stall. No interval is complete
    # until the next camera frame reaches the display.
    seconds = self.interval_ms / 1000
    fps = f"{self.intervals / seconds:.2f}" if seconds else "n/a"
    per_minute = f"{60 * self.stalls / seconds:.2f}" if seconds else "n/a"
    peak = f"{self.max_gap_ms:.2f}" if seconds else "n/a"
    lines = [
      f"# CLUSTER visible camera (scanned swaglog) {self.first} to {self.last} | reports={self.reports} | incomplete={self.incomplete}",
      f"# CLUSTER intervals={self.intervals} | interval_s={seconds:.2f} | fps={fps}"
      + f" | gaps_100ms={self.gaps_100} | gaps_250ms={self.gaps_250} | stalls_500ms={self.stalls}"
      + f" | stalls_500ms_per_min={per_minute} | max_gap_ms={peak}",
    ]
    outcomes = self.drops.dropped + self.drops.shown
    if outcomes:
      lines.append(f"# CLUSTER post_decode_drops={self.drops.dropped}/{outcomes} ({self.drops.dropped / outcomes:.2%})"
                   + f" | adjacent_reports={self.drops.reports}/{self.reports}")
    if self.rtp_reports:
      lines.append(f"# CLUSTER rtp_gap_500ms_reports={self.rtp_pauses}/{self.rtp_reports}")
    if self.sessions.endings:
      gaps = self.sessions.report_gap_s
      lines.append(f"# CLUSTER session_ends={sum(self.sessions.endings.values())} | reconnect_report_gaps={len(gaps)}"
                   + (f" | total_s={sum(gaps)} | max_s={max(gaps)} (excluded from intervals)" if gaps else ""))
    return "\n".join(lines) + "\n"

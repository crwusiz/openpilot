"""Compare Pi camera presentation with the Dec 11 clip and recorded drives in D."""

import argparse
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import time
from itertools import pairwise
import json
from math import isfinite
from pathlib import Path
import re
from statistics import fmean, median
import sys
from types import SimpleNamespace
import warnings


# Per-report median and longest completed camera-to-camera interval from the
# C4 feedback log, using the same clock filter as --window (inclusive).
BASELINE_WINDOW = "2026-12-11 15:59:31 to 16:00:27"
BASELINE_REPORTS = 57
BASELINE_FPS = 8.99
BASELINE_GAP_MS = 2744.31
# Visible camera in D across all segments. Use completed interval time.
DRIVE_REFERENCES = (
  SimpleNamespace(date="2026-12-16", intervals=95_082, interval_ms=5_806_849.63, stalls=1456, gap_ms=1436.01, rtp_rate=1175 / 5784),
  SimpleNamespace(date="2026-12-17", intervals=227_547, interval_ms=12_653_833.58, stalls=1003, gap_ms=2070.56, rtp_rate=287 / 12596),
  SimpleNamespace(date="2026-12-19", intervals=151_852, interval_ms=8_357_126.05, stalls=756, gap_ms=2762.74, rtp_rate=329 / 8324),
)
# Repeated session resets on Dec 18 cut short the measured display intervals.
# Compare complete collections against that day using the full D time.
CONTINUITY_REFERENCES = (
  SimpleNamespace(date="2026-12-18", drive_s=10_885.02, intervals=142_390, interval_ms=7_746_000.94, starts=987),
  SimpleNamespace(date="2026-12-19", drive_s=8_542.91, intervals=151_852, interval_ms=8_357_126.05, starts=3),
)
STAGES = (("RTP", "rtp_gap_max_ms"), ("reassembly", "jitter_output_gap_max_ms"), ("decode", "decoded_gap_max_ms"),
          ("TCP state", "state_gap_max_ms"), ("consecutive RTP", "rtp_contiguous_gap_max_ms"))
REPORT = re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[CLUSTER_H264_PI_PERF\] ")
SENDER = re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[CLUSTER_H264_(PERF|SEND_PERF)\] ")
CONNECTION = re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[CLUSTER_H264_(?:CONNECTED\]|(?:DISCONNECTED|ERROR)\] codec=h264 \| "
                        + r"phase=(scene_state|network_budget|receiver_feedback|video_transport)\b)")


GEAR_AGE_NS = 250_000_000
FEEDBACK_AGE_NS = 3_000_000_000
NAVIGATION = SimpleNamespace(window_ns=5_000_000_000, max_age_ns=1_500_000_000, groups=("inactive", "no-guidance", "TMAP", "NAVER"))


def navigation_group(nav):
  if not nav.connected:
    return None
  if not nav.active:
    return None if nav.guidanceValid else "inactive"
  if not nav.guidanceValid:
    return "no-guidance"
  return {0: "TMAP", 1: "NAVER"}.get(nav.naviType)


def stable_navigation(samples, stamp):
  """Require five seconds of the same session and guidance state, using past samples only."""
  i = bisect_right(samples, stamp, key=lambda row: row[0])
  if not i:
    return None
  _, session, group = samples[i - 1]
  end = stamp
  for j in range(i - 1, -1, -1):
    at, previous_session, previous_group = samples[j]
    if end - at > NAVIGATION.max_age_ns or previous_session != session or previous_group != group:
      break
    if stamp - at >= NAVIGATION.window_ns:
      return group
    end = at
  return None


@dataclass
class NavigationTiming:
  intervals: int = 0
  interval_ms: float = 0
  stalls: int = 0
  kernel_ms: list[float] = field(default_factory=list)

  def summary(self, group):
    seconds = self.interval_ms / 1000
    kernel = f"{median(self.kernel_ms):.2f} ms (n={len(self.kernel_ms)})" if self.kernel_ms else "unknown"
    return (f"  {group}: {seconds:.2f} s, {self.intervals / seconds:.2f} FPS, >=500 ms: {self.stalls} "
            + f"({self.stalls * 60 / seconds:.2f}/min), median kernel gap at RTP peak: {kernel}")


@dataclass
class DriveFeedback:
  """Count D time outside regular Pi reports, separate from measured display intervals."""
  drive_ns: int = 0
  initial_ns: int = 0
  stale_ns: int = 0
  longest_ns: int = 0
  segments: int = 0
  incomplete_segments: int = 0
  _last_report: int | None = None
  _run: int = 0

  def new_span(self):
    self._last_report = None
    self._run = 0

  def observe(self, gears, messages):
    reports = sorted(t for t, line in messages if REPORT.match(line) and "camera_display_fps=" in line)
    for (start, was_driving), (end, driving) in pairwise(gears):
      if not (was_driving and driving and 0 < end - start <= GEAR_AGE_NS):
        self._run = 0
        continue
      self.drive_ns += end - start
      # Each valid gear interval is shorter than the feedback timeout.
      # A report anywhere inside it covers the rest of that interval.
      i = bisect_right(reports, start)
      last = reports[i - 1] if i else self._last_report
      until = min(end, reports[i]) if i < len(reports) else end
      if last is None:
        self.initial_ns += until - start
      else:
        stale = max(0, until - max(start, last + FEEDBACK_AGE_NS))
        self.stale_ns += stale
        self._run = self._run + stale if stale else 0
        self.longest_ns = max(self.longest_ns, self._run)
        if until < end:
          self._run = 0
    if reports:
      self._last_report = reports[-1]

  def summary(self):
    warning = (f"Partial drive: {self.incomplete_segments}/{self.segments} rlogs failed to parse completely. "
               + "Metrics cover readable records only.\n") if self.incomplete_segments else ""
    return (warning + f"D with continuous gear samples: {self.drive_ns / 1e9:.2f} s, before first Pi report in each log span: "
            + f"{self.initial_ns / 1e9:.2f} s, Pi report age > {FEEDBACK_AGE_NS / 1e9:g} s: {self.stale_ns / 1e9:.2f} s "
            + f"(longest {self.longest_ns / 1e9:.2f} s). Missing reports do not measure a camera freeze.")


def camera_lines(path: Path, *, drive_only: bool = False, feedback: DriveFeedback | None = None, with_navigation: bool = False) -> Iterable[str | None]:
  """Read camera reports. None separates disjoint groups of driving samples."""
  if not path.is_dir() and path.suffix != ".zst":
    if drive_only:
      raise ValueError("--drive-only needs rlog.zst or a drive folder containing carState.")
    with path.open(encoding="utf-8", errors="replace") as source:
      yield from source
    return

  import capnp
  import zstandard
  from openpilot.cereal import log

  def segment_key(segment):
    route, _, index = str(segment.parent).rpartition("--")
    return route, int(index) if index.isdecimal() else -1

  def reports(segment, gears):
    with segment.open("rb") as compressed, zstandard.ZstdDecompressor().stream_reader(compressed) as reader:
      for event in log.Event.read_multiple_bytes(reader.read()):
        kind = event.which()
        if drive_only and kind == "carState":
          gears.append((event.logMonoTime, event.valid and event.carState.gearShifter == "drive"))
        if drive_only and with_navigation and kind == "naviTbt":
          nav = event.naviTbt
          navigation.append((event.logMonoTime, nav.sessionId, navigation_group(nav) if event.valid else None))
        if kind != "logMessage" or "[CLUSTER_H264_" not in event.logMessage:
          continue
        try:
          record = json.loads(event.logMessage)
        except ValueError:
          continue
        message = record.get("msg") if isinstance(record, dict) else None
        if isinstance(message, str) and (REPORT.match(message) or CONNECTION.match(message) or SENDER.match(message)):
          yield event.logMonoTime, message

  previous_route, previous_index = None, -1
  interrupted = False
  gears = []
  navigation = []
  segments = sorted(path.rglob("rlog.zst"), key=segment_key) if path.is_dir() else [path]
  for segment in segments:
    route, index = segment_key(segment)
    if interrupted or route != previous_route or index != previous_index + 1:
      gears.clear()
      navigation.clear()
      if feedback is not None:
        feedback.new_span()
      if previous_route is not None:
        yield None
    previous_route, previous_index = route, index
    interrupted = False
    if feedback is not None:
      feedback.segments += 1
    messages = []
    try:
      for stamp, message in reports(segment, gears):
        if drive_only:
          messages.append((stamp, message))
        else:
          yield message
    except (capnp.KjException, zstandard.ZstdError) as error:
      # Keep decoded reports but never bridge the missing tail with
      # counters, gear or navigation state from the next segment.
      interrupted = True
      if feedback is not None:
        feedback.incomplete_segments += 1
      warnings.warn(f"Incomplete camera data in {segment}: {str(error).splitlines()[0]}", stacklevel=2)
    if drive_only:
      # Services can be interleaved out of timestamp order. Use only a
      # preceding valid drive sample, never a future or stale gear reading.
      gears.sort(key=lambda gear: gear[0])
      navigation.sort(key=lambda row: row[0])
      if feedback is not None:
        feedback.observe(gears, messages)
      for stamp, message in sorted(messages, key=lambda item: item[0]):
        i = bisect_right(gears, stamp, key=lambda gear: gear[0]) - 1
        driving = i >= 0 and gears[i][1] and stamp - gears[i][0] <= GEAR_AGE_NS
        if driving and navigation and REPORT.match(message) and (group := stable_navigation(navigation, stamp)):
          message += f" | c4_navigation={group}"
        yield message if driving else None
      gears = gears[-1:]
      if navigation:
        cut = navigation[-1][0] - NAVIGATION.window_ns - NAVIGATION.max_age_ns
        navigation = [row for row in navigation if row[0] >= cut]


def clock_time(value: str) -> str:
  try:
    clock = time.fromisoformat(value)
  except ValueError as exc:
    raise argparse.ArgumentTypeError("use a 24-hour time as HH:MM:SS") from exc
  if value != clock.strftime("%H:%M:%S"):
    raise argparse.ArgumentTypeError("use a 24-hour time as HH:MM:SS")
  return value


def number(fields: dict[str, str], key: str, *, minimum=0) -> float | None:
  try:
    value = float(fields[key])
  except (KeyError, ValueError, TypeError, OverflowError):
    return None
  return value if isfinite(value) and value >= minimum else None


def counter(fields: dict[str, str], key: str) -> int | None:
  value = number(fields, key)
  return int(value) if value is not None and value.is_integer() and value <= 1e9 else None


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
    # boundary or reconnect clears previous in the main report loop.
    queued = counter(fields, "dropped_display")
    skipped = counter(fields, "skipped_rgb")
    if queued is None or skipped is None:
      return
    hour, minute, second = map(int, clock.split(":"))
    now = hour * 3600 + minute * 60 + second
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

  def summary(self, eligible):
    dropped = self.queued + self.skipped + self.replaced
    total = dropped + self.shown
    share = f"{dropped / total:.2%}" if total else "n/a"
    return (f"Pi post-decode drops: {dropped}/{total} observed outcomes ({share}), queue {self.queued}, "
            + f"RGB skipped {self.skipped}, pending replaced {self.replaced}, displayed {self.shown} "
            + f"({self.reports}/{eligible} visible reports with adjacent counters)")


def rtp_gap_stage(fields):
  """Attribute only the largest completed gap, using data for that same pair."""
  step = number(fields, "rtp_gap_seq_step")
  if step is None or not step.is_integer() or step > 65535:
    return "unmatched"
  if step != 1:
    return "non-consecutive"
  kernel, read, dispatch, prev, write = (number(fields, "rtp_gap_" + key + "_ms")
                                         for key in ("kernel", "socket_wait", "dispatch", "prev_wait", "write"))
  if kernel is None or read is None or dispatch is None or prev is None:
    return "unmatched"
  # The interval between application callbacks must agree with the kernel
  # interval plus the change in local delay. Do not compare device clocks.
  gap = number(fields, "rtp_gap_max_ms")
  if gap is None or abs(kernel + read + dispatch - prev - gap) > 5:
    return "unmatched"
  if kernel <= 100 and read >= 350:
    return "Pi socket read"
  if kernel <= 100 and dispatch >= 350:
    return "Pi dispatch"
  if write is None:
    return "unmatched"
  if kernel >= 450 and write <= 100:
    return "C4 handoff to Pi kernel"
  if kernel >= 450 and write >= 450:
    return "at or before C4 handoff"
  return "mixed"


def rtp_link_evidence(fields):
  """Cross-check an already matched C4 handoff to Pi kernel gap with the first UDP probe."""
  path = number(fields, "rtp_preprobe_path_ms")
  delay = number(fields, "rtp_gap_probe_delay_ms")
  echo = number(fields, "rtp_probe_echo_submitted")
  kernel = number(fields, "rtp_gap_kernel_ms")
  prev_wait = number(fields, "rtp_gap_prev_wait_ms")
  if (path is None or delay is None or kernel is None or prev_wait is None or echo not in (0, 1)
      or delay < 100 or delay > 10_000 or path > 10_000 or path + 5 < prev_wait):
    return "unmatched probe"
  # Use only durations. The first probe path includes the previous RTP forward
  # trip and the reverse request to C4, so it cannot isolate either radio hop.
  if path >= 250:
    return "previous RTP or return to C4 delayed"
  if path > 100 or delay + path + 100 > kernel:
    return "insufficient early probe window"
  if not echo:
    return "C4 echo send error"
  first = number(fields, "rtp_gap_probe_first_ms")
  acks = number(fields, "rtp_gap_probe_acks")
  if first is None:
    if acks != 0 or "rtp_gap_probe_first_ms" in fields:
      return "first echo timing unknown"
  elif not acks or first + delay > (number(fields, "rtp_gap_max_ms") or 0) + 5:
    return "inconsistent echo timing"
  elif first <= 100 and prev_wait + delay + first <= kernel:
    return "small UDP round trip fast during media gap"
  elif first < 250:
    return "intermediate echo delay"
  # The request reached C4 early, but the Pi saw no prompt echo. TCP updates
  # may have been buffered, so report progress without assigning RF causality.
  updates = number(fields, "rtp_gap_tcp_updates")
  if updates is None or not updates.is_integer():
    return "echo delayed or absent, TCP unknown"
  return "echo delayed or absent, TCP progressed" if updates else "echo delayed or absent, TCP also quiet"


def wifi_sample(fields, host="pi"):
  """Return recent radio samples with ages measured by the local host."""
  age_key = "pi_resource_age_ms" if host == "pi" else "c4_wifi_age_ms"
  age = number(fields, age_key)
  if age is None or age > 5000:
    return {}
  sample = {}
  freq = number(fields, f"{host}_wifi_freq_mhz")
  signal = number(fields, f"{host}_wifi_signal_dbm", minimum=-150)
  if freq is not None and 2000 <= freq <= 71000 and freq.is_integer():
    sample[f"{host}_wifi_freq_mhz"] = int(freq)
  if signal is not None and signal < 0:
    sample[f"{host}_wifi_signal_dbm"] = signal
  if host == "c4":
    good, bad = counter(fields, "c4_wifi_tx_good"), counter(fields, "c4_wifi_tx_bad")
    span = counter(fields, "c4_wifi_span_ms")
    if good is not None and bad is not None and span is not None and 0 < span <= 12_000:
      sample.update(c4_wifi_tx_good=good, c4_wifi_tx_bad=bad, c4_wifi_span_ms=span)
  if sample:
    sample[age_key] = age
  return sample


def camera_gap_timing(fields, gap):
  """Read the longest completed display interval independently of per-second RTP peaks."""
  count = counter(fields, "camera_gap_rtp_count")
  total = number(fields, "camera_gap_rtp_total_ms")
  longest = number(fields, "camera_gap_rtp_max_ms")
  tail = number(fields, "camera_gap_rtp_to_decode_ms")
  display = number(fields, "camera_gap_decode_to_display_ms")
  if count is None or total is None or longest is None or display is None or longest > total:
    return None
  if count == 0:
    if total or longest or "camera_gap_rtp_to_decode_ms" in fields:
      return None
  elif tail is None or total > longest * count + 1:
    return None
  # The matched, clipped intervals are disjoint. Allow for log rounding.
  if total + (tail or 0) + display > gap + 0.1:
    return None
  return count, total, longest, tail, display


class RtpGapSummary:
  """Accumulate one peak per visible feedback report. Keep event detail opt-in."""

  def __init__(self, details):
    self.stages, self.evidence, self.interfaces = Counter(), Counter(), Counter()
    self.paths = []
    self.details = [] if details else None
    self.counts = Counter()

  def observe(self, clock, fields):
    stage = rtp_gap_stage(fields)
    self.stages[stage] += 1
    counts = self.counts
    # Local receive counters remain useful when the two probe windows
    # cannot be matched reliably across hosts.
    span, packets = number(fields, "rtp_pi_rx_span_ms"), counter(fields, "rtp_pi_rx_packets")
    if span is not None and span >= 100 and packets is not None and span <= (number(fields, "rtp_gap_max_ms") or 0):
      counts["pi_samples"] += 1
      counts["pi_quiet"] += packets == 0
    drops = counter(fields, "rtp_gap_socket_drops")
    if drops is not None:
      counts["drop_samples"] += 1
      counts["drop_events"] += drops > 0
      counts["drops"] += drops
    updates = counter(fields, "rtp_gap_tcp_updates")
    if updates is not None:
      counts["tcp_observed"] += 1
      counts["tcp_progress"] += updates > 0
    sent, acks = counter(fields, "rtp_gap_probe_sent"), counter(fields, "rtp_gap_probe_acks")
    valid = sent is not None and acks is not None and 0 < sent <= 3 and acks <= sent
    if valid:
      counts["probes"] += 1
      counts["replies"] += bool(acks)
      rtt = number(fields, "rtp_gap_probe_min_ms")
      if acks and rtt is not None and rtt <= 100:
        counts["quick"] += 1
      if sent == 3:
        seen, echoed = counter(fields, "rtp_probe_c4_seen"), counter(fields, "rtp_probe_c4_echoes")
        pi_ms, c4_ms = number(fields, "rtp_probe_pi_span_ms"), number(fields, "rtp_probe_c4_span_ms")
        gap = number(fields, "rtp_gap_max_ms")
        if (seen is not None and echoed is not None and acks <= echoed <= seen <= sent and pi_ms is not None
            and gap is not None and 200 <= pi_ms <= gap <= 10_000):
          counts["groups"] += 1
          counts["all_seen"] += seen == sent
          counts["all_echoed"] += echoed == sent
          counts["seen_no_reply"] += seen == sent and acks == 0
          if seen == sent and c4_ms is not None and c4_ms <= 10_000:
            counts["spans"] += 1
            counts["bunched"] += c4_ms <= 50
      path_ms = number(fields, "rtp_preprobe_path_ms")
      if path_ms is not None and path_ms <= 10_000 and number(fields, "rtp_gap_seq_step") == 1:
        self.paths.append(path_ms)
    reason = ""
    if stage == "C4 handoff to Pi kernel":
      prev, following = counter(fields, "rtp_gap_prev_1ms"), counter(fields, "rtp_gap_next_1ms")
      if prev and following:
        counts["edges"] += 1
        counts["busy"] += max(prev, following) > 4
      if valid:
        reason = rtp_link_evidence(fields)
        self.evidence[reason] += 1
        outstanding = counter(fields, "rtp_probe_tcp_unacked")
        age_ms = number(fields, "rtp_probe_tcp_last_ack_ms")
        if outstanding is not None and age_ms is not None:
          counts["ack_samples"] += 1
          counts["stalled_acks"] += outstanding > 0 and age_ms >= 200
        if sent == 3:
          retrans = counter(fields, "rtp_probe_tcp_retrans_delta")
          span_ms = number(fields, "rtp_probe_tcp_span_ms")
          kernel_ms = number(fields, "rtp_gap_kernel_ms")
          if retrans is not None and span_ms is not None and kernel_ms is not None and 100 <= span_ms <= kernel_ms:
            counts["tcp_windows"] += 1
            counts["retrans_windows"] += retrans > 0
            counts["retrans_segments"] += retrans
          self._interfaces(fields)
    if self.details is not None:
      keys = ("gap_max_ms", "gap_seq_step", "gap_write_ms", "gap_write_age_ms", "shared_gaps",
              "gap_prev_1ms", "gap_next_1ms", "gap_kernel_ms", "gap_socket_wait_ms",
              "gap_dispatch_ms", "gap_prev_wait_ms", "gap_socket_drops", "gap_tcp_updates", "gap_tcp_max_ms", "gap_probe_sent", "gap_probe_acks",
              "gap_probe_delay_ms", "preprobe_path_ms", "probe_echo_submitted", "gap_probe_first_ms", "gap_probe_min_ms",
              "probe_pi_span_ms", "probe_c4_seen", "probe_c4_echoes", "probe_c4_span_ms",
              "probe_tcp_unacked", "probe_tcp_last_ack_ms", "probe_tcp_rtt_ms", "probe_tcp_notsent_bytes", "probe_tcp_span_ms",
              "probe_tcp_retrans_delta", "c4_tx_span_ms", "c4_tx_packets", "c4_tx_bytes", "c4_tx_errors", "c4_tx_dropped",
              "pi_rx_span_ms", "pi_rx_packets", "pi_rx_bytes", "pi_rx_errors", "pi_rx_dropped")
      metrics = [f"{k}={x:g}" for k in keys if (x := number(fields, "rtp_" + k)) is not None]
      if (end := number(fields, "rtp_gap_kernel_end_s")) is not None:
        metrics.append(f"gap_kernel_end_s={end:.3f}")
      metrics.extend(f"{key}={value:g}" for key, value in wifi_sample(fields).items())
      metrics.extend(f"{key}={value:g}" for key, value in wifi_sample(fields, "c4").items())
      if (ps := fields.get("c4_wifi_ps")) in ("already_off", "disabled", "unavailable", "restored"):
        metrics.append(f"c4_wifi_ps={ps}")
      self.details.append(" | ".join([clock, stage] + ([reason] if reason else []) + metrics))

  def _interfaces(self, fields):
    # Device counters include other traffic. Compare only the first-to-third
    # probe windows with a prompt return path and similar sample durations.
    path = number(fields, "rtp_preprobe_path_ms")
    tx_ms, rx_ms = number(fields, "rtp_c4_tx_span_ms"), number(fields, "rtp_pi_rx_span_ms")
    tx, rx = counter(fields, "rtp_c4_tx_packets"), counter(fields, "rtp_pi_rx_packets")
    if (path is None or path > 100 or tx is None or rx is None or tx_ms is None or rx_ms is None
        or min(tx_ms, rx_ms) < 100 or abs(tx_ms - rx_ms) > 100):
      return
    label = ("C4 TX active" if tx else "C4 TX quiet") + (" / Pi RX active" if rx else " / Pi RX quiet")
    self.interfaces[label] += 1
    for direction in ("c4_tx", "pi_rx"):
      errors = counter(fields, f"rtp_{direction}_errors")
      dropped = counter(fields, f"rtp_{direction}_dropped")
      if errors is not None and dropped is not None:
        self.counts[direction] += 1
        self.counts[direction + "_issues"] += errors + dropped > 0

  def rows(self, timed):
    c = self.counts
    if self.stages and (timed or c["tcp_observed"] or c["probes"] or c["drop_samples"] or c["edges"]):
      yield "RTP gap stages (one peak per report): " + ", ".join(f"{k} {n}" for k, n in sorted(self.stages.items()))
    if c["tcp_observed"]:
      yield f"TCP state updates during measured RTP gaps: {c['tcp_progress']}/{c['tcp_observed']} reports"
    if c["pi_samples"]:
      yield f"Pi interface received no packets in the local probe window (all traffic, >= 100 ms): {c['pi_quiet']}/{c['pi_samples']} reports"
    if c["probes"]:
      yield (f"UDP round trip completed during RTP gap: {c['replies']}/{c['probes']} reports, "
             + f"within 100 ms: {c['quick']}/{c['probes']}")
    if self.paths:
      yield ("Last RTP write through first probe reception excluding Pi wait (consecutive RTP): "
             + f"median {median(self.paths):.2f} ms over {len(self.paths)} reports")
    if c["groups"]:
      yield (f"Three UDP queries sent over >= 200 ms on Pi: all seen by C4 at feedback {c['all_seen']}/{c['groups']}, "
             + f"all echoes submitted {c['all_echoed']}/{c['groups']}")
    if c["all_seen"]:
      # A query can reach C4 after the video resumes. This is not a loss count.
      yield f"No reply before RTP resumed on Pi among groups fully seen by C4 at feedback: {c['seen_no_reply']}/{c['all_seen']}"
    if c["spans"]:
      yield f"All three queries arrived at the C4 event loop within 50 ms: {c['bunched']}/{c['spans']} measured groups"
    if c["drop_samples"]:
      yield f"Pi media socket drops between gap packets: {c['drops']} datagrams in {c['drop_events']}/{c['drop_samples']} measured gaps"
    if c["edges"]:
      yield f"C4 handoff to Pi kernel gaps with >4 writes in 1 ms at either edge: {c['busy']}/{c['edges']}"
    if self.evidence:
      yield "C4 handoff to Pi kernel gaps with UDP probes: " + ", ".join(f"{k} {n}" for k, n in sorted(self.evidence.items()))
    if c["ack_samples"]:
      yield f"TCP data outstanding and last ACK >= 200 ms old at first probe on C4: {c['stalled_acks']}/{c['ack_samples']}"
    if c["tcp_windows"]:
      yield f"TCP retransmissions between matching C4 probes: {c['retrans_segments']} segments in {c['retrans_windows']}/{c['tcp_windows']} windows"
    if self.interfaces:
      yield "Interface activity during matched probes (all traffic): " + ", ".join(f"{k} {n}" for k, n in sorted(self.interfaces.items()))
      for key, label in (("c4_tx", "C4 TX"), ("pi_rx", "Pi RX")):
        if c[key]:
          yield f"{label} device error/drop counters increased: {c[key + '_issues']}/{c[key]} windows"
    if self.details:
      yield "RTP gaps >= 500 ms by C4 feedback time:"
      yield from self.details


def compare(lines: Iterable[str | None], window: tuple[str, str] | None = None, *, drive_reference: bool = False,
            gap_details: bool = False, feedback: DriveFeedback | None = None) -> str:
  rates = []
  input_rates, submitted_rates, decoded_rates = [], [], []
  pacing, batches, spans, late_slots, source_gaps = [], [], [], [], []
  startup, peaks = Counter(), []
  backlog_reports = backlog_waits = 0
  backlog_ms = 0.0
  over4 = attempts = overdue = 0
  longest_gap = 0.0
  longest_clock = None
  stage_peaks = {}
  stage_reports, stage_pauses = Counter(), Counter()
  matched_display: list[tuple[str, float, int, float, float, float | None, float]] = []
  shared_alerts = Counter()
  parameter_copies = []
  state_sizes = {}
  burst_releases = burst_intervals = 0
  drops = DisplayDrops()
  delay_samples = delayed_250 = delayed_500 = 0
  delay_sum = delay_max = 0.0
  rtp_reports, rtp_pauses = Counter(), Counter()
  rtp_timed = rtp_seen = 0
  gaps = RtpGapSummary(gap_details)
  shorter_peaks = RtpGapSummary(gap_details)
  previous = {}
  pauses = long_pauses = 0
  counted_stalls = counted_reports = 0
  intervals = gaps_100 = gaps_250 = interval_reports = 0
  interval_ms = 0.0
  display_delay = None
  peak_display_age = None
  hidden = invalid = mode_reports = 0
  yuv_frames = rgb_frames = 0
  hud_jobs = hud_prepared = hud_reused = hud_reports = 0
  recovered = recovery_reports = matched_pauses = short_submissions = 0
  stale_skips = stale_reports = 0
  usage = {"pi_system_cpu_pct": ("system CPU", 100, []), "pi_cpu_pct": ("receiver CPU (100% per core)", 10000, []),
           "pi_gpu_pct": ("GPU", 100, [])}
  frequencies, signals = set(), []
  navigation_times: dict[str, NavigationTiming] = {}
  c4_frequencies, c4_signals, failed_windows = set(), [], []
  tx_windows = tx_good = tx_bad = 0
  disconnected = None
  connections = reduced = 0
  endings, reconnect_s = Counter(), []
  for line in lines:
    if line is None:
      previous, disconnected = {}, None
      continue
    match = REPORT.match(line) or CONNECTION.match(line) or SENDER.match(line)
    if match is None:
      continue
    clock = match[1]
    if window is not None:
      start, end = window
      if (start <= end and not start <= clock <= end) or (start > end and end < clock < start):
        previous, disconnected = {}, None
        continue
    fields = dict(field.split("=", 1) for field in line[match.end():].strip().split(" | ") if "=" in field)
    if match.re is CONNECTION:
      previous = {}
      if not match[2]:
        connections += 1
        target = number(fields, "bitrate_start_target_bps")
        if target is not None and target.is_integer() and 0 < target <= 1e9:
          startup[f"{int(target)} bps"] += 1
        elif fields.get("bitrate_start_target_bps") == "external":
          startup["external"] += 1
      hour, minute, second = map(int, clock.split(":"))
      seconds = hour * 3600 + minute * 60 + second
      if match[2] and disconnected is None:
        endings[match[2]] += 1
        disconnected = seconds
      elif not match[2] and disconnected is not None:
        reconnect_s.append((seconds - disconnected) % 86400)
        disconnected = None
      continue
    if match.re is SENDER:
      # C4 samples every 10 s, independently of the Pi's visible 1 s reports.
      if match[2] == "PERF":
        encoding = fields.get("state_encoding")
        state_kbps, state_fps = number(fields, "state_kbps"), number(fields, "state_fps")
        if encoding in ("json", "zlib", "zlib-prev", "zlib-prev-d2") and state_kbps and state_fps:
          size = 125 * state_kbps / state_fps
          if 0 < size <= 65552:
            state_sizes.setdefault(encoding, []).append(size)
        if (value := number(fields, "video_fps")) is not None:
          input_rates.append(value)
        if (value := number(fields, "source_seq_gaps")) is not None and value.is_integer():
          source_gaps.append(int(value))
        waits = counter(fields, "state_backlog_waits")
        wait_ms = number(fields, "state_backlog_wait_ms")
        if waits is not None and wait_ms is not None and wait_ms <= 1e9 and (waits or not wait_ms):
          backlog_reports += 1
          backlog_waits += waits
          backlog_ms += wait_ms
      else:
        if (value := number(fields, "submitted_fps")) is not None:
          submitted_rates.append(value)
        if (copies := counter(fields, "rtp_parameter_copies")) is not None:
          parameter_copies.append(copies)
        if (value := number(fields, "pacing")) in (0, 1):
          pacing.append(int(value))
          if value:
            for key, samples in (("max_batch_packets", batches), ("frame_send_span_max_ms", spans), ("late_slots", late_slots)):
              if (sample := number(fields, key)) is not None:
                samples.append(sample)
            peak, busy, count, late = (counter(fields, key) for key in ("rtp_peak_1ms", "rtp_over4_1ms", "rtp_packets", "pacing_overdue_frames"))
            if peak and count and busy is not None and late is not None and busy <= count and (peak > 4) == (busy > 0):
              peaks.append(peak)
              over4 += busy
              attempts += count
              overdue += late
      continue
    disconnected = None
    reduced += counter(fields, "feedback_reduced") == 1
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
    radio = wifi_sample(fields, "c4")
    if "c4_wifi_freq_mhz" in radio:
      c4_frequencies.add(radio["c4_wifi_freq_mhz"])
    if "c4_wifi_signal_dbm" in radio:
      c4_signals.append(radio["c4_wifi_signal_dbm"])
    if "c4_wifi_tx_bad" in radio:
      tx_windows += 1
      tx_good += radio["c4_wifi_tx_good"]
      tx_bad += radio["c4_wifi_tx_bad"]
      if radio["c4_wifi_tx_bad"] and gap_details:
        failed_windows.append(clock + " | " + " | ".join(f"{key}={value:g}" for key, value in radio.items()))
    samples = counter(fields, "camera_delay_samples")
    total = number(fields, "camera_extra_delay_sum_ms")
    peak = number(fields, "camera_extra_delay_max_ms")
    lag_250, lag_500 = counter(fields, "camera_extra_delay_250ms"), counter(fields, "camera_extra_delay_500ms")
    if (samples and total is not None and peak is not None and peak <= total <= (peak + 0.01) * samples
        and lag_250 is not None and lag_500 is not None and lag_500 <= lag_250 <= samples):
      delay_samples += samples
      delay_sum += total
      delay_max = max(delay_max, peak)
      delayed_250 += lag_250
      delayed_500 += lag_500
    if (count := counter(fields, "rtp_shared_gaps")) in (1, 2, 3):
      shared_alerts[count] += 1
    if gap >= 500 and (timing := camera_gap_timing(fields, gap)) is not None:
      matched_display.append((match[1], gap, *timing))
    if (rtp := number(fields, "rtp_gap_max_ms")) is not None:
      ps = fields.get("c4_wifi_ps", "unknown")
      if ps not in ("already_off", "disabled", "unavailable", "restored"):
        ps = "unknown"
      rtp_reports[ps] += 1
      timed, seen = number(fields, "udp_rtp_timed"), number(fields, "udp_rtp_seen")
      if timed is not None and seen is not None and timed.is_integer() and seen.is_integer() and timed <= seen:
        rtp_timed += int(timed)
        rtp_seen += int(seen)
      if rtp >= 500:
        rtp_pauses[ps] += 1
        gaps.observe(clock, fields)
      elif gap_details and gap >= 500 and rtp >= 100:
        # The first packet can arrive just before the display threshold.
        # Keep this context separate from the >= 500 ms RTP population.
        shorter_peaks.observe(clock, fields)
    if (value := number(fields, "decoded_fps")) is not None:
      decoded_rates.append(value)
    age = number(fields, "pi_resource_age_ms")
    if age is not None and age <= 5000:
      for key, (_, maximum, samples) in usage.items():
        value = number(fields, key)
        if value is not None and value <= maximum:
          samples.append(value)
      wifi = wifi_sample(fields)
      if (freq := wifi.get("pi_wifi_freq_mhz")) is not None:
        frequencies.add(freq)
      if (signal := wifi.get("pi_wifi_signal_dbm")) is not None:
        signals.append(signal)
    jobs, prepared, reused = (number(fields, key) for key in ("hud_prepare_jobs", "hud_prepared", "hud_reused"))
    if (jobs is not None and prepared is not None and reused is not None
        and jobs.is_integer() and prepared.is_integer() and reused.is_integer()):
      hud_jobs += int(jobs)
      hud_prepared += int(prepared)
      hud_reused += int(reused)
      hud_reports += 1
    if (skips := counter(fields, "yuv_stale_skipped")) is not None:
      stale_skips += skips
      stale_reports += 1
    dequeued = number(fields, "yuv_recovery_dequeued")
    if dequeued is not None and dequeued.is_integer():
      recovered += int(dequeued)
      recovery_reports += 1
    arrival = number(fields, "rtp_contiguous_gap_max_ms")
    submit = number(fields, "rtp_submit_gap_ms")
    call = number(fields, "rtp_submit_call_max_ms")
    if arrival is not None and arrival >= 450 and submit is not None and call is not None:
      matched_pauses += 1
      short_submissions += submit <= 75 and call <= 75
    if gap > longest_gap:
      longest_gap, longest_clock = gap, match[1]
    pauses += gap >= 500
    long_pauses += gap >= 1000
    stalls = counter(fields, "camera_stalls_500ms")
    count, total_ms = number(fields, "camera_intervals"), number(fields, "camera_interval_sum_ms")
    short, medium = number(fields, "camera_gaps_100ms"), number(fields, "camera_gaps_250ms")
    # A later report with many short gaps must not mask an impossible count.
    if stalls is not None and (medium is None or stalls <= medium):
      counted_stalls += stalls
      counted_reports += 1
    if (count is not None and short is not None and medium is not None and total_ms is not None
        and count.is_integer() and short.is_integer() and medium.is_integer() and medium <= short <= count
        and (total_ms > 0) == (count > 0)):
      intervals += int(count)
      interval_ms += total_ms
      gaps_100 += int(short)
      gaps_250 += int(medium)
      interval_reports += 1
      group = fields.get("c4_navigation")
      if (drive_reference and group is not None and group in NAVIGATION.groups and 0 < total_ms <= NAVIGATION.window_ns / 1e6
          and stalls is not None and stalls <= medium):
        nav_timing = navigation_times.setdefault(group, NavigationTiming())
        nav_timing.intervals += int(count)
        nav_timing.interval_ms += total_ms
        nav_timing.stalls += int(stalls)
        if (kernel := number(fields, "rtp_gap_kernel_ms")) is not None:
          nav_timing.kernel_ms.append(kernel)
    delay = number(fields, "camera_decode_to_display_max_ms")
    if delay is not None and (display_delay is None or delay > display_delay):
      display_delay = delay
    current = {}
    drops.observe(clock, fields, previous, current)
    releases = counter(fields, "jitter_burst_releases")
    if releases is not None:
      current["jitter_burst_releases"] = releases
      last = previous.get("jitter_burst_releases")
      if last is not None and releases >= last:
        burst_releases += releases - last
        burst_intervals += 1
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
  if connections:
    rows.append(f"Transport session starts: {connections}")
  if reduced:
    rows.append(f"Pi reports sent with optional diagnostics omitted: {reduced}")
  # A reconnect resets the Pi's interval clock. A high rate over the remaining
  # intervals can hide frequent outages. Boundaries follow C4 receipt time.
  if feedback is not None and feedback.drive_ns and window is None and interval_reports == len(rates):
    drive_s = feedback.drive_ns / 1e9
    rows.append(f"Reported visible camera interval time / sampled D time: {interval_ms / 1000:.2f} / {drive_s:.2f} s "
                + f"({interval_ms / 1000 / drive_s:.1%}), {intervals / drive_s:.2f} reported intervals per D second. "
                + "D includes hidden views and unreported time. Report boundaries can cross gear changes.")
    if drive_reference:
      for ref in CONTINUITY_REFERENCES:
        rows.append(f"{ref.date} -> selected drive: reported interval coverage {ref.interval_ms / 1000 / ref.drive_s:.1%} "
                    + f"-> {interval_ms / 1000 / drive_s:.1%}, intervals per D second {ref.intervals / ref.drive_s:.2f} -> {intervals / drive_s:.2f}, "
                    + f"observed session starts per D hour {ref.starts * 3600 / ref.drive_s:.2f} -> {connections * 3600 / drive_s:.2f}")
  for label, samples in (("C4 encoder input to cluster", input_rates), ("C4 submitted", submitted_rates), ("Pi decoded (visible)", decoded_rates)):
    if samples:
      rows.append(f"{label} FPS: mean {fmean(samples):.2f}, min {min(samples):.2f} ({len(samples)} reports)")
  if source_gaps:
    rows.append(f"C4 input sequence gaps: {sum(source_gaps)} ({len(source_gaps)} reports)")
  for encoding, sizes in sorted(state_sizes.items()):
    rows.append(f"TCP scene {encoding}: median estimated {median(sizes):.0f} bytes per update ({len(sizes)} reports)")
  if burst_intervals:
    rows.append(f"Early keyframe releases after delayed pictures: {burst_releases} over {burst_intervals} observed report intervals")
  if backlog_reports:
    rows.append(f"C4 HUD waits for unsent TCP data: {backlog_waits}, {backlog_ms:.2f} ms total ({backlog_reports} reports)")
  if parameter_copies:
    rows.append(f"C4 extra SPS/PPS packets sent: {sum(parameter_copies)} ({len(parameter_copies)} reports)")
  if delay_samples:
    rows.append(f"Extra camera delay above recent minimum: mean {delay_sum / delay_samples:.2f} ms, max {delay_max:.2f} ms, "
                + f">= 250 ms {delayed_250}/{delay_samples}, >= 500 ms {delayed_500}/{delay_samples} displayed frames")
  if startup:
    rows.append("C4 startup bitrate requests by connection: " + ", ".join(f"{k} x {n}" for k, n in sorted(startup.items())))
  if pacing:
    rows.append(f"C4 RTP pacing enabled: {sum(pacing)}/{len(pacing)} reports")
    if batches and spans and late_slots:
      rows.append(f"Peak batch: {max(batches):.0f} packets, longest frame send span: {max(spans):.2f} ms, late slots: {sum(late_slots):.0f}")
  if peaks:
    rows.append(f"C4 writes in trailing 1 ms: peak {max(peaks)}, attempts above 4: {over4}/{attempts} ({over4/attempts:.2%}), "
                + f"frames with expired pacing budget: {overdue} ({len(peaks)} reports)")
  if intervals:
    rows.append(f"Camera FPS over completed intervals: {1000 * intervals / interval_ms:.2f} "
                + f"({intervals} intervals, {interval_reports}/{len(rates)} reports with counts)")
    rows.append(f"Camera intervals >= 100 ms: {gaps_100} ({gaps_100/intervals:.2%}), >= 250 ms: {gaps_250} ({gaps_250/intervals:.2%})")
  if counted_reports:
    rows.append(f"Completed camera stalls >= 500 ms: {counted_stalls} ({counted_reports}/{len(rates)} reports with counts)")
  if drops.reports:
    rows.append(drops.summary(len(rates)))
  if drive_reference and intervals and longest_gap and counted_reports == interval_reports == len(rates):
    for ref in DRIVE_REFERENCES:
      rows.append(f"{ref.date} D-only -> selected D-only: camera FPS {1000 * ref.intervals / ref.interval_ms:.2f} -> {1000 * intervals / interval_ms:.2f}, "
                  + f"longest gap {ref.gap_ms:.2f} -> {longest_gap:.2f} ms, "
                  + f"stalls >= 500 ms per minute {60_000 * ref.stalls / ref.interval_ms:.2f} -> {60_000 * counted_stalls / interval_ms:.2f}")
  if endings:
    rows.append(f"Transport session ends: {sum(endings.values())} (" + ", ".join(f"{k} {v}" for k, v in sorted(endings.items())) + ")")
    if reconnect_s:
      rows.append(f"End to next connection (whole-second timestamps): {len(reconnect_s)} observed, "
                  + f"total {sum(reconnect_s)} s, max {max(reconnect_s)} s. Excluded from camera intervals.")
  if display_delay is not None:
    rows.append(f"Longest decode-to-display time on Pi: {display_delay:.2f} ms")
  if shared_alerts:
    rows.append(f"Confirmed shared path delays: {shared_alerts.total()} reports, "
                + f"{shared_alerts[2] + shared_alerts[3]} repeated, {shared_alerts[3]} with three recent observations")
  if matched_display:
    rows.append(f"Display gap reports >= 500 ms with matching RTP history: {len(matched_display)}/{pauses}, "
                + f"{sum(n > 1 for _, _, n, *_ in matched_display)} containing multiple RTP gaps")
    # Each matched record covers only the longest completed stall in its report.
    # A sum of clipped gaps must not include time before the previous presentation.
    stalled_ms = sum(item[1] for item in matched_display)
    quiet_ms = sum(min(item[1], item[3]) for item in matched_display)
    rows.append(f"RTP silence within matched display stalls (one peak per report): {quiet_ms / 1000:.2f} / "
                + f"{stalled_ms / 1000:.2f} s ({quiet_ms / stalled_ms:.1%})")
    resumed = [(tail, display) for _, _, _, _, _, tail, display in matched_display if tail is not None]
    if resumed:
      rows.append(f"Median recovery after last RTP gap: resume to decode {median(t for t, _ in resumed):.2f} ms, "
                  + f"decode to display {median(d for _, d in resumed):.2f} ms ({len(resumed)} reports)")
    if gap_details:
      for clock, gap_ms, count, total_ms, peak_ms, tail_ms, display_ms in matched_display:
        tail_value = "n/a" if tail_ms is None else f"{tail_ms:.2f}"
        rows.append(f"{clock} | display_gap_ms={gap_ms:.2f} | rtp_gaps={count} | rtp_total_ms={total_ms:.2f} | rtp_max_ms={peak_ms:.2f}"
                    + f" | last_rtp_resume_to_decode_ms={tail_value} | decode_to_display_ms={display_ms:.2f}")
  if recovery_reports:
    rows.append(f"YUV frames dequeued during burst recovery: {recovered} ({recovery_reports}/{len(rates)} reports with counts)")
  if stale_reports:
    rows.append(f"Stale YUV frames skipped before a newer picture: {stale_skips} ({stale_reports}/{len(rates)} reports with counts)")
  if matched_pauses:
    rows.append(f"Consecutive RTP gaps >= 450 ms with matched C4 submission gap and calls <= 75 ms: {short_submissions}/{matched_pauses}")
  if rtp_reports:
    total, paused = sum(rtp_reports.values()), sum(rtp_pauses.values())
    rows.append(f"RTP gap >= 500 ms: {paused}/{total} reports ({paused/total:.2%})")
    if drive_reference:
      for ref in DRIVE_REFERENCES:
        rows.append(f"{ref.date} D-only -> selected D-only: RTP gap reports {ref.rtp_rate:.2%} -> {paused/total:.2%}")
    if set(rtp_reports) != {"unknown"}:
      rows.append("RTP gap reports by C4 Wi-Fi power save: " +
                  ", ".join(f"{k} {rtp_pauses[k]}/{n} ({rtp_pauses[k]/n:.2%})" for k, n in sorted(rtp_reports.items())))
    if rtp_seen:
      rows.append(f"Kernel timestamp coverage: {rtp_timed}/{rtp_seen} RTP packets ({rtp_timed/rtp_seen:.2%})")
    rows.extend(gaps.rows(rtp_seen))
    if shorter_peaks.details:
      rows.append("RTP peaks under 500 ms reported alongside display gaps >= 500 ms (same report only, intervals may differ):")
      rows.extend(shorter_peaks.details)
  for name, (value, clock) in stage_peaks.items():
    rows.append(f"Longest completed {name} gap: {value:.2f} ms at {clock}")
  if stage_reports:
    counts = ", ".join(f"{name} {stage_pauses[name]}/{total}" for name, total in stage_reports.items())
    rows.append(f"Display gaps >= 500 ms with a stage gap >= 450 ms in the same or preceding report: {counts}")
  if peak_display_age is not None and (not longest_gap or peak_display_age > longest_gap):
    rows.append(f"Sampled gap still in progress: at least {peak_display_age:.2f} ms since the last camera presentation.")
  rows.append(f"Presented camera frames by path: {mode}")
  if navigation_times:
    rows.append("C4 naviTbt stable for >=5 s (connected sessions only, no-guidance means active without valid directions):")
    rows.extend(navigation_times[group].summary(group) for group in NAVIGATION.groups if group in navigation_times)
  if hud_reports:
    rows.append(f"HUD jobs started: {hud_jobs}, prepared frames used: {hud_prepared}, cached frames reused: {hud_reused} "
                + f"({hud_reports}/{len(rates)} reports with counts)")
  for label, _, samples in usage.values():
    if samples:
      rows.append(f"Pi {label}: median {median(samples):.1f}%, max {max(samples):.1f}% (n={len(samples)})")
  if frequencies:
    rows.append("Pi Wi-Fi frequency (MHz): " + ", ".join(map(str, sorted(frequencies))))
  if signals:
    rows.append(f"Pi Wi-Fi signal: median {median(signals):.1f} dBm, minimum {min(signals):.1f} dBm (n={len(signals)})")
  if c4_frequencies:
    rows.append("C4 Wi-Fi frequency (MHz): " + ", ".join(map(str, sorted(c4_frequencies))))
  if c4_signals:
    rows.append(f"C4 Wi-Fi signal: median {median(c4_signals):.1f} dBm, minimum {min(c4_signals):.1f} dBm (n={len(c4_signals)})")
  if tx_windows:
    rows.append(f"C4 station TX counters (all traffic): TXGOOD +{tx_good}, TXBAD +{tx_bad} over {tx_windows} sampled intervals")
  if failed_windows:
    rows.append("C4 station TXBAD increases (interval ends age_ms before the report, all Wi-Fi traffic):")
    rows.extend(failed_windows)
  rows.append("Time windows use C4 feedback receipt time. Completed gaps are recorded on the next camera presentation.")
  return "\n".join(rows)


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("log", type=Path, help="C4 cluster_debug.log, rlog.zst, or a local drive folder containing rlogs")
  parser.add_argument("--gap-details", action="store_true", help="show matched evidence for visible RTP and camera display gaps of at least 500 ms")
  parser.add_argument("--drive-only", action="store_true", help="require a valid drive gear sample within 250 ms before each report (rlogs)")
  parser.add_argument("--window", nargs=2, metavar=("START", "END"), type=clock_time,
                      help="inclusive C4 log times (HH:MM:SS); default is the entire drive log")
  args = parser.parse_args()
  feedback = DriveFeedback() if args.drive_only and not args.window else None
  try:
    lines = camera_lines(args.log, drive_only=args.drive_only, feedback=feedback, with_navigation=args.drive_only)
    window = (args.window[0], args.window[1]) if args.window else None
    result = compare(lines, window, drive_reference=args.drive_only, gap_details=args.gap_details, feedback=feedback)
  except (ImportError, OSError, ValueError) as exc:
    if feedback is not None and feedback.drive_ns:
      print(feedback.summary(), file=sys.stderr)
    parser.exit(1, f"{exc}\n")
  if args.drive_only:
    print("Gear filter: D at C4 report time (carState age <= 250 ms)")
  if feedback is not None and feedback.drive_ns:
    print(feedback.summary())
  print(result)


if __name__ == "__main__":
  if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
  main()

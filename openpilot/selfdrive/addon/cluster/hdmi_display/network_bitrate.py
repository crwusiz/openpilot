"""Reduce the existing livestream's load when the cluster link stays congested."""

import os
from collections import deque
from dataclasses import dataclass

from openpilot.selfdrive.addon.cluster.cluster_logging import flog


@dataclass(frozen=True, slots=True)
class BitrateConfig:
  param: str = "LivestreamEncoderBitrate"
  minimum_bps: int = 1_500_000
  stalled_minimum_bps: int = 1_000_000
  congested_minimum_bps: int = 600_000
  delivery_window_s: float = 12.0
  delivery_spacing_s: float = 0.75
  shared_gap_ms: int = 300
  shared_gap_window_s: float = 8.0
  shared_gap_write_max_ms: int = 100
  shared_loss_write_fraction: float = 0.5
  pressure_history_s: float = 5.0
  floor_stall_window_s: float = 15.0
  default_bps: int = 5_000_000
  max_bps: int = 100_000_000
  sample_interval_s: float = 0.5
  down_interval_s: float = 2.0
  recovery_s: float = 20.0
  recovery_probe_s: float = 30.0
  # Interruptions can reset the healthy streak while a raised rate is under
  # observation. Bound how long a subsequent cut can count against that raise.
  recovery_probe_failure_s: float = 60.0
  max_recovery_s: float = 120.0
  report_max_age_s: float = 3.0
  tcp_pressure_s: float = 1.0
  video_tcp_pressure_s: float = 0.25
  recovery_drain_limit_s: float = 0.25
  decode_event_min_interval_s: float = 0.25
  decode_event_pair_s: float = 5.0
  decoder_loss_overlap_s: float = 2.0


BITRATE = BitrateConfig()


def default_bitrate():
  try:
    value = int(os.environ.get("STREAM_BITRATE", BITRATE.default_bps))
    return value if 0 < value <= BITRATE.max_bps else BITRATE.default_bps
  except ValueError:
    return BITRATE.default_bps


@dataclass(frozen=True, slots=True)
class _DeliveryFreeze:
  at: float
  age_ms: float
  advancing: bool
  shared: bool


class ClusterBitrateController:
  """One owner-loop controller per server, retained across ICE reconnects.

  The hardware stream is shared with dashboard WebRTC. An external parameter
  change relinquishes ownership for the rest of this server's lifetime. Never
  remove the parameter on release: encoderd ignores an absent value and would
  otherwise keep encoding at the last reduced rate.
  """

  def __init__(self, params):
    self.params = params
    self.disabled = params is None
    self.ceiling = self.current = default_bitrate()
    self.expected = self.pending = None
    self.pending_at = None
    self.startup_deferred = False
    self.delivery_freeze: _DeliveryFreeze | None = None
    self.changed = False
    self.last_change = None
    # Keep failed-probe history for this server's lifetime, like its reduced
    # bitrate. Reconnecting must not immediately retry the same higher load.
    self.recovery_wait_s = BITRATE.recovery_s
    self.probe_failures = 0
    self.reset_connection()
    if not self.disabled:
      try:
        self.expected = params.get(BITRATE.param)
        if self.expected is not None:
          if type(self.expected) is not int or not 0 < self.expected <= BITRATE.max_bps:
            raise ValueError("Invalid existing bitrate")
          self.ceiling = self.current = self.expected
      except (OSError, RuntimeError, ValueError, TypeError) as error:
        self._disable(type(error).__name__)

  def start_stream(self, now):
    """Cap each new transport at the normal floor without raising a reduced rate."""
    if self.disabled:
      return
    try:
      # A persistent manager can still hold the previous drive's restored
      # ceiling. Preserve that ceiling and yield to changes during negotiation.
      owns = self._owns_parameter(now)
      # A previous transport can still have a nonblocking increase in flight.
      # Confirm it before writing again or yielding to an external change.
      self.startup_deferred = not owns and not self.disabled and self.current > BITRATE.minimum_bps
      if owns and self.current > BITRATE.minimum_bps:
        self._publish(BITRATE.minimum_bps, now, "initial_rate")
    except (OSError, RuntimeError, ValueError, TypeError) as error:
      self._disable(type(error).__name__)

  def reset_connection(self):
    self.last_report: tuple[int, int] | None = None
    self.report_at = self.healthy_since = None
    self.decoder_error_total = 0
    self.decoder_error_times = deque(maxlen=2)
    self.decode_stall_times = deque(maxlen=2)
    self.delivery_stalls = deque(maxlen=3)
    self.shared_gaps: deque[float] = deque(maxlen=3)
    self.last_gap_write_at: float | None = None
    self.slow_intervals = deque(maxlen=2)
    self.state_pressure_at = self.delivery_freeze = None
    self.floor_stall_at = None
    self.last_packets_lost = self.loss_increased_at = None
    self.probe_at = None
    self.loss_samples = 0
    self.report_sequence_bits = None
    self.report_samples = self.report_wraps = 0
    self.drain_age_s = 0.0
    self.send_pressure_age_s = 0.0
    self.recovery_blocked = "no_report"

  def note_decoder_error(self, now, total):
    # Pi sends a cumulative count. A jump counts as one observed event, and
    # replaying a recovery request cannot manufacture a burst or delay probes.
    if self.disabled or type(total) is not int or not self.decoder_error_total < total <= 1_000_000_000:
      return
    self.decoder_error_total = total
    self.decoder_error_times.append(now)
    self.healthy_since = None

  def note_decode_stall(self, now):
    if not self.disabled:
      self.decode_stall_times.append(now)
      self.healthy_since = None

  def clear_decode_stalls(self):
    self.decode_stall_times.clear()
    self.floor_stall_at = None
    self._clear_delivery_evidence()

  def _clear_delivery_evidence(self):
    self.delivery_stalls.clear()
    self.shared_gaps.clear()
    self.slow_intervals.clear()
    self.state_pressure_at = self.delivery_freeze = None

  def note_state_pressure(self, now):
    self.state_pressure_at = now

  def _note_shared_gap(self, now, payload, writes, within):
    # TCP drain can complete into a local buffer throughout a radio pause.
    # Match both native writes to that same Pi receive gap.
    if writes is None:
      return 0

    if not (within("rtp_gap_max_ms", BITRATE.shared_gap_ms, 10_000) and within("rtp_gap_kernel_ms", BITRATE.shared_gap_ms, 10_000)
            and within("rtp_gap_socket_wait_ms", 0, 100) and within("rtp_gap_dispatch_ms", 0, 100) and within("rtp_gap_prev_wait_ms", 0, 10_000)
            and within("rtp_gap_probe_sent", 2, 3) and within("rtp_gap_probe_acks", 0, 0)
            and within("rtp_gap_socket_drops" if "rtp_gap_socket_drops" in payload else "udp_drops_delta", 0, 0)
            and within("loop_lag_max_ms", 0, 100) and within("decoded_gap_max_ms", 250, 60_000)
            and within("camera_display_gap_max_ms", 250, 60_000) and within("camera_display_fps", 0.01, 100)):
      return 0
    gap = payload["rtp_gap_max_ms"]
    measured = payload["rtp_gap_kernel_ms"] + payload["rtp_gap_socket_wait_ms"] + payload["rtp_gap_dispatch_ms"] - payload["rtp_gap_prev_wait_ms"]
    if abs(gap - measured) > 1 or not within("rtp_gap_tcp_max_ms", max(250, gap * 0.75), gap + 1):
      return 0

    elapsed_ms, age_ms = writes
    max_write_ms = BITRATE.shared_gap_write_max_ms
    if payload.get("rtp_gap_seq_step", 1) != 1:
      # Missing packets can span several frames. Require a visible stall,
      # all three probes unanswered and most of the gap after transmission.
      if not (within("camera_stalls_500ms", 1, 120) and within("camera_display_gap_max_ms", 500, 60_000)
              and within("decoded_gap_max_ms", 450, 60_000) and within("rtp_gap_probe_sent", 3, 3)):
        return 0
      max_write_ms = min(gap * BITRATE.shared_loss_write_fraction, gap - BITRATE.shared_gap_ms)
    sent_at = now - age_ms / 1000
    # Delayed feedback may arrive in a batch. Require spacing on both C4
    # timelines and reject a replay even after the rate has changed.
    if (not 0 <= elapsed_ms <= max_write_ms or not -100 <= age_ms - gap <= 2000
        or (self.last_gap_write_at is not None and sent_at - self.last_gap_write_at < BITRATE.delivery_spacing_s)
        or (self.shared_gaps and now - self.shared_gaps[-1] < BITRATE.delivery_spacing_s)):
      return 0
    while self.shared_gaps and now - self.shared_gaps[0] > BITRATE.shared_gap_window_s:
      self.shared_gaps.popleft()
    self.last_gap_write_at = sent_at
    self.shared_gaps.append(now)
    if len(self.shared_gaps) >= 2:
      self.healthy_since = None
    return len(self.shared_gaps)

  def note_delivery_report(self, now, payload, *, writes: tuple[float, float] | None = None) -> int:
    """Count independent shared path delays while the camera is visible."""
    if self.disabled or self.ceiling < BITRATE.minimum_bps:
      return 0

    def within(key, low, high):
      value = payload.get(key)
      return type(value) in (int, float) and low <= value <= high

    if (payload.get("screen_off") is not False or not within("hidden_camera_fps", 0, 0)
        or not within("park_page_visible", 0, 0) or not within("camera_view_hidden", 0, 0)):
      self._clear_delivery_evidence()
      return 0
    count = self._note_shared_gap(now, payload, writes, within)
    if (within("camera_intervals", 10, 120) and within("camera_gaps_100ms", 2, payload["camera_intervals"])
        and (not self.slow_intervals or now - self.slow_intervals[-1] >= BITRATE.delivery_spacing_s)):
      self.slow_intervals.append(now)
    # A stalled connection can be torn down before the next picture closes
    # the gap. Require the same outage to be advancing on both clocks. A
    # batch of delayed TCP feedback or a second copy cannot establish this.
    previous = self.delivery_freeze
    self.delivery_freeze = None
    if (within("camera_display_fps", 0, 8) and within("decoded_fps", 0, 8)
        and within("video_age_ms", 500, 8000) and within("camera_display_age_ms", 500, 8000)
        and within("loop_lag_max_ms", 0, 100)):
      age = min(float(payload["video_age_ms"]), float(payload["camera_display_age_ms"]))
      advancing = (previous is not None and BITRATE.delivery_spacing_s <= now - previous.at <= BITRATE.decoder_loss_overlap_s
                   and age - previous.age_ms >= 750 and age >= 1500 and payload["camera_display_fps"] == payload["decoded_fps"] == 0)
      shared = (within("state_age_ms", 450, 60_000) or within("state_gap_max_ms", 450, 60_000))
      self.delivery_freeze = _DeliveryFreeze(at=now, age_ms=age, advancing=advancing, shared=shared)
      self.healthy_since = None
      if payload["camera_display_fps"] == 0:
        return count
    # An old client, a local display hitch or an IDR request alone is
    # insufficient. Feedback can arrive in a batch after a TCP pause.
    if (within("camera_display_fps", 0.01, 100) and within("camera_stalls_500ms", 1, 120)
        and within("camera_display_gap_max_ms", 500, 60_000) and within("decoded_gap_max_ms", 450, 60_000)
        and within("rtp_gap_max_ms", 250, 60_000) and within("state_gap_max_ms", 450, 60_000)
        and within("loop_lag_max_ms", 0, 100)
        and (not self.delivery_stalls or now - self.delivery_stalls[-1] >= BITRATE.delivery_spacing_s)):
      self.delivery_stalls.append(now)
      self.healthy_since = None
    return count

  def _delivery_pressure(self, now, severe_loss):
    # Require independent evidence at the sender even when the slow write
    # finished just before the Pi reported the completed display interval.
    slow_write = self.state_pressure_at is not None and 0 <= now - self.state_pressure_at <= BITRATE.pressure_history_s
    freeze = self.delivery_freeze
    if freeze is not None and 0 <= now - freeze.at <= 1.0:
      if freeze.advancing and (severe_loss or (freeze.shared and slow_write)):
        return "prolonged_delivery_stall"
      # Under sustained RTP loss the state socket can stay healthy. Two
      # distinct bad RRs plus a fresh, slow receiver justify an earlier cut.
      if severe_loss and self.loss_samples >= 2:
        return "delivery_rtcp_loss"
    if (slow_write and len(self.delivery_stalls) == self.delivery_stalls.maxlen
        and 0 <= now - self.delivery_stalls[0] <= BITRATE.delivery_window_s
        and 0 <= now - self.delivery_stalls[-1] <= BITRATE.decoder_loss_overlap_s):
      return "repeated_delivery_stall"
    if (len(self.shared_gaps) == self.shared_gaps.maxlen and 0 <= now - self.shared_gaps[-1] <= 1.0
        and now - self.shared_gaps[0] <= BITRATE.shared_gap_window_s):
      return "repeated_shared_gap"
    return None

  def _clear_decoder_evidence(self):
    # Keep the peer counter high-water mark. A delayed duplicate from the
    # previous rate or media source must not be counted at the new one.
    self.decoder_error_times.clear()
    self.clear_decode_stalls()
    self.last_packets_lost = self.loss_increased_at = None

  def _paired_with_packet_loss(self, now, events):
    # Feedback arriving together over TCP can describe an older incident.
    return (self.loss_increased_at is not None and 0 <= now - self.loss_increased_at <= BITRATE.decoder_loss_overlap_s
            and len(events) == 2 and 0 <= now - events[-1] <= BITRATE.decoder_loss_overlap_s
            and BITRATE.decode_event_min_interval_s <= events[-1] - events[0] <= BITRATE.decode_event_pair_s)

  def _disable(self, reason):
    self.disabled = True
    self.recovery_blocked = reason
    flog(f"[CLUSTER_H264_BITRATE] action=yield | reason={reason}")

  def _owns_parameter(self, now):
    value = self.params.get(BITRATE.param)
    if self.pending is not None and value == self.pending:
      self.expected, self.pending = self.pending, None
    if value != self.expected:
      self.changed = False
      self._disable("external_parameter_change")
      return False
    if self.pending is not None:
      if now - self.pending_at >= 5.0:
        self._disable("parameter_write_unconfirmed")
      return False
    return True

  def _publish(self, value, now, reason):
    self.params.put(BITRATE.param, value, block=False)
    before, self.current = self.current, value
    failed_probe = ""
    if reason == "link_recovered":
      self.probe_at = now
    elif value < before:
      if self.probe_at is not None and 0 <= now - self.probe_at <= BITRATE.recovery_probe_failure_s:
        self.recovery_wait_s = min(BITRATE.max_recovery_s, self.recovery_wait_s * 2)
        self.probe_failures += 1
        failed_probe = f" | failed_probe_age_s={now - self.probe_at:.1f}"
      # Additional reductions repair this congestion episode, rather than
      # charging the same failed higher-rate probe more than once.
      self.probe_at = None
    self._clear_decoder_evidence()
    self.pending, self.pending_at = value, now
    self.changed, self.last_change = True, now
    self.healthy_since = None
    self.loss_samples = 0
    flog(f"[CLUSTER_H264_BITRATE] action=adapt | from_bps={before} | to_bps={value} | "
         + f"ceiling_bps={self.ceiling} | reason={reason} | recovery_wait_s={self.recovery_wait_s:.1f}"
         + f" | probe_failures={self.probe_failures}" + failed_probe)

  def sample(self, now, report, queued_bytes, *, drain_age_s=None, send_pressure_age_s=None,
             receiver_stalled=False, receiver_stall_observed=False, degraded=False) -> bool:
    """Report repeated visible receiver stalls corroborated by the sender."""
    if self.disabled:
      return False
    try:
      if not self._owns_parameter(now):
        return False
      if self.startup_deferred:
        self.startup_deferred = False
        self._publish(BITRATE.minimum_bps, now, "initial_rate")
        return False
      if degraded:
        self.clear_decode_stalls()
      # A 0.5s poll can hit a different short 20Hz write on every sample.
      # Only the age of this exact pending drain proves sustained pressure.
      self.drain_age_s = drain_age_s if drain_age_s is not None and type(drain_age_s) in (int, float) and 0 <= drain_age_s <= 60 else 0.0
      tcp_pressure = queued_bytes > 0 and self.drain_age_s >= BITRATE.tcp_pressure_s
      self.send_pressure_age_s = (send_pressure_age_s if send_pressure_age_s is not None and type(send_pressure_age_s) in (int, float)
                                  and 0 <= send_pressure_age_s <= 60 else 0.0)
      # The native bool alone can fail while the Pi still decodes video.
      # A sustained state write on the same session corroborates link pressure.
      video_pressure = self.send_pressure_age_s >= BITRATE.video_tcp_pressure_s
      queued_state_pressure = queued_bytes > 0 and self.drain_age_s >= BITRATE.video_tcp_pressure_s
      video_tcp_pressure = video_pressure and queued_state_pressure
      receiver_tcp_pressure = receiver_stalled and queued_state_pressure

      # aiortc puts its 16-bit max_seq in the RR's 32-bit sequence field.
      # Accept its wrap as well as genuine extended 32-bit reports. Cached
      # and backwards reports still cannot establish freshness or recovery.
      fresh, loss = False, 0.0
      if report is not None:
        signature = (report.ssrc, report.highest_seq_no)
        fraction = report.fraction_lost
        if (type(signature[0]) is int and 0 <= signature[0] < 1 << 32
            and type(signature[1]) is int and 0 <= signature[1] < 1 << 32
            and type(fraction) is int and 0 <= fraction <= 255):
          previous = self.last_report[1] if self.last_report is not None and signature[0] == self.last_report[0] else None
          bits = 16 if signature[1] <= 0xFFFF and (previous is None or previous <= 0xFFFF) else 32
          advancing = previous is None or 0 < (signature[1] - previous) % (1 << bits) < (1 << (bits - 1))
          if advancing:
            if previous is None:
              self._clear_decoder_evidence()
              self.healthy_since = None
              self.probe_at = None
              self.loss_samples = 0
            elif now - self.report_at > BITRATE.report_max_age_s:
              # A delayed owner loop can miss every poll during an outage.
              # Its first fresh report starts a new observation interval.
              self.healthy_since = None
              self.loss_samples = 0
              self.clear_decode_stalls()
            # A cumulative loss increase only describes this interval when
            # both endpoints are fresh observations of the same media source.
            total_lost = getattr(report, "packets_lost", None)
            if type(total_lost) is not int or not -(1 << 23) <= total_lost < (1 << 23):
              total_lost = None
            if (total_lost is None or self.last_packets_lost is None or self.report_at is None
                or now - self.report_at > BITRATE.report_max_age_s or total_lost < self.last_packets_lost):
              self.loss_increased_at = None
            elif total_lost > self.last_packets_lost:
              self.loss_increased_at = now
            self.last_packets_lost = total_lost
            fresh, loss = True, fraction / 256
            self.report_wraps += int(previous is not None and signature[1] < previous)
            self.report_samples += 1
            self.report_sequence_bits = bits
            self.last_report, self.report_at = signature, now
            self.loss_samples = self.loss_samples + 1 if loss >= 0.05 else 0

      errors = self.decoder_error_times
      if queued_state_pressure and not degraded:
        self.note_state_pressure(now)
      severe_loss = fresh and (loss >= 0.1 or self.loss_samples >= 2)
      delivery_pressure = None if degraded else self._delivery_pressure(now, severe_loss)
      recent_error = bool(errors) and 0 <= now - errors[-1] <= BITRATE.decoder_loss_overlap_s
      stalled_with_loss = self._paired_with_packet_loss(now, self.decode_stall_times)
      reason = delivery_pressure or ("tcp_backpressure" if tcp_pressure else "video_tcp_backpressure" if video_tcp_pressure
                else "receiver_tcp_backpressure" if receiver_tcp_pressure
                else "rtcp_loss" if severe_loss
                else "decoder_rtcp_loss" if self._paired_with_packet_loss(now, errors)
                else "decode_stall_rtcp_loss" if stalled_with_loss else None)
      if reason is not None:
        self.healthy_since = None
        floor = min(BITRATE.minimum_bps, self.ceiling)
        if delivery_pressure:
          # Observe another full set of reports at each lower rate. Keep
          # the existing 20 Hz source and reduce only the encoded payload.
          floor = BITRATE.congested_minimum_bps if self.current <= BITRATE.stalled_minimum_bps else BITRATE.stalled_minimum_bps
        elif (not degraded and self.ceiling >= BITRATE.minimum_bps and self.current <= floor
              and (receiver_tcp_pressure or stalled_with_loss)):
          # The Pi still loses pictures at the usual floor. One short stall
          # or repeated polls of the same feedback do not justify a cut.
          observation = now if receiver_tcp_pressure else self.decode_stall_times[-1]
          if self.floor_stall_at is None or observation - self.floor_stall_at > BITRATE.floor_stall_window_s:
            self.floor_stall_at = observation
          elif observation - self.floor_stall_at >= BITRATE.down_interval_s:
            floor = BITRATE.stalled_minimum_bps
            reason = "repeated_receiver_stall_at_floor"
        self.recovery_blocked = reason
        if self.last_change is None or now - self.last_change >= BITRATE.down_interval_s:
          target = max(floor, self.current * 3 // 4)
          if (delivery_pressure and severe_loss and self.loss_samples >= 2 and loss >= 0.20
              and self.current <= BITRATE.minimum_bps):
            # With sustained heavy loss and a visible freeze, stepping down
            # one rung every two seconds can exceed the 8 s peer timeout.
            # Skip rungs that already exceed the indicated delivery rate.
            delivered = self.current * (1 - loss)
            rates = (BITRATE.stalled_minimum_bps, 750_000)
            target = min(target, next((rate for rate in rates if rate <= delivered), BITRATE.congested_minimum_bps))
          if target < self.current:
            self._publish(target, now, reason)
        return stalled_with_loss or delivery_pressure is not None

      # An observed stall interrupts a healthy streak even if it recovered
      # before this sample. Reductions still require current corroboration.
      blocked = ("driving_guard" if degraded else "tcp_drain" if self.drain_age_s >= BITRATE.recovery_drain_limit_s
                 else "video_send_pressure" if video_pressure
                 else "decoder_error" if recent_error
                 else "receiver_video_stale" if receiver_stalled or receiver_stall_observed
                 else "no_report" if self.report_at is None or now - self.report_at > BITRATE.report_max_age_s
                 else "rtcp_loss" if fresh and loss > 0.01 else None)
      if blocked is not None:
        self.healthy_since = None
        self.recovery_blocked = blocked
      elif fresh and queued_bytes == 0:
        self.recovery_blocked = "none"
        if self.healthy_since is None:
          self.healthy_since = now
        else:
          healthy_for = now - self.healthy_since
          if self.probe_at is not None and healthy_for >= BITRATE.recovery_probe_s:
            # Only sustained health at the raised rate validates that probe.
            # Waiting safely at its previous lower rate cannot erase backoff.
            self.recovery_wait_s = BITRATE.recovery_s
            self.probe_at = None
          if self.probe_at is None and healthy_for >= self.recovery_wait_s and self.current < self.ceiling:
            # Good RTCP alone can mean the link is just keeping up. Delay
            # the next quality probe if the camera still misses 50 ms slots.
            if (self.current <= BITRATE.stalled_minimum_bps and len(self.slow_intervals) == 2
                and now - self.slow_intervals[0] < BITRATE.recovery_s and healthy_for < BITRATE.max_recovery_s):
              self.recovery_blocked = "camera_intervals"
              return False
            target = self.current + 500_000
            if self.current < BITRATE.stalled_minimum_bps:
              target = min(self.current + 250_000, BITRATE.stalled_minimum_bps)
            self._publish(min(self.ceiling, target), now, "link_recovered")
      elif queued_bytes > 0:
        # Do not raise while a write is pending, but a brief normal write must
        # not erase all earlier healthy reports and permanently pin quality.
        self.recovery_blocked = "write_pending"
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as error:
      # Auxiliary tuning must not terminate a working video connection.
      self._disable(type(error).__name__)
    return False

  def status_fields(self, now):
    recovery_s = 0.0 if self.healthy_since is None else max(0.0, now - self.healthy_since)
    report_age = "none" if self.report_at is None else f"{max(0.0, now - self.report_at) * 1000:.1f}"
    probe_age = "none" if self.probe_at is None else f"{max(0.0, now - self.probe_at):.1f}"
    return (f" | bitrate_target_bps={self.current} | bitrate_recovery_s={recovery_s:.1f}"
            + f" | bitrate_recovery_wait_s={self.recovery_wait_s:.1f} | bitrate_probe_failures={self.probe_failures}"
            + f" | bitrate_probe_age_s={probe_age}"
            + f" | bitrate_blocked={self.recovery_blocked} | bitrate_rr_age_ms={report_age}"
            + f" | bitrate_rr_seq_bits={self.report_sequence_bits or 'none'}"
            + f" | bitrate_rr_samples={self.report_samples} | bitrate_rr_wraps={self.report_wraps}"
            + f" | state_drain_age_ms={self.drain_age_s * 1000:.1f}"
            + f" | video_send_pressure_age_ms={self.send_pressure_age_s * 1000:.1f}")

  def close(self):
    if not self.changed:
      return
    try:
      value = self.params.get(BITRATE.param)
      # A queued write can still be unconfirmed during shutdown. Restore after
      # it on the same Params owner, but preserve another writer's new value.
      if value == self.expected or (self.pending is not None and value == self.pending):
        self.params.put(BITRATE.param, self.ceiling, block=False)
        flog(f"[CLUSTER_H264_BITRATE] action=restore | to_bps={self.ceiling}")
    except (OSError, RuntimeError, ValueError, TypeError) as error:
      flog(f"[CLUSTER_H264_BITRATE] action=restore_failed | reason={type(error).__name__}")
    finally:
      self.changed = False
      self.disabled = True

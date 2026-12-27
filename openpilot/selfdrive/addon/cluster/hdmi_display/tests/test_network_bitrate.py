import importlib.util
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from openpilot.common.testing import mutable_stub
from openpilot.selfdrive.addon.cluster.hdmi_display import network_bitrate as budget


class Params:
  def __init__(self, value=None, *, deferred=False):
    self.value, self.deferred = value, deferred
    self.writes = []

  def get(self, key):
    assert key == budget.BITRATE.param
    return self.value

  def put(self, key, value, *, block):
    assert key == budget.BITRATE.param and block is False
    self.writes.append(value)
    if not self.deferred:
      self.value = value


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
  monkeypatch.delenv("STREAM_BITRATE", raising=False)
  monkeypatch.setattr(budget, "flog", Mock())


def test_first_connection_limits_startup_burst_then_uses_normal_recovery_and_restore():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  assert params.writes == []
  controller.start_stream(1)
  assert controller.current == 1_500_000 and controller.ceiling == 5_000_000
  controller.reset_connection()
  controller.start_stream(2)
  for second in range(2, 28):
    controller.sample(second, report(second), 0)
  assert params.writes == [1_500_000, 2_000_000]
  controller.reset_connection()
  controller.start_stream(28)
  assert controller.current == 1_500_000
  controller.close()
  assert params.writes == [1_500_000, 2_000_000, 1_500_000, 5_000_000]


def test_next_drive_limits_the_restored_ceiling_with_a_persistent_manager():
  params = Params()
  for _ in range(2):
    controller = budget.ClusterBitrateController(params)
    controller.start_stream(1)
    assert params.value == controller.current == 1_500_000
    assert controller.ceiling == 5_000_000
    controller.close()
    assert params.value == 5_000_000
  assert params.writes == [1_500_000, 5_000_000] * 2


@pytest.mark.parametrize("rate", [500_000, 1_500_000, 2_800_000, 5_000_000])
def test_startup_limits_existing_ceiling_and_yields_to_changes_during_negotiation(rate):
  params = Params(rate)
  controller = budget.ClusterBitrateController(params)
  controller.start_stream(0)
  assert params.value == controller.current == min(rate, 1_500_000)
  controller.close()
  assert params.value == rate
  assert params.writes == ([1_500_000, rate] if rate > 1_500_000 else [])

  params = Params()
  controller = budget.ClusterBitrateController(params)
  params.value = rate
  controller.start_stream(0)
  controller.close()
  assert controller.disabled and not params.writes and params.value == rate


def test_reconnect_does_not_raise_a_congestion_limit_or_undo_an_external_change():
  params = Params(5_000_000)
  controller = budget.ClusterBitrateController(params)
  controller.start_stream(1)
  controller.sample(2, report(10), 0)
  controller._publish(750_000, 4, "repeated_delivery_stall")
  controller.reset_connection()
  controller.start_stream(5)
  assert params.value == controller.current == 750_000
  params.value = 2_000_000
  controller.close()
  assert params.value == 2_000_000


@pytest.mark.parametrize("persisted", [2_000_000, 800_000])
def test_reconnect_during_unconfirmed_raise_retries_once_unless_another_writer_took_over(persisted):
  params = Params(5_000_000)
  controller = budget.ClusterBitrateController(params)
  controller.start_stream(1)
  controller.sample(2, report(10), 0)
  params.deferred = True
  controller._publish(2_000_000, 25, "link_recovered")
  controller.reset_connection()
  controller.start_stream(25.1)
  controller.reset_connection()  # The new transport starts the budget loop.
  controller.sample(25.2, None, 0)
  assert params.writes == [1_500_000, 2_000_000]
  params.value = persisted
  controller.sample(25.6, None, 0)
  controller.sample(26, None, 0)
  if persisted == 2_000_000:
    assert controller.current == 1_500_000 and not controller.disabled
    assert params.writes == [1_500_000, 2_000_000, 1_500_000]
  else:
    assert controller.disabled
    controller.close()
    assert params.value == persisted and params.writes == [1_500_000, 2_000_000]


def test_initial_rate_never_raises_a_lower_environment_cap(monkeypatch):
  monkeypatch.setenv("STREAM_BITRATE", "900000")
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.start_stream(0)
  assert not params.writes and controller.current == 900_000


def report(sequence, fraction=0, ssrc=1, *, lost=0):
  return mutable_stub(ssrc=ssrc, highest_seq_no=sequence, fraction_lost=fraction, packets_lost=lost)


def delivery_report(**changes):
  return {"screen_off": False, "hidden_camera_fps": 0, "park_page_visible": 0, "camera_view_hidden": 0,
          "camera_display_fps": 9.2, "camera_stalls_500ms": 1, "camera_display_gap_max_ms": 628,
          "decoded_gap_max_ms": 592, "rtp_gap_max_ms": 435, "state_gap_max_ms": 591, "loop_lag_max_ms": 4, **changes}


def shared_report(**changes):
  return delivery_report(**{"camera_stalls_500ms": 0, "rtp_gap_max_ms": 370.54, "rtp_gap_kernel_ms": 370.28,
                            "rtp_gap_socket_wait_ms": 0.21, "rtp_gap_dispatch_ms": 1.2, "rtp_gap_prev_wait_ms": 1.15,
                            "rtp_gap_tcp_max_ms": 370.54, "rtp_gap_probe_sent": 2, "rtp_gap_probe_acks": 0,
                            "rtp_gap_socket_drops": 0, "decoded_gap_max_ms": 403.41, "camera_display_gap_max_ms": 394.46, **changes})


def test_shared_path_delay_precedes_stalls_and_needs_fresh_evidence_at_each_rate():
  params = Params(budget.BITRATE.minimum_bps)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0), 0)
  for start, target in ((0, 1_125_000), (5, 1_000_000), (10, 750_000), (15, 600_000)):
    for i in (1, 2, 3):
      now = start + i
      assert controller.note_delivery_report(now, shared_report(), writes=(53.68, 700)) == i
      assert controller.sample(now + 0.25, report(now), 0) == (i == 3)
    assert controller.recovery_blocked == "repeated_shared_gap" and controller.current == target
    assert not controller.sample(now + 0.5, report(now), 0)
    # Feedback for the same original pair, delayed past the bitrate change.
    assert controller.note_delivery_report(now + 1, shared_report(), writes=(53.68, 1700)) == 0
  assert params.writes == [1_125_000, 1_000_000, 750_000, 600_000]
  for now in range(20, 45):
    controller.sample(now, report(now), 0)
  assert controller.current > 600_000


@pytest.mark.parametrize("changes", [
  {"screen_off": True}, {"hidden_camera_fps": 1}, {"park_page_visible": 1}, {"camera_view_hidden": 1},
  {"rtp_gap_max_ms": 299}, {"rtp_gap_kernel_ms": 101}, {"rtp_gap_kernel_ms": float("nan")}, {"rtp_gap_tcp_max_ms": 251},
  {"rtp_gap_prev_wait_ms": 10}, {"rtp_gap_socket_wait_ms": None}, {"rtp_gap_dispatch_ms": 150, "rtp_gap_prev_wait_ms": 149.95},
  {"rtp_gap_probe_sent": 1}, {"rtp_gap_probe_acks": 1}, {"rtp_gap_socket_drops": 1, "udp_drops_delta": 0},
  {"rtp_gap_probe_acks": False}, {"decoded_gap_max_ms": 90}, {"camera_display_gap_max_ms": 50}, {"loop_lag_max_ms": 211},
])
def test_shared_pressure_ignores_local_or_unconfirmed_gaps(changes):
  controller = budget.ClusterBitrateController(Params(1_500_000))
  for now in range(5):
    assert not controller.note_delivery_report(now, shared_report(**changes), writes=(1, 500))
    assert not controller.sample(now, report(now), 0)
  assert controller.current == 1_500_000


@pytest.mark.parametrize("writes", [None, (-1, 700), (100.1, 700), (1, 100), (1, 3000)])
def test_shared_pressure_requires_timely_local_writes(writes):
  controller = budget.ClusterBitrateController(Params(1_500_000))
  assert controller.note_delivery_report(1, shared_report(), writes=writes) == 0


def test_shared_evidence_expires_across_batches_idle_time_and_visibility_changes():
  controller = budget.ClusterBitrateController(Params(1_500_000))
  payload = shared_report()
  writes = (1, 800)
  assert controller.note_delivery_report(10, payload, writes=writes) == 1
  assert controller.note_delivery_report(10.1, payload, writes=(1, 300)) == 0
  assert controller.note_delivery_report(11, payload, writes=(1, 1800)) == 0
  assert controller.note_delivery_report(12, payload, writes=writes) == 2
  assert controller.note_delivery_report(21, payload, writes=writes) == 1
  assert controller.note_delivery_report(22, payload, writes=writes) == 2
  assert controller.note_delivery_report(23, shared_report(camera_view_hidden=1), writes=writes) == 0
  assert controller.note_delivery_report(24, payload, writes=writes) == 1
  controller.reset_connection()
  assert controller.note_delivery_report(25, payload, writes=writes) == 1
  assert controller.note_delivery_report(26, payload, writes=writes) == 2
  assert controller.note_delivery_report(27, payload, writes=writes) == 3
  assert not controller.sample(28.1, None, 0)


def freeze_report(age, **changes):
  return delivery_report(**{"camera_display_fps": 0, "decoded_fps": 0, "camera_stalls_500ms": 0,
                            "camera_display_gap_max_ms": 0, "decoded_gap_max_ms": 0, "video_age_ms": age + 20,
                            "camera_display_age_ms": age, "state_age_ms": 710, **changes})


@pytest.mark.parametrize("rtcp", [False, True])
def test_ongoing_blackout_uses_advancing_visible_ages_and_independent_pressure(rtcp):
  controller = budget.ClusterBitrateController(Params())
  controller._publish(1_000_000, -5, "start")
  controller.sample(0, report(1), 0)
  for second in (1, 2, 3, 4):
    controller.note_delivery_report(second, freeze_report(second * 1000, state_age_ms=0 if rtcp else 710, state_gap_max_ms=50))
    if not rtcp:
      controller.note_state_pressure(second)
    changed = controller.sample(second, report(second + 1, 48 if rtcp else 0), 0)
    assert changed == (second in (2, 4))
    if changed:
      assert controller.recovery_blocked == "prolonged_delivery_stall"
  assert controller.params.writes == [1_000_000, 750_000, 600_000]


@pytest.mark.parametrize("case", [
  "duplicate", "batch", "stale", "stale_rr", "decoder_ok", "display_ok", "no_video_age", "no_tcp", "no_pi_tcp",
  "stale_sender", "reconnect", "hidden", "parked", "loop_blocked", "recovered", "guard", "clock_reset",
])
def test_blackout_cannot_use_missing_or_unrelated_evidence(case):
  controller = budget.ClusterBitrateController(Params())
  controller._publish(1_000_000, -5, "start")
  controller.sample(0, report(1), 0)
  controller.note_delivery_report(1, freeze_report(2400 if case == "duplicate" else 1400))
  if case not in ("no_tcp", "stale_rr"):
    controller.note_state_pressure(-4 if case == "stale_sender" else 1)
  if case == "reconnect":
    controller.reset_connection()
  if case == "stale_rr":
    controller.sample(1, report(2, 48), 0)
  if case == "recovered":
    controller.note_delivery_report(1.5, delivery_report())
  changes = {"decoder_ok": {"decoded_fps": 15}, "display_ok": {"camera_display_fps": 1},
             "no_video_age": {"video_age_ms": None}, "no_pi_tcp": {"state_gap_max_ms": 50, "state_age_ms": 35},
             "hidden": {"camera_view_hidden": 1}, "parked": {"park_page_visible": 1},
             "loop_blocked": {"loop_lag_max_ms": 350}, "clock_reset": {"camera_display_age_ms": 1100}}
  controller.note_delivery_report(1.2 if case == "batch" else 2, freeze_report(2400, **changes.get(case, {})))
  assert not controller.sample(3.1 if case == "stale" else 2, report(2, 48 if case == "stale_rr" else 0), 0, degraded=case == "guard")
  assert controller.current == 1_000_000


def test_loss_only_video_collapse_needs_two_bad_receiver_reports_and_a_recent_visible_slowdown():
  controller = budget.ClusterBitrateController(Params())
  controller._publish(1_000_000, -5, "start")
  controller.sample(0, report(1), 0)
  feedback = freeze_report(700, decoded_fps=4, camera_display_fps=4, state_age_ms=20, state_gap_max_ms=60)
  controller.note_delivery_report(1, feedback)
  assert not controller.sample(1, report(2, 48), 0)
  assert not controller.sample(1.5, report(2, 48), 0)
  assert not controller.sample(2.1, report(3, 48), 0)
  controller.note_delivery_report(2.2, feedback)
  assert controller.sample(2.5, report(4, 48), 0)
  assert controller.current == 750_000 and controller.recovery_blocked == "delivery_rtcp_loss"
  assert not controller.sample(5, report(5, 48), 0)
  assert controller.current == 750_000


@pytest.mark.parametrize(("fraction", "expected"), [(48, 1_125_000), (64, 1_000_000), (110, 750_000), (140, 600_000)])
def test_heavy_loss_can_skip_unsustainable_rates_only_with_fresh_visible_pressure(fraction, expected):
  controller = budget.ClusterBitrateController(Params(1_500_000))
  controller.sample(0, report(1, fraction), 0)
  controller.note_delivery_report(1, freeze_report(1200))
  assert controller.sample(1, report(2, fraction), 0)
  assert controller.params.writes == [expected]
  # A delayed repeat cannot take another step on old feedback.
  assert not controller.sample(3, report(2, fraction), 0)
  assert controller.params.writes == [expected]


@pytest.mark.parametrize("recovered", [False, True])
def test_quality_probe_waits_for_camera_headroom_but_not_indefinitely(recovered):
  controller = budget.ClusterBitrateController(Params(1_500_000))
  controller._publish(750_000, -1, "start")
  for second in range(121):
    controller.note_delivery_report(second, delivery_report(camera_intervals=20, camera_gaps_100ms=0 if recovered and second > 20 else 3,
                                                           camera_stalls_500ms=0, camera_display_gap_max_ms=120))
    controller.sample(second, report(second), 0)
    if second == 20:
      assert controller.recovery_blocked == "camera_intervals"
    if controller.current != 750_000:
      break
  assert second == (39 if recovered else 120)
  assert controller.current == 1_000_000


def test_delivery_pressure_needs_three_new_observations_per_cut_then_probes_up():
  params = Params(budget.BITRATE.minimum_bps)
  controller = budget.ClusterBitrateController(params)
  for i, target in enumerate((1_125_000, 1_000_000, 750_000, 600_000, 600_000)):
    start = 4 * i
    controller.sample(start, report(start), 0)
    controller.note_state_pressure(start + 0.5)
    for second in (start + 1, start + 2):
      controller.note_delivery_report(second, delivery_report())
      assert not controller.sample(second, report(second), 0)
    controller.note_delivery_report(start + 3, delivery_report())
    assert controller.sample(start + 3, report(start + 3), 0)
    assert controller.current == target
    assert controller.recovery_blocked == "repeated_delivery_stall"
  assert params.writes == [1_125_000, 1_000_000, 750_000, 600_000]
  for second in range(20, 106):
    controller.sample(second, report(second), 0)
  assert params.writes[4:] == [850_000, 1_000_000, 1_500_000]
  controller.close()
  assert params.value == budget.BITRATE.minimum_bps


@pytest.mark.parametrize("change", [
  {"camera_view_hidden": 1}, {"hidden_camera_fps": 1}, {"park_page_visible": 1}, {"screen_off": True},
  {"camera_display_fps": 0}, {"camera_stalls_500ms": True}, {"camera_display_gap_max_ms": 499},
  {"decoded_gap_max_ms": 449}, {"rtp_gap_max_ms": 249}, {"state_gap_max_ms": float("nan")},
  {"loop_lag_max_ms": 101}, {"state_gap_max_ms": "600"}, {"loop_lag_max_ms": None},
])
def test_display_only_stalls_or_invalid_feedback_cannot_reduce_video(change):
  controller = budget.ClusterBitrateController(Params())
  controller.note_state_pressure(1)
  for second in (1, 2, 3):
    controller.note_delivery_report(second, delivery_report(**change))
  assert not controller.sample(3, None, 0)
  assert controller.params.writes == []


@pytest.mark.parametrize("interruption", [
  "no_pressure", "old_pressure", "reconnect", "new_ssrc", "guard", "park", "burst", "old_report", "old_window", "user_cap", "external",
])
def test_delivery_stalls_are_scoped_to_visible_fresh_media_and_owner(interruption):
  params = Params(1_200_000 if interruption == "user_cap" else budget.BITRATE.minimum_bps)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(1), 0)
  if interruption != "no_pressure":
    controller.note_state_pressure(-4 if interruption == "old_pressure" else 1)
  controller.note_delivery_report(-10 if interruption == "old_window" else 1, delivery_report())
  controller.note_delivery_report(1.3 if interruption == "burst" else 2, delivery_report())
  if interruption == "reconnect":
    controller.reset_connection()
  elif interruption == "new_ssrc":
    controller.sample(2, report(1, ssrc=2), 0)
  elif interruption == "guard":
    controller.sample(2, None, 0, degraded=True)
  elif interruption == "park":
    controller.note_delivery_report(2.1, delivery_report(park_page_visible=1))
  elif interruption == "external":
    params.value = 1_100_000
  controller.note_delivery_report(3, delivery_report())
  assert not controller.sample(5.1 if interruption == "old_report" else 3, None, 0)
  assert params.writes == []


def test_five_second_tcp_stall_reduces_hardware_budget_before_reconnect_deadline():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  # The Nov 9 failure has queued TCP state and ongoing video. Keep one write
  # outstanding; reducing encoder load needs no accumulated scene/frame queue.
  for sample in range(10):
    controller.sample(sample / 2, report(sample * 400), 1600, drain_age_s=sample / 2)
  assert params.writes == [3_750_000, 2_812_500]
  assert controller.current == 2_812_500
  assert not controller.disabled


def test_repeated_confirmed_stalls_at_floor_release_bandwidth_then_recover():
  params = Params(budget.BITRATE.minimum_bps)
  controller = budget.ClusterBitrateController(params)
  # Intervals between Pi stall + state pressure reports during the 15:54 clip.
  for second in (0, 0.5, 9, 18, 30):
    controller.sample(second, None, 1600, drain_age_s=0.5, receiver_stalled=True)
  assert params.writes == [1_125_000, 1_000_000]
  assert "reason=repeated_receiver_stall_at_floor" in budget.flog.call_args.args[0]
  for second in range(31, 53):
    controller.sample(second, report(second * 400), 0)
  assert params.writes[-1] == budget.BITRATE.minimum_bps
  controller.close()
  assert params.value == budget.BITRATE.minimum_bps


@pytest.mark.parametrize("interruption", ["timeout", "reconnect", "degraded", "lower_user_cap"])
def test_isolated_or_ineligible_stalls_cannot_cross_the_normal_floor(interruption):
  params = Params(1_200_000 if interruption == "lower_user_cap" else budget.BITRATE.minimum_bps)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, None, 1600, drain_age_s=0.5, receiver_stalled=True)
  if interruption == "reconnect":
    controller.reset_connection()
  elif interruption == "degraded":
    controller.sample(1, None, 0, degraded=True)
  second = 16 if interruption == "timeout" else 3
  controller.sample(second, None, 1600, drain_age_s=0.5, receiver_stalled=True)
  assert params.writes == []


def test_replayed_stall_and_loss_pair_only_counts_once_at_floor():
  params = Params(budget.BITRATE.minimum_bps)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, lost=1), 0)
  controller.note_decode_stall(0.5)
  controller.note_decode_stall(1)
  controller.sample(1, report(200, lost=2), 0)
  controller.sample(3, report(300, lost=3), 0)
  assert params.writes == []
  controller.note_decode_stall(4)
  controller.sample(4, report(400, lost=4), 0)
  assert params.writes == [1_125_000]


def test_short_tcp_pauses_do_not_reduce_quality_or_require_receiver_feedback():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  for sample in range(50):
    controller.sample(sample / 2, None, 1800 if sample % 2 else 0)
  assert params.writes == []


def test_only_sustained_overlapping_video_and_state_pressure_can_reduce_before_rtcp_loss():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  cached = report(100)
  controller.sample(0, cached, 0)
  controller.sample(0.3, cached, 2400, drain_age_s=0.3, send_pressure_age_s=0.05)
  controller.sample(0.6, cached, 0, drain_age_s=0.3, send_pressure_age_s=0.3)
  controller.sample(0.9, cached, 2400, drain_age_s=0.05, send_pressure_age_s=0.6)
  controller.sample(1.2, cached, 2400, drain_age_s=0.7)
  assert params.writes == []

  controller.sample(1.5, cached, 2400, drain_age_s=0.4, send_pressure_age_s=0.35)
  assert params.writes == [3_750_000]
  assert controller.recovery_blocked == "video_tcp_backpressure"
  assert "reason=video_tcp_backpressure" in budget.flog.call_args.args[0]
  assert "video_send_pressure_age_ms=350.0" in controller.status_fields(1.5)
  controller.sample(2, report(200, 40), 2400, drain_age_s=0.6, send_pressure_age_s=0.5)
  assert params.writes == [3_750_000]  # The late RR cannot immediately cause a second reduction.


def test_receiver_stall_needs_a_pending_state_drain_before_reducing_bitrate():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  cached = report(100)
  controller.sample(0, cached, 0, receiver_stalled=True)
  controller.sample(0.5, cached, 2400, drain_age_s=0.20, receiver_stalled=True)
  controller.sample(1.0, cached, 0, drain_age_s=0.5, receiver_stalled=True)
  controller.sample(1.5, cached, 2400, drain_age_s=0.4, receiver_stall_observed=True)
  assert params.writes == []

  controller.sample(2.0, cached, 2400, drain_age_s=0.4, receiver_stalled=True)
  assert params.writes == [3_750_000]
  assert controller.recovery_blocked == "receiver_tcp_backpressure"
  assert "reason=receiver_tcp_backpressure" in budget.flog.call_args.args[0]
  controller.sample(2.5, report(200, 40), 2400, drain_age_s=0.9, receiver_stalled=True)
  assert params.writes == [3_750_000]


def test_high_loss_reduces_immediately_and_cannot_repeat_on_one_cached_report():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  bad = report(1000, 142)  # 55.47%, observed in the afternoon report.
  for second in range(40):
    controller.sample(second, bad, 0)
  assert params.writes == [3_750_000]
  assert controller.healthy_since is None


@pytest.mark.parametrize("loss_first", [True, False])
def test_close_decoder_errors_and_low_fraction_rtcp_loss_reduce_once_in_either_order(loss_first):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, lost=30), 0)
  controller.note_decoder_error(0.5, 21)
  second_at = 2.5 if loss_first else 1.0
  if loss_first:
    controller.sample(1, report(400, lost=31), 0)
  controller.note_decoder_error(second_at, 22)
  controller.sample(3, report(400, lost=31), 0)
  assert params.writes == [3_750_000]
  assert controller.recovery_blocked == "decoder_rtcp_loss"

  controller.sample(3.5, report(500, lost=32), 0)
  controller.note_decoder_error(4, 22)  # Replay the previous counter at the new rate.
  controller.note_decoder_error(5, 40)  # A jump is one observation.
  controller.sample(5, report(800, lost=37), 0)
  assert params.writes == [3_750_000]
  assert controller.recovery_blocked == "decoder_error"
  controller.note_decoder_error(6, 41)
  controller.sample(6, report(900, lost=38), 0)
  assert params.writes == [3_750_000, 2_812_500]


@pytest.mark.parametrize("second", [2, 1, 0, -1, True, None, "3", 3.0, 1_000_000_001])
def test_invalid_duplicate_or_regressed_decoder_total_cannot_make_an_error_pair(second):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100), 0)
  controller.note_decoder_error(0.5, 2)
  controller.note_decoder_error(1, second)
  controller.sample(1, report(200, lost=4), 0)
  assert params.writes == [] and controller.decoder_error_total == 2


@pytest.mark.parametrize("evidence", ["decoder_error", "decode_stall"])
@pytest.mark.parametrize("event", ["cached", "backwards", "flat", "decrease", "fraction_only", "invalid_loss",
                                   "different_source", "stale_baseline", "stale_loss", "stale_errors", "errors_apart", "buffered"])
def test_decoder_pair_requires_contemporaneous_forward_loss_on_its_own_media_source(event, evidence):
  params = Params()
  controller = budget.ClusterBitrateController(params)

  def observe(now, total):
    if evidence == "decoder_error":
      controller.note_decoder_error(now, total)
    else:
      controller.note_decode_stall(now)

  controller.sample(0, report(100, lost=5), 0)
  observe(0.1, 1)
  if event == "stale_loss":
    controller.sample(0.5, report(200, lost=6), 0)
  second_at = {"errors_apart": 5.2, "stale_loss": 3.1, "stale_baseline": 3.1, "buffered": 0.11}.get(event, 1)
  if event == "errors_apart":
    controller.sample(4.5, report(150, lost=5), 0)
  observe(second_at, 2)
  timestamp = 3.2 if event == "stale_errors" else second_at
  new_report = report({"cached": 100, "backwards": 90}.get(event, 300), ssrc=2 if event == "different_source" else 1,
                      lost={"flat": 5, "decrease": 4, "stale_loss": 6, "invalid_loss": 1 << 23}.get(event, 7))
  if event == "fraction_only":
    del new_report.packets_lost
  if event == "stale_errors":
    controller.sample(2, report(200, lost=5), 0)
  controller.sample(timestamp, new_report, 0)
  assert not params.writes and not controller.disabled


def test_two_decode_stalls_with_low_fraction_loss_reduce_without_a_decoder_warning():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, lost=73), 0)
  controller.note_decode_stall(0.5)
  controller.sample(1, report(400, lost=75), 0)
  assert params.writes == []
  controller.note_decode_stall(2.0)
  controller.sample(2.5, report(600, fraction=4, lost=77), 0)
  assert params.writes == [3_750_000]
  assert "reason=decode_stall_rtcp_loss" in budget.flog.call_args.args[0]
  controller.sample(3, report(900, lost=79), 0)
  controller.sample(4.5, report(1200, lost=84), 0)
  assert params.writes == [3_750_000]


def test_decode_stall_loss_respects_the_cooldown_and_existing_encoder_floor():
  params = Params(2_400_000)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, 40, lost=10), 0)
  controller.sample(0.4, report(200, lost=11), 0)
  controller.note_decode_stall(0.5)
  controller.note_decode_stall(0.9)
  controller.sample(1, report(300, lost=13), 0)
  assert params.writes == [1_800_000]
  controller.sample(2, report(400, lost=14), 0)
  assert params.writes == [1_800_000, budget.BITRATE.minimum_bps]
  controller.sample(3, report(500, lost=15), 0)
  controller.note_decode_stall(3.5)
  controller.note_decode_stall(4.0)
  controller.sample(4.0, report(600, lost=16), 0)
  assert params.writes == [1_800_000, budget.BITRATE.minimum_bps]


@pytest.mark.parametrize("interruption", ["new_source", "gapped_baseline", "reconnect", "driving_guard"])
def test_decode_stalls_do_not_survive_media_discontinuities_or_reduce_in_the_driving_guard(interruption):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, lost=10), 0)
  controller.note_decode_stall(2.5)
  now = 3.2 if interruption == "gapped_baseline" else 2.6
  source = 2 if interruption == "new_source" else 1
  if interruption == "reconnect":
    controller.reset_connection()
  controller.sample(now, report(200, ssrc=source, lost=11), 0)
  controller.note_decode_stall(now + 0.5)
  controller.sample(now + 0.6, report(300, ssrc=source, lost=12), 0, degraded=interruption == "driving_guard")
  assert params.writes == []


def test_other_pressure_consumes_decoder_pair_and_reconnect_resets_peer_counter():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, lost=5), 0)
  controller.note_decoder_error(1.0, 10)
  controller.note_decoder_error(1.5, 11)
  controller.sample(1.5, report(200, lost=10), 1000, drain_age_s=1.2)
  assert controller.recovery_blocked == "tcp_backpressure"
  controller.sample(2, report(300, lost=11), 0)
  controller.sample(3.5, report(400, lost=12), 0)
  assert params.writes == [3_750_000]
  controller.reset_connection()
  controller.sample(10, report(100, lost=8), 0)
  controller.note_decoder_error(10.5, 1)
  controller.sample(11, report(200, lost=9), 0)
  assert params.writes == [3_750_000]
  controller.note_decoder_error(11.5, 2)
  controller.sample(12, report(300, lost=10), 0)
  assert params.writes == [3_750_000, 2_812_500]


def test_moderate_loss_requires_two_new_reports_and_recovery_respects_ceiling():
  params = Params(4_000_000)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, 15), 0)
  controller.sample(0.5, report(100, 15), 0)
  assert params.writes == []
  controller.sample(1, report(200, 15), 0)
  assert params.writes == [3_000_000]
  for second in range(2, 64):
    controller.sample(second, report(200 + second * 400), 0)
  assert params.writes == [3_000_000, 3_500_000, 4_000_000]


def test_out_of_order_reports_do_not_count_as_new_loss_and_extended_sequence_wrap_is_valid():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0xFFFF_FFF0), 0)
  controller.sample(1, report(0xFFFF_FF00, 142), 0)
  assert params.writes == []
  controller.sample(2, report(100, 142), 0)
  assert params.writes == [3_750_000]


@pytest.mark.parametrize("previous,current,fresh,bits,wraps", [
  (65530, 10, True, 16, 1),
  (10, 65530, False, 16, 0),
  (100, 100, False, 16, 0),
  (0, 32768, False, 16, 0),  # Half the serial range is ambiguous.
  (65530, 65546, True, 32, 0),
  (65546, 65530, False, 32, 0),
  (0xFFFF_FFF0, 100, True, 32, 1),
  (100, 0xFFFF_FFF0, False, 16, 0),
])
def test_raw_and_extended_rr_sequences_keep_wraps_and_backwards_reports_distinct(previous, current, fresh, bits, wraps):
  controller = budget.ClusterBitrateController(Params())
  controller.sample(0, report(previous), 0)
  controller.sample(1, report(current), 0)
  assert controller.report_at == (1 if fresh else 0)
  assert controller.report_samples == (2 if fresh else 1)
  assert controller.report_sequence_bits == bits and controller.report_wraps == wraps


@pytest.mark.parametrize("sequence", [-1, 1 << 32, True, "10"])
def test_invalid_sequence_cannot_refresh_a_stale_receiver_report(sequence):
  controller = budget.ClusterBitrateController(Params())
  controller.sample(0, report(65530), 0)
  controller.sample(4, report(sequence), 0)
  assert controller.report_at == 0 and controller.report_samples == 1
  assert controller.recovery_blocked == "no_report" and not controller.disabled


def test_cached_report_after_wrap_never_becomes_repeated_loss_or_a_fresh_recovery_sample():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(65530), 0)
  controller.sample(1, report(100, 40), 0)
  for second in range(2, 40):
    controller.sample(second, report(100, 40), 0)
  assert params.writes == [3_750_000]
  assert controller.report_at == 1 and controller.report_samples == 2 and controller.report_wraps == 1
  assert controller.recovery_blocked == "no_report"
  controller.reset_connection()
  assert controller.report_samples == controller.report_wraps == 0 and controller.report_sequence_bits is None


def test_new_ssrc_does_not_inherit_previous_sources_recovery_window():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(65500, 40), 0)
  for second in range(1, 20):
    controller.sample(second, report((65500 + second * 400) & 0xFFFF), 0)
  controller.sample(20, report(100, ssrc=2), 0)
  assert params.writes == [3_750_000] and controller.healthy_since == 20
  for second in range(21, 41):
    controller.sample(second, report(100 + (second - 20) * 400, ssrc=2), 0)
  assert params.writes == [3_750_000, 4_250_000]


def test_aiortc_wire_reports_keep_loss_control_and_quality_recovery_after_16_bit_wrap(monkeypatch):
  from aiortc.rtp import RtcpReceiverInfo, RtcpRrPacket, RtpPacket
  from aiortc.rtcrtpreceiver import StreamStatistics

  # Load the production pure RTCP decoder without importing the native WebRTC
  # binding through teleoprtc.__init__ on a non-C4 host.
  spec = importlib.util.spec_from_file_location("cluster_bitrate_wire_decoder",
                                               Path(__file__).resolve().parents[6] / "teleoprtc_repo/teleoprtc/decoder.py")
  decoder = importlib.util.module_from_spec(spec)
  monkeypatch.setitem(sys.modules, spec.name, decoder)
  spec.loader.exec_module(decoder)
  statistics = StreamStatistics(90000)
  params = Params()
  controller = budget.ClusterBitrateController(params)

  def receive(sequence):
    statistics.add(RtpPacket(sequence_number=sequence & 0xFFFF, timestamp=0, ssrc=123, payload=b"x"))

  def feedback():
    # This is the RR construction used by aiortc's receiver. Its highest
    # sequence field is max_seq, even though the wire field has 32 bits.
    packet = RtcpRrPacket(ssrc=456, reports=[RtcpReceiverInfo(
      ssrc=123, fraction_lost=statistics.fraction_lost, packets_lost=statistics.packets_lost,
      highest_sequence=statistics.max_seq, jitter=statistics.jitter, lsr=0, dlsr=0,
    )])
    return decoder._decode_receiver_reports(bytes(packet))[0]

  receive(65500)
  receive(65510)  # Initial real packet loss reduces the requested bitrate.
  controller.sample(0, feedback(), 0)
  assert params.writes == [3_750_000]
  sequence = 65510
  for second in range(1, 201):
    for _ in range(400):  # Roughly the packet cadence of the live camera.
      sequence += 1
      receive(sequence)
    controller.sample(second, feedback(), 0)
    assert controller.report_at == second
  assert statistics.cycles == 2 * 65536
  assert params.writes == [3_750_000, 4_250_000, 4_750_000, 5_000_000]
  assert controller.current == 5_000_000 and not controller.disabled
  fields = controller.status_fields(200)
  assert "bitrate_rr_seq_bits=16" in fields and "bitrate_rr_wraps=2" in fields
  assert "bitrate_rr_samples=201" in fields and "bitrate_rr_age_ms=0.0" in fields
  # Loss feedback after two wraps still works; do not merely refresh the age.
  sequence += 200
  receive(sequence)
  controller.sample(201, feedback(), 0)
  assert params.writes[-1] == 3_750_000


@pytest.mark.parametrize("ceiling", [1_000_000, 1_500_000, 5_000_000])
def test_persistent_pressure_has_a_floor_and_never_raises_a_lower_existing_cap(ceiling):
  params = Params(ceiling)
  controller = budget.ClusterBitrateController(params)
  for second in range(60):
    controller.sample(second, report(second, 142), 1600)
  assert controller.current == min(ceiling, budget.BITRATE.minimum_bps)
  assert all(min(ceiling, budget.BITRATE.minimum_bps) <= value <= ceiling for value in params.writes)


@pytest.mark.parametrize("interrupt", ["no_report", "repeat_report", "loss", "degraded", "video_pressure"])
def test_recovery_requires_continuous_fresh_healthy_reports(interrupt):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  for second in range(1, 20):
    controller.sample(second, report(second), 0)
  # Interrupt just before the required 20 healthy seconds have elapsed.
  for second in range(20, 27):
    controller.sample(second, None if interrupt == "no_report" else report(19 if interrupt == "repeat_report" else second,
                                                                        4 if interrupt == "loss" else 0),
                      0, send_pressure_age_s=0.3 if interrupt == "video_pressure" else None, degraded=interrupt == "degraded")
  assert params.writes == [3_750_000]
  if interrupt == "video_pressure":
    assert controller.recovery_blocked == "video_send_pressure"
  for second in range(27, 47):
    controller.sample(second, report(second), 0)
  assert params.writes == [3_750_000]
  controller.sample(47, report(47), 0)
  assert params.writes == [3_750_000, 4_250_000]


@pytest.mark.parametrize("still_stalled", [False, True])
def test_receiver_video_stall_restarts_quality_recovery_without_reducing_rate(still_stalled):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  for second in range(1, 21):
    controller.sample(second, report(second), 0)
  controller.sample(21, report(21), 0, receiver_stalled=still_stalled, receiver_stall_observed=not still_stalled)
  assert controller.recovery_blocked == "receiver_video_stale"
  assert controller.healthy_since is None and params.writes == [3_750_000]
  for second in range(22, 42):
    controller.sample(second, report(second), 0)
  assert params.writes == [3_750_000]
  controller.sample(42, report(42), 0)
  assert params.writes == [3_750_000, 4_250_000]


@pytest.mark.parametrize("measured", [False, True])
def test_polling_different_short_writes_cannot_manufacture_a_continuous_tcp_stall(measured):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  for tick in range(100):
    controller.sample(tick / 2, report(tick * 400), 1600, drain_age_s=0.01 if measured else None)
  assert params.writes == []
  assert controller.current == 5_000_000


def test_transient_writes_hold_but_do_not_erase_healthy_quality_recovery():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  for second in range(1, 23):
    # A short TCP write is often in progress when the periodic poll runs.
    # Reports at 21/22 arrive during writes: wait, never raise into that write.
    pending = second % 3 != 1 or second in (21, 22)
    controller.sample(second, report(second * 400), 1600 if pending else 0, drain_age_s=0.01 if pending else None)
  assert params.writes == [3_750_000]
  controller.sample(23, report(23 * 400), 0)
  assert params.writes == [3_750_000, 4_250_000]


def test_one_slow_drain_resets_recovery_and_reduces_only_after_its_actual_age_limit():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  for second in range(1, 20):
    controller.sample(second, report(second * 400), 0)
  controller.sample(20, report(20 * 400), 1600, drain_age_s=0.3)
  assert controller.healthy_since is None and params.writes == [3_750_000]
  controller.sample(20.5, report(21 * 400), 1600, drain_age_s=0.8)
  assert params.writes == [3_750_000]
  controller.sample(21, report(22 * 400), 1600, drain_age_s=1.3)
  assert params.writes == [3_750_000, 2_812_500]
  fields = controller.status_fields(21)
  assert "bitrate_target_bps=2812500" in fields and "bitrate_blocked=tcp_backpressure" in fields
  assert "state_drain_age_ms=1300.0" in fields and "bitrate_rr_age_ms=0.0" in fields


def test_reconnect_keeps_reduced_rate_and_requires_new_recovery_history():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, 40), 0)
  controller.sample(1, report(200), 0)
  controller.reset_connection()
  controller.sample(100, None, 0)
  assert controller.current == 3_750_000 and params.writes == [3_750_000]
  controller.sample(101, report(100), 0)  # A new SSRC may reuse sequence values.
  assert controller.healthy_since == 101
  controller.close()
  controller.close()
  assert params.writes == [3_750_000, 5_000_000]


@pytest.mark.parametrize("external", [None, 500_000, 4_000_000])
def test_dashboard_or_other_writer_takes_ownership_without_parameter_fighting(external):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, 40), 0)
  controller.sample(0.5, report(200), 0)  # Observe our previous write.
  params.value = external
  controller.sample(1, report(300, 142), 1600)
  assert controller.disabled
  params.value = 3_750_000  # A later external change still must not be restored.
  controller.close()
  assert params.writes == [3_750_000]


@pytest.mark.parametrize("external", [None, 700_000])
def test_shutdown_preserves_external_changes_even_before_next_sample(external):
  params = Params(4_000_000)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, 40), 0)
  controller.sample(0.5, report(200), 0)
  params.value = external
  controller.close()
  assert params.writes == [3_000_000]


def test_pending_async_write_is_not_an_external_change_and_shutdown_restores_last():
  params = Params(deferred=True)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(100, 40), 0)
  controller.sample(2, report(200, 40), 1600)
  assert not controller.disabled and params.writes == [3_750_000]
  params.value = 3_750_000
  controller.sample(3, report(300, 40), 1600)
  assert params.writes == [3_750_000, 2_812_500]
  controller.close()  # The second write has not been persisted yet.
  assert params.writes == [3_750_000, 2_812_500, 5_000_000]


def test_unconfirmed_write_does_not_queue_unbounded_updates():
  params = Params(deferred=True)
  controller = budget.ClusterBitrateController(params)
  for second in range(40):
    controller.sample(second, report(second, 142), 1600)
  assert controller.disabled and params.writes == [3_750_000]
  controller.close()
  assert params.writes == [3_750_000, 5_000_000]


@pytest.mark.parametrize("existing", [0, -1, True, "5000000", 100_000_001])
def test_unknown_parameter_values_disable_auxiliary_tuning(existing):
  params = Params(existing)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 142), 1600)
  controller.close()
  assert controller.disabled and params.writes == []


@pytest.mark.parametrize("stage", ["read", "write"])
def test_parameter_failure_does_not_raise_into_the_video_session(stage):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  setattr(params, "get" if stage == "read" else "put", Mock(side_effect=RuntimeError("unavailable")))
  controller.sample(0, report(0, 142), 1600)
  controller.close()
  assert controller.disabled


@pytest.mark.parametrize("value,expected", [("7000000", 7_000_000), ("bad", 5_000_000), ("0", 5_000_000), ("100000001", 5_000_000)])
def test_restore_uses_the_hardware_stream_environment_default(monkeypatch, value, expected):
  monkeypatch.setenv("STREAM_BITRATE", value)
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 142), 0)
  controller.close()
  assert params.writes[-1] == expected


def _healthy(controller, start, end):
  for second in range(start, end + 1):
    controller.sample(second, report(second * 400), 0)


def _failed_probe():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  _healthy(controller, 1, 21)
  assert params.writes == [3_750_000, 4_250_000]
  controller.sample(24, report(24 * 400, 40), 0)
  assert controller.current == 3_187_500 and controller.recovery_wait_s == 40
  return controller, params


@pytest.mark.parametrize("cause", ["rtcp_loss", "tcp_backpressure", "video_tcp_backpressure", "receiver_tcp_backpressure"])
def test_repeated_failed_probes_wait_longer_without_delaying_congestion_reductions(cause):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  _healthy(controller, 1, 21)
  probe_at = 21
  for failures, wait in enumerate((40, 80, 120, 120), 1):
    failed_at, previous = probe_at + 3, controller.current
    controller.sample(failed_at, report(failed_at * 400, 40 if cause == "rtcp_loss" else 0),
                      0 if cause == "rtcp_loss" else 1600,
                      drain_age_s=1.0 if cause == "tcp_backpressure" else 0.5,
                      send_pressure_age_s=0.35 if cause == "video_tcp_backpressure" else None,
                      receiver_stalled=cause == "receiver_tcp_backpressure")
    assert controller.current == max(budget.BITRATE.minimum_bps, previous * 3 // 4)
    assert controller.recovery_wait_s == wait and controller.probe_failures == failures
    assert controller.probe_at is None
    writes = len(params.writes)
    _healthy(controller, failed_at + 1, failed_at + wait)
    assert len(params.writes) == writes  # Stable at the lower rate does not erase the penalty.
    probe_at = failed_at + wait + 1
    controller.sample(probe_at, report(probe_at * 400), 0)
    assert len(params.writes) == writes + 1 and controller.probe_at == probe_at
    assert params.writes[-1] == min(controller.ceiling, params.writes[-2] + 500_000)


def test_one_probe_is_penalized_once_and_cached_bad_reports_cannot_repeat_reductions():
  controller, params = _failed_probe()
  controller.sample(26, report(26 * 400, 40), 0)  # Actual additional down, without another up.
  assert params.writes[-1] == 2_390_625
  for second in range(27, 40):
    controller.sample(second, report(26 * 400, 40), 0)
  assert len(params.writes) == 4 and controller.probe_failures == 1
  assert controller.recovery_wait_s == 40


@pytest.mark.parametrize("delay,failures", [(30.001, 1), (60.0, 1), (60.001, 0)])
def test_unvalidated_probe_increases_recovery_wait_only_within_failure_window(delay, failures):
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  _healthy(controller, 1, 21)
  for second in range(22, 51):
    controller.sample(second, None, 0)
  controller.sample(21 + delay, report(30_000, 40), 0)
  assert controller.current == 3_187_500  # Congestion is reduced on either side of the boundary.
  assert controller.probe_failures == failures
  assert controller.recovery_wait_s == (40 if failures else 20)
  assert controller.probe_at is None
  assert ("failed_probe_age_s=" in budget.flog.call_args.args[0]) is bool(failures)


def test_validated_probe_does_not_increase_recovery_wait_within_failure_window():
  params = Params(2_000_000)
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  _healthy(controller, 1, 21)
  assert controller.current == 2_000_000 and controller.probe_at == 21
  _healthy(controller, 22, 60)
  assert controller.probe_at is None
  controller.sample(61, report(61 * 400, 40), 0)
  assert controller.current == 1_500_000
  assert controller.probe_failures == 0 and controller.recovery_wait_s == 20
  assert "failed_probe_age_s=" not in budget.flog.call_args.args[0]


def test_replaced_media_source_does_not_charge_its_loss_to_the_previous_probe():
  controller, params = _failed_probe()
  _healthy(controller, 25, 65)
  assert controller.probe_at == 65
  controller.sample(67, report(100, 40, ssrc=2), 0)  # Retain the existing two-second down interval.
  assert params.writes[-1] == 3_687_500 * 3 // 4
  assert controller.probe_at is None and controller.healthy_since is None
  assert controller.probe_failures == 1 and controller.recovery_wait_s == 40


def test_backoff_relaxes_only_after_the_raised_probe_has_thirty_healthy_seconds():
  controller, params = _failed_probe()
  _healthy(controller, 25, 64)
  assert controller.recovery_wait_s == 40 and len(params.writes) == 3
  controller.sample(65, report(65 * 400), 0)
  assert controller.current == 3_687_500 and controller.probe_at == 65
  _healthy(controller, 66, 95)
  assert len(params.writes) == 4 and controller.recovery_wait_s == 40
  controller.sample(96, report(96 * 400), 0)
  assert controller.recovery_wait_s == 20 and controller.probe_failures == 1
  assert controller.current == 4_187_500 and controller.probe_at == 96
  _healthy(controller, 97, 126)
  assert controller.current == 4_187_500  # The new probe still needs its own validation.
  _healthy(controller, 127, 158)
  assert controller.current == controller.ceiling == 5_000_000


def test_single_decoder_error_interrupts_probe_validation_without_reducing_rate():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  _healthy(controller, 1, 41)
  assert params.writes == [3_750_000, 4_250_000]  # No second increase after just 20s.
  controller.note_decoder_error(42, 5)
  _healthy(controller, 42, 74)
  assert params.writes == [3_750_000, 4_250_000]
  controller.note_decoder_error(75, 5)  # A duplicate cannot block validation.
  _healthy(controller, 75, 75)
  assert params.writes == [3_750_000, 4_250_000, 4_750_000]


def test_missing_polls_cannot_count_as_healthy_time_at_the_raised_rate():
  params = Params()
  controller = budget.ClusterBitrateController(params)
  controller.sample(0, report(0, 40), 0)
  _healthy(controller, 1, 28)
  controller.sample(65, report(65 * 400), 0)
  assert controller.healthy_since == 65
  assert params.writes == [3_750_000, 4_250_000]
  _healthy(controller, 66, 95)
  assert params.writes == [3_750_000, 4_250_000, 4_750_000]


@pytest.mark.parametrize("interrupt", ["loss", "degraded", "slow_drain", "no_report", "cached_report"])
def test_probe_validation_requires_uninterrupted_fresh_health(interrupt):
  controller, params = _failed_probe()
  _healthy(controller, 25, 94)  # Up at65, then29 healthy fresh reports.
  assert controller.probe_at == 65 and controller.recovery_wait_s == 40
  for second in range(95, 101):
    current_report = (None if interrupt == "no_report" else
                      report((94 if interrupt == "cached_report" else second) * 400, 4 if interrupt == "loss" else 0))
    controller.sample(second, current_report, 1600 if interrupt == "slow_drain" else 0,
                      drain_age_s=0.3 if interrupt == "slow_drain" else None, degraded=interrupt == "degraded")
  assert len(params.writes) == 4 and controller.recovery_wait_s == 40
  _healthy(controller, 101, 130)
  assert len(params.writes) == 4 and controller.recovery_wait_s == 40
  controller.sample(131, report(131 * 400), 0)
  assert controller.recovery_wait_s == 20 and len(params.writes) == 5


def test_reconnect_keeps_backoff_but_requires_new_reports_and_clears_probe_ownership():
  controller, params = _failed_probe()
  _healthy(controller, 25, 65)
  assert controller.probe_at == 65
  controller.reset_connection()
  assert controller.probe_at is None and controller.healthy_since is None
  assert controller.recovery_wait_s == 40 and controller.probe_failures == 1
  controller.sample(100, None, 0)
  _healthy(controller, 101, 140)
  assert len(params.writes) == 4 and controller.recovery_wait_s == 40
  controller.sample(141, report(141 * 400), 0)
  assert controller.current == 4_187_500
  fields = controller.status_fields(142)
  assert "bitrate_recovery_wait_s=40.0" in fields and "bitrate_probe_failures=1" in fields
  assert "bitrate_probe_age_s=1.0" in fields


def test_external_parameter_owner_is_preserved_even_after_failed_probes():
  controller, params = _failed_probe()
  params.value = 777_777
  controller.sample(25, report(25 * 400, 40), 0)
  controller.close()
  assert controller.disabled and len(params.writes) == 3
  assert params.value == 777_777 and controller.probe_failures == 1


def test_backoff_reduces_overshooting_probes_in_a_synthetic_nine_hundred_second_link():
  class FixedRecoveryController(budget.ClusterBitrateController):
    def _publish(self, value, now, reason):
      super()._publish(value, now, reason)
      # Baseline: the same existing loss/down/quality rules, with the old
      # fixed20s recovery and no memory of a failed higher-rate probe.
      self.probe_at = None
      self.recovery_wait_s = budget.BITRATE.recovery_s

  def replay(controller_type):
    params = Params()
    controller = controller_type(params)
    for second in range(900):
      # This hypothetical link reports congestion above2.5Mbps; it is a
      # deterministic controller experiment, not a decoder/FPS simulation.
      controller.sample(second, report(second * 400, 40 if controller.current > 2_500_000 else 0), 0)
    previous, increases, decreases = controller.ceiling, 0, 0
    for value in params.writes:
      increases += value > previous
      decreases += value < previous
      previous = value
    assert budget.BITRATE.minimum_bps <= controller.current <= controller.ceiling
    return increases, decreases

  fixed, adaptive = replay(FixedRecoveryController), replay(budget.ClusterBitrateController)
  assert adaptive[0] < fixed[0] and adaptive[1] < fixed[1]

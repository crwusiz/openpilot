import pytest

from scripts.compare_cluster_camera import compare


def report(clock, fps, gap, *, parked=0, off=0, hidden=0, extra=""):
  return (f"[{clock}] [CLUSTER_H264_PI_PERF] codec=h264 | display_fps=30.00 | camera_display_fps={fps} | "
          + f"camera_display_gap_max_ms={gap} | park_page_visible={parked} | hidden_camera_fps={hidden} | screen_off={off}{extra}")


def test_comparison_uses_new_camera_frames_per_report_even_if_feedback_arrives_together():
  counts = " | camera_yuv_frames=8.00 | camera_rgb_frames=2.00"
  lines = [
    report("23:59:57", 99, 9999),  # Outside the selected window across midnight.
    report("23:59:59", 0, 0, extra=" | camera_yuv_frames=0 | camera_rgb_frames=0"),
    report("00:00:01", 10, 2000, extra=counts),
    report("00:00:01", 20, 100),
    "[00:00:01] [CLUSTER_H264_PI_PERF] transport=webrtc | recovery_reason=video_stale | screen_off=0",
    report("00:00:01", 0, 3000, parked=1),
    report("00:00:01", 0, 3000, off=1),
    report("00:00:01", 0, 3000, hidden=2),
    report("00:00:01", 0, 9000, extra=" | camera_view_hidden=1 | camera_yuv_frames=1 | camera_rgb_frames=0"),
    report("00:00:01", "nan", 3500),
    report("00:00:02", 30, 9999),
  ]
  result = compare(lines, ("23:59:59", "00:00:01"))
  assert "3 eligible reports, 4 hidden, 1 incomplete" in result
  assert "8.99 -> 10.00 (+1.01 fps)" in result
  assert "2744.31 ms -> 2000.00 ms (-744.31 ms)" in result
  assert "80.0% YUV (8 YUV, 2 RGB, 2/3 reports with counts)" in result


def test_measured_stall_counts_are_not_inferred_from_legacy_maxima_or_hidden_camera_reports():
  extra = " | camera_stalls_500ms=2 | state_gap_max_ms=501 | camera_decode_to_display_max_ms=61.2"
  output = compare([report("11:01:01", 12, 610, extra=extra), report("11:01:02", 13, 606),
                    report("11:01:03", 0, 620, hidden=1, extra=extra)])
  assert "Completed camera stalls >= 500 ms: 2 (1/2 reports with counts)" in output
  assert "Longest decode-to-display time on Pi: 61.20 ms" in output and "TCP state 1/1" in output
  assert "Completed camera stalls" not in compare([report("11:00:00", 5, 650)])


def test_interval_rate_uses_elapsed_display_time_and_rejects_partial_or_invalid_counts():
  def sample(count, ms, short, medium, **kwargs):
    extra = f" | camera_intervals={count} | camera_interval_sum_ms={ms} | camera_gaps_100ms={short} | camera_gaps_250ms={medium}"
    return report("11:01:01", 20, 300, extra=extra, **kwargs)

  legacy = report("11:01:00", 20, 300)
  output = compare([legacy, sample(1, 300, 1, 1), sample(0, 0, 0, 0), sample(9, 500, 1, 0), sample(20, 2000, 5, 4, parked=1),
                    sample(2, 400, 3, 1), sample(2.5, 400, 1, 1), sample(5, 0, 1, 0), sample(5, 1000, 1, "nan")])
  assert "Camera FPS over completed intervals: 12.50 (10 intervals, 3/8 reports with counts)" in output
  assert "Camera intervals >= 100 ms: 2 (20.00%), >= 250 ms: 1 (10.00%)" in output
  assert "Camera intervals" not in compare([legacy, sample(0, 0, 0, 0)])


def test_gap_is_unknown_until_presentation_resumes():
  result = compare([report("12:00:00", 0, 0)])
  assert "no completed interval" in result
  assert "Presented camera frames by path: unavailable" in result
  assert "Longest completed RTP gap" not in result


def test_stage_peaks_are_independent_and_stall_fraction_counts_only_visible_reports():
  rows = [
    report("17:00:00", 18, 499, extra=" | rtp_gap_max_ms=125 | jitter_output_gap_max_ms=350 | decoded_gap_max_ms=405"),
    report("17:00:01", 9, 500, extra=" | rtp_gap_max_ms=210 | jitter_output_gap_max_ms=330 | decoded_gap_max_ms=450"),
    report("17:00:02", 0, 5000, parked=1, extra=" | rtp_gap_max_ms=4999"),
    report("17:00:03", 0, 0, extra=" | rtp_gap_max_ms=nan | jitter_output_gap_max_ms=-1"),
  ]
  result = compare(rows)
  assert ">= 500 ms: 1/3 (33.33%)" in result
  assert "Longest completed RTP gap: 210.00 ms at 17:00:01" in result
  assert "Longest completed reassembly gap: 350.00 ms at 17:00:00" in result
  assert "Longest completed decode gap: 450.00 ms at 17:00:01" in result
  assert "500.00 ms (-2244.31 ms) at 17:00:01" in result
  assert "RTP 0/1, reassembly 0/1, decode 1/1" in result


@pytest.mark.parametrize("boundary", [
  report("17:00:01", 10, 50, hidden=1), report("17:00:01", "nan", 50),
  "[17:00:01] [CLUSTER_H264_CONNECTED] new session",
])
def test_stage_gaps_do_not_cross_hidden_invalid_or_reconnected_reports(boundary):
  result = compare([
    report("17:00:00", 10, 50, extra=" | decoded_gap_max_ms=485"),
    boundary,
    report("17:00:02", 5, 1000, extra=" | decoded_gap_max_ms=12"),
    report("17:00:03", 17, 100, extra=" | decoded_gap_max_ms=540"),
    "[17:00:03] [CLUSTER_H264_PI_PERF] recovery_reason=video_stale",
    report("17:00:04", 1, 510, extra=" | decoded_gap_max_ms=15 | rtp_gap_max_ms=550"),
    report("17:00:05", 14, 800),
  ])
  assert ">= 1000 ms: 1/5 (20.00%)" in result
  assert "decode 1/2, RTP 1/1" in result


def test_sender_stats_or_an_empty_selected_window_cannot_stand_in_for_camera_presentation():
  lines = [report("09:00:00", 19, 72), "[10:00:00] [CLUSTER_H264_PERF] video_fps=19.99"]
  with pytest.raises(ValueError, match="No eligible camera reports"):
    compare(lines, ("10:00:00", "10:00:05"))


@pytest.mark.parametrize(("completed", "age", "show_bound"), [(0, 1400, True), (500, 1400, True), (1500, 1400, False)])
def test_visible_camera_stall_uses_display_age_independently_of_completed_gaps(completed, age, show_bound):
  lines = [
    report("09:00:00", 12, completed, extra=" | camera_view_hidden=0 | camera_display_age_ms=15"),
    report("09:00:01", 0, 0, hidden=2, extra=f" | camera_view_hidden=0 | camera_display_age_ms={age}"),
    report("09:00:02", 0, 0, extra=" | camera_view_hidden=1 | camera_display_age_ms=9000"),
  ]
  result = compare(lines)
  assert "2 eligible reports, 1 hidden" in result
  assert "8.99 -> 6.00" in result
  if show_bound:
    assert "at least 1400.00 ms" in result
  else:
    assert "Sampled gap still in progress" not in result

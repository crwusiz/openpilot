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


def test_gap_is_unknown_until_presentation_resumes():
  result = compare([report("12:00:00", 0, 0)])
  assert "no completed interval" in result
  assert "Presented camera frames by path: unavailable" in result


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

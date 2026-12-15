import json

import pytest

from scripts.compare_cluster_camera import camera_lines, compare


def report(clock, fps, gap, *, parked=0, off=0, hidden=0, extra=""):
  return (f"[{clock}] [CLUSTER_H264_PI_PERF] codec=h264 | display_fps=30.00 | camera_display_fps={fps} | "
          + f"camera_display_gap_max_ms={gap} | park_page_visible={parked} | hidden_camera_fps={hidden} | screen_off={off}{extra}")


def test_debug_and_segmented_rlog_reports_match_in_numeric_segment_order(tmp_path):
  zstandard = pytest.importorskip("zstandard")
  pytest.importorskip("capnp")
  from openpilot.cereal import log

  entries = [report("08:59:59", 19, 56, extra=" | hud_prepare_jobs=10 | hud_prepared=8 | hud_reused=3"),
             report("09:00:00", 18, 511, extra=" | hud_prepare_jobs=9 | hud_prepared=5 | hud_reused=4")]
  for segment, line in zip((2, 10), entries, strict=True):
    folder = tmp_path / f"route--{segment}"
    folder.mkdir()
    raw = log.Event.new_message(logMessage=json.dumps({"msg": "unrelated"})).to_bytes()
    raw += log.Event.new_message(logMessage=json.dumps({"msg": line})).to_bytes()
    (folder / "rlog.zst").write_bytes(zstandard.ZstdCompressor().compress(raw))
  debug = tmp_path / "cluster_debug.log"
  debug.write_text("\n".join(entries), encoding="utf-8")
  assert list(camera_lines(tmp_path)) == [entries[0], None, entries[1]]
  assert compare(camera_lines(debug)) == compare(camera_lines(tmp_path))
  assert "HUD jobs started: 19, prepared frames used: 13, cached frames reused: 7" in compare(camera_lines(tmp_path))
  segment = tmp_path / "route--10/rlog.zst"
  segment.write_bytes(zstandard.ZstdCompressor().compress(raw + raw[:12]))
  with pytest.warns(UserWarning, match="Incomplete camera data"):
    assert list(camera_lines(segment)) == [entries[1]]


def test_drive_filter_matches_preceding_valid_gear_across_contiguous_segments_only(tmp_path):
  zstandard = pytest.importorskip("zstandard")
  pytest.importorskip("capnp")
  from openpilot.cereal import log

  def save(name, *records):
    folder = tmp_path / name
    folder.mkdir()
    data = b"".join(record.to_bytes() for record in records)
    (folder / "rlog.zst").write_bytes(zstandard.ZstdCompressor().compress(data))

  def gear(ms, value, valid=True):
    return log.Event.new_message(logMonoTime=ms * 1_000_000, valid=valid, carState={"gearShifter": value})

  def camera(ms, value):
    return log.Event.new_message(logMonoTime=ms * 1_000_000, logMessage=json.dumps({"msg": value}))

  first = report("13:20:00", 20, 50, extra=" | decoded_gap_max_ms=600")
  second = report("13:20:01", 14, 620, extra=" | decoded_gap_max_ms=71")
  ignored = report("13:20:02", 0, 9999)
  save("a--0", camera(100, first), camera(80, ignored), gear(90, "drive"), gear(110, "park"), camera(120, ignored),
       gear(130, "drive", valid=False), camera(140, ignored), gear(150, "drive"))
  save("a--1", camera(401, ignored), camera(400, second))
  save("a--2", gear(1000, "drive"))
  save("a--4", camera(1010, ignored), gear(1020, "drive"))
  save("b--5", camera(1030, ignored))
  lines = list(camera_lines(tmp_path, drive_only=True))
  assert [line for line in lines if line] == [first, second]
  assert "decode 0/1" in compare(lines)
  with pytest.raises(ValueError, match="carState"):
    list(camera_lines(tmp_path / "cluster_debug.log", drive_only=True))


def test_optional_resource_samples_exclude_stale_hidden_and_invalid_readings():
  sample = " | pi_system_cpu_pct=15 | pi_cpu_pct=115 | pi_gpu_pct=8 | pi_wifi_freq_mhz=2457 | pi_wifi_signal_dbm=-43"
  values = compare([
    report("11:00:00", 19, 61, extra=sample + " | pi_resource_age_ms=1900"),
    report("11:00:01", 20, 57, extra=sample + " | pi_resource_age_ms=5001"),
    report("11:00:02", 0, 0, off=1, extra=sample + " | pi_resource_age_ms=500"),
    report("11:00:03", 16, 110, extra=" | pi_resource_age_ms=30 | pi_gpu_pct=999 | pi_wifi_signal_dbm=10"),
  ])
  assert "Pi system CPU: median 15.0%, max 15.0% (n=1)" in values
  assert "Pi receiver CPU (100% per core): median 115.0%" in values
  assert "Pi GPU: median 8.0%, max 8.0% (n=1)" in values
  assert "Pi Wi-Fi frequency (MHz): 2457" in values
  assert "minimum -43.0 dBm (n=1)" in values


def test_transport_outages_are_counted_separately_from_presentation_gaps():
  ended = "[CLUSTER_H264_DISCONNECTED] codec=h264 | phase=video_transport"
  start = "[CLUSTER_H264_CONNECTED] codec=h264"
  lines = [
    "[23:59:44] " + ended,
    "[23:59:58] " + start,
    report("23:59:58", 20, 54),
    "[23:59:59] [CLUSTER_H264_ERROR] codec=h264 | phase=scene_state | TimeoutError",
    "[23:59:59] " + ended,  # Another worker completed during the same teardown.
    "[00:00:01] [CLUSTER_H264_ERROR] codec=h264 | phase=connect | TimeoutError",
    "[00:00:05] " + start,
    report("00:00:06", 18, 74),
    "[00:00:07] " + ended,
    None,  # Another route or a missing gear observation.
    "[00:00:11] " + start,
  ]
  output = compare(lines, ("23:59:55", "00:00:12"))
  assert "Transport session ends: 2 (scene_state 1, video_transport 1)" in output
  assert "1 observed, total 6 s, max 6 s" in output
  assert "2744.31 ms -> 74.00 ms" in output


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

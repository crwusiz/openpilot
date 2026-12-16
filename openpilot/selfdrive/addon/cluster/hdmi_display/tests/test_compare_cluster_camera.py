import json

import pytest

from scripts.compare_cluster_camera import camera_lines, compare, rtp_gap_stage


def report(clock, fps, gap, *, parked=0, off=0, hidden=0, extra=""):
  return (f"[{clock}] [CLUSTER_H264_PI_PERF] codec=h264 | display_fps=30.00 | camera_display_fps={fps} | "
          + f"camera_display_gap_max_ms={gap} | park_page_visible={parked} | hidden_camera_fps={hidden} | screen_off={off}{extra}")


@pytest.mark.parametrize("seq,kernel,read,dispatch,write,expected", [
  (1, 600, 2, 1, 50, "C4 handoff to Pi kernel"),
  (1, 600, 2, 1, 595, "at or before C4 handoff"),
  (1, 600, 2, 1, 270, "mixed"),
  (1, 12, 590, 1, None, "Pi socket read"),
  (1, 12, 1, 590, 50, "Pi dispatch"),
  (2, 600, 2, 1, 50, "non-consecutive"),
  (65535, 600, 2, 1, 50, "non-consecutive"),
  (1, 600, 2, 1, "nan", "unmatched"),
  (1, 600, 2, 90, 50, "unmatched"),
  (1, None, 2, 1, 50, "unmatched"),
])
def test_rtp_gap_matches_only_the_same_packet_pair(seq, kernel, read, dispatch, write, expected):
  values = {"seq_step": seq, "max_ms": 600, "kernel_ms": kernel, "socket_wait_ms": read,
            "dispatch_ms": dispatch, "prev_wait_ms": 3, "write_ms": write}
  assert rtp_gap_stage({f"rtp_gap_{key}": str(value) for key, value in values.items() if value is not None}) == expected


def test_rtp_gap_summary_handles_mixed_receiver_versions():
  peak = (" | rtp_gap_max_ms=600 | udp_rtp_timed=100 | udp_rtp_seen=101 | rtp_gap_seq_step=1 | rtp_gap_kernel_ms=600"
          + " | rtp_gap_socket_wait_ms=3 | rtp_gap_dispatch_ms=0 | rtp_gap_prev_wait_ms=3 | rtp_gap_write_ms=47"
          + " | rtp_gap_tcp_updates=2 | c4_wifi_ps=disabled | rtp_gap_probe_sent=3 | rtp_gap_probe_acks=1 | rtp_gap_probe_min_ms=27")
  lines = [report("08:10:00", 12, 611, extra=peak),
           report("08:10:01", 20, 59, extra=" | rtp_gap_max_ms=54 | c4_wifi_ps=disabled"),
           report("08:10:02", 15, 625, extra=" | rtp_gap_max_ms=500"),
           report("08:10:03", 19, 500, extra=peak, parked=1)]
  result = compare(lines, drive_reference=True)
  assert "RTP gap >= 500 ms: 2/3 reports" in result
  assert "RTP gap reports 20.31% -> 66.67%" in result
  assert "disabled 1/2 (50.00%)" in result
  assert "100/101 RTP packets" in result
  assert "C4 handoff to Pi kernel 1, unmatched 1" in result
  assert "TCP state updates during measured RTP gaps: 1/1" in result
  assert "UDP round trip completed during RTP gap: 1/1 reports, within 100 ms: 1/1" in result
  assert "RTP gap stages" not in compare(lines[2:])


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
  sender = "[13:20:00] [CLUSTER_H264_PERF] video_fps=19.99 | source_seq_gaps=0"
  save("a--1", camera(401, ignored), camera(400, second), camera(390, sender), camera(410, sender))
  save("a--2", gear(1000, "drive"))
  save("a--4", camera(1010, ignored), gear(1020, "drive"))
  save("b--5", camera(1030, ignored))
  lines = list(camera_lines(tmp_path, drive_only=True))
  assert [line for line in lines if line] == [first, sender, second]
  assert "C4 encoder input to cluster FPS: mean 19.99" in compare(lines)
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


def test_drive_reference_normalizes_by_camera_time_and_requires_complete_counts():
  counts = " | camera_intervals=30 | camera_interval_sum_ms=2000 | camera_gaps_100ms=1 | camera_gaps_250ms=1"
  sample = report("11:02:00", 16, 550, extra=counts + " | camera_stalls_500ms=1")
  output = compare([sample, report("11:02:01", 0, 1000, hidden=1)], drive_reference=True)
  assert "2026-12-16 D-only -> selected D-only: camera FPS 16.37 -> 15.00" in output
  assert "longest gap 1436.01 -> 550.00 ms, stalls >= 500 ms per minute 15.04 -> 30.00" in output
  assert "D-only" not in compare([sample])
  assert "D-only" not in compare([sample, report("11:02:02", 20, 60, extra=counts)], drive_reference=True)
  assert "D-only" not in compare([report("11:02:00", 16, 550, extra=counts + " | camera_stalls_500ms=2")], drive_reference=True)


def test_gap_is_unknown_until_presentation_resumes():
  result = compare([report("12:00:00", 0, 0)])
  assert "no completed interval" in result
  assert "Presented camera frames by path: unavailable" in result
  assert "Longest completed RTP gap" not in result


def test_consecutive_rtp_pauses_only_compare_matched_submissions_and_visible_recovery():
  fields = " | rtp_contiguous_gap_max_ms=640 | rtp_submit_gap_ms=49 | rtp_submit_call_max_ms=1 | yuv_recovery_dequeued=3"
  result = compare([
    report("17:00:00", 17, 670, extra=fields),
    report("17:00:01", 18, 690, extra=fields.replace("=49", "=501")),
    report("17:00:02", 17, 699, extra=fields.replace("max_ms=1", "max_ms=160")),
    report("17:00:03", 19, 480, extra=" | rtp_contiguous_gap_max_ms=460"),
    report("17:00:04", 16, 700, extra=fields, hidden=1),
    report("17:00:05", 20, 120),
  ])
  assert "YUV frames dequeued during burst recovery: 9 (3/5 reports with counts)" in result
  assert "matched C4 submission gap and calls <= 75 ms: 1/3" in result
  assert "Longest completed consecutive RTP gap: 640.00 ms" in result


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


def test_sender_and_visible_decoder_reports_have_independent_sampling_windows():
  result = compare([
    "[09:59:59] [CLUSTER_H264_PERF] video_fps=0 | source_seq_gaps=100",
    "[10:00:00] [CLUSTER_H264_PERF] video_fps=20.0 | source_seq_gaps=0",
    "[10:00:00] [CLUSTER_H264_SEND_PERF] submitted_fps=20.0 | pacing=1 | max_batch_packets=4 | frame_send_span_max_ms=16 | late_slots=2",
    report("10:00:01", 20, 50, extra=" | decoded_fps=19.99"),
    report("10:00:02", 0, 0, off=1, extra=" | decoded_fps=0"),
    "[10:00:10] [CLUSTER_H264_SEND_PERF] submitted_fps=19.8 | pacing=0",
    "[10:00:10] [CLUSTER_H264_PERF] video_fps=nan | source_seq_gaps=1",
  ], ("10:00:00", "10:00:10"))
  assert "C4 encoder input to cluster FPS: mean 20.00" in result
  assert "C4 input sequence gaps: 1 (2 reports)" in result
  assert "C4 submitted FPS: mean 19.90" in result
  assert "C4 RTP pacing enabled: 1/2" in result
  assert "Peak batch: 4 packets, longest frame send span: 16.00 ms, late slots: 2" in result
  assert "Pi decoded (visible) FPS: mean 19.99" in result
  assert "1 eligible reports, 1 hidden, 0 incomplete" in result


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

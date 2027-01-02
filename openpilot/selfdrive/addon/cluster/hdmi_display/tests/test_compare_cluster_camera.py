import json
import sys

import pytest

from scripts.compare_cluster_camera import DriveFeedback, camera_lines, compare, main, rtp_gap_stage, rtp_link_evidence, stable_navigation


def report(clock, fps, gap, *, parked=0, off=0, hidden=0, extra=""):
  return (f"[{clock}] [CLUSTER_H264_PI_PERF] codec=h264 | display_fps=30.00 | camera_display_fps={fps} | "
          + f"camera_display_gap_max_ms={gap} | park_page_visible={parked} | hidden_camera_fps={hidden} | screen_off={off}{extra}")


def test_c4_radio_windows_are_independent_of_pi_resources_and_reported_only_when_fresh():
  tx = " | c4_wifi_freq_mhz=2457 | c4_wifi_signal_dbm=-58 | c4_wifi_tx_good=660 | c4_wifi_tx_bad=3"
  rows = [report("13:20:10", 18, 680, extra=tx + " | c4_wifi_span_ms=5001 | c4_wifi_age_ms=950"),
          report("13:20:11", 19, 100, extra=tx + " | c4_wifi_span_ms=5001 | c4_wifi_age_ms=5001"),
          report("13:20:12", 19, 100, extra=tx + " | c4_wifi_span_ms=20000 | c4_wifi_age_ms=50"),
          report("13:20:13", 19, 100, extra=tx + " | c4_wifi_span_ms=5001 | c4_wifi_age_ms=50", off=1)]
  result = compare(rows)
  assert "C4 Wi-Fi signal: median -58.0 dBm, minimum -58.0 dBm (n=2)" in result
  assert "C4 Wi-Fi frequency (MHz): 2457" in result and "Pi Wi-Fi frequency" not in result
  assert "TXGOOD +660, TXBAD +3 over 1 sampled intervals" in result
  assert "c4_wifi_tx_bad=" not in result
  details = compare(rows, gap_details=True)
  assert "13:20:10 | c4_wifi_" in details and details.count("c4_wifi_tx_bad=3") == 1


def test_slice_repair_counts_exclude_resets_hidden_video_and_old_receivers():
  def sample(second, requested, filled, off=0):
    return report(f"10:00:{second:02}", 20, 50, extra=f" | jitter_slice_nacks={requested} | jitter_slice_fills={filled}", off=off)

  rows = [sample(1, 1, 0), sample(2, 3, 1), sample(3, 4, 2, off=1), sample(4, 8, 4), None,
          sample(5, 20, 10), sample(6, 1, 0), sample(7, 2, 1), report("10:00:08", 20, 50), sample(9, 6, 5)]
  result = compare(rows)
  assert "Single-slice burst repair requests: 3 over 2 observed report intervals" in result
  assert "Requested slice gaps filled in time: 2 over 2 observed report intervals" in result


def test_compare_scene_traffic_and_burst_recovery_respects_new_connections():
  peak = (" | rtp_gap_max_ms=501 | rtp_pi_rx_packets=0 | rtp_pi_rx_span_ms=260"
          + " | camera_gap_rtp_count=1 | camera_gap_rtp_total_ms=501 | camera_gap_rtp_max_ms=501"
          + " | camera_gap_rtp_to_decode_ms=22 | camera_gap_decode_to_display_ms=17")
  sender = "[10:00:01] [CLUSTER_H264_PERF] codec=h264 | state_fps=10 | state_kbps=72 | state_encoding=zlib-prev-d2"
  reports = [sender, report("10:00:01", 15, 560, extra=peak + " | jitter_burst_releases=9 | yuv_stale_skipped=4"),
             report("10:00:02", 18, 150, extra=" | jitter_burst_releases=11"), None,
             report("10:00:03", 20, 50, extra=" | jitter_burst_releases=100 | jitter_history_releases=13"),
             report("10:00:04", 19, 52, extra=" | jitter_burst_releases=101 | jitter_history_releases=17")]
  result = compare(reports, drive_reference=True)
  assert "TCP scene zlib-prev-d2: median estimated 900 bytes per update" in result
  assert "Early keyframe releases after delayed pictures: 3 over 2 observed report intervals" in result
  assert "Early keyframe releases after sender history expired: 4 over 1 observed report intervals" in result
  assert "Stale YUV frames skipped before a newer picture: 4 (1/4 reports with counts)" in result
  assert "resume to decode 22.00 ms, decode to display 17.00 ms (1 reports)" in result
  assert "Pi interface received no packets in the local probe window (all traffic, >= 100 ms): 1/1" in result
  assert "2026-12-19 D-only -> selected D-only: RTP gap reports 3.95%" in result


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
  lines = [report("08:10:00", 12, 611, extra=peak + " | rtp_preprobe_path_ms=52.5"),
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
  assert "excluding Pi wait (consecutive RTP): median 52.50 ms over 1 reports" in result
  assert "2026-12-17 D-only -> selected D-only: RTP gap reports 2.28% -> 66.67%" in result
  assert "RTP gap stages" not in compare(lines[2:])


@pytest.mark.parametrize("changes,expected", [
  ({}, "echo delayed or absent, TCP also quiet"),
  ({"rtp_gap_probe_acks": 1, "rtp_gap_probe_first_ms": 380, "rtp_gap_tcp_updates": 3}, "echo delayed or absent, TCP progressed"),
  ({"rtp_gap_probe_acks": 1, "rtp_gap_probe_first_ms": 80}, "small UDP round trip fast during media gap"),
  ({"rtp_gap_probe_acks": 1, "rtp_gap_probe_min_ms": 20}, "first echo timing unknown"),
  ({"rtp_gap_probe_acks": 0, "rtp_gap_probe_first_ms": 10}, "inconsistent echo timing"),
  ({"rtp_gap_probe_acks": 1, "rtp_gap_probe_first_ms": 480}, "inconsistent echo timing"),
  ({"rtp_gap_probe_acks": 1, "rtp_gap_probe_first_ms": 150}, "intermediate echo delay"),
  ({"rtp_preprobe_path_ms": 300}, "previous RTP or return to C4 delayed"),
  ({"rtp_gap_probe_delay_ms": 525}, "insufficient early probe window"),
  ({"rtp_probe_echo_submitted": 0}, "C4 echo send error"),
  ({"rtp_probe_echo_submitted": None}, "unmatched probe"),
  ({"rtp_gap_prev_wait_ms": 40}, "unmatched probe"),
  ({"rtp_preprobe_path_ms": "nan"}, "unmatched probe"),
])
def test_udp_evidence_compares_the_first_query_with_its_own_reply(changes, expected):
  fields = {"rtp_gap_kernel_ms": 600, "rtp_gap_max_ms": 600, "rtp_gap_prev_wait_ms": 2, "rtp_preprobe_path_ms": 20,
            "rtp_gap_probe_delay_ms": 130, "rtp_probe_echo_submitted": 1, "rtp_gap_probe_acks": 0, "rtp_gap_tcp_updates": 0}
  assert rtp_link_evidence(fields | changes) == expected


def test_burst_and_tcp_evidence_is_scoped_to_measured_visible_gaps():
  peak = (" | rtp_gap_max_ms=600 | rtp_gap_kernel_ms=600 | rtp_gap_prev_wait_ms=3 | rtp_gap_socket_wait_ms=3 | rtp_gap_dispatch_ms=0"
          + " | rtp_gap_write_ms=40 | rtp_gap_prev_1ms=3 | rtp_gap_next_1ms=6 | rtp_gap_socket_drops=2 | rtp_gap_tcp_updates=1"
          + " | rtp_probe_tcp_unacked=2 | rtp_probe_tcp_last_ack_ms=210 | rtp_gap_probe_sent=3 | rtp_gap_probe_acks=0"
          + " | rtp_gap_probe_delay_ms=130 | rtp_preprobe_path_ms=45 | rtp_probe_echo_submitted=1"
          + " | rtp_probe_tcp_retrans_total=66 | rtp_probe_tcp_span_ms=260 | rtp_probe_tcp_retrans_delta=3")
  sender = "[10:00:00] [CLUSTER_H264_SEND_PERF] pacing=1 | rtp_packets=240 | rtp_peak_1ms=6 | pacing_overdue_frames=1"
  result = compare([
    "[10:00:00] [CLUSTER_H264_CONNECTED] codec=h264 | bitrate_start_target_bps=1500000 | bitrate_ceiling_bps=5000000",
    sender, sender + " | rtp_over4_1ms=6", sender + " | rtp_over4_1ms=999",
    report("10:00:01", 10, 600, extra=peak + " | rtp_gap_seq_step=1"),
    report("10:00:02", 10, 600, extra=peak + " | rtp_gap_seq_step=2"),
    report("10:00:03", 10, 600, extra=peak + " | rtp_gap_seq_step=1", parked=1),
    "[10:00:04] [CLUSTER_H264_CONNECTED] codec=h264 | bitrate_start_target_bps=external",
  ])
  assert "1500000 bps x 1, external x 1" in result
  assert "peak 6, attempts above 4: 6/240 (2.50%), frames with expired pacing budget: 1 (1 reports)" in result
  assert "4 datagrams in 2/2 measured gaps" in result
  assert "with >4 writes in 1 ms at either edge: 1/1" in result
  assert "echo delayed or absent, TCP progressed 1" in result
  assert "last ACK >= 200 ms old at first probe on C4: 1/1" in result
  assert "TCP retransmissions between matching C4 probes: 3 segments in 1/1 windows" in result


def test_reordered_peak_just_below_threshold_is_context_only_for_a_completed_display_stall():
  extra = (" | rtp_gap_max_ms=496.98 | rtp_gap_kernel_ms=498.44 | rtp_gap_seq_step=65533 | rtp_gap_probe_sent=3 | rtp_gap_probe_acks=0"
           + " | rtp_probe_pi_span_ms=250 | rtp_probe_c4_seen=3 | rtp_probe_c4_echoes=1 | rtp_probe_c4_span_ms=10")
  lines = [report("19:09:40", 13, 566.61, extra=extra), report("19:09:41", 20, 250, extra=extra)]
  assert "RTP peaks under" not in compare(lines)
  result = compare(lines, gap_details=True)
  assert "RTP gap >= 500 ms: 0/2 reports" in result
  assert "RTP peaks under 500 ms" in result and "19:09:40 | non-consecutive" in result
  assert "probe_c4_span_ms=10" in result and "19:09:41 | non-consecutive" not in result
  assert "Three UDP queries" not in result


def test_queries_are_counted_by_group_even_when_rtp_is_reordered():
  peak = (" | rtp_gap_max_ms=560 | rtp_gap_seq_step=65533 | rtp_gap_probe_sent=3 | rtp_gap_probe_acks=0"
          + " | rtp_probe_pi_span_ms=260 | rtp_probe_c4_seen=3 | rtp_probe_c4_echoes=1 | rtp_probe_c4_span_ms=20")
  result = compare([
    report("10:00:01", 10, 570, extra=peak),
    report("10:00:02", 10, 570, extra=peak.replace("echoes=1", "echoes=3").replace("c4_span_ms=20", "c4_span_ms=280")
           .replace("probe_acks=0", "probe_acks=1")),
    report("10:00:03", 10, 570, extra=peak.partition(" | rtp_probe_c4_span")[0].replace("seen=3", "seen=2")),
    report("10:00:04", 10, 570, extra=peak.replace("seen=3", "seen=0")),
    report("10:00:05", 10, 570, extra=peak, parked=1),
  ], gap_details=True)
  assert "all seen by C4 at feedback 2/3, all echoes submitted 1/3" in result
  assert "No reply before RTP resumed on Pi among groups fully seen by C4 at feedback: 1/2" in result
  assert "C4 event loop within 50 ms: 1/2 measured groups" in result
  assert "probe_c4_span_ms=20" in result


def test_extra_delay_is_weighted_by_presentations_and_skips_unknown_windows():
  def delay(samples, total, maximum, slow, stalled):
    return (f" | camera_delay_samples={samples} | camera_extra_delay_sum_ms={total} | camera_extra_delay_max_ms={maximum}"
            + f" | camera_extra_delay_250ms={slow} | camera_extra_delay_500ms={stalled}")

  result = compare([report("12:00:00", 19, 100), report("12:00:01", 15, 180, extra=delay(15, 300, 100, 0, 0)),
                    report("12:00:02", 5, 650, extra=delay(5, 1800, 650, 4, 1)),
                    report("12:00:03", 5, 650, extra=delay(5, 1800, 650, 4, 6)),
                    report("12:00:04", 5, 650, extra=delay(5, 1900, 650, 4, 3), parked=1)])
  assert "mean 105.00 ms, max 650.00 ms, >= 250 ms 4/20, >= 500 ms 1/20 displayed frames" in result


def test_gap_details_match_the_completed_stall_even_after_rtp_metrics_rolled_over():
  extra = (" | camera_gap_rtp_count=2 | camera_gap_rtp_total_ms=1410 | camera_gap_rtp_max_ms=890"
           + " | camera_gap_rtp_to_decode_ms=40 | camera_gap_decode_to_display_ms=9 | rtp_shared_gaps=2")
  reports = [report("15:53:00", 0, 0, extra=" | rtp_gap_max_ms=890"),
             report("15:53:01", 10, 2070, extra=" | rtp_gap_max_ms=52" + extra),
             report("15:53:02", 12, 550, extra=extra),  # Inconsistent sum.
             report("15:53:03", 3, 600, extra=" | camera_gap_rtp_count=0 | camera_gap_rtp_total_ms=0"
                    + " | camera_gap_rtp_max_ms=0 | camera_gap_decode_to_display_ms=560"),
             report("15:53:04", 0, 1570, extra=extra, parked=1)]
  details = compare(reports, gap_details=True)
  assert "matching RTP history: 2/3, 1 containing multiple RTP gaps" in details
  assert "RTP silence within matched display stalls (one peak per report): 1.41 / 2.67 s (52.8%)" in details
  assert "15:53:01 | display_gap_ms=2070.00 | rtp_gaps=2 | rtp_total_ms=1410.00 | rtp_max_ms=890.00" in details
  assert "last_rtp_resume_to_decode_ms=40.00 | decode_to_display_ms=9.00" in details
  assert "last_rtp_resume_to_decode_ms=n/a | decode_to_display_ms=560.00" in details
  assert "15:53:02 | display_gap" not in details and "15:53:04 | display_gap" not in details
  assert "last_rtp_resume_to_decode_ms" not in compare(reports)


def test_gap_details_compare_only_matching_probe_windows_and_show_unknowns_separately():
  peak = (" | rtp_gap_max_ms=600 | rtp_gap_seq_step=1 | rtp_gap_kernel_ms=600 | rtp_gap_prev_wait_ms=3 | rtp_gap_socket_wait_ms=3"
          + " | rtp_gap_dispatch_ms=0 | rtp_gap_write_ms=35 | rtp_gap_probe_sent=3 | rtp_gap_probe_acks=0 | rtp_gap_probe_delay_ms=130"
          + " | rtp_probe_echo_submitted=1 | rtp_gap_tcp_updates=0 | rtp_c4_tx_span_ms=260 | rtp_c4_tx_packets=81 | rtp_pi_rx_packets=0"
          + " | rtp_c4_tx_errors=0 | rtp_c4_tx_dropped=0 | rtp_pi_rx_errors=0 | rtp_pi_rx_dropped=3")
  reports = [report("10:00:01", 12, 651, extra=peak + " | rtp_pi_rx_span_ms=260 | rtp_preprobe_path_ms=15 | rtp_gap_kernel_end_s=4321.321"
                    + " | rtp_probe_tcp_span_ms=261 | rtp_probe_tcp_retrans_delta=0 | c4_wifi_ps=disabled"
                    + " | pi_wifi_freq_mhz=2457 | pi_wifi_signal_dbm=-46 | pi_resource_age_ms=120"),
             report("10:00:02", 12, 651, extra=peak + " | rtp_pi_rx_span_ms=260 | rtp_preprobe_path_ms=280"),
             report("10:00:03", 12, 651, extra=peak + " | rtp_pi_rx_span_ms=420 | rtp_preprobe_path_ms=15"
                    + " | pi_wifi_freq_mhz=5200 | pi_wifi_signal_dbm=-84 | pi_resource_age_ms=5001"),
             report("10:00:04", 12, 651, extra=peak + " | rtp_preprobe_path_ms=15 | rtp_probe_tcp_span_ms=610 | rtp_probe_tcp_retrans_delta=5"),
             report("10:00:05", 12, 651, extra=peak, hidden=1)]
  summary = compare(reports)
  assert "C4 TX active / Pi RX quiet 1" in summary
  assert "C4 TX device error/drop counters increased: 0/1" in summary
  assert "Pi RX device error/drop counters increased: 1/1" in summary
  assert "TCP retransmissions between matching C4 probes: 0 segments in 0/1 windows" in summary
  assert "gap_kernel_ms=" not in summary
  details = compare(reports, gap_details=True)
  assert "10:00:01 | C4 handoff to Pi kernel | echo delayed or absent, TCP also quiet" in details
  assert "10:00:02 | C4 handoff to Pi kernel | previous RTP or return to C4 delayed" in details
  assert details.count("gap_kernel_ms=600") == 4 and "10:00:05" not in details
  assert "c4_tx_packets=81" in details and "pi_rx_packets=0" in details
  assert "gap_kernel_end_s=4321.321" in details and "probe_tcp_retrans_delta=0" in details
  assert "pi_wifi_freq_mhz=2457 | pi_wifi_signal_dbm=-46 | pi_resource_age_ms=120 | c4_wifi_ps=disabled" in details
  assert "pi_wifi_freq_mhz=5200" not in details and "pi_wifi_signal_dbm=-84" not in details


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


def test_truncated_rlog_keeps_readable_prefix_but_breaks_gear_and_frame_counters(tmp_path):
  zstandard = pytest.importorskip("zstandard")
  pytest.importorskip("capnp")
  from openpilot.cereal import log

  gear = log.Event.new_message(logMonoTime=1, valid=True, carState={"gearShifter": "drive"}).to_bytes()
  line = report("12:00:00", 20, 50)
  msg = log.Event.new_message(logMonoTime=2, logMessage=json.dumps({"msg": line})).to_bytes()
  for index, data in enumerate([gear + msg + msg[:12], msg]):
    folder = tmp_path / f"route--{index}"
    folder.mkdir()
    (folder / "rlog.zst").write_bytes(zstandard.ZstdCompressor().compress(data))
  feedback = DriveFeedback()
  with pytest.warns(UserWarning, match="Incomplete camera data"):
    assert list(camera_lines(tmp_path, drive_only=True, feedback=feedback)) == [line, None, None]
  assert "Partial drive: 1/2 rlogs" in feedback.summary()


def test_navigation_comparison_uses_only_connected_stable_sessions_across_segments(tmp_path):
  zstandard = pytest.importorskip("zstandard")
  pytest.importorskip("capnp")
  from openpilot.cereal import log

  def save(name, *records):
    folder = tmp_path / name
    folder.mkdir()
    (folder / "rlog.zst").write_bytes(zstandard.ZstdCompressor().compress(b"".join(record.to_bytes() for record in records)))

  def nav(t, source, *, valid=True):
    return log.Event.new_message(logMonoTime=t * 10**9, valid=valid, naviTbt={
      "sessionId": 8, "connected": source != -3, "active": source >= -1, "guidanceValid": source >= 0, "naviType": max(-1, source)})

  def camera(t):
    stamp = t * 10**9
    msg = report(f"10:00:{t:02}", 20, 500, extra=" | camera_intervals=18 | camera_interval_sum_ms=1000 | camera_stalls_500ms=1"
                 + " | camera_gaps_100ms=2 | camera_gaps_250ms=1 | rtp_gap_kernel_ms=378.5")
    return (log.Event.new_message(logMonoTime=stamp, logMessage=json.dumps({"msg": msg})),
            log.Event.new_message(logMonoTime=stamp, valid=True, carState={"gearShifter": "drive"}))

  save("trip--0", *(nav(i, -2) for i in range(4)))
  save("trip--1", *camera(5), nav(5, -2), nav(4, -2), *camera(6),
       *(nav(i, -1) for i in range(6, 12)), *camera(11),
       *(nav(i, 0) for i in range(12, 18)), *camera(17),
       *(nav(i, 1) for i in range(18, 24)), *camera(23),
       *(nav(i, 1, valid=i != 24) for i in range(24, 27)), *camera(26))
  save("trip--3", *(nav(i, 1) for i in range(27, 31)), *camera(30),
       *(nav(i, -3) for i in range(31, 37)), *camera(36), *(nav(i, 2) for i in range(37, 43)), *camera(42))
  lines = list(camera_lines(tmp_path, drive_only=True, with_navigation=True))
  result = compare(lines, drive_reference=True)
  assert sum("c4_navigation=" in (line or "") for line in lines) == 4
  for tag in ("inactive", "no-guidance", "TMAP", "NAVER"):
    assert f"{tag}: 1.00 s, 18.00 FPS, >=500 ms: 1 (60.00/min), median kernel gap at RTP peak: 378.50 ms (n=1)" in result
  assert "naviTbt stable" not in compare(camera_lines(tmp_path, drive_only=True), drive_reference=True)


def test_stable_navigation_rejects_stale_samples_and_changed_connections():
  samples = [(i * 10**9, 1, "TMAP") for i in range(6)]
  assert stable_navigation(samples, 5 * 10**9) == "TMAP"
  assert stable_navigation(samples, 7 * 10**9) is None
  assert stable_navigation(samples[:2] + samples[3:], 5 * 10**9) is None
  assert stable_navigation(samples + [(6 * 10**9, 2, "TMAP")], 6 * 10**9) is None


def test_drive_feedback_separates_boot_and_outages_without_extending_visible_stalls():
  def gears(first, last):
    return [(i * 100_000_000, True) for i in range(first, last + 1)]

  perf = report("10:00:00", 20, 50)
  recovery = "[10:00:06] [CLUSTER_H264_PI_PERF] codec=h264 | recovery_reason=video_stale"
  feedback = DriveFeedback()
  feedback.observe(gears(0, 30), [(1_050_000_000, perf)])
  feedback.observe(gears(30, 55), [(4_550_000_000, recovery)])
  feedback.observe(gears(55, 75), [(6_050_000_000, perf)])
  assert feedback.drive_ns == 7_500_000_000
  assert feedback.initial_ns == 1_050_000_000
  assert feedback.stale_ns == feedback.longest_ns == 2_000_000_000
  assert "Pi report age > 3 s: 2.00 s" in feedback.summary()


def test_drive_feedback_breaks_at_park_invalid_or_missing_gears_and_ignores_earlier_routes():
  feedback = DriveFeedback()
  perf = report("10:00:00", 0, 0, parked=1)
  feedback.observe([(0, False)], [(0, perf)])
  feedback.observe([(i * 100_000_000, i != 43) for i in (40, 41, 42, 43, 44, 45, 50, 51)], [])
  assert feedback.drive_ns == feedback.stale_ns == 400_000_000
  assert feedback.longest_ns == 200_000_000
  feedback.new_span()
  feedback.observe([(0, True), (100_000_000, True)], [])
  assert feedback.initial_ns == 100_000_000
  assert feedback.stale_ns == 400_000_000


def test_full_drive_reports_absent_feedback_even_if_no_camera_intervals_exist(tmp_path, monkeypatch, capsys):
  zstandard = pytest.importorskip("zstandard")
  pytest.importorskip("capnp")
  from openpilot.cereal import log

  data = b"".join(log.Event.new_message(logMonoTime=t, valid=True, carState={"gearShifter": "drive"}).to_bytes()
                  for t in range(0, 1_100_000_000, 100_000_000))
  (tmp_path / "rlog.zst").write_bytes(zstandard.ZstdCompressor().compress(data))
  monkeypatch.setattr(sys, "argv", ["compare_cluster_camera.py", str(tmp_path), "--drive-only"])
  with pytest.raises(SystemExit, match="1"):
    main()
  errors = capsys.readouterr().err
  assert "before first Pi report in each log span: 1.00 s" in errors
  assert "No eligible camera reports" in errors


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
  assert "Transport session starts: 3" in output
  assert "Transport session ends: 2 (scene_state 1, video_transport 1)" in output
  assert "1 observed, total 6 s, max 6 s" in output
  assert "Visible Pi report gaps across reconnects (whole-second timestamps): 1 observed, total 8 s, max 8 s" in output
  assert "2744.31 ms -> 74.00 ms" in output


@pytest.mark.parametrize("boundary", [None, report("15:00:02", 20, 52, parked=1), report("15:00:02", 20, "nan")])
def test_reconnect_report_gaps_need_visible_reports_on_both_sides(boundary):
  end = "[15:00:01] [CLUSTER_H264_ERROR] codec=h264 | phase=receiver_feedback"
  start = "[15:00:05] [CLUSTER_H264_CONNECTED] codec=h264"
  recovery = "[15:00:05] [CLUSTER_H264_PI_PERF] recovery_reason=waiting_for_rtp"
  before, after = report("15:00:00", 18, 91), report("15:00:06", 19, 56)
  assert "Visible Pi report gaps" not in compare([before, boundary, end, start, after])
  assert "Visible Pi report gaps" not in compare([before, end, start, boundary, after])
  assert "Visible Pi report gaps" not in compare([before, start, after])
  assert "total 6 s, max 6 s" in compare([before, end, start, recovery, after])


def test_packed_scene_traffic_and_local_write_gaps_are_separate_from_pi_camera_gaps():
  prefix = "[10:00:01] [CLUSTER_H264_PERF] codec=h264 | state_encoding=zlib-prev-d2b | "
  rows = [prefix + "state_kbps=112 | state_target_hz=20 | state_fps=20 | state_write_gap_max_ms=54",
          prefix + "state_target_hz=20 | state_fps=18 | state_write_gap_max_ms=220",
          prefix + "state_target_hz=5 | state_fps=5 | state_write_gap_max_ms=nan",
          prefix + "state_target_hz=20 | state_fps=-2 | state_write_gap_max_ms=-1", report("10:00:02", 20, 51)]
  result = compare(rows)
  assert "TCP scene zlib-prev-d2b: median estimated 700 bytes per update" in result
  assert "C4 HUD target 20 Hz, measured mean 19.00 Hz, min 18.00 Hz (2 reports)" in result
  assert "C4 HUD target 5 Hz, measured mean 5.00 Hz, min 5.00 Hz (1 reports)" in result
  assert "C4 HUD write gap per window, median peak 137.00 ms, max 220.00 ms (2 reports)" in result
  assert "C4 HUD waits for unsent TCP data" not in result


def test_only_valid_sender_backlog_windows_contribute_to_hud_wait_total():
  lines = [report("09:00:00", 20, 50)]
  header = "[09:00:02] [CLUSTER_H264_PERF] video_fps=20"
  assert "HUD waits" not in compare([*lines, header])
  for waits, duration in ((0, 0), (1, 10.5), (2, 75), (3, "nan"), (-1, 1), (1.5, 3), (0, 50), (1, -1)):
    lines.append(f"{header} | state_backlog_waits={waits} | state_backlog_wait_ms={duration}")
  lines.append(lines[2].replace("H264_PERF", "H264_SEND_PERF"))
  assert "C4 HUD waits for unsent TCP data: 3, 85.50 ms total (3 reports)" in compare(lines)


def test_repeated_session_resets_do_not_hide_missing_drive_time():
  feedback = DriveFeedback()
  counts = " | camera_intervals=20 | camera_interval_sum_ms=1000 | camera_gaps_100ms=0 | camera_gaps_250ms=0"
  first = report("09:00:01", 20, 52, extra=counts)
  def drive():
    yield first
    yield "[09:00:02] [CLUSTER_H264_DISCONNECTED] codec=h264 | phase=receiver_feedback"
    yield "[09:00:04] [CLUSTER_H264_CONNECTED] codec=h264"
    yield report("09:00:05", 20, 57, extra=counts + " | feedback_reduced=1")
    yield report("09:00:06", 20, 51, hidden=1, extra=counts)
    feedback.drive_ns = 6_000_000_000  # Collected lazily while reading the drive.

  result = compare(drive(), drive_reference=True, feedback=feedback)
  assert "Camera FPS over completed intervals: 20.00" in result
  assert "2.00 / 6.00 s (33.3%), 6.67 reported intervals per D second" in result
  assert "Pi reports sent with optional diagnostics omitted: 1" in result
  assert "2026-12-18 -> selected drive: reported interval coverage 71.2% -> 33.3%" in result
  assert "intervals per D second 13.08 -> 6.67, observed session starts per D hour 326.43 -> 600.00" in result
  for window, coverage in ((("09:00:00", "09:00:03"), feedback), (None, None), (None, DriveFeedback())):
    assert "per D second" not in compare([first], window, feedback=coverage)
  assert "per D second" not in compare([report("09:00:00", 19, 65)], feedback=feedback)
  assert "per D second" not in compare([first, report("09:00:02", 18, 84)], drive_reference=True, feedback=feedback)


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


def test_post_decode_drops_use_session_deltas_and_per_report_replacements_once():
  def sample(clock, queued, skipped, replaced):
    return report(clock, 17, 100, extra=f" | dropped_display={queued} | skipped_rgb={skipped} | pending_replaced_frames={replaced}"
                  + " | camera_yuv_frames=15 | camera_rgb_frames=2 | yuv_stale_skipped=2")

  lines = [sample("23:59:59", 90, 5, 9),
           "[00:00:00] [CLUSTER_H264_PI_PERF] recovery_reason=video_stale",
           sample("00:00:00", 92, 6, 2), sample("00:00:01", 95, 6, 0)]
  assert ("Pi post-decode drops: 8/42 observed outcomes (19.05%), queue 5, RGB skipped 1, pending replaced 2, displayed 34 "
          + "(2/3 visible reports with adjacent counters)") in compare(lines)


def test_post_decode_drops_exclude_missing_counters_restarts_and_gaps():
  def sample(second, queued, skipped=2, **kwargs):
    return report(f"10:30:{second:02}", 20, 50, extra=f" | dropped_display={queued} | skipped_rgb={skipped}"
                  + " | pending_replaced_frames=0 | camera_yuv_frames=20 | camera_rgb_frames=0", **kwargs)

  lines = [sample(0, 1), None, sample(1, 20), sample(2, 25, hidden=1), sample(3, 30),
           "[10:30:03] [CLUSTER_H264_CONNECTED] codec=h264", sample(4, 50), sample(5, 1), sample(6, 3, 1),
           sample(9, 9), sample(10, "nan"), sample(11, 50), report("10:30:12", 20, 50), sample(13, 55)]
  assert "Pi post-decode drops" not in compare(lines)
  assert "Pi post-decode drops: 1/21" in compare([*lines, sample(14, 56)])
  assert "Pi post-decode drops" not in compare([sample(1, 2), sample(2, 5)], ("10:30:02", "10:30:03"))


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
  assert "2026-12-17 D-only -> selected D-only: camera FPS 17.98 -> 15.00" in output
  assert "longest gap 2070.56 -> 550.00 ms, stalls >= 500 ms per minute 4.76 -> 30.00" in output
  assert "2026-12-19 D-only -> selected D-only: camera FPS 18.17 -> 15.00" in output
  assert "longest gap 2762.74 -> 550.00 ms, stalls >= 500 ms per minute 5.43 -> 30.00" in output
  assert "D-only" not in compare([sample])
  assert "Completed visible camera interval time: 2.00 s, stalls >= 500 ms per minute: 30.00" in compare([sample])
  assert "Completed visible camera interval time" not in compare([sample, report("11:02:02", 20, 60, extra=counts)])
  assert "D-only" not in compare([sample, report("11:02:02", 20, 60, extra=counts)], drive_reference=True)
  assert "D-only" not in compare([report("11:02:00", 16, 550, extra=counts + " | camera_stalls_500ms=2")], drive_reference=True)
  inconsistent = report("11:02:01", 16, 550, extra=counts + " | camera_stalls_500ms=2")
  assert "D-only" not in compare([inconsistent, report("11:02:02", 16, 300, extra=counts + " | camera_stalls_500ms=0")],
                                 drive_reference=True)


def test_short_interruptions_exclude_longer_stalls_and_require_matching_counts():
  counts = " | camera_intervals=20 | camera_interval_sum_ms=2400 | camera_gaps_100ms=7 | camera_gaps_250ms=3"
  sample = report("11:02:00", 10, 810, extra=counts + " | camera_stalls_500ms=1")
  assert "Camera intervals 100 to <250 ms: 4 (20.00%), 250 to <500 ms: 2 (10.00%)" in compare([sample])
  assert "100 to <250 ms" not in compare([sample, report("11:02:01", 12, 620, extra=counts)])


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

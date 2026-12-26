import errno
import ipaddress
import os
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import control_socket, cluster_receiver, hdmi_display
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.control_socket import ReceiveStats, ReceiveTimeout, recv_exact as pi_recv_exact
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_protocol import KIND, discovery_query, discovery_reply, pack_control
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.hdmi_display import HdmiDisplay

WIFI = ipaddress.IPv4Interface("192.168.77.118/24")


class FakeDisplay:
  def __init__(self):
    self.frames = []
    self.poll_count = 0

  def pump_events(self):
    self.poll_count += 1
    return True


def test_stalled_wifi_session_only_expires_on_a_confirmed_address_change(monkeypatch):
  local = str(WIFI.ip)
  current = [local]
  def lookup(_sock, name, command):
    assert name == b"wlan0" and command == 0x8915
    if current[0] is None:
      raise OSError("no IPv4 lease")
    return socket.inet_aton(current[0])

  monkeypatch.setattr(control_socket, "sys", SimpleNamespace(platform="linux"))
  monkeypatch.setattr(control_socket, "interface_ipv4", lookup)
  sock = SimpleNamespace(getsockname=lambda: (local, 39000))
  check = control_socket.watch_wifi_address(sock, "wlan0")
  assert check is not None
  for address in (local, None, "0.0.0.0", "169.254.0.12", local):
    current[0] = address
    assert not check()
  current[0] = "10.0.1.15"
  assert check()
  assert control_socket.watch_wifi_address(sock, "wlan0") is None
  assert control_socket.watch_wifi_address(sock, None) is None


def test_interface_network_uses_wifi_prefix(monkeypatch):
  monkeypatch.setattr(cluster_receiver, "_run_ip_json", lambda *_args: [{
    "ifname": "wlan0",
    "addr_info": [{"family": "inet", "scope": "global", "local": "192.168.43.27", "prefixlen": 24}],
  }])

  local_ip, network = cluster_receiver.get_interface_network("wlan0")
  assert local_ip == ipaddress.ip_address("192.168.43.27")
  assert network == ipaddress.ip_network("192.168.43.0/24")


def test_interface_without_ipv4_is_not_reported_as_missing(monkeypatch):
  read_addresses = Mock(return_value=[{"ifname": "wlan0", "addr_info": [{"family": "inet6", "scope": "link"}]}])
  monkeypatch.setattr(cluster_receiver, "_run_ip_json", read_addresses)
  with pytest.raises(RuntimeError, match="No IPv4 address assigned to wlan0"):
    cluster_receiver.get_interface_network("wlan0")
  read_addresses.assert_called_once_with("addr", "show", "dev", "wlan0")


@pytest.mark.parametrize("carrier,address,error,expected", [
  (b"0\n", None, None, "carrier_down"),
  (b"1\n", None, errno.EADDRNOTAVAIL, "ipv4_unavailable"),
  (b"1\n", bytes(4), None, "ipv4_unavailable"),
  (b"1\n", socket.inet_aton("192.168.77.118"), None, None),
  (None, socket.inet_aton("192.168.77.118"), None, None),
  (None, None, errno.ENODEV, None),
  (None, None, errno.EPERM, None),
])
def test_wifi_readiness_uses_carrier_and_ipv4_without_spawning_commands(monkeypatch, carrier, address, error, expected):
  monkeypatch.setattr(cluster_receiver, "sys", SimpleNamespace(platform="linux"))

  def read_bytes(path):
    assert path == Path("/sys/class/net/wlan0/carrier")
    if carrier is None:
      raise OSError("carrier unavailable")
    return carrier

  def ioctl(_sock, command, argument):
    assert command == 0x8915 and argument == b"wlan0".ljust(40, b"\x00")
    if error is not None:
      raise OSError(error, "IPv4 query failed")
    return argument[:20] + address + argument[24:]

  observed = Mock(side_effect=ioctl)
  monkeypatch.setattr(Path, "read_bytes", read_bytes)
  monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=observed))
  monkeypatch.setattr(cluster_receiver, "_run_ip_json", lambda *_args: pytest.fail("Readiness check spawned ip"))

  assert cluster_receiver.wifi_unavailable_reason("wlan0") == expected
  assert observed.call_count == (carrier != b"0\n")


def test_wifi_ready_wait_stops_on_ipv4_and_keeps_pumping_sdl(monkeypatch, caplog):
  display = FakeDisplay()
  clock = [0.0]
  statuses = iter(("carrier_down", "carrier_down", "ipv4_unavailable", None))
  visited = []

  def unavailable(interface):
    assert interface == "wlan0"
    visited.append(clock[0])
    return next(statuses)

  monkeypatch.setattr(cluster_receiver, "wifi_unavailable_reason", unavailable)
  monkeypatch.setattr(cluster_receiver, "time", SimpleNamespace(
    monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay),
  ))
  with caplog.at_level("INFO"):
    assert cluster_receiver.wait_for_wifi_ready(display, "wlan0")
  assert visited == pytest.approx([0.0, 0.25, 0.50, 0.75])
  assert display.poll_count >= 15
  assert caplog.text.count("[CLUSTER_RX_WIFI_WAIT]") == 1
  assert "elapsed_s=0.75" in caplog.text


def test_receiver_defaults_match_purchased_panel():
  args = cluster_receiver.parse_args([])
  assert (args.width, args.height) == HdmiDisplay().size == (1920, 480)
  assert args.rotation == 0
  assert args.touch_rotation is None
  assert not args.log_touch
  assert args.brightness == 80
  assert args.renderer == "auto"


def test_receiver_accepts_native_portrait_mode_and_touch_override():
  args = cluster_receiver.parse_args([
    "--width", "480", "--height", "1920", "--rotation", "90", "--touch-rotation", "0", "--log-touch",
  ])
  assert (args.width, args.height) == (480, 1920)
  assert args.rotation == 90
  assert args.touch_rotation == 0
  assert args.log_touch


@pytest.mark.parametrize("brightness", [10, 100])
def test_receiver_accepts_brightness_bounds(brightness):
  assert cluster_receiver.parse_args(["--brightness", str(brightness)]).brightness == brightness


@pytest.mark.parametrize("argv", [
  ["--port", "65536"], ["--port", "0"], ["--width", "0"], ["--height", "-1"],
  ["--scan-workers", "0"], ["--scan-timeout", "nan"], ["--reconnect-delay", "-1"],
  ["--frame-timeout", "inf"], ["--display-index", "-1"], ["--host", "invalid"],
  ["--rotation", "45"], ["--rotation", "-90"], ["--touch-rotation", "360"],
  ["--brightness", "9"], ["--brightness", "101"], ["--brightness", "nan"], ["--renderer", "invalid"],
])
def test_receiver_rejects_invalid_options(argv):
  with pytest.raises(SystemExit):
    cluster_receiver.parse_args(argv)


def test_fragmented_packet_keeps_received_bytes():
  c4_sock, pi_sock = socket.socketpair()
  chunks = iter([b"ab", b"cd", b"ef"])
  stats = ReceiveStats()
  try:
    data = pi_recv_exact(pi_sock, 6, deadline=time.monotonic() + 1.0,
                         poll_events=lambda: c4_sock.sendall(next(chunks)), stats=stats)
    assert data == b"abcdef"
    assert stats.read_calls == 3
    assert stats.select_timeouts == 0
  finally:
    c4_sock.close()
    pi_sock.close()


def _scheduled_receive_socket(monkeypatch, packets):
  """Socket readiness follows a monotonic schedule, including partial reads."""
  now = [0.0]
  queued = list(packets)

  class ScheduledSocket:
    def __init__(self):
      self.acks = []

    def recv_into(self, view):
      available_at, data = queued.pop(0)
      assert available_at <= now[0] + 1e-9
      count = min(len(data), len(view))
      view[:count] = data[:count]
      if data[count:]:
        queued.insert(0, (available_at, data[count:]))
      return count

    def sendall(self, packet):
      self.acks.append(packet)

  sock = ScheduledSocket()

  def readable(readers, _writers, _errors, timeout):
    available_at = queued[0][0] if queued else float("inf")
    if available_at <= now[0] + timeout:
      now[0] = max(now[0], available_at)
      return readers, [], []
    now[0] += timeout
    return [], [], []

  clock = SimpleNamespace(monotonic=lambda: now[0])
  for module in (control_socket, cluster_receiver):
    monkeypatch.setattr(module, "time", clock)
  monkeypatch.setattr(control_socket.select, "select", readable)
  return sock, now


@pytest.mark.parametrize("fragment_header", [False, True])
def test_h264_handshake_has_a_separate_bounded_budget_after_idle(monkeypatch, fragment_header):
  packet = pack_control(KIND.hello, {"codec": "h264", "transport": "webrtc"})
  header, payload = packet[:16], packet[16:]
  packets = ([(1.9, header[:3]), (2.2, header[3:]), (2.4, payload)] if fragment_header
             else [(1.9, header), (2.1, payload)])
  sock, _now = _scheduled_receive_socket(monkeypatch, packets)
  calls = []
  monkeypatch.setattr(cluster_receiver, "receive_h264_session", lambda *args: calls.append(args) or 1)
  display = FakeDisplay()
  assert cluster_receiver.receive_frames(sock, display, max_frames=1, frame_timeout=2.0) == 1
  assert calls[0][2] == {"codec": "h264", "transport": "webrtc"}
  assert display.poll_count > 0


def test_record_comma_address_for_navdy_after_valid_control_handshake(monkeypatch, tmp_path):
  peer_file = tmp_path / "c4-address"
  monkeypatch.setenv("CLUSTER_NAVDY_PEER_FILE", str(peer_file))
  monkeypatch.setattr(cluster_receiver, "receive_h264_session", lambda *_args: 1)
  hello = {"codec": "h264", "transport": "webrtc", "camera": "road", "width": 1920, "height": 480, "fps": 20}
  for address, payload in (("192.168.0.2", hello), ("192.168.0.3", {"codec": "unexpected"}), ("192.168.0.4", hello)):
    sock, _now = _scheduled_receive_socket(monkeypatch, [(0.1, pack_control(KIND.hello, payload))])
    sock.getpeername = lambda ip=address: (ip, 9200)
    assert cluster_receiver.receive_frames(sock, FakeDisplay(), max_frames=1) == 1
    expected = "192.168.0.2" if address == "192.168.0.3" else address
    assert peer_file.read_text(encoding="ascii").strip() == expected


@pytest.mark.parametrize("phase,packets,received,expected", [
  ("idle_header", [], 0, 16),
  ("partial_header", [(0.1, pack_control(KIND.hello, {})[:3])], 3, 16),
  ("partial_h264_hello", [(0.1, pack_control(KIND.hello, {})[:16]), (0.7, b"{"), (2.2, b"}")], 1, 2),
])
def test_h264_handshake_progress_never_extends_a_partial_message(monkeypatch, phase, packets, received, expected):
  sock, now = _scheduled_receive_socket(monkeypatch, packets)
  with pytest.raises(ReceiveTimeout) as error:
    cluster_receiver.receive_frames(sock, FakeDisplay(), frame_timeout=2.0)
  assert error.value.phase == phase
  assert (error.value.received, error.value.expected) == (received, expected)
  assert now[0] == pytest.approx(2.0 if phase == "idle_header" else 2.1)


def test_unknown_wire_protocol_never_starts_a_video_session(monkeypatch):
  header = b"NONE" + pack_control(KIND.hello, {})[4:16]
  sock, _now = _scheduled_receive_socket(monkeypatch, [(0.1, header)])
  monkeypatch.setattr(cluster_receiver, "receive_h264_session", lambda *_args: pytest.fail("unsupported protocol"))
  with pytest.raises(ValueError, match=r"Unsupported H\.264 cluster protocol"):
    cluster_receiver.receive_frames(sock, FakeDisplay(), frame_timeout=2.0)


def test_receive_diagnostics_distinguish_readiness_waits_from_partial_reads(monkeypatch):
  now = [0.0]
  waits = iter([(0.05, False), (0.003, True), (0.004, True)])
  chunks = iter([(b"ab", 0.002), (b"cdef", 0.001)])
  requested_sizes = []

  def select_readable(readers, _writers, _errors, _timeout):
    duration, ready = next(waits)
    now[0] += duration
    return (readers if ready else []), [], []

  class FragmentedSocket:
    def recv_into(self, view):
      requested_sizes.append(len(view))
      chunk, elapsed = next(chunks)
      now[0] += elapsed
      view[:len(chunk)] = chunk
      return len(chunk)

  monkeypatch.setattr(control_socket, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(control_socket.select, "select", select_readable)
  stats = ReceiveStats()
  assert pi_recv_exact(FragmentedSocket(), 6, deadline=1.0, stats=stats) == b"abcdef"
  assert requested_sizes == [6, 4]
  assert stats.read_calls == 2
  assert stats.wait_time == pytest.approx(0.057)
  assert stats.wait_max == pytest.approx(0.05)
  assert stats.read_max == pytest.approx(0.002)
  assert stats.select_timeouts == 1


def test_receive_without_diagnostics_does_not_add_timing_calls(monkeypatch):
  class CompleteSocket:
    def recv_into(self, view):
      view[:] = b"data"
      return len(view)

  monkeypatch.setattr(control_socket, "time", SimpleNamespace(monotonic=lambda: pytest.fail("unnecessary timing call")))
  assert pi_recv_exact(CompleteSocket(), 4) == b"data"


def test_late_readiness_cannot_restart_an_expired_idle_header_deadline(monkeypatch):
  now = [0.0]

  def late_readiness(readers, _writers, _errors, _timeout):
    # The syscall became ready, but the Python thread resumed after its limit.
    now[0] = 2.01
    return readers, [], []

  class ReadySocket:
    def recv_into(self, _view):
      pytest.fail("expired idle must not read a header and restart the frame budget")

  monkeypatch.setattr(control_socket, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(control_socket.select, "select", late_readiness)
  with pytest.raises(ReceiveTimeout) as raised:
    pi_recv_exact(ReadySocket(), 16, deadline=2.0, timeout_from_first_byte=2.0, phase="header", stats=ReceiveStats())
  assert raised.value.phase == "idle_header"
  assert raised.value.received == 0


def test_first_header_read_returning_late_cannot_renew_the_idle_deadline(monkeypatch):
  now = [0.0]

  def on_time_readiness(readers, _writers, _errors, _timeout):
    now[0] = 1.99
    return readers, [], []

  class LateReadSocket:
    def recv_into(self, view):
      now[0] = 2.01
      view[:] = pack_control(KIND.hello, {})[:16]
      return len(view)

  monkeypatch.setattr(control_socket, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(control_socket.select, "select", on_time_readiness)
  stats = ReceiveStats()
  with pytest.raises(ReceiveTimeout) as raised:
    pi_recv_exact(LateReadSocket(), 16, deadline=2.0, timeout_from_first_byte=2.0, phase="header", stats=stats)
  assert raised.value.phase == "idle_header"
  assert stats.first_byte_at is None


def test_runtime_versions_log_on_the_calling_thread_and_allow_missing_apis(caplog):
  caller = threading.get_ident()

  def sdl_version():
    assert threading.get_ident() == caller
    return (2, 28, 4)

  pygame_stub = SimpleNamespace(version=SimpleNamespace(ver="2.6.1"), get_sdl_version=sdl_version,
                                image=SimpleNamespace(get_sdl_image_version=lambda: (2, 8, 2)))
  with caplog.at_level("INFO", logger="cluster_receiver"):
    cluster_receiver.log_runtime_versions(pygame_stub)
    cluster_receiver.log_runtime_versions(None)
  assert "pygame=2.6.1 | SDL=2.28.4 | SDL_image=2.8.2" in caplog.text
  assert "pygame=unknown | SDL=unknown | SDL_image=unknown" in caplog.text


def test_native_runtime_bounds_opencv_workers_before_scene_rendering(monkeypatch, caplog):
  names = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
  for name in names:
    monkeypatch.setenv(name, "8")
  monkeypatch.delenv("CLUSTER_OPENCV_THREADS", raising=False)
  monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(8)), raising=False)
  cv2 = SimpleNamespace(setNumThreads=Mock(), getNumThreads=lambda: 3,
                        ocl=SimpleNamespace(setUseOpenCL=Mock(), useOpenCL=lambda: False))
  monkeypatch.setitem(sys.modules, "cv2", cv2)
  with caplog.at_level("INFO", logger="cluster_receiver"):
    cluster_receiver.configure_native_runtime()
  cv2.setNumThreads.assert_called_once_with(3)
  cv2.ocl.setUseOpenCL.assert_called_once_with(False)
  assert all(os.environ[name] == "1" for name in names)
  assert "[CLUSTER_RX_NATIVE] opencv_threads=3 | opencl=0 | available_cpu_cores=8" in caplog.text


@pytest.mark.parametrize("available,override,expected", [
  (16, None, 3), (8, None, 3), (7, None, 2), (4, None, 2), (3, None, 1),
  (2, None, 1), (1, None, 1), (8, "1", 1), (8, "4", 4),
  (8, "99", 4), (8, "0", 1), (8, "-2", 1), (8, "invalid", 3), (2, "4", 2),
])
def test_native_runtime_thread_overrides_preserve_decode_headroom_and_stay_bounded(monkeypatch, available, override, expected):
  monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(available)), raising=False)
  if override is None:
    monkeypatch.delenv("CLUSTER_OPENCV_THREADS", raising=False)
  else:
    monkeypatch.setenv("CLUSTER_OPENCV_THREADS", override)
  cv2 = SimpleNamespace(setNumThreads=Mock(), getNumThreads=lambda: expected,
                        ocl=SimpleNamespace(setUseOpenCL=Mock(), useOpenCL=lambda: False))
  monkeypatch.setitem(sys.modules, "cv2", cv2)
  cluster_receiver.configure_native_runtime()
  cv2.setNumThreads.assert_called_once_with(expected)


@pytest.mark.parametrize("cpu_count,expected", [(8, 3), (4, 2), (2, 1), (None, 1)])
def test_native_runtime_handles_platforms_without_affinity_api(monkeypatch, cpu_count, expected):
  monkeypatch.delattr(os, "sched_getaffinity", raising=False)
  monkeypatch.setattr(os, "cpu_count", lambda: cpu_count)
  monkeypatch.delenv("CLUSTER_OPENCV_THREADS", raising=False)
  cv2 = SimpleNamespace(setNumThreads=Mock(), getNumThreads=lambda: expected,
                        ocl=SimpleNamespace(setUseOpenCL=Mock(), useOpenCL=lambda: False))
  monkeypatch.setitem(sys.modules, "cv2", cv2)
  cluster_receiver.configure_native_runtime()
  cv2.setNumThreads.assert_called_once_with(expected)


def test_socket_buffer_diagnostics_report_effective_sizes_without_changing_them(caplog):
  sock = socket.socket()
  try:
    before = [sock.getsockopt(socket.SOL_SOCKET, option) for option in (socket.SO_RCVBUF, socket.SO_SNDBUF)]
    with caplog.at_level("INFO", logger="cluster_receiver"):
      cluster_receiver.log_socket_buffers(sock)
      cluster_receiver.log_socket_buffers(None)
    after = [sock.getsockopt(socket.SOL_SOCKET, option) for option in (socket.SO_RCVBUF, socket.SO_SNDBUF)]
    assert after == before
    assert f"recv_buffer={before[0]}B | send_buffer={before[1]}B" in caplog.text
    assert "recv_buffer=unknownB | send_buffer=unknownB" in caplog.text
  finally:
    sock.close()


def test_quit_interrupts_idle_receive(monkeypatch):
  c4_sock, pi_sock = socket.socketpair()
  display = FakeDisplay()
  monkeypatch.setattr(display, "pump_events", lambda: False)
  try:
    with pytest.raises(KeyboardInterrupt):
      cluster_receiver.receive_frames(pi_sock, display)
  finally:
    c4_sock.close()
    pi_sock.close()


def test_discovery_quit_closes_probe_sockets(monkeypatch):
  sockets = []
  monkeypatch.setattr(cluster_receiver, "get_interface_network", lambda _interface: (
    ipaddress.ip_address("192.168.1.1"), ipaddress.ip_network("192.168.1.0/29"),
  ))

  def probe(*_args, **_kwargs):
    sock = socket.socket()
    sockets.append(sock)
    return sock

  def quit_display():
    raise KeyboardInterrupt

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  with pytest.raises(KeyboardInterrupt):
    cluster_receiver.discover_c4("wlan0", 9200, 0.1, 2, quit_display)
  assert sockets
  assert all(sock.fileno() == -1 for sock in sockets)


@pytest.mark.parametrize("preferred_address, workers", [("192.168.1.6", 2), ("192.168.1.1", 2), ("192.168.2.6", 2), ("192.168.1.6", 1)])
def test_discovery_gives_only_a_same_subnet_cached_peer_a_longer_probe(monkeypatch, preferred_address, workers):
  cached_address = "192.168.1.6"
  attempts = []
  ordinary_probes_done = threading.Event()
  sock = SimpleNamespace(getpeername=lambda: (cached_address, 9200), close=lambda: pytest.fail("winner must stay open"))
  monkeypatch.setattr(cluster_receiver, "get_interface_network", lambda _interface: (
    ipaddress.ip_address("192.168.1.1"), ipaddress.ip_network("192.168.1.0/29"),
  ))

  def probe(address, _port, timeout, _stop, *, cancellable=False, **_kwargs):
    attempts.append((address, timeout, cancellable))
    if address == cached_address and timeout >= 0.3:
      assert ordinary_probes_done.wait(1.0)
      return sock
    if address == "192.168.1.5":
      ordinary_probes_done.set()
    return None

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  winner = cluster_receiver.discover_c4("wlan0", 9200, 0.12, workers, preferred_address=preferred_address)
  preferred = preferred_address == cached_address and workers > 1
  assert winner is (sock if preferred else None)
  expected = [(f"192.168.1.{i}", 0.12, False) for i in range(2, 7)]
  if preferred:
    expected[-1] = (cached_address, cluster_receiver.DISCOVERY.known_host_timeout_s, True)
  assert sorted(attempts) == expected


def test_discovery_cancels_the_preferred_probe_when_a_different_peer_wins(monkeypatch):
  preferred_started, closed = threading.Event(), []
  winner = SimpleNamespace(getpeername=lambda: ("192.168.1.2", 9200), close=lambda: pytest.fail("winner must stay open"))
  monkeypatch.setattr(cluster_receiver, "get_interface_network", lambda _interface: (
    ipaddress.ip_address("192.168.1.1"), ipaddress.ip_network("192.168.1.0/29"),
  ))

  def probe(address, _port, _timeout, stop, *, cancellable=False, **_kwargs):
    if cancellable:
      preferred_started.set()
      assert stop.wait(1.0)
      return SimpleNamespace(close=lambda: closed.append(address))
    assert preferred_started.wait(1.0)
    return winner if address == "192.168.1.2" else None

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  assert cluster_receiver.discover_c4("wlan0", 9200, 0.12, 2, preferred_address="192.168.1.6") is winner
  assert closed == ["192.168.1.6"]


def test_discovery_reports_bounded_failure_counts_without_addresses(monkeypatch, caplog):
  monkeypatch.setattr(cluster_receiver, "get_interface_network", lambda _interface: (
    ipaddress.ip_address("192.168.77.1"), ipaddress.ip_network("192.168.77.0/29"),
  ))
  outcomes = {
    "192.168.77.2": ConnectionRefusedError(errno.ECONNREFUSED, "hidden"),
    "192.168.77.3": TimeoutError("hidden"),
    "192.168.77.4": OSError(errno.EHOSTUNREACH, "hidden"),
    "192.168.77.5": OSError(errno.ENETUNREACH, "hidden"),
    "192.168.77.6": OSError(errno.EINVAL, "hidden"),
  }
  sockets = []

  def socket_factory(*_args):
    sock = Mock()
    def connect(endpoint):
      raise outcomes[endpoint[0]]
    sock.connect.side_effect = connect
    sockets.append(sock)
    return sock

  monkeypatch.setattr(cluster_receiver.socket, "socket", socket_factory)
  moments = iter((0.0, 0.25, 3.0, 3.25, 30.0, 30.25))
  monkeypatch.setattr(cluster_receiver, "time", SimpleNamespace(monotonic=lambda: next(moments)))
  failures = cluster_receiver.DiscoveryFailures()
  with caplog.at_level("INFO", logger="cluster_receiver"):
    for _ in range(3):
      assert cluster_receiver.discover_c4("wlan0", 9200, 0.12, 2, failures=failures) is None
  reports = [record.getMessage() for record in caplog.records if "CLUSTER_RX_DISCOVERY_FAILURE" in record.getMessage()]
  fields = "elapsed_ms=250 | probes=5 | refused=1 | timeout=1 | unreachable=2 | other=1"
  assert reports == [f"[CLUSTER_RX_DISCOVERY_FAILURE] {fields} | passes=1", f"[CLUSTER_RX_DISCOVERY_FAILURE] {fields} | passes=2"]
  assert "192.168.77" not in caplog.text and "hidden" not in caplog.text
  assert len(sockets) == 15
  for sock in sockets:
    sock.close.assert_called_once()


def test_cancellable_probe_connects_and_returns_a_bounded_socket():
  with socket.socket() as server:
    server.bind(("127.0.0.1", 0))
    server.listen()
    address, port = server.getsockname()
    stop = threading.Event()
    with cluster_receiver._probe(address, port, 1.0, stop, cancellable=True) as sock:
      assert sock.getpeername() == (address, port)
      assert sock.gettimeout() == cluster_receiver.NETWORK.frame_timeout_s


def test_udp_broadcast_uses_wifi_prefix_and_accepts_only_current_local_replies(monkeypatch):
  def ioctl(_sock, command, argument):
    assert argument == b"wlan0".ljust(40, b"\0")
    field = {0x8915: "192.168.77.118", 0x891B: "255.255.252.0"}[command]
    return argument[:20] + socket.inet_aton(field) + argument[24:]

  monkeypatch.setattr(cluster_receiver, "sys", SimpleNamespace(platform="linux"))
  monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=ioctl))
  monkeypatch.setattr(cluster_receiver, "_run_ip_json", lambda *_: pytest.fail("Broadcast lookup spawned ip"))
  wifi = cluster_receiver._wifi_interface("wlan0")
  assert wifi == ipaddress.IPv4Interface("192.168.77.118/22")
  query = discovery_query()
  reply = discovery_reply(query)
  monkeypatch.setattr(cluster_receiver, "discovery_query", lambda: query)
  sock = Mock()
  sock.__enter__ = Mock(return_value=sock)
  sock.__exit__ = Mock()
  monkeypatch.setattr(cluster_receiver.socket, "socket", Mock(return_value=sock))
  target = ("192.168.76.40", 9200)
  sock.recvfrom.side_effect = [
    (query, target), (reply[:-1], target), (reply + b"x", target), (discovery_reply(discovery_query()), target),
    (reply, (target[0], 9201)), (reply, ("192.168.80.40", 9200)), (reply, ("192.168.77.118", 9200)),
    (reply, ("192.168.76.0", 9200)), (reply, ("192.168.79.255", 9200)), (reply, target),
  ]
  assert cluster_receiver._broadcast_peer(wifi, 9200, threading.Event()) == target[0]
  sock.bind.assert_called_once_with(("192.168.77.118", 0))
  sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
  sock.sendto.assert_called_once_with(query, ("192.168.79.255", 9200))
  assert sock.recvfrom.call_count == 10
  sock.__exit__.assert_called_once()


def test_udp_retries_are_bounded_and_stop_cancels_more_requests(monkeypatch):
  now, sent = [0.], []
  stop = threading.Event()
  monkeypatch.setattr(cluster_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))
  sock = Mock()
  sock.__enter__ = Mock(return_value=sock)
  sock.__exit__ = Mock()
  sock.sendto.side_effect = lambda *args: sent.append(now[0])

  monkeypatch.setattr(stop, "wait", lambda delay: now.__setitem__(0, now[0] + delay))
  sock.recvfrom.side_effect = BlockingIOError
  monkeypatch.setattr(cluster_receiver.socket, "socket", Mock(return_value=sock))
  assert cluster_receiver._broadcast_peer(WIFI, 9200, stop) is None
  assert sent == pytest.approx([0., 0.15]) and now[0] == pytest.approx(0.3)
  monkeypatch.setattr(stop, "wait", lambda _delay: stop.set())
  assert cluster_receiver._broadcast_peer(WIFI, 9200, stop) is None
  assert len(sent) == 3 and sock.__exit__.call_count == 2


@pytest.mark.parametrize("via_udp", [True, False])
def test_cached_and_udp_connections_race_and_close_the_loser(monkeypatch, via_udp):
  cached, changed = "192.168.77.40", "192.168.77.41"
  started, connecting = threading.Event(), threading.Event()
  sockets = {peer: Mock(getpeername=Mock(return_value=(peer, 9200))) for peer in (cached, changed)}
  fastest = changed if via_udp else cached

  def broadcast(wifi, port, stop):
    assert (wifi, port) == (WIFI, 9200)
    assert started.wait(1)
    return changed

  def probe(address, port, timeout, stop):
    if address == cached:
      started.set()
      assert connecting.wait(1)
    else:
      connecting.set()
    if address != fastest:
      assert stop.wait(1)
    return sockets[address]

  monkeypatch.setattr(cluster_receiver, "_broadcast_peer", broadcast)
  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  assert cluster_receiver.connect_known_c4(cached, 9200, wifi=WIFI) is sockets[fastest]
  sockets[fastest].close.assert_not_called()
  sockets[cached if via_udp else changed].close.assert_called_once()


def test_cached_peer_also_answering_udp_opens_only_one_tcp_connection(monkeypatch):
  cached = "192.168.77.40"
  reply = threading.Event()

  def broadcast(*_args):
    reply.set()
    return cached

  def probe(*_args):
    assert reply.wait(1)
    return sock

  sock, connect = Mock(), Mock(side_effect=probe)
  monkeypatch.setattr(cluster_receiver, "_broadcast_peer", broadcast)
  monkeypatch.setattr(cluster_receiver, "_probe", connect)
  assert cluster_receiver.connect_known_c4(cached, 9200, wifi=WIFI) is sock
  connect.assert_called_once()


def test_known_c4_allows_handshake_longer_than_subnet_scan_timeout(monkeypatch):
  sock = SimpleNamespace(close=lambda: pytest.fail("successful socket must stay open"))
  attempts, polls = [], []

  def probe(address, port, timeout, stop):
    attempts.append((address, port, timeout))
    assert not stop.is_set()
    return sock if timeout >= 0.3 else None

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  assert cluster_receiver.connect_known_c4("192.168.77.40", 9200, lambda: polls.append(True)) is sock
  assert attempts == [("192.168.77.40", 9200, cluster_receiver.DISCOVERY.known_host_timeout_s)]
  assert cluster_receiver.DISCOVERY.scan_timeout_s < 0.3 and polls


def test_known_c4_retries_transient_refusal_and_pumps_events_between_attempts(monkeypatch):
  now, polls, attempts = [0.0], [], []
  sock = SimpleNamespace(close=lambda: pytest.fail("successful socket must stay open"))
  monkeypatch.setattr(cluster_receiver, "time", SimpleNamespace(
    monotonic=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay),
  ))

  def probe(address, port, timeout, _stop):
    attempts.append((address, port, timeout))
    return None if len(attempts) == 1 else sock

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  assert cluster_receiver.connect_known_c4("192.168.77.40", 9200, lambda: polls.append(now[0])) is sock
  assert len(attempts) == 2 and all(attempt[2] == 1.0 for attempt in attempts)
  assert now[0] == pytest.approx(cluster_receiver.DISCOVERY.known_host_retry_s)
  assert len(polls) >= 3


def test_known_c4_failed_handshakes_share_a_bounded_total_budget(monkeypatch):
  now, timeouts = [0.0], []
  monkeypatch.setattr(cluster_receiver, "time", SimpleNamespace(
    monotonic=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay),
  ))

  def probe(_address, _port, timeout, _stop):
    timeouts.append(timeout)
    now[0] += timeout
    return None

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  assert cluster_receiver.connect_known_c4("192.168.77.40", 9200) is None
  assert timeouts == pytest.approx([1.0, 0.85])
  assert now[0] == pytest.approx(cluster_receiver.DISCOVERY.known_host_budget_s)


def test_known_c4_closes_a_connection_returned_after_total_budget(monkeypatch):
  now, closed = [0.0], []
  monkeypatch.setattr(cluster_receiver, "time", SimpleNamespace(monotonic=lambda: now[0]))

  def probe(*_args):
    now[0] = cluster_receiver.DISCOVERY.known_host_budget_s + 0.01
    return SimpleNamespace(close=lambda: closed.append(True))

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  assert cluster_receiver.connect_known_c4("192.168.77.40", 9200) is None
  assert closed == [True]


def test_known_c4_quit_cancels_probe_and_closes_a_racing_socket(monkeypatch):
  started, closed = threading.Event(), []

  def probe(_address, _port, _timeout, stop):
    started.set()
    assert stop.wait(timeout=1.0)
    return SimpleNamespace(close=lambda: closed.append(True))

  def poll_events():
    if started.is_set():
      raise KeyboardInterrupt

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  with pytest.raises(KeyboardInterrupt):
    cluster_receiver.connect_known_c4("192.168.77.40", 9200, poll_events)
  assert started.is_set() and closed == [True]


@pytest.mark.parametrize("setup_error", [False, True])
def test_main_shows_waiting_at_startup_and_disconnect_before_retry(monkeypatch, caplog, setup_error):
  events = []
  display_options = {}
  display = FakeDisplay()

  def create_display(**kwargs):
    display_options.update(kwargs)
    return display

  monkeypatch.setattr(hdmi_display, "HdmiDisplay", create_display)
  monkeypatch.setattr(display, "open", lambda: True, raising=False)
  monkeypatch.setattr(display, "show_waiting", lambda: events.append("waiting") or True, raising=False)
  monkeypatch.setattr(display, "close", lambda: events.append("close"), raising=False)
  args = cluster_receiver.parse_args([
    "--host", "127.0.0.1", "--width", "480", "--height", "1920", "--rotation", "90",
    "--touch-rotation", "0", "--log-touch", "--interface", "wlan1",
    "--brightness", "65", "--renderer", "surface",
  ])
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_args: None)
  monkeypatch.setattr(cluster_receiver, "discover_c4", lambda *_args: pytest.fail("should bypass scanning"))

  class Connection:
    def settimeout(self, _timeout):
      pass

    def close(self):
      events.append("disconnect")

  def probe(address, *_args):
    assert address == "127.0.0.1"
    events.append("probe")
    return Connection()

  def fail_receive(*_args, **_kwargs):
    if setup_error:
      from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.h264_receiver import H264ConfigurationError
      raise H264ConfigurationError("H.264 assets unavailable")
    raise ConnectionError("lost Wi-Fi")

  delays = []
  def retry(*_args):
    delays.append(_args[1])
    events.append("retry")
    raise KeyboardInterrupt

  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  monkeypatch.setattr(cluster_receiver, "receive_frames", fail_receive)
  monkeypatch.setattr(cluster_receiver, "wait_for_reconnect", retry)
  with caplog.at_level("INFO"):
    cluster_receiver.main()
  assert events == ["waiting", "probe", "disconnect", "waiting", "retry", "close"]
  assert delays == [5.0 if setup_error else args.reconnect_delay]
  assert "Cluster receiver ready" in caplog.text
  assert display_options["width"] == 480
  assert display_options["height"] == 1920
  assert display_options["rotation"] == 90
  assert display_options["touch_rotation"] == 0
  assert display_options["log_touch"]
  assert display_options["network_interface"] == "wlan1"
  assert display_options["c4_host"] == "127.0.0.1"
  assert display_options["brightness"] == 65
  assert display_options["renderer_mode"] == "surface"


@pytest.mark.parametrize("reply,reachable", [("192.168.77.41", True), ("192.168.77.41", False), (None, False)])
def test_main_only_skips_tcp_scan_when_udp_peer_connects(monkeypatch, caplog, reply, reachable):
  args = cluster_receiver.parse_args(["--interface", "wlan1", "--port", "9300"])
  display = Mock(_pygame=None)
  monkeypatch.setattr(hdmi_display, "HdmiDisplay", Mock(return_value=display))
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_: None)
  monkeypatch.setattr(cluster_receiver, "wifi_unavailable_reason", lambda _: None)
  snapshot = Mock(return_value=WIFI)
  monkeypatch.setattr(cluster_receiver, "_wifi_interface", snapshot)
  peer = reply if reachable else "192.168.77.42"
  sock = Mock(getpeername=Mock(return_value=(peer, args.port)))
  broadcast = Mock(return_value=reply)
  probe = Mock(return_value=sock if reachable else None)
  scan = Mock(return_value=sock)
  monkeypatch.setattr(cluster_receiver, "_broadcast_peer", broadcast)
  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  monkeypatch.setattr(cluster_receiver, "discover_c4", scan)

  def receive(connected, *_args, **_kwargs):
    assert connected is sock
    display.set_c4_peer.assert_called_once_with(peer)
    broadcast.assert_called_once()
    snapshot.assert_called_once_with("wlan1")
    wifi, port, stop = broadcast.call_args.args
    assert (wifi, port) == (WIFI, 9300) and stop.is_set()
    raise KeyboardInterrupt

  monkeypatch.setattr(cluster_receiver, "receive_frames", receive)
  with caplog.at_level("INFO"):
    cluster_receiver.main()
  assert probe.call_count == int(reply is not None)
  if reply:
    assert probe.call_args.args[:2] == (reply, 9300)
  assert scan.call_count == int(not reachable)
  assert ("method=udp" in caplog.text) == reachable
  sock.close.assert_called_once()


@pytest.mark.parametrize("new_ip,new_peer,udp_reply", [
  ("172.20.10.2/28", "172.20.10.9", True),
  ("172.20.10.2/30", "172.20.10.1", False),
  ("192.168.77.40/24", "192.168.77.41", True),  # The Pi received the old C4 address.
])
def test_hotspot_change_drops_stale_peer_and_remembers_replacement(monkeypatch, caplog, new_ip, new_peer, udp_reply):
  args = cluster_receiver.parse_args([])
  monkeypatch.setattr(hdmi_display, "HdmiDisplay", Mock(return_value=Mock(_pygame=None)))
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_: None)
  monkeypatch.setattr(cluster_receiver, "wifi_unavailable_reason", lambda _: None)
  monkeypatch.setattr(cluster_receiver, "wait_for_reconnect", lambda *_: None)
  previous = "192.168.77.40"
  current = ipaddress.IPv4Interface(new_ip)
  networks = Mock(side_effect=[WIFI, current, current])
  monkeypatch.setattr(cluster_receiver, "_wifi_interface", networks)
  scan_network = Mock(return_value=(current.ip, current.network))
  monkeypatch.setattr(cluster_receiver, "get_interface_network", scan_network)
  attempts, sessions, broadcasts = [], [], []

  def broadcast(wifi, _port, stop):
    broadcasts.append(wifi)
    if not sessions:
      return previous
    if len(sessions) == 1:
      return new_peer if udp_reply else None
    assert stop.wait(1)  # The next reconnect should use the new cached address.
    return None

  def probe(address, port, *_args, **_kwargs):
    attempts.append(address)
    return Mock(getpeername=Mock(return_value=(address, port)))

  def receive(sock, *_args, **_kwargs):
    sessions.append(sock.getpeername()[0])
    if len(sessions) == 3:
      raise KeyboardInterrupt
    raise ConnectionError("hotspot reconnect")

  monkeypatch.setattr(cluster_receiver, "_broadcast_peer", broadcast)
  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  monkeypatch.setattr(cluster_receiver, "receive_frames", receive)
  with caplog.at_level("INFO"):
    cluster_receiver.main()
  assert broadcasts == [WIFI, current, current]
  assert attempts == sessions == [previous, new_peer, new_peer]
  assert scan_network.call_count == int(not udp_reply)
  assert "[CLUSTER_RX_SUBNET]" in caplog.text and "[CLUSTER_RX_RECONNECT]" in caplog.text
  assert ("method=tcp_scan" in caplog.text) == (not udp_reply)


@pytest.mark.parametrize("wifi_available", [False, True])
def test_main_keeps_waiting_when_wifi_or_c4_is_unavailable(monkeypatch, wifi_available):
  events = []
  display = FakeDisplay()
  monkeypatch.setattr(hdmi_display, "HdmiDisplay", lambda **kwargs: display)
  monkeypatch.setattr(display, "open", lambda: True, raising=False)
  monkeypatch.setattr(display, "show_waiting", lambda: events.append("waiting") or True, raising=False)
  monkeypatch.setattr(display, "close", lambda: events.append("close"), raising=False)
  args = cluster_receiver.parse_args([])
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_args: None)

  broadcast = Mock(side_effect=OSError("UDP unavailable"))
  monkeypatch.setattr(cluster_receiver, "_wifi_interface", lambda _: WIFI)
  monkeypatch.setattr(cluster_receiver, "_broadcast_peer", broadcast)

  def discover(*_args, preferred_address, failures):
    assert preferred_address is None
    broadcast.assert_called_once()
    events.append("discover")
    if not wifi_available:
      raise RuntimeError("No IPv4 address assigned to wlan0")
    return None

  def retry(*_args):
    events.append("retry")
    raise KeyboardInterrupt

  monkeypatch.setattr(cluster_receiver, "discover_c4", discover)
  monkeypatch.setattr(cluster_receiver, "wait_for_reconnect", retry)
  cluster_receiver.main()
  assert events == ["waiting", "discover", "waiting", "retry", "close"]


def test_main_explicit_host_does_not_scan_after_known_peer_retries_fail(monkeypatch):
  events = []
  display = FakeDisplay()
  args = cluster_receiver.parse_args(["--host", "192.168.77.40"])
  monkeypatch.setattr(hdmi_display, "HdmiDisplay", lambda **kwargs: display)
  monkeypatch.setattr(display, "open", lambda: True, raising=False)
  monkeypatch.setattr(display, "show_waiting", lambda: True, raising=False)
  monkeypatch.setattr(display, "close", lambda: events.append("close"), raising=False)
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_args: None)
  monkeypatch.setattr(cluster_receiver, "discover_c4", lambda *_args: pytest.fail("explicit host must never scan"))
  monkeypatch.setattr(cluster_receiver, "_broadcast_peer", lambda *_args: pytest.fail("explicit host must never broadcast"))
  monkeypatch.setattr(cluster_receiver, "wait_for_wifi_ready", lambda *_args: pytest.fail("explicit host uses its own route"))
  monkeypatch.setattr(cluster_receiver, "connect_known_c4", lambda address, port, _poll: events.append((address, port)))

  def retry(*_args):
    raise KeyboardInterrupt

  monkeypatch.setattr(cluster_receiver, "wait_for_reconnect", retry)
  cluster_receiver.main()
  assert events == [("192.168.77.40", 9200), "close"]


@pytest.mark.parametrize("cached_available,connection_duration,outage", [
  (False, 0.1, None), (True, 0.1, None), (False, 3.0, None), (True, 3.0, None),
  (True, 3.0, "before_probe"), (True, 3.0, "during_probe"),
])
def test_main_retries_last_c4_before_scanning_and_backs_off_only_short_sessions(monkeypatch, cached_available, connection_duration, outage):
  events = []
  display_peers = []
  now = [0.0]
  display = FakeDisplay()
  monkeypatch.setattr(hdmi_display, "HdmiDisplay", lambda **kwargs: display)
  monkeypatch.setattr(display, "open", lambda: True, raising=False)
  monkeypatch.setattr(display, "show_waiting", lambda: True, raising=False)
  monkeypatch.setattr(display, "close", lambda: events.append("close"), raising=False)
  monkeypatch.setattr(display, "set_c4_peer", display_peers.append, raising=False)
  args = cluster_receiver.parse_args([])
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_args: None)
  monkeypatch.setattr(cluster_receiver, "time", SimpleNamespace(
    monotonic=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay),
  ))
  monkeypatch.setattr(cluster_receiver, "wait_for_reconnect", lambda _display, delay: events.append(("retry", delay)))
  readiness = [None, None] if outage == "during_probe" else [None]
  if outage:
    readiness.extend(["carrier_down", "ipv4_unavailable", None])
  states = iter(readiness)
  monkeypatch.setattr(cluster_receiver, "wifi_unavailable_reason", lambda _interface: next(states, None))

  class Connection:
    def __init__(self, address):
      self.address = address

    def getpeername(self):
      return self.address, args.port

    def settimeout(self, timeout):
      assert timeout == args.frame_timeout

    def close(self):
      events.append(("disconnect", self.address))

  discoveries = iter(["192.168.77.40", "192.168.77.41"])
  monkeypatch.setattr(cluster_receiver, "_wifi_interface", lambda _: WIFI)
  monkeypatch.setattr(cluster_receiver, "_broadcast_peer", lambda *_: None)

  def discover(*_args, preferred_address, failures):
    address = next(discoveries)
    events.append(("discover", address, preferred_address))
    return Connection(address)

  def probe(address, *_args):
    events.append(("probe", address))
    assert address == "192.168.77.40"
    if outage == "during_probe" and events.count(("probe", address)) <= cluster_receiver.DISCOVERY.known_host_attempts:
      return None
    return Connection(address) if cached_available else None

  def receive(sock, *_args, **_kwargs):
    events.append(("receive", sock.address))
    if len([event for event in events if event[0] == "receive"]) == 1:
      now[0] += connection_duration
      raise TimeoutError("stalled H.264 video")
    raise KeyboardInterrupt

  monkeypatch.setattr(cluster_receiver, "discover_c4", discover)
  monkeypatch.setattr(cluster_receiver, "_probe", probe)
  monkeypatch.setattr(cluster_receiver, "receive_frames", receive)
  cluster_receiver.main()
  recovered_address = "192.168.77.40" if cached_available else "192.168.77.41"
  assert [peer for peer in display_peers if peer is not None] == ["192.168.77.40", recovered_address]
  assert display_peers[-1] is None
  expected = [("discover", "192.168.77.40", None), ("receive", "192.168.77.40"), ("disconnect", "192.168.77.40")]
  if connection_duration < args.reconnect_delay:
    expected.append(("retry", args.reconnect_delay))
  if outage == "during_probe":
    expected += [("probe", "192.168.77.40")] * cluster_receiver.DISCOVERY.known_host_attempts
  if outage:
    expected += [("retry", cluster_receiver.DISCOVERY.wifi_poll_s)] * 2
  expected.append(("probe", "192.168.77.40"))
  if not cached_available:
    expected.append(("probe", "192.168.77.40"))
    expected.append(("discover", recovered_address, "192.168.77.40"))
  assert events == expected + [("receive", recovered_address), ("disconnect", recovered_address), "close"]


def test_main_does_not_report_ready_when_waiting_screen_fails(monkeypatch, caplog):
  events = []
  display = FakeDisplay()
  monkeypatch.setattr(hdmi_display, "HdmiDisplay", lambda **kwargs: display)
  monkeypatch.setattr(display, "open", lambda: True, raising=False)
  monkeypatch.setattr(display, "show_waiting", lambda: False, raising=False)
  monkeypatch.setattr(display, "close", lambda: events.append("close"), raising=False)
  args = cluster_receiver.parse_args([])
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_args: None)
  with pytest.raises(RuntimeError, match="connection waiting screen"):
    cluster_receiver.main()
  assert events == ["close"]
  assert "Cluster receiver ready" not in caplog.text


def test_main_falls_back_to_active_mode_before_discovery_when_previous_panel_mode_is_rejected(monkeypatch, caplog):
  events = []
  display = SimpleNamespace(open=lambda: events.append("requested") or False,
                            open_current_mode=lambda: events.append("active") or True,
                            show_waiting=lambda: events.append("waiting") or True,
                            pump_events=lambda: False, close=lambda: events.append("close"))
  args = cluster_receiver.parse_args([])
  monkeypatch.setattr(hdmi_display, "HdmiDisplay", lambda **_kwargs: display)
  monkeypatch.setattr(cluster_receiver, "parse_args", lambda: args)
  monkeypatch.setattr(cluster_receiver.signal, "signal", lambda *_args: None)
  with caplog.at_level("INFO", logger="cluster_receiver"):
    cluster_receiver.main()
  assert events == ["requested", "active", "waiting", "waiting", "close"]
  assert "Cluster receiver ready" in caplog.text

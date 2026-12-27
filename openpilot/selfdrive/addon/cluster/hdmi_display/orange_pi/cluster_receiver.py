#!/usr/bin/env python3
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass
import errno
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
from queue import SimpleQueue
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.control_socket import POLL, ReceiveStats, interface_ipv4, recv_exact
elif __package__:
  from .control_socket import POLL, ReceiveStats, interface_ipv4, recv_exact
else:
  from control_socket import POLL, ReceiveStats, interface_ipv4, recv_exact

try:
  from .h264_protocol import CONTROL, KIND, decode_payload, discovery_query, discovery_reply, unpack_control_header
  from .h264_receiver import receive_h264_session, validate_hello
  from .hdmi_profiles import BRIGHTNESS, PROFILE, STARTUP
  from .receiver_build import source_fingerprint
except ImportError:
  from h264_protocol import CONTROL, KIND, decode_payload, discovery_query, discovery_reply, unpack_control_header
  from h264_receiver import receive_h264_session, validate_hello
  from hdmi_profiles import BRIGHTNESS, PROFILE, STARTUP
  from receiver_build import source_fingerprint


LOG = logging.getLogger("cluster_receiver")


@dataclass(frozen=True, slots=True)
class NetworkConfig:
  port: int = 9200
  interface: str = "wlan0"
  reconnect_delay_s: float = 2.0
  frame_timeout_s: float = 2.0


NETWORK = NetworkConfig()


@dataclass(frozen=True, slots=True)
class DiscoveryConfig:
  broadcast_attempts: int = 2
  broadcast_interval_s: float = 0.15
  cancel_poll_s: float = 0.01
  scan_timeout_s: float = 0.12
  scan_workers: int = 32
  failure_log_interval_s: float = 30.0
  known_host_timeout_s: float = 1.0
  known_host_attempts: int = 2
  known_host_retry_s: float = 0.15
  known_host_budget_s: float = 2.0
  wifi_poll_s: float = 0.25
  max_hosts: int = 512


DISCOVERY = DiscoveryConfig()


def log_runtime_versions(pygame_module):
  # Called once by the SDL owner, never by the socket worker.
  pygame_version = getattr(getattr(pygame_module, "version", None), "ver", "unknown")

  def get_version(module, function):
    try:
      return ".".join(str(part) for part in getattr(module, function)())
    except (AttributeError, TypeError, RuntimeError):
      return "unknown"

  LOG.info("[CLUSTER_RX_RUNTIME] pygame=%s | SDL=%s | SDL_image=%s", pygame_version,
           get_version(pygame_module, "get_sdl_version"), get_version(getattr(pygame_module, "image", None), "get_sdl_image_version"))


def configure_native_runtime():
  # Bound the OpenCV pool shared by camera and path preparation. Decode, RGB
  # conversion, SDL and the Bluetooth bridge also run on the Pi.
  # Existing installations keep their custom systemd unit during pi_update;
  # apply the limits here too, before importing NumPy/OpenCV for the first time.
  for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[name] = "1"
  try:
    available_cpus = len(os.sched_getaffinity(0))
  except (AttributeError, OSError):
    available_cpus = os.cpu_count() or 1
  available_cpus = max(1, available_cpus)
  if available_cpus >= 8:
    default_threads = 3
  else:
    default_threads = 2 if available_cpus >= 4 else 1
  try:
    requested_threads = int(os.environ.get("CLUSTER_OPENCV_THREADS", default_threads))
  except ValueError:
    LOG.warning("[CLUSTER_RX_NATIVE] invalid CLUSTER_OPENCV_THREADS; using %d", default_threads)
    requested_threads = default_threads
  opencv_threads = max(1, min(requested_threads, 4, available_cpus))
  import cv2
  cv2.setNumThreads(opencv_threads)
  cv2.ocl.setUseOpenCL(False)
  LOG.info("[CLUSTER_RX_NATIVE] opencv_threads=%d | opencl=%d | available_cpu_cores=%d",
           cv2.getNumThreads(), int(cv2.ocl.useOpenCL()), available_cpus)


def log_socket_buffers(sock):
  def buffer_size(option):
    try:
      return sock.getsockopt(socket.SOL_SOCKET, option)
    except (AttributeError, OSError):
      return "unknown"

  # Report the effective kernel values; socket buffer sizes remain unchanged.
  LOG.info("[CLUSTER_RX_SOCKET] recv_buffer=%sB | send_buffer=%sB",
           buffer_size(socket.SO_RCVBUF), buffer_size(socket.SO_SNDBUF))


def _run_ip_json(*args):
  result = subprocess.run(
    ["ip", "-j", *args], check=True, capture_output=True, text=True, timeout=2.0,
  )
  return json.loads(result.stdout)


def get_interface_network(interface: str) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Network]:
  # Include the link entry while DHCP is still pending. Filtering the command
  # to IPv4 can omit the interface entirely during that window.
  entries = _run_ip_json("addr", "show", "dev", interface)
  if not entries:
    raise RuntimeError(f"Wi-Fi interface not found: {interface}")

  addresses = [entry for entry in entries[0].get("addr_info", [])
               if entry.get("family") == "inet" and entry.get("scope") == "global"]
  if not addresses:
    raise RuntimeError(f"No IPv4 address assigned to {interface}")

  address = addresses[0]
  local_ip = ipaddress.ip_address(address["local"])
  network = ipaddress.ip_network(f"{local_ip}/{address['prefixlen']}", strict=False)
  return local_ip, network


def _wifi_interface(interface: str) -> ipaddress.IPv4Interface:
  # Use one fresh DHCP snapshot for both the cached IP check and the broadcast.
  if sys.platform == "linux":
    try:
      name = os.fsencode(interface)
      with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        local = ipaddress.IPv4Address(interface_ipv4(sock, name, 0x8915))  # SIOCGIFADDR
        mask = socket.inet_ntoa(interface_ipv4(sock, name, 0x891B))  # SIOCGIFNETMASK
      return ipaddress.IPv4Interface((local, mask))
    except (OSError, ValueError, ImportError):
      pass
  local, network = get_interface_network(interface)
  return ipaddress.IPv4Interface((local, network.prefixlen))


def _is_wifi_peer(address: str, wifi: ipaddress.IPv4Interface) -> bool:
  peer, network = ipaddress.IPv4Address(address), wifi.network
  return (not wifi.ip.is_unspecified and network.prefixlen > 0 and peer in network and
          peer not in (wifi.ip, network.network_address, network.broadcast_address) and not peer.is_multicast)


def wifi_unavailable_reason(interface: str) -> str | None:
  # Treat observations that fail or are unsupported as unknown so automatic
  # discovery can still use its normal connection path.
  if sys.platform != "linux":
    return None
  name = os.fsencode(interface)
  if not 0 < len(name) < 16 or interface in (".", "..") or b"/" in name or b"\\" in name or b"\x00" in name:
    return None
  try:
    carrier = (Path("/sys/class/net") / interface / "carrier").read_bytes().strip()
  except OSError:
    carrier = None
  if carrier == b"0":
    return "carrier_down"

  try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
      address = interface_ipv4(sock, name, 0x8915)
  except (ImportError, ValueError):
    return None
  except OSError as error:
    return "ipv4_unavailable" if error.errno == errno.EADDRNOTAVAIL else None
  return "ipv4_unavailable" if address == b"\x00" * 4 else None


def _connect_cancellable(sock, endpoint, timeout, stop):
  sock.setblocking(False)
  try:
    sock.connect(endpoint)
    return
  except BlockingIOError:
    pass
  deadline = time.monotonic() + timeout
  with selectors.DefaultSelector() as selector:
    selector.register(sock, selectors.EVENT_WRITE)
    while not stop.is_set():
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        raise TimeoutError("TCP connection timed out")
      if selector.select(min(remaining, DISCOVERY.cancel_poll_s)):
        error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if error:
          raise OSError(error, os.strerror(error))
        return


def _probe(address: str, port: int, timeout: float, stop, *, cancellable=True, record_error=None) -> socket.socket | None:
  if stop.is_set():
    return None
  sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  try:
    if cancellable:
      _connect_cancellable(sock, (address, port), timeout, stop)
    else:
      sock.settimeout(timeout)
      sock.connect((address, port))
    if stop.is_set():
      sock.close()
      return None
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    sock.settimeout(NETWORK.frame_timeout_s)
    return sock
  except OSError as error:
    sock.close()
    if record_error is not None:
      record_error(errno.ETIMEDOUT if isinstance(error, TimeoutError) else error.errno)
    return None


def _close_unused_probes(futures, winner):
  # A probe can connect while another wins, its deadline expires or SDL requests shutdown.
  for future in futures:
    if not future.cancelled() and future.exception() is None:
      sock = future.result()
      if sock is not None and sock is not winner:
        sock.close()


def _broadcast_peer(wifi, port, stop):
  query = discovery_query()
  expected = discovery_reply(query)
  with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    if wifi.ip.is_unspecified or not 0 < wifi.network.prefixlen < 31 or stop.is_set():
      return None
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind((str(wifi.ip), 0))
    sock.setblocking(False)
    for _ in range(DISCOVERY.broadcast_attempts):
      if stop.is_set():
        return None
      sock.sendto(query, (str(wifi.network.broadcast_address), port))
      until = time.monotonic() + DISCOVERY.broadcast_interval_s
      while not stop.is_set():
        remaining = until - time.monotonic()
        if remaining <= 0:
          break
        try:
          data, (address, source_port) = sock.recvfrom(len(query) + 1)
        except BlockingIOError:
          # A cached TCP success wakes this wait immediately, even on a hotspot
          # that silently filters broadcast traffic.
          stop.wait(min(DISCOVERY.cancel_poll_s, remaining))
          continue
        if source_port != port or data != expected:
          continue
        if _is_wifi_peer(address, wifi):
          return address
  return None


def _connect_broadcast_c4(wifi, port, cached, deadline, stop):
  try:
    address = _broadcast_peer(wifi, port, stop)
  except OSError as error:
    LOG.debug("UDP discovery unavailable on %s: %s", wifi.network, error)
    return None
  # The C4 accepts a single session. Never compete with our own cached connection.
  if address is None or address == cached or stop.is_set():
    return None
  timeout = min(DISCOVERY.known_host_timeout_s, deadline - time.monotonic())
  if timeout > 0:
    return _probe(address, port, timeout, stop)
  return None


def connect_known_c4(address: str | None, port: int, poll_events=None, *, wifi: ipaddress.IPv4Interface | None = None):
  """Race cached TCP and UDP discovery on automatic connections. An explicit host stays direct-only."""
  started = time.monotonic()
  deadline = started + DISCOVERY.known_host_budget_s
  stop = threading.Event()
  futures = []
  winner = None
  completed = False
  try:
    with ThreadPoolExecutor(max_workers=2) as executor:
      try:
        broadcast = direct = None
        if wifi is not None:
          broadcast = executor.submit(_connect_broadcast_c4, wifi, port, address, deadline, stop)
          futures.append(broadcast)
        attempts = 0
        retry_at = started if address is not None else None
        pending = set(futures)
        while pending or retry_at is not None:
          if poll_events is not None:
            poll_events()
          now = time.monotonic()
          if now >= deadline:
            break
          delay = min(deadline - now, POLL.interval_s)
          if retry_at is not None and now >= retry_at:
            attempts += 1
            timeout = min(DISCOVERY.known_host_timeout_s, deadline - now)
            LOG.info("[CLUSTER_RX_CONNECT] Known C4 %s:%d, attempt=%d/%d, timeout=%.2fs",
                     address, port, attempts, DISCOVERY.known_host_attempts, timeout)
            direct = executor.submit(_probe, address, port, timeout, stop)
            futures.append(direct)
            pending.add(direct)
            retry_at = None
          if retry_at is not None:
            delay = min(delay, retry_at - now)
          if not pending:
            time.sleep(delay)
            continue
          done, pending = wait(pending, timeout=delay, return_when=FIRST_COMPLETED)
          if time.monotonic() > deadline:
            break
          for future in (direct, broadcast):
            if future not in done:
              continue
            winner = future.result()
            if winner is not None:
              stop.set()
              if future is broadcast:
                LOG.info("[CLUSTER_RX_DISCOVERY] method=udp | peer=%s:%d | elapsed_ms=%.0f",
                         winner.getpeername()[0], port, (time.monotonic() - started) * 1000)
              break
            if future is direct and attempts < DISCOVERY.known_host_attempts:
              retry_at = time.monotonic() + DISCOVERY.known_host_retry_s
          if winner is not None:
            break
      finally:
        stop.set()
    completed = True
  finally:
    _close_unused_probes(futures, winner if completed else None)
  return winner


class DiscoveryFailures:
  def __init__(self):
    self.last_report = None
    self.passes = 0

  def report(self, ended, elapsed, probes, errors):
    self.passes += 1
    if self.last_report is not None and ended - self.last_report < DISCOVERY.failure_log_interval_s:
      return
    counts = dict.fromkeys(("refused", "timeout", "unreachable", "other"), 0)
    while not errors.empty():
      error = errors.get_nowait()
      if error == errno.ECONNREFUSED:
        counts["refused"] += 1
      elif error == errno.ETIMEDOUT:
        counts["timeout"] += 1
      elif error in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN):
        counts["unreachable"] += 1
      else:
        counts["other"] += 1
    LOG.info("[CLUSTER_RX_DISCOVERY_FAILURE] elapsed_ms=%.0f | probes=%d | refused=%d | timeout=%d | unreachable=%d | other=%d | passes=%d",
             elapsed * 1000.0, probes, counts["refused"], counts["timeout"], counts["unreachable"], counts["other"], self.passes)
    self.last_report, self.passes = ended, 0


def discover_c4(interface: str, port: int, timeout: float, workers: int, poll_events=None, *, preferred_address=None,
                failures=None):
  local_ip, network = get_interface_network(interface)
  # Only bound the TCP search. Broadcast must use the actual Wi-Fi prefix.
  if network.num_addresses - 2 > DISCOVERY.max_hosts:
    limited = ipaddress.ip_network(f"{local_ip}/24", strict=False)
    LOG.warning("Wi-Fi subnet %s is too large; limiting discovery to %s", network, limited)
    network = limited
  candidates = [str(address) for address in network.hosts() if address != local_ip]
  LOG.debug("Scanning %s on TCP port %d via %s", network, port, interface)
  started = time.monotonic()
  errors = SimpleQueue()
  stop = threading.Event()
  winner = None
  futures = []
  completed = False

  try:
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
      preferred = None
      if workers > 1 and preferred_address in candidates:
        # The initial cached-peer attempts can overlap DHCP recovery. Give it
        # the normal known-peer deadline during fallback without probing twice.
        candidates.remove(preferred_address)
        preferred = executor.submit(_probe, preferred_address, port, max(timeout, DISCOVERY.known_host_timeout_s), stop, cancellable=True,
                                    record_error=errors.put)
        futures.append(preferred)
      futures.extend(executor.submit(_probe, address, port, timeout, stop, cancellable=False, record_error=errors.put) for address in candidates)
      pending = set(futures)
      try:
        while pending:
          if poll_events is not None:
            poll_events()
          done, pending = wait(pending, timeout=POLL.interval_s, return_when=FIRST_COMPLETED)
          if preferred in done:
            done.remove(preferred)
            done = (preferred, *done)
          for future in done:
            sock = future.result()
            if sock is not None and winner is None:
              winner = sock
              stop.set()
      finally:
        stop.set()
    completed = True
  finally:
    _close_unused_probes(futures, winner if completed else None)

  if winner is not None:
    LOG.info("[CLUSTER_RX_DISCOVERY] method=tcp_scan | peer=%s:%d | elapsed_ms=%.0f",
             winner.getpeername()[0], port, (time.monotonic() - started) * 1000)
  else:
    ended = time.monotonic()
    (failures or DiscoveryFailures()).report(ended, ended - started, len(futures), errors)
  return winner


def _poll_display(display):
  if not display.pump_events():
    raise KeyboardInterrupt


def wait_for_reconnect(display, delay):
  deadline = time.monotonic() + delay
  while True:
    _poll_display(display)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      return
    time.sleep(min(remaining, POLL.interval_s))


def wait_for_wifi_ready(display, interface) -> bool:
  reason = wifi_unavailable_reason(interface)
  if reason is None:
    return False
  started = time.monotonic()
  LOG.info("[CLUSTER_RX_WIFI_WAIT] interface=%s | reason=%s", interface, reason)
  while reason is not None:
    wait_for_reconnect(display, DISCOVERY.wifi_poll_s)
    reason = wifi_unavailable_reason(interface)
  LOG.info("[CLUSTER_RX_WIFI_WAIT_END] interface=%s | elapsed_s=%.2f", interface, time.monotonic() - started)
  return True


def _record_navdy_peer(sock, hello):
  peer_file = os.environ.get("CLUSTER_NAVDY_PEER_FILE")
  if not peer_file:
    return
  path = Path(peer_file)
  temporary = None
  try:
    validate_hello(hello)
    address = str(ipaddress.IPv4Address(sock.getpeername()[0]))
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="ascii") as stream:
      temporary = stream.name
      stream.write(address + "\n")
    os.replace(temporary, path)
  except (OSError, ValueError) as error:
    LOG.warning("[NAVDY] Could not record C4 peer: %s", error)
  finally:
    if temporary is not None:
      with suppress(OSError):
        Path(temporary).unlink(missing_ok=True)


def receive_frames(sock, display, max_frames: int | None = None, frame_timeout=NETWORK.frame_timeout_s) -> int:
  """Validate the H.264 hello before starting WebRTC and local composition."""
  if max_frames == 0:
    return 0
  log_socket_buffers(sock)
  def poll_events():
    _poll_display(display)
  header_stats = ReceiveStats()
  header = recv_exact(sock, CONTROL.header.size, deadline=time.monotonic() + frame_timeout,
                      poll_events=poll_events, stats=header_stats, timeout_from_first_byte=frame_timeout, phase="header")
  kind, _sequence, size = unpack_control_header(header)
  if kind != KIND.hello:
    raise ValueError("Expected H.264 session hello")
  assert header_stats.first_byte_at is not None
  payload = recv_exact(sock, size, deadline=header_stats.first_byte_at + frame_timeout,
                       poll_events=poll_events, phase="h264_hello")
  hello = decode_payload(payload)
  _record_navdy_peer(sock, hello)
  return receive_h264_session(sock, display, hello, frame_timeout, max_frames)


def _positive_float(value):
  number = float(value)
  if not math.isfinite(number) or number <= 0:
    raise argparse.ArgumentTypeError("must be a finite number greater than zero")
  return number


def _positive_int(value):
  number = int(value)
  if number <= 0:
    raise argparse.ArgumentTypeError("must be greater than zero")
  return number


def parse_args(argv=None):
  parser = argparse.ArgumentParser(description="Receive C4 cluster frames and show them on an Orange Pi HDMI display")
  parser.add_argument("--interface", default=NETWORK.interface, help="Wi-Fi interface connected to the phone hotspot")
  parser.add_argument("--host", type=ipaddress.IPv4Address, help="Connect directly to this C4 IPv4 address instead of scanning")
  parser.add_argument("--port", type=int, default=NETWORK.port, help="C4 TCP and UDP discovery port")
  parser.add_argument("--scan-timeout", type=_positive_float, default=DISCOVERY.scan_timeout_s, help="Per-address TCP timeout in seconds")
  parser.add_argument("--scan-workers", type=_positive_int, default=DISCOVERY.scan_workers, help="Parallel subnet scan workers")
  parser.add_argument("--reconnect-delay", type=_positive_float, default=NETWORK.reconnect_delay_s)
  parser.add_argument("--frame-timeout", type=_positive_float, default=NETWORK.frame_timeout_s,
                      help="Video freshness timeout and H.264 signaling handshake deadline in seconds")
  parser.add_argument("--width", type=_positive_int, default=STARTUP.width, help="Startup HDMI output width; C4 monitor profile overrides it")
  parser.add_argument("--height", type=_positive_int, default=STARTUP.height, help="Startup HDMI output height; C4 monitor profile overrides it")
  parser.add_argument("--rotation", type=int, choices=PROFILE.rotations, default=STARTUP.rotation,
                      help="Startup clockwise display rotation; C4 monitor profile overrides it")
  parser.add_argument("--touch-rotation", type=int, choices=PROFILE.rotations,
                      help="Clockwise correction from raw touch to cluster coordinates (default: inverse of --rotation)")
  parser.add_argument("--log-touch", action="store_true", help="Log raw and corrected SDL finger coordinates")
  parser.add_argument("--display-index", type=int, default=0)
  parser.add_argument("--brightness", type=int, default=BRIGHTNESS.default,
                      help=f"Initial brightness percent from {BRIGHTNESS.minimum} to {BRIGHTNESS.maximum}, "
                           + f"rounded to the nearest {BRIGHTNESS.step} percent")
  parser.add_argument("--renderer", choices=("auto", "surface"), default="auto",
                      help="Try accelerated textures automatically or use the CPU surface renderer")
  parser.add_argument("--windowed", action="store_true", help="Run in a window instead of fullscreen")
  parser.add_argument("--show-cursor", action="store_true", help="Keep the pointer visible for touch debugging")
  args = parser.parse_args(argv)
  if not 1 <= args.port <= 65535:
    parser.error("--port must be between 1 and 65535")
  if args.display_index < 0:
    parser.error("--display-index must be zero or greater")
  if not BRIGHTNESS.minimum <= args.brightness <= BRIGHTNESS.maximum:
    parser.error(f"--brightness must be between {BRIGHTNESS.minimum} and {BRIGHTNESS.maximum}")
  return args


def main():
  args = parse_args()
  logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
  )
  try:
    from . import receiver_dependencies
  except ImportError:
    import receiver_dependencies
  receiver_dependencies.activate()
  configure_native_runtime()

  try:
    from .hdmi_display import HdmiDisplay
  except ImportError:
    from hdmi_display import HdmiDisplay

  # Capture once, before the receive loop. A later deployment can change disk
  # files while this process keeps executing its already imported sources.
  LOG.info("[CLUSTER_RX_BUILD] startup_%s", source_fingerprint())

  display = HdmiDisplay(
    width=args.width,
    height=args.height,
    display_index=args.display_index,
    fullscreen=not args.windowed,
    show_cursor=args.show_cursor,
    rotation=args.rotation,
    touch_rotation=args.touch_rotation,
    log_touch=args.log_touch,
    network_interface=args.interface,
    c4_host=str(args.host) if args.host is not None else None,
    brightness=args.brightness,
    renderer_mode=args.renderer,
  )

  def stop_receiver(_signum, _frame):
    raise KeyboardInterrupt

  signal.signal(signal.SIGTERM, stop_receiver)

  try:
    if not display.open() and not display.open_current_mode():
      raise RuntimeError("Unable to initialize the Orange Pi HDMI display")
    if not display.show_waiting():
      raise RuntimeError("Unable to display the Orange Pi connection waiting screen")
    log_runtime_versions(getattr(display, "_pygame", None))
    LOG.info("Cluster receiver ready")
    last_c4_address = None
    discovery_failures = DiscoveryFailures()
    while True:
      sock = None
      connected_at = None
      configuration_delay = 0.0
      try:
        _poll_display(display)
        if args.host is not None:
          sock = connect_known_c4(str(args.host), args.port, lambda: _poll_display(display))
        else:
          wait_for_wifi_ready(display, args.interface)
          wifi = _wifi_interface(args.interface)
          if last_c4_address is not None and not _is_wifi_peer(last_c4_address, wifi):
            LOG.info("[CLUSTER_RX_SUBNET] Ignoring previous C4 %s on Wi-Fi %s", last_c4_address, wifi)
            last_c4_address = None
          sock = connect_known_c4(last_c4_address, args.port, lambda: _poll_display(display), wifi=wifi)
          if sock is not None and sock.getpeername()[0] == last_c4_address:
            LOG.info("[CLUSTER_RX_RECONNECT] Connected to last C4 at %s:%d", last_c4_address, args.port)
          elif sock is None and last_c4_address is not None and wait_for_wifi_ready(display, args.interface):
            # Wi-Fi returned during the attempt. Retry both methods on the new link.
            continue
          if sock is None:
            sock = discover_c4(args.interface, args.port, args.scan_timeout, args.scan_workers, lambda: _poll_display(display),
                               preferred_address=last_c4_address, failures=discovery_failures)
          if sock is not None:
            last_c4_address = sock.getpeername()[0]
        if sock is not None:
          discovery_failures = DiscoveryFailures()
          sock.settimeout(args.frame_timeout)
          if hasattr(display, "set_c4_peer"):
            display.set_c4_peer(str(args.host) if args.host is not None else last_c4_address)
          connected_at = time.monotonic()
          receive_frames(sock, display, frame_timeout=args.frame_timeout)
      except (ConnectionError, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as e:
        LOG.warning("Cluster connection unavailable: %s", e)
        configuration_delay = min(5.0, max(0.0, float(getattr(e, "retry_delay_s", 0.0))))
      finally:
        if hasattr(display, "set_c4_peer"):
          display.set_c4_peer(None)
        if sock is not None:
          try:
            sock.close()
          except OSError:
            pass
        display.show_waiting()
      # Keep the existing backoff for failed/short connections. A live session
      # has already spaced attempts apart and can retry the cached C4 at once.
      if configuration_delay:
        # Missing assets/dependencies need an update, not a tight reconnect
        # loop that repeats the same setup failure and fills both logs.
        wait_for_reconnect(display, max(configuration_delay, args.reconnect_delay))
      elif connected_at is None or time.monotonic() - connected_at < args.reconnect_delay:
        wait_for_reconnect(display, args.reconnect_delay)
  except KeyboardInterrupt:
    LOG.info("Stopping cluster receiver")
  finally:
    display.close()


if __name__ == "__main__":
  main()

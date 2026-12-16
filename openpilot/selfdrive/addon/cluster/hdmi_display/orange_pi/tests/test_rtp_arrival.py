import asyncio
import socket
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import rtp_arrival as arrival


def rtp(seq, pts, ssrc=22):
  return b"\x80\x64" + arrival.ARRIVAL.rtp_header.pack(seq, pts, ssrc)[2:] + b"payload"


def header(seq, pts, ssrc=22):
  return SimpleNamespace(sequence_number=seq, timestamp=pts, ssrc=ssrc)


def test_unreachable_probe_stops_after_three_attempts_until_next_packet(monkeypatch):
  timing = arrival.RtpArrival()
  loop = Mock(rtp_arrival=timing)
  sock = Mock()
  sock.send.side_effect = OSError("unreachable")
  monkeypatch.setattr(arrival.socket, "socket", lambda *_: sock)
  probe = arrival.GapProbe(loop, ("127.0.0.1", 9200), b"x" * arrival.GAP_PROBE.token_bytes, lambda: True)
  try:
    timing.packet(header(1, 4500), time.monotonic() - 1)
    for _ in range(7):
      probe._tick()
    assert sock.send.call_count == arrival.ARRIVAL.probe_count and probe.sent == 0
    timing.packet(header(2, 9000), time.monotonic())
    assert probe.attempts == 0
  finally:
    probe.close()


def receive(timing, seq, pts, kernel, read, delivered, monkeypatch, offset=1000):
  clock = SimpleNamespace(monotonic=lambda: read, time_ns=lambda: int((read + offset) * 1e9))
  monkeypatch.setattr(arrival, "time", clock)
  stamp = arrival.ARRIVAL.timespec.pack(offset + int(kernel), int((kernel % 1) * 1e9))
  timing.received(rtp(seq, pts), [(socket.SOL_SOCKET, arrival.ARRIVAL.timestampns, stamp)])
  timing.packet(header(seq, pts), delivered)


@pytest.mark.parametrize("kernel,read,dispatch", [(0.600, 0.601, 0.605), (0.050, 0.603, 0.605), (0.050, 0.052, 0.605)])
def test_same_gap_can_be_at_the_kernel_socket_or_rtp_handler(monkeypatch, kernel, read, dispatch):
  timing = arrival.RtpArrival()
  receive(timing, 65535, 2**32 - 4500, 0., 0.001, 0.005, monkeypatch)
  timing.state(0.03)
  assert timing.take_metrics()["udp_rtp_timed"] == 1
  timing.state(0.30)
  receive(timing, 0, 0, kernel, read, dispatch, monkeypatch)
  receive(timing, 1, 0, 0.610, 0.611, 0.612, monkeypatch)
  report = timing.take_metrics()
  assert report["gap_packets"] == [65535, 2**32 - 4500, 0, 0]
  assert report["rtp_gap_seq_step"] == 1
  assert report["rtp_gap_tcp_updates"] == 2
  assert report["rtp_gap_tcp_max_ms"] == pytest.approx(305)
  assert report["rtp_gap_kernel_ms"] == pytest.approx(kernel * 1000)
  assert report["rtp_gap_socket_wait_ms"] == pytest.approx((read - kernel) * 1000)
  assert report["rtp_gap_dispatch_ms"] == pytest.approx((dispatch - read) * 1000)
  assert report["rtp_gap_prev_wait_ms"] == pytest.approx(5)
  assert report["udp_rtp_seen"] == report["udp_rtp_timed"] == 2
  assert "gap_packets" not in timing.take_metrics()


def test_unmatched_raw_packets_and_time_steps_never_supply_kernel_timing(monkeypatch):
  timing = arrival.RtpArrival()
  receive(timing, 1, 10, 0.0, 0.001, 0.002, monkeypatch)
  receive(timing, 2, 11, 0.7, 0.701, 0.702, monkeypatch, offset=1001)
  assert "rtp_gap_kernel_ms" not in timing.take_metrics()
  for data in (b"", b"\x01" * 32, b"\x81\xc9" + bytes(12), rtp(3, 12, 31), rtp(3, 11)):
    stamp = arrival.ARRIVAL.timespec.pack(1001, 699000000)
    timing.received(data, [(socket.SOL_SOCKET, arrival.ARRIVAL.timestampns, stamp)])
  timing.packet(header(3, 12), 1.3)
  report = timing.take_metrics()
  assert report["rtp_gap_seq_step"] == 1 and report["rtp_gap_tcp_updates"] == 0
  assert report["udp_rtp_timed"] == 0
  assert "rtp_gap_kernel_ms" not in report
  timing.packet(header(4, 20, ssrc=23), 1.9)
  assert "gap_packets" not in timing.take_metrics()


def test_one_turn_is_bounded_and_keeps_datagrams_in_order(monkeypatch):
  monkeypatch.setattr(arrival, "time", SimpleNamespace(monotonic=lambda: 0))
  monkeypatch.setattr(socket, "CMSG_SPACE", lambda n: n, raising=False)
  recv = Mock(side_effect=[(bytes([k]), [], 0, ("127.0.0.1", 1)) for k in range(12)] + [BlockingIOError(), OSError("failure")])
  protocol = Mock()
  transport = SimpleNamespace(_sock=SimpleNamespace(recvmsg=recv), _closing=False, _conn_lost=False, is_reading=lambda: True,
                              _loop=SimpleNamespace(rtp_arrival=arrival.RtpArrival()), _protocol=protocol)
  arrival._MediaDatagrams._read_ready(transport)
  assert recv.call_count == transport._loop.rtp_arrival.max_batch == arrival.ARRIVAL.batch_packets
  arrival._MediaDatagrams._read_ready(transport)
  assert [a.args[0] for a in protocol.datagram_received.call_args_list] == [bytes([i]) for i in range(12)]
  protocol.error_received.assert_not_called()
  arrival._MediaDatagrams._read_ready(transport)
  protocol.error_received.assert_called_once()
  transport._closing = True
  arrival._MediaDatagrams._read_ready(transport)
  assert recv.call_count == 14


@pytest.mark.parametrize("reply", [False, True])
def test_probe_only_during_visible_gap_and_never_counts_late_replies(reply):
  loop = arrival.MediaEventLoop()
  token = "ac" * arrival.GAP_PROBE.token_bytes
  timing = loop.rtp_arrival
  visible = False
  queries = []

  class Peer(asyncio.DatagramProtocol):
    def datagram_received(self, data, addr):
      assert data.startswith(arrival.GAP_PROBE.query + bytes.fromhex(token))
      queries.append((data, addr))
      if reply:
        echo(data, addr)
        echo(data, addr)

  def echo(data, addr):
    peer.sendto(arrival.GAP_PROBE.reply + data[len(arrival.GAP_PROBE.query):], addr)

  async def exercise():
    nonlocal peer, visible
    peer, _ = await loop.create_datagram_endpoint(Peer, local_addr=("127.0.0.1", 0))
    control = SimpleNamespace(family=socket.AF_INET, getpeername=lambda: peer.get_extra_info("sockname"))
    assert arrival.GapProbe.start(loop, control, "z" * len(token), lambda: True) is None
    assert arrival.GapProbe.start(loop, control, None, lambda: True) is None
    probe = arrival.GapProbe.start(loop, control, token, lambda: visible)
    try:
      timing.packet(header(1, 4500), time.monotonic())
      await asyncio.sleep(0.16)
      assert not queries
      visible = True
      for i in range(2, 6):
        timing.packet(header(i, i * 4500), time.monotonic())
        await asyncio.sleep(0.04)
      assert not queries
      await asyncio.sleep(0.58)
      assert len(queries) == arrival.ARRIVAL.probe_count
      timing.packet(header(6, 27000), time.monotonic())
      metrics = timing.take_metrics()
      assert metrics["rtp_gap_probe_sent"] == 3 and metrics["rtp_gap_probe_acks"] == (3 if reply else 0)
      assert ("rtp_gap_probe_min_ms" in metrics) == reply
      echo(*queries[-1])
      await asyncio.sleep(0.02)
      assert probe.acks == probe.sent == 0
    finally:
      probe.close()
      peer.close()
      await asyncio.sleep(0)
    assert probe.sock.fileno() == -1 and probe.timer.cancelled() and timing.probe is None

  peer = None
  try:
    loop.run_until_complete(asyncio.wait_for(exercise(), timeout=5))
  finally:
    loop.close()


def test_datagram_delivery_and_linux_timestamp_with_delayed_reader():
  loop = arrival.MediaEventLoop()
  results = []
  started = loop.create_future()
  finished = loop.create_future()
  resumed = loop.create_future()

  class Protocol(asyncio.DatagramProtocol):
    def datagram_received(self, data, addr):
      results.append(data)
      loop.rtp_arrival.packet(header(*arrival.ARRIVAL.rtp_header.unpack_from(data)), time.monotonic())
      if len(results) == 1:
        started.set_result(True)
      elif len(results) == 5:
        finished.set_result(True)
      elif len(results) == 6:
        resumed.set_result(True)

  async def exercise():
    transport, _ = await loop.create_datagram_endpoint(Protocol, local_addr=("127.0.0.1", 0))
    try:
      with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
        def send(seq):
          tx.sendto(rtp(seq, 90), transport.get_extra_info("sockname"))
        send(0)
        await started
        for i in range(1, 5):
          send(i)
        # Block this isolated test loop after the kernel received the packets.
        time.sleep(0.18)  # noqa: ASYNC251
        await finished
        fields = loop.rtp_arrival.take_metrics()
        await asyncio.sleep(0.55)
        send(5)
        await resumed
      assert results == [rtp(i, 90) for i in range(6)]
      if sys.platform == "linux" and arrival.ARRIVAL.timespec.size == 16:
        assert 1 <= fields["udp_read_batch_max"] <= arrival.ARRIVAL.batch_packets
        assert fields["udp_rtp_timed"] == 5
        assert fields["rtp_gap_kernel_ms"] < fields["rtp_gap_socket_wait_ms"]
        assert fields["rtp_gap_socket_wait_ms"] >= 150
        gap = loop.rtp_arrival.take_metrics()
        assert gap["rtp_gap_kernel_ms"] >= 500
        assert gap["rtp_gap_socket_wait_ms"] < gap["rtp_gap_kernel_ms"]
        assert gap["gap_packets"] == [4, 90, 5, 90]
    finally:
      transport.close()
      await asyncio.sleep(0)

  try:
    loop.run_until_complete(asyncio.wait_for(exercise(), timeout=5))
  finally:
    loop.close()

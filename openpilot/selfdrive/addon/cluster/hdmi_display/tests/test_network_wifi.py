import asyncio
from pathlib import Path
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display import network_wifi as wifi


def test_target_requires_local_ipv4_tcp_connection_on_device(monkeypatch):
  writer = Mock()
  writer.get_extra_info.return_value = ("10.0.0.1", 9200)
  monkeypatch.setattr(wifi.os.path, "isfile", lambda _: False)
  assert wifi.StreamWifiPower.for_connection(writer) is None
  monkeypatch.setattr(wifi.os.path, "isfile", lambda path: path == "/AGNOS")
  assert wifi.StreamWifiPower.for_connection(writer).address == socket.inet_aton("10.0.0.1")
  writer.get_extra_info.assert_called_once_with("sockname")
  for address in [None, ("::1", 9200, 0, 0), ("invalid", 9200)]:
    writer.get_extra_info.return_value = address
    assert wifi.StreamWifiPower.for_connection(writer) is None


def process(reply, code):
  return SimpleNamespace(stdin=Mock(), stdout=SimpleNamespace(readline=AsyncMock(return_value=reply)),
                         wait=AsyncMock(return_value=code), returncode=code)


@pytest.mark.parametrize("elevate", [False, True])
def test_power_scope_reuses_one_lease_until_hidden_or_disconnected(monkeypatch, elevate):
  helper = str(Path(wifi.__file__).resolve().with_name("cluster_wifi_power"))

  async def exercise():
    lease, next_lease = process(b"disabled\n", 0), process(b"already_off\n", 0)
    denied = process(b"", 77)
    start = AsyncMock(side_effect=([denied] if elevate else []) + [lease, next_lease])
    monkeypatch.setattr(wifi.asyncio, "create_subprocess_exec", start)
    changed = asyncio.Queue()
    monkeypatch.setattr(wifi, "flog", changed.put_nowait)
    power = wifi.StreamWifiPower(socket.inet_aton("10.0.0.3"))
    power.update(False)
    assert power.task is None
    power.update(True)
    assert "power_save=disabled" in await changed.get()
    assert start.await_args_list[0].args == (helper,)
    if elevate:
      assert start.await_args_list[1].args == ("/usr/bin/sudo", "-n", "--", helper)
      denied.stdin.close.assert_called_once()
    power.update(True)
    lease.stdin.write.assert_called_once_with(power.address)
    lease.stdin.close.assert_not_called()
    power.update(False)
    assert "power_save=restored" in await changed.get()
    lease.stdin.close.assert_called_once()
    power.update(True)
    assert "power_save=already_off" in await changed.get()
    await power.close()
    assert power.task.done() and start.await_count == 2 + int(elevate)
    next_lease.stdin.close.assert_called_once()

  asyncio.run(asyncio.wait_for(exercise(), 2))


@pytest.mark.parametrize("failed", [PermissionError(), FileNotFoundError(), TimeoutError(), 2, 6, 9, 11])
def test_failure_does_not_retry_or_disconnect(monkeypatch, failed):
  async def exercise():
    start = AsyncMock(side_effect=[process(b"", failed)] if type(failed) is int else failed)
    monkeypatch.setattr(wifi.asyncio, "create_subprocess_exec", start)
    event = asyncio.Event()
    monkeypatch.setattr(wifi, "flog", lambda _: event.set())
    power = wifi.StreamWifiPower(socket.inet_aton("10.0.0.3"))
    power.update(True)
    await event.wait()
    power.update(True)
    await power.close()
    assert power.status == "unavailable"
    assert start.await_count == 1 and power.task.done()

  asyncio.run(asyncio.wait_for(exercise(), 2))


def test_close_releases_power_even_without_hide_event(monkeypatch):
  async def exercise():
    lease = process(b"disabled\n", 0)
    monkeypatch.setattr(wifi.asyncio, "create_subprocess_exec", AsyncMock(return_value=lease))
    event = asyncio.Event()
    monkeypatch.setattr(wifi, "flog", lambda _: event.set())
    power = wifi.StreamWifiPower(socket.inet_aton("10.0.0.3"))
    power.update(True)
    await event.wait()
    await power.close()
    lease.stdin.close.assert_called_once()
    assert power.status == "restored"

  asyncio.run(asyncio.wait_for(exercise(), 2))

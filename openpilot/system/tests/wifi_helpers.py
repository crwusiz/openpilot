"""Exercise the real Wi-Fi client without a Linux daemon or device parameters."""

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from openpilot import system


def mock_networkd(monkeypatch, ui):
  monkeypatch.setattr(system, 'networkd', SimpleNamespace(SOCKET=Path(__file__)), raising=False)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(Params=None))
  spec = importlib.util.spec_from_file_location('_wifi_client_test', Path(__file__).parents[1] / 'ui/lib/wifi_manager.py')
  client = importlib.util.module_from_spec(spec)
  monkeypatch.setitem(sys.modules, spec.name, client)
  spec.loader.exec_module(client)
  client.socket = MagicMock()
  monkeypatch.setattr(ui, 'WifiManager', client.WifiManager)
  return client.socket.socket.return_value


def publish_ip(sock, address):
  state = {'seen': 1, 'ssid': 'Home' if address else None, 'ip': address, 'connected': bool(address)}
  sock.recv.side_effect = [json.dumps(state).encode(), BlockingIOError]

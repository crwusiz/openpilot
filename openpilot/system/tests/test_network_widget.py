"""Exercise Wi-Fi selection and password dialogs without a window or network service."""

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.system.tests.wifi_helpers import mock_networkd, publish_ip


@pytest.fixture
def network(monkeypatch):
  class Widget:
    def show_event(self):
      pass

    def hide_event(self):
      pass

  for name in ("raylib_nb", "openpilot.selfdrive.ui", "openpilot.system.ui.lib.application", "openpilot.system.ui.lib.scroll_panel",
               "openpilot.system.ui.lib.wifi_manager", "openpilot.system.ui.widgets.button", "openpilot.system.ui.widgets.confirm_dialog",
               "openpilot.system.ui.widgets.keyboard", "openpilot.system.ui.widgets.label", "openpilot.system.ui.widgets.scroller_tici",
               "openpilot.system.ui.widgets.list_view"):
    monkeypatch.setitem(sys.modules, name, Mock())
  monkeypatch.setitem(sys.modules, "openpilot.system.ui.lib.multilang", SimpleNamespace(tr=str))
  monkeypatch.setitem(sys.modules, "openpilot.system.ui.widgets", SimpleNamespace(Widget=Widget, DialogResult=Mock()))

  spec = importlib.util.spec_from_file_location("_network_widget_test", Path(__file__).parents[1] / "ui/widgets/network.py")
  module = importlib.util.module_from_spec(spec)
  monkeypatch.setitem(sys.modules, spec.name, module)
  spec.loader.exec_module(module)
  return module


def test_picker_updates_ip_and_controls_scanning(network, monkeypatch):
  sock = mock_networkd(monkeypatch, network)
  picker = network.WifiManagerUI(network.WifiManager())
  publish_ip(sock, "192.168.43.15")
  picker._update_state()
  assert picker.ip_address == "192.168.43.15"
  picker.hide_event()
  picker.show_event()
  assert [json.loads(call.args[0]) for call in sock.send.call_args_list] == [
    ["active", True], ["active", False], ["active", True],
  ]


@pytest.fixture
def settings(network):
  panel = network.AdvancedNetworkSettings.__new__(network.AdvancedNetworkSettings)
  panel._keyboard = Mock()
  panel._wifi_manager = Mock()
  panel._tethering_password_action = Mock()
  return panel


@pytest.mark.parametrize("password", ["", "é" * 4])
def test_hidden_network_rejects_short_password_then_accepts_retry(network, settings, password):
  keyboard = settings._keyboard
  settings._connect_to_hidden_network()
  keyboard.text = "hidden"
  keyboard.set_callback.call_args.args[0](network.DialogResult.CONFIRM)
  submit = keyboard.set_callback.call_args.args[0]
  network.gui_app.push_widget.reset_mock()
  keyboard.text = "1234567"
  submit(network.DialogResult.CONFIRM)
  settings._wifi_manager.connect_to_network.assert_not_called()
  network.gui_app.push_widget.assert_called_once_with(keyboard)
  keyboard.text = password
  submit(network.DialogResult.CONFIRM)
  settings._wifi_manager.connect_to_network.assert_called_once_with("hidden", password, hidden=True)


def test_tethering_password_limit_is_in_bytes(network, settings):
  settings._edit_tethering_password()
  keyboard = settings._keyboard
  submit = keyboard.set_callback.call_args.args[0]
  network.gui_app.push_widget.reset_mock()
  keyboard.text = "é" * 32
  submit(network.DialogResult.CONFIRM)
  settings._wifi_manager.set_tethering_password.assert_not_called()
  network.gui_app.push_widget.assert_called_once_with(keyboard)
  keyboard.text = "é" * 31 + "x"
  submit(network.DialogResult.CONFIRM)
  settings._wifi_manager.set_tethering_password.assert_called_once_with(keyboard.text)


@pytest.mark.parametrize("saved", [True, False])
def test_tapping_own_hotspot_never_connects_or_prompts(network, saved):
  manager = Mock()
  manager.is_connection_saved.return_value = saved
  manager.wifi_state.ssid = None
  picker = network.WifiManagerUI(manager)
  picker._networks_buttons_callback(SimpleNamespace(ssid="weedle", is_tethering=True, security_type=network.SecurityType.WPA))
  assert picker.state == network.UIState.IDLE
  manager.activate_connection.assert_not_called()
  manager.connect_to_network.assert_not_called()

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi import navdy_confirmation as confirmation
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_pairing import PAIRING, start_navdy_pairing
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.navdy_protocol import WIRE


class DBusError(Exception):
  pass


class AgentObject:
  def __init__(self, bus, path):
    pass


def test_navdy_pairing_window_closes_after_bonded_phone_connects(monkeypatch, tmp_path):
  adapter_path = "/org/bluez/hci0"
  phone = adapter_path + "/dev_01_02_03_04_05_06"
  owner = ":1.2"
  objects = {adapter_path: {PAIRING.adapter: {}}, phone: {PAIRING.device: {"Paired": False}}}
  settings = {"Powered": False, "Alias": "Orange Pi", "Pairable": False, "Discoverable": False,
              "PairableTimeout": 0, "DiscoverableTimeout": 180}

  def set_adapter(interface, key, value):
    assert interface == PAIRING.adapter
    settings[key] = value

  manager = Mock()
  endpoints = {
    "/org/bluez": manager,
    "/": SimpleNamespace(GetManagedObjects=lambda: objects),
    adapter_path: SimpleNamespace(Get=lambda _interface, key: settings[key], Set=set_adapter),
    phone: SimpleNamespace(Get=lambda interface, key: objects[phone][interface][key]),
  }
  bus = SimpleNamespace(get_object=lambda _owner, path: endpoints[path])
  service = SimpleNamespace(Object=AgentObject, method=lambda *args, **kwargs: (lambda func: func))
  dbus = SimpleNamespace(DBusException=DBusError, Interface=lambda target, _: target, UInt32=int, Boolean=bool, service=service)
  glib = Mock()
  monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
  monkeypatch.setattr(confirmation.CONFIRMATION, "runtime_dir", tmp_path)

  agent = start_navdy_pairing(bus, owner, dbus, glib)
  manager.RegisterAgent.assert_called_once_with(PAIRING.agent_path, "DisplayYesNo")
  manager.RequestDefaultAgent.assert_called_once_with(PAIRING.agent_path)
  assert settings["Powered"] and settings["Discoverable"] and settings["Pairable"]
  assert settings["Alias"] == "Navdy Display"
  assert settings["PairableTimeout"] == settings["DiscoverableTimeout"] == PAIRING.window_s
  glib.timeout_add_seconds.assert_called_once_with(PAIRING.window_s, agent.close_window)
  with pytest.raises(DBusError):
    agent.RequestAuthorization(phone, ":1.3")
  with pytest.raises(DBusError):
    agent.RequestAuthorization(phone, owner)
  reply, error = Mock(), Mock()
  agent.RequestConfirmation(phone, 42, reply, error, owner)
  token, digits = confirmation.read_pairing_prompt()
  assert digits == "000042"
  assert agent.poll_confirmation(token)
  assert not confirmation.answer_pairing_prompt("old-request", True)
  assert confirmation.answer_pairing_prompt(token, True)
  assert not agent.poll_confirmation(token)
  reply.assert_called_once_with()
  error.assert_not_called()
  assert confirmation.read_pairing_prompt() is None

  agent.RequestConfirmation(phone, 123456, reply, error, owner)
  second_token, _ = confirmation.read_pairing_prompt()
  assert not agent.poll_confirmation(token)
  assert not confirmation.answer_pairing_prompt(token, True)
  assert confirmation.answer_pairing_prompt(second_token, False)
  assert not agent.poll_confirmation(second_token)
  assert isinstance(error.call_args.args[0], DBusError)

  agent.RequestConfirmation(phone, 51, reply, error, owner)
  with pytest.raises(DBusError):
    agent.RequestConfirmation(phone, 52, reply, error, owner)
  agent.Cancel(owner)
  assert confirmation.read_pairing_prompt() is None
  with pytest.raises(DBusError):
    agent.AuthorizeService(phone, WIRE.uuid, owner)

  objects[phone][PAIRING.device]["Paired"] = True
  agent.AuthorizeService(phone, WIRE.uuid, owner)
  with pytest.raises(DBusError):
    agent.AuthorizeService(phone, "other", owner)
  agent.remember(phone)
  assert (tmp_path / "phone").read_text(encoding="ascii").strip() == phone
  assert not settings["Discoverable"] and not settings["Pairable"]
  assert (settings["PairableTimeout"], settings["DiscoverableTimeout"]) == (0, 180)
  agent.close()
  manager.UnregisterAgent.assert_called_once_with(PAIRING.agent_path)

  restarted = start_navdy_pairing(bus, owner, dbus, glib)
  assert not settings["Discoverable"] and not settings["Pairable"]
  restarted.AuthorizeService(phone, WIRE.uuid, owner)
  with pytest.raises(DBusError):
    restarted.RequestAuthorization(phone, owner)
  restarted.close()


def test_expired_touch_confirmation_is_hidden_and_cannot_be_answered(monkeypatch, tmp_path):
  monkeypatch.setattr(confirmation.CONFIRMATION, "runtime_dir", tmp_path)
  now = 123.0
  monkeypatch.setattr(confirmation.time, "monotonic", lambda: now)
  token, deadline = confirmation.new_pairing_prompt(1234)
  assert confirmation.read_pairing_prompt() == (token, "001234")
  now = deadline
  assert confirmation.read_pairing_prompt() is None
  assert not confirmation.answer_pairing_prompt(token, True)
  assert confirmation.read_pairing_answer(token) is None

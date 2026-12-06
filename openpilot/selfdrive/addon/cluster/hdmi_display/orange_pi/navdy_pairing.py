import logging
import os
import time
from contextlib import suppress
from pathlib import Path

if __package__:
  from . import navdy_confirmation as confirmation
  from .navdy_protocol import NAVDY_UUID
else:
  import navdy_confirmation as confirmation
  from navdy_protocol import NAVDY_UUID


LOG = logging.getLogger("navi_tbt_bridge")
AGENT_PATH = "/org/openpilot/navdy_agent"
AGENT = "org.bluez.Agent1"
ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
PROPERTIES = "org.freedesktop.DBus.Properties"
PAIRING_SECONDS = 180


def start_navdy_pairing(bus, owner, dbus, glib):
  bluez = bus.get_object(owner, "/org/bluez")
  manager = dbus.Interface(bluez, "org.bluez.AgentManager1")
  objects = dbus.Interface(bus.get_object(owner, "/"), "org.freedesktop.DBus.ObjectManager").GetManagedObjects()
  adapters = sorted(path for path, interfaces in objects.items() if ADAPTER in interfaces)
  if not adapters:
    raise RuntimeError("No Bluetooth adapter found")
  adapter_path = adapters[0]
  properties = dbus.Interface(bus.get_object(owner, adapter_path), PROPERTIES)
  state_dir = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/cluster-navdy"))
  phone_file = state_dir / "phone"
  known_phone = ""
  with suppress(OSError, UnicodeError):
    known_phone = phone_file.read_text(encoding="ascii").strip()

  class Rejected(dbus.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"

  class NavdyAgent(dbus.service.Object):
    def __init__(self):
      super().__init__(bus, AGENT_PATH)
      self.previous = {}
      self.phone = known_phone
      self.pending = None

    def require_bluez(self, sender):
      if sender != owner:
        raise Rejected("Only BlueZ can authorize pairing")

    def require_pairable(self, device, sender):
      self.require_bluez(sender)
      if not self.previous or not device.startswith(adapter_path + "/dev_"):
        raise Rejected("Navdy pairing window is closed")

    def authorize_connection(self, device):
      if not device.startswith(adapter_path + "/dev_"):
        raise Rejected("Device is on another adapter")
      peer = dbus.Interface(bus.get_object(owner, device), PROPERTIES)
      if not peer.Get(DEVICE, "Paired"):
        raise Rejected("Pair the phone with Navdy Display first")

    def remember(self, device):
      if device != self.phone:
        try:
          phone_file.write_text(f"{device}\n", encoding="ascii")
        except OSError as exc:
          LOG.warning("Could not save the Navdy pairing state: %s", exc)
        self.phone = device
      self.close_window()

    def open_window(self):
      self.previous = {key: properties.Get(ADAPTER, key) for key in
                       ("Pairable", "PairableTimeout", "Discoverable", "DiscoverableTimeout")}
      properties.Set(ADAPTER, "PairableTimeout", dbus.UInt32(PAIRING_SECONDS))
      properties.Set(ADAPTER, "DiscoverableTimeout", dbus.UInt32(PAIRING_SECONDS))
      properties.Set(ADAPTER, "Pairable", dbus.Boolean(True))
      properties.Set(ADAPTER, "Discoverable", dbus.Boolean(True))
      glib.timeout_add_seconds(PAIRING_SECONDS, self.close_window)
      LOG.info("Navdy Display is available for Bluetooth pairing for %d seconds", PAIRING_SECONDS)

    def close_window(self):
      self.finish_confirmation(False)
      if self.previous:
        previous, self.previous = self.previous, {}
        for key, value in previous.items():
          with suppress(dbus.DBusException):
            properties.Set(ADAPTER, key, value)
        LOG.info("Navdy pairing window closed")
      return False

    def finish_confirmation(self, accepted):
      if self.pending is not None:
        _, _, reply, error = self.pending
        self.pending = None
        confirmation.clear_pairing_prompt()
        if accepted:
          reply()
        else:
          error(Rejected("Pairing confirmation dismissed"))

    def poll_confirmation(self, token):
      if self.pending is None or self.pending[0] != token:
        return False
      answer = confirmation.read_pairing_answer(token)
      if time.monotonic() >= self.pending[1]:
        answer = False
      if answer is None:
        return True
      self.finish_confirmation(answer)
      return False

    def close(self):
      self.close_window()
      with suppress(dbus.DBusException):
        manager.UnregisterAgent(AGENT_PATH)

    @dbus.service.method(AGENT, in_signature="", out_signature="", sender_keyword="sender")
    def Release(self, sender):
      self.require_bluez(sender)
      self.close_window()

    @dbus.service.method(AGENT, in_signature="o", out_signature="", sender_keyword="sender")
    def RequestAuthorization(self, device, sender):
      self.require_pairable(device, sender)
      raise Rejected("Pair using numeric comparison with the HDMI display")

    @dbus.service.method(AGENT, in_signature="ou", out_signature="", sender_keyword="sender", async_callbacks=("reply", "error"))
    def RequestConfirmation(self, device, passkey, reply, error, sender):
      self.require_pairable(device, sender)
      if self.pending is not None:
        raise Rejected("Another phone is awaiting confirmation")
      try:
        token, deadline = confirmation.new_pairing_prompt(passkey)
      except OSError as exc:
        raise Rejected("The cluster display is unavailable") from exc
      self.pending = token, deadline, reply, error
      glib.timeout_add(250, self.poll_confirmation, token)

    @dbus.service.method(AGENT, in_signature="os", out_signature="", sender_keyword="sender")
    def AuthorizeService(self, device, uuid, sender):
      self.require_bluez(sender)
      if uuid.lower() != NAVDY_UUID:
        raise Rejected("This agent only authorizes the Navdy service")
      self.authorize_connection(device)

    @dbus.service.method(AGENT, in_signature="", out_signature="", sender_keyword="sender")
    def Cancel(self, sender):
      self.require_bluez(sender)
      self.finish_confirmation(False)

  agent = NavdyAgent()
  confirmation.clear_pairing_prompt()
  manager.RegisterAgent(AGENT_PATH, "DisplayYesNo")
  try:
    manager.RequestDefaultAgent(AGENT_PATH)
    properties.Set(ADAPTER, "Powered", dbus.Boolean(True))
    properties.Set(ADAPTER, "Alias", "Navdy Display")
    if not objects.get(known_phone, {}).get(DEVICE, {}).get("Paired"):
      agent.open_window()
  except dbus.DBusException:
    agent.close()
    raise
  return agent

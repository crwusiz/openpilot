import unittest
from unittest.mock import patch

from openpilot.common.testing import mutable_stub
from openpilot.selfdrive.ui.mici.layouts.settings import offline_maps as maps
from openpilot.system.ui.lib.application import gui_app


class TestKoreaMapButton(unittest.TestCase):
  def setUp(self):
    self.transitions = []
    self.state = mutable_stub(started=False, is_offroad=lambda: not self.state.started, add_offroad_transition_callback=self.transitions.append)
    self.enterContext(patch.object(maps, "ui_state", self.state))
    self.enterContext(patch.object(gui_app, "texture"))
    self.enterContext(patch.object(gui_app, "font"))
    self.enterContext(patch.object(maps, "tr", side_effect=lambda text: text))
    self.clock = self.enterContext(patch.object(maps, "time")).monotonic
    self.clock.return_value = 10.
    self.job = self.enterContext(patch.object(maps, "MapJob", autospec=True)).return_value
    self.job.status.return_value = maps.MapStatus("idle", 0, "", "")
    self.button = maps.KoreaMapButton()
    self.button.show_event()
    self.button._update_state()

  def poll(self, state: str, percent: int = 0, version: str = "", error: str = "", backup: bool = False):
    self.job.status.return_value = maps.MapStatus(state, percent, version, error, backup)
    self.clock.return_value += maps.BUTTON.poll_s
    self.button._update_state()

  def test_map_details_show_attribution_without_downloading(self):
    with patch("openpilot.selfdrive.ui.mici.widgets.dialog.SettingDescriptionDialog") as dialog, patch.object(gui_app, "push_widget") as push:
      button = maps.KoreaMapButton()
      assert button._long_press_callback is not None
      button._long_press_callback()
      push.assert_called_once_with(dialog.return_value)
      details = dialog.call_args.args[1]
      for credit in ("OpenStreetMap", "ODbL", "openstreetmap.org/copyright", "Geofabrik", "BBBike"):
        self.assertIn(credit, details)
      self.job.start.assert_not_called()
      self.job.cancel.assert_not_called()

  def test_offroad_only_and_refresh_on_show(self):
    self.assertIn("Download", self.button.value)
    self.assertIn(f"{maps.DOWNLOAD.approx_mb} MB", self.button.value)
    self.state.started = True
    self.assertFalse(self.button.enabled)
    self.button._on_click()
    self.job.start.assert_not_called()
    self.state.started = False
    self.button.hide_event()
    self.job.status.return_value = maps.MapStatus("installed", 100, "2026-12-25", "")
    self.button.show_event()
    self.button._update_state()
    self.assertTrue(self.button.enabled)
    self.assertEqual(self.button.value, f"Installed • 2026-12-25\nUpdate • {maps.BUTTON.approx_size}")
    self.button._on_click()
    self.job.start.assert_called_once()
    self.poll("checking")
    self.assertEqual(self.button.value, "checking... • Cancel")
    self.poll("current", version="2026-12-25")
    self.assertEqual(self.button.value, "Up to date • 2026-12-25\nUpdate • ~254-483 MB")

  def test_backup_source_and_access_denied(self):
    self.poll("downloading", 13, backup=True)
    self.assertEqual(self.button.value, "BBBike • 13% • Cancel")
    self.poll("current", version="2026-12-21", backup=True)
    self.assertIn("Installed • 2026-12-21", self.button.value)
    self.poll("error", error="forbidden", backup=True)
    self.assertEqual(self.button.value, "HTTP 403 • Retry")

  def test_retry_after_failed_download(self):
    for error, message in (("storage", "Free up space"), ("network", "Check network"), ("invalid", "Invalid map"), ("failed", "Download failed")):
      self.poll("error", error=error)
      self.assertEqual(self.button.value, f"{message} • Retry")
    self.button._on_click()
    self.job.start.assert_called_once()
    self.poll("installed", 100, version="2026-12-26")
    self.assertIn("Installed • 2026-12-26", self.button.value)

  def test_progress_and_cancel_dashboard_job(self):
    self.poll("downloading", 25)
    self.assertEqual(self.button.value, "25% • Cancel")
    self.poll("verifying", 100)
    self.assertEqual(self.button.value, "Verifying... • Cancel")
    self.job.cancel.side_effect = lambda: setattr(self.job.status, "return_value", maps.MapStatus("cancelling", 100, "", ""))
    self.button._on_click()
    self.assertEqual(self.button.value, "Cancelling...")
    self.button._on_click()
    self.job.cancel.assert_called_once()
    self.job.start.assert_not_called()
    self.poll("error", error="cancelled")
    self.assertEqual(self.button.value, "Cancelled • Retry")

  def test_stale_button_cannot_reverse_dashboard_actions(self):
    self.job.status.return_value = maps.MapStatus("downloading", 20, "", "")
    self.button._on_click()  # Dashboard started after Download was drawn.
    self.assertEqual(self.button.value, "20% • Cancel")
    self.job.status.return_value = maps.MapStatus("installed", 100, "2026-12-26", "")
    self.button._on_click()  # Dashboard completed after Cancel was drawn.
    self.assertIn("Installed", self.button.value)
    self.job.start.assert_not_called()
    self.job.cancel.assert_not_called()

  def test_poll_only_when_visible_and_throttled(self):
    self.job.status.reset_mock()
    for _ in range(10):
      self.button._update_state()
    self.job.status.assert_not_called()
    self.button.hide_event()
    self.poll("checking")
    self.job.status.assert_not_called()
    self.button.show_event()
    self.button.set_visible(False)
    self.poll("downloading", 42)
    self.job.status.assert_not_called()
    self.button.set_visible(True)
    self.button._update_state()
    self.job.status.assert_called_once()
    self.assertEqual(self.button.value, "42% • Cancel")

  def test_onroad_does_not_cancel_dashboard_download_while_hidden(self):
    self.poll("downloading", 15)
    self.button.hide_event()
    self.state.started = True
    for callback in self.transitions:
      callback()
    self.job.cancel.assert_not_called()

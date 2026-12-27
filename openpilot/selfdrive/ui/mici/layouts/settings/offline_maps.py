import time
from dataclasses import dataclass

import raylib_nb as rl

from openpilot.selfdrive.color_support import RGBAColor
from openpilot.selfdrive.navigation.offline_download import DOWNLOAD
from openpilot.selfdrive.navigation.offline_job import MapJob, MapStatus
from openpilot.selfdrive.ui.mici.widgets.button import BigButton
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr


@dataclass(frozen=True, slots=True)
class ButtonConfig:
  poll_s: float = 0.5
  subtitle_size: int = 26
  approx_size: str = f"~{DOWNLOAD.backup_mb}-{DOWNLOAD.approx_mb} MB"
  bar_offset: int = 18
  bar_height: int = 5
  track: RGBAColor = (80, 85, 88, 255)
  progress: RGBAColor = (72, 235, 132, 255)


BUTTON = ButtonConfig()


class KoreaMapButton(BigButton):
  """Show the same download and cancellation state as the dashboard."""

  def __init__(self):
    description = tr("Download the South Korea road map while parked. Use Wi-Fi. You can leave settings during the download.")
    attribution = tr("© OpenStreetMap contributors (ODbL)")
    sources = "Geofabrik • download.geofabrik.de\nBBBike • data.bbbike.org"
    super().__init__(tr("Korea map"), description=f"{description}\n{attribution}\nopenstreetmap.org/copyright\n{sources}")
    self._sub_label.set_font_size(BUTTON.subtitle_size)
    self._job = MapJob(ui_state.is_offroad)
    self._status: MapStatus | None = None
    self._next_poll = 0.
    self.set_enabled(ui_state.is_offroad)
    self.set_click_callback(self._on_click)
    ui_state.add_offroad_transition_callback(self._on_transition)

  def show_event(self):
    super().show_event()
    self._next_poll = 0.

  def hide_event(self):
    super().hide_event()
    self._next_poll = float('inf')

  def _on_transition(self):
    if not ui_state.is_offroad():
      self._job.cancel()

  def _on_click(self):
    if not ui_state.is_offroad() or self._status is None:
      return
    # Never turn a tap on Download into Cancel (or vice versa) after a dashboard action.
    latest = self._job.status()
    if self._status.active == latest.active and 'cancelling' not in (self._status.state, latest.state):
      if latest.active:
        self._job.cancel()
      else:
        self._job.start()
    self._refresh()

  def _update_state(self):
    # The scroller only renders items in its viewport. Freeze the action while a tap is in progress.
    if self.is_visible and not self.is_pressed and time.monotonic() >= self._next_poll:
      self._refresh()

  def _refresh(self):
    self._next_poll = time.monotonic() + BUTTON.poll_s
    status = self._job.status()
    if status == self._status:
      return
    self._status = status
    if status.active:
      progress = {"checking": tr("checking..."), "verifying": tr("Verifying...")}.get(status.state, f"{status.percent}%")
      if status.backup:
        progress = f"BBBike • {progress}" if status.state == "downloading" else f"BBBike\n{progress}"
      self.set_value(tr("Cancelling...") if status.state == "cancelling" else f"{progress} • {tr('Cancel')}")
    elif status.state == "error":
      reason = {"network": tr("Check network"), "storage": tr("Free up space"), "invalid": tr("Invalid map"),
                "busy": tr("Map busy"), "forbidden": "HTTP 403", "cancelled": tr("Cancelled")}.get(status.error, tr("Download failed"))
      self.set_value(f"{reason} • {tr('Retry')}")
    elif status.version:
      label = tr("Up to date") if status.state == "current" and not status.backup else tr("Installed")
      self.set_value(f"{label} • {status.version}\n{tr('Update')} • {BUTTON.approx_size}")
    else:
      self.set_value(f"{tr('Download')} • {BUTTON.approx_size}")

  def _draw_content(self, btn_y: float):
    super()._draw_content(btn_y)
    if self._status is not None and self._status.active:
      bar = rl.Rectangle(self.rect.x + self.LABEL_HORIZONTAL_PADDING, btn_y + self.rect.height - BUTTON.bar_offset,
                         self._subtitle_width_hint(), BUTTON.bar_height)
      rl.draw_rectangle_rec(bar, rl.Color(*BUTTON.track))
      bar.width *= self._status.percent / 100
      rl.draw_rectangle_rec(bar, rl.Color(*BUTTON.progress))

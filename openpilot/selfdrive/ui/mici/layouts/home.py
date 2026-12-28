from __future__ import annotations

import datetime
import math

from openpilot.cereal import log
import raylib_nb as rl
from collections.abc import Callable
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.layouts import HBoxLayout
from openpilot.system.ui.widgets.icon_widget import IconWidget
from openpilot.system.ui.widgets.label import UnifiedLabel, gui_label
from openpilot.system.ui.lib.application import gui_app, FontWeight, MousePos, TextAlignment, TextAlignmentVertical, DEFAULT_TEXT_COLOR
from openpilot.selfdrive.ui.ui_state import ui_state, ChestnutState
from openpilot.common.version import RELEASE_BRANCHES

import time
import subprocess
import threading
import re
from pathlib import Path
from queue import SimpleQueue
from functools import partial
from dataclasses import dataclass
from openpilot.common.params import Params
from openpilot.selfdrive.ui import Colors, colors_alpha
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.lib.wifi_manager import WifiManager

HEAD_BUTTON_FONT_SIZE = 40
HOME_PADDING = 8
ALERTS_ZONE_WIDTH = 180

# wake animation: (start, duration, slide distance) in seconds and px
WAKE_TITLE = (0.0, 0.8, 44)
WAKE_VERSION = (0.2, 0.8, 22)
WAKE_ICONS_START = 0.7
WAKE_ICON_STAGGER = 0.1
WAKE_ICON_DURATION = 0.5

NetworkType = log.DeviceState.NetworkType

NETWORK_TYPES = {
  NetworkType.none: "Offline",
  NetworkType.wifi: "WiFi",
  NetworkType.cell2G: "2G",
  NetworkType.cell3G: "3G",
  NetworkType.cell4G: "LTE",
  NetworkType.cell5G: "5G",
  NetworkType.ethernet: "Ethernet",
}

@dataclass(slots=True)
class MetricData:
  label: str
  value: str
  color: rl.Color

  def update(self, label: str, value: str, color: rl.Color):
    self.label = label
    self.value = value
    self.color = color


class AlertsPill(Widget):
  ICON_OFFSET = 12
  COUNT_OFFSET = 40

  def __init__(self):
    super().__init__()
    self.set_rect(rl.Rectangle(0, 0, 104, 52))

    self._pill_bg_txt = gui_app.texture("icons_mici/alerts_pill.png", 104, 52)
    self._alert_count_callback: Callable[[], int] | None = None
    self._alert_icon_callback: Callable[[], rl.Texture | None] | None = None

  def set_alert_count_callback(self, callback: Callable[[], int] | None,
                               icon_callback: Callable[[], rl.Texture | None] | None = None):
    self._alert_count_callback = callback
    self._alert_icon_callback = icon_callback

  def _render(self, _):
    alert_count = self._alert_count_callback() if self._alert_count_callback else 0
    if alert_count > 0:
      pill_w, pill_h = self._pill_bg_txt.width, self._pill_bg_txt.height
      rl.draw_texture_ex(self._pill_bg_txt, rl.Vector2(self.rect.x, self.rect.y), 0.0, 1.0, rl.WHITE)

      warning_txt = self._alert_icon_callback() if self._alert_icon_callback else None
      if warning_txt is not None:
        scale = 36 / max(warning_txt.width, warning_txt.height)
        warn_x = self.rect.x + self.ICON_OFFSET
        warn_y = self.rect.y + (pill_h - warning_txt.height * scale) / 2
        rl.draw_texture_ex(warning_txt, rl.Vector2(warn_x, warn_y), 0.0, scale, rl.WHITE)

      count_rect = rl.Rectangle(self.rect.x + self.COUNT_OFFSET, self.rect.y, pill_w - self.COUNT_OFFSET, pill_h)
      gui_label(count_rect, str(alert_count), font_size=36,
                alignment=TextAlignment.CENTER,
                alignment_vertical=TextAlignmentVertical.MIDDLE)


class NetworkIcon(Widget):
  def __init__(self):
    super().__init__()
    self.set_rect(rl.Rectangle(0, 0, 60, 54))  # max size of all icons, plus the slash icon's offset below
    self._net_type = NetworkType.none
    self._net_strength = 0

    self._wifi_slash_txt = gui_app.texture("icons_mici/settings/network/wifi_strength_slash.png", 54, 47)
    self._wifi_none_txt = gui_app.texture("icons_mici/settings/network/wifi_strength_none.png", 54, 40)
    self._wifi_low_txt = gui_app.texture("icons_mici/settings/network/wifi_strength_low.png", 54, 40)
    self._wifi_medium_txt = gui_app.texture("icons_mici/settings/network/wifi_strength_medium.png", 54, 40)
    self._wifi_full_txt = gui_app.texture("icons_mici/settings/network/wifi_strength_full.png", 54, 40)

    self._cell_none_txt = gui_app.texture("icons_mici/settings/network/cell_strength_none.png", 60, 40)
    self._cell_low_txt = gui_app.texture("icons_mici/settings/network/cell_strength_low.png", 60, 40)
    self._cell_medium_txt = gui_app.texture("icons_mici/settings/network/cell_strength_medium.png", 60, 40)
    self._cell_high_txt = gui_app.texture("icons_mici/settings/network/cell_strength_high.png", 60, 40)
    self._cell_full_txt = gui_app.texture("icons_mici/settings/network/cell_strength_full.png", 60, 40)

  def _update_state(self):
    device_state = ui_state.sm['deviceState']
    self._net_type = device_state.networkType
    strength = device_state.networkStrength
    self._net_strength = max(0, min(5, strength.raw + 1)) if strength.raw > 0 else 0

  def _render(self, _):
    if self._net_type == NetworkType.wifi:
      draw_net_txt = {0: self._wifi_none_txt,
                      2: self._wifi_low_txt,
                      3: self._wifi_medium_txt,
                      4: self._wifi_full_txt,
                      5: self._wifi_full_txt}.get(self._net_strength, self._wifi_low_txt)
    elif self._net_type in (NetworkType.cell2G, NetworkType.cell3G, NetworkType.cell4G, NetworkType.cell5G):
      draw_net_txt = {0: self._cell_none_txt,
                      2: self._cell_low_txt,
                      3: self._cell_medium_txt,
                      4: self._cell_high_txt,
                      5: self._cell_full_txt}.get(self._net_strength, self._cell_none_txt)
    else:
      draw_net_txt = self._wifi_slash_txt

    draw_x = self._rect.x + (self._rect.width - draw_net_txt.width) / 2
    draw_y = self._rect.y + (self._rect.height - draw_net_txt.height) / 2

    if draw_net_txt == self._wifi_slash_txt:
      draw_y -= (self._wifi_slash_txt.height - self._wifi_none_txt.height) / 2

    rl.draw_texture_ex(draw_net_txt, rl.Vector2(draw_x, draw_y), 0.0, 1.0, colors_alpha(rl.WHITE, int(255 * 0.9)))


class ChestnutIcon(IconWidget):
  def __init__(self, color: str, size: tuple[int, int]):
    super().__init__("icons_mici/chestnut.png" if color == "gray" else f"icons_mici/chestnut_{color}.png", size)
    self._gpu = self._texture
    self._nav = gui_app.texture(f"icons_mici/chestnut_nav_{color}.png", *size)

  def _update_state(self):
    self._texture = self._nav if ui_state.chestnut_nav else self._gpu


class MiciHomeLayout(Widget):
  def __init__(self):
    super().__init__()
    self._on_settings_click: Callable | None = None
    self._on_alerts_click: Callable | None = None
    self._alert_count_callback: Callable[[], int] | None = None

    self._version_text = self._get_version_text()

    self._last_refresh = 0
    self._ip_address = "Offline"
    self.wifi_manager = WifiManager(active=False)

    self._settings_icon = IconWidget("icons_mici/settings.png", (48, 48), opacity=0.9)
    self._usb_icon = IconWidget("icons_mici/usb.png", (62, 40))
    self._chestnut_icon = ChestnutIcon("green", (54, 40))
    self._chestnut_loading_icon = ChestnutIcon("gray", (68, 40))
    self._chestnut_failed_icon = ChestnutIcon("orange", (68, 40))
    self._mic_icon = IconWidget("icons_mici/microphone.png", (32, 46))
    self._body_icon = IconWidget("icons_mici/body.png", (54, 37))

    self._alerts_pill = AlertsPill()

    self._status_bar_layout = HBoxLayout([
      self._settings_icon,
      NetworkIcon(),
      self._usb_icon,
      self._chestnut_icon,
      self._chestnut_loading_icon,
      self._chestnut_failed_icon,
      self._body_icon,
      self._mic_icon,
    ], spacing=16)

    self._openpilot_label = UnifiedLabel("openpilot", font_size=76, font_weight=FontWeight.DISPLAY, max_width=480, wrap_text=False)

    self._font_semi_bold = gui_app.font(FontWeight.SEMI_BOLD)

    # --- Git Pull & Commit Check Variables ---
    self._params = Params()
    self._commit_results: SimpleQueue[Callable[[], None]] = SimpleQueue()
    self._is_processing = False
    self._is_update_available = False
    self._initial_commit_check_done = False
    self._progress_frame = 0
    self._last_progress_update = 0

    self._git_pull_exit_flag = Path("/data/log/git_pull_exit_flag")
    self._commit_check_exit_flag = Path("/data/log/commit_check_exit_flag")

    self._commit_status = MetricData("UPDATE", "CHECK", Colors.WARNING)
    self._commit_btn_rect = rl.Rectangle(0, 0, 160, 64)

    serial_val = self._params.get("HardwareSerial")
    if serial_val:
      serial = serial_val.decode('utf-8') if isinstance(serial_val, bytes) else str(serial_val)
    else:
      serial = "unknown"
    self._hostname = f"comma-{serial}"

    self._wake_pending = True  # greet on boot
    self._wake_start: float | None = None

  def play_wake_animation(self):
    self._wake_pending = True

  def _wake_progress(self, start: float, duration: float) -> float:
    if self._wake_start is None:
      return 1.0
    return min(max((rl.get_time() - self._wake_start - start) / duration, 0.0), 1.0)

  @staticmethod
  def _fade_in(rect: rl.Rectangle, progress: float):
    # background is black, so fading in is drawing black over it
    if progress < 1.0:
      rl.draw_rectangle_rec(rect, rl.Color(0, 0, 0, int(255 * (1.0 - progress))))

  def _is_network_connected(self) -> bool:
    try:
      if hasattr(ui_state, 'sm') and ui_state.sm is not None:
        if 'deviceState' in ui_state.sm.data:
          return ui_state.sm['deviceState'].networkType != NetworkType.none
    except Exception:
      pass
    return False

  def _update_state(self):
    self._process_commit_results()
    self.wifi_manager.process_callbacks()

    if rl.get_time() - self._last_refresh > 5.0:
      self._version_text = self._get_version_text()
      ip = self.wifi_manager.ipv4_address
      self._ip_address = ip if ip else "Offline"
      self._last_refresh = rl.get_time()

    if self._is_network_connected() and not self._initial_commit_check_done and not self._is_processing:
      print("Network connected, starting initial commit check")
      self._initial_commit_check_done = True
      self._start_commit_check()

    self._update_progress_indicator()

  def set_callbacks(self, on_settings: Callable | None = None, on_alerts: Callable | None = None,
                    alert_count_callback: Callable[[], int] | None = None,
                    alert_icon_callback: Callable[[], rl.Texture | None] | None = None):
    self._on_settings_click = on_settings
    self._on_alerts_click = on_alerts
    self._alert_count_callback = alert_count_callback
    self._alerts_pill.set_alert_count_callback(alert_count_callback, alert_icon_callback)

  def _handle_mouse_release(self, mouse_pos: MousePos):
    point = rl.Vector2(mouse_pos.x, mouse_pos.y)
    relative_x = mouse_pos.x - self.rect.x
    has_alerts = self._alert_count_callback and self._alert_count_callback() > 0
    if rl.check_collision_point_rec(point, self._settings_icon.rect):
      if self._on_settings_click:
        self._on_settings_click()
    elif rl.check_collision_point_rec(point, self._commit_btn_rect):
      self._handle_commit_button_press()
    elif has_alerts and relative_x > self.rect.width - ALERTS_ZONE_WIDTH:
      if self._on_alerts_click:
        self._on_alerts_click()
    elif self._on_settings_click:
      self._on_settings_click()

  def _handle_commit_button_press(self):
    if self._is_processing:
      print("Script execution already in progress, ignoring click")
      self._commit_status.update("BUSY", "WAIT", Colors.WARNING)
      return

    if not self._is_network_connected():
      print("Network not connected, cannot perform git operations")
      self._commit_status.update("NO NETWORK", "OFFLINE", Colors.RED)
      return

    if self._is_update_available:
      self._start_git_pull()
    else:
      self._start_commit_check()

  def _start_git_pull(self):
    if self._is_processing:
      return

    self._is_processing = True

    def run_git_pull():
      try:
        self._git_pull_exit_flag.unlink(missing_ok=True)
        process = subprocess.Popen(["/bin/bash", "/data/openpilot/scripts/gitpull.sh"])
        start_time = time.monotonic()
        while time.monotonic() - start_time < 60:
          if self._git_pull_exit_flag.exists():
            self._commit_results.put(self._on_git_pull_finished)
            return
          if process.poll() not in (None, 0):
            self._commit_results.put(partial(self._on_git_pull_failed, "UPDATE FAILED"))
            return
          time.sleep(1)
        self._commit_results.put(partial(self._on_git_pull_failed, "TIMEOUT"))
      except Exception as e:
        print(f"Failed to start git pull: {e}")
        self._commit_results.put(partial(self._on_git_pull_failed, "FAILED TO START"))

    thread = threading.Thread(target=run_git_pull, daemon=True)
    thread.start()

  def _on_git_pull_finished(self):
    try:
      exit_code = int(self._git_pull_exit_flag.read_text().strip())
      self._git_pull_exit_flag.unlink(missing_ok=True)
      if exit_code != 0:
        self._on_git_pull_failed("UPDATE FAILED")
        return

      self._is_update_available = False
      self._is_processing = False
      self._commit_status.update("UPDATE", "COMPLETE", rl.WHITE)
    except Exception as e:
      print(f"Failed to read git pull exit code: {e}")
      self._on_git_pull_failed("FILE READ ERROR")

  def _on_git_pull_failed(self, reason: str):
    self._is_processing = False
    print(f"Git pull failed: {reason}")
    self._commit_status.update("git pull", reason, Colors.RED)

  def _start_commit_check(self):
    if self._is_processing:
      return

    self._is_processing = True

    def run_commit_check():
      try:
        self._commit_check_exit_flag.unlink(missing_ok=True)
        result = subprocess.run(["/bin/bash", "/data/openpilot/scripts/commit_compare.sh"], timeout=15, check=False)
        if result.returncode != 0:
          self._commit_results.put(partial(self._on_commit_check_failed, "CHECK FAILED"))
          return
        self._commit_results.put(self._on_commit_check_finished)
      except subprocess.TimeoutExpired:
        self._commit_results.put(partial(self._on_commit_check_failed, "TIMEOUT"))
      except Exception as e:
        print(f"Failed to start commit check: {e}")
        self._commit_results.put(partial(self._on_commit_check_failed, "FAILED TO START"))

    thread = threading.Thread(target=run_commit_check, daemon=True)
    thread.start()

  def _process_commit_results(self):
    while not self._commit_results.empty():
      self._commit_results.get_nowait()()

  def _on_commit_check_finished(self):
    try:
      exit_code_str = self._commit_check_exit_flag.read_text().strip()
      self._commit_check_exit_flag.unlink(missing_ok=True)
      exit_code = int(exit_code_str)

      if exit_code == 0:
        output = self._params.get("CommitCompare")
        self._parse_commit_compare_result(output)
      else:
        self._on_commit_check_failed("CHECK FAILED")
      self._is_processing = False
    except Exception as e:
      print(f"Failed to read commit check exit code: {e}")
      self._on_commit_check_failed("FILE READ ERROR")

  def _on_commit_check_failed(self, reason: str):
    self._is_processing = False
    self._is_update_available = False
    print(f"Commit check failed: {reason}")
    self._commit_status.update("CHECK", reason, Colors.RED)

  def _parse_commit_compare_result(self, output: str | bytes | None):
    if not output:
      self._on_commit_check_failed("EMPTY RESULT")
      return

    if isinstance(output, bytes):
      output = output.decode("utf-8", errors="replace")
    output = output.strip().strip('"')

    if " == " in output:
      parts = output.split(" == ")
      operator = "=="
    elif " != " in output:
      parts = output.split(" != ")
      operator = "!="
    else:
      self._on_commit_check_failed("PARSE ERROR")
      return

    if len(parts) != 2:
      self._on_commit_check_failed("INVALID FORMAT")
      return

    local_commit = parts[0].strip().strip('"')
    remote_commit = parts[1].strip().strip('"')

    if (not all(re.fullmatch(r"[0-9a-f]{7,40}", commit) for commit in (local_commit, remote_commit)) or
        (local_commit == remote_commit) != (operator == "==")):
      self._on_commit_check_failed("INVALID RESULT")
      return

    if operator == "==":
      self._commit_status.update("UP TO DATE", local_commit[:7], Colors.LIME)
      self._is_update_available = False
    else:
      self._commit_status.update(local_commit[:7], remote_commit[:7], Colors.RED)
      self._is_update_available = True

  def _update_progress_indicator(self):
    if not self._is_processing:
      return

    current_time = time.monotonic()
    if current_time - self._last_progress_update >= 0.1:
      frames = "-\\|/"
      spinner = frames[self._progress_frame]
      self._progress_frame = (self._progress_frame + 1) % len(frames)
      self._last_progress_update = current_time

      action_text = "git pull" if self._is_update_available else "check"
      self._commit_status.update(action_text, "progress " + spinner, Colors.WARNING)

  def _get_version_text(self) -> tuple[str, str, str, str] | None:
    version = ui_state.params.get("Version")
    branch = ui_state.params.get("GitBranch")
    commit = ui_state.params.get("GitCommit")

    if not all((version, branch, commit)):
      return None

    commit_date_raw = ui_state.params.get("GitCommitDate")
    try:
      unix_ts = int(commit_date_raw.strip("'").split()[0])
      date_str = datetime.datetime.fromtimestamp(unix_ts).strftime("%Y/%m/%d")
    except (ValueError, IndexError, TypeError, AttributeError):
      date_str = ""

    return version, branch, commit[:7], date_str

  def _draw_commit_button(self, start_x: float):
    btn_height = 64

    right_edge = self.rect.x + self.rect.width - HOME_PADDING
    self._commit_btn_rect.width = max(140, min(180, right_edge - start_x - 12))
    self._commit_btn_rect.x = right_edge - self._commit_btn_rect.width
    self._commit_btn_rect.y = self.rect.y + self.rect.height - btn_height - HOME_PADDING

    edge_rect = rl.Rectangle(self._commit_btn_rect.x + 4, self._commit_btn_rect.y + 4, 100, btn_height - 8)
    rl.begin_scissor_mode(int(self._commit_btn_rect.x + 4), int(self._commit_btn_rect.y), 18, int(btn_height))
    rl.draw_rectangle_rounded(edge_rect, 0.3, 10, self._commit_status.color)
    rl.end_scissor_mode()

    rl.draw_rectangle_rounded_lines_ex(self._commit_btn_rect, 0.3, 10, 2, colors_alpha(rl.WHITE, 85))

    font_size = 20
    labels = [self._commit_status.label, self._commit_status.value]
    total_text_height = len(labels) * font_size
    text_y = self._commit_btn_rect.y + (btn_height - total_text_height) / 2

    for text in labels:
      text_size = measure_text_cached(self._font_semi_bold, text, font_size)
      text_pos = rl.Vector2(
        self._commit_btn_rect.x + 22 + (self._commit_btn_rect.width - 22 - text_size.x) / 2,
        text_y
      )
      rl.draw_text_ex(self._font_semi_bold, text, text_pos, font_size, 0, rl.WHITE)
      text_y += font_size + 2

  def _render(self, _):
    # start once home is actually on screen, e.g. after swiping past boot alerts
    if self._wake_pending and abs(self.rect.x) < self.rect.width / 2:
      self._wake_pending = False
      self._wake_start = rl.get_time()

    # TODO: why is there extra space here to get it to be flush?
    text_pos = rl.Vector2(self.rect.x - 2 + HOME_PADDING, self.rect.y - 16)
    title_progress = self._wake_progress(*WAKE_TITLE[:2])
    title_y = text_pos.y + WAKE_TITLE[2] * (1.0 - title_progress) ** 3
    self._openpilot_label.set_position(text_pos.x, title_y)
    self._openpilot_label.set_text_color(colors_alpha(DEFAULT_TEXT_COLOR, int(DEFAULT_TEXT_COLOR.a * title_progress)))
    self._openpilot_label.render()

    openpilot_font = gui_app.font(FontWeight.DISPLAY)
    openpilot_text_size = measure_text_cached(openpilot_font, "openpilot", 76)
    openpilot_end_x = text_pos.x + openpilot_text_size.x

    if self._version_text is not None:
      release_branch = self._version_text[1] in RELEASE_BRANCHES
      version_progress = self._wake_progress(*WAKE_VERSION[:2])
      version_offset = WAKE_VERSION[2] * (1.0 - version_progress) ** 3
      version_alpha = int(255 * version_progress)

      branch_name = "release" if release_branch else self._version_text[1]

      font_size = 30
      version_text = f"v{self._version_text[0]}"
      rl.draw_text_ex(self._font_semi_bold, version_text, rl.Vector2(openpilot_end_x + 12, title_y + 32),
                      font_size + 8, 0, colors_alpha(rl.WHITE, int(255 * title_progress)))

      line2_text = f"{self._version_text[3]}   {branch_name}"
      line2_size = measure_text_cached(self._font_semi_bold, line2_text, font_size)
      line2_y = text_pos.y + openpilot_text_size.y + 5 + version_offset
      rl.draw_text_ex(self._font_semi_bold, line2_text, rl.Vector2(text_pos.x + 8, line2_y),
                      font_size, 0, colors_alpha(Colors.GRAY, version_alpha))

      line3_y = line2_y + line2_size.y + 5
      ip_color = Colors.LIME if self._ip_address != "Offline" else Colors.GRAY
      rl.draw_text_ex(self._font_semi_bold, self._ip_address, rl.Vector2(text_pos.x + 8, line3_y),
                      font_size, 0, colors_alpha(ip_color, version_alpha))

      ip_size = measure_text_cached(self._font_semi_bold, self._ip_address, font_size)
      hostname_text = f" [{self._hostname}]"
      rl.draw_text_ex(self._font_semi_bold, hostname_text, rl.Vector2(text_pos.x + 8 + ip_size.x, line3_y),
                      font_size, 0, colors_alpha(rl.WHITE, version_alpha))

    # ***** Center-aligned bottom section icons *****
    usb_connected = ui_state.usb_connected
    usb_unknown = ui_state.usb_unknown
    chestnut_state = ui_state.chestnut_state
    chestnut_failed = chestnut_state in (ChestnutState.UNCOMPILED, ChestnutState.FAILED)
    self._usb_icon.set_visible(usb_connected and usb_unknown and not chestnut_failed)
    self._chestnut_icon.set_visible(not usb_unknown and chestnut_state not in
                                    (ChestnutState.LOADING, ChestnutState.UNCOMPILED, ChestnutState.FAILED) and
                                    (usb_connected or chestnut_state in (ChestnutState.READY, ChestnutState.ACTIVE)))
    self._chestnut_loading_icon.set_visible(not usb_unknown and chestnut_state == ChestnutState.LOADING)
    self._chestnut_loading_icon.set_opacity(0.35 + 0.65 * (0.5 - 0.5 * math.cos(rl.get_time() * 6.0)))
    self._chestnut_failed_icon.set_visible(chestnut_failed)
    self._mic_icon.set_visible(ui_state.recording_audio)
    self._body_icon.set_visible(bool(ui_state.is_body))

    footer_rect = rl.Rectangle(self.rect.x + HOME_PADDING, self.rect.y + self.rect.height - 56, self.rect.width - HOME_PADDING, 56)
    self._status_bar_layout.render(footer_rect)

    self._draw_commit_button(openpilot_end_x)

    pill_x = self.rect.x + self.rect.width - self._alerts_pill.rect.width - HOME_PADDING
    pill_y = self._commit_btn_rect.y - self._alerts_pill.rect.height - 8

    self._alerts_pill.set_position(pill_x, pill_y)
    self._alerts_pill.render()

    # status icons and the update button fade in one after another, alerts pill last
    if self._wake_start is not None:
      icons = [w.rect for w in self._status_bar_layout.widgets if w.is_visible] + [self._commit_btn_rect, self._alerts_pill.rect]
      for i, rect in enumerate(icons):
        self._fade_in(rect, self._wake_progress(WAKE_ICONS_START + i * WAKE_ICON_STAGGER, WAKE_ICON_DURATION))
      if self._wake_progress(WAKE_ICONS_START + len(icons) * WAKE_ICON_STAGGER, WAKE_ICON_DURATION) >= 1.0:
        self._wake_start = None

import subprocess

from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.selfdrive.ui.mici.widgets.button import BigParamControl
from openpilot.system.ui.lib.application import gui_app
from openpilot.selfdrive.ui.layouts.settings.common import NAVIGATION_TOGGLES, restart_needed_callback
from openpilot.selfdrive.ui.mici.layouts.settings.offline_maps import KoreaMapButton
from openpilot.selfdrive.ui.ui_state import ui_state

def execute_script(script_path: str, *args) -> int:
  try:
    cmd = [script_path] + list(args)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return result.returncode
  except Exception as e:
    print(f"Error executing script: {e}")
    return 1

class CommunityLayoutMici(NavScroller):
  def __init__(self):
    super().__init__()
    pcm_cruise = BigParamControl("Pcm Cruise", "PcmCruiseEnable", toggle_callback=restart_needed_callback)
    cruise_state_control = BigParamControl("Cruise State Controls", "CruiseStateControl", toggle_callback=restart_needed_callback)
    is_hda2 = BigParamControl("CANFD Car HDA2", "IsHda2", toggle_callback=restart_needed_callback)
    camera_scc = BigParamControl("CameraSCC (LongControl)", "CameraSccEnable", toggle_callback=restart_needed_callback)
    canfd_blinkers = BigParamControl("CAN-FD SPAS Blinkers", "CanfdBlinkerControl", toggle_callback=restart_needed_callback)
    canfd_sync = BigParamControl("Panda SPAS Sync (Experimental)", "CanfdBlinkerSync", toggle_callback=restart_needed_callback)
    navigation_toggles = {key: BigParamControl(title, key, description=description) for key, title, description in NAVIGATION_TOGGLES}
    radar_track = BigParamControl("Radar Track", "RadarTrackEnable", toggle_callback=restart_needed_callback)
    driver_cam_missing = BigParamControl("Driver Camera Hardware Missing", "CabinCameraHardwareMissing", toggle_callback=restart_needed_callback)
    prebuilt_enable = BigParamControl("Prebuilt Enable", "PrebuiltEnable", toggle_callback=restart_needed_callback)

    self._scroller.add_widgets([
      pcm_cruise,
      cruise_state_control,
      is_hda2,
      camera_scc,
      canfd_blinkers,
      canfd_sync,
      *navigation_toggles.values(),
      KoreaMapButton(),
      radar_track,
      driver_cam_missing,
      prebuilt_enable,
    ])

    # Toggle lists
    self._refresh_toggles: tuple[tuple[str, BigParamControl], ...] = (
      ("PcmCruiseEnable", pcm_cruise),
      ("CruiseStateControl", cruise_state_control),
      ("IsHda2", is_hda2),
      ("CameraSccEnable", camera_scc),
      ("CanfdBlinkerControl", canfd_blinkers),
      ("CanfdBlinkerSync", canfd_sync),
      *navigation_toggles.items(),
      ("RadarTrackEnable", radar_track),
      ("CabinCameraHardwareMissing", driver_cam_missing),
      ("PrebuiltEnable", prebuilt_enable),
    )

    if ui_state.params.get_bool("ShowDebugInfo"):
      gui_app.set_show_touches(True)
      gui_app.set_show_fps(True)

    ui_state.add_engaged_transition_callback(self._update_toggles)

  def show_event(self):
    super().show_event()
    self._update_toggles()

  def _update_toggles(self):
    ui_state.update_params()

    # Refresh toggles from params to mirror external changes
    for key, item in self._refresh_toggles:
      item.set_checked(ui_state.params.get_bool(key))

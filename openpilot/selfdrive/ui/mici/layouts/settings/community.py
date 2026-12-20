import subprocess

from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.selfdrive.ui.mici.widgets.button import BigParamControl
from openpilot.system.ui.lib.application import gui_app
from openpilot.selfdrive.ui.layouts.settings.common import restart_needed_callback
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
    navigation = BigParamControl("Navigation", "NavigationEnabled", description="Show Navdy guidance or a destination from comma connect.")
    nav_model = BigParamControl("NOO · N16", "NavModelEnabled",
                                description="Experimental route guidance for the driving model. Requires Navigation and a prepared Chestnut N16 model.")
    atc = BigParamControl("Auto Turn Control", "AutoTurnControl",
                          description="Experimental automatic turns and right lane changes. Requires NOO, Navdy, a map and CAN-FD SPAS Blinkers. " +
                                      "Monitor traffic and be ready to steer or brake.")
    for toggle in (navigation, nav_model, atc):
      toggle.set_enabled(ui_state.is_offroad)
    radar_track = BigParamControl("Radar Track", "RadarTrackEnable", toggle_callback=restart_needed_callback)
    driver_cam_missing = BigParamControl("Driver Camera Hardware Missing", "CabinCameraHardwareMissing", toggle_callback=restart_needed_callback)
    prebuilt_enable = BigParamControl("Prebuilt Enable", "PrebuiltEnable", toggle_callback=restart_needed_callback)

    self._scroller.add_widgets([
      pcm_cruise,
      cruise_state_control,
      is_hda2,
      camera_scc,
      canfd_blinkers,
      navigation,
      nav_model,
      atc,
      radar_track,
      driver_cam_missing,
      prebuilt_enable,
    ])

    # Toggle lists
    self._refresh_toggles = (
      ("PcmCruiseEnable", pcm_cruise),
      ("CruiseStateControl", cruise_state_control),
      ("IsHda2", is_hda2),
      ("CameraSccEnable", camera_scc),
      ("CanfdBlinkerControl", canfd_blinkers),
      ("NavigationEnabled", navigation),
      ("NavModelEnabled", nav_model),
      ("AutoTurnControl", atc),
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

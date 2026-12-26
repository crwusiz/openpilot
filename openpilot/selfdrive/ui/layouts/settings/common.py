from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr_noop


NAVIGATION_TOGGLES = (
  ("NavigationEnabled", tr_noop("Navigation"), tr_noop(
    "Use Navdy or comma connect directions. At boot, build N16 from the bundled ONNX when needed. Requires Chestnut."
  )),
  ("NavModelEnabled", tr_noop("NOO · N16"), tr_noop(
    "Experimental route input to N16. Requires Navigation and a loaded model. Turning off stops route input and ATC."
  )),
  ("AutoTurnControl", tr_noop("Auto Turn Control"), tr_noop(
    "Experimental turns and right lane changes. Requires NOO, Navdy, a map and CAN-FD SPAS Blinkers. Applies immediately. Be ready to steer or brake."
  )),
)


def restart_needed_callback(_=None):
  ui_state.params.put_bool("OnroadCycleRequested", True)

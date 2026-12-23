from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr_noop


NAVIGATION_TOGGLES = (
  ("NavigationEnabled", tr_noop("Navigation"), tr_noop("Use Navdy guidance or a destination from comma connect.")),
  ("NavModelEnabled", tr_noop("NOO · N16"), tr_noop(
    "Experimental route input for N16. Requires Navigation and a prepared Chestnut. Changes apply immediately. N16 keeps running when off."
  )),
  ("AutoTurnControl", tr_noop("Auto Turn Control"), tr_noop(
    "Experimental turns and right lane changes. Requires NOO, Navdy, a map and CAN-FD SPAS Blinkers. Applies immediately. Be ready to steer or brake."
  )),
)


def restart_needed_callback(_=None):
  ui_state.params.put_bool("OnroadCycleRequested", True)

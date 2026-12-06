import raylib_nb as rl

from openpilot.selfdrive.hud_render_support import navi_tbt_status_text
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.text_measure import measure_text_cached


def draw_navi_tbt_status(area: rl.Rectangle, *, left_aligned: bool = False) -> None:
  sm = ui_state.sm
  if not sm.seen["naviTbt"] or area.width <= 20:
    return
  navi = sm["naviTbt"]
  text = navi_tbt_status_text(connected=sm.alive["naviTbt"] and sm.valid["naviTbt"] and navi.connected,
                              active=navi.active, guidance_valid=navi.guidanceValid, guidance_seen=navi.guidanceAge >= 0,
                              turn_type=navi.turnType, distance=navi.distance, route_points=navi.routePoints)
  font = gui_app.font(FontWeight.MEDIUM)
  size = 16
  width = measure_text_cached(font, text, size).x
  if width + 16 > area.width:
    size = int(size * (area.width - 16) / max(width, 1))
    if size < 11:
      return
    width = measure_text_cached(font, text, size).x

  box_width = width + 16
  x = area.x if left_aligned else area.x + (area.width - box_width) / 2
  box = rl.Rectangle(x, area.y + (area.height - size - 8) / 2, box_width, size + 8)
  rl.draw_rectangle_rounded(box, 0.3, 6, rl.Color(10, 17, 30, 220))
  rl.draw_text_ex(font, text, rl.Vector2(box.x + 8, box.y + 4), size, 0, rl.WHITE)

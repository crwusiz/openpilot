import time
from dataclasses import dataclass
from importlib.resources import as_file

import numpy as np
import raylib_nb as rl

from openpilot.selfdrive.color_support import RGBAColor
from openpilot.selfdrive.navigation import FRAME
from openpilot.selfdrive.navigation.helpers import latest_gps_source
from openpilot.selfdrive.navigation.offline_display import DISPLAY, DisplayMapClient
from openpilot.selfdrive.navigation.offline_map import MapLabels
from openpilot.selfdrive.navigation.offline_render import INK
from openpilot.selfdrive.navigation.renderer import VIEW
from openpilot.selfdrive.ui.onroad.nav_guidance import GUIDANCE, Guidance, Turn, format_distance, get_guidance, trip_summary
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import FONT_DIR, NOTO_FONTS, FontWeight, TextAlignment, TextAlignmentVertical, gui_app
from openpilot.system.ui.lib.multilang import multilang, tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.label import gui_label


PANEL_WIDTH = 261


@dataclass(frozen=True, slots=True)
class LayoutConfig:
  height: int = 240
  next_width: int = 86
  marker_margin: int = 28
  header_height: int = 72
  trip_height: int = 56
  next_height: int = 68
  max_caption_glyphs: int = 96


LAYOUT = LayoutConfig()
BACKGROUND = rl.Color(10, 19, 27, 255)
HEADER = rl.Color(15, 52, 57, 255)
ACCENT = rl.Color(115, 242, 183, 255)
MUTED = rl.Color(173, 197, 210, 255)


@dataclass(frozen=True, slots=True)
class ThemeConfig:
  day_above: float = 45.
  night_below: float = 25.
  delay_s: float = 1.5


THEME = ThemeConfig()


@dataclass(frozen=True, slots=True)
class MapCreditConfig:
  text: str = '© OpenStreetMap'
  size: int = 8
  right: int = 8
  bottom: int = 3
  duration_s: float = 5.
  day: RGBAColor = (244, 249, 255, 235)
  night: RGBAColor = (240, 247, 252, 210)


MAP_CREDIT = MapCreditConfig()
# Both ambient-light profiles use a dark base. Increase road contrast in sunlight without changing N16 pixels.
PALETTE = np.zeros((2, 16, 3), dtype=np.uint16)
for index, pair in {
  INK.ground: ('101b27', '182b3b'), INK.green: ('183e38', '205346'), INK.water: ('123d60', '11547f'),
  INK.building: ('1e2e3e', '2a4053'), INK.stream: ('236293', '3288bc'), INK.edge: ('07111d', '091723'),
  INK.tunnel: ('394554', '475967'), INK.service: ('425669', '5c7487'), INK.street: ('6b8196', '8ba6ba'),
  INK.ramp: ('b79c71', 'dabc83'), INK.secondary: ('a1b2bc', 'bfd1da'), INK.primary: ('dbb967', 'ffda78'),
  INK.trunk: ('e89c48', 'ffb450'), INK.motorway: ('f18051', 'ff8852'),
  INK.route_edge: ('03271f', '002d28'), INK.route: ('46efb1', '53ffc2'),
}.items():
  PALETTE[:, index] = [list(bytes.fromhex(color)) for color in pair]
# Each byte encodes a pair of 4-bit samples. Blend the palette once, outside the render loop.
MAP_COLORS = ((PALETTE[:, :, None] + PALETTE[:, None, :]) // 2).astype(np.uint8).reshape(2, 256, 3)


def _model_status() -> str:
  sm = ui_state.sm
  meta = sm['modelV2'].meta
  if sm.alive['modelV2'] and sm.valid['modelV2'] and meta.navModel:
    return 'ATC' if meta.atcDirection.raw else 'NOO' if meta.navCommand or meta.navMapValid else 'N16'
  return 'NOO off' if ui_state.nav_model_enabled else ''


class NavigationPanel(Widget):
  """Turn instructions and a locally rendered road map, independent of the model's map input."""
  pixel_density = 1
  caption_size = 36

  def __init__(self):
    super().__init__()
    self._client = DisplayMapClient()
    self._frame_time = 0.0
    self._route_id = 0
    self._credit_route_id: int | None = None
    self._credit_until = 0.
    self._texture = None
    self._labels = MapLabels()
    self._fonts: dict[str, tuple[str, set[int], rl.Font]] = {}
    self._day: bool | None = None
    self._theme_since = 0.

  def _daylight(self, light: float, now: float) -> bool:
    # Use the same camera exposure as display brightness. Ignore brief shadows and sensor dropouts.
    if self._day is None:
      if light >= 0:
        self._day = light >= THEME.day_above
    elif light < 0 or (light > THEME.night_below if self._day else light < THEME.day_above):
      self._theme_since = 0.
    elif not self._theme_since:
      self._theme_since = now
    elif now - self._theme_since >= THEME.delay_s:
      self._day = not self._day
      self._theme_since = 0.
    return bool(self._day)

  def _update_state(self):
    if not self.routing:
      self._route_id = 0
      return
    frame = self._client.poll()
    if frame is None:
      return
    self._route_id, self._frame_time, data, self._labels = frame
    if not self._route_id or len(data) != FRAME.pixels:
      self._route_id = 0
      return
    if self._texture is None:
      self._texture = rl.load_texture_from_image(rl.Image(None, FRAME.size, FRAME.size, 1, rl.PixelFormat.PIXELFORMAT_UNCOMPRESSED_R8G8B8))
      rl.set_texture_filter(self._texture, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)
    day = self._daylight(ui_state.light_sensor, time.monotonic())
    rl.update_texture(self._texture, MAP_COLORS[int(day), np.frombuffer(data, dtype=np.uint8)])

  @property
  def routing(self):
    sm = ui_state.sm
    return sm.valid['navInstruction'] and 0 <= time.monotonic_ns() - sm.logMonoTime['navInstruction'] < GUIDANCE.max_age_s * 1e9

  def update_active(self) -> bool:
    active = ui_state.navigation_enabled and (ui_state.nav_destination_set or self.routing)
    if not active:
      self._credit_route_id = None
    return active

  @property
  def map_ready(self) -> bool:
    return (self.routing and self._texture is not None and self._route_id != 0 and self._route_id == ui_state.sm['navInstruction'].routeId
            and 0 <= time.monotonic() - self._frame_time < DISPLAY.max_age_s)

  def _draw_map(self, rect: rl.Rectangle):
    if self._texture is None:
      return
    # Center the route horizontally with the car near the bottom edge.
    scale = max(rect.width, rect.height) / FRAME.size
    width, height = rect.width / scale, rect.height / scale
    top = min(FRAME.size - height, max(0, VIEW.ego[1] - (rect.height - LAYOUT.marker_margin) / scale))
    source = rl.Rectangle((FRAME.size - width) / 2, top, width, height)
    rl.draw_texture_pro(self._texture, source, rect, rl.Vector2(0, 0), 0, rl.WHITE)
    if self._labels.junction or self._labels.exit_ref:
      self._draw_junction(rect, source, scale)
    # Start on the first visible map for this route. Tile and GPS updates keep the same deadline.
    now = time.monotonic()
    if self._credit_route_id != self._route_id:
      self._credit_route_id = self._route_id
      self._credit_until = now + MAP_CREDIT.duration_s
    if now < self._credit_until:
      credit = rl.Rectangle(rect.x, rect.y, rect.width - MAP_CREDIT.right, rect.height - MAP_CREDIT.bottom)
      credit_color = MAP_CREDIT.day if self._day else MAP_CREDIT.night
      gui_label(credit, MAP_CREDIT.text, MAP_CREDIT.size, rl.Color(*credit_color),
                FontWeight.MEDIUM, TextAlignment.RIGHT, TextAlignmentVertical.BOTTOM, elide_right=False)
    # Keep the vehicle marker the same size at every zoom level.
    cx, cy = rect.x + rect.width / 2, rect.y + (VIEW.ego[1] - top) * scale
    for size, color in ((12, rl.WHITE), (8, rl.Color(25, 126, 240, 255))):
      points = [rl.Vector2(cx + dx * size, cy + dy * size) for dx, dy in ((0, -1.2), (-1, 0.9), (0, 0.45), (1, 0.9))]
      rl.draw_triangle_fan(points, len(points), color)

  def _draw_junction(self, rect: rl.Rectangle, source: rl.Rectangle, scale: float):
    x = (self._labels.x - source.x) * scale
    y = (self._labels.y - source.y) * scale
    if not (4 <= x <= rect.width - 4 and 3 <= y <= rect.height - LAYOUT.marker_margin - 13):
      return
    # Keep the center clear. A junction on a nearly straight route should not
    # alternate between the two sides as the heading changes by a few degrees.
    name, number = self._labels.junction, self._labels.exit_ref
    width = min(105., rect.width / 2 - 9)
    number_width = min(width - 6, max(20, 7 + 8 * len(number))) if number else 0
    stacked = bool(name and number and measure_text_cached(self._title_font(name, 'junction'), name, 15).x + number_width + 8 > width)
    height = 42 if stacked else 24
    left = 4 if x <= rect.width * .6 else rect.width - width - 4
    top = max(4., min(y - height - 5, rect.height - height - 32))
    badge = rl.Rectangle(rect.x + left, rect.y + top, width, height)
    anchor = rl.Vector2(rect.x + x, rect.y + y)
    sign = rl.Color(7, 93, 80, 255)
    rl.draw_line_ex(anchor, rl.Vector2(badge.x + width / 2, badge.y + height / 2), 2, sign)
    rl.draw_circle_v(anchor, 4, rl.WHITE)
    rl.draw_circle_v(anchor, 2.5, sign)
    rl.draw_rectangle_rounded(badge, .32, 5, sign)
    if number:
      offset = (width - number_width) / 2 if stacked or not name else 3
      code = rl.Rectangle(badge.x + offset, badge.y + height - 21, number_width, 18)
      rl.draw_rectangle_rounded(code, .32, 4, rl.WHITE)
      self._value(code, number, 14, sign)
    if name:
      inset = number_width + 4 if number and not stacked else 2
      title = rl.Rectangle(badge.x + inset, badge.y, width - inset - 2, 21 if stacked else height)
      self._draw_title(title, name, 15, rl.WHITE, 'junction')

  def _glyph_font(self, language: str, text: str, slot: str, pixels: int) -> rl.Font:
    codes = set(map(ord, text + '.? '))
    if previous := self._fonts.get(slot):
      previous_language, cached, font = previous
      if previous_language == language:
        if codes <= cached:
          return font
        # A road can briefly disappear at a junction. Keep its glyphs without growing an unbounded atlas.
        if len(codes | cached) <= LAYOUT.max_caption_glyphs:
          codes |= cached
      rl.unload_font(font)
    with as_file(FONT_DIR.joinpath(NOTO_FONTS[language])) as path:
      font = rl.load_font_ex(path.as_posix(), pixels, sorted(codes), len(codes))
    rl.set_texture_filter(font.texture, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)
    self._fonts[slot] = language, codes, font
    return font

  def _title_font(self, title: str, slot: str) -> rl.Font:
    # Road names can contain characters outside the translated UI's glyph set.
    # Keep a separate small glyph atlas for each visible caption, independent of the UI language.
    language = 'ko' if any('가' <= c <= '힣' for c in title) else multilang.language
    if (title.isascii() and self.pixel_density == 1) or language not in NOTO_FONTS:
      return gui_app.font(FontWeight.MEDIUM)
    return self._glyph_font(language, title, slot, self.caption_size)

  def _value_font(self, text: str) -> rl.Font:
    return gui_app.font(FontWeight.BOLD)

  def _value(self, rect: rl.Rectangle, text: str, size: int, color=rl.WHITE):
    """Keep the unit visible even on long distances."""
    font = self._value_font(text)
    width = measure_text_cached(font, text, size).x
    if width > rect.width:
      size = max(12, int(size * rect.width / width))
    gui_label(rect, text, size, color, FontWeight.BOLD, TextAlignment.CENTER, font=font)

  def _draw_title(self, rect: rl.Rectangle, title: str, size: int, color=ACCENT, slot: str = 'guide'):
    gui_label(rect, title, size, color, FontWeight.MEDIUM, TextAlignment.CENTER, font=self._title_font(title, slot))

  def _draw_road(self, rect: rl.Rectangle):
    road, ref = self._labels.road, self._labels.ref
    size = 18
    title_width = 0.
    shield = max(28, min(55, 11 + len(ref) * 9)) if ref else 0
    gap = 6 if ref and road else 0
    if road:
      font = self._title_font(road, 'guide')
      available = rect.width - shield - gap
      measured = measure_text_cached(font, road, size).x
      if measured > available:
        size = max(14, int(size * available / measured))
      title_width = min(available, measure_text_cached(font, road, size).x + 2)
    left = rect.x + (rect.width - shield - gap - title_width) / 2
    if ref:
      badge = rl.Rectangle(left, rect.y + (rect.height - 20) / 2, shield, 20)
      rl.draw_rectangle_rounded(badge, .65, 6, rl.Color(29, 105, 179, 255))
      self._value(badge, ref, 16)
    if road:
      self._draw_title(rl.Rectangle(left + shield + gap, rect.y, title_width, rect.height), road, size)

  def _draw_symbol(self, symbol: str | None, x: float, y: float, size: int):
    if symbol and not symbol.endswith('.png'):
      self._value(rl.Rectangle(x - size / 2, y - size / 2, size, size), symbol, size // 3)
      return
    # Request a sharp texture for each screen while retaining the same logical size.
    pixels = size * self.pixel_density
    texture = gui_app.texture(symbol or 'icons/map.png', pixels, pixels)
    scale = 1 / self.pixel_density
    origin = rl.Vector2(x - texture.width * scale / 2, y - texture.height * scale / 2)
    rl.draw_texture_ex(texture, origin, 0, scale, rl.WHITE if symbol else MUTED)

  def _draw_current(self, rect: rl.Rectangle, guide: Guidance, compact: bool):
    x, y, w, h = rect.x, rect.y, rect.width, rect.height
    rl.draw_rectangle_rec(rect, HEADER)
    size = 64 if compact else 92
    self._draw_symbol(guide.current.symbol if guide.current else None, x + size / 2 + 10, y + h / 2, size)
    left, width = x + size + 16, w - size - 26
    external = ui_state.sm['navInstruction'].external
    show_road = compact and (external or not guide.title) and bool(self._labels.road or self._labels.ref)
    if guide.current is None and show_road:
      self._draw_road(rl.Rectangle(left, y, width, h))
      return
    if guide.current is None:
      self._draw_title(rl.Rectangle(left, y, width, h), guide.title or tr("Navigation"), 23)
      return
    title = guide.title if not compact or not external else ''
    if show_road:
      self._draw_road(rl.Rectangle(left, y + 3, width, 22))
    elif title:
      top = y + h / 2 - (34 if compact else 28)
      self._draw_title(rl.Rectangle(left, top, width, 22), title, 18)
    distance = format_distance(guide.current.distance, ui_state.is_metric)
    offset = (10 if compact else 16) if title or show_road else 0
    self._value(rl.Rectangle(left, y + offset, width, h), distance, 40 if compact and offset else 50)

  def _draw_following(self, rect: rl.Rectangle, turn: Turn, compact: bool):
    x, y, w, h = rect.x, rect.y, rect.width, rect.height
    naver = ui_state.sm['navInstruction'].external and ui_state.sm['naviTbt'].naviType == 1
    distance = format_distance(turn.distance, ui_state.is_metric, naver_leg=naver)
    if compact:
      self._value(rl.Rectangle(x, y + 5, w, 22), tr("Then"), 16, MUTED)
      self._draw_symbol(turn.symbol, x + w / 2, y + h / 2 - 2, 46)
      self._value(rl.Rectangle(x + 3, y + h - 35, w - 6, 28), distance, 22)
    else:
      self._draw_symbol(turn.symbol, x + 56, y + h / 2, 50)
      self._value(rl.Rectangle(x + 96, y, 47, h), tr("Then"), 18, MUTED)
      self._value(rl.Rectangle(x + 148, y, w - 158, h), distance, 29)

  def _draw_trip(self, rect: rl.Rectangle, fields: list[tuple[str, str]]):
    rl.draw_rectangle_rec(rect, rl.Color(17, 32, 43, 255))
    width = rect.width / len(fields)
    for i, (label, value) in enumerate(fields):
      x, y = rect.x + width * i, rect.y
      if i:
        rl.draw_rectangle_rec(rl.Rectangle(x, y + 12, 1, rect.height - 24), rl.Color(56, 74, 86, 255))
      self._value(rl.Rectangle(x, y + 3, width, 21), label, 15, MUTED)
      self._value(rl.Rectangle(x + 4, y + 21, width - 8, 30), value, 22, ACCENT if label == tr("Arrival") else rl.WHITE)

  def _render(self, rect: rl.Rectangle):
    x, y, w, h = rect.x, rect.y, rect.width, rect.height
    rl.draw_rectangle_rec(rect, BACKGROUND)
    guide = get_guidance(ui_state.sm, time.monotonic_ns()) if self.routing else None
    if guide is None:
      self._draw_symbol(None, x + w / 2, y + h / 2 - 22, 68)
      waiting = tr("Waiting for GPS") if latest_gps_source(ui_state.sm) is None else tr("Waiting for route")
      self._value(rl.Rectangle(x + 10, y + h / 2 + 26, w - 20, 35), waiting, 23, MUTED)
      return

    fields = trip_summary(guide, ui_state.is_metric)
    if fields:
      h -= LAYOUT.trip_height
      self._draw_trip(rl.Rectangle(x, y + h, w, LAYOUT.trip_height), fields)

    show_map = bool(self.map_ready)
    header = LAYOUT.header_height if show_map else h - (LAYOUT.next_height if guide.following else 0)
    self._draw_current(rl.Rectangle(x, y, w, header), guide, show_map)
    next_width = 0
    if guide.following:
      next_width = LAYOUT.next_width if show_map else w
      self._draw_following(rl.Rectangle(x, y + header, next_width, h - header), guide.following, show_map)
    if show_map:
      self._draw_map(rl.Rectangle(x + next_width, y + header, w - next_width, h - header))
    if status := _model_status():
      # Keep the map's bottom right clear for attribution, even with a second turn on the left.
      badge_x = x + next_width + 7 if show_map else x + w - 69
      badge = rl.Rectangle(badge_x, y + h - 29 if show_map else y + 5, 62, 23)
      rl.draw_rectangle_rounded(badge, 0.5, 6, BACKGROUND)
      self._value(badge, status, 15, MUTED if status == 'NOO off' else ACCENT)

  def _unload_texture(self):
    if self._texture:
      rl.unload_texture(self._texture)
      self._texture = None

  def close(self):
    self._client.close()
    self._unload_texture()
    self._route_id = 0
    self._credit_route_id = None
    self._labels = MapLabels()
    for _, _, font in self._fonts.values():
      rl.unload_font(font)
    self._fonts.clear()

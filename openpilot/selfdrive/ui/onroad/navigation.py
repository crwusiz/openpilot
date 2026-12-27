"""Large-screen layout for the same TBT and offline map used on MICI."""
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

import raylib_nb as rl

from openpilot.selfdrive.ui.mici.onroad.navigation import LAYOUT, PANEL_WIDTH, NavigationPanel as MiciNavigationPanel
from openpilot.system.ui.lib.application import NOTO_FONTS
from openpilot.system.ui.lib.multilang import multilang, tr


@dataclass(frozen=True, slots=True)
class SplitConfig:
  panel_fraction: float = 0.5
  pixel_density: int = 4
  caption_size: int = 96
  value_size: int = 200
  value_chars: str = '0123456789.: kmift'


SPLIT = SplitConfig()


@contextmanager
def scaled_viewport(rect: rl.Rectangle, scale: float) -> Generator[rl.Rectangle, None, None]:
  """Draw in local units, preserving the application's outer scale and scissor."""
  rl.rl_push_matrix()
  try:
    rl.rl_translatef(rect.x, rect.y, 0.)
    rl.rl_scalef(scale, scale, 1.)
    yield rl.Rectangle(0, 0, rect.width / scale, rect.height / scale)
  finally:
    rl.rl_pop_matrix()


class NavigationPanel(MiciNavigationPanel):
  pixel_density = SPLIT.pixel_density
  caption_size = SPLIT.caption_size

  def __init__(self):
    super().__init__()
    self._number_chars = SPLIT.value_chars + tr("{} min").format(0) + tr("{}h {}m").format(0, 0)

  def _value_font(self, text: str) -> rl.Font:
    # The standard fallback font is 48 px. Cache one high-resolution set for changing distances and times.
    if multilang.language in NOTO_FONTS and all(c in self._number_chars for c in text):
      return self._glyph_font(multilang.language, self._number_chars, 'numbers', SPLIT.value_size)
    return super()._value_font(text)

  def _render(self, rect: rl.Rectangle):
    # Fit the panel to the actual space remaining after the border and optional sidebar.
    scale = min(rect.width / PANEL_WIDTH, rect.height / LAYOUT.height)
    with scaled_viewport(rect, scale) as panel:
      super()._render(panel)

"""The collapsed sidebar shows icons alone, so every page has a shape of its own."""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def icons():
    table = re.search(r'const navIcons:Record<string,IconName>=\{([^}]*)\}', (SRC / 'app.ts').read_text(encoding='utf-8')).group(1)
    return dict(re.findall(r"(\w+):'(\w+)'", table))


def test_every_page_in_the_sidebar_has_its_own_icon():
    nav = icons()
    assert len(set(nav.values())) == len(nav), nav


def test_pages_do_not_share_a_shape_with_the_logo_the_calendar_or_view_settings():
    icons_src = (SRC / 'icons.ts').read_text(encoding='utf-8')
    ui_block = icons_src[icons_src.index('export const ICON_PATHS={'):icons_src.index('export type IconName=')]
    nav, paths = icons(), set(re.findall(r"^  (\w+):", ui_block, re.M))
    # Home was the logo's grid, Requests a second calendar (leave) and Configuration the sliders every view's settings use.
    for page, alike in (('home', {'grid'}), ('requests', {'calendar', 'team', 'leave'}), ('configuration', {'settings', 'sliders'})):
        assert nav[page] in paths and nav[page] not in alike, (page, nav[page])

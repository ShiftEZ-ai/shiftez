"""The page is drawn before its fonts arrive (font-display: swap). The stand-ins (app.css, "Geist Fallback" and "Geist Mono
Fallback") take the same room, so nothing moves under a finger when the real ones come."""
import base64

import pytest

from .test_browser import ROOT, browser, fonts_ready, live_server, navigate, new_context, pick_view, sign_in  # noqa: F401
from .test_browser_sticky import busy_draft

pytestmark = pytest.mark.browser
DESKTOP, PHONE = {'width': 1440, 'height': 900}, {'width': 390, 'height': 844}
# The height of everything `box` holds, with the first `skip` fonts of each stack not there yet.
HEIGHT = """async (box, skip) => {
  const root = document.documentElement, was = {};
  for (const name of ['--font', '--mono']) {
    was[name] = getComputedStyle(root).getPropertyValue(name);
    if (skip) root.style.setProperty(name, was[name].split(',').slice(skip).join(','));
  }
  await document.fonts.ready;
  box.getBoundingClientRect();  // the stand-ins are asked for by this layout
  await document.fonts.ready;
  for (let i = 0; i < 4; i++) await new Promise(requestAnimationFrame);
  const height = box.scrollHeight;
  for (const name of Object.keys(was)) root.style.removeProperty(name);
  return height;
}"""


def screens(page, w):
    """Each screen's name and the box whose height is its own."""
    navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
    pick_view(page, 'Week')
    yield 'grid', page.locator('#schedule-view').first
    page.get_by_role('button', name='Add session', exact=True).first.click()
    form = page.get_by_role('region', name='Add session', exact=True)
    form.wait_for()
    yield 'form', form.locator('form')
    navigate(page, 'rules')
    yield 'rules', page.locator('#main')


@pytest.mark.parametrize('viewport', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_nothing_moves_when_the_fonts_arrive(browser, live_server, h, viewport):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport)
    try:
        moved = {}
        for name, box in screens(page, w):
            fonts_ready(page)
            moved[name] = box.evaluate(HEIGHT, 1) - box.evaluate(HEIGHT, 0)
        assert max(map(abs, moved.values())) <= 1, moved
    finally:
        context.close()


def test_letters_are_not_fitted_to_whole_pixels(browser):
    """Text four times as large is four times as wide, as in the browsers people use. Rounded letters would make every
    test of wrapping, overflow or layout measure widths that nobody sees (conftest.SHELL_ARGS)."""
    font = base64.b64encode((ROOT / 'apps/web/public/assets/fonts/GeistMono-Variable.woff2').read_bytes()).decode()
    context = new_context(browser)
    try:
        page = context.new_page()
        page.set_content('<style>@font-face{font-family:App;src:url(data:font/woff2;base64,' + font + ')}</style>'
                         '<span style="font-family:App;white-space:nowrap">Add session, Wednesday 7 October, 08:00</span>')
        small, large = (page.locator('span').evaluate("""async (n, size) => {
            await document.fonts.load('16px App'); n.style.fontSize = size + 'px'; return n.getBoundingClientRect().width; }""", size)
            for size in (11, 44))
        assert page.evaluate("document.fonts.check('16px App') && document.fonts.size") == 1
        assert abs(large - 4 * small) < 1, (small, large)
    finally:
        context.close()

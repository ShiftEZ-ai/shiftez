"""A Schedule grid is styled once when it opens: nothing that every cell inherits, and nothing on its cells, is written
again after it is shown. Counts of writes, never times. Synthetic data; real Chromium and API."""
import pytest

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_schedule import DESKTOP, october, show

pytestmark = pytest.mark.browser

# Once a grid is on screen: every variable written on (or removed from) the page's root or a grid, which every element
# below inherits, and every node of a grid whose class or tabindex changed.
WATCH = """() => {
  const seen = window.lateWrites = {shown: 0, inherited: [], cells: []};
  const inherits = style => style === document.documentElement.style
    || [...document.querySelectorAll('#main .wk-grid')].some(grid => grid.style === style);
  for (const name of ['setProperty', 'removeProperty']) {
    const plain = CSSStyleDeclaration.prototype[name];
    CSSStyleDeclaration.prototype[name] = function (key, ...rest) {
      if (seen.shown && String(key).startsWith('--') && inherits(this)) seen.inherited.push([name, key, ...rest].join(' '));
      return plain.call(this, key, ...rest);
    };
  }
  new MutationObserver(records => { for (const r of records)
    if (r.type === 'childList') seen.shown += [...r.addedNodes].filter(n => n.nodeType === 1 && (n.matches('.wk-grid') || n.querySelector('.wk-grid'))).length;
    else if (r.target.closest('.wk-grid') && r.target.isConnected && r.target.getAttribute(r.attributeName) !== r.oldValue)
      seen.cells.push(`${r.target.className} ${r.attributeName} ${r.oldValue}`);
  }).observe(document.body, {childList: true, subtree: true, attributes: true, attributeOldValue: true, attributeFilter: ['class', 'tabindex']});
}"""
FRAMES = '() => new Promise(done => { let n = 8; const next = () => n-- ? requestAnimationFrame(next) : done(); next(); })'


@pytest.mark.parametrize('route', ['week/2026-10-14', 'month/2026-10-14', 'week/2026-10-14?look=new'])
def test_a_grid_opened_again_is_not_written_after_it_is_shown(browser, live_server, h, route):
    october(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        # Opened once, so its bars and heads have been measured, then left for another page.
        show(page, f'schedule/{route}')
        page.evaluate(FRAMES)
        page.evaluate("() => { location.hash = '#home'; }")
        page.wait_for_function("() => document.querySelector('#main')?.getAttribute('data-loaded-view') === 'home'")
        page.evaluate(FRAMES)
        page.evaluate(WATCH)
        show(page, f'schedule/{route}')
        page.wait_for_function("() => document.querySelector('#main .wk-grid .rk-pinnable')")
        page.evaluate(FRAMES)
        late = page.evaluate('window.lateWrites')
        assert late == {'shown': 1, 'inherited': [], 'cells': []}, late
        assert page.locator('#main .wk-grid [tabindex="0"]').count() == 1
    finally:
        context.close()

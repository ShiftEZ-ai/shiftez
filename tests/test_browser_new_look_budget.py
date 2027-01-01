"""The new Rules page and the new Schedule's Day view within DESIGN.md's page budgets on a large department: the largest
part of the page is painted within 2.5 s of loading its address, and the first press is answered within 200 ms. Both are
the browser's own figures (largest-contentful-paint, event timing), taken five times; the middle one counts. There is no
allowance for a slow machine: the nightly report gives the machine's own speed beside a failure."""
from statistics import median

import pytest
from playwright.sync_api import expect

from .synthetic_departments import seed_synthetic
from .test_browser import PAGE_LOAD_MS, browser, live_server, reads_settled, sign_in  # noqa: F401
from .test_browser_frontend_budget import department  # noqa: F401 -- a fixture
from .test_browser_rule_catalogue import flag

pytestmark = [pytest.mark.browser, pytest.mark.wall_benchmark]
LCP_MS = 2500
INP_MS = 200
TIMES = 5

# From the first script of the page on. A press counts from the pointer to the next paint; one under 16 ms has no entry of
# its own, but the first of a page always has.
WATCH = """() => { window.__paints = []; window.__presses = [];
  const keep = (type, list, more = {}) => new PerformanceObserver(l => list.push(...l.getEntries().map(e => e.duration || e.startTime))).observe({type, buffered: true, ...more});
  keep('largest-contentful-paint', window.__paints); keep('event', window.__presses, {durationThreshold: 16}); keep('first-input', window.__presses); }"""
PAINTED = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(done))))'


def opened(page, address, content):
    """Loads the address anew, with nothing kept from the page before, and says when its largest part was painted."""
    page.goto('about:blank')
    page.goto(address, wait_until='domcontentloaded')
    expect(content).to_be_visible(timeout=PAGE_LOAD_MS)
    reads_settled(page)
    page.evaluate(PAINTED)
    paints = page.evaluate('window.__paints')
    assert paints, 'the browser reported no paint'
    return paints[-1]


def pressed(page, control, shown):
    """Presses the control, waits for what it shows, and says how long the slowest part of the press waited for a paint."""
    control.click()
    expect(shown).to_be_visible(timeout=PAGE_LOAD_MS)
    page.evaluate(PAINTED)
    presses = page.evaluate('window.__presses')
    assert presses, 'the browser reported no press'
    return max(presses)


def within_budget(record_property, page, address, content, control, shown):
    page.add_init_script(f'({WATCH})()')
    paints, presses = zip(*((opened(page, address, content), pressed(page, control, shown)) for _ in range(TIMES)))
    for name, taken in (('lcp', paints), ('inp', presses)):
        record_property(f'{name}_ms', round(median(taken)))
        record_property(f'{name}_ms_each', ' '.join(f'{ms:.0f}' for ms in taken))
    assert median(paints) < LCP_MS and median(presses) < INP_MS, (
        f'largest paint {[round(ms) for ms in paints]} (middle under {LCP_MS}), first press {[round(ms) for ms in presses]} (middle under {INP_MS})')


@pytest.mark.parametrize('size', ['l', 'xl'])
def test_the_new_rules_page_opens_and_shows_a_rule_within_its_budget(browser, live_server, h, record_property, size):  # noqa: F811
    synthetic = seed_synthetic(h, size)
    flag(h, legacy=False)
    lines = {rule['id']: len(rule['lines']) for rule in (p['definition']['rule'] for p in synthetic.snapshot()['policies'])
             if rule['kind'] == 'catalogue'}
    longest = max(lines, key=lines.get)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        item = f'.wr-item[data-rule="{longest}"]'
        record_property('lines', lines[longest])
        within_budget(record_property, page, f'{live_server}/#rules?look=new', page.locator(f'{item}:not([aria-current])'),
                      page.locator(item), page.locator(f'.wr:has({item}[aria-current=true]) .wr-rule .wr-card').first)
    finally:
        context.close()


def test_the_new_day_view_opens_and_shows_a_session_within_its_budget(browser, live_server, h, department, record_property):  # noqa: F811
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        sessions = page.locator('#schedule-view:not([data-reading]) .wl-session[data-session]')
        within_budget(record_property, page, f"{live_server}/#schedule/day/2026-10-14?edit={department['id']}&look=new", sessions.first,
                      sessions.first.locator('button').first, page.locator('.wk-panel').first)
        record_property('sessions', sessions.count())
    finally:
        context.close()

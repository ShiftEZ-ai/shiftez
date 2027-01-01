"""An earlier drawing of the new Schedule or Rules is let go, however it is left (#4993): counted, after a garbage
collection, as the drawn parts that are off the page and still in memory. Synthetic data only."""
import pytest
from playwright.sync_api import expect

from .heap_paths import detached_paths, snapshot
from .test_browser import browser, live_server, navigate, reads_settled, reconnect, sign_in, wait_until  # noqa: F401

pytestmark = pytest.mark.browser

SCHEDULE = ['week', 'rank', 'day', 'month', 'coverage', 'year', 'list']  # one built-in view for each layout but Board
RULES = ['rules', 'attention', 'table', 'map']

# Runs before the page opens its view: every listener it is given, and every drawing it shows (held weakly).
WATCH = """async () => {
  const base = document.querySelector('script[src*="start.js"]').src, {ViewStore} = await import(new URL('wb_store.js', base).href);
  const watch = window.drawings = {store: null, heard: new Map(), shown: [], seen: new WeakSet()}, {on, close} = ViewStore.prototype;
  ViewStore.prototype.on = function (f) { watch.store = this; const off = on.call(this, f); watch.heard.set(f, this); return () => { watch.heard.delete(f); off(); }; };
  ViewStore.prototype.close = function () { for (const [f, s] of watch.heard) if (s === this) watch.heard.delete(f); close.call(this); };
  const look = () => { for (const n of document.querySelectorAll('.wb-tabs, .wb-tools, .wb-panel')) if (!watch.seen.has(n)) { watch.seen.add(n); watch.shown.push(new WeakRef(n)); } };
  new MutationObserver(look).observe(document.documentElement, {childList: true, subtree: true}); look();
}"""
KEPT = """() => { const parts = drawings.shown.map(r => r.deref()).filter(Boolean);
  return {listeners: drawings.heard.size, drawn: drawings.shown.length, off: parts.filter(n => !n.isConnected).length}; }"""


def kept(page, cdp):
    reads_settled(page)
    page.clock.run_for(16000)  # the skeleton timers end by themselves (loading.ts)
    for _ in range(2):
        cdp.send('HeapProfiler.collectGarbage')
    return page.evaluate(KEPT)


def drawn_again(page, step):
    """Runs `step` and waits for the drawing it causes (full toolbar redraw or in-place schedule patch)."""
    before = page.evaluate('() => [drawings.shown.length, document.querySelector("#schedule-view")?.__drawRev || 0]')
    step()
    drawn = '([n, rev]) => drawings.shown.length > n || (document.querySelector("#schedule-view")?.__drawRev || 0) !== rev'
    # The app waits some seconds of the page's clock before it reads again: they pass here at once.
    wait_until(page, lambda: page.evaluate(drawn, before) or page.clock.run_for(1000), 'nothing was drawn again')
    reads_settled(page)


def refresh(page):
    drawn_again(page, lambda: reconnect(page))


WAYS = {'schedule': [*SCHEDULE, 'board', 'another page', 'signed in again'], 'rules': [*RULES, 'another page', 'signed in again']}


# A part starts with the way the part before it ended with, so each way is still left for the next one in the list.
@pytest.mark.parametrize('route, ways', [(route, ways[max(0, i - 1):i + 4]) for route, ways in WAYS.items() for i in range(0, len(ways), 4)],
                         ids=lambda x: x if isinstance(x, str) else ', '.join(x))
def test_an_earlier_drawing_is_let_go_however_it_is_left(browser, live_server, h, route, ways):
    from .test_browser_rule_catalogue import flag
    from .test_browser_schedule import october
    from .test_browser_session import end_sessions, identify_again
    flag(h, legacy=False)
    _, draft = october(h)
    address = f"schedule/week/2026-10-14?edit={draft['id']}" if route == 'schedule' else 'rules'
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, route='requests', todays_look=False)
    cdp = context.new_cdp_session(page)
    try:
        page.evaluate(WATCH)
        navigate(page, address)
        expect(page.locator('.wb-tools')).to_be_visible()
        held = []  # every way that kept a drawing, the first two with what holds it

        def still(what, listeners=4):
            now = kept(page, cdp)
            print(route, what, now)
            # At most the last drawing beside the one on the page: its three parts.
            if now['listeners'] != listeners or now['off'] > 3:
                held.append((what, now, detached_paths(snapshot(cdp)) if len(held) < 2 else ''))

        refresh(page)
        still('first')
        for way in ways:
            if way == 'another page':
                for _ in range(4):
                    navigate(page, 'requests')
                    navigate(page, address)
                    expect(page.locator('.wb-tools')).to_be_visible()
                still('another page and back')
                navigate(page, 'requests')
                still('another page', 1 if route == 'schedule' else 0)  # the Schedule's open view stays open for the way back
                navigate(page, address)
                expect(page.locator('.wb-tools')).to_be_visible()
            elif way == 'signed in again':
                for _ in range(2):
                    end_sessions(h, page)
                    page.evaluate("dispatchEvent(new Event('online'))")
                    shade = page.locator('dialog.login-resume')
                    expect(shade.get_by_role('status')).to_be_visible()
                    identify_again(shade, 'coordinator')[1].click()
                    expect(shade).to_have_count(0)
                    refresh(page)
                still('signed in again')
            else:
                if way == 'board':
                    drawn_again(page, lambda: page.evaluate("drawings.store.change(v => { v.layout = 'board'; })"))
                elif page.evaluate('drawings.store.meta.id') != way:
                    page.evaluate('id => drawings.store.open(id)', way)
                    expect(page.locator(f'.wb-tab[data-tab="{way}"]')).to_have_attribute('aria-selected', 'true')
                    reads_settled(page)
                for _ in range(3):
                    refresh(page)
                still(way)
        assert not held, held
    finally:
        cdp.detach()
        context.close()

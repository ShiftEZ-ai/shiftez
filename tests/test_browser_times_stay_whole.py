"""What a person must be able to read is never cut: the times of their own duties in Month, the sentence on safety rules,
Coverage's Total and how full its days are, and a name that is being saved stays inside its cell. Measured as boxes: the drawn text lies inside every box that would cut it. Synthetic people only."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, route_fetch, sign_in  # noqa: F401
from .test_browser_home_today import LONG_PERSON
from .test_browser_new_schedule_layouts import show_new
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_browser_rules_workbench import opened
from .test_browser_schedule import at

pytestmark = pytest.mark.browser

# Each drawn match of `pattern` under `root`, and whether some box around it (or the window) cuts it.
DRAWN = r"""([root, pattern]) => [...document.querySelectorAll(root)].flatMap(top => {
  const found = [], walk = document.createTreeWalker(top, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) for (const m of n.data.matchAll(new RegExp(pattern, 'g'))) {
    if (n.parentElement.closest('.sr-only')) continue;
    const range = document.createRange(); range.setStart(n, m.index); range.setEnd(n, m.index + m[0].length);
    const boxes = [...range.getClientRects()]; let cut = !boxes.length || boxes.some(b => b.left < -1 || b.right > innerWidth + 1);
    for (let p = n.parentElement; p && p !== document.body; p = p.parentElement) {
      const r = p.getBoundingClientRect(), clips = getComputedStyle(p).overflowX !== 'visible';
      if (clips || p === top) cut ||= boxes.some(b => b.left < r.left - 1 || b.right > r.right + 1 || b.bottom > r.bottom + 1);
    }
    found.push([m[0], cut]);
  }
  return found;
})"""
TIME = r'\d\d:\d\d–\d\d:\d\d'
WIDTHS = (1440, 1280)


def drawn(page, root, pattern):
    return page.evaluate(DRAWN, [root, pattern])


def test_month_shows_the_whole_times_of_ones_own_duties(browser, live_server, h):
    me, other, _ = h.seed['people']
    w = h.shift(h.workspace('October rota', '2026-10-04', '2026-10-14'), *at(4), people=[me])['workspace']
    w = h.shift(w, *at(4, '13', '17'), people=[me])['workspace']
    w = h.shift(w, *at(6), people=[me, other])['workspace']
    h.publish(w)

    def long_name(route):
        response = route_fetch(route)
        body = response.json()
        for person in body.get('people') or []:
            if person['id'] == me:
                person['display_name'] = LONG_PERSON
        route.fulfill(response=response, body=json.dumps(body))
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900}, route='inbox')
    try:
        page.route(re.compile(r'/api/catalogues'), long_name)
        page.reload()
        show_new(page, 'schedule/month/2026-10-04?look=new')
        mine = page.locator('.wl-month .wl-line.wl-you')
        expect(mine.first).to_be_visible()
        for width in (*WIDTHS, 1024):
            page.set_viewport_size({'width': width, 'height': 900})
            found = drawn(page, '.wl-month .wl-line.wl-you', TIME)
            assert sorted(t for t, _ in found) == ['08:00–12:00', '08:00–12:00', '13:00–17:00'], (width, found)
            assert not [t for t, cut in found if cut], (width, found)
    finally:
        context.close()


def test_the_safety_sentence_of_the_rules_key_is_whole(browser, live_server, h):
    flag(h, legacy=False)
    v2_rule(h, 'people_per_session', [line({'max': {'value': 4, 'level': 'mandatory'}})])  # its most is a safety number
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/people_per_session')
    try:
        words = page.locator('#main .view-legend:visible .lg-words').filter(has_text=re.compile('^Safety rule'))
        expect(words).to_have_count(1)
        for width in (*WIDTHS, 1024):
            page.set_viewport_size({'width': width, 'height': 900})
            drawn_words = words.evaluate("""n => {const r = document.createRange(); r.selectNodeContents(n);
                return {lines: new Set([...r.getClientRects()].map(b => Math.round(b.top))).size, wide: n.scrollWidth - n.clientWidth, high: n.scrollHeight - n.clientHeight};}""")
            assert drawn_words['lines'] <= 2 and drawn_words['wide'] <= 1 and drawn_words['high'] <= 1, (width, drawn_words)
        assert errors == []
    finally:
        context.close()


def test_coverage_shows_its_whole_total_beside_two_weeks(browser, live_server, h):
    me, other, _ = h.seed['people']
    w = h.shift(h.workspace('October rota', '2026-10-04', '2026-10-18'), *at(4), people=[me])['workspace']
    w = h.shift(w, *at(13), people=[other])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/coverage/2026-10-04?edit={w['id']}&look=new")
        expect(page.locator('.wl-cover thead th')).to_have_count(16)  # the duty, fourteen days, the total
        assert drawn(page, '.wl-cover .wl-cover-total', 'Total') == [['Total', False]]
        sums = drawn(page, '.wl-cover tbody tr > :last-child', r'\d+(/\d+)?')
        assert sums and not [s for s, cut in sums if cut], sums
        # No day lies half under the total: all of the two weeks fits.
        assert page.locator('.wl-cover-scroll').evaluate('n => n.scrollWidth - n.clientWidth') <= 1
    finally:
        context.close()


def test_coverage_shows_how_full_a_day_is_in_two_digits(browser, live_server, h):
    """"0/12" beside a day's problems never reads "0/1"."""
    w = h.workspace('October rota', '2026-10-04', '2026-10-18')
    for hour in range(6, 18):
        w = h.shift(w, *at(6, f'{hour:02}', f'{hour + 1:02}'), people=[])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/coverage/2026-10-04?edit={w['id']}&look=new")
        head = page.locator('.wl-cover thead .wl-dh').filter(has_text='0/12')
        expect(head).to_have_count(1)
        expect(head.locator('.wl-fix')).to_contain_text('12')
        for width in (*WIDTHS, 1024):
            page.set_viewport_size({'width': width, 'height': 900})
            assert drawn(page, '.wl-cover thead th:has(.wl-dh-fill)', r'\d+/\d+') == [['0/12', False]], width
    finally:
        context.close()


def test_a_name_that_is_being_saved_stays_inside_its_cell(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1280, 'height': 900})
    held = []
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.locator('#schedule-view .wk-grid .pchip.gap[data-shift]').first.click()
        put = page.locator('.wg-bench').get_by_role('button', name=re.compile(r'^Put .* here')).first
        expect(put).to_be_visible(timeout=30000)
        page.route('**/api/commands', lambda route: held.append(route))
        put.click()
        name = page.locator('#schedule-view .is-pending .saving-text')
        expect(name).to_be_visible()
        name.evaluate("(n, long) => { n.textContent = long; }", LONG_PERSON)
        ends = name.evaluate("n => [n, n.closest('.is-pending'), n.closest('.wk-cell')].map(e => e.getBoundingClientRect().right)")
        assert ends[0] <= ends[1] + 1 and ends[1] <= ends[2] + 1, ends
    finally:
        for route in held:
            route.abort()
        context.close()

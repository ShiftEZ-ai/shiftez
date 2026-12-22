"""Every control on Insights and Home is named by the words it shows (WCAG 2.2 SC 2.5.3 Label in Name), so a person who
speaks to the page can say what they see: the shown words, in order, are in its accessible name. Synthetic people only."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_fairness_dashboard import group_by, october, published_month, section
from .test_browser_home import PHONE, populated
from .test_browser_home_today import changed, home

pytestmark = pytest.mark.browser

# aria-hidden words still show, so they count; words in parentheses need not be said.
NAMES = r"""root => {
  const words = t => t.normalize('NFKD').replace(/\([^()]*\)/g, ' ').toLowerCase().match(/[\p{L}\p{N}]+/gu) || [];
  const seen = n => n.nodeType === 3 ? n.data + ' ' : n.nodeType !== 1 || n.matches('.sr-only,svg,[hidden]') || getComputedStyle(n).display === 'none'
    || getComputedStyle(n).visibility === 'hidden' ? ' ' : [...n.childNodes].map(seen).join('');
  const found = [...document.querySelectorAll(`${root} :is(button,a[href],[role=button])[aria-label]`)].filter(c => c.getClientRects().length);
  return {kinds: [...new Set(found.flatMap(c => [...c.classList]))], bad: found.flatMap(c => {
    const shown = words([...c.childNodes].map(seen).join('')), name = words(c.getAttribute('aria-label'));
    const within = !shown.length || name.some((_, i) => shown.every((w, j) => name[i + j] === w));
    return within ? [] : [`${c.className}: shows "${shown.join(' ')}", named "${c.getAttribute('aria-label')}"`];
  })};
}"""


def named(page, root, *kinds):
    """Every control under `root` is named by its words; `kinds`: the classes this page is here to check."""
    found = page.evaluate(NAMES, root)
    assert set(kinds) <= set(found['kinds']), (kinds, found['kinds'])
    assert not found['bad'], '\n'.join(found['bad'])


def test_fairness_rows_bars_and_key_are_named_by_what_they_show(browser, live_server, h):
    published_month(h)
    context, page = sign_in(browser, live_server, 'coordinator', route='insights/fairness', viewport={'width': 1440, 'height': 900})
    try:
        october(page)
        section(page, 'distribution')
        named(page, '.fx-page .fx-section', 'fx-load', 'fx-drow', 'lg-act', 'fx-bar-col')
        group_by(page, 'Rank')
        expect(section(page, 'distribution').locator('.fx-grow').first).to_be_visible()
        named(page, '.fx-page .fx-section', 'fx-grow')
        # What the words leave out follows them: the unit, the share and what opens.
        row = section(page, 'distribution').get_by_role('button', name=re.compile(r'^Staff 01\(test\), 3, '))
        expect(row).to_have_accessible_name(re.compile(r': 3 duties, expected [\d.]+ \(range .*\. Show sessions$'))
        navigate(page, 'insights/exports')
        expect(page.get_by_role('button', name='Open Schedule to print this rota', exact=True)).to_be_visible()
        named(page, '#main .exports-grid')
    finally:
        context.close()


def test_a_staff_members_own_figures_are_named_by_what_they_show(browser, live_server, h):
    published_month(h)
    context, page = sign_in(browser, live_server, 'staff', route='insights/fairness', viewport={'width': 1440, 'height': 900})
    try:
        october(page)
        section(page, 'distribution')
        named(page, '.fx-page .fx-section', 'fx-own', 'fx-drow')
    finally:
        context.close()


def test_homes_day_and_weeks_are_named_by_what_they_show(browser, live_server, h):
    populated(h)

    def gap(body):
        shift = max(body['shifts'], key=lambda s: s['start'])
        shift['staffing'] = {**(shift.get('staffing') or {}), 'places_open': 1}
    with home(browser, live_server, 'coordinator', {'width': 1440, 'height': 1000}, changed(gap)) as page:
        expect(page.locator('#main .home-today .rp.open')).to_be_visible()
        named(page, '#main .home-today', 'home-block', 'rp')
        page.set_viewport_size(PHONE)
        expect(page.locator('#main .home-today-list')).to_be_visible()
        named(page, '#main .home-today', 'home-today-row')
    with home(browser, live_server, 'staff', {'width': 1440, 'height': 1000}) as page:
        expect(page.locator('#main .hw-item').first).to_be_visible()
        named(page, '#main .home-weeks', 'hw-item')

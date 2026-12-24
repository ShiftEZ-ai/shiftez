"""Touch targets, names, grid structure and cards on the Schedule, Requests and People, measured in the rendered page:
where a tap really lands (never the drawn size), what a control is called against what it shows, and what a grid holds."""
import re

import pytest
from playwright.sync_api import expect

from .route_screens import PHONE_TARGETS
from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_schedule import at, checked, show

pytestmark = pytest.mark.browser
PHONE, DESKTOP = {'width': 390, 'height': 844}, {'width': 1440, 'height': 900}
VIEW = '#schedule-view'

# How far from a control's centre a tap still lands on it, for up to 12 controls of each kind.
HITS = r"""root => {
  const bad = [], seen = {};
  const own = (c, x, y) => {const t = document.elementFromPoint(x, y); return !!t && (t === c || c.contains(t));};
  for (const c of document.querySelectorAll(`${root} :is(button,[role=button],a[href])`)) {
    if (c.disabled || c.matches('.person-link,.dt-card-open') || c.closest('.sr-only,[hidden]') || !c.getClientRects().length) continue;
    const kind = String(c.className).replace(/duty-\S+/g, '').trim();
    if ((seen[kind] = (seen[kind] || 0) + 1) > 12) continue;
    c.scrollIntoView({block: 'center', inline: 'center'});
    const r = c.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
    const reach = (dx, dy) => {let n = 0; while (n < 60 && own(c, x + dx * (n + .25), y + dy * (n + .25))) n += .25; return n;};
    const w = reach(-1, 0) + reach(1, 0), h = reach(0, -1) + reach(0, 1);
    if (w < 43.5 || h < 43.5) bad.push(`${kind} "${(c.getAttribute('aria-label') || c.textContent).trim().slice(0, 50)}": ${w}x${h}`);
  }
  return {bad, kinds: Object.keys(seen)};
}"""

# WCAG 2.2 SC 2.5.3 Label in Name: the words a control shows are in its accessible name, in order. aria-hidden text
# still shows, so it counts. A grid chip's short code is left out: the key and its full name say it (DESIGN.md).
NAMES = r"""root => {
  const words = t => t.normalize('NFKD').replace(/\([^()]*\)/g, ' ').toLowerCase().match(/[\p{L}\p{N}]+/gu) || [];
  const seen = n => n.nodeType === 3 ? n.data + ' ' : n.nodeType !== 1 || n.matches('.sr-only,svg,[hidden]') || getComputedStyle(n).display === 'none'
    || getComputedStyle(n).visibility === 'hidden' ? ' ' : [...n.childNodes].map(seen).join('');
  return [...document.querySelectorAll(`${root} :is(button,a[href],[role=button])[aria-label]:not(.pg-chip,.pg-more)`)].filter(c => c.getClientRects().length).flatMap(c => {
    const shown = words([...c.childNodes].map(seen).join('')), name = words(c.getAttribute('aria-label'));
    const within = !shown.length || name.some((_, i) => shown.every((w, j) => name[i + j] === w));
    return within ? [] : [`${c.className}: shows "${shown.join(' ')}", named "${c.getAttribute('aria-label')}"`];
  });
}"""

GRIDS = r"""() => [...document.querySelectorAll('#schedule-view :is([role=grid],[role=table])')].flatMap(g => [
  ...[...g.children].filter(c => !c.matches('[role=row],[role=rowgroup],thead,tbody,tfoot,colgroup,caption')).map(c => `${g.getAttribute('aria-label')}: holds ${c.tagName} ${c.className} outside a row`),
  ...[...g.querySelectorAll('[role=rowheader][aria-level]')].map(c => 'aria-level on a row heading: ' + c.textContent),
  ...[...g.querySelectorAll('[role=separator][tabindex]')].filter(s => !(Number(s.getAttribute('aria-valuenow')) > 0)).map(s => 'no width: ' + s.getAttribute('aria-label')),
])"""


def rota(h):
    """Sun 4 Oct: two people on a morning duty of three places, one of them on an evening duty too; then a run of days
    with nothing and one more duty on Fri 9 Oct."""
    duty = h.configure('assignment_types', {'name': 'Paediatric multidisciplinary assessment', 'starts_on': '2020-01-01',
                       'definition': {'requirements': [{'minimum': 3}]}})['record']['id']
    w = h.workspace('Accessibility rota', '2026-10-04', '2026-10-11')
    w = h.shift(w, *at(4), people=h.seed['people'][:2], typ=duty)['workspace']
    w = h.shift(w, *at(4, '18', '20'), people=h.seed['people'][:1])['workspace']
    return checked(h, h.shift(w, *at(9), people=h.seed['people'][:2])['workspace'])


@pytest.mark.parametrize('view,kinds', [
    ('year', ['sd-yday']), ('month', ['ag-gap', 'ag-item']), ('people', ['wk-toggle', 'pg-chip']),
    ('timeline', ['wk-toggle', 'pg-chip']), ('coverage', ['cov-cell']), ('list', ['dt-more']),
])
def test_a_tap_lands_on_44px_of_every_schedule_control_on_a_phone(browser, live_server, h, view, kinds):
    draft = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        show(page, f"schedule/{view}/2026-10-04?edit={draft['id']}")
        found = page.evaluate(HITS, VIEW)
        assert all(any(k in x for x in found['kinds']) for k in kinds), found['kinds']  # what this view is here to measure
        assert not found['bad'], '\n'.join(found['bad'])
    finally:
        context.close()


def test_the_people_timeline_takes_a_tap_the_height_of_its_row_on_a_phone(browser, live_server, h):
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
              'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-26T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE, route='people', phone_notice=True)  # as a phone opens it
    try:
        expect(page.locator('#main .tl-one button.tl-bar').first).to_be_visible()
        found = page.evaluate(HITS, '#main .tl-one')
        assert any('tl-gtoggle' in k for k in found['kinds']) and any('tl-bar' in k for k in found['kinds']), found['kinds']
        # A stretch is as wide as its dates (a few days are narrower than 44 px); its height is the row's.
        short = [x for x in found['bad'] if 'tl-bar' not in x or float(x.rsplit('x', 1)[1]) < 43.5]
        assert not short, '\n'.join(short)
    finally:
        context.close()


def test_two_duties_on_a_phone_day_are_two_targets(browser, live_server, h):
    draft = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        show(page, f"schedule/people/2026-10-04?edit={draft['id']}")
        day = page.locator(f'{VIEW} .pg-row[data-row-person="{h.seed["people"][0]}"] .pg-cell[data-day="2026-10-04"] .pg-chip')
        expect(day).to_have_count(2)
        a, b = (day.nth(i).bounding_box() for i in range(2))
        assert a['y'] + a['height'] <= b['y'], (a, b)  # stacked, never one over the other
    finally:
        context.close()


def test_controls_are_named_by_the_words_they_show(browser, live_server, h):
    draft = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        found = []
        for view in ('coverage', 'day', 'week', 'people', 'list'):
            show(page, f"schedule/{view}/2026-10-04?edit={draft['id']}")
            found += page.evaluate(NAMES, '#main')
        expect(page.get_by_role('button', name='Saved views: Default view', exact=True)).to_be_visible()
        page.set_viewport_size(PHONE)
        account = page.locator('.mobile-account')
        expect(account).to_have_accessible_name(re.compile(r'^Account menu, CD, Coordinator · Demo'))
        found += page.evaluate(NAMES, '.topbar') + page.evaluate(NAMES, '#main')
        assert not found, '\n'.join(sorted(set(found)))
    finally:
        context.close()


def test_schedule_grids_hold_rows_and_their_resize_handles_say_a_width(browser, live_server, h):
    draft = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        # 2020: a week with no session at all, so the grid says so in a row of its own.
        for route in ('people/2026-10-04', 'timeline/2026-10-04', 'week/2026-10-04', 'day/2026-10-04', 'week/2020-01-05'):
            show(page, f"schedule/{route}" + (f"?edit={draft['id']}" if '2026' in route else ''))
            page.wait_for_function(f'() => !({GRIDS})().length')
        expect(page.get_by_role('grid').get_by_role('row').filter(has=page.locator('.empty-state, h2')).first).to_be_visible()
    finally:
        context.close()


def test_a_phone_card_opens_anywhere_and_its_actions_are_controls_of_their_own(browser, live_server, h):
    draft = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        show(page, f"schedule/list/2026-10-04?edit={draft['id']}")
        card = page.locator(f'{VIEW} .dt-card').first
        opener = card.locator('.dt-card-open')
        # The card holds controls, so it is none itself; its own button is as large as it and comes first.
        assert card.evaluate("n => !n.hasAttribute('role') && !n.hasAttribute('tabindex') && n.firstElementChild.matches('.dt-card-open')")
        expect(opener).to_have_accessible_name(re.compile(r'^Open 4 Oct 2026 08:00'))
        assert page.evaluate("""() => ![...document.querySelectorAll('#main :is(button,a[href],[role=button])')]
            .some(n => n.querySelector('button,a[href],input,select,[role=button],[tabindex]'))""")
        outer, inner = card.bounding_box(), opener.bounding_box()
        assert inner['width'] >= outer['width'] - 2 and inner['height'] >= outer['height'] - 2
        # The ⋯ opens its menu and not the card.
        card.locator('.dt-more').click()
        expect(page.get_by_role('menu', name='Row actions')).to_be_visible()
        expect(page.locator('.side-panel:visible, .dock-panel:visible')).to_have_count(0)
        page.keyboard.press('Escape')
        # Tab goes from the card's button through the controls it holds, its selection box and its ⋯.
        opener.focus()
        page.keyboard.press('Tab')
        expect(card.locator('input[type=checkbox]')).to_be_focused()
        page.keyboard.press('Tab')
        expect(card.locator('.dt-more')).to_be_focused()
        # A tap on the words opens the card.
        card.locator('dd').first.click()
        expect(page.locator('.side-panel:visible, .dock-panel:visible').first).to_be_visible()
    finally:
        context.close()


def test_a_request_card_opens_from_the_keyboard_and_takes_focus_back(browser, live_server, h):
    h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'leave', 'start': '2026-10-20T00:00:00+02:00',
              'end': '2026-10-22T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    context, page = sign_in(browser, live_server, 'approver', viewport=PHONE, route='requests')
    try:
        opener = page.locator('#main .dt-card .dt-card-open').first
        opener.focus()
        page.keyboard.press('Enter')
        panel = page.locator('.dock-panel')
        expect(panel).to_be_visible()
        page.keyboard.press('Escape')
        expect(panel).to_have_count(0)
        expect(opener).to_be_focused()
        page.locator('#main .dt-card').first.locator('dd').first.click()  # A tap on the words opens it too.
        expect(panel).to_be_visible()
        page.keyboard.press('Escape')
        expect(panel).to_have_count(0)
        # Approve is reached and pressed on its own.
        expect(page.locator('#main .dt-card').first.get_by_role('button', name=re.compile('^Approve')).first).to_be_visible()
    finally:
        context.close()



# A card 300 px wide, as table_view.ts draws one: its button is as large as the card and lies behind what the card holds.
CARD = """<style>* { margin: 0; padding: 0; border: 0 } body { padding: 100px 20px }
    .dt-card { position: relative; isolation: isolate; width: 300px } .dt-card > * { position: absolute }
    .dt-card-open { inset: 0; z-index: -1; width: 100%; height: 100% } p { left: 20px; font: 16px/20px sans-serif }</style>"""
WORDS = '<p style="top: 52px">Words 12 px below the middle of the card</p>'


@pytest.mark.parametrize(('height', 'inside', 'opens', 'reported'), [
    (80, WORDS, True, []),
    (80, WORDS, False, ['Open the card']),  # A tap on the words of this card does nothing
    (80, '<button style="left: 100px; top: 52px; width: 100px; height: 20px">Approve</button>', True, ['Approve', 'Open the card']),
    (80, '<button style="left: 100px; top: 10px; width: 100px; height: 60px">Approve</button>', True, []),
    (30, '<p style="top: 5px">Words in a low card, over its middle</p>', True, ['Open the card']),
], ids=['words', 'words-that-do-not-open', 'small-control', 'large-control', 'low-card'])
def test_the_phone_target_check_takes_a_card_and_its_words_as_one_target(browser, height, inside, opens, reported):
    """tests/phone_targets.js reports a card only when a tap 21 px from its middle would not open it."""
    context = browser.new_context(viewport=PHONE)
    try:
        page = context.new_page()
        page.set_content(f'''{CARD}<article class="dt-card {'dt-open' if opens else ''}" style="height: {height}px">
            <button class="dt-card-open" aria-label="Open the card"></button>{inside}</article>''')
        found = [re.search(r'"(.*)"', fault['detail'])[1] for fault in page.evaluate(PHONE_TARGETS)]
        assert sorted(found) == reported, found
    finally:
        context.close()

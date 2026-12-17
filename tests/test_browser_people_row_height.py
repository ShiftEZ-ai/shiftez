"""People × Days, View settings › Row height: Fit content (the default) grows a cell to its duties; Same for every row
keeps each cell one line, a day's further duties one "+n" beside the first chip that lists them (each opens as its chip
does); saved with the view; print always fits content. One line is never stacked (issue 2042): a wide cell keeps
[chip] [+n], [chip] [PT] and [rotation] [PT] side by side; a narrow cell (a month) and a phone make the day one button
(the chip, or "+n" folding the first duty's code), protected time its PT corner, named and listed. Fixtures are
fictional and made through the API."""
from datetime import date, timedelta
import re

import pytest
from playwright.sync_api import expect

from .legend_guard import assert_legend_matches
from .test_browser import (browser, choose_radio, close_popover, live_server, navigate, pick_view, planner_tool,  # noqa: F401
                           sign_in, view_settings)
from .test_browser_operator_role_coverage import all_roles  # noqa: F401
from .test_browser_schedule import checked, settled, today
from .test_residency import REASON, lead_of

pytestmark = pytest.mark.browser
VIEW = '#schedule-view'


@pytest.fixture
def doubled(all_roles):
    """A one-week draft whose first person works two duties today. Returns (draft, person, today, the duties)."""
    h = all_roles
    day = date.fromisoformat(today())
    week_start = h.get('coordinator', '/api/me')['organisation']['week_start']
    first = day - timedelta(days=(day.weekday() - week_start) % 7)
    person = h.seed['people'][0]
    w = h.workspace('Fictional row height rota', first.isoformat(), (first + timedelta(days=7)).isoformat())
    w = h.shift(w, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[person])['workspace']
    w = h.shift(w, f'{day}T13:00:00+02:00', f'{day}T17:00:00+02:00', people=[person])['workspace']
    w = checked(h, w)
    shifts = sorted(h.detail(w)['shifts'], key=lambda s: s['start'])
    assert len(shifts) == 2
    return w, person, day.isoformat(), shifts


def cell(scope, person, day):
    return scope.locator(f'[data-row-person="{person}"] .pg-cell[data-day="{day}"]')


def test_same_row_height_keeps_one_line_and_lists_the_days_duties(browser, live_server, doubled):
    w, person, day, shifts = doubled
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f"schedule/people/{day}?edit={w['id']}", alert=True)
        expect(page.locator(VIEW)).to_have_attribute('aria-label', 'People view')
        settled(page)
        here = cell(page.locator(VIEW), person, day)
        # Fit content (the default): both duties are chips and the cell grows to hold them.
        expect(here.locator('.pg-chip')).to_have_count(2)
        expect(here.locator('.pg-more')).to_have_count(0)
        panel = view_settings(page.locator('.planner-toolbar'))
        expect(panel.get_by_role('radiogroup', name='Row height', exact=True).get_by_role('radio', name='Fit content', exact=True)) \
            .to_have_attribute('aria-checked', 'true')
        choose_radio(panel, 'Row height', 'Same for every row')
        close_popover(page)
        settled(page)
        # Same for every row: one line, the first duty's chip and "+1" beside it, every cell the same height.
        expect(page.locator(f'{VIEW} .people-grid')).to_have_class(re.compile(r'\buniform\b'))
        expect(here.locator('.pg-chip')).to_have_count(1)
        more = here.get_by_role('button', name=re.compile(r'^1 more duty for '))
        expect(more).to_have_text(re.compile(r'^\+1'), use_inner_text=True)  # what shows (a narrow cell folds a code in)
        heights = page.locator(f'{VIEW} [data-row-person] .pg-cell').evaluate_all('ns => [...new Set(ns.map(n => n.getBoundingClientRect().height))]')
        assert heights == [32], heights
        box = more.bounding_box()
        assert box['height'] >= 24, box
        # The key names it; every mark on screen has its entry.
        expect(page.locator(f'{VIEW} .view-legend li').filter(has_text='More duties')).to_have_count(1)
        assert_legend_matches(page, VIEW, expect_marks=['more'])
        # "+1" lists the day's duties; each opens as its chip does.
        more.click()
        listed = page.get_by_role('dialog', name='All Duties', exact=True)
        expect(listed.locator('.dt-pop-label')).to_have_text('Duties · 2')
        expect(listed.get_by_role('button')).to_have_count(2)
        later = shifts[1]
        listed.get_by_role('button', name=f"{later['type_snapshot']['name']} · 13:00–17:00", exact=True).click()
        session = page.locator('.wk-panel')
        expect(session).to_be_visible()
        expect(session).to_contain_text('13:00')
        page.keyboard.press('Escape')
        # Print always fits content: both chips, no "+n".
        planner_tool(page, 'Export…')
        preview = page.get_by_role('dialog', name='Print or export', exact=True).get_by_role('img', name='Preview of the pages', exact=True)
        expect(preview.locator('.people-grid').first).to_be_visible()
        expect(preview.locator('.people-grid.uniform')).to_have_count(0)
        expect(cell(preview, person, day).first.locator('.pg-chip')).to_have_count(2)
        expect(preview.locator('.pg-more')).to_have_count(0)
    finally:
        context.close()


def test_a_saved_view_keeps_same_row_height(browser, live_server, all_roles, doubled):
    """PlannerViewSettings.row_height round-trips: a saved view's Row height applies when it opens and shows in View settings."""
    w, person, day, _ = doubled
    saved = all_roles.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': 'Fictional one-line rows',
        'definition': {'planner': {'mode': 'person', 'range': 'week', 'row_height': 'same'}}})['view']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f"schedule/people/{day}?edit={w['id']}", alert=True)
        settled(page)
        expect(page.locator(f'{VIEW} .people-grid.uniform')).to_have_count(0)
        pick_view(page, saved['name'])
        settled(page)
        expect(page.locator(f'{VIEW} .people-grid')).to_have_class(re.compile(r'\buniform\b'))
        expect(cell(page.locator(VIEW), person, day).locator('.pg-chip')).to_have_count(1)
        panel = view_settings(page.locator('.planner-toolbar'))
        expect(panel.get_by_role('radiogroup', name='Row height', exact=True).get_by_role('radio', name='Same for every row', exact=True)) \
            .to_have_attribute('aria-checked', 'true')
        close_popover(page)
    finally:
        context.close()


@pytest.fixture
def one_line(all_roles):
    """A one-week draft inside one month (the week holding its 10th); its first person is on a three-month rotation over
    it, with protected time on three days: two duties on the first, one on the second, none on the third (rotation and
    PT); the fourth is rotation alone. Returns (draft, person, the four days)."""
    h = all_roles
    tenth = date.fromisoformat(today()).replace(day=10)
    week_start = h.get('coordinator', '/api/me')['organisation']['week_start']
    first = tenth - timedelta(days=(tenth.weekday() - week_start) % 7)
    days = [(first + timedelta(days=i)).isoformat() for i in range(4)]
    begins = (first - timedelta(days=31)).replace(day=1)
    until = (begins + timedelta(days=400)).isoformat()
    person = h.seed['people'][0]
    p = h.configure('programmes', {'name': 'Fictional one-line programme', 'starts_on': min('2026-01-01', begins.isoformat())})['record']
    lead_of(h, p)
    cohort = h.configure('cohorts', {'name': 'Fictional one-line cohort', 'programme_id': p['id'], 'starts_on': begins.isoformat(),
                                     'ends_on': until})['record']
    kind = h.configure('rotation_types', {'name': 'Fictional one-line rotation', 'short_name': 'EM', 'starts_on': begins.isoformat()})['record']
    h.configure('programme_memberships', {'person_id': person, 'programme_id': p['id'], 'starts_on': begins.isoformat(), 'ends_on': until},
                role='programme_lead')
    h.command('programme_lead', 'rotation.plan', {'cohort_id': cohort['id'], 'person_ids': [person], 'starts_on': begins.isoformat(),
                                                  'blocks': [{'rotation_type_id': kind['id'], 'length': 3, 'unit': 'months'}], 'reason': REASON})
    w = h.workspace('Fictional one-line rota', first.isoformat(), (first + timedelta(days=7)).isoformat())
    for day, start, end in ((days[0], '08', '12'), (days[0], '13', '17'), (days[1], '13', '17')):
        w = h.shift(w, f'{day}T{start}:00:00+02:00', f'{day}T{end}:00:00+02:00', people=[person])['workspace']
    for day, start, end in ((days[0], '18', '19'), (days[1], '08', '12'), (days[2], '08', '12')):
        h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'protected_time', 'start': f'{day}T{start}:00:00+02:00',
                                                         'end': f'{day}T{end}:00:00+02:00', 'private_reason': 'Fictional study time'})
    return checked(h, w), person, days


# Each shown cell of the grid: its height, whether anything spills out of it, and how many lines its marks sit on.
CELLS = """cells => cells.map(c => {
  const r = c.getBoundingClientRect();
  const kids = [...c.children].filter(n => n.checkVisibility() && getComputedStyle(n).position !== 'absolute').map(n => n.getBoundingClientRect());
  return {day: c.dataset.day, height: r.height,
    spills: c.scrollWidth > c.clientWidth + 1 || c.scrollHeight > c.clientHeight + 1
      || kids.some(k => k.left < r.left - 0.5 || k.right > r.right + 0.5 || k.top < r.top - 0.5 || k.bottom > r.bottom + 0.5),
    lines: new Set(kids.map(k => Math.round(k.top + k.height / 2))).size};
})"""


def one_line_view(h, page, w, day, rng):
    """Opens the draft's People × Days on `day` in a saved view of `rng` (week or month) with Same for every row."""
    saved = h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': f'Fictional one-line {rng}',
        'definition': {'planner': {'mode': 'person', 'range': rng, 'row_height': 'same'}}})['view']
    navigate(page, f"schedule/people/{day}?edit={w['id']}", alert=True)
    settled(page)
    pick_view(page, saved['name'])
    settled(page)
    expect(page.locator(f'{VIEW} .people-grid')).to_have_class(re.compile(r'\buniform\b'))


def assert_one_line(page, person, height):
    """Every cell of the person's row is `height` px, holds what it shows and keeps it on one line."""
    cells = page.locator(f'{VIEW} [data-row-person="{person}"] .pg-cell').evaluate_all(CELLS)
    assert cells and all(c['height'] == height and not c['spills'] and c['lines'] <= 1 for c in cells), cells


def assert_folded(page, two, one, free):
    """Narrow cells and phones: each day with duties is one button; protected time is its PT corner, said and listed.
    Returns the two buttons."""
    # Two duties and PT: "+1" folds the first duty's code before its count, names it and the protected time, and lists
    # the day's duties and protected time.
    expect(two.locator('button:visible')).to_have_count(1)
    fold = two.get_by_role('button', name=re.compile(r'^1 more duty for .* · Protected time'))
    expect(fold).to_be_visible()
    expect(fold).to_contain_text('+1')
    expect(fold.locator('.pg-fold')).to_be_visible()
    expect(fold.locator('.pg-pt-in')).to_be_visible()
    expect(two.locator('.pg-pt')).to_be_hidden()
    box = fold.bounding_box()
    assert box['width'] >= 24 and box['height'] >= 24, box
    fold.click()
    listed = page.get_by_role('dialog', name='All Duties', exact=True)
    expect(listed.get_by_role('button')).to_have_count(2)
    expect(listed.locator('.pg-pop-pt')).to_have_text(re.compile(r'^Protected time'))
    page.keyboard.press('Escape')
    expect(listed).to_have_count(0)
    # One duty and PT: the chip is the button, with the PT corner, and says the protected time.
    expect(one.locator('button:visible')).to_have_count(1)
    chip = one.locator('.pg-chip')
    expect(chip).to_have_attribute('aria-label', re.compile(r' · Protected time'))
    expect(chip.locator('.pg-pt-in')).to_be_visible()
    expect(one.locator('.pg-pt')).to_be_hidden()
    # Rotation and PT: the outlined PT alone, naming both.
    expect(free.locator('.pg-rot')).to_be_hidden()
    expect(free.get_by_role('img', name=re.compile(r'^Protected time.* · Rotation · Fictional one-line rotation$'))).to_be_visible()
    assert_legend_matches(page, VIEW, expect_marks=['more', 'pt', 'rot:EM'])
    return fold, chip


@pytest.mark.parametrize('width', [1440, 1280])
def test_a_month_of_one_line_rows_makes_each_day_one_button(browser, live_server, all_roles, one_line, width):
    w, person, days = one_line
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 1000})
    try:
        one_line_view(all_roles, page, w, days[0], 'month')
        view = page.locator(VIEW)
        expect(cell(view, person, days[3]).locator('.pg-rot')).to_have_text('EM')  # the Rotations layer has landed
        two, one, free = (cell(view, person, d) for d in days[:3])
        assert two.evaluate('n => n.getBoundingClientRect().width') < 64
        _, chip = assert_folded(page, two, one, free)
        # The chip's card lists the protected time too.
        chip.hover()
        expect(page.locator('.hc-pt')).to_have_text(re.compile(r'^Protected time'))
        assert_one_line(page, person, 32)
        # Tab enters the grid at a drawn control, never at a chip folded away.
        way_in = view.locator('.people-grid').evaluate("g => [...g.querySelectorAll('[tabindex=\"0\"]')].map(n => n.getClientRects().length > 0)")
        assert way_in and all(way_in), way_in
    finally:
        context.close()


def test_a_week_of_one_line_rows_keeps_marks_side_by_side(browser, live_server, all_roles, one_line):
    w, person, days = one_line
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000})
    try:
        one_line_view(all_roles, page, w, days[0], 'week')
        view = page.locator(VIEW)
        expect(cell(view, person, days[3]).locator('.pg-rot')).to_have_text('EM')
        two, one, free = (cell(view, person, d) for d in days[:3])
        assert two.evaluate('n => n.getBoundingClientRect().width') >= 64
        # Two duties and PT: [chip] [+1], a 24 px "+1" 12 px from the chip, carrying the protected time.
        first, more = two.locator('.pg-chip'), two.get_by_role('button', name=re.compile(r'^1 more duty for .* · Protected time'))
        expect(first).to_be_visible()
        expect(more).to_have_text('+1', use_inner_text=True)
        expect(more.locator('.pg-fold')).to_be_hidden()
        expect(more.locator('.pg-pt-in')).to_be_visible()
        expect(two.locator('.pg-pt')).to_be_hidden()
        a, b = first.bounding_box(), more.bounding_box()
        assert b['width'] >= 24 and b['height'] >= 24, b
        assert b['x'] - (a['x'] + a['width']) >= 12, (a, b)
        more.click()
        expect(page.get_by_role('dialog', name='All Duties', exact=True).locator('.pg-pop-pt')).to_have_text(re.compile(r'^Protected time'))
        page.keyboard.press('Escape')
        # One duty and PT: [chip] [PT] on one line; the chip says it, the PT beside it is not read twice.
        chip, pt = one.locator('.pg-chip'), one.locator('.pg-pt')
        expect(pt).to_be_visible()
        expect(pt).to_have_attribute('aria-hidden', 'true')
        expect(chip).to_have_attribute('aria-label', re.compile(r' · Protected time'))
        expect(chip.locator('.pg-pt-in')).to_be_hidden()
        a, b = chip.bounding_box(), pt.bounding_box()
        assert b['x'] >= a['x'] + a['width'] and abs((a['y'] + a['height'] / 2) - (b['y'] + b['height'] / 2)) < 1, (a, b)
        # Rotation and PT: [rotation] [PT] on one line, PT naming both.
        rot, pt = free.locator('.pg-rot'), free.get_by_role('img', name=re.compile(r'^Protected time.* · Rotation · '))
        expect(rot).to_be_visible()
        expect(pt).to_be_visible()
        a, b = rot.bounding_box(), pt.bounding_box()
        assert b['x'] >= a['x'] + a['width'] and abs((a['y'] + a['height'] / 2) - (b['y'] + b['height'] / 2)) < 1, (a, b)
        assert_one_line(page, person, 32)
        assert_legend_matches(page, VIEW, expect_marks=['more', 'pt', 'rot:EM'])
    finally:
        context.close()


def test_one_line_rows_on_a_phone_are_one_touch_target_a_day(browser, live_server, all_roles, one_line):
    w, person, days = one_line
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844})
    try:
        one_line_view(all_roles, page, w, days[0], 'week')
        view = page.locator(VIEW)
        expect(cell(view, person, days[3]).locator('.pg-rot')).to_have_text('EM')
        two, one, free = (cell(view, person, d) for d in days[:3])
        fold, chip = assert_folded(page, two, one, free)
        for target in (fold, chip):
            box = target.bounding_box()
            assert box['width'] >= 44 and box['height'] >= 44, box
        assert_one_line(page, person, 48)
        # The grid scrolls sideways rather than squeezing its days.
        scroller = view.locator('.week-scroller')
        assert scroller.evaluate('n => n.scrollWidth > n.clientWidth')
    finally:
        context.close()

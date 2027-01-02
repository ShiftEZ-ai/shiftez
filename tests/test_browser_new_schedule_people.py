"""People rows of the new Schedule (`?look=new`), with codes (the People by rank tab) as with duties: search by person,
rotations and protected time, the academic calendar, and one line a row."""
from datetime import date, timedelta
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_new_schedule_layouts import show_new
from .test_browser_operator_role_coverage import all_roles  # noqa: F401
from .test_browser_people_rotations import TYPE, placed  # noqa: F401
from .test_browser_workbench_schedule import CHANGE

pytestmark = pytest.mark.browser


def tab(page, name):
    page.get_by_role('button', name=re.compile('^All views')).click()
    page.get_by_role('menuitemradio', name=name, exact=True).click()


def test_search_finds_people_by_name_code_or_tag_with_codes_and_with_duties(browser, live_server, h):
    from .test_browser_schedule import october, watch
    _, d = october(h)
    alex, _, off = h.seed['people']  # the third has no duty in the draft
    with transaction(h.app.state.engine, write=True) as db:
        who = db.get(m.Person, off)
        who.short_code, who.tags = 'ZQ7', ['Night crew']
        name = who.display_name
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        for view in ('People by rank', 'Supervision'):
            tab(page, view)
            rows = page.locator('#schedule-view .people-grid [data-row-person]')
            expect(rows.first).to_be_visible()
            box = page.get_by_role('searchbox', name='Search people')
            for words, person in (('zq7', off), ('night cr', off), (name, off)):
                box.fill(words)
                expect(page.locator('.wb-strip')).to_contain_text(re.compile(r'^\d+ of \d+ people'))
                expect(page.locator('.wb-strip')).to_contain_text(f'Search: {words}')
                expect(rows).to_have_count(1)
                expect(rows.first).to_have_attribute('data-row-person', person)
            box.fill('nobody at all')
            expect(page.locator('#schedule-view .people-grid')).to_contain_text('No one matches')
            box.fill('')
            expect(page.locator(f'#schedule-view [data-row-person="{alex}"]')).to_be_visible()
        tab(page, 'Week')
        expect(page.get_by_role('searchbox', name='Search sessions')).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_search_typed_while_a_tab_read_is_held_stays_and_filters(browser, live_server, h):
    """A search typed immediately after a tab switch survives that tab's delayed redraw."""
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_browser_schedule import october
    _, draft = october(h)
    _, _, off = h.seed['people']
    with transaction(h.app.state.engine, write=True) as db:
        who = db.get(m.Person, off)
        who.short_code, who.tags = 'ZQ7', ['Night crew']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={draft['id']}&look=new")
        # The next answer waits on an explicit gate so slow runners cannot release it before the search is typed.
        page.evaluate("""() => {
          const fetch0 = window.fetch;
          window.__held = 0;
          window.__releaseHeld = null;
          window.fetch = async (...args) => {
            const answer = await fetch0(...args);
            if (window.__holdNextScheduleRead) {
              window.__holdNextScheduleRead = false;
              await new Promise(resolve => { window.__releaseHeld = resolve; });
              window.__held++;
            }
            return answer;
          };
        }""")
        tab(page, 'People by rank')
        rows = page.locator('#schedule-view .people-grid [data-row-person]')
        expect(rows.first).to_be_visible()
        page.evaluate("document.querySelector('.wb-tools').dataset.beforeRedraw = '1'; window.__holdNextScheduleRead = true;")
        tab(page, 'Supervision')
        box = page.get_by_role('searchbox', name='Search people')
        expect(box).to_be_visible()
        box.fill('zq7')
        page.wait_for_function("() => typeof window.__releaseHeld === 'function'", timeout=15000)
        page.evaluate("() => { window.__releaseHeld(); }")
        page.wait_for_function("() => !document.querySelector('.wb-tools[data-before-redraw]')", timeout=15000)
        page.wait_for_function('() => window.__held === 1', timeout=15000)  # typed before the answer came
        expect(box).to_have_value('zq7')
        expect(page.locator('.wb-strip')).to_contain_text('Search: zq7')
        rows = page.locator('#schedule-view .people-grid [data-row-person]')
        expect(rows).to_have_count(1)
        expect(rows.first).to_have_attribute('data-row-person', off)
        # Another week keeps it; another tab has a search of its own.
        page.get_by_role('button', name=re.compile('^Next ')).first.click()
        expect(page).not_to_have_url(re.compile('2026-10-14'))
        expect(box).to_have_value('zq7')
        expect(rows).to_have_count(1)
        tab(page, 'Week')
        expect(page.get_by_role('searchbox', name='Search sessions')).to_be_visible()
        expect(page.get_by_role('searchbox', name='Search sessions')).to_have_value('')
        # An address clears it, also the same one opened again: never everybody under a word still in the box.
        for _ in range(2):
            page.evaluate("location.hash = '#home'")
            expect(page.locator('#main[data-loaded-view=home]')).to_have_count(1)
            show_new(page, f"schedule/people/2026-10-14?edit={draft['id']}")
            expect(page.locator('.wb-search input')).to_have_value('')
            expect(rows).not_to_have_count(1)
            page.locator('.wb-search input').fill('zq7')
            expect(page.locator('.wb-strip')).to_contain_text('Search: zq7')
            expect(rows).to_have_count(1)
    finally:
        context.close()


def test_codes_show_rotations_protected_time_and_the_academic_calendar(browser, live_server, placed):  # noqa: F811
    w, person, day, other = placed
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        page.route('**/api/calendar?*', lambda route: route.fulfill(json={'programme_calendar': [
            {'programme_id': 'x', 'programme_name': 'Fictional programme', 'name': 'Exam week', 'starts_on': '2026-10-01', 'ends_on': '2026-10-08', 'confirmed_members': 0}]}))
        show_new(page, f"schedule/week/{day}?edit={w['id']}&look=new")
        tab(page, 'People by rank')
        cell = lambda d: page.locator(f'#schedule-view .sg-grid [data-row-person="{person}"] .pg-cell[data-col="{d}"]')  # noqa: E731
        expect(cell(other).locator('.pg-rot')).to_have_text('EM')
        expect(cell(other)).to_have_attribute('aria-label', re.compile(re.escape(f'none · Rotation · {TYPE}')))
        expect(cell(day).locator('.pg-chip')).to_have_count(1)
        expect(cell(day).locator('.pg-rot')).to_have_count(0)
        expect(cell(day).locator('.pg-pt')).to_be_visible()
        expect(cell(day)).not_to_have_class(re.compile(r'(^|\s)leave(\s|$)'))
        band = page.locator('#schedule-view .cal-academic')
        expect(band).to_contain_text('No confirmed members cover this period')
        expect(band.get_by_role('button', name='Add members')).to_be_visible()
        # The heading adds up its people's hours; a row says their code.
        expect(page.locator('.sg-grid .pg-group .wk-toggle').first).to_contain_text(re.compile(r'\d+ (person|people) · \d+ h'))
        expect(page.locator(f'.sg-grid [data-row-person="{person}"] .pg-name small')).not_to_be_empty()
        # One line a row: every row is as tall as the next, the protected time a corner of the duty.
        page.evaluate(CHANGE, {'size.row': 'same'})
        expect(page.locator('.sg-grid.uniform')).to_be_visible()
        heights = page.locator('.sg-grid [data-row-person]>.pg-name').evaluate_all('l => l.map(x => Math.round(x.getBoundingClientRect().height))')
        assert max(heights) - min(heights) <= 1, heights
        expect(cell(day).locator('.pg-chip')).to_have_attribute('aria-label', re.compile('Protected time$'))
        page.evaluate(CHANGE, {'layers.rotations': False, 'layers.leave': False})
        expect(page.locator('#schedule-view .pg-rot, #schedule-view .pg-pt, #schedule-view .cal-academic')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_rotation_and_leave_are_each_one_band_over_their_days(browser, live_server, h, placed):  # noqa: F811
    """As on the exported page: a rotation once above the week's duties, leave once over its free days, and a duty on a day
    away keeps its chip, dashed. In one line a row the rotation stands on the free days alone."""
    w, person, day, other = placed
    colleague, first = h.seed['people'][1], date.fromisoformat(min(day, other))
    first -= timedelta(days=(first.weekday() - h.get('coordinator', '/api/me')['organisation']['week_start']) % 7)
    at = [(first + timedelta(days=n)).isoformat() for n in range(7)]
    h.command('coordinator', 'availability.record', {'person_id': colleague, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': f'{at[1]}T00:00:00+02:00', 'end': f'{at[4]}T00:00:00+02:00', 'private_reason': 'Fictional leave'})
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    row = lambda who: page.locator(f'#schedule-view .sg-grid [data-row-person="{who}"]')  # noqa: E731
    # The days a band lies over, by the middle of each.
    under = """n => {const b = n.getBoundingClientRect(); return [...n.closest('.pg-row').querySelectorAll('.pg-cell')].filter(c => {const r = c.getBoundingClientRect(), x = (r.left + r.right) / 2; return x > b.left && x < b.right;}).map(c => c.dataset.col);}"""
    try:
        show_new(page, f"schedule/week/{day}?edit={w['id']}&look=new")
        tab(page, 'People by rank')
        rotation, away = row(person).locator('.wg-band.rot'), row(colleague).locator('.wg-band.leave')
        expect(rotation).to_have_count(1)
        expect(rotation).to_have_text(TYPE)
        drawn = row(person).locator('.pg-cell[data-col]').evaluate_all('ns => ns.map(n => n.dataset.col)')
        assert set(at) <= set(drawn) and rotation.evaluate(under) == drawn
        chip, band = row(person).locator('.pg-chip').bounding_box(), rotation.bounding_box()
        assert chip['y'] >= band['y'] + band['height'], 'the duty stands below its rotation'
        expect(away).to_have_count(1)
        expect(away).to_contain_text('Away')
        assert away.evaluate(under) == at[1:4]
        # Drawn once, said on each day.
        expect(row(colleague).locator('.pg-cell.leave')).to_have_count(3)
        assert away.get_attribute('aria-hidden') == rotation.get_attribute('aria-hidden') == 'true'
        page.evaluate(CHANGE, {'size.row': 'same'})
        expect(page.locator('.sg-grid.uniform')).to_be_visible()
        expect(rotation.first).to_be_visible()
        assert sorted(d for n in rotation.all() for d in n.evaluate(under)) == [d for d in drawn if d != day]
    finally:
        context.close()


def test_a_must_fix_duty_opens_what_is_wrong_from_its_mark(browser, live_server, h):
    from .test_browser_schedule import at, checked
    a = h.seed['people'][0]
    d = h.shift(h.workspace('Clash draft', '2026-10-11', '2026-10-18'), *at(12), people=[a])['workspace']
    d = checked(h, h.shift(d, *at(12, '10', '14'), people=[a])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/week/2026-10-12?edit={d['id']}&look=new")
        tab(page, 'People by rank')
        cell = page.locator(f'.sg-grid [data-row-person="{a}"] .pg-cell[data-col="2026-10-12"]')
        mark = cell.locator('.iss-mark').first
        expect(cell.locator('.pg-chip').first).to_have_attribute('aria-label', re.compile('Must fix'))
        mark.click()
        expect(page.locator('.popover .iss-pop')).to_be_visible()
    finally:
        context.close()


def test_a_person_pressed_while_the_rules_are_open_is_chosen_for_them(browser, live_server, h):
    """#5007: with the rules panel open a name in People is its next person; without it the name opens the person."""
    from .test_browser_rules_in_planner import rota
    w, _ = rota(h)
    names = {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}
    a, b, _ = h.seed['people']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    try:
        show_new(page, f"schedule/week/2026-10-05?edit={w['id']}")
        tab(page, 'People by rank')
        name = lambda pid: page.locator(f'.sg-grid [data-row-person="{pid}"] .pg-name')  # noqa: E731
        panel = page.locator('.rk-panel')
        name(a).click()
        expect(page.get_by_role('heading', name=names[a], level=2)).to_be_visible()
        expect(panel).to_have_count(0)
        page.keyboard.press('Escape')
        name(a).click(modifiers=['Control'])
        expect(panel.get_by_role('heading', level=2)).to_have_text(names[a])
        name(b).click()
        expect(panel.get_by_role('heading', level=2)).to_have_text(names[b])
        expect(panel.get_by_role('tab', name=re.compile('^Rules'))).to_be_visible()
    finally:
        context.close()


def test_a_person_has_the_same_label_in_the_week_the_list_and_the_panel(browser, live_server, h):
    from .test_browser_schedule import october
    from .test_browser_team_box import PILL_STYLE
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}")
        look = {'week': page.locator('#schedule-view .wk-cell .pchip').first.evaluate(PILL_STYLE)}
        tab(page, 'List')
        look['list'] = page.locator('#schedule-view .pill-item .pchip').first.evaluate(PILL_STYLE)
        assert look['week'] == look['list'], look
    finally:
        context.close()


def test_a_rank_hidden_in_the_view_comes_back_neither_on_screen_nor_on_paper(browser, live_server, h):
    from .test_browser_new_schedule_export import CHANGE
    from .test_browser_schedule import october
    from .test_browser_schedule_export import open_export
    _, d = october(h)
    alex = h.seed['people'][0]
    trainee = h.configure('people', {'display_name': 'Fictional Hidden Trainee'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'starts_on': '2020-01-01', 'category_id': h.seed['trainee_category']})
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}")
        tab(page, 'People by rank')
        row = lambda pid: page.locator(f'#schedule-view .sg-grid [data-row-person="{pid}"]')  # noqa: E731
        expect(row(alex)).to_be_visible()
        expect(row(trainee)).to_have_count(1)
        page.evaluate(CHANGE, {'hiddenGroups': [h.seed['trainee_category']]})
        expect(row(trainee)).to_have_count(0)
        expect(row(alex)).to_be_visible()
        _, preview = open_export(page)
        expect(preview.locator('.people-grid').first).to_be_visible()
        expect(preview).not_to_contain_text('Hidden Trainee')
    finally:
        context.close()


def test_overtime_has_ready_views_and_leaves_out_whoever_works_none(browser, live_server, h):  # noqa: F811
    """Where rows are people, a filter for a person keeps them alone, not whoever shares their duty; the mark stands after the code."""
    a, b, _ = h.seed['people']
    at = {'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'}
    w = h.shift(h.workspace('Fictional overtime rota'), at['start'], at['end'], people=[{'person_id': a, 'overtime': True, **at}, {'person_id': b, 'team_lead': True, **at}])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    rows = page.locator('#schedule-view .sg-grid [data-row-person]')
    try:
        show_new(page, f"schedule/week/2026-10-05?edit={w['id']}&look=new")
        tab(page, 'OT People')
        expect(rows).to_have_count(1)
        expect(rows).to_have_attribute('data-row-person', a)
        chip = rows.locator('.pg-chip')
        expect(chip.locator('.wk-tag.ot')).to_have_text('OT')
        assert chip.evaluate("n => {const at = s => n.querySelector(s).getBoundingClientRect(); return at('.pg-chip-head').right <= at('.wk-tag.ot').left && at('.wg-at').right <= at('.wk-tag.ot').left + 1;}")
        page.evaluate(CHANGE, {'status': ['lead']})
        expect(rows).to_have_attribute('data-row-person', b)
        page.evaluate(CHANGE, {'status': ['lead', 'overtime']})
        expect(rows).to_have_count(2)
        tab(page, 'OT Grid')
        pills = page.locator('#schedule-view .wk-grid .pchip')
        expect(pills.locator('.wk-tag.ot')).to_have_count(1)
        expect(pills.locator('.wk-tag.lead')).to_have_count(1)
    finally:
        context.close()


def test_a_persons_bar_says_what_it_stands_for_and_is_drawn_as_asked(browser, live_server, h):  # noqa: F811
    """Each total is a button: its card on hover, the same kept by a press, and the head opens how it is counted and drawn."""
    import json
    from .test_browser import route_fetch
    from .test_browser_planner_totals import quota
    a, b, _ = h.seed['people']
    at = {'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'}
    w = h.shift(h.workspace('Fictional totals rota'), at['start'], at['end'], people=[{'person_id': a, **at}, {'person_id': b, **at}])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    days = []
    lowered = {'configured_amount': 48, 'amount': 36, 'working_days': 18, 'full_working_days': 24, 'starts_on': w['starts_on'], 'ends_on': w['ends_on'], 'calendar_id': None}

    def report(route):
        reply = route_fetch(route)
        try:
            body = reply.json() if route.request.method == 'GET' and reply.ok else None
        except ValueError:
            body = None
        check = body.get('workspace', {}).get('validation') if isinstance(body, dict) and isinstance(body.get('workspace'), dict) else None
        if not check or not days:
            route.fulfill(response=reply)
            return
        check['quota_report'] = {'metric_version': '1', 'timezone': 'UTC', 'basis': 'rota', 'complete': True, 'rows': [
            quota(a, days, metric='scheduled_hours', comparison='target', amount=36, actual=4, status='below_target', proration=lowered),
            quota(b, days, metric='scheduled_hours', amount=2, actual=4, status='above_maximum')]}
        route.fulfill(response=reply, body=json.dumps(body))

    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    page.route(re.compile(rf"/api/workspaces/{w['id']}"), report)
    try:
        show_new(page, f"schedule/week/2026-10-05?edit={w['id']}&look=new")
        tab(page, 'People by rank')
        grid = page.locator('#schedule-view .people-grid')
        expect(grid.locator('.wg-tot').first).to_be_visible()
        labels = grid.locator('.pg-head > .pg-day').evaluate_all('n => n.map(x => x.getAttribute("aria-label"))')
        # The quotas are of the days shown, which the department's own first day of the week decides.
        days[:] = [str(date(2026, 10, int(re.search(r'\d+', labels[0])[0]))), str(date(2026, 10, int(re.search(r'\d+', labels[-1])[0])) + timedelta(days=1))]
        page.reload()
        row = grid.locator(f'[data-row-person="{a}"]')
        hours = row.locator('.wg-tot').last
        expect(hours).to_have_text('4 / 36')
        expect(page.locator(f'#schedule-view .people-grid [data-row-person="{b}"] .wg-tot.over')).to_have_text('4 / 2')
        hours.hover()
        card = page.locator('.ld-tip .ld')
        expect(card.locator('em')).to_have_text('32 h left')
        expect(card.locator('p')).to_have_text('Reduced from 48 · 18 of 24 days')
        hours.click()
        panel = page.locator('.ld-panel')
        expect(panel.locator('.ld-key')).to_contain_text('4 h')
        panel.get_by_role('button', name='Column', exact=True).click()
        window = page.get_by_role('dialog', name='Totals for each person', exact=True)
        # The days still fit beside the two totals, each under a name on one line.
        assert grid.locator('.wg-toth > span').evaluate_all('n => n.every(x => x.getClientRects().length && x.offsetHeight < 24)')
        assert page.locator('#schedule-view .week-scroller').first.evaluate('n => n.scrollWidth <= n.clientWidth + 1')
        window.get_by_role('radio', name='Left', exact=True).click()
        expect(hours).to_have_text('32 left')
        window.get_by_role('radio', name='Bar', exact=True).click()
        expect(hours).to_have_text('')
        expect(hours.locator('.mix')).to_be_visible()
        window.get_by_role('radio', name='Number', exact=True).click()
        expect(hours.locator('.mix')).to_have_count(0)
        # Rows of duties end in the same totals.
        page.evaluate(CHANGE, {'cells': 'names', 'totalForm': 'both', 'totalNumber': 'of'})
        expect(row.locator('.wg-tot').last).to_have_text('4 / 36')
        expect(row.locator('.wg-tot .mix').last).to_be_visible()
    finally:
        context.close()

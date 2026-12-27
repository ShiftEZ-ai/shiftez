"""The details panel (details.ts, details_records.ts): what a session belongs to opens beside the Schedule with what
belongs to it in named tabs; things inside it open in place with a way back, ↑ ↓ step through a list, a link opens the
same panel, and nothing in it is cut off at either width."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, open_rota, reconnect  # noqa: F401

pytestmark = pytest.mark.browser
DAY = '2026-10-05'


def rota(h):
    w = h.workspace('Details panel check')
    w = h.shift(w, start=f'{DAY}T08:00:00+02:00', end=f'{DAY}T12:00:00+02:00', people=h.seed['people'][:1])['workspace']
    return h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=h.seed['people'][1:2])['workspace']


def panel_of(page):
    panel = page.locator('.dock-panel.details-panel')
    expect(panel).to_be_visible()
    return panel


def open_details(page, ref):
    """The address of one panel, as Copy link gives it."""
    page.evaluate("""ref => { const [route,query='']=location.hash.split('?'),q=new URLSearchParams(query);
        q.set('details',ref);location.hash=route.slice(1)+'?'+q; }""", ref)
    return panel_of(page)


def nothing_cut(panel):
    """No name is clipped: every text box in the panel, drawn with its own stylesheet, shows all of its content."""
    panel.page.wait_for_function("() => getComputedStyle(document.querySelector('.det-foot')).position === 'sticky'")
    cut = panel.evaluate("""root => [...root.querySelectorAll('.dock-body *')].filter(n => !n.closest('.sr-only') && n.clientWidth
        && n.scrollWidth > n.clientWidth + 1).map(n => n.className + ': ' + n.textContent.slice(0, 60))""")
    assert cut == []


def test_a_session_s_clinic_opens_beside_the_schedule_and_back_returns(browser, live_server, h):
    w = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        clinic = next(s for s in h.get('coordinator', '/api/catalogues')['services'] if s['id'] == h.seed['services'][0])
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        page.evaluate("([id, day]) => location.hash = `schedule/week/${day}?edit=${id}`", [w['id'], DAY])
        panel = open_details(page, 'clinic:' + clinic['id'])
        expect(panel.get_by_role('heading', level=2)).to_have_text(clinic['name'])
        # The address opens it once and is clean again.
        expect(page).not_to_have_url(re.compile('details='))
        # Tabs carry their names, not marks alone, and say how many.
        expect(panel.get_by_role('tab').nth(1)).to_have_text(re.compile('^Sessions'))
        names = [' '.join(t.split()) for t in panel.get_by_role('tab').all_inner_texts()]
        assert names[0] == 'Overview' and names[1] == 'Sessions 2' and names[2].startswith('People')
        nothing_cut(panel)
        # At its narrowest every tab is still there, whole, and the footer meets the panel's edge.
        panel.get_by_role('separator', name='Resize panel').focus()
        page.keyboard.press('Home')
        nothing_cut(panel)
        edge, foot = panel.bounding_box(), panel.locator('.det-foot').bounding_box()
        assert abs(edge['y'] + edge['height'] - foot['y'] - foot['height']) <= 1
        for tab in panel.get_by_role('tab').all():
            box = tab.bounding_box()
            assert box['x'] + box['width'] <= edge['x'] + edge['width']
        panel.get_by_role('tab', name=re.compile('^Sessions')).click()
        expect(panel.locator('.det-session')).to_have_count(2)
        nothing_cut(panel)
        # A day inside opens in place, with a way back to the clinic on the tab it was left on.
        panel.locator('.det-day').first.click()
        panel = panel_of(page)
        expect(panel.get_by_role('tab', name='Clinics')).to_be_visible()
        panel.get_by_role('button', name=re.compile('^Back to ')).click()
        expect(panel_of(page).get_by_role('heading', level=2)).to_have_text(clinic['name'])
        expect(panel_of(page).get_by_role('tab', selected=True)).to_have_text(re.compile('^Sessions'))
        # A person inside opens their own panel, and Back returns here too.
        panel_of(page).get_by_role('tab', name=re.compile('^People')).click()
        panel_of(page).locator('.det-person button').first.click()
        expect(page.locator('.dock-panel.person-panel')).to_be_visible()
        page.locator('.dock-panel').get_by_role('button', name=re.compile('^Back to ')).click()
        expect(panel_of(page).get_by_role('heading', level=2)).to_have_text(clinic['name'])
    finally:
        context.close()


def test_a_clinic_counts_the_whole_draft_and_a_day_its_own_hours(browser, live_server, h):
    a = h.seed['people'][0]
    w = h.workspace('Details panel check', end='2026-10-25')
    for day in ('05', '19'):  # one week on screen, one later
        w = h.shift(w, start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00', people=[a])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1500, 'height': 900})
    try:
        open_rota(page, w['id'])
        page.evaluate("([id, day]) => location.hash = `schedule/week/${day}?edit=${id}`", [w['id'], DAY])
        panel = open_details(page, 'clinic:' + h.seed['services'][0] + ':sessions')
        expect(panel.locator('.det-session')).to_have_count(2)
        expect(panel.locator('.det-cal')).to_be_visible()
        panel = open_details(page, 'day:' + DAY + ':people')
        expect(panel.locator('.det-num')).to_have_text('4 h')
    finally:
        context.close()


def test_a_cohort_on_the_days_shown_filters_the_schedule_as_one_chip(browser, live_server, h):
    from .test_browser_rule_catalogue import tag_people
    tag = tag_people(h, 'Clinic group', h.seed['people'][:2])
    w = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1500, 'height': 900})
    try:
        open_rota(page, w['id'])
        panel = open_details(page, f'tag:{tag}')
        panel.get_by_role('button', name='Show on Schedule', exact=True).click()
        main = page.locator('#main')
        expect(main.get_by_text(re.compile('#Clinic group, 2 people')).first).to_be_visible()
        expect(main.get_by_text(re.compile('^Person: ')).filter(has_not_text='Clinic group')).to_have_count(0)
    finally:
        context.close()


def test_the_next_clinic_keeps_the_tab_and_a_wide_panel_cuts_nothing(browser, live_server, h):
    rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1600, 'height': 900})
    try:
        navigate(page, 'schedule')
        panel = open_details(page, f"clinic:{h.seed['services'][0]}:people")
        expect(panel.get_by_role('tab', selected=True)).to_have_text(re.compile('^People'))
        move = panel.get_by_role('button', name=re.compile('^(Next|Previous) clinic$'))
        first = panel.get_by_role('heading', level=2).inner_text()
        move.and_(page.locator(':enabled')).first.click()
        expect(panel_of(page).get_by_role('heading', level=2)).not_to_have_text(first)
        expect(panel_of(page).get_by_role('tab', selected=True)).to_have_text(re.compile('^People'))
        grip = panel_of(page).get_by_role('separator', name='Resize panel')
        grip.focus()
        page.keyboard.press('End')
        for tab in panel_of(page).get_by_role('tab').all():
            tab.click()
            nothing_cut(panel_of(page))
    finally:
        context.close()


def test_a_phone_shows_the_panel_as_a_sheet_and_staff_see_no_rules(browser, live_server, h):
    w = rota(h)
    h.publish(h.detail(w)['workspace'])
    context, page = sign_in(browser, live_server, 'staff', {'width': 390, 'height': 844})
    try:
        navigate(page, 'schedule')
        panel = open_details(page, 'day:' + DAY)
        box = panel.bounding_box()
        assert box['x'] <= 1 and box['width'] >= 389
        expect(panel.get_by_role('tab', name='Clinics')).to_be_visible()
        expect(panel.get_by_role('tab', name=re.compile('^Rules'))).to_have_count(0)
        nothing_cut(panel)
    finally:
        context.close()


def test_the_session_panel_has_other_days_and_changes_and_a_person_their_team(browser, live_server, h):
    w = h.workspace('Details panel check')
    for day in (5, 6):
        w = h.shift(w, start=f'2026-10-0{day}T08:00:00+02:00', end=f'2026-10-0{day}T12:00:00+02:00', people=h.seed['people'][:2])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1500, 'height': 900})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        page.evaluate("([id, day]) => location.hash = `schedule/week/${day}?edit=${id}`", [w['id'], DAY])
        page.locator('button.pchip').first.click()
        side = page.locator('.wk-panel')
        side.get_by_role('tab', name='Changes', exact=True).click()
        expect(side.locator('.history-list')).to_contain_text('Session created')
        side.get_by_role('tab', name='Other days', exact=True).click()
        expect(side.locator('.st-day')).to_have_text([re.compile('^Tue 6 Oct')])
        side.locator('.st-days .det-chip').first.click()
        person = page.locator('.dock-panel.person-panel')
        person.get_by_role('tab', name='Team', exact=True).click()
        expect(person.locator('.det-person')).to_have_count(1)
        expect(person.locator('.det-person')).to_contain_text('2')
        # Widest in one choice, and back to the usual width.
        before = person.bounding_box()['width']
        person.get_by_role('button', name='Panel width').click()
        page.get_by_role('menuitem', name='Widest').click()
        page.wait_for_function("w => document.querySelector('.dock-panel').getBoundingClientRect().width > w", arg=before)
        # Back to the session.
        person.get_by_role('button', name=re.compile('^Back to ')).click()
        expect(page.locator('.wk-panel')).to_be_visible()
        page.locator('.wk-panel .st-day').click()
        expect(page.locator('.wk-panel .side-head')).to_contain_text('Tue 6 Oct')
    finally:
        context.close()


def test_a_rule_and_its_line_open_in_place_with_a_way_back(browser, live_server, h):
    from .test_browser_rule_catalogue import flag, weekly
    flag(h)
    weekly(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1500, 'height': 900})
    try:
        navigate(page, 'schedule')
        rule = next(p['definition']['rule'] for p in h.get('coordinator', '/api/catalogues')['policies']
                    if p['status'] == 'active' and p['definition']['rule'].get('id') == 'duties_per_week')
        panel = open_details(page, 'rule:' + rule['id'])
        title = panel.get_by_role('heading', level=2).inner_text()
        panel.get_by_role('tab', name=re.compile('^Lines')).click()
        expect(panel.locator('.det-line')).to_have_count(len(rule['lines']))
        expect(panel.locator('.det-line').first).to_contain_text('≤ 5 duties')  # a limit says what it counts
        nothing_cut(panel)
        panel.locator('.det-line').first.click()
        panel = panel_of(page)
        expect(panel.get_by_role('heading', level=2)).to_have_text(title + ' · line 1')
        nothing_cut(panel)
        panel.get_by_role('tab', name=re.compile('^People')).click()
        expect(panel.locator('.det-person').or_(panel.get_by_text('It covers nobody today')).first).to_be_visible()
        panel.get_by_role('button', name=re.compile('^Back to ')).click()
        panel = panel_of(page)
        expect(panel.get_by_role('tab', selected=True)).to_have_text(re.compile('^Lines'))
        panel.get_by_role('tab', name='History', exact=True).click()
        expect(panel.locator('.rc-history')).to_be_visible()
        nothing_cut(panel)
        # Changing it stays on Rules.
        panel.get_by_role('button', name='Change in Rules', exact=True).click()
        expect(page).to_have_url(re.compile('#rules/' + rule['id']))
    finally:
        context.close()


@pytest.mark.parametrize('role', ['coordinator', 'staff'])
def test_a_day_s_panel_names_whom_the_page_names(browser, live_server, h, role):
    """In the new look's Month, with one session of theirs and one that is not: the panel of a day and of its clinic has
    the names the page has, also for staff, who hold no list of people (#5113), and names nobody else."""
    from .test_browser_new_schedule_layouts import show_new
    a, b, c = h.seed['people']
    w = h.workspace('Details panel check')
    w = h.shift(w, start=f'{DAY}T08:00:00+02:00', end=f'{DAY}T12:00:00+02:00', people=[a, b])['workspace']
    w = h.shift(w, start=f'{DAY}T13:00:00+02:00', end=f'{DAY}T17:00:00+02:00', people=[c])['workspace']
    h.publish(w)
    everyone = {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}
    context, page = sign_in(browser, live_server, role, {'width': 1440, 'height': 900})

    def named(node):
        words = node.evaluate("n => [n, ...n.querySelectorAll('*')].flatMap(x => ['aria-label', 'data-tip', 'data-ctip'].map(k => x.getAttribute(k) || '')).join('\\n') + n.textContent")
        return {name for name in everyone.values() if name in words}
    try:
        show_new(page, f'schedule/month/{DAY}?edit=none&look=new')
        head = page.locator(f'.wl-day-head[data-day="{DAY}"]')
        on_page = named(page.locator('.wl-day').filter(has=head))
        assert everyone[a] in on_page and (role == 'staff' or on_page == {everyone[x] for x in (a, b, c)})
        head.click()
        panel = panel_of(page)
        shown = panel.get_by_role('tabpanel')  # a tab opened before stays in the page, hidden
        people = shown.locator('[data-details^="person:"]')
        for tab in ('Clinics', 'On duty'):
            panel.get_by_role('tab', name=re.compile('^' + tab)).click()
            expect(people).to_have_count(len(on_page))
            assert named(shown) == on_page and '—' not in ''.join(people.all_inner_texts())
        if role == 'staff':
            panel.get_by_role('tab', name='Clinics').click()
            panel.locator('[data-details^="clinic:"]').first.click()
            panel = panel_of(page)
            panel.get_by_role('tab', name=re.compile('^People')).click()
            expect(panel.locator('.det-person').first).to_be_visible()
            assert named(panel) <= on_page and '—' not in ''.join(panel.locator('.det-person .det-name').all_inner_texts())
    finally:
        context.close()


@pytest.mark.parametrize('role', ['coordinator', 'staff'])
def test_a_published_session_lists_its_other_days(browser, live_server, h, role):
    w = h.workspace('Details panel check')
    for day in (5, 6):
        w = h.shift(w, start=f'2026-10-0{day}T08:00:00+02:00', end=f'2026-10-0{day}T12:00:00+02:00', people=h.seed['people'][:1])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, role, {'width': 1500, 'height': 900})
    try:
        navigate(page, f'schedule/week/{DAY}?edit=none')
        page.locator('#main button.pchip').first.click()
        panel = page.locator('.dock-panel')
        panel.get_by_text('Other days · 1', exact=True).click()
        day = panel.locator('.st-day')
        expect(day).to_have_count(1)
        other = day.locator('b').inner_text()
        day.click()
        expect(panel.locator('.side-head')).to_contain_text(other.split()[1])
        panel.get_by_text('Other days · 1', exact=True).click()
        expect(panel.locator('.st-day b')).not_to_have_text(other)
    finally:
        context.close()


def test_an_opened_section_stays_open_when_the_panel_is_drawn_again(browser, live_server, h):
    """The live cover of the published days arrives after the session was opened, and draws its panel again."""
    w = h.workspace('Details panel check')
    for day in (5, 6):
        w = h.shift(w, start=f'2026-10-0{day}T08:00:00+02:00', end=f'2026-10-0{day}T12:00:00+02:00', people=h.seed['people'][:1])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1500, 'height': 900})
    try:
        held = []
        page.route(re.compile(r'/api/publications/[^/]+/coverage'), lambda route: held.append(route))
        navigate(page, f'schedule/week/{DAY}?edit=none')
        page.locator('#main button.pchip').first.click()
        section = page.locator('.dock-panel summary', has_text='Other days')
        section.focus()
        page.keyboard.press('Enter')
        expect(page.locator('.dock-panel .st-day')).to_be_visible()
        page.evaluate("() => { document.querySelector('.dock-body').firstElementChild.dataset.first = '1'; }")
        assert held
        for route in held:
            route.continue_()
        expect(page.locator('.dock-body [data-first]')).to_have_count(0)  # drawn again
        expect(page.locator('.dock-panel .st-day')).to_be_visible()
        expect(section).to_be_focused()
    finally:
        context.close()

"""A Configuration section drawn twice at once: the draw the person started (opening a section) waits, for the lists or
for its own read, while a live change draws the section first. The overtaken draw, once its wait ends, never acts for
the page on screen: the unsaved-changes guard still asks about the form the person edits, not about the hidden form the
overtaken draw built. Real server answers, only held back or relabelled to force that order."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, expect_loaded, route_fetch, wait_held, wait_until  # noqa: F401

pytestmark = pytest.mark.browser
CATALOGUES = re.compile(r'/api/catalogues(\?|$)')
REFUSED = {'error': {'code': 'FORBIDDEN', 'message': 'Not available for your role.'}}
CAPABILITIES = re.compile(r'/api/policies/capabilities(\?|$)')
BULK_SETTINGS = re.compile(r'/api/bulk/settings(\?|$)')
FRAMES = "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"


def live_changes(page):
    """Pulses that say someone else changed one list, activity moved on each (later pulses stay ahead). Returns
    `someone_changed(scope)`, which has the app read such a pulse now, and `settled()`, which waits until the page has
    no read on its way (the live stream never ends: not counted)."""
    changed, served, offset = [], [0], [0]

    def pulse(route):
        reply = route_fetch(route)
        body = reply.json()
        if changed:
            offset[0] += 1
            body['changes'] = [{'scope': changed.pop(0), 'id': None}]
            served[0] += 1
        body['activity'] += offset[0]
        route.fulfill(response=reply, body=json.dumps(body))

    def someone_changed(scope):
        changed.append(scope)
        before = served[0]
        page.evaluate("window.dispatchEvent(new Event('online'))")  # the app asks for the pulse (app.ts onPulse)
        wait_until(page, lambda: served[0] > before, f'the {scope} pulse was never read')
        page.evaluate(FRAMES)

    open_reads = set()
    page.on('request', lambda r: r.resource_type != 'eventsource' and open_reads.add(r))
    page.on('requestfinished', lambda r: open_reads.discard(r))
    page.on('requestfailed', lambda r: open_reads.discard(r))

    def settled():
        wait_until(page, lambda: not open_reads, lambda: f'reads still open: {[r.url for r in open_reads]}')
        page.evaluate(FRAMES)

    page.route('**/api/pulse', pulse)
    return someone_changed, settled


def overtaken(page, section, held_read, held, someone_changed, settled):
    """The person opens `section` and its draw waits on `held_read`, held; someone else changes people, so the live
    refresh draws the section first; then the held read lands and the person's draw goes on, older than the one shown."""
    page.route(held_read, lambda route: held.append(route))
    page.evaluate(f"location.hash = 'configuration/{section}'")
    wait_held(page, held)
    page.unroute(held_read)
    someone_changed('people')
    expect_loaded(page, f'configuration/{section}')
    held.pop().continue_()
    settled()


def leave_asks(page, section):
    """Going to People from the edited section asks first; Keep editing stays on the section."""
    page.locator('#department-nav').get_by_role('button', name='People', exact=True).click()
    leave = page.get_by_role('dialog', name='Leave this page?')
    expect(leave).to_contain_text('Not saved. Your changes on this page are lost if you go to People.')
    leave.get_by_role('button', name='Keep editing', exact=True).click()
    assert page.evaluate('location.hash').startswith(f'#configuration/{section}')


def test_an_overtaken_department_settings_draw_leaves_the_guard_to_the_page_shown(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    held = []
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'rules')
        # Someone else changed access (a list the Rules page does not show): the lists are out of date, nothing redraws.
        someone_changed('access')
        # Department settings waits for the lists, read now and held.
        overtaken(page, 'department', CATALOGUES, held, someone_changed, settled)
        name = page.get_by_label('Department name', exact=True)
        expect(name).to_have_count(1)
        name.fill('Fictional unsaved department')
        leave_asks(page, 'department')
        expect(name).to_have_value('Fictional unsaved department')
    finally:
        for route in held:
            route.continue_()
        context.close()


def test_an_overtaken_names_draw_leaves_the_guard_to_the_page_shown(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    held = []
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'rules')
        someone_changed('access')
        # Names waits for the lists, read now and held.
        overtaken(page, 'names', CATALOGUES, held, someone_changed, settled)
        mode = page.locator('.config-pane[data-kind=names] .name-modes input:not(:checked)').first
        value = mode.get_attribute('value')
        mode.check()
        leave_asks(page, 'names')
        expect(page.locator(f'.name-modes input[value="{value}"]')).to_be_checked()
    finally:
        for route in held:
            route.continue_()
        context.close()


def test_an_overtaken_auto_schedule_draw_leaves_the_guard_to_the_page_shown(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    held = []
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'rules')
        # Auto-schedule waits for the solver's factory defaults, read now and held.
        overtaken(page, 'auto_schedule', CAPABILITIES, held, someone_changed, settled)
        fill = page.locator('.config-pane[data-kind=auto_schedule]').get_by_label('Fill priorities', exact=True)
        expect(fill).to_have_count(1)
        choice = fill.evaluate('s => [...s.options].find(o => !o.selected).value')
        fill.select_option(choice)
        leave_asks(page, 'auto_schedule')
        expect(fill).to_have_value(choice)
    finally:
        for route in held:
            route.continue_()
        context.close()


def test_a_rule_line_link_opens_its_line_when_a_live_refresh_was_on_its_way(browser, live_server, h):
    """A live refresh is reading the lists when the person opens a link to a rule's line: the refresh draws the rule, and
    the person's own draw, overtaken, builds nothing any more. The line's panel opens on the page shown."""
    from .test_browser_rule_catalogue import catalogue_rule, flag, line
    flag(h)
    rule = catalogue_rule(h, 'duties_per_week', [line({'max': {'value': 4, 'level': 'mandatory'}}, note='Synthetic line')])
    link = f"rules/duties_per_week/{rule['definition']['rule']['lines'][0]['id']}"
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'planner')
        settled()
        held = []
        page.route(CATALOGUES, lambda route: held.append(route))
        someone_changed('people')
        wait_held(page, held)
        with page.expect_response(re.compile('/api/rules/')):
            page.evaluate('link => {location.hash = link;}', link)
            page.evaluate(FRAMES)
            page.unroute(CATALOGUES)
            for route in held:
                route.continue_()
        expect_loaded(page, 'rules')
        settled()
        expect(page.locator('.rc-line-panel').get_by_role('button', name='Close panel', exact=True)).to_be_visible()
        assert page.evaluate('location.hash') == '#' + link
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_background_redraw_leaves_the_guard_with_the_page_shown(browser, live_server):
    """A live change redraws Department settings in the background: the clean form stays on screen and usable while the
    new draw reads. A change typed into it meanwhile is guarded: going to People asks first. Once the new draw is ready
    it gives way to the edited page, and that page's guard still asks."""
    context, page = sign_in(browser, live_server, 'admin')
    held = []
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'configuration/department')
        name = page.get_by_label('Department name', exact=True)
        expect(name).to_have_count(1)
        # Someone else changed people: the section redraws quietly, its own read (the bulk limits) held.
        page.route(BULK_SETTINGS, lambda route: held.append(route))
        someone_changed('people')
        wait_held(page, held)
        page.unroute(BULK_SETTINGS)
        name.fill('Fictional unsaved department')
        leave_asks(page, 'department')
        # The redraw's read lands: it gives way to the edited page, which keeps its guard.
        held.pop().continue_()
        settled()
        expect(name).to_have_value('Fictional unsaved department')
        leave_asks(page, 'department')
        expect(name).to_have_value('Fictional unsaved department')
    finally:
        for route in held:
            route.continue_()
        context.close()


def test_a_refused_background_redraw_keeps_unsaved_department_settings_and_shows_notice(browser, live_server):
    """A live update redraws Department settings in the background; while its read is in flight the administrator
    types an unsaved change, and the read is refused (403). The typed value stays in the input, the unsaved-changes
    guard still asks before leaving, the refusal notice is shown beside the form, and discarding lets a subsequent
    redraw clear the notice."""
    context, page = sign_in(browser, live_server, 'admin')
    held = []
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'configuration/department')
        name = page.get_by_label('Department name', exact=True)
        expect(name).to_have_count(1)
        # Mark catalogues dirty while focus holds the live redraw, then blur so the next settings pulse runs drawPage
        # (settings refreshes /api/me only, so drawPage calls ensureCatalogues() inside its own try/catch).
        name.focus()
        someone_changed('people')
        name.evaluate('el => el.blur()')
        page.route(CATALOGUES, lambda route: held.append(route))
        someone_changed('settings')
        wait_held(page, held)
        page.unroute(CATALOGUES)
        # Type an unsaved change while the background redraw's catalogue read is in flight.
        name.fill('Fictional unsaved department')
        leave_asks(page, 'department')
        # Refuse the in-flight background redraw read with 403.
        held.pop().fulfill(status=403, json={'error': {'code': 'FORBIDDEN', 'message': 'Not available for your role.'}})
        settled()
        # The form keeps its typed value and unsaved guard, with the refusal notice shown beside it.
        expect(name).to_have_value('Fictional unsaved department')
        notice = page.locator('#main > .redraw-failed')
        expect(notice).to_have_count(1)
        expect(notice).to_have_attribute('role', 'status')
        expect(notice).to_contain_text('Not available for your role.')
        leave_asks(page, 'department')
        expect(name).to_have_value('Fictional unsaved department')
        # Discarding edits lets a clean redraw replace the form and clear the refusal notice.
        bar = page.get_by_role('region', name='Unsaved changes', exact=True)
        bar.get_by_role('button', name='Discard', exact=True).click()
        bar.get_by_role('button', name='Discard?', exact=True).click()
        settled()
        expect(page.locator('#main > .redraw-failed')).to_have_count(0)
        expect(name).not_to_have_value('Fictional unsaved department')
    finally:
        for route in held:
            route.continue_()
        context.close()


@pytest.mark.parametrize('held_first', [False, True], ids=['one_update', 'with_one_held_back'])
def test_a_refusal_before_the_redraw_is_told_like_one_in_it(browser, live_server, held_first):
    """Someone else changes people: the refresh reads the lists before it draws, and that read is refused. The person
    sees the reason beside their form, keeps what they typed and is asked before leaving, as when the redraw is refused.
    The refused lists are not asked for again: a second answer that fails for a moment would hide the reason."""
    context, page = sign_in(browser, live_server, 'admin')
    held, again = [], []

    def lists(route):
        if held:
            again.append(route.request.url)
            route.fulfill(status=503, json={})
        else:
            held.append(route)
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'configuration/department')
        name = page.get_by_label('Department name', exact=True)
        if held_first:
            name.focus()
            someone_changed('settings')
            name.evaluate('el => el.blur()')
        page.route(CATALOGUES, lists)
        someone_changed('people')
        wait_held(page, held)
        name.fill('Fictional unsaved department')
        held[0].fulfill(status=403, json=REFUSED)
        settled()
        notice = page.locator('#main > .redraw-failed')
        expect(notice).to_contain_text('Not available for your role.')
        assert again == []
        page.unroute(CATALOGUES)
        expect(notice).to_have_attribute('role', 'status')
        expect(page.locator('#main > .stale-banner')).to_have_count(0)
        expect(name).to_have_value('Fictional unsaved department')
        leave_asks(page, 'department')
        expect(name).to_have_value('Fictional unsaved department')
        bar = page.get_by_role('region', name='Unsaved changes', exact=True)
        bar.get_by_role('button', name='Discard', exact=True).click()
        bar.get_by_role('button', name='Discard?', exact=True).click()
        settled()
        expect(notice).to_have_count(0)
        expect(name).not_to_have_value('Fictional unsaved department')
    finally:
        context.close()


def test_a_refusal_for_a_page_left_meanwhile_stays_off_the_page_opened_since(browser, live_server):
    """Someone else changes people while Configuration is open; the person opens Messages before that read is refused.
    (Home keeps what it shows whatever a redraw meets, so it would not tell.)"""
    context, page = sign_in(browser, live_server, 'admin')
    held = []
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'configuration/department')
        page.route(CATALOGUES, lambda route: held.append(route))
        someone_changed('people')
        wait_held(page, held)
        navigate(page, 'inbox')
        assert len(held) == 1
        page.locator('#main > *').first.evaluate("el => { el.dataset.testSame = 'yes'; }")
        held[0].fulfill(status=403, json=REFUSED)
        settled()
        expect(page.get_by_text('Not available for your role.')).to_have_count(0)
        expect(page.locator('#main > .stale-banner, #main > .redraw-failed')).to_have_count(0)
        expect(page.locator('#main > [data-test-same]')).to_have_count(1)
    finally:
        context.close()


def test_a_refresh_that_could_not_read_is_made_up_by_the_next_update_of_another_kind(browser, live_server):
    """The account could not be read when someone else changed the settings: the next update, of the rules, reads it."""
    context, page = sign_in(browser, live_server, 'admin')
    try:
        someone_changed, settled = live_changes(page)
        navigate(page, 'configuration/department')
        page.route('**/api/me', lambda route: route.fulfill(status=503, json={}))
        someone_changed('settings')
        expect(page.locator('#main > .stale-banner')).to_contain_text('Couldn’t refresh')
        page.unroute('**/api/me')
        settled()
        with page.expect_response(lambda r: r.url.endswith('/api/me') and r.ok):
            someone_changed('rules')
        settled()
        expect(page.locator('#main > .stale-banner')).to_have_count(0)
    finally:
        context.close()

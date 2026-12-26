"""Switching drafts (#4609): one sees which draft the pointer is on, and a click answers before the server does."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, route_fetch, sign_in, view_settings, wait_until  # noqa: F401
from .test_browser_score_review import DRAWN

pytestmark = pytest.mark.browser

LOOK = """row => {
  const paint = c => { const x = Object.assign(document.createElement('canvas'), {width: 1, height: 1}).getContext('2d');
    x.fillStyle = c; x.fillRect(0, 0, 1, 1); return [...x.getImageData(0, 0, 1, 1).data].slice(0, 3); };
  const light = rgb => { const [r, g, b] = rgb.map(v => (v /= 255) <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4);
    return .2126 * r + .7152 * g + .0722 * b; };
  const s = getComputedStyle(row), a = light(paint(s.outlineColor)), b = light(paint(getComputedStyle(row.closest('.picker')).backgroundColor));
  return {box: s.outlineStyle, contrast: (Math.max(a, b) + .05) / (Math.min(a, b) + .05)}; }"""


def drafts(h):
    """Three drafts of one week, each with a session."""
    return [h.shift(h.workspace(name))['workspace'] for name in ('Alpha draft', 'Beta draft', 'Gamma draft')]


def open_list(page):
    page.locator('.rota-switcher').click()
    picker = page.get_by_role('dialog', name='Drafts', exact=True)
    expect(picker).to_be_visible()
    return picker


def row(picker, name):
    return picker.get_by_role('option').filter(has=picker.page.get_by_text(name, exact=True))


def reads_of(workspace):
    return re.compile(rf"/api/workspaces/{workspace['id']}([/?]|$)")


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_the_draft_under_the_pointer_is_boxed_and_the_open_one_is_not(browser, live_server, h, theme):
    alpha, _beta, _gamma = drafts(h)
    context, page = sign_in(browser, live_server, 'coordinator', color_scheme=theme)
    try:
        navigate(page, 'planner/' + alpha['id'])
        picker = open_list(page)
        row(picker, 'Gamma draft').hover()
        expect(picker.locator('.picker-row.active')).to_have_count(1)
        look = row(picker, 'Gamma draft').evaluate(LOOK)
        assert look['box'] == 'solid' and look['contrast'] >= 3, look
        assert row(picker, 'Alpha draft').evaluate(LOOK)['box'] == 'none'
        expect(row(picker, 'Alpha draft').locator('.picker-tick .icon')).to_have_count(1)
        # Its dates and its state are in the row.
        expect(row(picker, 'Gamma draft').locator('.picker-hint')).to_contain_text('–')
        expect(row(picker, 'Gamma draft').locator('.draft-marks')).to_contain_text('Draft')
        # The arrow keys go on from the row under the pointer, here the middle one of the three.
        search, options, on = picker.get_by_role('combobox', name='Search Drafts'), picker.get_by_role('option'), re.compile(r'\bactive\b')
        expect(options.nth(1)).to_contain_text('Beta draft')
        options.nth(1).hover()
        for key, at in (('ArrowDown', 2), ('ArrowUp', 1), ('ArrowUp', 0)):
            search.press(key)
            expect(options.nth(at)).to_have_class(on)
            expect(picker.locator('.picker-row.active')).to_have_count(1)
    finally:
        context.close()


def test_a_click_answers_before_the_server_and_the_second_choice_wins(browser, live_server, h):
    alpha, beta, gamma = drafts(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner/' + alpha['id'])
        bar, view = page.locator('.planner-bar'), page.locator('#schedule-view')
        expect(bar.get_by_role('button', name='Submit for review…')).to_be_visible()
        with holding(page) as held:
            held.hold(reads_of(beta))
            held.hold(reads_of(gamma))
            row(open_list(page), 'Beta draft').click()
            # Nothing of Beta has been answered: its name stands there, its grid is on the way, nothing of Alpha is left to edit.
            expect(page.locator('.rota-switcher .rota-name')).to_have_text('Beta draft')
            expect(page.get_by_role('heading', level=1)).to_have_text('Beta draft')  # beside the button, not in it (#4700)
            expect(page.get_by_role('dialog', name='Drafts', exact=True)).to_have_count(0)
            expect(page.locator('#main .planner-main .loading')).to_be_visible()
            expect(view).to_have_count(0)
            expect(bar.get_by_role('button')).to_have_count(1)
            wait_until(page, lambda: held[reads_of(beta)], 'Beta was never asked for')
            picker = open_list(page)
            expect(row(picker, 'Beta draft')).to_have_attribute('aria-selected', 'true')
            expect(picker.get_by_role('button', name=re.compile('^New private draft'))).to_have_count(0)
            row(picker, 'Gamma draft').click()
            expect(page.locator('.rota-switcher .rota-name')).to_have_text('Gamma draft')
            # The first choice answers first, to the last of its own reads: it is not drawn, nor does it ask for more.
            more, part = [], f"/api/workspaces/{beta['id']}/parts?part="
            page.on('request', lambda r: more.append(r.url) if '/api/schedule/sessions' in r.url else None)
            with page.expect_response(lambda r: part + 'shifts' in r.url) as sessions, \
                    page.expect_response(lambda r: part + 'validation' in r.url) as findings:
                held.release(reads_of(beta))
            sessions.value.finished()
            findings.value.finished()
            page.evaluate(DRAWN)
            assert more == []
            expect(view).to_have_count(0)
            expect(page.locator('.rota-switcher .rota-name')).to_have_text('Gamma draft')
            held.release(reads_of(gamma))
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=45000)
        expect(view).to_be_visible()
        expect(page.locator('.rota-switcher .rota-name')).to_have_text('Gamma draft')
        expect(bar.get_by_role('button', name='Submit for review…')).to_be_visible()
        assert gamma['id'] in page.evaluate('location.hash')
    finally:
        context.close()


def test_view_settings_stays_open_while_its_layers_choose_drafts(browser, live_server, h):
    alpha, beta, gamma = drafts(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner/' + alpha['id'])
        heading, view = page.locator('.rota-switcher .rota-name'), page.locator('#schedule-view')
        layers = view_settings(page, 'Layers')
        with holding(page) as held:
            held.hold(reads_of(beta))
            held.hold(reads_of(gamma))
            # Several choices in a row, the second before the first has been read.
            for name in ('Beta draft', 'Gamma draft'):
                layers.get_by_role('radio', name=re.compile('^' + name)).check()
                expect(heading).to_have_text(name)
                expect(page.locator('#main .planner-main .loading')).to_be_visible()
                page.evaluate(DRAWN)
                expect(layers).to_be_visible()
            wait_until(page, lambda: held[reads_of(gamma)], 'Gamma was never asked for')
            expect(layers).to_be_visible()
        expect(view).to_be_visible(timeout=45000)
        expect(heading).to_have_text('Gamma draft')
        layers.get_by_role('radio', name=re.compile('^No draft')).check()
        expect(heading).to_have_text('Schedule')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=45000)
        expect(view).to_be_visible()
        assert page.evaluate('location.hash').endswith('edit=none')
        # It belongs to the new page's button, which gets the focus back.
        button = page.get_by_role('button', name=re.compile('^View settings'))
        expect(button).to_have_attribute('aria-expanded', 'true')
        expect(layers).to_be_visible()
        page.keyboard.press('Escape')
        expect(layers).to_have_count(0)
        expect(button).to_be_focused()
    finally:
        context.close()


def test_a_draft_that_does_not_open_says_so_and_can_be_tried_again(browser, live_server, h):
    alpha, beta, _gamma = drafts(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner/' + alpha['id'])
        page.route(reads_of(beta), lambda route: route.fulfill(status=503, json={'code': 'UNAVAILABLE', 'message': 'Not now'}))
        row(open_list(page), 'Beta draft').click()
        failed = page.locator('#main [role=alert]')
        expect(failed).to_be_visible(timeout=45000)
        expect(page.locator('.rota-switcher .rota-name')).to_have_text('Beta draft')
        expect(page.locator('#schedule-view')).to_have_count(0)
        page.unroute(reads_of(beta))
        page.locator('#main').get_by_role('button', name=re.compile('^(Retry|Try again)')).click()
        expect(page.locator('#schedule-view')).to_be_visible(timeout=45000)
        expect(page.locator('.rota-switcher .rota-name')).to_have_text('Beta draft')
    finally:
        context.close()


def test_a_pick_asks_for_everything_together_and_nothing_of_the_draft_left(browser, live_server, h):
    alpha, beta, _gamma = drafts(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner/' + alpha['id'])
        picker = open_list(page)
        asked, lists = [], re.compile(r'/api/workspaces\?')
        page.on('request', lambda r: asked.append(r.url))
        with holding(page) as held:
            for pattern in (lists, reads_of(beta), re.compile(r'/api/schedule/sessions\?')):
                held.hold(pattern)
            row(picker, 'Beta draft').click()
            # None has been answered, the rota list included: all are on their way.
            for part in (r'/api/workspaces\?', f"{beta['id']}\\?view=compact", 'part=shifts', 'part=validation', r'/api/schedule/sessions\?'):
                wait_until(page, lambda part=part: any(re.search(part, url) for url in asked), f'{part} was not asked at the click', 10)
        expect(page.locator('#schedule-view [data-assignment]')).to_have_count(1, timeout=45000)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        for part in (r'view=compact', 'part=shifts', 'part=validation', r'/api/schedule/sessions\?'):
            assert len([url for url in asked if re.search(part, url)]) == 1, (part, asked)
        assert not [url for url in asked if f"{alpha['id']}?view=compact" in url], asked
    finally:
        context.close()


def test_a_draft_changed_since_the_list_was_read_opens_as_it_is_now(browser, live_server, h):
    alpha, beta, _gamma = drafts(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner/' + alpha['id'])
        picker = open_list(page)
        old = {}
        # Its sessions answer as they were before the change, everything else as it is now.
        def earlier(route):
            route.fulfill(response=old['reply']) if 'reply' in old else route.continue_()
        old['reply'] = page.request.get(f"{live_server}/api/workspaces/{beta['id']}/parts?part=shifts&start=2026-10-04&end=2026-10-11&offset=0")
        assert old['reply'].ok
        page.route(re.compile('part=shifts'), earlier)
        h.shift(h.detail(beta)['workspace'], '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')
        row(picker, 'Beta draft').click()
        expect(page.locator('#schedule-view [data-assignment]')).to_have_count(2, timeout=45000)
    finally:
        context.close()


def test_a_draft_no_longer_yours_opens_the_schedule_without_it(browser, live_server, h):
    alpha, beta, _gamma = drafts(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner/' + alpha['id'])
        picker = open_list(page)
        def gone(route):
            route.fulfill(status=404, json={'code': 'NOT_FOUND', 'message': 'Not found'})
        def without(route):
            reply = route_fetch(route)
            body = reply.json()
            route.fulfill(response=reply, json={**body, 'workspaces': [w for w in body['workspaces'] if w['id'] != beta['id']]})
        page.route(reads_of(beta), gone)
        page.route(re.compile(r'/api/workspaces\?'), without)
        row(picker, 'Beta draft').click()
        expect(page.get_by_text('That rota is not available. Showing the schedule without it.')).to_be_visible(timeout=45000)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=45000)
        expect(page.locator('.rota-switcher .rota-name')).not_to_have_text('Beta draft')
        expect(page.locator('#schedule-view [data-assignment]')).to_have_count(0)
    finally:
        context.close()

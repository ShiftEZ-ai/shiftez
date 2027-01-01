"""The rule page is drawn again while someone is using it: page, top bar and line panel always belong to one draw, so
every edit counts in the bar and reaches the proposal (real server, real browser)."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, wait_held  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import reason, themed
from .test_rule_catalogue_api import approve, line, person, propose

pytestmark = [pytest.mark.browser, pytest.mark.todays_rules]
ENTRY = 'rest_after_duty_run'


@pytest.fixture
def two_lines(h):
    flag(h, legacy=False)
    rows = [line(who=person(p), numbers={'min': {'value': hours, 'level': 'mandatory'}},
                 settings={ENTRY: {'assignment_type_ids': [h.seed['type']], 'run_days': 2}}) for hours, p in ((12, h.seed['people'][0]), (14, h.seed['people'][1]))]
    approve(h, propose(h, ENTRY, rows, catalogue_version=2)['record'])
    return rows


def drawn_again_while_busy(page, h, rows):
    """Opens the first line and its settings; a change from elsewhere draws the page again, and that draw ends now."""
    navigate(page, f"rules/{ENTRY}/{rows[0]['id']}")
    panel = page.locator('.rc-line-panel')
    edit = panel.get_by_role('button', name='Edit…', exact=True)
    expect(edit).to_be_visible()
    held, over = [], []

    def hold(route):
        if over:
            route.continue_()
        else:
            held.append(route)
    page.route(re.compile(r'/api/rules/catalogue/[^/]+/detail'), hold)
    page.wait_for_function("() => !document.querySelector('#main [aria-busy=true]')")
    h.command('admin', 'catalogue.create', {'catalogue': 'tags', 'value': {'name': 'Synthetic', 'labels': ['people']}, 'reason': 'Synthetic change'})
    page.locator('#main h2').first.click()  # nothing typed, nothing focused: the page takes the change in
    page.evaluate("() => {dispatchEvent(new Event('online'));}")
    wait_held(page, held)
    edit.click()
    settings = page.locator('.rc-settings')
    expect(settings).to_be_visible()
    over.append(True)
    with page.expect_response(lambda r: '/detail' in r.url):
        for route in held:
            route.continue_()
    page.evaluate('() => new Promise(done => setTimeout(() => requestAnimationFrame(() => requestAnimationFrame(done)), 500))')
    return panel, settings


def edit_in_panel(panel, settings, days):
    settings.get_by_role('spinbutton', name=re.compile('^Minimum days in the run')).fill(days)
    settings.get_by_role('button', name='Keep', exact=True).click()
    expect(settings).to_have_count(0)
    panel.get_by_role('button', name='Keep change', exact=True).click()


def edit_in_table(page, row, hours):
    page.locator(f'#main tr[data-line="{row["id"]}"]').get_by_role('cell', name=re.compile('^Min: ')).click()
    editor = page.get_by_role('dialog', name=re.compile('^Edit Min'))
    editor.get_by_role('spinbutton').first.fill(hours)
    editor.get_by_role('button', name='Save', exact=True).click()
    expect(editor).to_have_count(0)


def bar(page, changes):
    return expect(page.locator('.topbar').get_by_role('button', name=f'Propose {changes} change' + ('' if changes == 1 else 's'), exact=True))


def proposed(h):
    entry = next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2&include_hidden=true')['entries'] if e['id'] == ENTRY)
    return entry['proposed'] and sorted((x['numbers']['min']['value'], x['settings'][ENTRY]['run_days']) for x in entry['proposed']['definition']['rule']['lines'])


def propose_both(page, h):
    bar(page, 2).to_be_visible()
    page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d')).click()
    reason(page, 'Two changes', 'Propose')
    expect(page.locator('#main .rc-waiting')).to_contain_text('waiting for approval')
    assert proposed(h) == [(12, 3), (15, 2)]


@pytest.mark.parametrize('first', ['panel', 'table'])
def test_two_edits_after_a_second_draw_are_both_proposed(browser, live_server, h, two_lines, first):
    context, page = themed(browser, live_server, 'coordinator', 1440, 'light')
    try:
        panel, settings = drawn_again_while_busy(page, h, two_lines)
        if first == 'panel':
            edit_in_panel(panel, settings, '3')
            bar(page, 1).to_be_visible()
            panel.get_by_role('button', name='Close panel', exact=True).click()
            edit_in_table(page, two_lines[1], '15')
        else:
            settings.get_by_role('button', name='Cancel', exact=True).click()
            expect(settings).to_have_count(0)
            edit_in_table(page, two_lines[1], '15')
            bar(page, 1).to_be_visible()
            panel.get_by_role('button', name='Edit…', exact=True).click()
            edit_in_panel(panel, settings, '3')
        propose_both(page, h)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_keep_works_in_settings_opened_before_a_second_draw(browser, live_server, h, two_lines):
    context, page = themed(browser, live_server, 'coordinator', 1440, 'light')
    try:
        panel, settings = drawn_again_while_busy(page, h, two_lines)
        edit_in_panel(panel, settings, '3')
        expect(panel.locator('.rc-lp-settings li').filter(has_text='Minimum days in the run').locator('b')).to_have_text('3')
        bar(page, 1).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_line_opened_from_its_row_follows_the_page_drawn_again(browser, live_server, h, two_lines):
    """Nobody is busy, so the second draw is shown at once: the panel, which has no address, goes with it."""
    context, page = themed(browser, live_server, 'coordinator', 1440, 'light')
    try:
        navigate(page, f'rules/{ENTRY}')
        page.locator(f'#main tr[data-line="{two_lines[0]["id"]}"] td').nth(1).click()
        panel = page.locator('.rc-line-panel')
        edit = panel.get_by_role('button', name='Edit…', exact=True)
        expect(edit).to_be_visible()
        page.evaluate("() => {document.querySelector('#main table').dataset.earlier = '';}")
        h.command('admin', 'catalogue.create', {'catalogue': 'tags', 'value': {'name': 'Synthetic', 'labels': ['people']}, 'reason': 'Synthetic change'})
        page.locator('#main h2').first.click()
        page.evaluate("() => {dispatchEvent(new Event('online'));}")
        expect(page.locator('#main table[data-earlier]')).to_have_count(0)
        expect(page.locator('#main tr[data-line]')).to_have_count(2)
        edit.click()
        edit_in_panel(panel, page.locator('.rc-settings'), '3')
        bar(page, 1).to_be_visible()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        edit_in_table(page, two_lines[1], '15')
        propose_both(page, h)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_an_edit_made_while_propose_is_checking_is_proposed_too(browser, live_server, h, two_lines):
    context, page = themed(browser, live_server, 'coordinator', 1440, 'light')
    held = []
    try:
        panel, settings = drawn_again_while_busy(page, h, two_lines)
        edit_in_panel(panel, settings, '3')
        panel.get_by_role('button', name='Close panel', exact=True).click()
        bar(page, 1).to_be_visible()
        page.evaluate("() => new Promise(done => setTimeout(done, 1500))")  # the edit's own check is no longer shared

        def hold(route):  # only the check that Propose starts
            if held:
                route.continue_()
            else:
                held.append(route)
        page.route(re.compile(r'/api/rules/catalogue/[^/]+/check'), hold)
        page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d')).click()
        wait_held(page, held)
        edit_in_table(page, two_lines[1], '15')
        bar(page, 2).to_be_visible()
        held[0].continue_()
        dialog = page.get_by_role('dialog', name=re.compile('^Propose 2 changes to '))
        expect(dialog).to_contain_text('Staff 01(test)')
        expect(dialog).to_contain_text('Staff 02(test)')
        reason(page, 'Two changes', 'Propose')
        expect(page.locator('#main .rc-waiting')).to_contain_text('waiting for approval')
        assert proposed(h) == [(12, 3), (15, 2)]
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('first', ['panel', 'table'])
def test_two_edits_after_a_refresh_that_failed_and_one_that_did_not(browser, live_server, h, two_lines, first):
    """The first refresh fails while the settings are open, the next one ends well while they still are."""
    context, page = themed(browser, live_server, 'coordinator', 1440, 'light')
    failing, failed, later = [], [], []

    def rules(route):
        if failing and route.request.method == 'GET':
            failed.append(route.request.url)
            route.fulfill(status=500, json={'error': {'code': 'INTERNAL_ERROR', 'message': 'Synthetic fault'}})
        else:
            route.continue_()

    def tag(name):
        h.command('admin', 'catalogue.create', {'catalogue': 'tags', 'value': {'name': name, 'labels': ['people']}, 'reason': 'Synthetic change'})
        page.evaluate("() => {dispatchEvent(new Event('online'));}")
    try:
        navigate(page, f"rules/{ENTRY}/{two_lines[0]['id']}")
        panel, settings = page.locator('.rc-line-panel'), page.locator('.rc-settings')
        edit = panel.get_by_role('button', name='Edit…', exact=True)
        expect(edit).to_be_visible()
        page.route(re.compile(r'/api/rules/catalogue(/[^/]+/detail)?(\?|$)'), rules)
        failing.append(True)
        page.locator('#main h2').first.click()
        tag('Synthetic_one')
        wait_held(page, failed)
        edit.click()
        expect(settings).to_be_visible()
        page.evaluate('() => new Promise(done => setTimeout(done, 1500))')  # the failed refresh ends now
        failing.clear()
        page.on('response', lambda r: later.append(r.url) if '/api/rules/catalogue' in r.url and r.ok else None)
        tag('Synthetic_two')
        page.evaluate('() => new Promise(done => setTimeout(done, 2500))')  # read at once, or once the settings are closed
        if not settings.count():
            edit.click()
        if first == 'panel':
            edit_in_panel(panel, settings, '3')
            bar(page, 1).to_be_visible()
            panel.get_by_role('button', name='Close panel', exact=True).click()
            edit_in_table(page, two_lines[1], '15')
        else:
            settings.get_by_role('button', name='Cancel', exact=True).click()
            expect(settings).to_have_count(0)
            edit_in_table(page, two_lines[1], '15')
            bar(page, 1).to_be_visible()
            edit.click()
            edit_in_panel(panel, settings, '3')
        propose_both(page, h)
        assert failed and later
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('moved', ['', 'Tab', 'Menu'], ids=['waits', 'tab', 'menu'])
def test_a_linked_lines_panel_leaves_the_focus_to_someone_who_went_on(browser, live_server, two_lines, moved):
    """The panel comes with its page, a read after the link was opened. Only a person still waiting for it is taken into it."""
    context, page = themed(browser, live_server, 'coordinator', width=390 if moved == 'Menu' else 1440)
    held, over = [], []

    def hold(route):
        if over:
            route.continue_()
        else:
            held.append(route)
    try:
        page.route(re.compile(r'/api/rules/catalogue/[^/]+/detail'), hold)
        page.evaluate('address => {location.hash = address;}', f"rules/{ENTRY}/{two_lines[0]['id']}")
        wait_held(page, held)
        if moved == 'Tab':
            page.keyboard.press('Tab')
        elif moved == 'Menu':
            page.get_by_role('button', name='Menu', exact=True).click()
            expect(page.get_by_role('dialog', name='Menu', exact=True)).to_be_visible()
        there = page.evaluate_handle('() => document.activeElement')
        assert there.evaluate("at => !at.matches('body, #main')") is bool(moved)
        over.append(True)
        for route in held:
            route.continue_()
        panel = page.locator('.rc-line-panel')
        expect(panel).to_be_visible()
        if not moved:
            expect(panel.locator(':focus')).to_have_count(1)
            return
        assert there.evaluate('at => at === document.activeElement'), 'the panel took the focus'
        page.keyboard.press('Escape')
        if moved == 'Menu':  # Escape closes the menu first, and the panel is still there
            expect(page.locator('.sidebar')).to_be_hidden()  # it has slid away
            expect(panel).to_be_visible()
            panel.get_by_role('button', name='Close panel', exact=True).click()
            expect(page.locator('#main')).to_be_focused()  # the menu it was opened from is closed
        expect(panel).to_have_count(0)
        assert moved == 'Menu' or there.evaluate('at => at === document.activeElement')
        expect(page).to_have_url(re.compile(f'#rules/{ENTRY}$'))
    finally:
        context.close()

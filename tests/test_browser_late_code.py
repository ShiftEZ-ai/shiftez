"""What a press opens whose code comes late (lazy.ts): it opens only where the person still is, the last press wins, and
nothing that needs that code is shown without it."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, live_server, navigate, reads_settled, sign_in, wait_until  # noqa: F401
from .test_browser_exception_states import ask, day

pytestmark = pytest.mark.browser
# A saving connection loads no code ahead (lazy.ts warm).
SAVING = "Object.defineProperty(navigator,'connection',{value:{saveData:true,addEventListener(){}},configurable:true})"


def file(name):
    return re.compile(rf'/assets/[0-9a-f]{{64}}/{name}-\w+\.js$')


@pytest.fixture
def held(browser, live_server):
    """Opens a page for `role` at `route` with the script `name` held; `come()` lets it arrive and run."""
    contexts = []

    def opened(role, route, name):
        context, page = sign_in(browser, live_server, role)
        contexts.append(context)
        waiting = []
        page.add_init_script(SAVING)
        # Held only from here on: the page before may be loading the same file ahead, and what it asked for ends with it.
        page.reload()
        page.route(file(name), lambda route: waiting.append(route))
        navigate(page, route)
        reads_settled(page, waiting)  # a panel of the page itself asks for its code at once

        def come():
            wait_until(page, lambda: bool(waiting), f'{name} asked for')
            for route in waiting:
                with page.expect_response(route.request.url):
                    route.continue_()
            # The module has run once a later import of it settles.
            page.evaluate('url => import(url).then(() => new Promise(r => requestAnimationFrame(() => setTimeout(r, 0))))', waiting[0].request.url)
        return page, come
    yield opened
    for context in contexts:
        context.close()


def test_a_late_form_does_not_open_on_another_page(held):
    page, come = held('admin', 'people', 'forms')
    page.get_by_role('button', name='New person').first.click()
    page.evaluate("location.hash='#inbox'")
    expect(page.get_by_role('heading', name='Inbox', exact=True)).to_be_visible()
    come()
    expect(page.locator('dialog[open]')).to_have_count(0)
    # On the page that has it, the same press opens it.
    navigate(page, 'people')
    page.get_by_role('button', name='New person').first.click()
    expect(page.locator('dialog[open]')).to_have_count(1)


def test_a_late_form_leaves_the_field_the_person_writes_in(held):
    page, come = held('admin', 'people', 'forms')
    page.get_by_role('button', name='New person').first.click()
    search = page.locator('main input[type=search]').first
    search.click()
    search.press_sequentially('clin')
    come()
    search.press_sequentially('ician')
    expect(search).to_have_value('clinician')
    expect(page.locator('dialog[open]')).to_have_count(0)


def test_a_late_form_of_a_closed_panel_does_not_open_and_one_waited_for_does(held):
    page, come = held('admin', 'people', 'forms')
    panel, edit = page.locator('.side-panel'), re.compile('^Edit ')
    row = page.locator('main tbody tr').first
    row.click()
    panel.get_by_role('button', name=edit).first.click()
    page.keyboard.press('Escape')
    expect(panel).to_have_count(0)
    come()
    expect(page.locator('dialog[open]')).to_have_count(0)
    row.click()
    panel.get_by_role('button', name=edit).first.click()
    expect(page.locator('dialog[open]')).to_have_count(1)


def test_a_late_form_does_not_open_over_the_next_persons_panel(held):
    """The panel stays and shows somebody else: what was pressed for the person before is not opened beside them."""
    page, come = held('admin', 'people', 'forms')
    panel = page.locator('.side-panel')
    page.locator('main tbody tr').first.click()
    name = panel.locator('h1, h2').first
    before = name.inner_text()
    panel.get_by_role('button', name=re.compile('Add rank')).first.click()
    panel.get_by_role('button', name=re.compile('^Next')).first.click()
    expect(name).not_to_have_text(before)
    come()
    expect(page.locator('dialog[open]')).to_have_count(0)
    panel.get_by_role('button', name=re.compile('Add rank')).first.click()
    expect(page.locator('dialog[open]')).to_have_count(1)


def test_of_two_presses_whose_code_is_late_the_last_opens(held):
    """People opens a person from a code of its own (people_pages): the one pressed last is the one shown."""
    page, come = held('coordinator', 'schedule', 'people_pages')
    names = page.evaluate("async () => (await (await fetch('/api/catalogues')).json()).people.slice(0,2).map(p => p.display_name)")
    for name in names:
        page.keyboard.press('Control+k')
        field = page.get_by_role('combobox', name='Search pages, people and actions')
        field.fill(name)
        page.get_by_role('option').filter(has_text=name).first.click()
    come()
    expect(page.locator('.side-panel')).to_have_count(1)
    expect(page.locator('.side-panel h2').first).to_contain_text(names[1])


def test_the_approval_of_an_exception_names_whom_the_rule_covers(held, h):
    person = h.seed['people'][0]
    policy = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'day'}, scope={'person_ids': [person]}, exception=True)
    ask(h, policy, day(1), day(4))
    page, come = held('approver', f'people?open={person}', 'rules_pages')
    page.locator('.side-panel').get_by_role('tab', name=re.compile('Rules')).click()
    page.get_by_role('button', name='Approve exception').click()
    come()
    dialog = page.get_by_role('dialog', name='Approve bounded exception')
    expect(dialog).to_contain_text('Applies to ')
    expect(dialog).not_to_contain_text('[object')


def as_sheet(page):
    page.get_by_role('button', name='View settings').first.click()
    page.locator('.popover').get_by_text('Sheet', exact=True).click()
    page.keyboard.press('Escape')


def test_the_sheet_of_people_offers_the_tags_a_person_has(browser, live_server, h):
    h.configure('tags', {'name': 'synthetic-night', 'labels': ['people']})
    person = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == h.seed['people'][0])
    h.command('admin', 'catalogue.update', {'catalogue': 'people', 'value': {
        **{k: person[k] for k in ('display_name', 'active')}, 'tags': ['synthetic-night']}, 'reason': 'Test setup'}, person['id'], person['revision'])
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'people')
        as_sheet(page)
        grid = page.locator('.sheet-grid')
        expect(grid).to_be_visible()
        grid.locator('td.cell').filter(has_text='synthetic-night').first.dblclick()
        page.keyboard.press('Enter')
        chosen = page.get_by_role('option', selected=True)
        expect(chosen).to_have_count(1)
        expect(chosen).to_contain_text('synthetic-night')
    finally:
        context.close()


def test_a_sheet_that_does_not_come_leaves_the_table_the_person_went_back_to(held):
    page, _ = held('admin', 'people', 'sheet')
    waiting = []
    page.route(file('sheet'), lambda route: waiting.append(route))
    table = page.locator('main table tbody tr')
    as_sheet(page)
    wait_until(page, lambda: bool(waiting), 'the Sheet asked for')
    page.get_by_role('button', name='View settings').first.click()
    page.locator('.popover').get_by_text('Table', exact=True).click()
    page.keyboard.press('Escape')
    expect(table.first).to_be_visible()
    rows = table.count()
    with page.expect_event('requestfailed'):
        waiting[0].abort()
    reads_settled(page)
    page.clock.run_for(300)
    reads_settled(page)
    assert table.count() == rows
    expect(page.get_by_text('Couldn’t load the Sheet')).to_have_count(0)


def test_a_layout_a_release_has_taken_away_opens_on_the_newer_app(browser, live_server):
    """Week to Day needs a file of its own (schedule_layouts.ts). Gone since a release, the page moves onto the new one."""
    context, page = sign_in(browser, live_server, 'coordinator')
    gone = []
    try:
        page.add_init_script(SAVING)
        page.goto(live_server + '/#schedule/week?look=new')
        page.reload()
        # From here on, not before: the page before the reload fetches ahead, and would use up the one failure.
        page.route(file('schedule_layouts'), lambda route: (gone.append(1), route.abort()) if not gone else route.continue_())
        # The server's page names another build, to the app that asks for it; the reload itself gets the page as it is.
        page.route(live_server + '/', lambda route: route.fulfill(content_type='text/html', body=f'<script src="/assets/{"b" * 64}/start.js">')
                   if route.request.resource_type == 'fetch' else route.continue_())
        expect_loaded(page, 'schedule')
        page.evaluate('window.before = true')
        page.get_by_role('tab', name='Day', exact=True).click()
        page.wait_for_function('() => !window.before')
        expect_loaded(page, 'schedule')
        expect(page.get_by_role('tab', name='Day', exact=True)).to_have_attribute('aria-selected', 'true')
        expect(page.locator('#schedule-view .sd-host .loading')).to_have_count(0)
        expect(page.get_by_text('Failed to fetch')).to_have_count(0)
        assert gone == [1]
    finally:
        context.close()


def test_a_panel_whose_code_is_late_stands_there_and_says_that_it_loads(held):
    page, come = held('operator', 'system/operations', 'monitor_connection')
    panel, below = page.locator('.monitor-connection'), page.get_by_role('heading', name='Host status & alerts')
    expect(panel.get_by_role('heading', name='Monitor connection')).to_be_visible()
    expect(panel.locator('.loading')).to_contain_text('Loading the monitor connection…')
    before = below.bounding_box()['y']
    come()
    expect(panel.get_by_role('button', name='Connect a monitor')).to_be_visible()
    expect(panel.locator('.loading')).to_have_count(0)
    moved = below.bounding_box()['y'] - before
    assert moved < panel.bounding_box()['height'] / 2, moved


ANIMATION = 'configuration/auto_schedule?tab=animation'


def test_the_animation_preview_says_that_it_loads_and_keeps_its_place(held):
    page, come = held('admin', ANIMATION, 'autoschedule_live')
    stage = page.locator('.asl-preview-stage')
    expect(stage.locator('.loading')).to_contain_text('Loading the preview…')
    before = stage.bounding_box()['height']
    come()
    expect(stage.locator('.asl-preview-grid')).to_be_visible()
    expect(stage.locator('.loading')).to_have_count(0)
    after = stage.bounding_box()['height']
    assert abs(after - before) <= 4, (before, after)


def test_an_animation_preview_that_cannot_load_says_so_and_offers_to_try_again(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        page.add_init_script(SAVING)
        page.route(file('autoschedule_live'), lambda route: route.abort('failed'))
        page.reload()
        page.evaluate("address => { location.hash = address; }", ANIMATION)  # navigate() expects a page without an alert
        stage = page.locator('.asl-preview-stage')
        expect(stage).to_contain_text('Couldn’t load the preview.')
        page.unroute(file('autoschedule_live'))
        stage.get_by_role('button', name='Retry').click()
        expect(stage.locator('.asl-preview-grid')).to_be_visible()
        expect(stage).not_to_contain_text('Couldn’t load')
    finally:
        context.close()

"""The new Schedule's links, tabs and List (`?look=new`): a link keeps what it names, Copy link opens the same tab, and
the List is grouped, sorted and given columns by its view, from the settings and from its headings alike."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, sign_in  # noqa: F401
from .test_browser_workbench_schedule import CHANGE

pytestmark = pytest.mark.browser

VIEW = """async path=>{const app=document.querySelector('script[type=module][src*="start.js"]').src;
  const {openPage}=await import(app.replace('start.js','wb_schedule.js'));return path.split('.').reduce((o,k)=>o[k],openPage().store);}"""


def show(page, route):
    from .test_browser_schedule import show
    show(page, route)


def test_the_list_follows_its_view_and_its_headings_change_it(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/list/2026-10-14?edit={d['id']}&look=new")
        table, bar = page.locator('#schedule-view [data-table=planner-list]'), page.locator('.wb-bar')
        save, heads = bar.get_by_role('button', name='Save', exact=True), table.locator('.dt-group-toggle')
        expect(table.locator('tbody tr[data-row]').first).to_be_visible()
        expect(heads).to_have_count(0)
        # Group, Then by and Sort of the settings.
        page.evaluate(CHANGE, {'group': 'status', 'then': 'type', 'sort': [{'key': 'people', 'dir': 'desc'}, {'key': 'time', 'dir': 'asc'}]})
        expect(table.locator('.dt-subgroup').first).to_be_visible()
        expect(table.get_by_role('columnheader', name='People')).to_have_attribute('aria-sort', 'descending')
        # A group closed in the table is the view's, and stays closed when the page is drawn again.
        heads.first.click()
        expect(heads.first).to_have_attribute('aria-expanded', 'false')
        page.evaluate(CHANGE, {'size.density': 'roomy'})
        expect(page.locator('#schedule-view')).to_have_class(re.compile('wg-roomy'))
        expect(heads.first).to_have_attribute('aria-expanded', 'false')
        # A heading's menu writes back to the view.
        table.get_by_role('columnheader', name='Service').locator('.dt-sort').click()
        page.get_by_role('menuitem', name=re.compile('^Sort (ascending|A)')).or_(page.get_by_role('menuitemradio', name=re.compile('^Sort (ascending|A)'))).first.click()
        expect(table.get_by_role('columnheader', name='Service')).to_have_attribute('aria-sort', 'ascending')
        assert page.evaluate(VIEW, 'view.sort') == [{'key': 'service', 'dir': 'asc'}]
        # A hidden column comes back in the settings.
        bar.get_by_role('button', name='Undo changes to this view').click()
        expect(save).to_have_count(0)
        table.get_by_role('columnheader', name='Place').locator('.dt-sort').click()
        page.get_by_role('menuitem', name=re.compile('^Hide')).click()
        expect(table.get_by_role('columnheader', name='Place')).to_have_count(0)
        expect(save).to_be_visible()
        bar.get_by_role('button', name=re.compile('^View settings')).click()
        page.get_by_role('dialog', name='View settings').get_by_role('button', name=re.compile('^Columns')).click()
        page.get_by_role('dialog', name='Columns').get_by_role('button', name=re.compile('Place')).last.click()
        expect(table.get_by_role('columnheader', name='Place')).to_be_visible()
        expect(save).to_have_count(0)
        # A width is the tab's at once.
        table.get_by_role('columnheader', name='Service').locator('.dt-resize').press('ArrowRight')
        expect(save).to_be_visible()
    finally:
        context.close()


def test_links_keep_what_they_name_and_the_empty_card_shows_all(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    person = h.seed['people'][0]
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        bar, strip = page.locator('.wb-bar'), page.locator('.wb-strip')
        chosen = bar.locator('[role=tab][aria-selected=true]')
        # The first opening of the visit.
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&person={person}&look=new")
        expect(strip).to_be_visible()
        assert page.evaluate(VIEW, 'view.filter.conditions')[0]['values'] == [person]
        # Another layout's tab, for the same person.
        show(page, f"schedule/day/2026-10-14?edit={d['id']}&person={person}&look=new")
        expect(chosen).to_have_text(re.compile('^Day'))
        assert page.evaluate(VIEW, 'view.filter.conditions')[0]['values'] == [person]
        # The empty card's Show all takes away a filter only this look has.
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.evaluate(CHANGE, {'status': ['locked']})
        page.locator('#schedule-view').get_by_role('button', name='Show all', exact=True).click()
        expect(strip).to_be_hidden()
        assert page.evaluate(VIEW, 'view.status') == []
        # Copy link names a ready-made tab and the open rota; followed from another tab, it opens it.
        bar.get_by_role('tab', name=re.compile('^Weekly wall')).click()
        expect(chosen).to_have_text(re.compile('^Weekly wall'))
        link = page.evaluate("""async()=>{const app=document.querySelector('script[type=module][src*="start.js"]').src;
          const {openPage}=await import(app.replace('start.js','wb_schedule.js'));return openPage().store.link();}""").split('#')[1]
        assert link.startswith('schedule/v.wall/') and f"edit={d['id']}" in link
        bar.get_by_role('tab', name=re.compile('^Week($|[^l])')).click()
        expect(chosen).to_have_text(re.compile('^Week($|[^l])'))
        show(page, link + '&look=new')
        expect(chosen).to_have_text(re.compile('^Weekly wall'))
        expect(bar.get_by_role('button', name='Save', exact=True)).to_have_count(0)
        # W leaves a Board, which today's page takes for a week.
        page.evaluate(CHANGE, {'layout': 'board', 'columns': 'status', 'group': 'none', 'rows': 'none'})
        expect(page.locator('#schedule-view .wl-host')).to_be_visible()
        page.locator('body').press('w')
        expect(chosen).to_have_text(re.compile('^Week($|[^l])'))
    finally:
        context.close()


def test_a_view_shared_after_the_list_was_read_opens_from_its_link(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        view = h.command('admin', 'table_view.create', {'table_key': 'planner', 'name': 'Shared places', 'scope': 'department',
                                                        'definition': {'planner': {'mode': 'week', 'group_by': 'location'}}})['view']
        show(page, f"schedule/v.{view['id']}/2026-10-14?edit={d['id']}&look=new")
        expect(page.locator('.wb-bar [role=tab][aria-selected=true]')).to_have_text(re.compile('^Shared places'))
        assert page.evaluate(VIEW, 'view.group') == 'location'
    finally:
        context.close()


def test_the_grid_keeps_what_was_closed_and_sized_and_a_session_link_is_never_hidden(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        bar, grid = page.locator('.wb-bar'), page.locator('#schedule-view')
        page.evaluate(CHANGE, {'then': 'location'})
        inner = grid.locator('.wk-subgroup .wk-toggle').first
        inner.click()
        expect(inner).to_have_attribute('aria-expanded', 'false')
        page.evaluate(CHANGE, {'size.density': 'roomy'})
        expect(grid).to_have_class(re.compile('wg-roomy'))
        expect(inner).to_have_attribute('aria-expanded', 'false')
        bar.get_by_role('button', name='Undo changes to this view').click()
        save = bar.get_by_role('button', name='Save', exact=True)
        expect(save).to_have_count(0)
        # The bar is ahead of the grid: a key pressed before the grid is drawn again is lost with the handle it was for.
        expect(grid).not_to_have_class(re.compile('wg-roomy'))
        # A new width shows Save at once, and stays with its tab.
        grid.locator('.wk-head .dt-resize').first.press('ArrowRight')
        expect(save).to_be_visible()
        bar.get_by_role('tab', name=re.compile('^Weekly wall')).click()
        expect(bar.locator('[role=tab][aria-selected=true]')).to_have_text(re.compile('^Weekly wall'))
        expect(save).to_have_count(0)
        # A link to a session is seen past the open tab's quick filters.
        page.evaluate(CHANGE, {'status': ['locked']})
        shift = h.get('coordinator', '/api/workspaces/' + d['id'])['shifts'][0]['id']
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&shift={shift}&look=new")
        assert page.evaluate(VIEW, 'view.status') == []
        # All views says which one opens first.
        bar.locator('[role=tab][aria-selected=true]').click()
        page.get_by_role('dialog', name='View').get_by_role('switch', name='Opens first for me').click()
        page.keyboard.press('Escape')
        bar.get_by_role('button', name=re.compile('^All views')).click()
        expect(page.get_by_role('menuitemradio', name=re.compile('Opens first for you'))).to_have_count(1)
    finally:
        context.close()


def test_staff_are_not_offered_an_empty_filter(browser, live_server, h):
    from .test_browser_schedule import october
    october(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    try:
        show(page, 'schedule/week/2026-10-12?look=new')
        expect(page.locator('.wb-tools [data-page=sort]')).to_be_visible()
        expect(page.locator('.wb-tools [data-page=filter]')).to_have_count(0)
    finally:
        context.close()


def test_a_link_to_the_week_opens_the_week_after_any_other_layout(browser, live_server, h):
    """Staff have no tab of their own for these layouts: Week shows them until a link asks for the week again."""
    from .test_browser_schedule import at
    rota = h.shift(h.workspace('Synthetic duties'), *at(5), people=h.seed['people'][:2])['workspace']
    h.publish(h.lifecycle(rota, 'validate')['workspace'])
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    try:
        chosen, times = page.locator('.wb-bar [role=tab][aria-selected=true]'), page.locator('#schedule-view').get_by_text('08:00')
        for route, open_tab in (('people', 'week'), ('week', 'week'), ('coverage', 'week'), ('month', 'month'), ('week', 'week'), ('timeline', 'week'), ('week', 'week')):
            show(page, f'schedule/{route}/2026-10-05?look=new')
            expect(chosen).to_have_attribute('data-tab', open_tab)
            if route == 'week':
                expect(times.first).to_be_visible()
                assert page.evaluate(VIEW, 'view.layout') == 'grid'
                assert page.evaluate(VIEW, 'dirty') is False
    finally:
        context.close()


def test_a_link_opened_while_the_first_view_still_loads_is_followed(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    person = h.seed['people'][0]
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        views = '**/api/table-views?table=planner*'  # the read both openings wait for
        with holding(page) as held:
            held.hold(views)
            with page.expect_request(views):
                page.goto(f"{live_server}/#schedule/week/2026-10-14?edit={d['id']}&look=new")
            with page.expect_response('**/api/schedule/sessions?*'):  # the second opening is under way
                page.evaluate("at=>{location.hash=at}", f"schedule/month/2026-10-14?edit={d['id']}&person={person}")
            held.release(views)
        expect(page.locator('.wb-bar [role=tab][aria-selected=true]')).to_have_text(re.compile('^Month'), timeout=30000)
        expect(page.locator('.wb-strip')).to_be_visible()
    finally:
        context.close()

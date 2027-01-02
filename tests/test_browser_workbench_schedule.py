"""The new Schedule (`?look=new`): today's Week grid in its new headings. The Schedule opens in it; it keeps every
control of the grid, and names a closed group's sessions that have a problem."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def show(page, route):
    from .test_browser_schedule import show
    show(page, route)


def test_the_schedule_opens_in_the_new_look_and_a_phone_in_todays(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    route = f"schedule/week/2026-10-14?edit={d['id']}"
    for size, new in (({'width': 1440, 'height': 900}, True), ({'width': 390, 'height': 844}, False)):
        context, page = sign_in(browser, live_server, 'coordinator', size, todays_look=False)
        try:
            page.goto(f'{live_server}/#{route}')
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
            expect(page.locator('#schedule-view .loading')).to_have_count(0)
            expect(page.locator('#schedule-view [data-session]').first).to_be_visible()
            expect(page.locator('.wb-bar')).to_have_count(int(new))
            if not new:
                continue
            page.goto(f'{live_server}/#{route}&look=today')
            expect(page.locator('.wb-bar')).to_have_count(0)
            page.goto(f'{live_server}/#{route}')
            page.reload()
            expect(page.locator('#schedule-view [data-session]').first).to_be_visible()
            expect(page.locator('.wb-bar')).to_have_count(0)
        finally:
            context.close()


def test_new_look_is_asked_for_kept_and_left(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        route = f"schedule/week/2026-10-14?edit={d['id']}"
        dressed = page.locator('#schedule-view.wb-schedule .wk-grid')
        show(page, route)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(dressed).to_have_count(0)
        expect(page.locator('.wg-tile')).to_have_count(0)
        show(page, route + '&look=new')
        expect(dressed).to_be_visible()
        # It is kept in this browser, and every control of today's grid is on it.
        page.reload()
        expect(dressed).to_be_visible()
        expect(dressed.locator('.wk-rowhead .wg-tile').first).to_be_visible()
        expect(dressed.locator('button.pchip[data-assignment]').first).to_be_visible()
        expect(dressed.locator('input.wk-check').first).to_be_attached()
        show(page, route + '&look=today')
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(dressed).to_have_count(0)
    finally:
        context.close()


def test_closed_group_names_the_session_to_fix_and_opens_it(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        grid = page.locator('#schedule-view.wb-schedule .wk-grid')
        gap = grid.locator('.pchip.gap').first
        expect(gap).to_be_visible()
        shift = gap.get_attribute('data-shift')
        for toggle in grid.locator('.wk-toggle[aria-expanded=true]').all():
            toggle.click()
        expect(gap).to_have_count(0)
        named = grid.locator(f'.wg-bad[data-shift="{shift}"]')
        expect(named).to_be_visible()
        expect(named).to_have_accessible_name(re.compile('to fix'))
        named.click()
        expect(page.locator('.wk-panel')).to_be_visible()
    finally:
        context.close()


def test_people_panel_fills_an_open_place(browser, live_server, h):
    """An open place is filled from the panel under the grid, from the server's own answers."""
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        route = f"schedule/week/2026-10-14?edit={d['id']}"
        show(page, route)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(page.locator('.wg-bench')).to_have_count(0)
        show(page, route + '&look=new')
        grid, bench = page.locator('#schedule-view.wb-schedule .wk-grid'), page.locator('.wg-bench')
        # Everyone's duties first, on the grid's own days.
        expect(bench.get_by_role('gridcell').first).to_be_visible()
        expect(bench.locator('.wg-duty').first).to_be_attached()
        gap = grid.locator('.pchip.gap[data-shift]').first
        shift = gap.get_attribute('data-shift')
        gap.click()
        put = bench.get_by_role('button', name=re.compile(r'^Put .* here$'))
        expect(put.first).to_be_visible(timeout=30000)
        expect(bench.locator('.wg-pbody')).not_to_have_attribute('aria-busy', 'true')
        expect(page.locator('.wk-panel')).to_have_count(0)
        before = grid.locator(f'button.pchip[data-assignment][data-shift="{shift}"]').count()
        put.first.click()
        expect(grid.locator(f'button.pchip[data-assignment][data-shift="{shift}"]')).to_have_count(before + 1, timeout=30000)
        # The place is filled, so the panel shows everyone again.
        expect(page.locator('.wg-bench').get_by_role('button', name='Everyone')).to_have_count(0)
        saved = next(s for s in h.get('coordinator', f"/api/workspaces/{d['id']}")['shifts'] if s['id'] == shift)
        assert len(saved['participants']) == before + 1
    finally:
        context.close()


def test_people_panel_offers_a_place_once_and_keeps_the_keyboard(browser, live_server, h):
    """While a save is on its way a redrawn panel says so and offers nothing; the focus never falls back to the page."""
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    in_bench = "document.activeElement.closest('.wg-bench')!==null"
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        grid, bench = page.locator('#schedule-view.wb-schedule .wk-grid'), page.locator('.wg-bench')
        gap = grid.locator('.pchip.gap[data-shift]').first
        gap.focus()
        gap.press('Enter')
        put = bench.get_by_role('button', name=re.compile(r'^Put .* here'))
        expect(put.first).to_be_visible(timeout=30000)
        expect(bench.get_by_role('searchbox', name='Find a person')).to_be_focused()
        everyone = bench.get_by_role('button', name='Everyone')
        everyone.press('Enter')
        expect(everyone).to_have_count(0)
        assert page.evaluate(in_bench)
        # Down reaches everyone, with a duty on these days or none.
        people = bench.locator('[data-bench-person]')
        people.first.locator('.wg-ph strong').focus()
        page.keyboard.press('Control+Home')
        met = set()
        for _ in range(people.count() * 2):
            met.add(page.evaluate("document.activeElement.closest('[data-bench-person]')?.dataset.benchPerson"))
            page.keyboard.press('ArrowDown')
        assert set(people.evaluate_all('rows=>rows.map(r=>r.dataset.benchPerson)')) <= met
        grid.locator('.pchip.gap[data-shift]').first.click()
        expect(put.first).to_be_visible(timeout=30000)
        expect(bench.locator('.wg-pbody')).not_to_have_attribute('aria-busy', 'true')
        # End and Home take the focus along, so Enter never puts somebody who is out of sight.
        at = "document.activeElement.closest('[data-bench-person]')?.dataset.benchPerson"
        put.first.focus()
        page.keyboard.press('End')
        assert page.evaluate(at) == people.last.get_attribute('data-bench-person')
        page.keyboard.press('Home')
        assert page.evaluate(at) == people.first.get_attribute('data-bench-person')
        held = []
        page.route('**/api/commands', lambda route: held.append(route))
        put.first.click()
        expect(put.first).to_contain_text('Saving')
        # Folded and shown again, the panel is another one: the same save is still on its way.
        bench.get_by_role('button', name='Hide people').click()
        bench.get_by_role('button', name='Show people').click()
        expect(bench.get_by_text('Saving…')).to_be_visible()
        expect(put).to_have_count(0)
        assert len(held) == 1
        held[0].continue_()
        page.unroute('**/api/commands')
        expect(bench.get_by_text('Saving…')).to_have_count(0, timeout=30000)
        assert page.evaluate(in_bench)
    finally:
        context.close()


@pytest.mark.parametrize('width,height', [(820, 1180), (1180, 820)])
def test_people_panel_on_a_tablet_leaves_filling_to_the_session_panel(browser, live_server, h, width, height):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': width, 'height': height}, has_touch=True, is_mobile=True)
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        bench = page.locator('.wg-bench')
        expect(bench.get_by_role('button', name='Show people')).to_be_visible()
        page.locator('.wk-grid .pchip.gap[data-shift]').first.tap()
        # There is no room for a list under the grid: the people stand in the session panel, as on today's page.
        expect(page.locator('.wk-panel').get_by_role('button', name=re.compile('^Assign')).first).to_be_visible(timeout=30000)
        expect(bench.get_by_role('button', name='Show people')).to_be_visible()
    finally:
        context.close()


def test_people_panel_finds_a_person_and_names_the_replacement(browser, live_server, h):
    """Replace has a search as today's page does; the message says who replaces whom, and the details follow."""
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        grid, bench = page.locator('#schedule-view.wb-schedule .wk-grid'), page.locator('.wg-bench')
        find = bench.get_by_role('searchbox', name='Find a person')
        expect(bench.locator('[data-bench-person]').first).to_be_visible()
        find.fill('no such person')
        expect(bench.get_by_text('No people match this search.')).to_be_visible()
        find.press('Escape')
        expect(bench.locator('[data-bench-person]').first).to_be_visible()
        # Someone on a session is opened, then replaced from the panel.
        chip = grid.locator('button.pchip[data-assignment][data-shift]').first
        shift, leaving = chip.get_attribute('data-shift'), chip.get_attribute('data-person')
        chip.click()
        details = page.locator('.wk-panel')
        details.get_by_role('button', name='Replace', exact=True).click()
        put = bench.get_by_role('button', name=re.compile(r'^Put .* here'))
        expect(put.first).to_be_visible(timeout=30000)
        expect(bench.locator('.wg-pbody')).not_to_have_attribute('aria-busy', 'true')
        name = re.match(r'Put (.*?) here', put.first.get_attribute('aria-label')).group(1)
        find.fill(name)
        expect(put).to_have_count(1)
        expect(find).to_be_focused()
        # The page's own read after the save is held: the grid and the list are right without it.
        held = []
        page.route(f"**/api/workspaces/{d['id']}*", lambda route: held.append(route) if route.request.method == 'GET' else route.continue_())
        put.click()
        toast = page.locator('.toast').filter(has_text=f'{name} replaces ')
        expect(toast).to_be_visible(timeout=30000)
        expect(grid.locator(f'.pchip[data-shift="{shift}"][data-person="{leaving}"]:visible')).to_have_count(0)
        expect(bench.get_by_role('button', name=re.compile(r'^Put .* here'))).to_have_count(0)
        page.unroute(f"**/api/workspaces/{d['id']}*")
        for route in held:
            route.continue_()
        expect(toast.get_by_role('button', name='Undo', exact=True)).to_be_visible(timeout=30000)
        expect(details.get_by_role('heading', name=name, exact=True)).to_be_visible()
        expect(page.get_by_text('This person is no longer on this session.')).to_have_count(0)
        saved = next(s for s in h.get('coordinator', f"/api/workspaces/{d['id']}")['shifts'] if s['id'] == shift)
        assert leaving not in [p['person_id'] for p in saved['participants']]
        # What the search leaves on the grid is what the line above it counts.
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.get_by_role('searchbox', name='Search sessions').fill('zzzz')
        expect(page.locator('.wb-strip-count')).to_have_text(re.compile(r'^0 of [1-9]'))
    finally:
        context.close()


def test_people_panel_folds_and_sizes_from_the_keyboard(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        bench = page.locator('.wg-bench')
        grip = bench.get_by_role('separator', name='Height of the people panel')
        grip.focus()
        page.keyboard.press('ArrowUp')
        expect(grip).to_have_attribute('aria-valuenow', '45')
        expect(grip).to_be_focused()
        # Its days stand under the grid's.
        day = page.locator('#schedule-view .wk-grid .wk-cell').first.bounding_box()
        below = bench.get_by_role('gridcell').first.bounding_box()
        assert abs(day['x'] - below['x']) <= 1 and abs(day['width'] - below['width']) <= 1
        bench.get_by_role('button', name='Hide people').click()
        expect(bench.get_by_role('gridcell')).to_have_count(0)
        show_people = page.locator('.wg-bench').get_by_role('button', name='Show people')
        expect(show_people).to_be_focused()
        show_people.click()
        expect(page.locator('.wg-bench').get_by_role('gridcell').first).to_be_visible()
    finally:
        context.close()


def test_cover_all_shows_who_takes_each_duty_then_saves_them_together(browser, live_server, h):
    """Someone away keeps two duties: the panel says who would take each, saves nothing until asked, then both at once."""
    from .test_resolve_issues import issues, leave_rota
    w = leave_rota(h)
    away = {f['shift_id']: f['person_id'] for f in issues(h, w, 'UNAVAILABLE')}
    assert len(away) == 2
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-04?edit={w['id']}&look=new")
        bench = page.locator('.wg-bench')
        expect(bench.get_by_role('rowheader', name=re.compile('Away but on duty 1'))).to_be_visible()
        # Following someone listed both here and under their rank must survive a redraw exactly once.
        shift, person = next(iter(away.items()))
        page.locator(f'.wk-grid button.pchip[data-shift="{shift}"][data-person="{person}"][data-assignment]').click()
        expect(page.locator('.wk-panel')).to_be_visible()
        bench.get_by_role('button', name='Hide people').click()
        bench.get_by_role('button', name='Show people').click()
        entries = bench.locator(f'[data-bench-person="{person}"]')
        expect(entries).to_have_count(2)
        expect(bench.locator('.wg-pr[aria-current=true]')).to_have_count(1)
        expect(entries.last).to_have_attribute('aria-current', 'true')
        before = h.snapshot(w)
        bench.get_by_role('button', name=re.compile('^Cover all 2: ')).click()
        cover = bench.get_by_role('button', name='Cover 2 of 2', exact=True)
        expect(cover).to_be_visible(timeout=30000)
        expect(bench.locator('.wg-put')).to_have_count(2)
        # Drawn again, the panel keeps the plan it has instead of working it out once more.
        asked = []
        page.on('request', lambda r: asked.append(r.url) if 'replace-preview' in r.url else None)
        bench.get_by_role('button', name='Hide people').click()
        bench.get_by_role('button', name='Show people').click()
        expect(bench.locator('.wg-put')).to_have_count(2)
        assert not asked
        assert h.snapshot(w) == before
        cover.click()
        expect(page.locator('.toast').filter(has_text='2 duties covered')).to_be_visible(timeout=30000)
        # The plan itself has no Away heading. Check that the redrawn panel has returned to the people list.
        expect(cover).to_have_count(0)
        expect(entries).to_have_count(1)
        expect(page.locator('.wg-bench').get_by_text('Away but on duty')).to_have_count(0)
        saved = {s['id']: [p['person_id'] for p in s['participants']] for s in h.detail(w)['shifts']}
        assert all(person not in saved[shift] and saved[shift] for shift, person in away.items())
        page.locator('.toast').get_by_role('button', name='Undo').click()
        expect(page.locator('.wg-bench').get_by_text('Away but on duty')).to_be_visible(timeout=30000)
        expect(entries).to_have_count(2)
        expect(bench.locator('.wg-pr[aria-current=true]')).to_have_count(1)
        expect(entries.last).to_have_attribute('aria-current', 'true')
    finally:
        context.close()


def test_a_change_on_the_page_belongs_to_the_open_view_and_is_kept(browser, live_server, h):
    """Tabs, settings and the grid are one view: folding a group is an unsaved change of the tab, and each tab keeps its own."""
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        tabs = page.locator('.wb-bar')
        group = page.locator('#schedule-view .wk-toggle').first
        save = tabs.get_by_role('button', name='Save', exact=True)
        expect(group).to_have_attribute('aria-expanded', 'true')
        expect(save).to_have_count(0)
        group.click()
        expect(save).to_be_visible()
        page.get_by_role('button', name=re.compile('^All views')).click()  # the tab itself may find no room
        page.get_by_role('menuitemradio', name='Day', exact=True).click()
        expect(page.locator('#schedule-view .wl-hours')).to_be_visible()
        expect(save).to_have_count(0)
        tabs.get_by_role('tab', name=re.compile('^Week($|[^l])')).click()
        expect(page.locator('#schedule-view .wk-toggle').first).to_have_attribute('aria-expanded', 'false')
        # Put back as it was saved.
        tabs.get_by_role('button', name='Undo changes to this view').click()
        expect(page.locator('#schedule-view .wk-toggle').first).to_have_attribute('aria-expanded', 'true')
        expect(save).to_have_count(0)
    finally:
        context.close()


def test_settings_turn_the_people_panel_off_and_stay_open(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        expect(page.locator('.wg-bench')).to_be_visible()
        page.locator('.wb-bar').get_by_role('button', name=re.compile('^View settings')).click()
        page.get_by_role('dialog', name='View settings').get_by_role('button', name=re.compile('^People panel')).click()
        settings = page.get_by_role('dialog', name='People panel')
        settings.get_by_role('radio', name='Off', exact=True).first.click()
        expect(page.locator('.wg-bench')).to_have_count(0)
        # The settings stay open over the grid drawn again.
        expect(settings).to_be_visible()
    finally:
        context.close()


# Changes the open view as its settings do; nothing is saved.
CHANGE = """async edit=>{
  const app=document.querySelector('script[type=module][src*="start.js"]').src;
  const {openPage}=await import(app.replace('start.js','wb_schedule.js'));openPage().store.change(view=>{for(const [path,value] of Object.entries(edit)){
    const keys=path.split('.'),last=keys.pop();keys.reduce((o,k)=>o[k],view)[last]=value;}});}"""


def test_any_rows_by_any_columns_name_the_people(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        view = page.locator('#schedule-view')
        expect(view.locator('.wk-grid button.pchip[data-assignment]').first).to_be_visible()
        page.evaluate(CHANGE, {'rows': 'service', 'columns': 'weekday', 'group': 'none', 'then': 'none'})
        grid = view.get_by_role('grid', name=re.compile('^Services by'))
        expect(grid).to_be_visible()
        expect(grid.get_by_role('columnheader')).to_have_count(8)
        expect(grid.locator('.mx-item .pchip').first).to_be_visible()
        # An open place stays on it, and a session opens from it.
        expect(grid.locator('.wl-gap').first).to_be_visible()
        grid.locator('.mx-time').first.click()
        expect(page.get_by_role('complementary').or_(page.locator('.wk-panel')).first).to_be_visible()
        expect(grid.locator('.mx-item.is-explained')).to_have_count(1)  # what the panel shows is ringed
        # A row about one rank names only its people, and no open place outside "No rank".
        page.evaluate(CHANGE, {'rows': 'rank', 'columns': 'day'})
        grid = view.get_by_role('grid', name=re.compile('^Ranks by day'))
        expect(grid).to_be_visible()
        expect(grid.locator('.mx-item .pchip').first).to_be_visible()
        # Counted, the open places are said as such, never as nobody's duties.
        page.evaluate(CHANGE, {'columns': 'part', 'cells': 'counts'})
        expect(view.locator('.mx-grid').get_by_role('img', name=re.compile(r'open places?$')).first).to_be_visible()
        # A Then by heading names its rows and is no button.
        page.evaluate(CHANGE, {'rows': 'type', 'columns': 'day', 'group': 'service', 'then': 'part', 'cells': 'names'})
        expect(view.locator('.mx-grid .wk-subgroup').first).to_be_visible()
        expect(view.locator('.mx-grid .wk-subgroup button')).to_have_count(0)
        page.evaluate(CHANGE, {'then': 'none'})
        # Closing a group keeps its counts.
        page.evaluate(CHANGE, {'rows': 'duty', 'columns': 'part', 'group': 'service'})
        expect(view.get_by_role('grid', name=re.compile('^Duties by'))).to_be_visible()
        toggle = view.locator('.mx-grid .wk-toggle[aria-expanded=true]').first
        rows = view.locator('.mx-grid .wk-row:not(.wk-group)')
        before = rows.count()
        toggle.click()
        expect(view.locator('.mx-grid .wk-toggle[aria-expanded=false]')).to_have_count(1)
        expect(rows).not_to_have_count(before)
        assert rows.count() < before
    finally:
        context.close()


def test_the_week_grid_follows_the_views_order_ranks_and_empty_groups(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        grid = page.locator('#schedule-view .wk-grid')
        expect(grid.locator('button.pchip[data-assignment]').first).to_be_visible()
        names = grid.locator('.wk-toggle strong')
        expect(grid.locator('.wg-rank')).to_have_count(0)
        shown = names.all_text_contents()
        page.evaluate(CHANGE, {'groupOrder': 'az', 'groupDir': 'desc', 'rankMark': 'letter', 'hideEmpty': False})
        expect(grid.locator('.wg-rank').first).to_be_visible()
        after = names.all_text_contents()
        assert set(shown) <= set(after)
        assert after == sorted(after, key=str.casefold, reverse=True)
        # Whoever is pressed on the grid is marked in the people panel, in view.
        chip = grid.locator('button.pchip[data-assignment]').first
        person = chip.get_attribute('data-person')
        chip.click()
        row = page.locator('.wg-pr[aria-current=true]')
        expect(row).to_have_count(1)
        expect(row).to_be_in_viewport()
        expect(row).to_have_attribute('data-bench-person', person)
        expect(row.locator('.wg-ph')).to_have_css('outline-style', 'solid')
    finally:
        context.close()


def test_people_by_rank_names_each_duty_and_everybody(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.locator('.wb-bar').get_by_role('tab', name='People by rank').click()
        grid = page.locator('#schedule-view .people-grid')
        expect(grid).to_be_visible()
        # A duty has its icon and start beside its code, and a day its places filled.
        chip = grid.locator('.pg-chip[data-session]').first
        expect(chip.locator('.wb-icon')).to_be_attached()
        expect(chip.locator('.wg-at')).to_be_visible()
        expect(grid.locator('.pg-day .wk-cov').first).to_have_text(re.compile(r'^\d+/\d+$'))
        # The places still open stand above the people, and open their sessions.
        grid.locator('.pg-open-row .pg-open').first.click()
        expect(page.locator('.popover').get_by_role('button').first).to_be_visible()
        page.keyboard.press('Escape')
        # A row ends in the view's own totals; a name opens that person, and is selected with the modifier.
        row = grid.locator('[data-row-person]').filter(has=page.locator('.pg-chip')).first
        expect(row.locator('.pg-hours .wg-tot')).to_have_text([re.compile(r'^\d+$'), re.compile(r'^\d')])
        name = row.locator('.pg-name strong').inner_text().split('(')[0].strip()
        row.locator('.pg-name strong').click()
        opened = page.get_by_role('region', name=re.compile('^' + re.escape(name)))
        expect(opened).to_be_visible()
        opened.get_by_role('button', name='Close', exact=False).first.click()
        row.locator('.pg-name strong').click(modifiers=['ControlOrMeta'])
        expect(row.locator('.pg-name')).to_have_class(re.compile('rk-selected'))
        page.evaluate(CHANGE, {'totals': [{'key': 'weekend_days', 'on': True}]})
        expect(grid.locator('.pg-head .pg-hours')).to_have_text('Weekend days')
        # Whoever has no duty in these days has a row too, until a search says who is shown.
        rows = grid.locator('[data-row-person]')
        assert rows.count() >= len(h.seed['people'])
        empty = rows.filter(has_not=page.locator('.pg-chip'))
        assert empty.count() > 0
        page.evaluate(CHANGE, {'hideEmpty': True})
        expect(empty).to_have_count(0)
    finally:
        context.close()


def test_a_link_to_another_layout_opens_the_tab_that_has_it(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        chosen = page.locator('.wb-bar [role=tab][aria-selected=true]')
        for layout, tab in (('week', 'Week'), ('day', 'Day'), ('coverage', 'Coverage'), ('week', 'Week')):
            show(page, f"schedule/{layout}/2026-10-14?edit={d['id']}&look=new")
            expect(chosen).to_have_text(re.compile(f'^{tab}'))
            # Nothing on the tab is left unsaved.
            expect(page.locator('.wb-bar').get_by_role('button', name='Save', exact=True)).to_have_count(0)
        # A link to a comparison, followed from another layout's tab, keeps it.
        show(page, f"schedule/day/2026-10-14?edit={d['id']}&look=new")
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&mode=side&look=new")
        expect(chosen).to_have_text(re.compile('^Week'))
        expect(page).to_have_url(re.compile('mode=side'))
    finally:
        context.close()


def test_the_keyboard_comes_back_to_the_tools_while_the_schedule_draws_again(browser, live_server, h):
    """Each choice draws the page again, its tabs and tools included: what opened the settings, or what follows a removed
    filter, has the keyboard in the row drawn last."""
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        redraw = "async () => {const m = await import(document.querySelector('script[type=module][src*=\"start.js\"]').src.replace('start.js','wb_schedule.js')); m.openPage().store.change(v => {v.head.count = !v.head.count;});}"
        for name in ('sort', 'filter', 'sort'):
            tool = page.locator(f'.wb-tool[data-page={name}]')
            tool.focus()
            page.keyboard.press('Enter')
            expect(page.locator('.wb-panel')).to_be_visible()
            old = tool.element_handle()
            page.evaluate(redraw)
            page.wait_for_function('old => !old.isConnected', arg=old)
            page.locator('.wb-panel button').first.focus()
            page.keyboard.press('Escape')
            expect(page.locator('.wb-panel')).to_be_hidden()
            expect(tool).to_be_focused()
        page.evaluate(CHANGE, {'status': ['open'], 'search': 'x'})
        page.locator('.wb-strip').get_by_role('button', name='Show all').focus()
        old = page.locator('.wb-bar').element_handle()
        page.keyboard.press('Enter')
        page.wait_for_function('old => !old.isConnected', arg=old)
        expect(page.locator('.wb-tool[data-page=filter]')).to_be_focused()
    finally:
        context.close()

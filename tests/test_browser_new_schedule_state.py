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


@pytest.mark.parametrize('setting', ['layers.leave', 'head.away'])
def test_month_reads_leave_only_when_showing_away_counts(browser, live_server, h, setting):
    """Move into an uncached month with counts hidden. A published conflict still needs attention."""
    from .test_browser_schedule import at

    person = h.seed['people'][0]
    w = h.workspace('Autumn rota', '2026-09-28', '2026-10-11')
    w = h.shift(w, *at(29, month=9), people=[person])['workspace']
    w = h.shift(w, *at(6), people=[person])['workspace']
    h.publish(w)
    h.command('coordinator', 'availability.record', {
        'person_id': person, 'kind': 'actual_absence', 'private_reason': 'Synthetic absence',
        'start': '2026-09-29T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00',
    })
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    try:
        show(page, 'schedule/month/2026-09-29?edit=none&look=new')
        first = page.locator('#schedule-view .wl-day-head[data-day="2026-09-29"]')
        expect(first).to_have_accessible_name(re.compile('1 to fix.*1 away'))
        page.evaluate(CHANGE, {setting: False})
        expect(first.locator('.wl-count.away')).to_have_count(0)
        reads = []
        page.on('request', lambda req: reads.append(req.url) if '/api/availability?' in req.url else None)
        page.get_by_role('button', name='Next month', exact=True).click()
        head = page.locator('#schedule-view .wl-day-head[data-day="2026-10-06"]')
        expect(head).to_have_accessible_name(re.compile('1 to fix'))
        expect(head.locator('.wl-count.away')).to_have_count(0)
        assert reads == []
        page.evaluate(CHANGE, {setting: True})
        expect(head).to_have_accessible_name(re.compile('1 to fix.*1 away'))
        assert len(reads) == 1
        assert '/api/availability?start=2026-10-01&end=2026-11-01' in reads[0]
    finally:
        context.close()


def test_staff_day_and_month_hide_planning_badges_but_keep_own_absence_notice(
    browser, live_server, h
):
    """Point 1a (#4942): staff on ?look=new Day & Month see zero planning counts or
    Must fix markers, while keeping ownDutyNotice and coordinator parity."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import at, watch

    me, colleague, _ = h.seed['people']
    w = h.workspace('Published staffing check', '2026-10-04', '2026-10-11')
    w = h.shift(w, *at(6), people=[me, colleague])['workspace']
    w = h.shift(w, *at(7), people=[me, colleague])['workspace']
    h.publish(h.lifecycle(w, 'validate')['workspace'])
    h.command(
        'coordinator',
        'availability.record',
        {
            'person_id': me,
            'kind': 'actual_absence',
            'start': '2026-10-06T00:00:00+02:00',
            'end': '2026-10-07T00:00:00+02:00',
            'private_reason': 'Synthetic staff absence',
        },
    )
    ctx, page = sign_in(
        browser, live_server, 'staff', {'width': 1440, 'height': 900}, todays_look=False
    )
    errors = watch(page)
    try:
        view = page.locator('#schedule-view')
        show_new(page, 'schedule/day/2026-10-06?edit=none&look=new')
        expect(view.locator('.wl-session').first).to_be_visible()
        expect(view).to_contain_text('Your duty overlaps unavailability')
        expect(view.locator('.wl-duty, .wl-duty-row')).to_have_count(0)
        expect(
            view.locator('.wl-dh-fill, .wl-bar, .wl-fix, .iss-mark')
        ).to_have_count(0)
        expect(view).not_to_contain_text(
            re.compile(r'On duty|2/1|1/1|places filled|to fix|Must fix')
        )
        for day in ('2026-10-06', '2026-10-07'):
            expect(
                view.locator(f'.wl-dh[data-day="{day}"]')
            ).not_to_have_accessible_name(re.compile(r'places filled|to fix'))
        show_new(page, 'schedule/day/2026-10-07?edit=none&look=new')
        expect(view.locator('.wl-session').first).to_be_visible()
        expect(view.locator('.wl-duty, .wl-duty-row, .wl-dh-fill')).to_have_count(0)
        expect(view).not_to_contain_text(re.compile(r'On duty|2/1|places filled'))
        show_new(page, 'schedule/month/2026-10-06?edit=none&look=new')
        expect(view.locator('.wl-month .wl-day').first).to_be_visible()
        expect(view).to_contain_text('Your duty overlaps unavailability')
        expect(
            view.locator('.wl-day.bad, .wl-fill, .wl-fix, .iss-mark')
        ).to_have_count(0)
        expect(view).not_to_contain_text(
            re.compile(r'2/1|1/1|places filled|to fix|Must fix')
        )
        for day in ('2026-10-06', '2026-10-07'):
            expect(
                view.locator(f'.wl-day-head[data-day="{day}"]')
            ).not_to_have_accessible_name(re.compile(r'places filled|to fix'))
        for route in (
            'schedule/day/2026-10-06?edit=none&look=today',
            'schedule/month/2026-10-06?edit=none&look=today',
        ):
            show(page, route)
            expect(view).to_contain_text('Your duty overlaps unavailability')
            expect(view.locator('.iss-mark')).to_have_count(0)
        assert not errors, errors
    finally:
        ctx.close()

    cctx, cpage = sign_in(
        browser,
        live_server,
        'coordinator',
        {'width': 1440, 'height': 900},
        todays_look=False,
    )
    cerrors = watch(cpage)
    try:
        cview = cpage.locator('#schedule-view')
        show_new(cpage, 'schedule/day/2026-10-06?edit=none&look=new')
        expect(cview.locator('.wl-duty-row')).to_be_visible()
        expect(cview.locator('.wl-dh[data-day="2026-10-07"]')).to_contain_text('2/1')
        expect(
            cview.locator('.wl-dh[data-day="2026-10-06"]')
        ).to_have_accessible_name(re.compile(r'1 to fix'))
        expect(cview.locator('.iss-mark').first).to_be_visible()
        show_new(cpage, 'schedule/month/2026-10-06?edit=none&look=new')
        expect(cview.locator('.wl-day.bad')).to_have_count(1)
        expect(cview.locator('.wl-day-top > button.iss-mark').first).to_be_visible()
        expect(
            cview.locator('.wl-day-head[data-day="2026-10-07"]')
        ).to_have_accessible_name(re.compile(r'2 of 1 places filled'))
        expect(cview.locator('.wl-fill', has_text='2/1')).to_have_count(1)
        assert not cerrors, cerrors
    finally:
        cctx.close()


def test_default_new_month_supports_drag_move_and_exchange_with_undo(
    browser, live_server, h
):
    """Point 2b (#4942): default ?look=new Month supports drag-move and drag-exchange
    with API/DB persistence and Undo, and offers zero drag affordances to read-only."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import at, watch

    a, b, _ = h.seed['people']
    w = h.workspace('Month DnD draft', '2026-10-04', '2026-10-18')
    r1 = h.shift(w, *at(5), people=[a])
    r2 = h.shift(r1['workspace'], *at(6), people=[b])
    r3 = h.shift(r2['workspace'], *at(7), people=[])
    s1, s2, s3 = r1['shift_id'], r2['shift_id'], r3['shift_id']
    w = h.lifecycle(r3['workspace'], 'validate')['workspace']

    def seated():
        by_id = {s['id']: s for s in h.detail(w)['shifts']}
        return {
            sid: [p['person_id'] for p in by_id[sid]['participants']]
            for sid in (s1, s2, s3)
        }

    ctx, page = sign_in(
        browser,
        live_server,
        'coordinator',
        {'width': 1440, 'height': 900},
        todays_look=False,
    )
    errors = watch(page)
    try:
        show_new(page, f"schedule/month/2026-10-05?edit={w['id']}&look=new")
        month = page.locator('#schedule-view .wl-month')
        expect(month).to_be_visible()
        drags = month.locator('.wl-line[draggable="true"][data-assignment]')
        moves = month.locator('.wl-line[data-move-target="1"][data-shift]')
        expect(drags).to_have_count(2)
        expect(moves).to_have_count(1)
        # Prime whole-rota load when the draft opens from its window.
        line_s1 = month.locator(f'.wl-line[draggable="true"][data-shift="{s1}"]')
        line_s1.evaluate(
            "n => n.dispatchEvent(new DragEvent('dragstart',"
            " {bubbles: true, cancelable: true, dataTransfer: new DataTransfer()}))"
        )
        expect(page.locator('.toast.info')).to_contain_text(
            'Whole rota loaded · drag again'
        )
        # 1) Drag-move a from s1 onto open place s3, confirm DB persistence + Undo.
        line_s1 = month.locator(f'.wl-line[draggable="true"][data-shift="{s1}"]')
        target_s3 = month.locator(
            f'.wl-line[data-move-target="1"][data-shift="{s3}"]'
        )
        line_s1.drag_to(target_s3)
        move_dlg = page.get_by_role('dialog').filter(
            has=page.get_by_label('Move to session', exact=True)
        )
        expect(move_dlg.get_by_label('Move to session', exact=True)).to_have_value(s3)
        move_btn = move_dlg.get_by_role('button', name='Move', exact=True)
        expect(move_btn).to_be_enabled(timeout=20000)
        move_btn.click()
        expect(move_dlg).to_have_count(0, timeout=20000)
        expect(
            month.locator(f'.wl-line[draggable="true"][data-shift="{s3}"]')
        ).to_have_count(1, timeout=20000)
        assert seated() == {s1: [], s2: [b], s3: [a]}
        page.locator('.toast').get_by_role('button', name='Undo', exact=True).click()
        expect(
            month.locator(f'.wl-line[draggable="true"][data-shift="{s1}"]')
        ).to_have_count(1, timeout=20000)
        assert seated() == {s1: [a], s2: [b], s3: []}
        # 2) Drag-exchange a on s1 with b on s2, confirm DB persistence + Undo.
        line_s1 = month.locator(f'.wl-line[draggable="true"][data-shift="{s1}"]')
        line_s2 = month.locator(f'.wl-line[draggable="true"][data-shift="{s2}"]')
        line_s1.drag_to(line_s2)
        swap_dlg = page.get_by_role('dialog', name='Exchange two assignments')
        expect(swap_dlg.get_by_text('Not saved yet', exact=False)).to_be_visible(
            timeout=20000
        )
        swap_btn = swap_dlg.get_by_role('button', name='Exchange', exact=True)
        expect(swap_btn).to_be_enabled(timeout=20000)
        swap_btn.click()
        expect(swap_dlg).to_have_count(0, timeout=20000)
        expect(page.locator('.toast.success')).to_contain_text(
            'Both sides of the exchange were saved together.', timeout=20000
        )
        assert seated() == {s1: [b], s2: [a], s3: []}
        page.locator('.toast').get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('.toast', has_text='Undone')).to_be_visible(timeout=20000)
        assert seated() == {s1: [a], s2: [b], s3: []}
        assert not errors, errors
    finally:
        ctx.close()

    rctx, rpage = sign_in(
        browser,
        live_server,
        'auditor',
        {'width': 1440, 'height': 900},
        todays_look=False,
    )
    rerrors = watch(rpage)
    try:
        show_new(rpage, f"schedule/month/2026-10-05?edit={w['id']}&look=new")
        rmonth = rpage.locator('#schedule-view .wl-month')
        expect(rmonth).to_be_visible()
        expect(rmonth.locator('[draggable="true"]')).to_have_count(0)
        expect(rmonth.locator('[data-move-target]')).to_have_count(0)
        expect(rmonth.locator('[data-drop-sessions]')).to_have_count(0)
        assert not rerrors, rerrors
    finally:
        rctx.close()

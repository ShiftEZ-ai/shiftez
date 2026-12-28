"""Print or export from the new Schedule (`?look=new`): the pages are of the days, filters and view chosen in the dialog,
from any tab, and the open tab keeps its view, its unsaved changes, its lock and its days."""
from datetime import timedelta
import re
from xml.sax.saxutils import escape
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect

from .test_browser import browser, close_popover, live_server, planner_tool, reads_settled, sign_in  # noqa: F401

pytestmark = pytest.mark.browser

STORE = "(await import(new URL('wb_schedule.js', document.querySelector('script[src*=\"start.js\"]').src).href)).openPage().store"
TAB = f"""async () => {{const s = {STORE}; return {{id: s.meta.id, view: s.view, dirty: s.dirty, changed: !!s.meta.changed, locked: s.meta.locked,
  days: document.querySelector('#schedule-view').dataset.days, at: location.hash}};}}"""
CHANGE = f"async part => {{const s = {STORE}; return s.change(v => Object.assign(v, part));}}"


def open_tab(page, name):
    from .test_browser_schedule import settled
    page.evaluate(f"async name => {{const s = {STORE}; s.open([...s.tabs, ...s.hiddenTabs].find(t => t.name === name).id);}}", name)
    expect(page.locator('.wb-bar [role=tab][aria-selected=true]')).to_have_text(re.compile('^' + name))
    settled(page)


def pick_range(dialog, name):
    dialog.get_by_label('Range', exact=True).select_option(label=name)


def as_data(dialog, rows):
    """The file's lines as data, once they are drawn."""
    dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Data (CSV)', exact=True).click()
    dialog.get_by_role('radiogroup', name='Rows').get_by_role('radio', name=rows, exact=True).click()
    text = dialog.locator('.export-csv')
    expect(text).to_be_visible()
    return text


def close(page, dialog, before):
    from .test_browser_schedule import settled
    dialog.get_by_role('button', name='Cancel', exact=True).click()
    expect(dialog).to_have_count(0)
    settled(page)
    assert page.evaluate(TAB) == before


def test_an_export_from_any_tab_has_the_days_and_filters_shown_and_leaves_the_tab(browser, live_server, h):
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import at, october, watch
    from .test_browser_schedule_export import dates, open_export
    _, d = october(h, ends='2026-10-28')
    d = h.shift(d, *at(22), people=[])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        # Needs cover keeps only sessions with a gap or a broken rule: 15 October has nobody, 14 October is staffed.
        open_tab(page, 'Needs cover')
        page.evaluate(CHANGE, {'rankMark': 'letter'})  # an unsaved change
        before = page.evaluate(TAB)
        assert before['dirty']
        dialog, preview = open_export(page)
        expect(preview.locator('.export-title').first).to_have_text('Needs cover')
        dialog.get_by_label('Active filters', exact=True).check()
        expect(preview.locator('.export-filters').first).to_have_text('Filtered: Quick filter: Open places or Breaks a rule · 1 of 2 sessions')
        text = as_data(dialog, 'As in the list')
        expect(text).to_contain_text('15 Oct')
        week = text.inner_text()
        assert '14 Oct' not in week and '22 Oct' not in week
        pick_range(dialog, 'This month')
        expect(text).to_contain_text('22 Oct')
        assert '14 Oct' not in text.inner_text()
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Print / PDF', exact=True).click()
        expect(preview.locator('.sp-month').first).to_be_visible()
        expect(preview.locator('.export-filters').first).to_contain_text('Open places')
        close(page, dialog, before)

        # A Day tab prints every chosen day, and two weeks, not a week of its own.
        open_tab(page, 'Day')
        before = page.evaluate(TAB)
        dialog, preview = open_export(page)
        pick_range(dialog, '2 weeks')
        expect(preview.locator('.wk-day')).to_have_count(14)
        pick_range(dialog, 'Choose dates')
        dates(dialog, 'Dates', '2026-10-05', '2026-10-25')
        dialog.get_by_label('Page break', exact=True).select_option('none')
        expect(preview.locator('.export-page').first).to_contain_text('25')
        expect(preview.locator('.wk-day')).to_have_count(21)
        pick_range(dialog, 'As on screen')
        close(page, dialog, before)
        assert not errors, errors
    finally:
        context.close()


def test_a_locked_tab_and_a_saved_view_of_another_layout_print_as_asked(browser, live_server, h):
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october, watch
    from .test_browser_schedule_export import open_export
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        # A view of one's own: only sessions with a place open or that could be better.
        page.evaluate(f"async () => {{const s = {STORE}; await s.add('Gaps by place', 'users', {{group: 'location', status: ['open', 'improve']}}); await s.lock(true);}}")
        open_tab(page, 'People by rank')
        page.evaluate(f"async () => {{await {STORE}.lock(true);}}")
        before = page.evaluate(TAB)
        assert before['locked'] and not before['dirty']
        dialog, preview = open_export(page)
        # One line for each person, though the tab shows codes.
        text = as_data(dialog, 'As in the list')
        expect(text).to_contain_text(re.compile('^.?Person,'))
        pick_range(dialog, 'This week')
        expect(text).to_contain_text(re.compile('^.?Person,'))
        assert len(text.inner_text().split('\n')[0].split(',')) <= 11
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Print / PDF', exact=True).click()
        dialog.get_by_role('button', name=re.compile('^What:')).click()
        choices = page.locator('.picker')
        choices.get_by_role('option', name='Gaps by place', exact=True).check()
        choices.get_by_role('option', name='Current view', exact=True).uncheck()
        page.keyboard.press('Escape')
        expect(preview.locator('.export-title').first).to_have_text('Gaps by place')
        expect(preview.locator('.wk-grid').first).to_be_visible()
        dialog.get_by_label('Active filters', exact=True).check()
        expect(preview.locator('.export-filters').first).to_contain_text('Open places or Could improve')
        close(page, dialog, before)

        # Rows chosen for this export alone, from a locked Week tab.
        open_tab(page, 'Week')
        page.evaluate(f"async () => {{await {STORE}.lock(true);}}")
        before = page.evaluate(TAB)
        dialog, preview = open_export(page)
        dialog.get_by_role('button', name=re.compile('^What:')).click()
        choices.get_by_role('option', name='Current view', exact=True).check()
        choices.get_by_role('option', name='Gaps by place', exact=True).uncheck()
        page.keyboard.press('Escape')
        dialog.get_by_role('button', name='Adjust what shows…', exact=True).click()
        rows = page.get_by_role('dialog', name='Adjust what shows', exact=True).get_by_label('Rows', exact=True)
        rows.select_option('person')
        expect(preview.locator('.wk-grid')).to_have_count(0)
        expect(preview.locator('.person-group, [data-row-person]').first).to_be_visible()
        rows.select_option('duty')
        expect(preview.locator('.wk-grid').first).to_be_visible()
        close_popover(page)
        close(page, dialog, before)
        assert not errors, errors
    finally:
        context.close()


def test_export_opens_while_the_page_behind_is_still_being_drawn(browser, live_server, h):
    """A press on Export during a draw that still waits for an answer (here the academic calendar of a People tab)."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.evaluate("""() => {const send = window.fetch; window.held = []; window.letGo = () => {window.fetch = send; window.held.forEach(go => go());};
          window.fetch = async (...a) => {const answer = await send(...a); if (String(a[0]?.url || a[0]).includes('/api/calendar?')) await new Promise(go => window.held.push(go)); return answer;};}""")
        page.evaluate(f"async () => {{const s = {STORE}; s.open(s.tabs.find(t => t.name === 'People by rank').id);}}")
        page.wait_for_function('() => window.held.length > 0')
        reads_settled(page)  # every other answer is in: the draw stands at the one held here
        planner_tool(page, 'Export…')
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        expect(dialog).to_be_visible()
        # What the page shows is not known yet, so no file of it is offered.
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
        what = dialog.get_by_role('radiogroup', name='What', exact=True)
        expect(what.get_by_role('radio').first).to_be_visible()
        expect(what.get_by_role('radio', name='Shown here', exact=True)).to_have_count(0)
        what.get_by_role('radio').last.click()
        chosen = what.get_by_role('radio', checked=True).inner_text()
        page.evaluate('() => window.letGo()')
        # Once it is drawn the open window offers it, and keeps what was chosen.
        expect(what.get_by_role('radio', name='Shown here', exact=True)).to_be_visible()
        expect(what.get_by_role('radio', name=chosen, exact=True)).to_be_checked()
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Print / PDF', exact=True).click()
        expect(dialog.locator('.export-page').first).to_be_visible()
        expect(page.locator('.toast.error')).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def test_print_settings_kept_with_the_open_view_are_not_somebody_elses_change(browser, live_server, h):
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october, settled, watch
    from .test_browser_schedule_export import open_export, press_print
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.evaluate(f"async () => {{await {STORE}.add('Mine', 'users', {{group: 'location'}});}}")
        settled(page)
        page.evaluate('() => {window.print = () => {};}')
        dialog, _ = open_export(page)
        dialog.get_by_label('Paper', exact=True).select_option('a3')
        with page.expect_response(lambda r: '/api/commands' in r.url and 'table_view.update' in (r.request.post_data or '')) as kept:
            press_print(page, dialog.get_by_role('button', name=re.compile('^Print')).last)
        assert kept.value.ok
        if dialog.count():
            page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        page.evaluate(CHANGE, {'group': 'type'})
        assert page.evaluate(TAB)['changed'] is False
        page.locator('.wb-bar').get_by_role('button', name='Save', exact=True).click()
        expect(page.locator('.wb-bar').get_by_role('button', name='Save', exact=True)).to_have_count(0)
        dialog, _ = open_export(page)
        expect(dialog.get_by_label('Paper', exact=True)).to_have_value('a3')
        expect(page.locator('.toast.error')).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


HOLD = """held => {const send = window.fetch, waiting = []; window.print = () => {}; window.saves = []; window.waiting = waiting;
  window.letGo = () => {window.letGo = null; waiting.splice(0).forEach(go => go());};
  window.fetch = async (...a) => {const url = String(a[0]?.url || a[0]), body = String(a[1]?.body || ''), save = body.includes('table_view.update');
    if (save) window.saves.push(JSON.parse(body).payload.name);
    const answer = await send(...a), print = save && window.saves.length === 1;
    if (window.letGo && (held === 'list' ? url.includes('/api/table-views') && url.includes('planner') : print)) await new Promise(go => waiting.push(go));
    return answer;};}"""


@pytest.mark.parametrize('held', ['list', 'answer'])
def test_a_save_right_after_print_is_not_refused(browser, live_server, h, held):
    """The print settings are kept with the open view. Save and a new name have its new revision before the list of views is read
    again, and wait for the answer that brings it. A change by somebody else is still refused."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october, settled
    from .test_browser_schedule_export import open_export, press_print
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    save = page.locator('.wb-bar').get_by_role('button', name='Save', exact=True)

    def stored():
        [view] = h.get('coordinator', '/api/table-views?table=planner')['views']
        return view
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.evaluate(f"async () => {{await {STORE}.add('Mine', 'users', {{group: 'location'}});}}")
        settled(page)
        dialog, _ = open_export(page)
        dialog.get_by_label('Paper', exact=True).select_option('a3')
        page.evaluate(HOLD, held)
        press_print(page, dialog.get_by_role('button', name=re.compile('^Print')).last)
        page.wait_for_function('() => window.waiting.length > 0')
        if dialog.count():
            page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        page.evaluate(CHANGE, {'group': 'type'})
        save.click()
        if held == 'answer':
            assert page.evaluate('() => window.saves') == ['Mine']  # only the print settings are on their way
            page.evaluate('() => window.letGo()')
        expect(save).to_have_count(0)
        page.evaluate(f"async () => {{await {STORE}.rename('Renamed');}}")
        view = stored()
        assert page.evaluate('() => window.saves') == ['Mine', 'Mine', 'Renamed']
        assert (view['name'], view['definition']['print']['paper'], view['definition']['planner']['group_by']) == ('Renamed', 'a3', 'type')
        if held == 'list':
            page.evaluate('() => window.letGo()')
        settled(page)
        # The list asked for before those saves is older than the page: it says nothing of somebody else.
        assert page.evaluate(TAB)['changed'] is False and page.evaluate(f"async () => {STORE}.meta.revision") == view['revision']

        theirs = h.command('coordinator', 'table_view.update', {'table_key': 'planner', 'name': 'Theirs', 'definition': {**view['definition'], 'print': None}},
                           target=view['id'], revision=view['revision'])['view']
        page.evaluate(CHANGE, {'group': 'service'})
        save.click()
        expect(page.locator('.wb-bar [role=tab][aria-selected=true]')).to_have_accessible_name(re.compile('^Theirs.*changed by someone else, not saved'))
        # What was changed here stays on screen and can be kept as a view of one's own; the stored view is theirs.
        for name in ('Save as new', 'Undo changes to this view'):
            expect(page.locator('.wb-bar').get_by_role('button', name=name, exact=True)).to_be_visible()
        expect(save).to_have_count(0)
        assert page.evaluate(TAB)['view']['group'] == 'service'
        assert [stored()[k] for k in ('revision', 'name', 'definition')] == [theirs[k] for k in ('revision', 'name', 'definition')]
    finally:
        context.close()


@pytest.mark.parametrize('first', ['Save', 'rename'])
def test_print_settings_wait_for_a_save_on_its_way(browser, live_server, h, first):
    """Printed while a save of the view has no answer yet: the settings are kept over what that save leaves, in its name too."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october, settled
    from .test_browser_schedule_export import open_export, press_print
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.evaluate(f"async () => {{await {STORE}.add('Mine', 'users', {{group: 'location'}});}}")
        settled(page)
        page.evaluate(HOLD, 'answer')
        if first == 'Save':
            page.evaluate(CHANGE, {'group': 'type'})
            page.locator('.wb-bar').get_by_role('button', name='Save', exact=True).click()
        else:
            page.evaluate(f"async () => {{void {STORE}.rename('Renamed');}}")
        page.wait_for_function('() => window.waiting.length > 0')
        name, group = ('Mine', 'type') if first == 'Save' else ('Renamed', 'location')
        dialog, _ = open_export(page)
        dialog.get_by_label('Paper', exact=True).select_option('a3')
        press_print(page, dialog.get_by_role('button', name=re.compile('^Print')).last)
        assert page.evaluate('() => window.saves') == [name]  # the settings wait for their turn
        with page.expect_response(lambda r: '/api/commands' in r.url and 'table_view.update' in (r.request.post_data or '')) as kept:
            page.evaluate('() => window.letGo()')
        assert kept.value.ok
        [view] = h.get('coordinator', '/api/table-views?table=planner')['views']
        assert (view['name'], view['definition']['print']['paper'], view['definition']['planner']['group_by']) == (name, 'a3', group)
        settled(page)
        assert page.evaluate(TAB)['changed'] is False and page.evaluate(f"async () => {STORE}.meta.revision") == view['revision']
    finally:
        context.close()


def test_a_group_image_has_every_duty_of_its_people_whatever_the_tab_hides(browser, live_server, h):
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october
    from .test_browser_schedule_export import open_export
    october(h)
    group = {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]},
             'planner': {'mode': 'person', 'range': 'week'}}
    h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': 'First person', 'definition': group})
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, 'schedule/week/2026-10-12?look=new')
        open_tab(page, 'People by rank')
        page.evaluate(CHANGE, {'status': ['locked']})  # no session is locked: the tab shows nobody
        before = page.evaluate(TAB)
        dialog, preview = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        dialog.get_by_role('radio', name='Each group', exact=True).click()
        dialog.get_by_role('button', name=re.compile('Add group')).click()
        page.locator('.picker').get_by_role('option', name=re.compile('^First person')).check()
        page.keyboard.press('Escape')
        expect(preview.locator('.export-title').first).to_have_text('First person')
        expect(preview.locator('.person-group .pg-chip').first).to_be_visible()
        close(page, dialog, before)
    finally:
        context.close()


def test_staff_can_print_this_rota_from_a_year_of_published_days(browser, live_server, h):
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october
    from .test_browser_schedule_export import open_export
    october(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    try:
        show_new(page, 'schedule/year/2026-10-12?look=new')
        before = page.evaluate(TAB)
        dialog, preview = open_export(page)
        pick_range(dialog, 'This rota')
        expect(preview.locator('.wk-day')).to_have_count(10)
        close(page, dialog, before)
    finally:
        context.close()


def test_a_data_file_has_one_line_for_each_session_whatever_the_groups(browser, live_server, h):
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october
    from .test_browser_schedule_export import open_export
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/list/2026-10-14?edit={d['id']}&look=new")
        page.evaluate(CHANGE, {'group': 'status', 'then': 'type'})
        table = page.locator('#schedule-view [data-table=planner-list]')
        expect(table.locator('.dt-subgroup').first).to_be_visible()
        text = as_data(open_export(page)[0], 'As in the list')
        lines = [line for line in text.inner_text().splitlines() if line.strip()]
        assert len(lines) > 1
        assert all(line.count(',') >= lines[0].count(',') for line in lines[1:]), lines
    finally:
        context.close()


def test_a_sheet_of_a_draft_whose_new_check_has_not_answered_counts_no_places(browser, live_server, h):
    """Its heading says "Check out of date" and no sheet or file gives a number of places; from the new check they are back."""
    from .test_be18_command_latency import edit, worker_up
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october
    from .test_browser_schedule_export import open_export
    _, d = october(h)
    shift = next(s for s in h.detail(d)['shifts'] if s['participants'])
    worker_up(h)
    d = edit(h, d, shift, [])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    old, places = 'Check out of date', re.compile(r'\d ?/ ?\d')

    def sheets():
        dialog, preview = open_export(page)
        body = preview.locator('.export-body').first
        dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio', name='Services by day', exact=True).click()
        expect(preview.locator('.xl-table').first).to_be_visible()
        yield preview, body
        dialog.get_by_role('radiogroup', name='Layout', exact=True).get_by_role('radio', name='As on screen', exact=True).click()
        expect(preview.locator('.xl-table')).to_have_count(0)
        expect(body).to_be_visible()
        yield preview, body
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)

    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        for preview, body in sheets():
            expect(preview.locator('.export-page').first).to_contain_text(old)
            expect(body).not_to_contain_text(places)
            expect(body).not_to_contain_text('Covered')
        h.lifecycle(h.detail(d)['workspace'], 'validate')
        page.reload()
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        for preview, body in sheets():
            expect(preview.locator('.export-page').first).not_to_contain_text(old)
            expect(body).to_contain_text(places)
    finally:
        context.close()


def test_the_sheets_are_offered_from_the_new_schedule_and_keep_its_filters(browser, live_server, h, tmp_path):
    """Print or export's own sheets draw the sessions the tab shows, and no other; "As on screen" is the new Schedule's drawing,
    and the interactive page holds the same sessions."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_export_layouts import choose, open_dialog, save
    from .test_browser_export_supervisors import transaction, m
    from .test_browser_schedule import at, october, watch
    from .test_browser_schedule_export import open_export
    from .test_browser_schedule_page import held_by
    _, d = october(h, ends='2026-10-28')
    d = h.shift(d, *at(22), people=[])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        # Needs cover keeps 15 October, which has nobody, and leaves out 14 October, which is staffed.
        open_tab(page, 'Needs cover')
        before = page.evaluate(TAB)
        dialog, preview = open_export(page)
        layouts = dialog.get_by_role('radiogroup', name='Layout', exact=True)
        dialog.get_by_label('Active filters', exact=True).check()
        for name in ('Services by day', 'List'):
            layouts.get_by_role('radio', name=name, exact=True).click()
            sheet = preview.locator('.xl-table').first
            expect(sheet).to_be_visible()
            expect(preview.locator('.export-body [data-shift]')).not_to_have_count(0)
            expect(preview.locator('.export-filters').first).to_contain_text('Open places or Breaks a rule')
        expect(sheet).to_contain_text('15 Oct')
        expect(sheet).not_to_contain_text('14 Oct')
        layouts.get_by_role('radio', name='As on screen', exact=True).click()
        expect(preview.locator('.xl-table')).to_have_count(0)
        close(page, dialog, before)

        open_tab(page, 'Day')
        dialog, preview = open_export(page)
        expect(preview.locator('.wl-hours-body').first).to_be_visible()
        close(page, dialog, page.evaluate(TAB))

        # The interactive page has the sessions the filter keeps, and nobody of those it leaves out (12 October is published beside the draft).
        with transaction(h.app.state.engine) as db:
            alex = db.get(m.Person, h.seed['people'][0]).display_name
        for name, days, on in (('Week', {'2026-10-12', '2026-10-14', '2026-10-15'}, True), ('Needs cover', {'2026-10-15'}, False)):
            open_tab(page, name)
            dialog = open_dialog(page)
            choose(dialog, 'Format', 'Web page (HTML)')
            card = dialog.locator('.export-page-card')
            expect(card).to_be_visible()
            if on:
                expect(card).not_to_contain_text('Filtered')
            else:
                expect(card).to_contain_text(re.compile('Filtered: .*Open places or Breaks a rule · 1 of 2 sessions'))
            file = save(page, dialog, 'Save HTML', tmp_path)
            held = held_by(file)
            assert {held['days'][s['d']] for s in held['sessions']} == days, name
            assert (alex in file.read_text(encoding='utf-8')) is on, name
        assert not errors, errors
    finally:
        context.close()


def test_published_paper_names_who_is_absent_and_nobody_who_does_not_count(browser, live_server, h):
    """One of two people on a published duty loses the clinic's eligibility, and another goes on leave. On screen the new
    Schedule marks both; on paper, which may hang on a wall, each of its views says how many do not count and never who, and
    Coverage, which has only figures, writes who is absent."""
    from .test_browser_export_supervisors import transaction, m
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_published_changes import published
    from .test_browser_schedule import settled, watch
    from .test_browser_schedule_export import open_export
    day, later = published(h)
    first, _, third = h.seed['people']
    with transaction(h.app.state.engine) as db:
        row = db.query(m.Eligibility).filter_by(department_id=h.seed['department_id'], person_id=first, service_id=h.seed['services'][0]).one()
        target, revision = row.id, row.revision
    h.command('credentialer', 'eligibility.end', {'ends_on': day.isoformat(), 'reason': 'Authorisation ends before the duty'}, target, revision)
    h.command('coordinator', 'availability.record', {'person_id': third, 'kind': 'recorded_leave', 'start': f'{later.isoformat()}T00:00:00+02:00',
                                                     'end': f'{later.isoformat()}T23:00:00+02:00', 'private_reason': 'Approved leave'})
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f'schedule/week/{day.isoformat()}?edit=none&look=new')
        for layout in ('coverage', 'board', 'hours', 'month', 'list', 'grid', 'people'):
            page.evaluate(CHANGE, {'layout': layout})
            settled(page)
            dialog, preview = open_export(page)
            pick_range(dialog, '2 weeks')
            body = preview.locator('.export-body').first
            if layout != 'people':  # each person's own row: a number beside it would be about them
                expect(body.get_by_text('1 not counted', exact=True).first, layout).to_be_visible()
            expect(preview.locator('.wl-breaks, .pchip .iss-mark, .pg-chip .iss-mark, .mx-item .iss-mark'), layout).to_have_count(0)
            expect(preview, layout).not_to_contain_text('NC')
            if layout == 'coverage':
                expect(preview.locator('.wl-cell-absent')).to_have_text(re.compile(r'^\S.* absent$'))
            page.keyboard.press('Escape')
            expect(dialog).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def test_every_wide_view_is_whole_on_its_pages(browser, live_server, h):
    """Coverage scrolls on screen; on paper its last days and its Total were cut off while the dialog said one page (#4945).
    No view, over two weeks or a month, has a cell outside its page or inside a box that hides it."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october, settled, watch
    from .test_browser_schedule_export import open_export, whole
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    lost = """pages => pages.flatMap((p, at) => { const paper = p.getBoundingClientRect();
        return [...p.querySelectorAll('th,td,[role=columnheader],[role=gridcell],[role=cell],.wl-day,.wl-session')].filter(n => { const r = n.getBoundingClientRect(); if (!r.width || n.closest('.sr-only')) return false;
            if (r.right > paper.right + 1 || r.left < paper.left - 1) return true;
            for (let q = n.parentElement; q && q !== p; q = q.parentElement) if (getComputedStyle(q).overflowX !== 'visible' && r.right > q.getBoundingClientRect().right + 1) return true;
            return false; }).map(n => [at, n.className, n.textContent.slice(0, 40)]); }).slice(0, 5)"""
    try:
        show_new(page, f"schedule/week/2026-10-05?edit={d['id']}&look=new")
        for layout in ('coverage', 'board', 'hours', 'month', 'list', 'grid', 'people'):
            page.evaluate(CHANGE, {'layout': layout})
            settled(page)
            dialog, preview = open_export(page)
            for name in ('2 weeks', 'This month'):
                pick_range(dialog, name)
                expect(preview.get_by_text('Drawing…', exact=True)).to_have_count(0)
                whole(preview)
                assert preview.locator('.export-page').evaluate_all(lost) == [], (layout, name)
                if layout == 'coverage':
                    expect(preview.locator('.wl-cover thead .wl-cover-total').first).to_be_visible()
                    days = preview.locator('.wl-cover thead').first.locator('.wl-dh').count()
                    assert days == (14 if name == '2 weeks' else 31), days
            page.keyboard.press('Escape')
            expect(dialog).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def told(name, text, word, others):
    """Where a saved page tells what was searched for, or names somebody the search leaves out: its file name, its title, the
    object it draws or the rest of it (the search field is drawn from these). The word is written as no name in the app is."""
    title, held = re.search(r'<title>(.*?)</title>', text, re.S)[1], re.search(r'id="page-data">(.*?)</script>', text, re.S)[1]
    return [(where, w) for where, part in (('name', name), ('title', title), ('data', held), ('page', text)) for w in (word, *others) if w in part]


def test_what_a_saved_page_would_tell_of_a_search_is_found():
    """The control of the check below: the word, or a name left out, in any one part is found there."""
    parts = {'name': 'Week.html', 'title': 'Week', 'data': '{"people":[{"n":"Staff 03"}]}', 'page': '<input>'}
    whole = lambda p: (p['name'], f'<title>{p["title"]}</title><script id="page-data">{p["data"]}</script>{p["page"]}')  # noqa: E731
    assert told(*whole(parts), 'sTAFF 03', ['Staff 01']) == []
    for where in parts:
        for word in ('sTAFF 03', 'Staff 01'):
            assert (where, word) in told(*whole({**parts, where: parts[where] + word}), 'sTAFF 03', ['Staff 01'])


@pytest.mark.parametrize('shown', ['published', 'draft'])
def test_every_file_says_how_many_are_left_out_and_never_whom_was_searched_for(browser, live_server, h, tmp_path, shown):
    """A search keeps one of three people. Print, picture, web page and data say so with *Active filters* off, on every page,
    published or draft: that a search did it and how many are left, never the word. A whole one has no such line."""
    from .test_browser_export_layouts import choose, open_dialog, save
    from .test_browser_export_supervisors import transaction, m
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_published_changes import published
    from .test_browser_schedule import settled, watch
    from .test_browser_schedule_page import held_by
    first, later = published(h)  # two days apart, so the two weeks shown begin with the first one's
    with transaction(h.app.state.engine) as db:
        *others, third = [db.get(m.Person, p).display_name for p in h.seed['people']]
    word = third.swapcase()  # as nothing in a file is written, so that the word itself would be found
    draft = h.workspace('Own draft', later.isoformat(), (later + timedelta(days=7)).isoformat())
    draft = h.shift(draft, start=f'{later.isoformat()}T13:00:00+02:00', end=f'{later.isoformat()}T16:00:00+02:00', people=[h.seed['people'][2]])['workspace']
    draft = h.shift(draft, start=f'{later.isoformat()}T17:00:00+02:00', end=f'{later.isoformat()}T19:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)

    def files(dialog, preview, line):
        """Each format's preview has `line`, or with '' no such line."""
        for name, pages in (('Print / PDF', '.export-page'), ('Image (PNG)', '.export-page')):
            dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name=name, exact=True).click()
            expect(dialog.get_by_label('Active filters', exact=True)).not_to_be_checked()
            shown = preview.locator(pages)
            expect(shown.first, name).to_be_visible()
            expect(preview, name).not_to_have_attribute('aria-busy', 'true')
            if line:
                expect(preview.locator('.export-filters').first, name).to_have_text('Filtered ' + line)
            expect(preview.locator('.export-filters'), name).to_have_count(shown.count() if line else 0)
        # A machine reads the data: its columns stay the same, and the window says what is left out.
        rows, said = as_data(dialog, 'As in the list').inner_text().split('\n'), dialog.locator('#export-summary')
        assert 'Filtered' not in rows[0], rows
        expect(said).to_have_text(re.compile(f' · Filtered {re.escape(line)}$' if line else r'^\d+ rows? · (?!.*Filtered)'))

    def workbook(dialog, line):
        """The server's file of what is shown says it in the window, in its name and on a sheet of its own; its table begins with the header."""
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
        dialog.get_by_role('radiogroup', name='What', exact=True).get_by_role('radio', name='Shown here', exact=True).click()
        told = dialog.locator('.export-tabular-facts > div', has_text='Filtered').locator('dd')
        expect(told).to_have_text([line] if line else [])
        with page.expect_download() as saved:
            dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        assert saved.value.suggested_filename.endswith('-filtered.xlsx') == bool(line), saved.value.suggested_filename
        with ZipFile(saved.value.path()) as book:
            table = book.read('xl/worksheets/sheet1.xml').decode()
            header = re.search(r'<row r="1">(.*?)</row>', table)[1]
            assert ('<row r="3"' in table) == (not line), 'the two sessions, or the one the search keeps'
            assert '>Date<' in header and (f'>{escape(line)}<' in book.read('xl/worksheets/sheet2.xml').decode() if line else 'xl/worksheets/sheet2.xml' not in book.namelist())
        expect(dialog).to_have_count(0)

    def interactive(line):
        """The page that leaves the app says it in the window and in itself, and holds neither the word nor whom the search leaves out."""
        dialog = open_dialog(page)
        choose(dialog, 'Format', 'Web page (HTML)')
        card = dialog.locator('.export-page-card')
        expect(card).to_be_visible()
        expect(card.get_by_text(re.compile('^Filtered'))).to_have_text(['Filtered ' + line] if line else [])
        file = save(page, dialog, 'Save HTML', tmp_path)
        text, held = file.read_text(encoding='utf-8'), held_by(file)
        assert held.get('left', '') == (line and 'Filtered ' + line), held.get('left')
        assert told(file.name, text, word, others if line else []) == [] and ([p['n'] for p in held['people']] == [third]) == bool(line)

    try:
        route, line = (draft['id'], 'by search · 1 of 2 people') if shown == 'draft' else ('none', 'by search · 1 of 3 people')
        show_new(page, f'schedule/week/{first.isoformat()}?edit={route}&look=new')
        for search in ('', word):
            page.evaluate(CHANGE, {'layout': 'grid', 'range': '2weeks', 'search': search})
            settled(page)
            dialog = open_dialog(page)
            choose(dialog, 'Format', 'Print / PDF')  # the last one was a web page
            files(dialog, dialog.get_by_role('img', name='Preview of the pages', exact=True), search and line)
            workbook(dialog, search and 'by search · 1 of 2 sessions')
            interactive(search and line)
        assert not errors, errors
    finally:
        context.close()


def test_a_session_outside_the_hours_or_days_shown_is_counted_where_the_sheet_does_not_tell(browser, live_server, h):
    """A Day tab from 7 to 12 leaves an afternoon out: its page says so, and the data, which has it, does not. A List without
    one weekday says how many sessions that takes away; a Week, whose headings lack the day, does not."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_published_changes import published
    from .test_browser_schedule import settled, watch
    from .test_browser_schedule_export import open_export
    day, later = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    away = later.weekday()
    cases = (({'layout': 'hours', 'range': 'day', 'window': {'start': '07:00', 'end': '12:00'}}, '1 session outside 07:00–12:00', ''),
             ({'layout': 'hours', 'range': 'day', 'window': {'start': '07:00', 'end': '14:00'}}, '', ''),
             ({'layout': 'list', 'range': '2weeks', 'weekdays': [d for d in range(7) if d != away]}, *[f'1 session on {later:%a}'] * 2),
             ({'layout': 'grid', 'range': '2weeks', 'weekdays': [d for d in range(7) if d != away]}, '', f'1 session on {later:%a}'))
    try:
        show_new(page, f'schedule/week/{day.isoformat()}?edit=none&look=new')
        for part, sheet, data in cases:
            page.evaluate(CHANGE, {'window': None, 'weekdays': None, **part})
            settled(page)
            dialog, preview = open_export(page)
            if sheet:
                expect(preview.locator('.export-filters').first).to_have_text('Filtered: ' + sheet)
            else:
                expect(preview.locator('.export-filters')).to_have_count(0)
            assert 'Filtered' not in as_data(dialog, 'As in the list').inner_text().split('\n')[0]
            expect(dialog.locator('#export-summary')).to_have_text(re.compile(f' · Filtered: {re.escape(data)}$' if data else r'^\d+ rows? · (?!.*Filtered)'))
            dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Print / PDF', exact=True).click()
            expect(preview.locator('.export-page').first).to_be_visible()
            page.keyboard.press('Escape')
            expect(dialog).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


PLACE = {'match': 'all', 'conditions': [{'field': 'location_ids', 'op': 'any', 'values': ['PLACE']}]}
# Each way to narrow the page, for the draft below: what changes in the open tab, the sessions the page then has, and how the file
# names it ('' where it only counts, None where nothing is left out).
NARROWED = {
    'whole': ({}, 'open alex twice late night closed gone weekend', None),
    'search': ({'search': 'THIRD'}, 'late night', 'by search'),
    'place': ({'filter': PLACE}, 'weekend', 'PLACE'),
    'open': ({'status': ['open']}, 'open', 'Open places'),
    'breaks': ({'status': ['breaks']}, 'open twice night', 'Breaks a rule'),  # nobody on it, and two too soon after the one before
    'group': ({'group': 'location', 'hiddenGroups': ['PLACE']}, 'open alex twice late night closed gone', '1 group hidden'),
    'mine': ({'layers': {'draft': True, 'leave': False, 'wishes': False, 'rotations': False, 'mine': True, 'mode': 'edit', 'onlyDiff': False}}, 'late night', 'Only my duties'),
    'weekdays': ({'weekdays': [0, 1, 2, 3, 4]}, 'open alex twice late night closed gone', 'Without Sat'),  # the rota begins on the Monday: its file has no Sunday
    'hours in a week': ({'window': {'start': '07:00', 'end': '13:00'}}, 'open alex twice late night closed gone weekend', None),  # its cards have no hours to cut
    'hours': ({'layout': 'hours', 'window': {'start': '07:00', 'end': '13:00'}}, 'alex', '1 of 2 sessions'),
    'hours after a night': ({'layout': 'hours', 'window': {'start': '07:00', 'end': '13:00'}}, 'night', None),  # the late one ends before them
    'hours in counts': ({'cells': 'counts', 'window': {'start': '07:00', 'end': '13:00'}}, 'open alex night weekend', '4 of 8 sessions'),
    'people': ({'layout': 'people', 'search': 'THIRD'}, 'open late night', 'by search'),
    'list': ({'layout': 'list'}, 'open alex twice late night closed gone weekend', None),
    'list open': ({'layout': 'list', 'status': ['open']}, 'open', 'Open places'),
    'board place': ({'layout': 'board', 'filter': PLACE}, 'weekend', 'PLACE'),
    'day by hours': ({'layout': 'hours', 'range': 'day', 'window': {'start': '07:00', 'end': '13:00'}}, 'open', None),
    'coverage': ({'layout': 'coverage'}, 'open alex twice late night closed gone weekend', None),
    'month': ({'layout': 'month'}, 'open alex twice late night closed gone weekend', None),
    'counts': ({'cells': 'counts'}, 'open alex twice late night weekend', ''),
    'folded': ({'group': 'location', 'open': 'none', 'flipped': []}, 'open alex twice late night closed gone weekend', None),
    'people whole': ({'layout': 'people'}, 'open alex twice late night weekend', ''),
}
# On the page, but nothing of them drawn until their group is opened (one with an issue keeps its mark at the head): in the file,
# and nothing to say.
FOLDED = {'folded': 'alex late closed gone weekend'}
# With a row for each person, one with nobody on it is only counted, in the row of open places; a day may show two duties as one.
COUNTED = {'people': 'open', 'people whole': 'open twice'}
# The view as it began, turned to another layout as its own button does (rows, columns and cells follow), and changed.
TURN = f"""async ([start, {{layout, ...part}}]) => {{const {{setLayout}} = await window.importBundle('wb_view.js'), s = {STORE};
    return s.change(v => {{Object.assign(v, structuredClone(start)); if (layout) setLayout(v, layout); Object.assign(v, part);}});}}"""
DAY = {'hours': '2026-10-06', 'hours after a night': '2026-10-08'}  # a view of one day; the others hold the Monday's week


def narrowed_week(h):
    """A checked draft 5-11 Oct: nobody on Monday; Alex twice on Tuesday; the third person late on Wednesday, past midnight, and too early after it
    on Thursday; two closed sessions on Friday, one with nobody on it; Jordan at the other place on Saturday."""
    from .test_browser_schedule import at, checked
    a, b, c = h.seed['people']
    h.policy({'kind': 'min_rest', 'hours': 11})
    d, ids = h.workspace('Own draft', '2026-10-05', '2026-10-12'), {}
    for name, when, who, place in (('open', at(5), [], 0), ('alex', at(6), [a], 0), ('twice', at(6, '14', '18'), [a], 0), ('late', (at(7, '17')[0], at(8, end='02')[1]), [c], 0), ('night', at(8, '05', '09'), [c], 0),
                                   ('closed', at(9), [b], 0), ('gone', at(9, '14', '18'), [], 0), ('weekend', at(10), [b], 1)):
        made = h.shift(d, *when, people=who, location=place)
        d, ids[name] = made['workspace'], made['shift_id']
    d = h.command('coordinator', 'shift.action', {'workspace_id': d['id'], 'action': 'cancel', 'shift_ids': [ids['closed'], ids['gone']], 'reason': 'Synthetic closure'},
                  revision=d['revision'])['workspace']
    return checked(h, d), ids


def not_the_page(drawn, saved, folded):
    """What stands on the page and is not in the file, or the other way round; `folded`: what the page has without a mark of its own."""
    return (drawn - saved) | (saved - drawn - set(folded.split()))


def offers_shown(dialog):
    dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
    what = dialog.get_by_role('radiogroup', name='What', exact=True)
    expect(what.get_by_role('radio').first).to_be_visible()
    return what.get_by_role('radio', name='Shown here', exact=True).count() == 1


def shown_and_saved(page, ids):
    """The sessions the page draws, those the Excel file of "Shown here" asks for, and its Filtered line (None: no such line)."""
    from .test_browser_schedule_export import open_export
    drawn = {name for name, id in ids.items() if page.locator(f'#schedule-view :is([data-shift="{id}"],[data-session~="{id}"],[data-sessions~="{id}"])').count()}
    dialog, _ = open_export(page)
    dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
    dialog.get_by_role('radiogroup', name='What', exact=True).get_by_role('radio', name='Shown here', exact=True).click()
    line = dialog.locator('.export-tabular-facts > div', has_text='Filtered').locator('dd').all_inner_texts()
    with page.expect_request(lambda r: r.url.endswith('/api/schedule/export')) as asked:
        dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
    body = asked.value.post_data_json
    expect(dialog).to_have_count(0)
    assert body.get('filtered') == (line[0] if line else None)
    return drawn, {name for name, id in ids.items() if id in body['shift_ids']}, body.get('filtered')


@pytest.mark.parametrize('ways', [list(NARROWED)[:4], list(NARROWED)[4:7], list(NARROWED)[7:13], list(NARROWED)[13:17], list(NARROWED)[17:20], list(NARROWED)[20:]],
                         ids=['filters', 'own_and_groups', 'days_and_people', 'layouts', 'more_layouts', 'folded_and_more'])
def test_the_file_of_what_is_shown_has_the_sessions_on_the_page_and_no_other(browser, live_server, h, ways):
    """However the page is narrowed, the file asks for exactly the sessions drawn, and says that something is left out."""
    from .test_browser_export_supervisors import transaction, m
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import settled, watch
    d, ids = narrowed_week(h)
    with transaction(h.app.state.engine) as db:
        words = {'PLACE': h.seed['locations'][1], 'THIRD': db.get(m.Person, h.seed['people'][2]).display_name}
        place = db.get(m.Location, h.seed['locations'][1]).name
        db.get(m.Identity, h.seed['identities']['coordinator']).person_id = h.seed['people'][2]  # a planner with duties of their own
    fill = lambda x: words.get(x, x) if isinstance(x, str) else {k: fill(v) for k, v in x.items()} if isinstance(x, dict) else [fill(v) for v in x] if isinstance(x, list) else x
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors, wrong = watch(page), []
    try:
        show_new(page, f"schedule/week/2026-10-05?edit={d['id']}&look=new")
        start = page.evaluate(f"async () => structuredClone({STORE}.view)")
        for way in ways:
            part, want, said = NARROWED[way]
            show_new(page, f"schedule/week/{DAY.get(way, '2026-10-05')}?edit={d['id']}&look=new")
            page.evaluate(TURN, [start, fill(part)])
            settled(page)
            drawn, saved, line = shown_and_saved(page, ids)
            if saved != set(want.split()) or not_the_page(drawn, saved, FOLDED.get(way, COUNTED.get(way, ''))) or drawn & set(FOLDED.get(way, '').split()) or (line is None) != (said is None) or said and (place if said == 'PLACE' else said) not in line:
                wrong.append((way, sorted(drawn), sorted(saved), line))
        if 'day by hours' in ways:
            # A year says nothing of the sessions it draws, so no file of them is offered.
            from .test_browser_schedule_export import open_export
            page.evaluate(TURN, [start, {'layout': 'year'}])
            settled(page)
            assert not offers_shown(open_export(page)[0])
            page.keyboard.press('Escape')
        assert not wrong, wrong
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('view', ['week', 'month', 'list', 'people', 'coverage'])
def test_the_file_has_the_sessions_on_the_page_in_the_earlier_look_too(browser, live_server, h, view):
    """Whole, and with each of the two switches above the earlier Filter. Its Coverage has no place for a closed
    session, and People none for a closed one with nobody on it."""
    from .test_browser import choose_radio, navigate, planner_filter, view_settings
    from .test_browser_schedule import settled, watch
    d, ids = narrowed_week(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors, wrong = watch(page), []
    folded, absent = 'open twice' if view == 'people' else '', {'coverage': ('closed', 'gone'), 'people': ('gone',)}.get(view, ())
    try:
        navigate(page, f"schedule/{view}/2026-10-05?edit={d['id']}"); settled(page)
        for name, want, said in ((None, set(ids) - set(absent), 'sessions' if absent else ''),
                                 ('Only sessions with open places', {'open'}, 'Open places'), ('Only sessions that break a rule', {'open', 'twice', 'night'}, 'Breaks a rule')):
            if name:
                planner_filter(page).get_by_role('checkbox', name=name, exact=True).check()
                close_popover(page); settled(page)
            drawn, saved, line = shown_and_saved(page, ids)
            if saved != want or not_the_page(drawn, saved, folded) or (said not in line if said and line else bool(said) != bool(line)):
                wrong.append((view, name, sorted(drawn), sorted(saved), line))
            if name:
                planner_filter(page).get_by_role('checkbox', name=name, exact=True).uncheck()
                close_popover(page); settled(page)
        if view == 'people':  # rows of one height: Alex's second duty on Tuesday is behind "+1", and in the file all the same
            choose_radio(view_settings(page.locator('.planner-toolbar')), 'Row height', 'Same for every row')
            close_popover(page); settled(page)
            tuesday = page.locator(f'#schedule-view [data-row-person="{h.seed["people"][0]}"] .pg-cell[data-day="2026-10-06"]')
            expect(tuesday.locator('.pg-chip')).to_have_count(1)
            expect(tuesday.get_by_role('button', name=re.compile('^1 more duty for '))).to_be_visible()
            _, saved, line = shown_and_saved(page, ids)
            assert (saved, line) == (set(ids) - {'gone'}, '7 of 8 sessions')
        assert not wrong, wrong
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('layout', ['grid', 'board'])
def test_beside_another_rota_no_file_of_what_is_shown_is_offered(browser, live_server, h, layout):
    """Side by side draws two rotas with the same grids, the other one last: its list is never taken for the open rota's. Back
    alone, the open rota's is offered again."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import at, checked, settled, watch
    from .test_browser_schedule_export import open_export
    d, ids = narrowed_week(h)
    other = checked(h, h.shift(h.workspace('Another draft', '2026-10-05', '2026-10-12'), *at(6), people=[])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-05?edit={d['id']}&look=new")
        page.evaluate(CHANGE, {'layout': layout})
        settled(page)
        show_new(page, f"schedule/week/2026-10-05?edit={d['id']}&mode=side&compare={other['id']}&look=new")
        two = page.locator('.wl-compare')
        expect(two.locator(f'[data-shift="{ids["alex"]}"],[data-session="{ids["alex"]}"]').first).to_be_visible()  # both rotas are drawn
        assert not offers_shown(open_export(page)[0])
        page.keyboard.press('Escape')
        two.get_by_role('button', name='Close comparison').click()
        expect(two).to_have_count(0)
        settled(page)
        _, saved, line = shown_and_saved(page, ids)
        assert (saved, line) == (set(ids), None)
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('shared', ['the first', 'the second'])
def test_of_two_equal_views_only_the_open_one_is_written(browser, live_server, h, shared):
    """One is shared with everyone. From the first to the second nothing is drawn differently: print settings, a new name,
    the default and deleting still concern the second alone, and the address names it."""
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october
    from .test_browser_schedule_export import open_export, press_print
    _, d = october(h)
    first, second = (h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': f'{n.capitalize()} print',
        'definition': {'planner': {'mode': 'week', 'range': 'week'}}, **({'scope': 'department'} if shared.endswith(n) else {})})['view']['id']
        for n in ('first', 'second'))

    def stored():
        read = h.get('coordinator', '/api/table-views?table=planner')
        return ({v['id']: (v['name'], v['scope'], (v['definition'].get('print') or {}).get('paper')) for v in read['views']},
                read['defaults'].get('personal_view_id'))
    scopes = ['department', 'personal'] if shared == 'the first' else ['personal', 'department']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    run = lambda call: page.evaluate(f"async () => {{await {STORE}.{call};}}")
    try:
        show_new(page, f"schedule/v.{first}/2026-10-14?edit={d['id']}&look=new")
        expect(page).to_have_url(re.compile('#schedule/v[.]' + first + '/'))
        open_tab(page, 'Second print')
        page.evaluate('() => {window.print = () => {};}')
        dialog, _ = open_export(page)
        dialog.get_by_label('Paper', exact=True).select_option('a3')
        with page.expect_response(lambda r: '/api/commands' in r.url and 'table_view.update' in (r.request.post_data or '')) as kept:
            press_print(page, dialog.get_by_role('button', name=re.compile('^Print')).last)
        assert kept.value.ok
        assert stored()[0] == {first: ('First print', scopes[0], None), second: ('Second print', scopes[1], 'a3')}
        if dialog.count():
            page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        expect(page).to_have_url(re.compile('#schedule/v[.]' + second + '/'))

        run("rename('Wide print')")
        run("setDefault('personal')")
        views, default = stored()
        assert views == {first: ('First print', scopes[0], None), second: ('Wide print', scopes[1], 'a3')} and default == second
        expect(page).to_have_url(re.compile('#schedule/v[.]' + second + '/'))
        run('remove()')
        assert stored()[0] == {first: ('First print', scopes[0], None)}
        open_tab(page, 'First print')
        expect(page).to_have_url(re.compile('#schedule/v[.]' + first + '/'))
    finally:
        context.close()

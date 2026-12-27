"""The view tabs, tools and settings shared by the new Schedule and Rules, mounted on their own page part (no screen
uses them by default yet). Synthetic data only."""
import re
from contextlib import contextmanager

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import WEB_KEPT_READS
from .test_browser import browser, live_server, reads_settled, route_fetch, sign_in, wait_held  # noqa: F401

pytestmark = pytest.mark.browser

MOUNT = """async ([kind, planner]) => {
  const base = document.querySelector('script[src*="start.js"]').src, load = f => import(new URL(f, base).href);
  const [stores, tabs, settings, look, dims] = await Promise.all(['wb_store.js', 'wb_tabs.js', 'wb_settings.js', 'wb_switch.js', 'wb_dims.js'].map(load));
  await look.loadStyle('workbench.css');
  const rows = (...names) => names.map((name, i) => ({id: name.toLowerCase().replace(/ /g, '-'), name, active: true, sort_order: i}));
  const catalogues = {services: rows('Synthetic ward', 'Synthetic clinic'), assignment_types: rows('Early duty', 'Night duty'), locations: rows('Room one'),
    people: [], categories: rows('Registrar', 'Consultant'), programmes: [], memberships: [], programme_memberships: []};
  const store = kind === 'schedule' ? stores.scheduleStore({planner}) : stores.rulesStore();
  await store.ready;
  const host = {planner, search: {label: 'Search the page'}, counts: () => ({shown: 9, of: 43, noun: ['session', 'sessions']}),
    groupWords: (field, values) => values.length > 1 ? `${values.length} services together` : null,
    fields: () => [{key: 'service_ids', label: 'Service', choices: catalogues.services.map(s => ({value: s.id, label: s.name}))}],
    dims: kind === 'schedule' ? () => dims.dimensions({catalogues, data: null, times: [], name: p => p?.name || '', test: () => ({keeps: () => true})}, store.view) : undefined,
    label: {now: () => ({parts: ['short'], separator: 'dot', honorific: 'none'}), preview: l => 'Synthetic ' + l.parts.join('+'), part: p => p},
    totals: {choices: () => [], name: k => k, hint: () => ''}, tags: () => [], groups: () => [], columns: () => [{key: 'a', label: 'Date'}, {key: 'b', label: 'Duty type'}]};
  const main = document.querySelector('#main'), row = document.createElement('div'), area = document.createElement('div');
  row.style.display = 'flex'; area.style.position = 'relative'; area.style.height = '700px';
  const strip = tabs.filteredStrip(store, host); store.on(() => strip.refresh());
  row.append(tabs.viewTabs(store, {planner}), tabs.viewTools(store, host)); area.append(settings.settingsPanel(store, host));
  main.replaceChildren(row, strip, area); window.views = {store, row, open: page => settings.openSettings(store, page)};
}"""


def mounted(browser, live_server, role='coordinator', kind='schedule', route='requests'):
    context, page = sign_in(browser, live_server, role, viewport={'width': 1440, 'height': 900}, route=route)
    reads_settled(page)
    page.errors = []
    page.on('pageerror', lambda e: page.errors.append(str(e)))
    page.evaluate(MOUNT, [kind, role != 'staff'])
    return context, page


def tab(page, name):
    return page.get_by_role('tab', name=re.compile('^' + re.escape(name) + r'( ?,|$)'))


def test_a_view_is_changed_saved_shared_locked_and_deleted(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        expect(tab(page, 'Week')).to_have_attribute('aria-selected', 'true')
        page.get_by_role('button', name='New view').click()
        new = page.get_by_role('dialog', name='New view')
        name = new.get_by_label('View name')
        expect(name).to_be_focused()
        name.fill('My board')
        new.get_by_role('button', name='Board').click()
        expect(tab(page, 'My board')).to_have_attribute('aria-selected', 'true')
        menu = page.get_by_role('dialog', name='View', exact=True)

        page.get_by_role('button', name='View settings', exact=True).click()
        panel = page.get_by_role('dialog', name='View settings')
        panel.get_by_role('radio', name='List', exact=True).click()
        panel.get_by_label('Group by').click()
        page.get_by_role('listbox', name='Group by').get_by_role('option', name='Duty type').click()
        panel.get_by_role('button', name=re.compile('^Sort')).click()
        page.get_by_role('dialog', name='Sort').get_by_role('button', name='Location').click()
        expect(tab(page, 'My board')).to_have_accessible_name(re.compile('not saved'))
        page.get_by_role('dialog', name='Sort').get_by_role('button', name='Save', exact=True).click()
        expect(tab(page, 'My board')).not_to_have_accessible_name(re.compile('not saved'))
        page.keyboard.press('Escape')
        page.keyboard.press('Escape')
        expect(page.locator('.wb-panel')).to_be_hidden()

        tab(page, 'My board').click()
        share = menu.get_by_role('switch', name='Everyone can see it')
        share.click()
        expect(share).to_have_attribute('aria-checked', 'true')
        menu.get_by_role('button', name='Lock', exact=True).click()
        expect(tab(page, 'My board')).to_have_accessible_name(re.compile('locked'))
        assert page.evaluate("views.store.change(v => {v.group = 'none';})") is False
        assert page.evaluate("views.store.change(v => {v.search = 'x';})") is True  # looking is not a change
        page.evaluate('views.store.discard()')

        # Another browser of the same person reads it from the server: name, lock, layout, grouping, sort and who sees it.
        page.evaluate("localStorage.clear(); (async () => {const m = await import(new URL('table_view.js', document.querySelector('script[src*=\"start.js\"]').src).href); m.keepPageState('wb-schedule', {});})()")
        page.evaluate(MOUNT, ['schedule', True])
        page.get_by_role('button', name='All views').click()  # there is no room for its tab until it is open
        page.get_by_role('menuitemradio', name='My board').click()
        assert page.evaluate('(({view, meta}) => [meta.name, meta.scope, meta.locked, view.layout, view.group, view.sort])(views.store)') == \
            ['My board', 'department', True, 'list', 'type', [{'key': 'location', 'dir': 'asc'}]]
        tab(page, 'My board').click()
        menu.get_by_role('button', name='Delete view').click()
        expect(tab(page, 'My board')).to_have_count(0)
        assert page.errors == []
    finally:
        context.close()


@pytest.mark.parametrize('kind,role', [('schedule', 'coordinator'), ('schedule', 'staff'), ('rules', 'coordinator')])
def test_every_settings_page_opens_and_keeps_the_keyboard(browser, live_server, kind, role):
    context, page = mounted(browser, live_server, role, kind)
    try:
        pages = ['main', 'filter', 'group', 'sort', 'details', 'size', 'columns'] + (
            ['axes', 'days', 'names', 'heads', 'colour', 'icons', 'bench', 'layers', 'teams', 'totals'] if kind == 'schedule' else ['nav'])
        for name in pages:
            page.evaluate("name => views.open(name)", name)
            shown = page.locator(f'.wb-page[data-settings={name}]')
            expect(shown).to_be_visible()
            assert shown.evaluate("""box => [...box.querySelectorAll('button,select,input')].filter(n => n.getClientRects().length)
              .filter(n => {const r = n.getBoundingClientRect(), c = box.closest('.wb-panel').getBoundingClientRect(); return r.right > c.right + 1 || r.height < 23.5;})
              .map(n => n.outerHTML.slice(0, 120))""") == [], name
        # A choice leaves the keyboard on the control just used.
        page.evaluate("views.open('size')")
        page.get_by_role('radio', name='Large').click()
        expect(page.get_by_role('radio', name='Large')).to_be_focused()
        if kind == 'rules':  # what there is to settle is grouped by its issue or not at all, in one order
            page.evaluate("views.store.change(v => {v.mode = 'attention';}); views.open('group')")
            groups = page.get_by_role('radiogroup', name='Group by').get_by_role('radio')
            expect(groups).to_have_text(['Issue', 'None'])
            expect(groups.first).to_have_attribute('aria-checked', 'true')
            expect(page.locator('.wb-tool[data-page=group]')).to_have_accessible_name('Group: Issue')
            expect(page.locator('.wb-tool[data-page=sort]')).to_be_hidden()
            groups.last.click()
            assert page.evaluate('views.store.view.group') == 'none'
        if kind == 'schedule':  # Month: rows for everybody, and what its days hold as names, codes or counts
            page.evaluate("views.store.change(v => {v.layout = 'month'; v.monthShow = 'names';}); views.open('main')")
            days, cells = page.get_by_role('radiogroup', name='Each day shows'), page.get_by_role('radiogroup', name='Cells show')
            expect(cells.get_by_role('radio')).to_have_text(['Names', 'Codes', 'Counts'])
            days.get_by_role('radio', name='Rows').click()
            expect(cells.get_by_role('radio')).to_have_text(['Names', 'Counts'])
            days.get_by_role('radio', name='Icons').click()
            expect(cells).to_have_count(0)
        if role == 'staff':
            page.evaluate("views.open('main')")
            expect(page.get_by_role('radio', name='Coverage')).to_have_count(0)
        assert page.errors == []
    finally:
        context.close()


def test_a_built_in_view_saved_over_is_undone_and_the_tabs_follow_the_person(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("views.store.change(v => {v.head.wish = false; v.colourRules = [{hue: 'violet', when: {match: 'all', conditions: [{field: 'weekday', values: ['5']}]}}];})")
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')):
            page.evaluate("(async () => {views.store.hide('list', true); await views.store.save();})()")
        assert page.evaluate('views.store.meta.builtin') is False
        page.evaluate("import(new URL('table_view.js', document.querySelector('script[src*=\"start.js\"]').src).href).then(m => m.keepPageState('wb-schedule', {}))")
        page.evaluate(MOUNT, ['schedule', True])
        assert page.evaluate('views.store.view.head.wish') is False and page.evaluate('views.store.view.colourRules.length') == 1
        expect(tab(page, 'Week')).to_have_count(1)
        expect(tab(page, 'List')).to_have_count(0)
        assert page.errors == []
    finally:
        context.close()


def test_undo_brings_a_built_in_view_back_to_its_place(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        second = page.evaluate('views.store.tabs[1].id')
        names = page.evaluate('views.store.tabs.map(t => t.name)')
        save = f"(async () => {{views.store.open('{second}'); views.store.change(v => {{v.size.density = 'roomy';}}); await views.store.save();}})()"
        with page.expect_response(lambda r: 'set_tabs' in (r.request.post_data or '')):  # the tabs' own save, after the view's
            page.evaluate(f"views.store.move('{second}', views.store.tabs[2].id)")
            page.evaluate(save)
        page.get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator(f'.wb-tab[data-tab="{second}"]')).to_have_attribute('aria-selected', 'true')
        # The same with another view open: nothing on screen moves, and the tab is back where it was.
        page.evaluate(save)
        page.evaluate('views.store.open(views.store.tabs[0].id)')
        page.get_by_role('button', name='Undo', exact=True).click()
        page.wait_for_function('id => views.store.tabs.some(t => t.id === id)', arg=second)  # Its tab may find no room.
        assert page.evaluate('views.store.meta.id') == page.evaluate('views.store.tabs[0].id')
        assert page.evaluate('views.store.tabs.map(t => t.name)') == names
        assert page.evaluate(f"views.store.tabs.findIndex(t => t.id === '{second}')") == 1
        assert page.errors == []
    finally:
        context.close()


HOLD_TABS = """() => {  // Every save of the tabs waits here until answer() lets it go to the server, or refuses it with a status.
  const send = window.fetch, waiting = [], held = window.heldTabs = {orders: [], atOnce: 0, waiting,
    answer: status => waiting.shift()(status)};
  window.fetch = async (...request) => {
    const body = String(request[1]?.body || '');
    if (!body.includes('"table_view.set_tabs"')) return send(...request);
    held.orders.push(JSON.parse(body).payload.tabs.order);
    const status = await new Promise(go => { waiting.push(go); held.atOnce = Math.max(held.atOnce, waiting.length); });
    return status ? new Response(JSON.stringify({error: {code: 'SYNTHETIC', message: 'Synthetic refusal'}}),
      {status, headers: {'Content-Type': 'application/json'}}) : send(...request);
  };
}"""
ORDER = 'views.store.tabs.map(t => t.id)'


def held_tab_save(page):
    page.wait_for_function('() => window.heldTabs.waiting.length > 0')


def moved_twice(page):
    """The second move while the save of the first is on its way, and past the pause that comes before each save."""
    page.evaluate(HOLD_TABS)
    page.clock.install()
    first = page.evaluate(ORDER)
    page.evaluate('ids => views.store.move(ids[2], ids[0])', first)
    held_tab_save(page)
    page.evaluate('ids => views.store.move(ids[4], ids[0])', first)
    page.clock.run_for(1000)
    return page.evaluate(ORDER)


def orders_after_a_reload(page):
    page.reload()
    reads_settled(page)
    page.evaluate(MOUNT, ['schedule', True])
    return page.evaluate(ORDER)


@pytest.mark.parametrize('refused', [None, 409, 422])
def test_the_last_move_of_a_tab_is_kept_when_the_save_before_it_is_slow_or_refused(browser, live_server, refused):
    context, page = mounted(browser, live_server)
    try:
        wanted = moved_twice(page)
        assert page.evaluate('heldTabs.orders.length') == 1  # The second waits for the first.
        page.evaluate('status => heldTabs.answer(status)', refused)
        held_tab_save(page)
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')):
            page.evaluate('heldTabs.answer()')
        reads_settled(page)
        assert page.evaluate('[heldTabs.orders.length, heldTabs.atOnce]') == [2, 1]
        assert page.evaluate(ORDER) == wanted == orders_after_a_reload(page)
        expect(page.get_by_text('Your tabs are not saved yet')).to_have_count(0)
        assert page.errors == []
    finally:
        context.close()


def test_a_save_of_the_tabs_sends_them_as_they_are_when_its_turn_comes(browser, live_server):
    """Moved a third time while the second save waits for the first: that save already has all three moves."""
    context, page = mounted(browser, live_server)
    try:
        before = moved_twice(page)
        page.evaluate('ids => views.store.move(ids[5], ids[0])', before)
        page.clock.run_for(1000)
        wanted = page.evaluate(ORDER)
        page.evaluate('heldTabs.answer()')
        held_tab_save(page)
        assert page.evaluate('heldTabs.orders.at(-1)') == wanted != before
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')):
            page.evaluate('heldTabs.answer()')
        page.clock.run_for(1000)
        reads_settled(page)
        assert page.evaluate('heldTabs.orders.length') == 2
        assert wanted == orders_after_a_reload(page)
    finally:
        context.close()


def test_a_person_is_told_when_the_last_save_of_the_tabs_fails_and_it_is_sent_on_the_next_visit(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        wanted = moved_twice(page)
        page.evaluate('heldTabs.answer(409)')
        held_tab_save(page)
        page.evaluate('heldTabs.answer(409)')
        expect(page.get_by_text('Your tabs are not saved yet')).to_have_count(1)
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')) as saved:
            assert orders_after_a_reload(page) == wanted
        assert saved.value.ok and page.errors == []
    finally:
        context.close()


def test_tabs_the_server_will_not_accept_go_back_to_how_they_were_saved(browser, live_server):
    """Sending them again on every visit would be refused every time."""
    context, page = mounted(browser, live_server)
    try:
        saved = page.evaluate(ORDER)
        assert moved_twice(page) != saved
        page.evaluate('heldTabs.answer(422)')
        held_tab_save(page)
        page.evaluate('heldTabs.answer(422)')
        expect(page.get_by_text('Your tabs could not be saved, so they are back as they were.')).to_have_count(1)
        assert page.evaluate(ORDER) == saved
        expect(page.locator('.wb-tab').first).to_have_attribute('data-tab', saved[0])
        sent = []
        page.on('request', lambda r: sent.append(r) if '"table_view.set_tabs"' in (r.post_data or '') else None)
        assert orders_after_a_reload(page) == saved
        page.clock.run_for(1000)
        reads_settled(page)
        assert sent == [] and page.errors == []
    finally:
        context.close()


def test_a_page_left_during_a_save_of_the_tabs_still_sends_the_last_move(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        wanted = moved_twice(page)
        page.evaluate('views.store.close()')
        page.evaluate('heldTabs.answer()')
        held_tab_save(page)
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')):
            page.evaluate('heldTabs.answer()')
        assert page.evaluate('heldTabs.orders.at(-1)') == wanted == orders_after_a_reload(page)
    finally:
        context.close()


def test_nothing_of_the_tabs_is_sent_after_signing_out(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        moved_twice(page)
        page.evaluate("import(new URL('api.js', document.querySelector('script[src*=\"start.js\"]').src).href).then(m => m.clearSessionState())")
        page.evaluate('heldTabs.answer()')
        page.clock.run_for(1000)
        reads_settled(page)
        assert page.evaluate('heldTabs.orders.length') == 1
    finally:
        context.close()


def test_tabs_are_saved_on_a_page_resumed_by_the_same_person(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("import(new URL('api.js', document.querySelector('script[src*=\"start.js\"]').src).href).then(m => m.probeSession()).then(p => p.adopt())")
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')) as saved:
            page.evaluate('views.store.move(views.store.tabs[2].id, views.store.tabs[0].id)')
        assert saved.value.ok and page.errors == []
        assert page.evaluate(ORDER) == orders_after_a_reload(page)
    finally:
        context.close()


@contextmanager
def tab_moved_twice_on_the_page(browser, live_server, h, route):
    """On the page itself, which closes its own store when the session ends. The first save waits, the second for it."""
    from .test_browser_rule_catalogue import flag
    flag(h, legacy=False)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    try:
        page.goto(f'{live_server}/#{route}?look=new')
        tabs = page.locator('.wb-tab')
        expect(tabs.nth(2)).to_be_visible()
        reads_settled(page)
        page.evaluate(HOLD_TABS)
        page.clock.install()
        moved = tabs.first.get_attribute('data-tab')
        page.locator(f'.wb-tab[data-tab="{moved}"]').press('Alt+ArrowRight')
        held_tab_save(page)
        page.locator(f'.wb-tab[data-tab="{moved}"]').press('Alt+ArrowRight')
        page.clock.run_for(1000)
        assert page.evaluate('heldTabs.orders.length') == 1
        yield page, lambda: tabs.evaluate_all('all => all.map(t => t.dataset.tab)')
    finally:
        context.close()


@pytest.mark.parametrize('route', ['rules', 'schedule'])
def test_the_next_person_never_sends_the_tabs_of_the_one_before(browser, live_server, h, route):
    from .test_browser_bulk_changes import switch_account
    with tab_moved_twice_on_the_page(browser, live_server, h, route) as (page, _):
        switch_account(page, 'admin')
        page.evaluate('heldTabs.answer()')
        page.clock.run_for(1000)
        reads_settled(page)
        assert page.evaluate('heldTabs.orders.length') == 1  # The same document: nothing was reloaded in between.


@pytest.mark.parametrize('route', ['rules', 'schedule'])
def test_tabs_wait_for_the_same_person_when_the_session_ends_by_itself(browser, live_server, h, route):
    """The save on its way is told that the session has ended: the one after it is not sent before a new sign-in."""
    from .test_browser_session import end_sessions, identify_again
    with tab_moved_twice_on_the_page(browser, live_server, h, route) as (page, order):
        wanted = order()
        end_sessions(h, page)
        page.evaluate('heldTabs.answer()')
        shade = page.locator('dialog.login-resume')
        expect(shade.get_by_role('status')).to_be_visible()
        page.clock.run_for(1000)
        reads_settled(page)
        assert page.evaluate('heldTabs.orders.length') == 1
        identify_again(shade, 'coordinator')[1].click()
        expect(shade).to_have_count(0)
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')) as saved:
            page.reload()
            expect(page.locator('.wb-tab').nth(2)).to_be_visible()
        assert saved.value.ok and saved.value.request.post_data_json['payload']['tabs']['order'] == wanted == order()


@pytest.mark.parametrize('route', ['rules', 'schedule'])
def test_tabs_are_dropped_when_another_person_signs_in_after_the_session_ended(browser, live_server, h, route):
    """The save on its way ends when the browser already has the other sign-in and the page does not know of it yet."""
    from .test_browser_session import end_sessions, identify_again
    with tab_moved_twice_on_the_page(browser, live_server, h, route) as (page, order):
        moved, sent, held = order(), [], []
        page.on('request', lambda r: sent.append(r.url) if '"table_view.set_tabs"' in (r.post_data or '') else None)
        end_sessions(h, page)
        page.evaluate("window.dispatchEvent(new Event('online'))")  # The page reads its state and finds the session ended.
        shade = page.locator('dialog.login-resume')
        expect(shade.get_by_role('status')).to_be_visible()
        page.route('**/auth/login', lambda route: held.append(route))
        identify_again(shade, 'admin')[1].click()
        wait_held(page, held)
        answer = route_fetch(held[0])
        assert answer.ok, answer.text()
        page.evaluate('heldTabs.answer(409)')
        page.clock.run_for(1000)
        reads_settled(page, held)
        assert page.evaluate('heldTabs.orders.length') == 1
        with page.expect_event('load'):
            held[0].fulfill(response=answer)
        page.goto(f'{live_server}/#{route}?look=new')
        expect(page.locator('.wb-tab').nth(2)).to_be_visible()
        page.clock.run_for(1000)
        reads_settled(page)
        assert sent == [] and order() != moved


def test_undo_and_another_view_during_a_save_of_the_tabs_keep_their_order(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        wanted = moved_twice(page)
        page.evaluate("(async () => {views.store.change(v => {v.head.wish = false;}); await views.store.save();})()")
        page.evaluate("views.store.open(views.store.tabs.find(t => t.name === 'Month').id)")
        page.get_by_role('button', name='Undo', exact=True).click()
        # Asked of the tabs themselves: the app reads its own page again after an Undo, and draws it over these.
        page.wait_for_function('id => views.row.querySelector(`.wb-tab[data-tab="${id}"]`)', arg=wanted[2])
        assert page.evaluate(ORDER) == wanted
        page.evaluate('heldTabs.answer()')
        held_tab_save(page)
        with page.expect_response(lambda r: '"table_view.set_tabs"' in (r.request.post_data or '')):
            page.evaluate('heldTabs.answer()')
        reads_settled(page)
        assert page.evaluate('[heldTabs.orders.at(-1), heldTabs.atOnce]') == [wanted, 1]
        assert page.evaluate('views.store.meta.name') == 'Month' and page.errors == []
    finally:
        context.close()


@pytest.mark.parametrize('saved_before', [False, True])
def test_another_tab_opened_during_a_save_changes_nothing_in_it(browser, live_server, saved_before):
    context, page = mounted(browser, live_server)
    try:
        if saved_before:
            page.evaluate("(async () => {views.store.change(v => {v.head.away = false;}); await views.store.save();})()")
        page.evaluate("(async () => {views.store.change(v => {v.head.wish = false;}); const saving = views.store.save(); "
                      "views.store.open(views.store.tabs.find(t => t.name === 'Month').id); await saving;})()")
        assert page.evaluate('[views.store.meta.name, views.store.dirty]') == ['Month', False]
        page.evaluate("views.store.open(views.store.tabs.find(t => t.name === 'Week').id)")
        assert page.evaluate('[views.store.view.layout, views.store.view.head.wish, views.store.dirty, views.store.meta.builtin]') == ['grid', False, False, False]
        assert page.errors == []
    finally:
        context.close()


def test_a_save_that_cannot_ask_first_saves_nothing_and_loses_nothing(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("views.store.change(v => {v.head.wish = false;})")
        page.route('**/api/table-views?*', lambda r: r.abort())
        assert page.evaluate("views.store.save().then(() => 'saved', () => 'refused')") == 'refused'
        # The button says so in a message.
        page.get_by_role('button', name='Save', exact=True).click()
        expect(page.get_by_role('region', name='Messages')).to_contain_text('Not saved.')
        page.unroute('**/api/table-views?*')
        assert page.evaluate('[views.store.dirty, views.store.meta.builtin]') == [True, True]
        page.evaluate('views.store.refresh(true)')
        # Changed again while it is being saved as a new view: the later change stays with the view it was made in.
        page.evaluate("(async () => {const saving = views.store.saveAs('Mine'); views.store.change(v => {v.head.away = false;}); await saving;})()")
        assert page.evaluate('[views.store.meta.name, views.store.view.head.wish, views.store.view.head.away]') == ['Mine', False, True]
        page.evaluate("views.store.open('week')")
        assert page.evaluate('[views.store.view.head.away, views.store.dirty]') == [False, True]
    finally:
        context.close()


def test_a_built_in_view_renamed_in_two_windows_is_one_view(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        other = context.new_page()
        other.goto(page.url)
        reads_settled(other)
        other.evaluate(MOUNT, ['schedule', True])
        made = other.evaluate("(async () => {views.store.change(v => {v.size.density = 'roomy';}); await views.store.save(); return views.store.meta.id;})()")
        # Another tab is opened before the server answers: it keeps its own name.
        page.evaluate("(async () => {const naming = views.store.rename('Our week'); views.store.open(views.store.tabs.find(t => t.name === 'Month').id); await naming;})()")
        assert page.evaluate("views.store.tabs.filter(t => ['Week', 'Our week'].includes(t.name)).map(t => [t.id, t.name])") == [[made, 'Our week']]
        assert page.evaluate('views.store.meta.name') == 'Month'
    finally:
        context.close()


def test_a_built_in_view_saved_in_two_windows_is_one_view(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("views.store.change(v => {v.head.wish = false;})")
        # Another window saves it first, unheard here.
        other = context.new_page()
        other.goto(page.url)
        reads_settled(other)
        other.evaluate(MOUNT, ['schedule', True])
        made = other.evaluate("(async () => {views.store.change(v => {v.size.density = 'roomy';}); await views.store.save(); return views.store.meta.id;})()")
        # It is not replaced unasked: the changes made here stay, unsaved, on the one view there is now.
        page.evaluate('views.store.save()')
        assert page.evaluate('[views.store.meta.id, views.store.view.size.density, views.store.view.head.wish, views.store.dirty]') == [made, 'cosy', False, True]
        page.evaluate('views.store.save()')
        assert page.evaluate("views.store.tabs.filter(t => t.name === 'Week').map(t => t.id)") == [made]
        assert page.evaluate('[views.store.meta.id, views.store.view.head.wish, views.store.dirty]') == [made, False, False]
        # A link to the built-in view opens the one in its place.
        page.evaluate("views.store.open(views.store.tabs.at(-1).id); views.store.open('week')")
        assert page.evaluate('views.store.meta.id') == made
        # Shared, it stands beside the built-in view, which everyone keeps.
        page.evaluate('views.store.share(true)')
        expect(tab(page, 'Week')).to_have_count(2)
        assert page.errors == []
    finally:
        context.close()


def test_what_is_hidden_is_said_and_tabs_move_with_the_keyboard(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.get_by_label('Search the page').fill('night')
        page.get_by_label('Search the page').press('Enter')
        page.get_by_role('button', name='Filter', exact=True).click()
        page.locator('.wb-page').get_by_role('button', name='Open places').click()
        strip = page.locator('.wb-strip')
        expect(strip).to_contain_text('9 of 43 sessions')
        strip.get_by_role('button', name='Remove Search: night').click()
        expect(strip.locator('.wb-chip')).to_have_count(1)
        strip.get_by_role('button', name='Show all').click()
        expect(strip).to_be_hidden()
        assert page.evaluate('views.store.dirty') is False
        # Values with a name of their own are one chip, and go as one.
        page.evaluate("views.store.change(v => {v.filter = {match: 'all', conditions: [{field: 'service_ids', op: 'any', values: ['a', 'b']}]};})")
        expect(page.locator('.wb-tool[data-page=filter]')).to_have_accessible_name('Filter: 2 services together')
        strip.get_by_role('button', name='Remove 2 services together').click()
        expect(strip).to_be_hidden()
        # A locked view can still show all of it, and is not changed by that; a cut to some days or to one's own says so.
        page.evaluate("(async () => {views.store.change(v => {v.weekdays = [0, 1, 2]; v.layers.mine = true; v.status = ['open'];}); await views.store.save(); await views.store.lock(true);})()")
        expect(strip.locator('.wb-chip')).to_have_text(['Open places', 'Only my duties', 'Without Sun, Thu, Fri, Sat'])
        strip.get_by_role('button', name='Show all').click()
        expect(strip).to_be_hidden()
        expect(page.get_by_role('button', name='Save', exact=True)).to_have_count(0)
        page.get_by_role('button', name='Undo changes to this view').click()
        expect(strip.locator('.wb-chip')).to_have_count(3)
        tab(page, 'Week').focus()
        page.keyboard.press('Alt+ArrowRight')
        expect(page.get_by_role('tab').nth(1)).to_have_accessible_name(re.compile('^Week( ?,|$)'))
        expect(tab(page, 'Week')).to_be_focused()
    finally:
        context.close()


def second_window(context, page):
    other = context.new_page()
    other.goto(page.url)
    reads_settled(other)
    other.evaluate(MOUNT, ['schedule', True])
    return other


def test_a_view_changed_shared_or_deleted_elsewhere_says_so_and_can_be_shown(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        made = page.evaluate("(async () => {await views.store.add('Ours', 'star', {layout: 'list'}); return views.store.meta.id;})()")
        other = second_window(context, page)
        other.evaluate("id => {views.store.open(id); views.store.change(v => {v.size.density = 'roomy';}); return views.store.save();}", made)
        # A save over it is refused in one message that says why; what is on screen stays until it is chosen again.
        page.evaluate("views.store.change(v => {v.head.wish = false;})")
        page.get_by_role('button', name='Save', exact=True).click()
        messages = page.get_by_role('region', name='Messages')
        expect(messages).to_contain_text('“Ours” was changed by someone else.')
        expect(messages.get_by_text('This record changed')).to_have_count(0)
        expect(page.get_by_role('button', name='Save as new')).to_be_visible()
        page.get_by_role('button', name='Undo changes to this view').click()
        assert page.evaluate('[views.store.view.size.density, views.store.meta.changed, views.store.dirty]') == ['roomy', False, False]

        # The menu of all views reads them again, brings one shared since, and stays open.
        other.evaluate("(async () => {views.store.change(v => {v.size.density = 'cosy';}); await views.store.save(); await views.store.add('Brought', 'star', {layout: 'board'}); await views.store.share(true);})()")
        # A list read moments ago is not asked for again (table_view.ts viewsNow): this one was asked longer ago.
        page.evaluate('fresh => {const now = Date.now; Date.now = () => now() + fresh;}', WEB_KEPT_READS['fresh_ms'])
        page.get_by_role('button', name='All views').click()
        page.wait_for_function("() => views.store.tabs.some(t => t.name === 'Brought')")
        expect(page.get_by_role('menuitemradio', name='Ours')).to_be_visible()
        expect(page.get_by_role('menuitemradio', name='Brought')).to_be_visible()
        page.keyboard.press('Escape')

        # Deleted elsewhere: the reason, and what is on screen is kept.
        page.evaluate("id => {views.store.open('month'); views.store.open(id); views.store.change(v => {v.head.wish = false;});}", made)
        other.evaluate("id => {views.store.open(id); return views.store.remove();}", made)
        page.get_by_role('button', name='Save', exact=True).click()
        expect(tab(page, 'Ours')).to_have_accessible_name(re.compile('deleted by someone else'))
        expect(messages).to_contain_text('“Ours” was deleted by someone else. Save it as a new view')
        assert page.evaluate('views.store.view.head.wish') is False
        assert page.errors == []
    finally:
        context.close()


def test_an_undo_of_ones_own_save_is_not_somebody_elses_change(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("(async () => {await views.store.add('Ours', 'star', {layout: 'list'}); views.store.change(v => {v.size.density = 'roomy';}); await views.store.save();})()")
        page.get_by_role('button', name='Undo', exact=True).click()
        page.wait_for_function("() => views.store.view.size.density !== 'roomy'")
        assert page.evaluate('!!views.store.meta.changed') is False
        page.evaluate("views.store.change(v => {v.head.wish = false;})")
        page.evaluate('views.store.save()')
        assert page.evaluate('[views.store.dirty, views.store.view.head.wish]') == [False, False]
        assert page.errors == []
    finally:
        context.close()


def test_a_link_keeps_the_draft_and_the_keyboard_is_never_lost(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        assert page.evaluate("""() => {const was = location.href; history.replaceState(null, '', '#schedule?edit=synthetic-draft&view=old');
          const link = views.store.link(); history.replaceState(null, '', was); return link.split('#')[1];}""") == 'schedule/v.week?edit=synthetic-draft'
        # Filter and Sort opened from the toolbar close with one Escape; from the settings they go back to them first.
        page.get_by_role('button', name=re.compile('^Sort')).click()
        page.get_by_role('dialog', name='Sort').get_by_role('button', name='Location').press('Escape')
        expect(page.locator('.wb-panel')).to_be_hidden()
        page.evaluate("views.open('main')")
        page.locator('.wb-panel').get_by_role('button', name=re.compile('^Sort')).click()
        page.locator('.wb-panel').get_by_role('button', name='Location').press('Escape')
        expect(page.locator('.wb-page[data-settings=main]')).to_be_visible()
        page.evaluate("views.open('')")

        page.evaluate("views.store.change(v => {v.search = 'night'; v.status = ['open'];})")
        strip = page.locator('.wb-strip')
        strip.get_by_role('button', name='Remove Search: night').press('Enter')
        expect(strip.locator('.wb-chip')).to_be_focused()
        strip.get_by_role('button', name='Show all').press('Enter')
        expect(page.locator('.wb-tool[data-page=filter]')).to_be_focused()
        page.evaluate("views.store.change(v => {v.head.wish = false;})")
        page.get_by_role('button', name='Undo changes to this view').press('Enter')
        assert page.evaluate("document.activeElement.matches('.wb-tools button')")
        assert page.errors == []
    finally:
        context.close()


def test_the_open_tab_fits_a_narrow_window_and_forced_colours_show_the_choice(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("views.store.change(v => {v.head.wish = false;})")
        for width in (1000, 810, 768, 744, 721):
            page.set_viewport_size({'width': width, 'height': 900})
            page.wait_for_function("""() => {const t = document.querySelector('.wb-tab[aria-selected=true]').getBoundingClientRect(), l = document.querySelector('.wb-tab-list').getBoundingClientRect();
              return t.width >= 90 && t.right <= l.right + 1 && t.left >= l.left - 1;}""", timeout=5000)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
        page.set_viewport_size({'width': 1440, 'height': 900})
        page.emulate_media(forced_colors='active')
        page.evaluate("views.open('main')")
        shown = page.locator('.wb-panel')
        for picked in (shown.locator('.wb-tiles>button[aria-checked=true]').first, shown.locator('.wb-chip[aria-pressed=true]').first, shown.locator('.segmented [aria-checked=true]').first):
            look = 'n => {const s = getComputedStyle(n); return [s.outlineStyle, s.outlineWidth, s.backgroundColor, s.borderColor].join();}'
            others = picked.evaluate("n => {const o = [...n.parentElement.children].find(x => x !== n && x.matches('button') && x.getAttribute('aria-checked') !== 'true' && x.getAttribute('aria-pressed') !== 'true'); return o ? (%s)(o) : '';}" % look)
            assert picked.evaluate(look) != others
    finally:
        context.close()


def test_a_list_view_of_todays_page_keeps_its_other_layouts_order(browser, live_server):
    """Today's List never uses the sort saved with it; the view's other layouts do, so a save here leaves it."""
    context, page = mounted(browser, live_server)
    try:
        saved = page.evaluate("""async () => {
          const load = f => import(new URL(f, document.querySelector('script[src*="start.js"]').src).href), {command} = await load('api.js');
          const {view} = await command('table_view.create', {table_key: 'planner', name: 'Old list', definition: {planner: {mode: 'list', group_by: 'type', sort_by: 'type', group_sort: [['type', 'desc']]}}});
          await views.store.refresh(true); views.store.open(view.id); views.store.change(v => {v.size.density = 'compact';}); await views.store.save();
          const {views: list} = await (await fetch('/api/table-views?table=planner')).json(), p = list.find(v => v.id === view.id).definition.planner;
          return [views.store.dirty, p.density, p.group_by, p.sort_by, p.group_sort];}""")
        assert saved == [False, 'compact', 'type', 'type', [['type', 'desc']]]
        assert page.errors == []
    finally:
        context.close()


def test_a_name_typed_for_a_new_view_is_asked_about_before_it_goes(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        new = page.get_by_role('dialog', name='New view')
        page.get_by_role('button', name='New view').click()
        page.keyboard.press('Escape')
        expect(new).to_have_count(0)  # nothing typed
        page.get_by_role('button', name='New view').click()
        new.get_by_label('View name').fill('My board')
        page.keyboard.press('Escape')
        expect(new.locator('.unsaved-bar')).to_be_visible()
        new.get_by_role('button', name='Keep editing').click()
        expect(new.get_by_label('View name')).to_have_value('My board')
        new.get_by_role('button', name='Board', exact=True).click()  # its own way out asks nothing
        expect(tab(page, 'My board')).to_have_attribute('aria-selected', 'true')
        assert page.errors == []
    finally:
        context.close()


@pytest.mark.parametrize('leaves', ['escape', 'beside'])
@pytest.mark.parametrize('where', ['menu', 'settings'])
def test_a_view_name_is_saved_however_its_window_is_left(browser, live_server, where, leaves):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("views.store.add('My board', 'layout-grid', {layout: 'grid'})")
        expect(tab(page, 'My board')).to_have_attribute('aria-selected', 'true')
        if where == 'menu':
            tab(page, 'My board').click()
            window = page.get_by_role('dialog', name='View', exact=True)
        else:
            page.get_by_role('button', name='View settings', exact=True).click()
            window = page.get_by_role('dialog', name='View settings')
        window.get_by_label('View name').fill('Our board')
        if leaves == 'escape':
            page.keyboard.press('Escape')
            expect(window).to_be_hidden()
        else:
            page.locator('.wb-tools .wb-search input').click()
        expect(tab(page, 'Our board')).to_have_count(1)
        expect(tab(page, 'My board')).to_have_count(0)
        assert page.errors == []
    finally:
        context.close()


def test_the_hours_of_a_day_are_kept_when_escape_leaves_their_page(browser, live_server):
    context, page = mounted(browser, live_server)
    try:
        page.evaluate("views.open('days')")
        days = page.get_by_role('dialog', name='Days', exact=True)
        days.get_by_label('From', exact=True).fill('0830')
        page.keyboard.press('Escape')
        expect(days).to_have_count(0)
        assert page.evaluate('views.store.view.window') == {'start': '08:30', 'end': '24:00'}
        assert page.errors == []
    finally:
        context.close()

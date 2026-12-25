"""The view tabs, tools and settings shared by the new Schedule and Rules, mounted on their own page part (no screen
uses them by default yet). Synthetic data only."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, reads_settled, sign_in  # noqa: F401

pytestmark = pytest.mark.browser

MOUNT = """async ([kind, planner]) => {
  const base = document.querySelector('script[src*="app.js"]').src, load = f => import(new URL(f, base).href);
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
  main.replaceChildren(row, strip, area); window.views = {store, open: page => settings.openSettings(store, page)};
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
        page.get_by_role('dialog', name='New view').get_by_role('button', name='Board').click()
        expect(tab(page, 'Board')).to_have_attribute('aria-selected', 'true')
        menu = page.get_by_role('dialog', name='View', exact=True)
        name = menu.get_by_label('View name')
        expect(name).to_be_focused()
        name.fill('My board')
        name.press('Enter')
        expect(tab(page, 'My board')).to_be_visible()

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
        assert page.evaluate("views.store.change(v => {v.group = 'none';})") is False
        assert page.evaluate("views.store.change(v => {v.search = 'x';})") is True  # looking is not a change
        page.evaluate('views.store.discard()')

        # A second visit reads it from the server: name, layout, grouping, sort and who sees it.
        page.evaluate(MOUNT, ['schedule', True])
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
        if role == 'staff':
            page.evaluate("views.open('main')")
            expect(page.get_by_role('radio', name='Coverage')).to_have_count(0)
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

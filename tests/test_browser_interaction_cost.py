"""What one press or key costs beside a large page, in elements styled and nodes built, never in time."""
import json
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_schedule import october, show, settled

pytestmark = pytest.mark.browser

# As many plain elements as a large rota has, without its server work.
MANY = """n => {const box = document.createElement('div');
  for (let i = 0; i < n; i++) box.append(document.createElement('span'));
  document.querySelector('#main').append(box);}"""
# `change` runs alone, styled before and after, between two stamps in the trace.
STYLED = """([name, change]) => {document.body.offsetWidth; console.timeStamp(name + ':before');
  (0, eval)(change); getComputedStyle(document.querySelector('#main')).color; document.body.offsetWidth; console.timeStamp(name + ':after');}"""


def styled(browser, page, tmp_path, changes):
    trace = tmp_path / 'styles.json'
    browser.start_tracing(page=page, path=str(trace), categories=['devtools.timeline'])
    for name, change in changes.items():
        page.evaluate(STYLED, [name, change])
    browser.stop_tracing()
    events = json.loads(trace.read_text(encoding='utf-8'))['traceEvents']
    at = {e['args']['data']['message']: e['ts'] for e in events if e['name'] == 'TimeStamp'}
    return {name: sum(e['args'].get('elementCount', 0) for e in events if e['name'] == 'UpdateLayoutTree'
                      and at[name + ':before'] <= e['ts'] <= at[name + ':after']) for name in changes}


def test_a_panels_width_a_message_and_the_weeks_columns_never_restyle_what_is_beside_them(browser, live_server, h, tmp_path):
    """The width of a docked panel, the room a message takes and the Week's column widths were inherited by every element:
    each pixel of a drag, each message shown or gone and each panel opened styled the whole page again."""
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}")
        page.get_by_role('button', name='Add session', exact=True).click()
        expect(page.locator('.shell>.dock-panel')).to_be_visible()
        many = 1000
        page.evaluate(MANY, many)
        panel = "for (const n of [document.querySelector('.shell'), document.querySelector('.dock-panel')]) n.style.setProperty('--panel-w', '%s');"
        counts = styled(browser, page, tmp_path, {
            'panel': panel % '470px', 'room': "document.documentElement.style.setProperty('scroll-padding-bottom', '72px')",
            'columns': "document.querySelector('.wk-grid').style.setProperty('--wk-col', '99px')"})
        assert all(0 < n < many / 4 for n in counts.values()), counts
        # The panel and the grid do take those widths.
        assert round(page.locator('.dock-panel').bounding_box()['width']) == 470
        assert page.locator('.wk-grid').evaluate("n => getComputedStyle(n).getPropertyValue('--wk-col')") == '99px'
    finally:
        context.close()


def test_a_message_gives_its_room_only_to_what_reads_it(browser, live_server, h):
    """On the Schedule a message widens the window's scroll padding (a plain property) and the footer its height; the Rules
    page, whose list ends above the message, gets it too. All of it goes with the message."""
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    rooms = """() => {const own = (s, k) => document.querySelector(s).style.getPropertyValue(k);
      return {window: own('html', 'scroll-padding-bottom'), root: own('html', '--toast-clearance'), page: own('#main', '--toast-clearance'),
        footer: own('.app-footer', '--toast-clearance'), pad: getComputedStyle(document.documentElement).scrollPaddingBottom};}"""
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}")
        before = page.evaluate(rooms)
        assert before | {'pad': ''} == {'window': '', 'root': '', 'page': '', 'footer': '', 'pad': ''}, before
        page.evaluate("async () => (await window.importBundle('dom.js')).notify('Synthetic message', 'info', {label: 'Open', run() {}}, undefined, undefined, {stay: true})")
        page.wait_for_function("() => document.documentElement.style.getPropertyValue('scroll-padding-bottom')")
        shown = page.evaluate(rooms)
        assert shown['root'] == shown['page'] == '' and shown['footer'] in shown['window'], shown
        assert shown['pad'] != before['pad'], (before, shown)
        page.evaluate("location.hash = 'rules'")
        page.wait_for_function("() => document.querySelector('#main.page-contained')?.style.getPropertyValue('--toast-clearance')")
        page.locator('#toast-tray .toast').get_by_role('button', name='Dismiss').click()
        page.wait_for_function("() => !document.documentElement.style.getPropertyValue('scroll-padding-bottom')")
        gone = page.evaluate(rooms)
        assert gone['page'] == gone['footer'] == '', gone
    finally:
        context.close()


def test_clearing_the_selection_unticks_the_grid_in_place(browser, live_server, h):
    """Clear in the selection bar drew the whole Schedule again to take out a few ticks."""
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}")
        settled(page)
        for clear in (lambda: page.get_by_role('button', name='Clear selection', exact=True).click(), lambda: page.keyboard.press('Escape')):
            for i in (0, 1):
                page.locator('.wk-grid .wk-check-hit').nth(i).click()
                expect(page.locator('.selection-bar .sel-badge')).to_have_text(str(i + 1))
            page.evaluate("() => {window.keptGrid = document.querySelector('.wk-grid');}")
            clear()
            expect(page.locator('input.wk-check:checked')).to_have_count(0)
            expect(page.locator('.selection-bar')).to_be_hidden()
            page.clock.run_for(300)
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => setTimeout(r, 0)))")
            assert page.evaluate("() => window.keptGrid === document.querySelector('.wk-grid')")
            assert page.evaluate("() => document.activeElement !== document.body")
    finally:
        context.close()


DRAWS = """list => {window.drawn = 0; new MutationObserver(records => {for (const r of records) window.drawn += r.addedNodes.length;})
  .observe(list, {childList: true});}"""


def test_a_key_draws_a_list_once(browser, live_server):
    """The command menu drew its list twice for each key and again for an answer that said the same; the picker put its
    160 rows into the open list one at a time."""
    context, page = sign_in(browser, live_server, 'staff', route='home')
    try:
        page.evaluate("""async () => {const {openPalette} = await window.importBundle('palette.js'); window.asked = [];
          const items = Array.from({length: 30}, (_, i) => ({label: 'Synthetic ' + i, group: 'Pages', icon: 'search', run: () => {window.ran = 'old';}}));
          openPalette(items, q => {window.asked.push(q); return Promise.resolve(items.map(x => ({...x, run: () => {window.ran = 'new';}})));});}""")
        menu = page.get_by_role('dialog', name='Command menu')
        page.wait_for_function("() => window.asked.length === 1 && !document.querySelector('.palette-list[aria-busy]')")
        menu.locator('.palette-list').evaluate(DRAWS)
        page.keyboard.type('s')
        page.wait_for_function("() => window.asked.length === 2 && !document.querySelector('.palette-list[aria-busy]')")
        expect(menu.get_by_role('option')).to_have_count(8)
        assert page.evaluate('window.drawn') == 9  # the heading and its rows, once
        page.keyboard.press('Enter')
        assert page.evaluate('window.ran') == 'new'  # rows kept through the answer run what the answer brought

        page.evaluate("""async () => {const {openPicker} = await window.importBundle('picker.js'), at = document.querySelector('#main button');
          openPicker(at, at.parentElement, {label: 'People', multiple: true, selected: new Set(), onPick() {},
            choices: Array.from({length: 160}, (_, i) => ({value: 'p' + i, label: 'Synthetic ' + i, group: 'Rank ' + i % 4, groupOrder: i % 4}))});}""")
        listbox = page.get_by_role('listbox', name='People')
        expect(listbox.locator('.picker-row')).to_have_count(160)
        listbox.evaluate("""list => {window.batches = new Set(); new MutationObserver(records => window.batches.add(
          records.filter(r => r.addedNodes.length).length)).observe(list, {childList: true});}""")
        page.keyboard.type('9')
        expect(listbox.locator('.picker-row')).to_have_count(25)
        assert page.evaluate('[...window.batches]') == [1]
    finally:
        context.close()

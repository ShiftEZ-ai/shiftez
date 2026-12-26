"""A shared table changes only what changed: a view change keeps the rows it still shows, a small change does not style
every cell again, and a key press in the Sheet writes only to the cells it moves between."""
import json

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, reads_settled, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def table(page, layout='table'):
    navigate(page, 'people')
    page.evaluate("""async layout => {
        const {dataTable}=await window.importBundle('table_view.js');
        const rows=Array.from({length:60},(_,i)=>({id:'row-'+i,name:'Row'+String(i).padStart(3,'0'),band:['Alpha','Beta'][i%2]}));
        const t=dataTable({id:'kept-rows',noun:['kept row','kept rows'],rows,rowId:r=>r.id,rowLabel:r=>r.name,
            searchLabel:'Search kept rows',pageSize:60,bulk:()=>[{label:'Do it',icon:'check',run:()=>{}}],columns:[
                {key:'name',label:'Name',text:r=>r.name,cell:r=>r.name},
                {key:'band',label:'Band',text:r=>r.band,facet:r=>r.band,cell:r=>r.band},
                ...Array.from({length:8},(_,i)=>({key:'x'+i,label:'Value '+i,cell:()=>'Value '+i}))]});
        document.querySelector('#main').replaceChildren(t.root);window.kept=t;
        window.markRows=()=>{for(const tr of t.root.querySelectorAll('tbody tr[data-row]'))tr.marked=true;};
        window.unmarked=()=>[...t.root.querySelectorAll('tbody tr[data-row]')].filter(tr=>!tr.marked).length;
    }""", layout)
    root = page.locator('[data-table="kept-rows"]')
    expect(root.locator('tbody tr[data-row]')).to_have_count(60)
    return root


def restyled(browser, page, act):
    """The most elements one style recalculation touched while `act` ran."""
    reads_settled(page)
    browser.start_tracing(page=page, categories=['-*', 'devtools.timeline'])
    act()
    reads_settled(page)
    events = json.loads(browser.stop_tracing())['traceEvents']
    return max([e['args'].get('elementCount', 0) for e in events if e['name'] == 'UpdateLayoutTree'] or [0])


def test_a_view_change_keeps_the_rows_and_a_refresh_draws_them_again(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        root = table(page)
        rows = root.locator('tbody tr[data-row]')
        page.evaluate('markRows()')
        rows.nth(12).get_by_role('checkbox').check()
        search = root.get_by_role('searchbox', name='Search kept rows')
        search.fill('Row01')
        expect(rows).to_have_count(10)
        assert page.evaluate('unmarked()') == 0
        box = root.get_by_role('checkbox', name='Select Row012')
        expect(box).to_be_checked()
        # The kept rows still answer the selection, and the boxes of rows searched away do not count.
        root.get_by_role('checkbox', name='Select all kept rows shown').check()
        expect(rows.locator('input[type=checkbox]:checked')).to_have_count(10)
        root.get_by_role('checkbox', name='Select Row015').uncheck()
        expect(root.get_by_role('checkbox', name='Select all kept rows shown')).to_have_js_property('indeterminate', True)

        page.locator('th[data-col="name"]').get_by_role('button', name='Name', exact=True).click()
        page.get_by_role('menuitemradio', name='Sort Z → A').click()
        expect(rows.first).to_contain_text('Row019')
        expect(root.locator('th[data-col="name"]')).to_have_attribute('aria-sort', 'descending')
        assert page.evaluate('unmarked()') == 0
        assert rows.evaluate_all("l=>l.map(r=>r.dataset.row)") == [f'row-{i}' for i in range(19, 9, -1)]
        # One Tab stop follows the rows' new order.
        assert root.evaluate("r=>new Set([...r.querySelectorAll('tbody [data-rove]')].filter(n=>n.tabIndex===0).map(n=>n.closest('tr').dataset.row)).size") == 1

        search.fill('')
        expect(rows).to_have_count(60)
        assert page.evaluate('unmarked()') == 50
        assert rows.evaluate_all("l=>l.map(r=>r.dataset.row)") == [f'row-{i}' for i in range(59, -1, -1)]
        # What the page asks to draw again is drawn again: its cells may read something that changed.
        page.evaluate('markRows();kept.refresh()')
        assert page.evaluate('unmarked()') == 60
    finally:
        context.close()


def test_a_menu_or_a_tick_does_not_style_the_whole_table(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        root = table(page)
        cells = root.locator('td').count()
        assert cells >= 600
        name = root.locator('th[data-col="name"]').get_by_role('button', name='Name', exact=True)
        assert restyled(browser, page, name.click) < cells / 2
        page.keyboard.press('Escape')
        tick = root.get_by_role('checkbox', name='Select Row003')
        assert restyled(browser, page, tick.check) < cells / 2
    finally:
        context.close()


def test_an_arrow_key_in_the_sheet_writes_only_to_the_cells_it_moves_between(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'system/bulk')
        grid = page.locator('.sheet-grid')
        expect(grid).to_be_visible()
        grid.locator('td.cell').nth(1).click()
        page.evaluate("""() => {window.writes=new Set();
            new MutationObserver(l=>{for(const m of l)writes.add(m.target)}).observe(document.querySelector('.sheet-grid'),{attributes:true,childList:true,subtree:true});}""")
        page.keyboard.press('ArrowDown')
        page.keyboard.press('Shift+ArrowRight')
        expect(grid.locator('td[aria-selected=true]')).to_have_count(2)
        expect(grid.locator('td.sel')).to_be_focused()
        expect(grid.locator('td[tabindex="0"]')).to_have_count(1)
        assert page.evaluate('writes.size') <= 3
    finally:
        context.close()

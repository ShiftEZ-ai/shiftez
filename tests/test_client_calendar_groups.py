"""Calendar group toggles in the shared collection, with the real bulk selection and saved view."""
from tests.test_client_empty_state_actions import run


def test_calendar_rebuilds_only_the_opened_group_and_keeps_selection(client_modules):
    got = run(client_modules, r"""
import assert from 'node:assert/strict';
const frames = [], watched = new Set();
globalThis.requestAnimationFrame = fn=>frames.push(fn);
globalThis.ResizeObserver = class { observe(n){watched.add(n);} unobserve(n){watched.delete(n);} };
const {dataTable, setTableAccount} = await mod('table_view.js');
const {el} = await mod('dom.js');
const {observeSize} = await mod('loading.js');
const store = new Map();
globalThis.localStorage = {getItem:k=>store.get(k), setItem:(k,v)=>store.set(k,v)};
setTableAccount('test','dept');
const saved = () => JSON.parse(store.get('rota.table.test.dept.week')).collapsed;
const calls = [];
const list = dataTable({
  id:'week', toolbar:false, noun:['row','rows'], rowId:r=>r.id, bulk:()=>[],
  rows:[{id:'a', groups:['East','West']}, {id:'b', groups:['West']}],
  columns:[{key:'site',label:'Site',facet:r=>r.groups,cell:r=>r.id}],
  defaults:{layout:'calendar', group:'site'},
  groupAction:key=>el('span',{class:'facts'},key),
  calendar:rows=>{
    const ids = rows.map(r=>r.id).join(',');
    calls.push(ids);
    const grid = el('div',{class:'week'},ids);
    observeSize(grid,()=>{});
    return grid;
  },
});
document.body.append(list.root);
const grids = () => list.root.querySelectorAll('.week');
const [east, west] = grids(), [first, second] = list.root.querySelectorAll('.dt-card-group');
const toggle = first.querySelector('.dt-group-toggle'), facts = first.querySelector('.facts');
const check = first.querySelector('.bulk-check'), other = second.querySelector('.bulk-check');
check.checked=true;
check.dispatchEvent(new Event('change'));
toggle.click();
assert.deepEqual(calls, ['a','a,b']);
assert(!east.isConnected && west.isConnected && facts.isConnected);
assert(document.activeElement===toggle);
assert.equal(toggle.getAttribute('aria-expanded'),'false');
assert.equal(toggle.querySelector('.gt-count').textContent,'1 hidden');
assert(check.checked && other.indeterminate);
const closed = [saved(), list.ids(), list.selected()];
// A grid can leave before its first size report.
frames.splice(0).forEach(fn=>fn());
assert(!watched.has(east) && watched.has(west));
toggle.click();
assert.equal(toggle.getAttribute('aria-expanded'),'true');
assert(grids()[0]!==east && grids()[1]===west);
const opened = [saved(), list.selected(), grids().map(n=>n.textContent)];
other.checked=false;
other.dispatchEvent(new Event('change'));
console.log(JSON.stringify({calls, closed, opened, cleared:[list.selected(),check.checked]}));
""")
    assert got == {
        'calls': ['a', 'a,b', 'a'],
        'closed': [['East'], ['a', 'b'], ['a']],
        'opened': [[], ['a'], ['a', 'a,b']],
        'cleared': [[], False],
    }


def test_calendar_toggles_follow_current_search_rows_and_account(client_modules):
    got = run(client_modules, r"""
const {dataTable, setTableAccount, openTableState} = await mod('table_view.js');
const {el} = await mod('dom.js');
globalThis.fetch=async()=>json({views:[],defaults:{}});
setTableAccount('one','dept');
const rows = [{id:'a',site:'East'},{id:'b',site:'West'}];
const list = dataTable({
  id:'week', noun:['row','rows'], rows, rowId:r=>r.id,
  columns:[{key:'site',label:'Site',facet:r=>r.site,text:r=>r.site,cell:r=>r.site}],
  defaults:{layout:'calendar',group:'site'},
  calendar:items=>el('div',{class:'week'},items.map(r=>r.id).join(',')),
});
document.body.append(list.root);
const toggle = () => list.root.querySelector('.dt-group-toggle');
const grids = () => list.root.querySelectorAll('.week').map(n=>n.textContent);
const stale = toggle();
list.parts.search.onInput('West');  // Typed, before the toolbar applies its pending search.
stale.click();
const searched = [list.ids(), grids(), !stale.isConnected,
  document.activeElement===list.root.querySelector('input[type="search"]')];
openTableState('week',{filters:{site:['East']}});
toggle().click();
const filtered = [list.ids(), grids()];
rows[0]={id:'replacement',site:'East'};
toggle().click();
const replaced = [list.ids(), grids()];
rows[0]={id:'new',site:'East'};
list.refresh();
stale.click();  // An obsolete heading must not collapse the newly drawn group.
const refreshed = [list.ids(), grids()];
setTableAccount('two','dept');
toggle().click();
console.log(JSON.stringify({searched, filtered, replaced, refreshed, switched:[list.ids(),grids()]}));
""")
    assert got == {
        'searched': [['b'], ['b'], True, True],
        'filtered': [[], []],
        'replaced': [['replacement'], ['replacement']],
        'refreshed': [['new'], ['new']],
        'switched': [['new'], ['new']],
    }


def test_calendar_releases_nested_width_observers_even_before_the_first_frame(client_modules):
    got = run(client_modules, r"""
import assert from 'node:assert/strict';
const frames = [], watched = new Set();
let report;
globalThis.requestAnimationFrame = fn=>frames.push(fn);
globalThis.ResizeObserver = class {
  constructor(cb){report=cb;}
  observe(n){watched.add(n);}
  unobserve(n){watched.delete(n);}
};
const {dataTable} = await mod('table_view.js');
const {el} = await mod('dom.js');
const {trackWidths} = await mod('table_menu.js');
const flush = () => {while(frames.length)frames.shift()(0);};
const list = dataTable({
  id:'weeks', toolbar:false, noun:['row','rows'], rows:['East','West'], rowId:r=>r,
  columns:[{key:'site',label:'Site',facet:r=>r,cell:r=>r}],
  defaults:{layout:'calendar',group:'site'},
  calendar:()=>{
    const row = el('tr',{},el('th',{},el('span',{class:'dt-resize'})));
    trackWidths(row);
    return el('div',{},el('table',{},el('thead',{},row)));
  },
});
document.body.append(list.root);
const heads = () => list.root.querySelectorAll('th');
const observed = () => [...watched].filter(n=>n.tagName==='TH');
const deliver = (th,width) => report([{target:th,contentRect:{width,height:24}}]);
const value = th => th.querySelector('.dt-resize').getAttribute('aria-valuenow');
const [original] = heads();
list.setFilter('site',['West']);  // Replaces the first grids before any size report.
deliver(original,90);
flush();
assert.equal(value(original),null);
assert.equal(observed().length,1);
assert(watched.has(heads()[0]));
list.setFilter('site',[]);
flush();
const [east,west] = heads(), toggle = list.root.querySelector('.dt-group-toggle');
deliver(east,100);
flush();
deliver(east,130);  // Already queued when the grid leaves.
toggle.click();
assert(!watched.has(east) && watched.has(west));
for(let i=0;i<4;i++){toggle.click();toggle.click();}
toggle.click();
deliver(east,140);
deliver(west,150);
flush();
assert(document.activeElement===toggle && heads()[1]===west);
assert.equal(observed().length,2);
assert(heads().every(n=>watched.has(n)));
list.setFilter('site',['East']);
list.setFilter('site',['West']);
flush();
assert(watched.has(heads()[0]));
console.log(JSON.stringify({old:value(east),sibling:value(west),remaining:observed().length}));
""")
    assert got == {'old': '100', 'sibling': '150', 'remaining': 1}

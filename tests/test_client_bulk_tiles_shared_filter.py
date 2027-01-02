"""Compiled-client regression tests for Bulk Preview and Results summary tiles:
1. Summary tiles drive the shared dataTable Status filter (no private s.filter pre-filtering).
2. Active tile filters appear as removable chips in .dt-filtered and stay bidirectionally synced
   with tile aria-pressed states across chip removal, Show all, Clear all filters, and tile switching.
3. Fixing the last problem while filtered to Problem clears the Status filter so the Fixed row is visible,
   and clicking Ready after a fix includes both Ready and Fixed rows.
4. Zero stale Status filter carryover between separate bulk runs (both in memory and localStorage).
"""
import re
from pathlib import Path

import pytest

from tests.test_client_bulk_permissions import _run_node
from tests.test_client_read_recovery import run
from tests.test_client_withdraw_confirmation import DOM_EXTRAS

ROOT = Path(__file__).resolve().parents[1]
BULK_CHANGE_TS = (ROOT / 'apps/web/src/bulk_change.ts').read_text(encoding='utf-8')
APP_CSS = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')


def test_bulk_change_eliminates_private_tile_filter_and_wraps_filtered_strip():
    assert not re.search(r'\bs\.filter\b', BULK_CHANGE_TS)
    assert 'filter?:string' not in BULK_CHANGE_TS
    assert '.dt-filtered,.dt-unresolved{display:flex;flex-wrap:wrap;' in APP_CSS
    assert '.dt-filtered>.icon,.dt-unresolved>.icon{width:14px;height:14px;color:var(--muted)}' in APP_CSS


def test_preview_group_selects_shared_fixes_across_pages_without_rescanning_ids(client_modules):
    run(client_modules, r"""
const {setBulkContext}=await mod('bulk.js'),{runBulk}=await mod('bulk_change.js');
setBulkContext({conditionFields:()=>[],choices:()=>undefined,permits:()=>true,labelOf:(_,id)=>id});
const skip={id:'skip',label:'Skip'},keep={id:'keep',label:'Keep the existing dates'};
// The last row, beyond both the visible group and the first page, rules out Keep.
const count=128,items=Array.from({length:count},(_,index)=>({index,result:'problem',issues:[{
  code:'CONFLICT',message:'Conflict',group_key:'conflict',fixable_here:true,resolutions:index===count-1?[skip]:[keep,skip]}]}));
const sent=[];
globalThis.fetch=async(path,opts)=>{
  if(!path.startsWith('/api/commands/preview'))return json({settings:{bulk_direct_max:0},items:[]});
  sent.push(JSON.parse(opts.body).payload);
  return json({source_fingerprint:'fp',counts:{problem:count},items});
};
await runBulk({collection:'people',noun:['person','people'],review:true,
  body:{item_kind:'catalogue.update',selection:{collection:'people'},reason:'Update records'}});
const panel=document.querySelector('.bulk-stage');
const group=panel.querySelectorAll('input').find(b=>b.getAttribute('aria-label')==='Select all Conflict');
// Count searches of the whole selection during the synchronous click, independent of machine speed.
const includes=Array.prototype.includes;let scans=0;
Array.prototype.includes=function(...args){if(this.length===count&&this[0]==='0')scans++;return includes.apply(this,args);};
try{group.checked=true;group.dispatchEvent(new Event('change',{bubbles:true}));}finally{Array.prototype.includes=includes;}
assert.equal(panel.querySelector('.sel-badge').textContent,String(count));
const actions=panel.querySelectorAll('.sel-act');
assert.deepEqual(actions.map(b=>b.getAttribute('aria-label')),['Skip']);
assert.ok(scans<=1,'whole selection searches: '+scans);
actions[0].click();await until(()=>sent.length===2);
assert.deepEqual(sent[1].only,items.map(r=>r.index));
assert.deepEqual(sent[1].resolutions,Object.fromEntries(items.map(r=>[r.index,'skip'])));
""")


def test_bulk_preview_and_results_tiles_drive_shared_status_filter_and_chips(client_modules):
    out = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'changeMod': 'bulk_change.js', 'tableMod': 'table_view.js'},
        r"""
ResizeObserver.prototype.unobserve = () => {};
globalThis.Element = N;
Object.defineProperty(N.prototype, 'options', {
  get() { return this.querySelectorAll('option'); },
  configurable: true,
});
globalThis.requestAnimationFrame = cb => setTimeout(() => cb(0), 0);
globalThis.cancelAnimationFrame = id => clearTimeout(id);
// Extend fake DOM matches() to handle heading tags (h1-h6) and multi-part descendant selectors.
const matchSingle = (node, seg) => {
  if (!seg || node.tagName === '#TEXT' || /:hover|:modal/.test(seg)) return false;
  const tag = (seg.match(/^[a-z][a-z0-9]*/i) || [])[0];
  if (tag && node.tagName !== tag.toUpperCase()) return false;
  const bare = seg.replace(/:not\([^)]*\)/g, '').replace(/\[[^\]]*\]/g, '');
  if (![...bare.matchAll(/\.([\w-]+)/g)].every(x => node.classList.contains(x[1]))) return false;
  if (![...bare.matchAll(/#([\w-]+)/g)].every(x => node.id === x[1])) return false;
  if (/:disabled\b/.test(bare) && !node.disabled) return false;
  for (const [, attr, prefix, val] of seg.replace(/:not\([^)]*\)/g, '').matchAll(/\[([\w-]+)(?:(\^)?=["']?([^\]"']*)["']?)?\]/g)) {
    if (val === undefined) {
      if (!(attr === 'hidden' ? node.hidden : node.hasAttribute(attr))) return false;
    } else {
      const got = node.getAttribute(attr);
      if (got === null) return false;
      if (prefix === '^' ? !got.startsWith(val) : got !== val) return false;
    }
  }
  for (const [, inner] of seg.matchAll(/:not\(([^)]*)\)/g)) {
    if (inner.split(',').some(p => matchSingle(node, p.trim()))) return false;
  }
  return true;
};
N.prototype.matches = function (selector) {
  return selector.split(',').some(raw => {
    const tokens = raw.trim().replace(/^:scope>\s*/, '').split(/\s+/).filter(t => t && t !== '>');
    if (!tokens.length || !matchSingle(this, tokens.at(-1))) return false;
    let cur = this.parentElement;
    for (let i = tokens.length - 2; i >= 0; i--) {
      while (cur && !matchSingle(cur, tokens[i])) cur = cur.parentElement;
      if (!cur) return false;
      cur = cur.parentElement;
    }
    return true;
  });
};
tableMod.setTableAccount('acct-1', 'dept-1');
bulkMod.setBulkContext({
  conditionFields: () => [],
  choices: () => undefined,
  permits: () => true,
  labelOf: (_, id) => id,
});

const names = {
  p1: 'Staff 01',
  p2: 'Staff 02',
  p3: 'Staff 03',
  p4: 'Staff 04',
  p5: 'Staff 05',
};

const previewItems = [
  {index: 0, target_id: 'p1', result: 'ready', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p1', display_name: 'Staff 01'}},
  {index: 1, target_id: 'p2', result: 'unchanged', before: {title: 'B'}, after: {title: 'B'}, record: {id: 'p2', display_name: 'Staff 02'}},
  {
    index: 2, target_id: 'p3', result: 'problem', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p3', display_name: 'Staff 03'},
    issues: [{code: 'WOULD_SHORTEN', message: 'Would shorten span', fixable_here: true, group_key: 'grp-1', resolutions: [{id: 'shorten_anyway', label: 'Shorten anyway', best: true}]}],
  },
  {
    index: 3, target_id: 'p4', result: 'problem', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p4', display_name: 'Staff 04'},
    issues: [{code: 'INDEPENDENT_APPROVAL', message: 'Needs another approver', fixable_here: false, group_key: 'grp-2', resolutions: [{id: 'skip', label: 'Skip'}]}],
  },
  {index: 4, target_id: 'p5', result: 'waiting', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p5', display_name: 'Staff 05'}},
];

const resultsItems = [
  {index: 0, target_id: 'p1', result: 'changed', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p1', display_name: 'Staff 01'}},
  {index: 1, target_id: 'p2', result: 'unchanged', before: {title: 'B'}, after: {title: 'B'}, record: {id: 'p2', display_name: 'Staff 02'}},
  {index: 2, target_id: 'p3', result: 'staged', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p3', display_name: 'Staff 03'}},
  {index: 3, target_id: 'p4', result: 'refused', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p4', display_name: 'Staff 04'}, issues: [{code: 'DENIED', message: 'Cannot apply', fixable_here: false, group_key: 'grp-2'}]},
  {index: 4, target_id: 'p5', result: 'waiting', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p5', display_name: 'Staff 05'}},
];

let previewMode = 'initial', repeated;
globalThis.fetch = async (path, init) => {
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  const url = String(path);
  if (url.startsWith('/api/bulk/settings')) return reply({settings: {bulk_direct_max: 0}});
  if (url.startsWith('/api/table-views')) return reply({views: [], defaults: {}});
  if (url.startsWith('/api/conditions/catalogue')) return reply({tokens: []});
  if (url.startsWith('/api/commands/preview')) {
    const body = JSON.parse(init?.body || '{}');
    if (previewMode === 'fixed' || body?.payload?.resolutions?.['grp-1'] === 'shorten_anyway' || body?.payload?.resolutions?.['2'] === 'shorten_anyway') {
      return reply({
        source_fingerprint: 'fp-2',
        counts: {ready: 2, unchanged: 1, problem: 1, waiting: 1},
        items: [
          {
            index: 2, target_id: 'p3', result: 'ready', before: {title: 'A'}, after: {title: 'B'}, record: {id: 'p3', display_name: 'Staff 03'},
            issues: [{code: 'WOULD_SHORTEN', message: 'Would shorten span', fixable_here: true, group_key: 'grp-1', resolutions: []}],
          },
        ],
      });
    }
    return reply({
      source_fingerprint: 'fp-1',
      counts: {ready: 1, unchanged: 1, problem: 2, waiting: 1},
      items: previewItems,
    });
  }
  if (url.startsWith('/api/commands')) {
    return reply({
      batch_id: 'batch-1',
      count: 5,
      items: resultsItems,
      counts: {changed: 1, unchanged: 1, [resultsItems[2].result]: 1, refused: 1, waiting: 1},
      staged: {id: 'staged-1', expires_at: '2026-12-30T10:00:00Z'},
      staged_count: 1,
      ...(repeated ? {repeated_times: repeated} : {}),
    });
  }
  return reply({});
};

const shell = document.createElement('div');
shell.className = 'shell';
const main = document.createElement('main');
main.id = 'main';
shell.append(main);
document.body.append(shell);

const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setTimeout(r, 0)); };

const panel = () => document.querySelector('.dock-panel.bulk-panel');
const snapshot = (tableId) => {
  const root = panel();
  const tiles = [...root.querySelectorAll('.bulk-tile')].map(b => ({
    label: b.querySelector('span')?.textContent || '',
    count: b.querySelector('strong')?.textContent || '',
    pressed: b.getAttribute('aria-pressed'),
  }));
  const strip = root.querySelector('.dt-filtered');
  const chips = strip ? [...strip.querySelectorAll('.dt-chip')].map(c => ({
    aria: c.getAttribute('aria-label'),
    text: c.textContent,
  })) : [];
  const rows = [...root.querySelectorAll('tbody tr[data-row]')].map(tr => tr.getAttribute('data-row'));
  const filterBtn = [...root.querySelectorAll('.dt-tool')].find(b => (b.getAttribute('aria-label') || '').startsWith('Filter'));
  return {
    tiles,
    stripHidden: strip ? strip.hidden : true,
    stripText: strip ? strip.textContent : '',
    chips,
    rows,
    filterButtonText: filterBtn?.querySelector('.dt-tool-label')?.textContent || '',
    sharedFilters: tableMod.tableFilters(tableId),
  };
};
const clickTile = (label) => {
  const b = [...panel().querySelectorAll('.bulk-tile')].find(x => (x.querySelector('span')?.textContent || '') === label);
  b.focus();
  b.click();
  return b;
};

await changeMod.runBulk({
  collection: 'people',
  noun: ['person', 'people'],
  ids: ['p1', 'p2', 'p3', 'p4', 'p5'],
  labelOf: id => names[id],
  body: {item_kind: 'catalogue.update', items: [], reason: 'Test bulk tile filters'},
  review: true,
});
await flush();
out.previewInitial = snapshot('bulk-preview');

// 1. Click "to resolve here" tile -> drives shared status filter to Problem (only fixable-here row index 2).
const problemBtn = clickTile('to resolve here');
out.previewProblem = snapshot('bulk-preview');
out.problemFocusKept = document.activeElement === problemBtn;

// 2. Switch to "waiting for someone else" tile -> includes waiting (4) AND non-fixable problem (3).
clickTile('waiting for someone else');
out.previewWaiting = snapshot('bulk-preview');

// 3. Remove chip in .dt-filtered -> restores all 5 rows and unpresses waiting tile.
panel().querySelector('.dt-filtered .dt-chip').click();
out.previewAfterChipRemove = snapshot('bulk-preview');

// 4. Click "ready" tile, then click it again to toggle OFF.
clickTile('ready');
out.previewReady = snapshot('bulk-preview');
clickTile('ready');
out.previewReadyToggledOff = snapshot('bulk-preview');

// 5. Click "no change needed" tile, open Filter popover, click Clear all filters -> syncs tile back to false.
clickTile('no change needed');
out.previewUnchanged = snapshot('bulk-preview');
const filterBtn = [...panel().querySelectorAll('.dt-tool')].find(b => (b.getAttribute('aria-label') || '').startsWith('Filter'));
filterBtn.click();
document.querySelector('.popover .dt-clear').click();
out.previewAfterClearAll = snapshot('bulk-preview');

// 5b. Edit Status filter via the Filter popover itself -> tile aria-pressed syncs bidirectionally.
const pop = document.querySelector('.popover');
const fieldSel = pop.querySelector('.cond-line select');
fieldSel.value = 'status';
fieldSel.dispatchEvent(new Event('change', {bubbles: true}));
await flush();
if (!document.querySelector('.picker')) {
  [...pop.querySelectorAll('.cond-line .pick-button')].at(-1).click();
  await flush();
}
const opt = [...document.querySelectorAll('.picker .picker-row')].find(n => (n.getAttribute('aria-label') || '').trim() === 'No change');
opt.click();
await flush();
out.previewFromPopover = snapshot('bulk-preview');
document.querySelector('.popover .dt-clear')?.click();
await flush();

// 6. Click "ready" tile, then click "Show all" in .dt-filtered -> restores all rows and unpresses tile.
clickTile('ready');
[...panel().querySelectorAll('.dt-filtered button')].find(b => b.textContent.trim() === 'Show all').click();
out.previewAfterShowAll = snapshot('bulk-preview');

// 7. Filter to Problem, then apply best fix on the single fixable problem -> filter clears so Fixed row is visible,
//    and clicking "ready" afterwards selects both Ready and Fixed rows (2 rows).
clickTile('to resolve here');
previewMode = 'fixed';
panel().querySelector('.bulk-split .button').click();
await flush();
out.previewAfterFix = snapshot('bulk-preview');
clickTile('ready');
out.previewReadyWithFixed = snapshot('bulk-preview');

// 8. Apply -> Results step starts unfiltered (no carryover from Preview).
const applyBtn = [...panel().querySelectorAll('.bulk-foot button')].find(b => b.textContent.includes('Apply ready rows'));
applyBtn.click();
await flush();
out.resultsInitial = snapshot('bulk-results');
out.stagedToast = document.querySelector('#toast-tray .toast').textContent;

// 9. Results tiles: click Changed, switch to Skipped, remove chip, click Refused & toggle off, click Waiting & Clear all.
clickTile('Changed');
out.resultsChanged = snapshot('bulk-results');

clickTile('Skipped');
out.resultsSkipped = snapshot('bulk-results');

panel().querySelector('.dt-filtered .dt-chip').click();
out.resultsAfterChipRemove = snapshot('bulk-results');

clickTile('Refused');
out.resultsRefused = snapshot('bulk-results');
clickTile('Refused');
out.resultsRefusedToggledOff = snapshot('bulk-results');

clickTile('Waiting for approval');
out.resultsWaiting = snapshot('bulk-results');
const resFilterBtn = [...panel().querySelectorAll('.dt-tool')].find(b => (b.getAttribute('aria-label') || '').startsWith('Filter'));
resFilterBtn.click();
document.querySelector('.popover .dt-clear').click();
out.resultsAfterClearAll = snapshot('bulk-results');

// 10. Stale filter carryover check: set a filter on Results, close, and start a fresh bulk run.
clickTile('Refused');
out.resultsBeforeSecondRun = snapshot('bulk-results');
previewMode = 'initial';
await changeMod.runBulk({
  collection: 'people',
  noun: ['person', 'people'],
  ids: ['p1', 'p2', 'p3', 'p4', 'p5'],
  labelOf: id => names[id],
  body: {item_kind: 'catalogue.update', items: [], reason: 'Second bulk run'},
  review: true,
});
await flush();
out.secondRunPreview = snapshot('bulk-preview');
const applyBtn2 = [...panel().querySelectorAll('.bulk-foot button')].find(b => b.textContent.includes('Apply ready rows'));
// An explicit Skip can also be kept for resolution.
resultsItems[2].result = 'skipped';
document.querySelector('#toast-tray').replaceChildren();
applyBtn2.click();
await flush();
out.secondRunResults = snapshot('bulk-results');
out.keptSkipToast = document.querySelector('#toast-tray .toast').textContent;

// 11. After Apply the page reads its list again, once, whether or not the reply names a time that comes twice.
out.applied = [];
for (const rows of [undefined, [{shift_id: 's1', workspace_id: 'w1', starts_on: '2027-11-06', name: 'Night', date: '2027-11-07', time: '01:30'}]]) {
  repeated = rows;
  let told = 0;
  await changeMod.runBulk({
    collection: 'people', noun: ['person', 'people'], ids: ['p1', 'p2', 'p3', 'p4', 'p5'], labelOf: id => names[id],
    body: {item_kind: 'catalogue.update', items: [], reason: 'Third bulk run'}, review: true, onDone: () => { told++; },
  });
  await flush();
  [...panel().querySelectorAll('.bulk-foot button')].find(b => b.textContent.includes('Apply ready rows')).click();
  await flush();
  out.applied.push([told, panel().textContent.includes('01:30 comes twice on Sun 7 Nov')]);
}
""",
    )

    # Preview initial: all 5 rows passed to dataTable, no active filter, no strip.
    assert sorted(out['previewInitial']['rows']) == ['0', '1', '2', '3', '4']
    assert out['previewInitial']['stripHidden'] is True
    assert out['previewInitial']['chips'] == []
    assert out['previewInitial']['sharedFilters'] == {}
    assert all(t['pressed'] == 'false' for t in out['previewInitial']['tiles'])

    # Preview "to resolve here": only fixable-here row (2), shared status=['Problem'], removable chip in .dt-filtered.
    assert out['previewProblem']['rows'] == ['2']
    assert out['previewProblem']['sharedFilters'] == {'status': ['Problem']}
    assert out['previewProblem']['stripHidden'] is False
    assert 'Filtered: 1 of 5 rows shown' in out['previewProblem']['stripText']
    assert out['previewProblem']['chips'] == [{'aria': 'Remove filter Status: Problem', 'text': 'Status:Problem'}]
    assert out['previewProblem']['filterButtonText'] == 'Filter: Problem'
    assert {t['label']: t['pressed'] for t in out['previewProblem']['tiles']} == {
        'ready': 'false', 'no change needed': 'false', 'to resolve here': 'true', 'waiting for someone else': 'false',
    }
    assert out['problemFocusKept'] is True

    # Preview "waiting for someone else": includes waiting (4) AND non-fixable problem (3), updates chip & aria-pressed.
    assert sorted(out['previewWaiting']['rows']) == ['3', '4']
    assert out['previewWaiting']['sharedFilters'] == {'status': ['Waiting for approval']}
    assert out['previewWaiting']['chips'] == [{'aria': 'Remove filter Status: Waiting for approval', 'text': 'Status:Waiting for approval'}]
    assert {t['label']: t['pressed'] for t in out['previewWaiting']['tiles']} == {
        'ready': 'false', 'no change needed': 'false', 'to resolve here': 'false', 'waiting for someone else': 'true',
    }

    # Removing chip in .dt-filtered restores all rows and syncs tile aria-pressed back to false.
    assert sorted(out['previewAfterChipRemove']['rows']) == ['0', '1', '2', '3', '4']
    assert out['previewAfterChipRemove']['stripHidden'] is True
    assert out['previewAfterChipRemove']['chips'] == []
    assert out['previewAfterChipRemove']['sharedFilters'] == {}
    assert all(t['pressed'] == 'false' for t in out['previewAfterChipRemove']['tiles'])

    # Clicking Ready and toggling it off.
    assert out['previewReady']['rows'] == ['0']
    assert out['previewReady']['chips'] == [{'aria': 'Remove filter Status: Ready', 'text': 'Status:Ready'}]
    assert {t['label']: t['pressed'] for t in out['previewReady']['tiles']}['ready'] == 'true'
    assert sorted(out['previewReadyToggledOff']['rows']) == ['0', '1', '2', '3', '4']
    assert out['previewReadyToggledOff']['stripHidden'] is True
    assert all(t['pressed'] == 'false' for t in out['previewReadyToggledOff']['tiles'])

    # Clear all filters in Filter popover unpresses tile and restores all rows.
    assert out['previewUnchanged']['rows'] == ['1']
    assert {t['label']: t['pressed'] for t in out['previewUnchanged']['tiles']}['no change needed'] == 'true'
    assert sorted(out['previewAfterClearAll']['rows']) == ['0', '1', '2', '3', '4']
    assert out['previewAfterClearAll']['stripHidden'] is True
    assert all(t['pressed'] == 'false' for t in out['previewAfterClearAll']['tiles'])

    # Selecting Status = No change from the Filter popover syncs tile aria-pressed="true" and shows the chip.
    assert out['previewFromPopover']['rows'] == ['1']
    assert out['previewFromPopover']['sharedFilters'] == {'status': ['No change']}
    assert out['previewFromPopover']['chips'] == [{'aria': 'Remove filter Status: No change', 'text': 'Status:No change'}]
    assert {t['label']: t['pressed'] for t in out['previewFromPopover']['tiles']} == {
        'ready': 'false', 'no change needed': 'true', 'to resolve here': 'false', 'waiting for someone else': 'false',
    }

    # Show all in .dt-filtered restores all rows and unpresses tile.
    assert sorted(out['previewAfterShowAll']['rows']) == ['0', '1', '2', '3', '4']
    assert out['previewAfterShowAll']['stripHidden'] is True
    assert all(t['pressed'] == 'false' for t in out['previewAfterShowAll']['tiles'])

    # Fixing the last problem clears status filter so Fixed row is visible; clicking Ready selects both Ready and Fixed.
    assert sorted(out['previewAfterFix']['rows']) == ['0', '1', '2', '3', '4']
    assert out['previewAfterFix']['sharedFilters'] == {}
    assert all(t['pressed'] == 'false' for t in out['previewAfterFix']['tiles'])
    assert sorted(out['previewReadyWithFixed']['rows']) == ['0', '2']
    assert out['previewReadyWithFixed']['sharedFilters'] == {'status': ['Ready', 'Fixed']}
    assert out['previewReadyWithFixed']['chips'] == [
        {'aria': 'Remove filter Status: Ready', 'text': 'Status:Ready'},
        {'aria': 'Remove filter Status: Fixed', 'text': 'Status:Fixed'},
    ]
    assert {t['label']: t['pressed'] for t in out['previewReadyWithFixed']['tiles']}['ready'] == 'true'

    # Results step starts unfiltered with all 5 rows.
    assert sorted(out['resultsInitial']['rows']) == ['0', '1', '2', '3', '4']
    assert out['stagedToast'] == out['keptSkipToast'] == '1 person changed · 1 waiting for approval · 1 kept to resolve'
    assert out['resultsInitial']['stripHidden'] is True
    assert out['resultsInitial']['sharedFilters'] == {}
    assert all(t['pressed'] == 'false' for t in out['resultsInitial']['tiles'])

    # Results tiles drive shared Status filter, update chips, and sync bidirectionally.
    assert out['resultsChanged']['rows'] == ['0']
    assert out['resultsChanged']['sharedFilters'] == {'status': ['Changed']}
    assert out['resultsChanged']['chips'] == [{'aria': 'Remove filter Status: Changed', 'text': 'Status:Changed'}]
    assert {t['label']: t['pressed'] for t in out['resultsChanged']['tiles']}['Changed'] == 'true'

    assert out['resultsSkipped']['rows'] == ['2']
    assert out['resultsSkipped']['sharedFilters'] == {'status': ['Skipped']}
    assert out['resultsSkipped']['chips'] == [{'aria': 'Remove filter Status: Skipped', 'text': 'Status:Skipped'}]
    assert {t['label']: t['pressed'] for t in out['resultsSkipped']['tiles']} == {
        'Changed': 'false', 'Skipped': 'true', 'Refused': 'false', 'Waiting for approval': 'false', 'No change': 'false',
    }

    assert sorted(out['resultsAfterChipRemove']['rows']) == ['0', '1', '2', '3', '4']
    assert out['resultsAfterChipRemove']['stripHidden'] is True
    assert all(t['pressed'] == 'false' for t in out['resultsAfterChipRemove']['tiles'])

    assert out['resultsRefused']['rows'] == ['3']
    assert {t['label']: t['pressed'] for t in out['resultsRefused']['tiles']}['Refused'] == 'true'
    assert sorted(out['resultsRefusedToggledOff']['rows']) == ['0', '1', '2', '3', '4']
    assert all(t['pressed'] == 'false' for t in out['resultsRefusedToggledOff']['tiles'])

    assert out['resultsWaiting']['rows'] == ['4']
    assert out['resultsWaiting']['chips'] == [{'aria': 'Remove filter Status: Waiting for approval', 'text': 'Status:Waiting for approval'}]
    assert sorted(out['resultsAfterClearAll']['rows']) == ['0', '1', '2', '3', '4']
    assert out['resultsAfterClearAll']['stripHidden'] is True
    assert all(t['pressed'] == 'false' for t in out['resultsAfterClearAll']['tiles'])

    # Zero stale carryover into a brand-new bulk run (Preview and Results both start clean).
    assert out['resultsBeforeSecondRun']['sharedFilters'] == {'status': ['Refused']}
    assert out['applied'] == [[1, False], [1, True]]
    assert sorted(out['secondRunPreview']['rows']) == ['0', '1', '2', '3', '4']
    assert out['secondRunPreview']['sharedFilters'] == {}
    assert out['secondRunPreview']['stripHidden'] is True
    assert all(t['pressed'] == 'false' for t in out['secondRunPreview']['tiles'])

    assert sorted(out['secondRunResults']['rows']) == ['0', '1', '2', '3', '4']
    assert out['secondRunResults']['sharedFilters'] == {}
    assert out['secondRunResults']['stripHidden'] is True
    assert all(t['pressed'] == 'false' for t in out['secondRunResults']['tiles'])


@pytest.mark.parametrize('phase', ['change', 'apply', 'shortcut', 'rows', 'mixed', 'again', 'fix', 'moved'])
def test_bulk_session_panel_refusals_offer_an_exit_without_replaying(client_modules, phase):
    _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'changeMod': 'bulk_change.js', 'tableMod': 'table_view.js'},
        DOM_EXTRAS + f"const phase='{phase}';" + r"""
const assert=(await import('node:assert/strict')).default;
tableMod.setTableAccount('acct-1','dept-1');
bulkMod.setBulkContext({conditionFields:()=>[],choices:()=>undefined,permits:()=>true,labelOf:(_,id)=>id});
const shell=document.createElement('div'),main=document.createElement('main');
shell.className='shell';main.id='main';shell.append(main);document.body.append(shell);
const requests=[],ready={index:0,target_id:'s1',result:'ready'};
globalThis.fetch=async(path,init)=>{
  const reply=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}});
  if(path.startsWith('/api/bulk/settings'))return reply({settings:{bulk_direct_max:0}});
  if(path.startsWith('/api/table-views'))return reply({views:[],defaults:{}});
  if(!path.startsWith('/api/commands'))return reply({});
  requests.push(JSON.parse(init.body));
  if(phase==='again'&&requests.length===2)
    return reply({error:{code:'STALE_PREVIEW',message:'Check again'}},409);
  if(phase==='moved'&&requests.length===2)main.focus();
  if(path.endsWith('/preview')&&phase!=='change'&&(requests.length===1||phase==='mixed')){
    const hidden={index:1,result:'problem',record:{name:'Private name'},issues:[
      {code:'NOT_FOUND',message:'Private',fixable_here:true,group_key:'private',resolutions:[{id:'skip',label:'Private fix'}]}]};
    const other={index:0,result:'problem',issues:[{code:'NOT_FOUND',message:'Unrelated record',fixable_here:true,
      group_key:'private',resolutions:[{id:'skip',label:'Skip'}]}]};
    return reply({source_fingerprint:'checked',items:phase==='rows'?[ready,hidden]:['mixed','fix'].includes(phase)?[other,hidden]:[ready]});
  }
  return reply({error:{code:'NOT_FOUND',message:'Private reason',details:{recoverable:true}}},404);
};
const run={collection:'sessions',noun:['session','sessions'],ids:['s1'],review:true};
const fromForm=['change','apply'].includes(phase);
if(fromForm)changeMod.openChange({...run,preset:[{item_kind:'shift.copy'}]});
else await changeMod.runBulk({...run,body:{item_kind:'shift.copy',items:[{target_id:'s1',item_kind:['mixed','fix'].includes(phase)?'grant.create':'shift.copy'},{target_id:'s2'}],reason:'Copy sessions'}});
await settle();
const panel=document.querySelector('.dock-panel'),stage=panel.querySelector('.bulk-stage');
const press=async b=>{assert.ok(b&&!b.disabled,stage.textContent);b.focus();b.click();await settle();};
const action=text=>stage.querySelectorAll('button').find(b=>b.textContent.trim()===text);
const form=stage.querySelector('form'),next=action('Preview →'),reason=form?.querySelector('textarea');
if(fromForm){
  const offset=form.querySelector('.bulk-value input');
  offset.value='7';reason.value='Keep my reason';reason.dispatchEvent(new Event('input',{bubbles:true}));
  await press(next);
  assert.equal(requests[0].payload.changes[0].item_kind,'shift.copy');
}
if(phase==='mixed'){
  assert.match(stage.textContent,/Unrelated record/);assert.doesNotMatch(stage.textContent,/Private/);
  await press(action('Skip all'));
  assert.deepEqual(requests[1].payload.only,[0]);
  assert.deepEqual(requests[1].payload.resolutions,{'0':'skip'});
}else if(phase==='rows'){
  const tile=actionLabel=>stage.querySelectorAll('.bulk-tile').find(b=>b.textContent.includes(actionLabel));
  assert.equal(tile('to resolve here').querySelector('strong').textContent,'0');
  assert.match(stage.querySelector('.bulk-sum').textContent,/0 to resolve.*1 unavailable/);
  await press(tile('unavailable'));
  assert.match(stage.textContent,/authorized coordinator/);
  assert.doesNotMatch(stage.textContent,/Private|Retry|Waiting for approval/);
  assert.ok(!stage.querySelectorAll('button').some(b=>b.getAttribute('aria-label')?.startsWith('Fix '))&&!action('Skip all'));
}else{
  const apply=stage.querySelector('.bulk-foot button.primary');
  if(phase==='fix')await press(action('Skip all'));
  else if(phase!=='change')await press(apply);
  if(phase==='again')await press(action('Preview again'));
  assert.match(stage.textContent,/authorized coordinator/);
  assert.doesNotMatch(stage.textContent,/Private|Retry|Try again|Preview again|Apply ready rows/);
  if(phase==='moved')assert.equal(document.activeElement,main);
  else{
    assert.equal(document.activeElement,stage.querySelector('[role=alert]'));
    assert.equal(document.activeElement.tabIndex,-1);
  }
  if(phase==='apply')await press(action('← Back'));
  if(fromForm){
    assert.ok(form.isConnected&&next.disabled);
    assert.equal(reason.value,'Keep my reason');
    assert.match(form.textContent,/authorized coordinator/);
    form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
  }
  apply.click();await settle();
  await press(action('Close'));
  if(fromForm){
    const discard=panel.querySelectorAll('button').find(b=>b.textContent==='Discard changes');
    assert.ok(discard,panel.textContent);discard.click();await settle();
  }
  assert.ok(!panel.isConnected);
  assert.equal(requests.length,phase==='change'?1:phase==='again'?3:2);
}
""")

"""Compiled-client and CSS regression tests for System › Bulk editor:
1. Row count lives on the left of the status footer (never in the toolbar) across views, filtering, and staging.
2. Numeric columns (Directory order, Capacity, Points, etc.) share the standard tabular UI font instead of monospace.
3. Empty cells across all field kinds and views use the single canonical empty-value em dash with no en-dash mixing.
"""
import re
from pathlib import Path

from tests.test_client_bulk_permissions import _run_node

ROOT = Path(__file__).resolve().parents[1]
CSS = '\n'.join(
    (ROOT / 'apps/web/public/assets' / name).read_text(encoding='utf-8')
    for name in ('app.css', 'bulk_sheet.css')
)


def test_compiled_bulk_editor_pages_and_retry_preserve_staged_edits(client_modules):
    """The compiled editor uses server paging, keeps staged rows, and remounts after a failed read."""
    out = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'sheetMod': 'sheet.js'},
        r"""
bulkMod.setBulkContext({conditionFields: () => [], choices: () => undefined, permits: () => true, labelOf: (_, id) => id});
ResizeObserver.prototype.unobserve = () => {};
localStorage.setItem('rota.bulk.type', 'people');
const rows = Array.from({length: 250}, (_, i) => ({id: 'p' + i, revision: 1, display_name: 'Staff ' + String(i).padStart(3, '0'), given_name: 'Staff', family_name: String(i), active: true, inactive_from: null, title: '', staff_number: String(i), directory_section: '', directory_order: i, short_code: '', rota_name: '', rota_aliases: [], tags: [], colour: ''}));
let fail = false;
globalThis.fetch = async (path, init) => {
  const url = String(path), reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  if (url.startsWith('/api/bulk/settings')) return reply({settings: {bulk_page_size: 200}});
  if (url.startsWith('/api/bulk/rows')) {
    if (fail) { fail = false; throw new Error('temporary read failure'); }
    const body = JSON.parse(init?.body || '{}'), offset = body.offset || 0, page = rows.slice(offset, offset + (body.limit || 200));
    return reply({rows: page, count: rows.length, total: rows.length, has_more: offset + page.length < rows.length});
  }
  if (url.startsWith('/api/table-views')) return reply({views: [], defaults: {}});
  return reply({});
};
const host = document.createElement('main'); document.body.append(host);
const ctx = {ready: async () => {}, catalogues: {people: rows}};
const flush = async () => { for (let i = 0; i < 14; i++) await new Promise(r => setTimeout(r, 0)); };
sheetMod.bulkEditorPage(host, ctx); await flush();
const pager = () => host.querySelector('.dt-pager');
const pageText = () => pager()?.textContent || '';
out.first = {rows: host.querySelectorAll('.sheet-grid tbody tr[data-row]').length, text: pageText(), nextDisabled: [...(pager()?.querySelectorAll('button') || [])].find(b => b.textContent === 'Next')?.disabled ?? null};
host.querySelector('.sheet').stage([{row: rows[0], key: 'directory_order', value: 999}]);
const next = [...pager().querySelectorAll('button')].find(b => b.textContent === 'Next'); next.click(); await flush();
out.second = {rows: host.querySelectorAll('.sheet-grid tbody tr[data-row]').length, text: pageText(), firstId: host.querySelector('.sheet-grid tbody tr[data-row]')?.getAttribute('data-row')};
const prev = [...pager().querySelectorAll('button')].find(b => b.textContent === 'Previous'); prev.click(); await flush();
out.restaged = host.querySelector('.sheet-grid tbody tr[data-row]')?.textContent || '';
fail = true; const search = host.querySelector('input[type=search]'); search.value = 'retry'; search.dispatchEvent(new Event('input', {bubbles: true})); await new Promise(r => setTimeout(r, 400)); await flush();
const retry = [...host.querySelectorAll('button')].find(b => b.textContent.includes('Try again'));
out.error = !!retry;
retry?.click(); await flush(); out.remounted = !!host.querySelector('.sheet-grid');
""",
    )
    assert out['first']['rows'] == 200 and 'Page 1 of 2' in out['first']['text']
    assert out['first']['nextDisabled'] is False
    assert out['second']['rows'] == 50 and 'Page 2 of 2' in out['second']['text'] and out['second']['firstId'] == 'p200'
    assert '999' in out['restaged']
    assert out['error'] is True and out['remounted'] is True


def test_compiled_bulk_paste_and_limits_behave_at_runtime(client_modules):
    """Paste helpers run from compiled modules and keep bounded review behaviour and validation inputs wired."""
    out = _run_node(
        client_modules,
        {'pasteMod': 'sheet_paste.js', 'bulkMod': 'bulk.js'},
        r"""
const dateField = {key: 'starts_on', label: 'Starts on', kind: 'date', editable: true};
out.dateWithTime = pasteMod.unreadWhy(dateField, '2026-12-30T09:00');
out.readDate = pasteMod.readValue(dateField, '30/12/2026')?.value || null;
const number = {kind: 'number'};
out.numbers = ['1,234.5', '-.25', '0', '1,2', ',', '0x10', '1e999', '  '].map(s => pasteMod.readValue(number, s));
out.required = pasteMod.readValue({...number, required: true}, '');
let sentBody;
globalThis.fetch = async (path, init) => { sentBody = JSON.parse(init.body); return new Response(JSON.stringify({rows: [], count: 0}), {headers: {'Content-Type': 'application/json'}}); };
await bulkMod.bulkRows({collection: 'people', where: {filters: {id: ['p1']}}}, {columns: [], limit: 1});
out.bulkRowsBody = sentBody;
""",
    )
    assert out['dateWithTime'] == 'has a time: enter only the day'
    assert out['readDate'] == '2026-12-30'
    assert out['numbers'] == [{'value': 1234.5}, {'value': -0.25}, {'value': 0}, None, None, None, None, None]
    assert out['required'] is None
    assert 'include_ids' not in out['bulkRowsBody']
    assert out['bulkRowsBody']['selection']['where']['filters']['id'] == ['p1']


def test_bulk_editor_css_uses_one_number_font_and_hides_empty_footer_status():
    """Sheet grid cells never switch to monospace; tabular numerals stay in the UI font and empty sheet status hides."""
    assert not re.search(r'\.sheet-grid[^{]*\.mono\b', CSS), 'sheet-grid must not apply monospace overrides to cells'
    assert not re.search(r'\.sheet-grid\s+td\.cell[^{]*\{[^}]*font-family\s*:\s*var\(--mono\)', CSS)
    assert re.search(r'\.mono,\.tabular,time\{font-variant-numeric:tabular-nums\}', CSS)
    assert not re.search(r'\.tabular[^{]*\{[^}]*font-family\s*:\s*var\(--mono\)', CSS)
    assert '.dt-foot-status:empty,.dt-foot-extra:empty{display:none}' in CSS
    assert '.footer-status>.dt-count+:is(.footer-total,.muted):not(:empty)::before{content:"· "}' in CSS


def test_bulk_editor_row_count_lives_in_left_footer_across_views_and_filtering(client_modules):
    """Row count renders on the left of .app-footer (never in .dt-toolbar), updates on search/filter and view switch,
    and shows staged-change status beside it without duplicating .footer-status inside the sheet."""
    out = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'sheetMod': 'sheet.js'},
        r"""
ResizeObserver.prototype.unobserve = () => {};
bulkMod.setBulkContext({
  conditionFields: () => [],
  choices: () => undefined,
  permits: () => true,
  labelOf: (_, id) => id,
});
localStorage.setItem('rota.bulk.type', 'people');

const dataByCollection = {
  people: [
    {id: 'p1', revision: 1, display_name: 'Staff 01(test)', given_name: 'Staff', family_name: 'One', active: true, inactive_from: null, title: '', staff_number: '1001', directory_section: '', directory_order: 10, short_code: 'S1', rota_name: '', rota_aliases: [], tags: [], colour: ''},
    {id: 'p2', revision: 1, display_name: 'Staff 02(test)', given_name: 'Staff', family_name: 'Two', active: true, inactive_from: '2026-12-31', title: 'Consultant', staff_number: '1002', directory_section: 'North', directory_order: 20, short_code: '', rota_name: '', rota_aliases: [], tags: ['core'], colour: 'teal'},
    {id: 'p3', revision: 1, display_name: 'Staff 03(test)', given_name: 'Staff', family_name: 'Three', active: false, inactive_from: null, title: null, staff_number: '', directory_section: null, directory_order: null, short_code: null, rota_name: null, rota_aliases: [], tags: [], colour: ''},
  ],
  locations: [
    {id: 'l1', revision: 1, name: 'Room North', short_code: 'RN', location_type_id: 'lt1', capacity: 4, active: true, tags: []},
    {id: 'l2', revision: 1, name: 'Room South', short_code: '', location_type_id: 'lt1', capacity: null, active: true, tags: []},
  ],
  eligibilities: [
    {id: 'e1', revision: 1, person_id: 'p1', service_id: 's1', starts_on: '2026-01-01', ends_on: null, status: 'current', 'person.display_name': 'Staff 01(test)', 'service.name': 'Clinic Alpha'},
    {id: 'e2', revision: 1, person_id: 'p2', service_id: 's1', starts_on: '2025-01-01', ends_on: '2025-06-01', status: 'ended', 'person.display_name': 'Staff 02(test)', 'service.name': 'Clinic Alpha'},
  ],
};

globalThis.fetch = async (path, init) => {
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  const url = String(path);
  if (url.startsWith('/api/bulk/rows')) {
    const body = JSON.parse(init?.body || '{}');
        const all = dataByCollection[body?.selection?.collection] || [];
        const q = body?.selection?.where?.q || body?.q || '';
        const rows = q ? all.filter(r => Object.values(r).some(v => String(v ?? '').toLowerCase().includes(q.toLowerCase()))) : all;
        return reply({rows, count: rows.length, total: rows.length});
  }
  if (url.startsWith('/api/bulk/collections')) {
    return reply({collections: Object.fromEntries(Object.entries(dataByCollection).map(([k, v]) => [k, {count: v.length}]))});
  }
  if (url.startsWith('/api/table-views')) return reply({views: [], defaults: {}});
  return reply({});
};

const appFooter = document.createElement('footer');
appFooter.className = 'app-footer';
const pageStatus = document.createElement('div');
pageStatus.className = 'page-status';
appFooter.append(pageStatus);
const host = document.createElement('main');
document.body.append(host, appFooter);

const ctx = {
  ready: async () => {},
  catalogues: {
    people: dataByCollection.people,
    services: [{id: 's1', name: 'Clinic Alpha'}],
    location_types: [{id: 'lt1', name: 'Clinic room'}],
    tags: [{id: 't1', name: 'core'}],
  },
};

const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setTimeout(r, 0)); };
const snapshotFooter = () => {
  const toolbar = host.querySelector('.dt-toolbar');
  const statusWrap = pageStatus.querySelector(':scope>.footer-status');
  return {
    toolbarCountNodes: toolbar ? toolbar.querySelectorAll('.dt-count').length : -1,
    toolbarText: toolbar?.textContent || '',
    footerCountText: statusWrap?.querySelector(':scope>.dt-count')?.textContent ?? null,
    footerStageText: statusWrap?.querySelector(':scope>.dt-foot-status')?.textContent ?? null,
    footerChildrenCount: statusWrap ? statusWrap.querySelectorAll('.dt-count').length : 0,
    inSheetFooterNodes: host.querySelectorAll('.footer-status').length,
  };
};

sheetMod.bulkEditorPage(host, ctx);
await flush();
out.peopleInitial = snapshotFooter();

// Search narrows People view to 1 of 3 people and updates the footer count in place.
const search = host.querySelector('.dt-toolbar').querySelector('input[type=search]');
search.value = 'Staff 02';
search.dispatchEvent(new Event('input', {bubbles: true}));
await new Promise(r => setTimeout(r, 250));
await flush();
out.peopleFiltered = snapshotFooter();

// Stage a cell edit in the filtered sheet -> staged status appears beside the count in the left footer.
const sheetRoot = host.querySelector('.sheet');
sheetRoot.stage([{row: dataByCollection.people[1], key: 'directory_order', value: 25}]);
out.peopleStaged = snapshotFooter();

// Clear search -> count restores to "3 people" and staged status stays live in the footer.
search.value = '';
search.dispatchEvent(new Event('input', {bubbles: true}));
await new Promise(r => setTimeout(r, 250));
await flush();
out.peopleCleared = snapshotFooter();

// Switch Bulk editor record type to Locations -> footer count updates to "2 locations".
const typeBtn = host.querySelector('.dt-toolbar').querySelector('button.dt-tool.on');
typeBtn.click();
await flush();
const locChoice = [...document.querySelector('.picker').querySelectorAll('[role=option], button')].find(n => n.textContent.includes('Locations'));
locChoice.click();
await flush();
out.locationsView = snapshotFooter();

// Switch Bulk editor record type to Clinic permissions -> footer shows filtered default view count ("1 of 2 clinic permissions").
host.querySelector('.dt-toolbar').querySelector('button.dt-tool.on').click();
await flush();
const permChoice = [...document.querySelector('.picker').querySelectorAll('[role=option], button')].find(n => n.textContent.includes('Clinic permissions'));
permChoice.click();
await flush();
out.permissionsView = snapshotFooter();
""",
    )
    assert out['peopleInitial']['toolbarCountNodes'] == 0, out['peopleInitial']
    assert '3 people' not in out['peopleInitial']['toolbarText']
    assert out['peopleInitial']['footerCountText'] == '3 people'
    assert out['peopleInitial']['footerStageText'] == ''
    assert out['peopleInitial']['footerChildrenCount'] == 1
    assert out['peopleInitial']['inSheetFooterNodes'] == 0

    assert out['peopleFiltered']['toolbarCountNodes'] == 0
    assert out['peopleFiltered']['footerCountText'] == '1 of 3 people'
    assert out['peopleFiltered']['inSheetFooterNodes'] == 0

    assert out['peopleStaged']['footerCountText'] == '1 of 3 people'
    assert out['peopleStaged']['footerStageText'] == '1 staged change · not saved'
    assert out['peopleStaged']['toolbarCountNodes'] == 0

    assert out['peopleCleared']['footerCountText'] == '3 people'
    assert out['peopleCleared']['footerStageText'] == '1 staged change · not saved'

    assert out['locationsView']['toolbarCountNodes'] == 0
    assert out['locationsView']['footerCountText'] == '2 locations'
    assert out['locationsView']['footerStageText'] == ''
    assert out['locationsView']['inSheetFooterNodes'] == 0

    assert out['permissionsView']['toolbarCountNodes'] == 0
    assert out['permissionsView']['footerCountText'] == '1 of 2 clinic permissions'
    assert out['permissionsView']['inSheetFooterNodes'] == 0


def test_bulk_editor_uses_one_number_font_and_one_empty_dash_across_views(client_modules):
    """Numeric and date cells share the tabular UI font (never .mono), and every empty cell across People, Locations,
    Wishes, and Clinic permissions uses the single canonical em dash with zero en-dash mixing."""
    out = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'domMod': 'dom.js', 'recordMod': 'record_text.js', 'sheetMod': 'sheet.js'},
        r"""
ResizeObserver.prototype.unobserve = () => {};
bulkMod.setBulkContext({
  conditionFields: () => [],
  choices: () => undefined,
  permits: () => true,
  labelOf: (_, id) => id,
});
sheetMod.setSheetContext({
  catalogues: {
    people: [{id: 'p1', display_name: 'Staff 01(test)'}],
    services: [{id: 's1', name: 'Clinic Alpha'}],
    location_types: [{id: 'lt1', name: 'Clinic room'}],
  },
});

const inspectGrid = (collection, rows) => {
  const grid = sheetMod.sheetGrid({collection, table: 'test-' + collection, rows, refresh: () => {}});
  const headers = [...grid.querySelector('thead').querySelector('tr').children].map(th => th.textContent);
  const bodyRows = [...grid.querySelector('tbody').children].map(tr =>
    [...tr.children].map((td, idx) => ({
      col: headers[idx],
      className: td.className,
      text: td.textContent,
    }))
  );
  return {headers, bodyRows};
};

out.emptyDash = domMod.EMPTY_DASH;
out.people = inspectGrid('people', [
  {id: 'p1', revision: 1, display_name: 'Staff 01(test)', given_name: 'Staff', family_name: 'One', active: true, inactive_from: null, title: '', staff_number: '1001', directory_section: '', directory_order: 1000, short_code: '', rota_name: '', rota_aliases: [], tags: [], colour: ''},
  {id: 'p2', revision: 1, display_name: 'Staff 02(test)', given_name: '', family_name: '', active: false, inactive_from: '2026-11-15', title: null, staff_number: null, directory_section: null, directory_order: null, short_code: null, rota_name: null, rota_aliases: [], tags: [], colour: ''},
  {id: 'p3', revision: 1, display_name: 'Staff 03(test)', given_name: 'Staff', family_name: 'Three', active: true, inactive_from: null, title: '', staff_number: '0042', directory_section: '', directory_order: 0, short_code: 'S3', rota_name: '', rota_aliases: [], tags: [], colour: ''},
]);
out.locations = inspectGrid('locations', [
  {id: 'l1', revision: 1, name: 'Room North', short_code: '', location_type_id: null, capacity: 12, active: true, tags: []},
  {id: 'l2', revision: 1, name: 'Room South', short_code: '', location_type_id: null, capacity: null, active: true, tags: []},
]);
out.wishes = inspectGrid('wishes', [
  {id: 'w1', revision: 1, person_id: 'p1', 'person.display_name': 'Staff 01(test)', kind: 'prefer_off', starts_on: '2026-10-05', ends_on: '2026-10-06', points: 5, reason: ''},
  {id: 'w2', revision: 1, person_id: 'p1', 'person.display_name': 'Staff 01(test)', kind: 'prefer_off', starts_on: '2026-10-10', ends_on: null, points: null, reason: null},
]);

// Also verify Bulk editor Table layout columns for People use tabular (never mono) on number/date columns.
localStorage.setItem('rota.bulk.type', 'people');
globalThis.fetch = async (path) => {
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  if (String(path).startsWith('/api/bulk/rows')) {
    return reply({
      rows: [
        {id: 'p1', revision: 1, display_name: 'Staff 01(test)', given_name: 'Staff', family_name: 'One', active: true, inactive_from: null, title: '', staff_number: '1001', directory_section: '', directory_order: 1000, short_code: '', rota_name: '', rota_aliases: [], tags: [], colour: ''},
      ],
      count: 1,
    });
  }
  if (String(path).startsWith('/api/table-views')) return reply({views: [], defaults: {}});
  return reply({});
};
const host = document.createElement('main');
document.body.append(host);
sheetMod.bulkEditorPage(host, {ready: async () => {}, catalogues: {people: []}});
for (let i = 0; i < 12; i++) await new Promise(r => setTimeout(r, 0));
// Open View settings -> Layout -> Table.
const viewBtn = host.querySelector('.dt-glyph');
viewBtn.click();
const tableOpt = [...document.querySelector('.popover').querySelectorAll('button, [role=radio]')].find(n => n.textContent.trim() === 'Table');
tableOpt.click();
out.peopleTableNumericCells = [...host.querySelector('table.dt-table').querySelector('tbody').querySelectorAll('td')].map(td => ({
  col: td.getAttribute('data-col'),
  className: td.className,
  text: td.textContent,
}));

// Verify recordText agrees on EMPTY_DASH for blank values and empty structured objects.
out.recordBlank = [
  recordMod.recordText('note', null, () => undefined),
  recordMod.recordText('note', '', () => undefined),
  recordMod.recordText('tags', [], () => undefined),
  recordMod.recordText('numbers', {}, () => undefined),
  recordMod.recordText('settings', {schema_version: 1}, () => undefined),
];
""",
    )
    assert out['emptyDash'] == '—'

    for view_name in ('people', 'locations', 'wishes'):
        for row in out[view_name]['bodyRows']:
            for cell in row:
                # Zero cells in any Bulk editor sheet use monospace.
                assert 'mono' not in cell['className'].split(), (view_name, cell)
                # No en dash or bare hyphen standing in for an empty cell.
                assert cell['text'] not in ('–', '-', ''), (view_name, cell)

    # People: Directory order and Inactive from both use tabular body numerals; 0 is preserved, null is em dash.
    p_rows = out['people']['bodyRows']
    dir_order_0 = next(c for c in p_rows[0] if c['col'] == 'Directory order')
    dir_order_1 = next(c for c in p_rows[1] if c['col'] == 'Directory order')
    dir_order_2 = next(c for c in p_rows[2] if c['col'] == 'Directory order')
    inactive_0 = next(c for c in p_rows[0] if c['col'] == 'Inactive from')
    title_0 = next(c for c in p_rows[0] if c['col'] == 'Title')
    tags_0 = next(c for c in p_rows[0] if c['col'] == 'Tags')
    colour_0 = next(c for c in p_rows[0] if c['col'] == 'Colour')

    assert 'tabular' in dir_order_0['className'].split() and dir_order_0['text'] == '1000'
    assert 'tabular' in dir_order_1['className'].split() and dir_order_1['text'] == '—'
    assert 'tabular' in dir_order_2['className'].split() and dir_order_2['text'] == '0'
    assert 'tabular' in inactive_0['className'].split() and inactive_0['text'] == '—'
    assert title_0['text'] == '—' and tags_0['text'] == '—' and colour_0['text'] == '—'

    # Locations & Wishes numeric columns also use tabular body numerals and canonical em dash when empty.
    loc_cap = [next(c for c in r if c['col'] == 'Capacity') for r in out['locations']['bodyRows']]
    assert 'tabular' in loc_cap[0]['className'].split() and loc_cap[0]['text'] == '12'
    assert 'tabular' in loc_cap[1]['className'].split() and loc_cap[1]['text'] == '—'

    wish_pts = [next(c for c in r if c['col'] == 'Points') for r in out['wishes']['bodyRows']]
    assert 'tabular' in wish_pts[0]['className'].split() and wish_pts[0]['text'] == '5'
    assert 'tabular' in wish_pts[1]['className'].split() and wish_pts[1]['text'] == '—'

    # Bulk editor Table layout also keeps tabular body font (no mono) and canonical em dashes.
    table_cells = {c['col']: c for c in out['peopleTableNumericCells']}
    assert 'tabular' in table_cells['directory_order']['className'].split()
    assert 'mono' not in table_cells['directory_order']['className'].split()
    assert 'tabular' in table_cells['inactive_from']['className'].split()
    assert table_cells['inactive_from']['text'] == '—'
    assert table_cells['title']['text'] == '—'

    # Structured/blank recordText values all agree on the single em dash.
    assert out['recordBlank'] == ['—', '—', '—', '—', '—']


def test_bulk_editor_number_cell_keeps_invalid_text_and_explains_the_error(client_modules):
    """Only an intentional empty edit stages a clear. A correction stages the parsed number."""
    out = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'sheetMod': 'sheet.js'},
        r"""
bulkMod.setBulkContext({conditionFields: () => [], choices: () => undefined, permits: () => true, labelOf: (_, id) => id});
const row = {id: 'p1', revision: 1, display_name: 'Staff 01(test)', directory_order: 12};
const grid = sheetMod.sheetGrid({collection: 'people', table: 'number-error', rows: [row], columns: ['directory_order', 'title'], refresh: () => {}});
document.body.append(grid);
const numberCell = grid.querySelector('td[aria-colindex="2"]');
const key = (target, key) => target.dispatchEvent(Object.assign(new Event('keydown', {bubbles: true, cancelable: true}), {key}));
const changes = () => sheetMod.stagedItems('people').items.flatMap(row => row.changes);
numberCell.dispatchEvent(new Event('focusin', {bubbles: true}));
key(numberCell, 'Enter');
const input = grid.querySelector('.cellbar').querySelector('input');
out.mode = input.getAttribute('inputmode');
out.invalid = ['letters', '0x10', '1,2', '1.5', '  '].map(text => {
  input.value = text;
  key(input, 'Tab');
  return input.isConnected && document.activeElement === input && input.value === text && !changes().length;
});
out.error = document.querySelector('#toast-tray')?.textContent ?? '';
input.value = '1,234';
key(input, 'Enter');
out.corrected = changes();
key(numberCell, 'Enter');
const reopened = grid.querySelector('.cellbar').querySelector('input');
reopened.value = '';
key(reopened, 'Enter');
out.cleared = changes();
key(numberCell, 'ArrowRight');
key(document.activeElement, 'Enter');
const title = grid.querySelector('.cellbar').querySelector('input');
title.value = '  Staff  ';
key(title, 'Enter');
out.title = changes().find(c => c.field === 'title');
""",
    )
    assert out['invalid'] == [True] * 5, out
    assert out['mode'] == 'decimal'
    assert 'Directory order: enter a valid value.' in out['error'], out
    assert out['corrected'] == [{'field': 'directory_order', 'how': 'set', 'value': 1234}]
    assert out['cleared'] == [{'field': 'directory_order', 'how': 'clear'}]
    assert out['title'] == {'field': 'title', 'how': 'set', 'value': '  Staff  '}

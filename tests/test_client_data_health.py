"""Data health items render a compact count + title with people behind Show them (no inline name sentences).
Runs the real compiled setup_guide.js and table_view.js modules in Node against the shared fake DOM."""
import json
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM


def _run(client_modules, body):
    script = (PICKER_DOM
              + f"const CLIENT_DIR={json.dumps(str(client_modules))};const {{pathToFileURL}}=await import('node:url');"
                "const load=f=>import(pathToFileURL(CLIENT_DIR+'/'+f).href);"
              + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_data_health_renders_compact_count_and_title_with_people_behind_show_them(client_modules):
    got = _run(client_modules, r"""
const guide = await load('setup_guide.js');
const tableView = await load('table_view.js');

const unrankedPeople = [
  { id: 'p1', display_name: 'Staff Member 01', active: true, current_category_ids: [] },
  { id: 'p2', display_name: 'Staff Member 02', active: true, current_category_ids: [] },
  { id: 'p3', display_name: 'Staff Member 03', active: true, current_category_ids: [] },
  { id: 'p4', display_name: 'Staff Member 04', active: true, current_category_ids: [] },
];
const rankedEligible = { id: 'p5', display_name: 'Staff Member 05', active: true, current_category_ids: ['cat1'] };
const localCtx = {
  ...ctx,
  me: { organisation: { timezone: 'UTC' } },
  catalogues: {
    location_types: [{ id: 'lt1', active: true }],
    locations: [{ id: 'loc1', active: true }],
    services: [{ id: 'svc1', name: 'Clinic One', calendar_id: 'cal1', active: true }],
    operating_calendars: [{ id: 'cal1', active: true }],
    assignment_types: [{ id: 'at1', active: true }],
    categories: [{ id: 'cat1', name: 'Rank Alpha', active: true }],
    people: [...unrankedPeople, rankedEligible],
    eligibilities: [
      { person_id: 'p1', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false },
      { person_id: 'p2', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false },
      { person_id: 'p5', service_id: 'svc1', starts_on: '2020-01-01', ends_on: null, revoked: false },
    ],
    policies: [
      { id: 'pol1', name: 'Draft Rule 01', status: 'proposed' },
      { id: 'pol2', name: 'Draft Rule 02', status: 'proposed' },
    ],
  },
};
const clashes = [{ short_code: 'CON', ranks: [{ id: 'cat1', name: 'Rank Alpha' }, { id: 'cat2', name: 'Rank Beta' }] }];
const actions = [];
const open = {
  can: () => true,
  catalogue: kind => actions.push({ kind: 'catalogue', target: kind }),
  page: view => actions.push({ kind: 'page', target: view, filters: tableView.tableFilters(view) }),
};

const items = guide.dataHealth(localCtx, open, clashes);
const host = document.createElement('div');
document.body.append(host);
guide.setupGuidePage(host, guide.setupSteps(localCtx, open, 1), items);

const healthList = host.querySelector('.health-list');
const listItems = healthList ? healthList.children.filter(c => c.tagName === 'LI') : [];
const rows = listItems.map(li => {
  const strong = li.querySelector('strong')?.textContent || '';
  const smalls = [...li.querySelectorAll('small')].map(s => s.textContent);
  const btn = li.querySelector('button');
  const hasInlineStyle = [li, ...li.querySelectorAll('*')].some(node => Boolean(node.attrs?.style));
  return { strong, smalls, text: li.textContent, btnLabel: btn?.textContent || '', hasInlineStyle };
});

// Trigger every row's button and record the exact target + queued filters.
for (const li of listItems) {
  li.querySelector('button')?.click();
}

console.log(JSON.stringify({
  items: items.map(({ title, detail, count, fixLabel }) => ({ title, detail: detail ?? null, count, fixLabel })),
  rows,
  actions,
  failures,
}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert [i['title'] for i in got['items']] == [
        'People without a current rank',
        'People not eligible for any clinic',
        'Ranks sharing a short code',
        'Rules waiting for approval',
    ], got['items']

    by_title = {r['strong'].split(' · ', 1)[1]: r for r in got['rows']}

    # People without a current rank: crisp count + title, no inline person names or prose sentence.
    no_rank = by_title['People without a current rank']
    assert no_rank['strong'] == '4 · People without a current rank', no_rank
    assert no_rank['smalls'] == [], no_rank
    assert no_rank['btnLabel'] == 'Show them', no_rank
    assert no_rank['hasInlineStyle'] is False, no_rank
    for forbidden in ('Staff Member 01', 'Staff Member 02', 'Staff Member 03', 'Staff Member 04', 'today', 'required', 'more'):
        assert forbidden not in no_rank['text'], no_rank

    # People not eligible for any clinic: crisp count + title, no inline person names or prose sentence.
    no_clinic = by_title['People not eligible for any clinic']
    assert no_clinic['strong'] == '2 · People not eligible for any clinic', no_clinic
    assert no_clinic['smalls'] == [], no_clinic
    assert no_clinic['btnLabel'] == 'Show them', no_clinic
    assert no_clinic['hasInlineStyle'] is False, no_clinic
    for forbidden in ('Staff Member 03', 'Staff Member 04', 'today', 'add clinic eligibility'):
        assert forbidden not in no_clinic['text'], no_clinic

    # Ranks sharing a short code: compact count + title and clash fact only (no instruction prose).
    clashes_row = by_title['Ranks sharing a short code']
    assert clashes_row['strong'] == '1 · Ranks sharing a short code', clashes_row
    assert clashes_row['smalls'] == ['CON: Rank Alpha, Rank Beta'], clashes_row
    assert 'give each rank its own code' not in clashes_row['text'], clashes_row
    assert clashes_row['btnLabel'] == 'Open ranks', clashes_row
    assert clashes_row['hasInlineStyle'] is False, clashes_row

    # Rules waiting for approval: crisp count + title, no inline rule list or prose sentence.
    waiting_rules = by_title['Rules waiting for approval']
    assert waiting_rules['strong'] == '2 · Rules waiting for approval', waiting_rules
    assert waiting_rules['smalls'] == [], waiting_rules
    assert waiting_rules['btnLabel'] == 'Review rules', waiting_rules
    assert waiting_rules['hasInlineStyle'] is False, waiting_rules
    for forbidden in ('Draft Rule 01', 'Draft Rule 02', 'they do not apply'):
        assert forbidden not in waiting_rules['text'], waiting_rules

    # Clicking Show them / Open ranks / Review rules opens each destination with the exact People filters.
    assert got['actions'] == [
        {'kind': 'page', 'target': 'people', 'filters': {'rank': ['No current rank'], 'status': ['Active']}},
        {'kind': 'page', 'target': 'people', 'filters': {'services': ['No current eligibility'], 'status': ['Active']}},
        {'kind': 'catalogue', 'target': 'categories'},
        {'kind': 'page', 'target': 'rules', 'filters': {}},
    ], got['actions']


def test_data_health_non_admin_rank_clash_keeps_compact_fallback_without_button(client_modules):
    got = _run(client_modules, r"""
const guide = await load('setup_guide.js');
const localCtx = {
  ...ctx,
  me: { organisation: { timezone: 'UTC' } },
  catalogues: { categories: [{ id: 'cat1', active: true }] },
};
const open = { can: () => false, catalogue() {}, page() {} };
const items = guide.dataHealth(localCtx, open, [
  { short_code: 'DUP', ranks: [{ id: 'cat1', name: 'Rank Alpha' }, { id: 'cat2', name: 'Rank Beta' }] },
]);
const host = document.createElement('div');
document.body.append(host);
guide.setupGuidePage(host, guide.setupSteps(localCtx, open, 0), items);
const healthList = host.querySelector('.health-list');
const li = healthList ? healthList.children.find(c => c.tagName === 'LI') : null;
console.log(JSON.stringify({
  strong: li?.querySelector('strong')?.textContent || '',
  smalls: [...(li?.querySelectorAll('small') || [])].map(s => s.textContent),
  hasButton: Boolean(li?.querySelector('button')),
  failures,
}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['strong'] == '1 · Ranks sharing a short code', got
    assert got['smalls'] == ['DUP: Rank Alpha, Rank Beta', 'An admin fixes this'], got
    assert got['hasButton'] is False, got

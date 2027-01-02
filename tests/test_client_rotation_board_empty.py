"""Compiled client unit tests (Node, no browser) verifying that the Rotation board hides its timeline toolbar when the
department has no active programmes, while keeping the full toolbar whenever programmes exist (including empty windows
and zero-match searches) or for a trainee's own board.
Check drag eligibility when filtering the board to a single trainee."""
import json
import subprocess

import pytest

from .test_client_menu_keep import SELECTORS
from .test_client_toast_save import FAKE_DOM


@pytest.fixture(scope='module')
def board_scenarios(client_modules):
    board_url = (client_modules / 'rotation_board.js').as_uri()
    script = FAKE_DOM + SELECTORS + f"""
for (const k of ['HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLFormElement', 'HTMLFieldSetElement']) {{
  globalThis[k] ??= class {{ checkValidity() {{ return true; }} }};
}}
const store = new Map();
globalThis.localStorage = {{
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
  clear: () => store.clear(),
}};
globalThis.CSS = {{ escape: s => String(s).replace(/([^a-zA-Z0-9_-])/g, '\\\\$1') }};
globalThis.scrollX = 0;
globalThis.scrollY = 0;
globalThis.IntersectionObserver = class {{ observe() {{}} unobserve() {{}} disconnect() {{}} }};
N.prototype.scrollIntoView = function() {{}};
N.prototype.scrollTop = 0;
N.prototype.offsetHeight = 40;
N.prototype.clientHeight = 700;
N.prototype.clientWidth = 1200;
N.prototype.offsetWidth = 1200;
globalThis.getComputedStyle = () => ({{ overflowX: 'visible', getPropertyValue: () => '' }});
Object.defineProperty(N.prototype, 'placeholder', {{
  get() {{ return this.getAttribute('placeholder') || ''; }},
  set(v) {{ this.setAttribute('placeholder', String(v)); }},
}});
Object.defineProperty(N.prototype, 'value', {{
  get() {{ return this._val ?? this.getAttribute('value') ?? ''; }},
  set(v) {{ this._val = String(v); }},
}});

const fetched = [];
let nextBoard = null;
globalThis.fetch = async (url) => {{
  const path = String(url);
  fetched.push(path);
  if (path.startsWith('/api/rotation-board')) {{
    return new Response(JSON.stringify(nextBoard), {{ status: 200, headers: {{ 'Content-Type': 'application/json' }} }});
  }}
  if (path.startsWith('/api/table-views')) {{
    return new Response(JSON.stringify({{ views: [] }}), {{ status: 200, headers: {{ 'Content-Type': 'application/json' }} }});
  }}
  return new Response(JSON.stringify({{}}), {{ status: 200, headers: {{ 'Content-Type': 'application/json' }} }});
}};

const {{ rotationBoard }} = await import({json.dumps(board_url)});

const emptyBoard = (overrides = {{}}) => ({{
  start: '2026-10-01',
  end: '2027-10-01',
  people: [],
  memberships: [],
  rotations: [],
  leave: [],
  changes: [],
  names: {{ programmes: {{}}, cohorts: {{}}, rotation_types: {{}}, services: {{}} }},
  choices: {{ rotation_types: {{}}, services: {{}} }},
  can_plan: true,
  can_enrol: true,
  can_note: false,
  reference_leave_conflicts: [],
  ...overrides,
}});

const makeCtx = (catalogues = {{}}, overrides = {{}}) => ({{
  catalogues: {{ programmes: [], people: [], cohorts: [], rotation_templates: [], ...catalogues }},
  me: {{ identity_id: 'id-1', person_id: 'p-self', roles: ['coordinator'], department: {{ id: 'd-1', name: 'Fictional dept' }} }},
  permits: () => true,
  refresh: async () => {{}},
  navigate: () => {{}},
  ...overrides,
}});

const inspect = (host) => {{
  const buttons = host.querySelectorAll('button').map(b => ({{
    text: b.textContent.trim(),
    aria: b.getAttribute('aria-label') || '',
    disabled: b.getAttribute('aria-disabled') || '',
    opens: b.getAttribute('aria-haspopup') || '',
    cls: b.className,
  }}));
  const inputs = host.querySelectorAll('input').map(i => ({{
    aria: i.getAttribute('aria-label') || '',
    placeholder: i.getAttribute('placeholder') || '',
  }}));
  const emptyNode = host.querySelector('.empty-state');
  const heading = emptyNode?.all().find(n => n.tagName === 'H2')?.textContent?.trim() || '';
  const emptyText = emptyNode?.textContent?.trim() || '';
  const has = (label) => buttons.some(b => b.text.includes(label) || b.aria.includes(label))
    || inputs.some(i => i.aria.includes(label) || i.placeholder.includes(label));
  return {{
    toolbarCount: host.querySelectorAll('.dt-toolbar').length,
    periodNavCount: host.querySelectorAll('.rb-nav').length,
    emptyHeading: heading,
    emptyText,
    buttons,
    controls: {{
      savedViews: has('Saved views'),
      searchTrainees: has('Search trainees'),
      filter: has('Filter'),
      group: has('Group'),
      sort: has('Sort'),
      viewSettings: has('View settings'),
      planRotations: has('Plan rotations'),
      moreActions: has('More rotation actions'),
      newProgramme: buttons.some(b => b.text === 'New programme'),
      addMembers: buttons.some(b => b.text === 'Add programme members'),
      requestLeave: buttons.some(b => b.text === 'Request leave'),
    }},
    rowCount: host.querySelectorAll('.tl-row').length,
    tableViewFetches: fetched.filter(p => p.startsWith('/api/table-views')).length,
  }};
}};

async function mount(board, catalogues, {{ mine = false }} = {{}}) {{
  fetched.length = 0;
  nextBoard = board;
  const host = document.createElement('div');
  body.replaceChildren(host);
  await rotationBoard(host, {{ ctx: makeCtx(catalogues), zone: 'UTC', mine }});
  await frames();
  return {{ host, snap: inspect(host) }};
}}

const out = {{}};

// 1. Editor with zero programmes and zero department people.
out.editorZeroPeople = (await mount(emptyBoard({{ can_plan: true }}), {{ programmes: [], people: [] }})).snap;

// 2. Editor with zero programmes while department people exist (and only an inactive programme exists).
out.editorWithDeptPeopleAndRetiredProgramme = (await mount(
  emptyBoard({{ can_plan: true }}),
  {{
    programmes: [{{ id: 'prog-old', name: 'Retired programme', active: false }}],
    people: [{{ id: 'p-1', display_name: 'Fictional Person A', active: true }}],
  }},
)).snap;

// 3. Read-only viewer (can_plan=false) with zero programmes.
out.readOnlyZeroProgrammes = (await mount(emptyBoard({{ can_plan: false, can_enrol: false }}), {{ programmes: [] }})).snap;

// 4. Programme exists, zero trainees in the current window (editor + read-only).
const activeProgramme = [{{ id: 'prog-1', name: 'Fictional programme', active: true }}];
out.programmeNoTraineesEditor = (await mount(emptyBoard({{ can_plan: true }}), {{ programmes: activeProgramme }})).snap;
out.programmeNoTraineesReadOnly = (await mount(emptyBoard({{ can_plan: false, can_enrol: false }}), {{ programmes: activeProgramme }})).snap;

// 5. Programme exists with trainees, then filtered to zero matching rows via Search trainees.
const populatedBoard = emptyBoard({{
  can_plan: true,
  people: [
    {{ id: 'p-1', display_name: 'Fictional Trainee One', short_code: 'T1', notes: 0 }},
    {{ id: 'p-2', display_name: 'Fictional Trainee Two', short_code: 'T2', notes: 0 }},
  ],
  memberships: [
    {{ id: 'm-1', person_id: 'p-1', programme_id: 'prog-1', starts_on: '2026-07-01', ends_on: '2027-07-01', external: false }},
    {{ id: 'm-2', person_id: 'p-2', programme_id: 'prog-1', starts_on: '2026-07-01', ends_on: '2027-07-01', external: false }},
  ],
  names: {{ programmes: {{ 'prog-1': 'Fictional programme' }}, cohorts: {{}}, rotation_types: {{}}, services: {{}} }},
}});
const pop = await mount(populatedBoard, {{ programmes: activeProgramme }});
out.populated = pop.snap;

// Filter to zero rows via search input and Enter.
const searchBox = pop.host.querySelector('.dt-search');
searchBox.value = 'NoSuchTrainee';
searchBox.dispatchEvent(new Event('input'));
const enter = new Event('keydown');
enter.key = 'Enter';
searchBox.dispatchEvent(enter);
await frames();
out.filteredZero = inspect(pop.host);

// Click "Show all" in the toolbar's filtered strip to confirm recovery works.
const showAll = pop.host.querySelectorAll('button').find(b => b.textContent.trim() === 'Show all');
out.hasShowAll = !!showAll;
if (showAll) {{
  showAll.click();
  await frames();
}}
out.afterShowAll = inspect(pop.host);

// 6. Trainee own board (mine=true) with zero rotations keeps period switcher and Request leave.
out.traineeOwnEmpty = (await mount(emptyBoard({{ can_plan: false, can_enrol: false }}), {{ programmes: [] }}, {{ mine: true }})).snap;

// 7. A search left on the board, then a sign-out: the next person on this device sees every trainee.
const left = await mount(populatedBoard, {{ programmes: activeProgramme }});
const again = left.host.querySelector('.dt-search');
again.value = 'NoSuchTrainee';
again.dispatchEvent(new Event('input'));
const enterAgain = new Event('keydown');
enterAgain.key = 'Enter';
again.dispatchEvent(enterAgain);
await frames();
out.searchedBeforeSignOut = inspect(left.host);
const api = await import({json.dumps((client_modules / 'api.js').as_uri())});
api.clearSessionState();
out.nextPerson = (await mount(populatedBoard, {{ programmes: activeProgramme }})).snap;

// 8. Repainting one trainee must not read another trainee's rotation ID.
const {{ mock }} = await import('node:test');
mock.timers.enable({{ apis: ['Date'], now: Date.UTC(2026, 9, 1) }});
const dates = {{ starts_on: '2026-10-01', ends_on: '2026-11-01' }};
const mounting = mount({{
  ...populatedBoard,
  rotations: populatedBoard.people.map(p =>
    ({{ ...dates, id: 'rot-' + p.id, person_id: p.id }})),
  changes: [{{ id: 'c', person_id: 'p-2', rotation_id: 'rot-p-2', proposed: dates }}],
  leave: [{{ ...dates, person_id: 'p-2', kind: 'leave', label: 'Leave',
    stage: 'approved' }}],
}}, {{ programmes: activeProgramme }});
// Join the board's in-flight read to count ID accesses on the actual decoded record.
const path = fetched.find(p => p.startsWith('/api/rotation-board'));
const [other] = (await api.get(path)).rotations;
let reads = 0;
const id = other.id;
Object.defineProperty(other, 'id', {{ get() {{ reads++; return id; }} }});
const {{ host }} = await mounting;
out.initialReads = reads;
reads = 0;
const filter = host.querySelector('.dt-search');
filter.value = 'Two';
filter.dispatchEvent(new Event('input'));
filter.dispatchEvent(Object.assign(new Event('keydown'), {{ key: 'Enter' }}));
await frames();
out.bars = Object.fromEntries(host.querySelectorAll('.tl-bar[data-bar]').map(b =>
  [b.getAttribute('data-bar'), b.classList.contains('movable')]));
out.hiddenReads = reads;

console.log(JSON.stringify(out));
process.exit(0);
"""
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_empty_rotation_board_hides_toolbar_until_a_programme_exists(board_scenarios):
    got = board_scenarios

    for key in ('editorZeroPeople', 'editorWithDeptPeopleAndRetiredProgramme'):
        snap = got[key]
        assert snap['toolbarCount'] == 0, (key, snap)
        assert snap['periodNavCount'] == 0, (key, snap)
        assert snap['tableViewFetches'] == 0, (key, snap)
        assert snap['emptyHeading'] == 'No programmes yet', (key, snap)
        assert snap['controls'] == {
            'savedViews': False,
            'searchTrainees': False,
            'filter': False,
            'group': False,
            'sort': False,
            'viewSettings': False,
            'planRotations': False,
            'moreActions': False,
            'newProgramme': True,
            'addMembers': False,
            'requestLeave': False,
        }, (key, snap)
        assert [b['text'] for b in snap['buttons']] == ['New programme'], (key, snap)

    ro = got['readOnlyZeroProgrammes']
    assert ro['toolbarCount'] == 0
    assert ro['periodNavCount'] == 0
    assert ro['tableViewFetches'] == 0
    assert ro['emptyHeading'] == 'No programmes yet'
    assert ro['controls']['newProgramme'] is False
    assert ro['buttons'] == []

    # Once a programme exists with zero trainees in the window, the full toolbar renders.
    prog_ed = got['programmeNoTraineesEditor']
    assert prog_ed['toolbarCount'] == 1
    assert prog_ed['periodNavCount'] == 1
    assert prog_ed['emptyHeading'].startswith('No trainees in ')
    assert prog_ed['controls']['savedViews'] is True
    assert prog_ed['controls']['searchTrainees'] is True
    assert prog_ed['controls']['filter'] is True
    assert prog_ed['controls']['group'] is True
    assert prog_ed['controls']['sort'] is True
    assert prog_ed['controls']['viewSettings'] is True
    assert prog_ed['controls']['planRotations'] is True
    assert prog_ed['controls']['moreActions'] is True
    assert prog_ed['controls']['addMembers'] is True
    assert prog_ed['controls']['newProgramme'] is False
    plan_btn = next(b for b in prog_ed['buttons'] if b['text'] == 'Plan rotations')
    # Without trainees it opens nothing: it says why.
    assert (plan_btn['disabled'], plan_btn['opens']) == ('true', '')

    prog_ro = got['programmeNoTraineesReadOnly']
    assert prog_ro['toolbarCount'] == 1
    assert prog_ro['emptyHeading'].startswith('No trainees in ')
    assert prog_ro['controls']['addMembers'] is False
    assert prog_ro['controls']['planRotations'] is False

    # Programmes with trainees: toolbar renders both with rows and when filtered to zero rows.
    pop = got['populated']
    assert pop['toolbarCount'] == 1
    assert pop['rowCount'] == 2
    plan_btn = next(b for b in pop['buttons'] if b['text'] == 'Plan rotations')
    assert (plan_btn['disabled'], plan_btn['opens']) == ('', 'dialog')

    zero = got['filteredZero']
    assert zero['toolbarCount'] == 1
    assert zero['periodNavCount'] == 1
    assert zero['rowCount'] == 0
    assert zero['emptyHeading'] == 'No one matches'
    assert zero['controls']['searchTrainees'] is True
    assert zero['controls']['filter'] is True
    assert zero['controls']['savedViews'] is True
    assert got['hasShowAll'] is True
    assert got['afterShowAll']['rowCount'] == 2

    # Trainee's own empty board keeps period navigation and Request leave.
    mine = got['traineeOwnEmpty']
    assert mine['toolbarCount'] == 1
    assert mine['periodNavCount'] == 1
    assert mine['emptyHeading'] == 'No rotations in these months'
    assert mine['controls']['requestLeave'] is True
    assert mine['controls']['newProgramme'] is False


def test_a_sign_out_forgets_the_board_of_the_person_who_left(board_scenarios):
    got = board_scenarios
    assert got['searchedBeforeSignOut']['emptyHeading'] == 'No one matches'
    assert got['nextPerson']['emptyHeading'] == ''


def test_drag_handles_only_check_rotations_of_the_drawn_trainee(board_scenarios):
    got = board_scenarios
    assert got['bars'] == {
        'rot-p-2': True,
        'change:c': False,
        'leave:p-2:0': False,
        'plan:p-2:2026-11-01': False,
    }
    assert got['initialReads'] > 0
    assert got['hiddenReads'] == 0

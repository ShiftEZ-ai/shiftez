"""Compiled client unit tests (Node, no browser) for Insights default period alignment,
Exports personal calendar picker initial state, and concise Workload/Exports empty states."""
import json
from pathlib import Path
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'apps/web/src'


def run_node(client_modules, body):
    script = (
        PICKER_DOM
        + f"const MODS={json.dumps(str(client_modules))};const {{pathToFileURL}}=await import('node:url');"
          "const load=f=>import(pathToFileURL(MODS+'/'+f).href);"
        + body
    )
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_default_insights_publication_picks_current_period_over_future_test_rota(client_modules):
    rows = [
        {'id': 'future-test', 'name': 'Future test rota', 'sequence': 6, 'starts_on': '2027-03-01', 'ends_on': '2027-04-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'dec-v2', 'name': 'December rota', 'sequence': 5, 'starts_on': '2026-12-01', 'ends_on': '2027-01-01', 'effective_until': None, 'current': True, 'supersedes_id': 'dec-v1'},
        {'id': 'dec-v1', 'name': 'December rota', 'sequence': 4, 'starts_on': '2026-12-01', 'ends_on': '2027-01-01', 'effective_until': None, 'current': False, 'supersedes_id': None},
        {'id': 'nov-v1', 'name': 'November rota', 'sequence': 3, 'starts_on': '2026-11-01', 'ends_on': '2026-12-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
        {'id': 'oct-v1', 'name': 'October rota', 'sequence': 2, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'effective_until': None, 'current': True, 'supersedes_id': None},
    ]
    got = run_node(client_modules, f"""
const pv = await load('published_versions.js');
const input = {json.dumps(rows)};
const snap = JSON.stringify(input);

// 1. Today in December: picks December current version, never the newer-sequence future test rota.
const decOrder = pv.orderInsightsPublications(input, {{today: '2026-12-15', month: '2026-12', period: ['2026-01-01', '2027-02-01']}});

// 2. Today before current month's start (Oct 3): picks October (current month), not November or March 2027.
const octStart = pv.defaultInsightsPublication(input, {{today: '2026-10-03', month: '2026-10', period: ['2025-11-01', '2026-12-01']}});

// 3. No rota covers today/current month (Dec), only past inside Insights period (Nov) + far-future test rota (Mar 2027):
//    prefers the active rota inside the Insights period rather than jumping to the far-future test rota.
const noCurrentMonth = input.filter(p => !p.id.startsWith('dec-'));
const inPeriodFallback = pv.defaultInsightsPublication(noCurrentMonth, {{today: '2026-12-15', month: '2026-12', period: ['2026-01-01', '2027-02-01']}});

// 4. Only future rotas exist: falls back cleanly to the closest upcoming rota.
const onlyFuture = [
  {{id: 'far', name: 'Far future rota', sequence: 9, starts_on: '2027-06-01', ends_on: '2027-07-01', current: true}},
  {{id: 'near', name: 'Next month rota', sequence: 8, starts_on: '2027-01-01', ends_on: '2027-02-01', current: true}},
];
const closestFuture = pv.defaultInsightsPublication(onlyFuture, {{today: '2026-12-15', month: '2026-12'}});

// 5. Empty list returns null cleanly.
const emptyDefault = pv.defaultInsightsPublication([], {{today: '2026-12-15'}});

console.log(JSON.stringify({{
  unchanged: JSON.stringify(input) === snap,
  decIds: decOrder.map(p => p.id),
  octStartId: octStart?.id,
  inPeriodFallbackId: inPeriodFallback?.id,
  closestFutureId: closestFuture?.id,
  emptyDefault,
}}));
process.exit(0);
""")
    assert got['unchanged'] is True
    assert got['decIds'][0] == 'dec-v2'
    assert got['decIds'][1] == 'dec-v1'
    assert got['octStartId'] == 'oct-v1'
    assert got['inPeriodFallbackId'] == 'nov-v1'
    assert got['closestFutureId'] == 'near'
    assert got['emptyDefault'] is None


def test_insights_period_alignment_across_fairness_workload_and_exports(client_modules):
    rows = [
        {'id': 'future-test', 'name': 'Future test rota', 'sequence': 4, 'starts_on': '2027-03-01', 'ends_on': '2027-04-01', 'current': True},
        {'id': 'nov-rota', 'name': 'November rota', 'sequence': 3, 'starts_on': '2026-11-01', 'ends_on': '2026-12-01', 'current': True},
        {'id': 'oct-rota', 'name': 'October rota', 'sequence': 2, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'current': True},
        {'id': 'aug-rota', 'name': 'August rota', 'sequence': 1, 'starts_on': '2026-08-01', 'ends_on': '2026-09-01', 'current': True},
    ]
    got = run_node(client_modules, f"""
const fx = await load('fairness.js');
const pv = await load('published_versions.js');
const rows = {json.dumps(rows)};
const today = '2026-10-15';

// Fresh state: Fairness and Workload/Exports align on department today's month (October).
fx.resetFairness();
const initialPeriod = fx.insightsPeriod(today, null);
const initialPub = pv.defaultInsightsPublication(rows, {{today, ...initialPeriod}});

// Focus rota from Schedule aligns all tabs when no explicit month was picked yet.
const focusPeriod = fx.insightsPeriod(today, '2026-11-01');
const focusPub = pv.defaultInsightsPublication(rows, {{today, ...focusPeriod}});

// Picking a version on Workload/Exports updates Fairness's month via setInsightsMonth.
fx.setInsightsMonth('2026-11');
const syncedPeriod = fx.insightsPeriod(today, null);
const syncedPub = pv.defaultInsightsPublication(rows, {{today, ...syncedPeriod}});

// Explicit custom period chosen in Fairness (without a month) aligns Workload/Exports to that window.
const customPub = pv.defaultInsightsPublication(rows, {{
  today,
  month: '2026-10',
  explicitMonth: false,
  period: ['2026-08-01', '2026-09-01'],
  explicitPeriod: true,
}});

// Sign-out reset restores default current-month alignment.
fx.resetFairness();
const afterReset = fx.insightsPeriod(today, null);

console.log(JSON.stringify({{
  initialMonth: initialPeriod.month,
  initialPubId: initialPub?.id,
  focusMonth: focusPeriod.month,
  focusPubId: focusPub?.id,
  syncedMonth: syncedPeriod.month,
  syncedExplicit: syncedPeriod.explicitMonth,
  syncedPubId: syncedPub?.id,
  customPubId: customPub?.id,
  resetMonth: afterReset.month,
  resetExplicit: afterReset.explicitMonth,
}}));
process.exit(0);
""")
    assert got == {
        'initialMonth': '2026-10',
        'initialPubId': 'oct-rota',
        'focusMonth': '2026-11',
        'focusPubId': 'nov-rota',
        'syncedMonth': '2026-11',
        'syncedExplicit': True,
        'syncedPubId': 'nov-rota',
        'customPubId': 'aug-rota',
        'resetMonth': '2026-10',
        'resetExplicit': False,
    }


def test_exports_calendar_person_picker_starts_empty_and_preserves_staff_self_view(client_modules):
    got = run_node(client_modules, """
const fx = await load('fairness.js');
const downloads = [];
const onDownload = (href, file) => downloads.push({href, file});

// 1. Multi-person version where the signed-in planner IS in the list: still starts on "Choose a person" (never preselected).
const multiRow = fx.personalCalendarExportRow({
  full: true,
  base: '/api/reports/pub-1',
  selfPersonId: 'person-self',
  people: [
    {value: 'person-self', label: 'Staff 01(test)'},
    {value: 'person-other', label: 'Staff 02(test)'},
  ],
  onDownload,
});
const multiSelect = multiRow.querySelector('select');
const multiPlaceholder = multiSelect.querySelector('option[value=""]');
const multiBtn = multiRow.querySelector('button');
const multiInitial = {
  value: multiSelect.value,
  placeholder: multiPlaceholder?.textContent || '',
  disabled: Boolean(multiBtn.disabled),
  describedBy: multiBtn.getAttribute('aria-describedby') || '',
  whyText: multiRow.querySelector('.sr-only')?.textContent || '',
};
// Triggering click before choosing a person must not download.
multiBtn.click();
const downloadsBeforePick = downloads.length;

// Explicit selection enables Download, clears aria-describedby, and downloads that person's calendar.
multiSelect.value = 'person-other';
multiSelect.dispatchEvent(new Event('change'));
const multiAfterPick = {
  disabled: Boolean(multiBtn.disabled),
  describedBy: multiBtn.getAttribute('aria-describedby') || '',
  whyText: multiRow.querySelector('.sr-only')?.textContent || '',
};
multiBtn.click();

// 2. Single-person version: still starts on "Choose a person" (never auto-selects the sole person).
const singleRow = fx.personalCalendarExportRow({
  full: true,
  base: '/api/reports/pub-2',
  selfPersonId: 'person-only',
  people: [{value: 'person-only', label: 'Staff 01(test)'}],
  onDownload,
});
const singleSelect = singleRow.querySelector('select');
const singlePlaceholder = singleSelect.querySelector('option[value=""]');
const singleBtn = singleRow.querySelector('button');
const singleInitial = {
  value: singleSelect.value,
  placeholder: singlePlaceholder?.textContent || '',
  disabled: Boolean(singleBtn.disabled),
};

// 3. Staff self-view (full=false): no person picker, enabled Download for own person_id.
const staffRow = fx.personalCalendarExportRow({
  full: false,
  base: '/api/reports/pub-1',
  selfPersonId: 'person-staff',
  people: null,
  onDownload,
});
const staffBtn = staffRow.querySelector('button');
staffBtn.click();

// 4. Empty-people version: no person picker, disabled Download, concise one-sentence empty text with next step.
const emptyRow = fx.personalCalendarExportRow({
  full: true,
  base: '/api/reports/pub-3',
  selfPersonId: 'person-self',
  people: [],
  onDownload,
});

console.log(JSON.stringify({
  multiInitial,
  downloadsBeforePick,
  multiAfterPick,
  singleInitial,
  staffHasSelect: Boolean(staffRow.querySelector('select')),
  staffDisabled: Boolean(staffBtn.disabled),
  emptyHasSelect: Boolean(emptyRow.querySelector('select')),
  emptyDisabled: Boolean(emptyRow.querySelector('button').disabled),
  emptyText: emptyRow.querySelector('small')?.textContent || '',
  downloads,
}));
process.exit(0);
""")
    assert got['multiInitial']['value'] == ''
    assert got['multiInitial']['placeholder'] == 'Choose a person'
    assert got['multiInitial']['disabled'] is True
    assert got['multiInitial']['describedBy'] != ''
    assert got['multiInitial']['whyText'] == 'Choose a person to download.'
    assert got['downloadsBeforePick'] == 0
    assert got['multiAfterPick'] == {'disabled': False, 'describedBy': '', 'whyText': ''}
    assert got['singleInitial'] == {'value': '', 'placeholder': 'Choose a person', 'disabled': True}
    assert got['staffHasSelect'] is False
    assert got['staffDisabled'] is False
    assert got['emptyHasSelect'] is False
    assert got['emptyDisabled'] is True
    assert 'No people in this version' in got['emptyText'] and 'choose another version' in got['emptyText']
    assert got['downloads'] == [
        {'href': '/api/reports/pub-1?format=ics&person_id=person-other', 'file': 'personal-rota.ics'},
        {'href': '/api/reports/pub-1?format=ics&person_id=person-staff', 'file': 'personal-rota.ics'},
    ]


def test_workload_and_exports_empty_states_are_one_sentence_with_next_step(client_modules):
    got = run_node(client_modules, """
const fx = await load('fairness.js');
const d = await load('dom.js');
const np = fx.nothingPublished(d.button('Open Schedule', () => {}, 'secondary'));
const walk = n => [n, ...(n.children || []).flatMap(walk)];
const nodes = walk(np);
console.log(JSON.stringify({
  nothingHeading: nodes.find(n => n.tagName === 'H2')?.textContent || '',
  nothingBody: nodes.find(n => n.tagName === 'P')?.textContent || '',
  nothingAction: nodes.find(n => n.tagName === 'BUTTON')?.textContent || '',
  workloadPlanner: fx.workloadEmptyLine(true),
  workloadReadOnly: fx.workloadEmptyLine(false),
  exportsNoPeople: fx.EXPORTS_NO_PEOPLE_LINE,
  exportsUnlinked: fx.EXPORTS_UNLINKED_LINE,
}));
process.exit(0);
""")
    assert got['nothingHeading'] == 'Nothing published yet'
    assert got['nothingAction'] == 'Open Schedule'
    for line in (got['nothingBody'], got['workloadPlanner'], got['workloadReadOnly'], got['exportsNoPeople'], got['exportsUnlinked']):
        # Each empty-state body is one concise sentence ending in a single period.
        assert line.endswith('.') and line.count('.') == 1, line
    assert 'choose another version' in got['workloadPlanner'] and 'Schedule' in got['workloadPlanner']
    assert 'choose another version' in got['workloadReadOnly']
    assert 'No people in this version' in got['exportsNoPeople'] and 'choose another version' in got['exportsNoPeople']
    assert 'Link your account' in got['exportsUnlinked']


def test_app_wires_insights_period_alignment_and_export_picker():
    app = (WEB / 'app.ts').read_text(encoding='utf-8')
    source_block = app[app.index('async function publicationSource('):app.index('const breakdownSelect=')]
    exports_block = app[app.index('async function exportsPage('):app.index('/** Subscribe once:')]
    insights_tab = app[app.index('insights:t=>pageTabs('):app.index('rules:async t=>{')]
    assert 'orderInsightsPublications(' in source_block
    assert 'insightsPublicationContext()' in source_block
    assert 'setInsightsMonth(' in source_block
    assert 'pubs[0]' not in source_block
    assert 'personalCalendarExportRow(' in exports_block
    assert 'me?.person_id)?me!.person_id!' not in exports_block
    assert 'onPeriodChange:' in insights_tab

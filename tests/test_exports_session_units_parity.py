"""Exports & session_units parity across HTML print, CSV/XLSX, Staff View, and non-exact edit deltas.
Synthetic names and fixtures only."""
import csv
import io
import json
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from packages.domain import reports, schedule_export as files
from .test_client_schedule_print import PRINT_DOM
from .test_schedule_export import csv_rows, download, draft_source, published_source, workbook_rows

ROOT = Path(__file__).resolve().parents[1]


def _run_node(client_modules: Path, body: str, payload=None):
    script = (
        PRINT_DOM
        + f"\nconst sp = await import({json.dumps((client_modules / 'schedule_print.js').as_uri())});"
        + f"\nconst se = await import({json.dumps((client_modules / 'schedule_export.js').as_uri())});"
        + f"\nconst sc = await import({json.dumps((client_modules / 'schedule.js').as_uri())});"
        + f"\nconst ed = await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + f"\nconst dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        + "\nconst input = JSON.parse(process.argv[1]);"
        + f"\nconst out = (() => {{{body}}})();"
        + "\nconsole.log(JSON.stringify(out));"
    )
    proc = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(proc.stdout)


P1 = '00000000-0000-4000-8000-000000000001'
P2 = '00000000-0000-4000-8000-000000000002'


def _multi_unit_snapshot():
    return {
        'metric_version': reports.METRIC_VERSION,
        'timezone': 'UTC',
        'week_start': 0,
        'input_revision': 1,
        'availability_revision': 1,
        'overtime_offered_intervals': {},
        'workspace': {
            'id': 'ws-units',
            'name': 'Synthetic Units Rota',
            'starts_on': '2026-10-05',
            'ends_on': '2026-10-12',
            'status': 'published',
        },
        'people': {
            P1: {'id': P1, 'display_name': 'Synthetic Clinician Alpha'},
            P2: {'id': P2, 'display_name': 'Synthetic Clinician Beta'},
        },
        'services': {'svc1': {'name': 'Synthetic Outpatient'}},
        'locations': {'loc1': {'name': 'Synthetic Wing 1'}},
        'shifts': [
            {
                'id': 'sh-double',
                'assignment_type_id': 'dt-double',
                'type_snapshot': {
                    'name': 'Double Session',
                    'definition': {'session_units': 2.0, 'session_unit_basis': 'fixed', 'fields': []},
                },
                'location_id': 'loc1',
                'service_ids': ['svc1'],
                'start': '2026-10-05T08:00:00+00:00',
                'end': '2026-10-05T16:00:00+00:00',
                'attributes': {},
                'participants': [
                    {
                        'id': 'a1', 'person_id': P1,
                        'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T16:00:00+00:00',
                        'overtime': False, 'participation': 'staff', 'team_lead': False,
                    },
                ],
            },
            {
                'id': 'sh-prop',
                'assignment_type_id': 'dt-prop',
                'type_snapshot': {
                    'name': 'Proportional Session',
                    'definition': {'session_units': 1.5, 'session_unit_basis': 'proportional', 'fields': []},
                },
                'location_id': 'loc1',
                'service_ids': ['svc1'],
                'start': '2026-10-06T08:00:00+00:00',
                'end': '2026-10-06T12:00:00+00:00',
                'attributes': {},
                'participants': [
                    {
                        'id': 'a2', 'person_id': P1,
                        'start': '2026-10-06T08:00:00+00:00', 'end': '2026-10-06T12:00:00+00:00',
                        'segments': [
                            {'start': '2026-10-06T08:00:00+00:00', 'end': '2026-10-06T09:00:00+00:00'},
                            {'start': '2026-10-06T11:00:00+00:00', 'end': '2026-10-06T12:00:00+00:00'},
                        ],
                        'overtime': False, 'participation': 'staff', 'team_lead': False,
                    },
                    {
                        'id': 'a3', 'person_id': P2,
                        'start': '2026-10-06T08:00:00+00:00', 'end': '2026-10-06T12:00:00+00:00',
                        'overtime': False, 'participation': 'staff', 'team_lead': False,
                    },
                ],
            },
        ],
    }


def test_server_html_print_shows_per_duty_session_units_and_person_summary():
    snapshot = _multi_unit_snapshot()
    html = reports.schedule_print(snapshot, 1, True, layout='week', stylesheet_url='/assets/print.css')
    assert 'style=' not in html
    assert '<th scope="col">Session units</th>' in html
    # Duty table rows format 2.0 as "2" (never "2.0") and 1.5 as "1.5".
    assert '<td>Double Session</td><td>2</td>' in html
    assert '<td>Proportional Session</td><td>1.5</td>' in html
    assert '>2.0<' not in html
    # Session units summary section matches reports.workload() totals: P1 = 2 + 0.75 = 2.75, P2 = 1.5.
    assert '<section class="print-units" aria-label="Session units summary">' in html
    assert '<h2>Session units summary</h2>' in html
    workload_by_person = {r['person_id']: r['session_units'] for r in reports.workload(snapshot)['rows']}
    assert workload_by_person == {P1: 2.75, P2: 1.5}
    assert html.count('<tbody>') == 1
    assert '<ul class="print-units-list">' in html
    assert '<li><strong>Synthetic Clinician Alpha</strong> — 2 duties · 2.75 units</li>' in html
    assert '<li><strong>Synthetic Clinician Beta</strong> — 1 duty · 1.5 units</li>' in html


def test_assignments_csv_includes_clean_session_units_column():
    snapshot = _multi_unit_snapshot()
    rows = list(csv.DictReader(io.StringIO(reports.assignments_csv(snapshot, 'pub-1', 1))))
    # a1 (1 segment, 2 units), a2 (2 split presence segments, 1.5 units), a3 (1 segment, 1.5 units).
    assert [r['session_units'] for r in rows] == ['2', '1.5', '1.5', '1.5']
    assert all(r['session_units'] != '2.0' for r in rows)


def test_schedule_csv_and_xlsx_session_units_and_xlsx_findings_sheet(h):
    people = h.seed['people']
    double_type = h.configure('assignment_types', {
        'name': 'Synthetic Double Duty', 'starts_on': '2020-01-01',
        'definition': {'session_units': 2.0, 'session_unit_basis': 'fixed'},
    })['record']['id']
    half_type = h.configure('assignment_types', {
        'name': 'Synthetic Extended Duty', 'starts_on': '2020-01-01',
        'definition': {'session_units': 1.5, 'session_unit_basis': 'fixed'},
    })['record']['id']
    # Add advisory max_duties policies (persist into published rota).
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': people[0]}, severity='advisory')
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': people[1]}, severity='advisory')
    ws = h.workspace('Synthetic Units & Findings Rota')
    created1 = h.command('coordinator', 'shift.create', {
        'workspace_id': ws['id'], 'assignment_type_id': double_type,
        'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
        'start': '2026-10-05T08:00:00+03:00', 'end': '2026-10-05T12:00:00+03:00',
        'participants': [{'person_id': people[0], 'start': '2026-10-05T08:00:00+03:00',
                          'end': '2026-10-05T12:00:00+03:00'}],
    }, revision=ws['revision'])
    created2 = h.command('coordinator', 'shift.create', {
        'workspace_id': ws['id'], 'assignment_type_id': half_type,
        'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
        'start': '2026-10-06T08:00:00+03:00', 'end': '2026-10-06T12:00:00+03:00',
        'participants': [{'person_id': people[1], 'start': '2026-10-06T08:00:00+03:00',
                          'end': '2026-10-06T12:00:00+03:00'}],
    }, revision=created1['workspace']['revision'])
    # Record leave after shift creation so validation produces an UNAVAILABLE finding with a private reason.
    leave_rec = h.command('coordinator', 'availability.record', {
        'person_id': people[0], 'kind': 'recorded_leave',
        'start': '2026-10-05T08:00:00+03:00', 'end': '2026-10-05T12:00:00+03:00',
        'private_reason': 'PRIVATE-MEDICAL-NOTE-NEVER-LEAK',
    })
    ws = h.lifecycle(created2['workspace'], 'validate')['workspace']
    source = draft_source(ws)

    # Default XLSX (include_findings=False): one sheet, Session units column present with clean values (2, 1.5).
    xlsx_plain = download(h, 'coordinator', source, format='xlsx', grouping=None)
    wb_plain = workbook_rows(xlsx_plain.content)
    assert list(wb_plain) == ['Schedule']
    by_duty = {r['Duty']: r['Session units'] for r in wb_plain['Schedule']}
    assert by_duty == {'Synthetic Double Duty': '2', 'Synthetic Extended Duty': '1.5'}

    # CSV matches XLSX Session units column.
    csv_plain = csv_rows(download(h, 'coordinator', source, format='csv', grouping='day'))
    assert {r['Duty']: r['Session units'] for r in csv_plain} == by_duty

    # XLSX with include_findings=True adds a "Findings" sheet matching FINDING_COLUMNS and CSV findings!
    xlsx_with_findings = download(h, 'coordinator', source, format='xlsx', grouping=None, include_findings=True)
    wb_findings = workbook_rows(xlsx_with_findings.content)
    assert list(wb_findings) == ['Schedule', 'Findings']
    findings_sheet = wb_findings['Findings']
    assert findings_sheet, 'expected at least one finding in Findings sheet'
    assert tuple(findings_sheet[0].keys()) == files.FINDING_COLUMNS
    assert any(r['Code'] == 'UNAVAILABLE' for r in findings_sheet)
    assert 'PRIVATE-MEDICAL-NOTE-NEVER-LEAK' not in repr(findings_sheet)

    # Compare XLSX Findings sheet rows against CSV findings section for exact parity.
    csv_with_findings = download(h, 'coordinator', source, format='csv', grouping='day', include_findings=True)
    lines = csv_with_findings.content.decode('utf-8-sig').splitlines()
    marker = lines.index('"Validation findings"')
    csv_findings = list(csv.DictReader(io.StringIO('\n'.join(lines[marker + 1:]))))
    local = lambda v: datetime.fromisoformat(v).astimezone(zone).strftime('%Y-%m-%d %H:%M') if 'T' in v else v
    zone = ZoneInfo(h.get('coordinator', '/api/me')['organisation']['timezone'])
    assert findings_sheet == [{**row, 'Start': local(row['Start']), 'End': local(row['End'])} for row in csv_findings]

    # Retract the blocking leave so the rota can publish with the advisory MAX_DUTIES findings intact.
    h.command('coordinator', 'availability.retract', {'reason': 'Synthetic test retraction'},
              leave_rec['record']['id'], leave_rec['record']['revision'])
    ws = h.lifecycle(ws, 'validate')['workspace']
    ws = h.lifecycle(ws, 'submit')['workspace']
    ws = h.lifecycle(ws, 'approve', role='approver')['workspace']
    pub = h.lifecycle(ws, 'publish')
    pub_source = published_source(h, pub['publication_id'])

    staff_xlsx = download(h, 'staff', pub_source, format='xlsx', grouping=None, include_findings=True)
    staff_wb = workbook_rows(staff_xlsx.content)
    assert list(staff_wb) == ['Schedule', 'Findings']
    assert 'Session units' in staff_wb['Schedule'][0]
    assert 'Coverage' not in staff_wb['Schedule'][0]
    assert staff_wb['Schedule'][0]['Session units'] == '2'
    assert 'PRIVATE-MEDICAL-NOTE-NEVER-LEAK' not in repr(staff_wb)
    assert len(staff_wb['Findings']) == 1
    assert staff_wb['Findings'][0]['Code'] == 'MAX_DUTIES'
    assert staff_wb['Findings'][0]['Session ID'] == created1['shift_id']
    assert staff_wb['Findings'][0]['Person'] == staff_wb['Schedule'][0]['Person'] != ''

    # /api/schedule/sessions exposes session_units on both planner and staff responses while keeping staffing minimal.
    planner_sessions = h.get('coordinator', '/api/schedule/sessions?start=2026-10-05&end=2026-10-12')
    by_id_planner = {row['id']: row for row in planner_sessions['shifts']}
    assert by_id_planner[created1['shift_id']]['session_units'] == 2
    assert by_id_planner[created2['shift_id']]['session_units'] == 1.5
    assert set(by_id_planner[created1['shift_id']]['staffing'].keys()) == {'on_duty', 'places_open'}

    staff_sessions = h.get('staff', '/api/schedule/sessions?start=2026-10-05&end=2026-10-12')
    by_id_staff = {row['id']: row for row in staff_sessions['shifts']}
    assert by_id_staff[created1['shift_id']]['session_units'] == 2
    assert by_id_staff[created1['shift_id']].get('staffing') is None


def test_client_schedule_print_units_schedule_export_toggle_and_non_exact_delta_quota(client_modules):
    body = r"""
        // 1. schedule_print.ts: formatSessionUnits, buildPrintData carries session_units/basis/segments,
        //    and renderSchedulePrint keeps .sp-root calibrated without injecting a multi-row summary table.
        const formattedUnits = [sp.formatSessionUnits(2.0), sp.formatSessionUnits(1.5), sp.formatSessionUnits(2.75), sp.formatSessionUnits(-0)];
        const people = {
            p1: {id: 'p1', display_name: 'Dr. Synthetic Alpha'},
            p2: {id: 'p2', display_name: 'Dr. Synthetic Beta'},
        };
        const printCtx = {
            me: {organisation: {timezone: 'UTC', week_start: 0}, department: {}},
            catalogues: {
                people: Object.values(people),
                services: [{id: 'sv1', name: 'Service A'}],
                locations: [{id: 'loc1', name: 'Room 1'}],
                assignment_types: [{id: 'dt1', name: 'Double Clinic'}, {id: 'dt2', name: 'Prop Clinic'}],
                categories: [], memberships: [], tags: [], tag_members: [],
            },
        };
        const printData = sp.buildPrintData(printCtx, {
            workspace: {id: 'w1', name: 'Rota', starts_on: '2026-10-05', ends_on: '2026-10-12', status: 'draft', validation: {coverage: [], findings: []}},
            shifts: [
                {
                    id: 's1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T16:00:00Z',
                    assignment_type_id: 'dt1', service_ids: ['sv1'], location_id: 'loc1',
                    type_snapshot: {name: 'Double Clinic', definition: {session_units: 2.0, session_unit_basis: 'fixed'}},
                    participants: [{id: 'a1', person_id: 'p1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T16:00:00Z'}],
                },
                {
                    id: 's2', start: '2026-10-06T08:00:00Z', end: '2026-10-06T12:00:00Z',
                    assignment_type_id: 'dt2', service_ids: ['sv1'], location_id: 'loc1',
                    type_snapshot: {name: 'Prop Clinic', definition: {session_units: 1.5, session_unit_basis: 'proportional'}},
                    participants: [
                        {id: 'a2', person_id: 'p1', start: '2026-10-06T08:00:00Z', end: '2026-10-06T12:00:00Z',
                         segments: [{start: '2026-10-06T08:00:00Z', end: '2026-10-06T10:00:00Z'}]},
                        {id: 'a3', person_id: 'p2', start: '2026-10-06T08:00:00Z', end: '2026-10-06T12:00:00Z'},
                    ],
                },
            ],
        }, {
            mode: 'week', days: ['2026-10-05', '2026-10-06'], weekStart: 0,
            label: {parts: ['full'], honorific: 'dr'},
            checks: true,
        });
        const wk = sp.renderSchedulePrint({...printData, mode: 'week'});
        const mo = sp.renderSchedulePrint({...printData, mode: 'month'});
        const builtUnits = printData.sessions.map(s => ({
            id: s.id, session_units: s.session_units, session_unit_basis: s.session_unit_basis,
            segments: s.participants.map(p => (p.segments || []).length),
        }));
        const hasInjectedUnitsSummary = Boolean(wk.root.querySelector('.sp-units-summary') || mo.root.querySelector('.sp-units-summary'));

        // 2. schedule.ts: visibleSessionUnits & sessionUnitsBadge (fixed + proportional, never touches .footer-total).
        const shiftsForSchedule = [
            {
                id: 's1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T16:00:00Z',
                type_snapshot: {name: 'Double', definition: {session_units: 2.0, session_unit_basis: 'fixed'}},
                participants: [{person_id: 'p1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T16:00:00Z'}],
            },
            {
                id: 's2', start: '2026-10-06T08:00:00Z', end: '2026-10-06T12:00:00Z',
                type_snapshot: {name: 'Prop', definition: {session_units: 1.5, session_unit_basis: 'proportional'}},
                participants: [{
                    person_id: 'p1', start: '2026-10-06T08:00:00Z', end: '2026-10-06T12:00:00Z',
                    segments: [{start: '2026-10-06T08:00:00Z', end: '2026-10-06T10:00:00Z'}],
                }],
            },
        ];
        const p1Units = sc.visibleSessionUnits(shiftsForSchedule, 'p1');
        const badgeNode = sc.sessionUnitsBadge(shiftsForSchedule, 'p1');

        // 3. schedule_export.ts: buildScheduleExportRequest include_findings toggle (default omitted, true when checked).
        const rota = {source: {kind: 'draft', id: 'w1', revision: 3}, name: 'Rota', starts_on: '2026-10-05', ends_on: '2026-10-12', draft: true};
        const reqXlsxPlain = se.buildScheduleExportRequest({rota, format: 'xlsx', what: 'rota', rangeMode: 'rota', teamRead: true});
        const reqXlsxFindings = se.buildScheduleExportRequest({rota, format: 'xlsx', what: 'rota', rangeMode: 'rota', teamRead: true, includeFindings: true});
        const reqCsvFindings = se.buildScheduleExportRequest({rota, format: 'csv', grouping: 'day', what: 'rota', rangeMode: 'rota', teamRead: true, includeFindings: true});

        // 4. edit_delta.ts: applyCommittedShiftRows patches quota_report on non-exact delta (e.g. assignments present).
        const held = {
            partial: false,
            workspace: {
                id: 'w1', revision: 4, status: 'draft', starts_on: '2026-10-05', ends_on: '2026-10-12',
                validation: {
                    findings: [], coverage: [],
                    quota_report: {
                        complete: true,
                        rows: [
                            {person_id: 'p1', display_name: 'Alpha', policy_id: 'pol1', starts_on: '2026-10-05', comparison: 'target', actual: 1, amount: 4},
                            {person_id: 'p2', display_name: 'Beta', policy_id: 'pol1', starts_on: '2026-10-05', comparison: 'target', actual: 2, amount: 4},
                        ],
                    },
                },
            },
            shifts: [{id: 's1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z', participants: []}],
            current_fingerprint: 'fp-old',
        };
        const nonExactReply = {
            workspace: {id: 'w1', revision: 5, status: 'draft', validation: {}},
            shifts: [{id: 's1', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z', participants: [{id: 'a1', person_id: 'p1'}]}],
            removed_shift_ids: [],
            delta: {
                base_revision: 4, revision: 5, stale: false,
                shifts: [], assignments: [{id: 'a1', shift_id: 's1', person_id: 'p1'}],
                quota_report: {
                    person_ids: ['p1'],
                    complete: true,
                    rows: [{person_id: 'p1', display_name: 'Alpha', policy_id: 'pol1', starts_on: '2026-10-05', comparison: 'target', actual: 3, amount: 4}],
                },
            },
        };
        const exactCheck = ed.exactEditDelta(held, nonExactReply);
        const patched = ed.applyCommittedShiftRows(held, nonExactReply);
        const staleReply = {
            ...nonExactReply,
            delta: {...nonExactReply.delta, stale: true},
        };
        const patchedStale = ed.applyCommittedShiftRows(held, staleReply);

        return {
            formattedUnits,
            builtUnits,
            hasInjectedUnitsSummary,
            p1Units,
            badgeText: badgeNode ? badgeNode.textContent : '',
            badgeClass: badgeNode ? badgeNode.className : '',
            reqXlsxPlainHasFindings: 'include_findings' in reqXlsxPlain,
            reqXlsxFindings: reqXlsxFindings.include_findings,
            reqCsvFindings: reqCsvFindings.include_findings,
            exactCheckIsNull: exactCheck === null,
            patchedRows: patched.workspace.validation.quota_report.rows,
            staleRows: patchedStale.workspace.validation.quota_report.rows,
        };
    """
    got = _run_node(client_modules, body)
    assert got['formattedUnits'] == ['2', '1.5', '2.75', '0']
    assert got['builtUnits'] == [
        {'id': 's1', 'session_units': 2, 'session_unit_basis': 'fixed', 'segments': [0]},
        {'id': 's2', 'session_units': 1.5, 'session_unit_basis': 'proportional', 'segments': [1, 0]},
    ]
    assert got['hasInjectedUnitsSummary'] is False
    assert got['p1Units'] == 2.75
    assert got['badgeText'] == '2.75 session units'
    assert 'footer-units' in got['badgeClass'] and 'footer-total' not in got['badgeClass']
    assert got['reqXlsxPlainHasFindings'] is False
    assert got['reqXlsxFindings'] is True
    assert got['reqCsvFindings'] is True
    assert got['exactCheckIsNull'] is True
    assert {r['person_id']: r['actual'] for r in got['patchedRows']} == {'p1': 3, 'p2': 2}
    assert {r['person_id']: r['actual'] for r in got['staleRows']} == {'p1': 1, 'p2': 2}


def test_person_card_and_schedule_export_sources_wire_session_units_and_findings_toggle():
    person_card_src = (ROOT / 'apps/web/src/person_card.ts').read_text(encoding='utf-8')
    assert 'period.totals.session_units' in person_card_src

    schedule_export_src = (ROOT / 'apps/web/src/schedule_export.ts').read_text(encoding='utf-8')
    assert "check('Include validation findings',serverIncludeFindings)" in schedule_export_src
    assert 'if(opts.includeFindings)body.include_findings=true;' in schedule_export_src
    assert 'let serverIncludeFindings=false;' in schedule_export_src

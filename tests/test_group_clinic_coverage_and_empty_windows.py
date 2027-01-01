"""Recurring clinics: covered usual-team absence vs unmet staffing; unresolved quota windows per rule version."""
import copy
from dataclasses import replace
from functools import partial

from apps.api.main import create_app
from apps.worker.main import process_one
from packages.domain.coverage import COVERAGE_PLACE_CODES
from packages.domain.cp_sat import generate as cp_generate
from packages.domain.validation import evaluate
from .test_plan_202612_workload_resolution import _month_snapshot, _quota_policy
from .test_series_reconciliation import materialise, reconcile, template
from .test_source_parity_series import leave


def use_cp_sat(h):
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine.execution_options(rota_write_settings=h.settings))


def clinic(h, usual, *, minimum, capability=None, days=(0,), close=True):
    """A fixed-team weekly clinic; `capability` adds a required skill place."""
    requirement = {'minimum': minimum,
                   'capabilities': [{'capability_id': capability, 'minimum': 1}] if capability else []}
    duty = h.configure('assignment_types', {'name': 'Synthetic group clinic', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [requirement]}})['record']
    return template(h, assignment_type_id=duty['id'], days=days, definition={
        'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'days': [{'weekday': d, 'start_time': '08:00', 'end_time': '12:00'} for d in days],
        'service_ids': [h.seed['services'][0]], 'default_person_ids': list(usual),
        'usual_assignees_fixed': True, 'close_when_all_usual_unavailable': close})


def assign(h, workspace, row, people):
    body = {k: row[k] for k in ['assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes']}
    body['participants'] = [{'person_id': p, 'start': row['start'], 'end': row['end']} for p in people]
    return h.command('coordinator', 'shift.update', {'workspace_id': workspace['id'], 'shift_id': row['id'], **body,
                     'override_reason': 'Synthetic cover for an absent usual clinician'},
                     revision=workspace['revision'])['workspace']


def checked(h, workspace, row):
    """The stored validation for one session: its coverage intervals and its own findings."""
    validation = h.detail(h.lifecycle(h.detail(workspace)['workspace'], 'validate')['workspace'])['workspace']['validation']
    return ([c for c in validation['coverage'] if c['shift_id'] == row['id']],
            [f for f in validation['findings'] if f.get('shift_id') == row['id']])


def place_errors(findings):
    return [f for f in findings if f['severity'] == 'error' and f['code'] in COVERAGE_PLACE_CODES]


# Area 1: recurring group clinic absence, cover and staffing.

def test_partial_usual_absence_is_covered_by_the_remaining_team_and_published_with_its_absence(h):
    absent, *staying = h.seed['people'][:3]
    source = clinic(h, h.seed['people'][:3], minimum=2)
    leave(h, person=absent)
    workspace = materialise(h, source)
    [row] = h.detail(workspace)['shifts']
    assert not row['closed'] and not row['cancelled']
    assert {p['person_id'] for p in row['participants']} == set(staying)
    assert [r['person_id'] for r in row['template_skipped']] == [absent]
    assert row['usual_assignee_unavailability'] == [{'person_id': absent, 'codes': ['UNAVAILABLE'],
                                                     'fully_unavailable': True}]
    coverage, findings = checked(h, workspace, row)
    assert coverage and all(c['places_open'] == 0 and c['places_filled'] == c['places_needed'] == 2 for c in coverage)
    assert not place_errors(findings), findings

    published = h.publish(h.detail(workspace)['workspace'])
    snapshot = h.get('coordinator', f"/api/publications/{published['publication_id']}")['snapshot']
    [issued] = [s for s in snapshot['shifts'] if s['id'] == row['id']]
    assert not issued['closed'] and not issued['cancelled']
    assert {p['person_id'] for p in issued['participants']} == set(staying)
    assert issued['usual_assignee_unavailability'] == row['usual_assignee_unavailability']


def test_whole_usual_team_absent_stays_open_and_a_qualified_replacement_covers_it(h):
    usual, cover = h.seed['people'][0], h.seed['people'][1]
    source = clinic(h, [usual], minimum=1, capability=h.seed['capability'])
    leave(h, person=usual)
    workspace = materialise(h, source)
    [row] = h.detail(workspace)['shifts']
    # Every usual clinician is away, yet an absence never auto-closes the session.
    assert not row['closed'] and not row['cancelled'] and row['participants'] == []
    coverage, findings = checked(h, workspace, row)
    assert coverage and max(c['places_open'] for c in coverage) == 1
    assert place_errors(findings), findings

    workspace = assign(h, workspace, row, [cover])
    [row] = h.detail(workspace)['shifts']
    assert [p['person_id'] for p in row['participants']] == [cover]
    # The absence stays visible after cover is found: covered absence, not a gap.
    assert row['usual_assignee_unavailability'][0]['person_id'] == usual
    coverage, findings = checked(h, workspace, row)
    assert coverage and all(c['places_open'] == 0 for c in coverage)
    assert not place_errors(findings), findings


def test_unmet_headcount_and_missing_qualification_stay_mandatory_open_places(h):
    usual, cover = h.seed['people'][0], h.seed['people'][1]
    skill = h.configure('capabilities', {'name': 'Synthetic clinic skill nobody holds',
                                         'starts_on': '2020-01-01'})['record']['id']
    source = clinic(h, [usual, cover], minimum=2, capability=skill)
    leave(h, person=usual)
    workspace = materialise(h, source)
    [row] = h.detail(workspace)['shifts']
    assert [p['person_id'] for p in row['participants']] == [cover]

    coverage, findings = checked(h, workspace, row)
    assert coverage and max(c['places_open'] for c in coverage) == 1
    # One issue for the missing person; the skill deficit it hides stays in its derived findings.
    [gap] = place_errors(findings)
    assert gap['code'] == 'COVERAGE_GAP' and (gap['detail']['required'], gap['detail']['available']) == (2, 1)
    derived = {row['code']: row for row in gap['detail']['derived_findings']}
    assert derived['CAPABILITY_GAP']['severity'] == 'error', gap
    assert derived['CAPABILITY_GAP']['detail']['capability_id'] == skill

    # Headcount met, qualification still missing: the skill place stays open.
    workspace = assign(h, workspace, row, [cover, h.seed['people'][2]])
    [row] = h.detail(workspace)['shifts']
    coverage, findings = checked(h, workspace, row)
    assert coverage and max(c['places_open'] for c in coverage) == 1
    assert {f['code'] for f in place_errors(findings)} == {'CAPABILITY_GAP'}, findings


def test_advisory_companion_wish_warns_without_opening_mandatory_places(h):
    # minimum_cover is always mandatory; an advisory companion wish is a cover target.
    source = clinic(h, h.seed['people'][:2], minimum=2, close=False)
    h.cover_target(3, {'assignment_type_id': source['assignment_type_id']})
    workspace = materialise(h, source)
    [row] = h.detail(workspace)['shifts']
    assert len(row['participants']) == 2
    coverage, findings = checked(h, workspace, row)
    assert coverage and all(c['places_open'] == 0 for c in coverage)
    assert not [f for f in findings if f['severity'] == 'error'], findings
    assert [f for f in findings if f['severity'] == 'warning'], findings


def test_explicit_closure_survives_regeneration_while_the_staffed_occurrence_stays_open(h):
    use_cp_sat(h)
    source = clinic(h, h.seed['people'][:2], minimum=2, days=(0, 1))
    workspace = materialise(h, source)
    closed, staffed = sorted(h.detail(workspace)['shifts'], key=lambda r: r['start'])
    workspace = h.command('coordinator', 'shift.action', {'workspace_id': workspace['id'], 'shift_ids': [closed['id']],
        'action': 'cancel', 'reason': 'Explicit coordinator closure'}, revision=workspace['revision'])['workspace']
    assert reconcile(h, workspace, source, status=409)['error']['code'] == 'SERIES_MODIFIED'

    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
        'generation_options': {'mode': 'fill_gaps'}}, revision=workspace['revision'])['job']
    process_one(h.app.state.engine, settings=h.settings, scheduler=partial(cp_generate, time_budget_seconds=5))
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    result = job['result']
    assert result, job
    assert result['status'] in {'candidate_feasible', 'candidate_optimal'}, result
    assert not any(a['shift_id'] == closed['id'] for a in result['additions'])
    assert not any(r['shift_id'] == closed['id'] for r in result['removals'])
    after = {r['id']: r for r in h.detail(workspace)['shifts']}
    assert after[closed['id']]['cancelled'] is True
    assert after[closed['id']]['cancellation_reason'] == 'Explicit coordinator closure'
    assert not after[staffed['id']]['cancelled'] and not after[staffed['id']]['closed']
    assert len(after[staffed['id']]['participants']) == 2


def test_draft_and_published_schedule_csv_exports_distinguish_covered_absence_from_gaps(h):
    from .test_schedule_export import csv_rows, download, draft_source, published_source

    absent, staying, replacement = h.seed['people'][:3]
    skill = h.configure('capabilities', {'name': 'Synthetic export skill nobody holds',
                                         'starts_on': '2020-01-01'})['record']['id']
    # Create both recurring series before recording leave, so neither hits SERIES_OVERLAP_ACKNOWLEDGEMENT.
    partial_source = clinic(h, [absent, staying, replacement], minimum=2)
    gap_source = clinic(h, [absent, staying], minimum=2, capability=skill, days=(1,))
    leave(h, person=absent, start='2026-10-04T00:00:00+02:00', end='2026-10-11T00:00:00+02:00')
    # Fixture 1: partial usual-team absence covered by remaining team.
    partial_ws = materialise(h, partial_source)
    partial_ws = h.lifecycle(h.detail(partial_ws)['workspace'], 'validate')['workspace']
    draft_csv = csv_rows(download(h, 'coordinator', draft_source(partial_ws)))
    assert draft_csv and {r['Coverage'] for r in draft_csv} == {'Covered usual absence'}, draft_csv
    published = h.publish(h.detail(partial_ws)['workspace'])
    pub_csv = csv_rows(download(h, 'coordinator', published_source(h, published['publication_id'])))
    assert pub_csv and {r['Coverage'] for r in pub_csv} == {'Covered usual absence'}, pub_csv

    # Fixture 2 & 3: unmet headcount + qualification shortfall vs headcount met with missing qualification.
    gap_ws = materialise(h, gap_source)
    gap_ws = h.lifecycle(h.detail(gap_ws)['workspace'], 'validate')['workspace']
    gap_csv = csv_rows(download(h, 'coordinator', draft_source(gap_ws)))
    assert gap_csv and {r['Coverage'] for r in gap_csv} == {'Mandatory headcount gap | Mandatory qualification gap'}, gap_csv
    [gap_row] = h.detail(gap_ws)['shifts']
    gap_ws = assign(h, gap_ws, gap_row, [staying, replacement])
    gap_ws = h.lifecycle(h.detail(gap_ws)['workspace'], 'validate')['workspace']
    qual_csv = csv_rows(download(h, 'coordinator', draft_source(gap_ws)))
    assert qual_csv and {r['Coverage'] for r in qual_csv} == {'Mandatory qualification gap'}, qual_csv


def test_schedule_xlsx_exports_covered_usual_absence_and_unfilled_place(h):
    from .test_schedule_export import download, draft_source, published_source, workbook_rows

    absent, staying, replacement = h.seed['people'][:3]
    partial_source = clinic(h, [absent, staying, replacement], minimum=2)
    leave(h, person=absent, start='2026-10-04T00:00:00+02:00', end='2026-10-11T00:00:00+02:00')

    ws = materialise(h, partial_source)
    [covered_shift] = h.detail(ws)['shifts']
    unfilled = h.shift(ws, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[])
    ws = h.lifecycle(h.detail(unfilled['workspace'])['workspace'], 'validate')['workspace']

    book = workbook_rows(download(h, 'coordinator', draft_source(ws), format='xlsx', grouping=None).content)
    assert list(book) == ['Schedule']
    for sheet_rows in book.values():
        covered_rows = [r for r in sheet_rows if r['Session ID'] == covered_shift['id']]
        unfilled_rows = [r for r in sheet_rows if r['Session ID'] == unfilled['shift_id']]
        assert covered_rows and {r['Status'] for r in covered_rows} == {'Scheduled'}
        assert {r['Coverage'] for r in covered_rows} == {'Covered usual absence'}
        assert len(unfilled_rows) == 1
        assert unfilled_rows[0]['Status'] == 'Unassigned'
        assert unfilled_rows[0]['Person'] == ''
        assert unfilled_rows[0]['Coverage'] == 'Mandatory headcount gap'

    # Published XLSX keeps covered usual absence distinct across every sheet as well.
    pub_ws = materialise(h, partial_source)
    pub_ws = h.lifecycle(h.detail(pub_ws)['workspace'], 'validate')['workspace']
    published = h.publish(h.detail(pub_ws)['workspace'])
    pub_book = workbook_rows(download(h, 'coordinator', published_source(h, published['publication_id']),
                                      format='xlsx', grouping=None).content)
    for sheet_rows in pub_book.values():
        assert sheet_rows and {r['Coverage'] for r in sheet_rows} == {'Covered usual absence'}


def test_a_file_about_one_person_says_covered(h):
    """It is often passed on to them: whose usual place they fill is said in the file about everybody only."""
    from .test_schedule_export import csv_rows, download, draft_source, published_source, workbook_rows

    absent, staying, replacement = h.seed['people'][:3]
    usual = clinic(h, [absent, staying, replacement], minimum=2)
    leave(h, person=absent, start='2026-10-04T00:00:00+02:00', end='2026-10-11T00:00:00+02:00')
    ws = h.lifecycle(h.detail(materialise(h, usual))['workspace'], 'validate')['workspace']
    name = h.snapshot(ws)['people'][absent]['display_name']

    def said(source, **scope):
        table = download(h, 'coordinator', source, **scope)
        book = workbook_rows(download(h, 'coordinator', source, format='xlsx', grouping=None, **scope).content)
        assert not scope or 'usual' not in (table.text + str(book)).lower() and name not in table.text + str(book)
        return {row['Coverage'] for row in [*csv_rows(table), *book['Schedule']]}

    def both(source):
        assert said(source) == {'Covered usual absence'}
        assert [said(source, person_id=person) for person in (staying, replacement)] == [{'Covered'}, {'Covered'}]

    both(draft_source(ws))
    both(published_source(h, h.publish(ws)['publication_id']))


def test_draft_export_projection_never_drops_sessions_and_preserves_order(h, monkeypatch):
    from apps.api import models as m, snapshots
    from apps.api.db import transaction
    from apps.api.services import schedule, schedule_export
    from .test_schedule_export import download, draft_source

    absent, staying, replacement = h.seed['people'][:3]
    partial_source = clinic(h, [absent, staying, replacement], minimum=2)
    leave(h, person=absent, start='2026-10-04T00:00:00+02:00', end='2026-10-11T00:00:00+02:00')
    ws = materialise(h, partial_source)
    second = h.shift(ws, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[staying])
    ws = h.lifecycle(h.detail(second['workspace'])['workspace'], 'validate')['workspace']

    real_projection = snapshots.overlap_projection_inputs

    # Missing a session in projection must fail explicitly rather than silently dropping it from the export.
    def drop_one(db, workspace, shifts, *, window=None):
        result = real_projection(db, workspace, shifts, window=window)
        return {**result, 'shifts': [row for row in result['shifts'] if row['id'] != second['shift_id']]}

    monkeypatch.setattr(snapshots, 'overlap_projection_inputs', drop_one)
    failed = download(h, 'coordinator', draft_source(ws), status=500)
    assert failed.json()['error']['code'] == 'EXPORT_PROJECTION_INCOMPLETE'

    # Reordered projection output must keep the original shift order.
    def reverse_order(db, workspace, shifts, *, window=None):
        result = real_projection(db, workspace, shifts, window=window)
        return {**result, 'shifts': list(reversed(result['shifts']))}

    monkeypatch.setattr(snapshots, 'overlap_projection_inputs', reverse_order)
    with transaction(h.app.state.engine) as db:
        workspace_row = db.get(m.Workspace, ws['id'])
        zone = schedule.zone_of(db, workspace_row.department_id)
        _, _, window = schedule_export._scope(workspace_row.starts_on, workspace_row.ends_on, None, zone)
        expected_order = [row['id'] for row in snapshots.workspace_shifts(db, workspace_row.id, window=window)]
        projected = schedule_export._draft_shifts(db, workspace_row, window, None, include_coverage=True)
    assert [row['id'] for row in projected] == expected_order


# Area 4: unresolved eligible windows are diagnosed per rule version and never dropped.

def versioned_weekend_rules():
    data, ids = _month_snapshot()
    rules = []
    for revision, starts_on, ends_on in ((1, '2027-01-01', '2027-01-10'), (2, '2027-01-10', '2027-02-01')):
        rule = _quota_policy(ids['dept'], f'Weekend quota v{revision}', scope={'category_id': ids['rank_trainee']},
                             amount=1, assignment_type_ids=[ids['type_weekend']], proration_basis='eligible_duty_days',
                             starts_on=starts_on, ends_on=ends_on)
        rule['revision'] = revision
        rules.append(rule)
    data['policies'] = rules
    # Jan 1-2 (Fri-Sat) are the whole opening slice before the Sunday week start (Jan 3, exclusive).
    data['shifts'] = [s for s in data['shifts'] if not s['start'].startswith(('2027-01-01', '2027-01-02'))]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    return data, rules


def test_missing_schedule_data_is_reported_per_rule_version_and_date_range():
    data, (v1, v2) = versioned_weekend_rules()
    before = copy.deepcopy(data)
    result = evaluate(data)
    assert data == before
    assert result['valid'] is False and result['quota_report']['complete'] is False
    unresolved = [f for f in result['findings'] if f['code'] == 'QUOTA_PRORATION_UNRESOLVED']
    assert unresolved and {f['rule_id'] for f in unresolved} == {v1['id']}, unresolved
    for finding in unresolved:
        assert finding['detail']['policy_revision'] == 1
        assert (finding['detail']['starts_on'], finding['detail']['ends_on']) == ('2027-01-01', '2027-01-03')
        assert finding['detail']['reason'] == 'missing_schedule_data'
        assert '2027-01-01 to 2027-01-03' in finding['message']
    # Neither a proof nor a best-effort proposal may come back clean while v1's window is unresolved:
    # each still names the v1 obligation.
    for diagnostic in (False, True):
        solved = cp_generate(data, 5, feasibility_only=not diagnostic, diagnostic_proposal=diagnostic)
        named = {i.get('rule_id') for i in solved.get('issues') or []} | {
            d.get('rule_id') for d in solved.get('diagnostics') or []}
        assert solved['status'] not in {'candidate_feasible', 'candidate_optimal'}, solved['status']
        assert v1['id'] in named, (diagnostic, solved['status'], solved.get('issues'), solved.get('diagnostics'))
    assert data == before


def test_worker_best_effort_refuses_an_unresolved_mandatory_window(h):
    use_cp_sat(h)
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties',
              'comparison': 'minimum', 'amount': 2, 'proration_basis': 'eligible_duty_days',
              'assignment_type_ids': [h.seed['type']]}, {'person_id': h.seed['people'][0]})
    other = h.configure('assignment_types', {'name': 'Unrelated synthetic duty', 'starts_on': '2020-01-01',
                                             'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    workspace = h.workspace(start='2026-10-04', end='2026-10-08')
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                        typ=other, people=[])['workspace']
    validation = h.detail(workspace)['workspace']['validation']
    assert any(f['code'] == 'QUOTA_PRORATION_UNRESOLVED' for f in validation['findings']), validation['findings']

    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
        'generation_options': {'mode': 'fill_gaps'}, 'diagnostic_proposal': True}, revision=workspace['revision'])['job']
    process_one(h.app.state.engine, settings=h.settings, scheduler=partial(cp_generate, time_budget_seconds=5))
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    result = job['result']
    assert result, job
    assert result['status'] == 'invalid_inputs', result
    assert any(i['code'] == 'QUOTA_PRORATION_UNRESOLVED' for i in result['issues'])

"""Product tests for Area 9 (eligibility & record completeness) and Area 10 (canonical diagnostics across all 6 surfaces)."""
from copy import deepcopy
import csv
from datetime import date
from io import StringIO
import json
from random import Random

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain import cp_sat, reports, schedule_export as export_files
from packages.domain.finding_identity import DUTY_TURN_CODES, finding_key, public_finding_key
from packages.domain.time import aware
from packages.domain.validation import (
    evaluate,
    failure_class_for,
    qualification_failures,
    remediation_type_for,
)
from tests.test_schedule_score import data as base_data, shift as base_shift


def _readiness(h, workspace, payload=None, role='coordinator'):
    current = h.detail(workspace)['current_fingerprint']
    response = h.client(role).post(
        f"/api/workspaces/{workspace['id']}/readiness",
        json={'expected_fingerprint': current, **(payload or {})},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_programme_missing_checks_dated_membership_and_leaves_unconfigured_departments_unaffected():
    session = base_shift('prog-duty', 5, ['a'])
    snapshot = base_data([session])
    snapshot['policies'] = []
    a, b = aware(session['start']), aware(session['end'])
    definition = session['type_snapshot']['definition']

    # Unconfigured department / duty stays 100% unaffected.
    assert qualification_failures(snapshot, 'a', session, definition, a, b) == []

    # Duty-level required_programme_ids enforces dated active programme membership.
    snapshot['programmes'] = {'prog-1': {'id': 'prog-1', 'active': True, 'starts_on': '2020-01-01'}}
    definition['required_programme_ids'] = ['prog-1']
    failures = qualification_failures(snapshot, 'a', session, definition, a, b)
    assert [f['code'] for f in failures] == ['PROGRAMME_MISSING']
    assert failures[0]['programme_ids'] == ['prog-1']
    assert s.FINDING_MESSAGES['PROGRAMME_MISSING'] == 'Not in a programme this duty is for'

    # Expired programme membership still fails.
    snapshot['programme_memberships'] = [{
        'id': 'pm-expired', 'person_id': 'a', 'department_id': 'd',
        'programme_id': 'prog-1', 'starts_on': '2026-09-01', 'ends_on': '2026-10-05',
    }]
    assert [f['code'] for f in qualification_failures(snapshot, 'a', session, definition, a, b)] == ['PROGRAMME_MISSING']

    # Active covering programme membership passes.
    snapshot['programme_memberships'][0]['ends_on'] = '2026-11-01'
    assert qualification_failures(snapshot, 'a', session, definition, a, b) == []

    # Withdrawn membership fails again.
    snapshot['programme_memberships'][0]['withdrawn'] = True
    assert [f['code'] for f in qualification_failures(snapshot, 'a', session, definition, a, b)] == ['PROGRAMME_MISSING']

    # Rank/department config requirement triggers PROGRAMME_MISSING too.
    definition.pop('required_programme_ids')
    snapshot['department'] = {'programme_required_category_ids': ['rank']}
    snapshot['programme_memberships'] = []
    assert [f['code'] for f in qualification_failures(snapshot, 'a', session, definition, a, b)] == ['PROGRAMME_MISSING']


def test_not_eligible_preserves_distinct_qualification_failure_codes(h):
    p0 = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[p0])['workspace']
    snapshot = h.snapshot(w)
    snapshot['policies'] = []
    snapshot['programmes'] = {'prog-1': {'id': 'prog-1', 'active': True, 'starts_on': '2020-01-01'}}
    snapshot['shifts'][0]['type_snapshot']['definition']['programme_required'] = True
    snapshot['memberships'] = [row for row in snapshot['memberships'] if row['person_id'] != p0]
    snapshot['eligibilities'] = [row for row in snapshot['eligibilities'] if row['person_id'] != p0]

    checked = evaluate(snapshot, explain_findings=False)
    [finding] = [f for f in checked['findings'] if f['code'] == 'NOT_ELIGIBLE']
    assert finding['remediation_type'] == 'data'
    assert finding['rule_version'] is None
    assert finding['detail']['qualification_failures'] == [
        'MEMBERSHIP_MISSING', 'ELIGIBILITY_MISSING', 'PROGRAMME_MISSING',
    ]

    # Inactive person keeps distinct PERSON_INACTIVE inside NOT_ELIGIBLE detail.
    snapshot['people'][p0]['active'] = False
    checked_inactive = evaluate(snapshot, explain_findings=False)
    [inactive_finding] = [f for f in checked_inactive['findings'] if f['code'] == 'NOT_ELIGIBLE']
    assert inactive_finding['detail']['qualification_failures'] == ['PERSON_INACTIVE']


def test_readiness_scans_full_candidate_pool_and_classifies_failures(h):
    # Create an active person with no membership and another with ended clinic eligibility, neither assigned.
    missing_rank = h.configure('people', {'display_name': 'Synthetic Unranked', 'short_code': 'UNR'})['record']['id']
    ended_elig = h.configure('people', {'display_name': 'Synthetic Ended Elig', 'short_code': 'EEL'})['record']['id']
    h.command('admin', 'membership.create', {
        'person_id': ended_elig, 'category_id': h.seed['category'], 'starts_on': '2020-01-01',
    })
    h.command('credentialer', 'eligibility.create', {
        'person_id': ended_elig, 'service_id': h.seed['services'][0],
        'starts_on': '2026-09-01', 'ends_on': '2026-10-01',
    })

    # Also configure a programme-required duty type and an unassigned active person missing programme membership.
    prog = h.configure('programmes', {'name': 'Synthetic Training Programme', 'starts_on': '2020-01-01'})['record']
    prog_type = h.configure('assignment_types', {
        'name': 'Synthetic Programme Clinic',
        'starts_on': '2020-01-01',
        'definition': {'required_programme_ids': [prog['id']]},
    })['record']['id']

    workspace = h.shift(h.workspace(), typ=prog_type, people=[])['workspace']
    readiness = _readiness(h, workspace)
    parsed = s.PeriodReadiness.model_validate(readiness)
    assert parsed.candidate_pool_scanned is True
    assert parsed.failure_class == 'data'
    assert parsed.failure_classes.get('data', 0) >= 3

    by_code = {issue['code']: issue for issue in readiness['candidate_pool_issues']}
    assert 'MEMBERSHIP_MISSING' in by_code
    assert missing_rank in by_code['MEMBERSHIP_MISSING']['sample_person_ids']
    assert by_code['MEMBERSHIP_MISSING']['failure_class'] == 'data'
    assert by_code['MEMBERSHIP_MISSING']['remediation_type'] == 'data'
    assert 'admin' in by_code['MEMBERSHIP_MISSING']['owner_roles']
    assert by_code['MEMBERSHIP_MISSING']['remediation_path']

    assert 'ELIGIBILITY_ENDED' in by_code
    assert ended_elig in by_code['ELIGIBILITY_ENDED']['sample_person_ids']
    assert 'credentialer' in by_code['ELIGIBILITY_ENDED']['owner_roles']

    assert 'PROGRAMME_MISSING' in by_code
    assert 'programme_lead' in by_code['PROGRAMME_MISSING']['owner_roles']
    assert by_code['PROGRAMME_MISSING']['remediation_path']


def test_cp_sat_preflight_surfaces_record_completeness_and_unified_failure_classes(h):
    unranked = h.configure('people', {'display_name': 'Synthetic Preflight Missing Rank', 'short_code': 'PMR'})['record']['id']
    workspace = h.shift(h.workspace(), people=[])['workspace']
    source = h.snapshot(workspace)
    progress_updates = []
    result = cp_sat.generate(source, 5, workers=1, deterministic=True, progress=progress_updates.append)
    assert result['status'] == 'candidate_feasible', result
    assert any(
        issue['code'] == 'MEMBERSHIP_MISSING'
        and issue['failure_class'] == 'data'
        and issue['remediation_type'] == 'data'
        and {'person_id': unranked} in issue['samples']
        for issue in result.get('precheck_issues', [])
    )
    assert any(
        row['code'] == 'MEMBERSHIP_MISSING' and unranked in row['sample_person_ids']
        for row in result.get('record_completeness_issues', [])
    )
    # Check failure_class_for covers all 3 classes cleanly.
    assert failure_class_for('MEMBERSHIP_MISSING') == 'data'
    assert failure_class_for('PROGRAMME_MISSING') == 'data'
    assert failure_class_for('CONFLICTING_REQUIREMENTS') == 'configuration'
    assert failure_class_for('MODEL_INVALID') == 'code'
    assert failure_class_for('DIAGNOSTIC_MODEL_ERROR') == 'code'
    assert remediation_type_for('PROGRAMME_MISSING') == 'data'
    assert remediation_type_for('CALENDAR_CLOSED') == 'configuration'
    assert remediation_type_for('UNAVAILABLE') == 'override'
    assert remediation_type_for('COVERAGE_GAP') == 'schedule'
    assert remediation_type_for('DIAGNOSTIC_MODEL_ERROR') == 'code'


def test_shift_create_and_bulk_writes_block_inactive_and_unreasoned_leave(h):
    workspace = h.workspace()
    inactive_person, on_leave_person = h.seed['people'][:2]
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, inactive_person).active = False
        db.add(m.Availability(
            person_id=on_leave_person,
            department_id=h.seed['department_id'],
            start=aware(start),
            end=aware(end),
            kind='approved_leave',
            private_reason='Synthetic private leave note',
            recorded_by=h.seed['identities']['coordinator'],
        ))
        org = db.get(m.Organisation, h.seed['organisation_id'])
        org.input_revision += 1
        org.availability_revision += 1

    base_payload = {
        'workspace_id': workspace['id'],
        'assignment_type_id': h.seed['type'],
        'location_id': h.seed['locations'][0],
        'service_ids': [h.seed['services'][0]],
        'start': start,
        'end': end,
    }

    # Interactive shift.create blocks PERSON_INACTIVE (even with an override reason).
    refused = h.command('coordinator', 'shift.create', {
        **base_payload,
        'participants': [{'person_id': inactive_person, 'start': start, 'end': end}],
    }, revision=workspace['revision'], status=422)
    assert refused['error']['code'] == 'EDIT_INVALID'
    assert any(f['code'] == 'PERSON_INACTIVE' for f in refused['error']['details']['findings'])

    refused_with_reason = h.command('coordinator', 'shift.create', {
        **base_payload,
        'participants': [{'person_id': inactive_person, 'start': start, 'end': end}],
        'override_reason': 'Attempting override for inactive person',
    }, revision=workspace['revision'], status=422)
    assert refused_with_reason['error']['code'] == 'EDIT_INVALID'

    # Interactive shift.create also blocks unreasoned on-leave assignment.
    refused_leave = h.command('coordinator', 'shift.create', {
        **base_payload,
        'participants': [{'person_id': on_leave_person, 'start': start, 'end': end}],
    }, revision=workspace['revision'], status=422)
    assert refused_leave['error']['code'] == 'PERSON_UNAVAILABLE'

    # Bulk shift.create blocks PERSON_INACTIVE (never silently assigned on bulk writes).
    bulk_body = {
        'reason': 'Synthetic bulk assignment gate check',
        'items': [{
            'item_kind': 'shift.create',
            'target_id': workspace['id'],
            'expected_revision': workspace['revision'],
            'payload': {
                **base_payload,
                'participants': [{'person_id': inactive_person, 'start': start, 'end': end}],
            },
        }],
    }
    preview = h.client('coordinator').post('/api/commands/preview', json={
        'kind': 'bulk.apply', 'payload': bulk_body,
    })
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body['counts']['problem'] == 1
    assert body['items'][0]['issues'][0]['code'] == 'EDIT_INVALID'


def test_canonical_rule_version_and_remediation_type_across_all_surfaces(h):
    p0, p1 = h.seed['people'][:2]
    # Create a mandatory rule (rev 1) that will be breached when p0 works 2 shifts in a week.
    rule = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': p0})
    w = h.workspace()
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', people=[p0])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[p0])['workspace']
    checked = h.lifecycle(w, 'validate')['workspace']
    findings = checked['validation']['findings']
    rule_finding = next(f for f in findings if f.get('rule_id') == rule['id'])
    assert rule_finding['rule_version'] == rule['revision']
    assert rule_finding['remediation_type'] == 'schedule'

    # Substance identity ignores rule_version and remediation_type.
    stripped = {k: v for k, v in rule_finding.items() if k not in {'rule_version', 'remediation_type'}}
    assert finding_key(rule_finding) == finding_key(stripped)

    # Surface 2: Fix list (full & lean) and summary observations.
    summary = h.get('coordinator', f"/api/workspaces/{w['id']}/summary")
    obs = next(o for o in summary['observations'] if o.get('rule_id') == rule['id'])
    assert obs['rule_version'] == rule['revision']
    assert obs['remediation_type'] == 'schedule'

    fix_lean = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list?view=lean")
    cause_lean = next(c for c in fix_lean['causes'] if c.get('rule_id') == rule['id'])
    assert cause_lean['rule_version'] == rule['revision']
    assert cause_lean['remediation_type'] == 'schedule'

    fix_full = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list?view=full")
    cause_full = next(c for c in fix_full['causes'] if c['id'] == cause_lean['id'])
    assert cause_full['rule_version'] == rule['revision']
    assert cause_full['remediation_type'] == 'schedule'

    # Surface 3: rule-map and rules-explained.
    rmap = h.get('coordinator', f"/api/workspaces/{w['id']}/rule-map")
    rmap_entry = next(r for r in rmap['rules'] if r['id'] == rule['id'])
    assert rmap_entry['rule_version'] == rule['revision']
    assert rmap_entry['remediation_type'] == 'schedule'
    assert rmap_entry['status']['errors'] >= 1

    explained = h.get('coordinator', f"/api/workspaces/{w['id']}/rules-explained")
    exp_entry = next(r for r in explained['rules'] if r['rule_id'] == rule['id'])
    assert exp_entry['rule_version'] == rule['revision']
    assert exp_entry['remediation_type'] == 'schedule'
    assert exp_entry['finding_counts']['errors'] >= 1

    # Surface 4: fill-options propagates rule_version and remediation_type.
    empty_shift = h.shift(checked, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])
    fill = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': w['id'],
        'shift_id': empty_shift['shift_id'],
        'expected_revision': empty_shift['workspace']['revision'],
    })
    assert fill.status_code == 200, fill.text
    p0_row = next(c for c in fill.json()['candidates'] if c['person_id'] == p0)
    fill_finding = next(f for f in p0_row['findings'] if f.get('rule_id') == rule['id'])
    assert fill_finding['rule_version'] == rule['revision']
    assert fill_finding['remediation_type'] == 'schedule'


def test_staff_view_and_exports_project_redacted_canonical_findings(h):
    from types import SimpleNamespace
    from apps.api.services.schedule_view import staff_safe_findings

    p0, p1 = h.seed['people'][:2]
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    # Create advisory rules + target-cover duty type so genuine canonical findings survive publication cleanly:
    # 1) Advisory max_duties on p0 (produces own-session canonical MAX_DUTIES finding for p0 with rule_version)
    # 2) Advisory max_duties on p1 (produces colleague finding for p1 — must NEVER leak to p0)
    # 3) Duty type with advisory target=2 (produces department-level COVERAGE_TARGET finding — must NEVER leak to staff)
    r_p0 = h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': p0}, severity='advisory')
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': p1}, severity='advisory')
    target_type = h.configure('assignment_types', {
        'name': 'Synthetic Target Cover Duty',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'target': 2}]},
    })['record']['id']

    w = h.workspace('Synthetic Published Findings Rota')
    s1 = h.shift(w, typ=target_type, start=start, end=end, people=[p0])
    s2 = h.shift(s1['workspace'], typ=target_type, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[p1])
    issued = h.publish(s2['workspace'])
    pub_id = issued['publication_id']

    # Surface 5: Staff view returns safe, redacted canonical findings for own session only.
    staff_resp = h.get('staff', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    assert len(staff_resp['findings']) == 1
    own_finding = staff_resp['findings'][0]
    assert own_finding['code'] == 'MAX_DUTIES'
    assert own_finding['person_id'] == p0
    assert own_finding['shift_id'] == s1['shift_id']
    assert own_finding['rule_id'] == r_p0['id']
    assert own_finding['rule_version'] == r_p0['revision']
    assert own_finding['remediation_type'] == 'override'
    assert all(f.get('person_id') == p0 for f in staff_resp['findings'])

    # Verify strict privacy redaction of UNAVAILABLE leave notes and coordinator override reasons.
    secret_note_p0 = 'CONFIDENTIAL_P0_MEDICAL_NOTE'
    secret_note_p1 = 'CONFIDENTIAL_P1_PRIVATE_NOTE'
    secret_override = 'COORDINATOR_INTERNAL_OVERRIDE_REASON'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).leave_reason_display = 'details'
        db.add(m.Availability(
            person_id=p0, department_id=h.seed['department_id'],
            start=aware(start), end=aware(end), kind='approved_leave',
            private_reason=secret_note_p0, recorded_by=h.seed['identities']['coordinator'],
        ))
        db.add(m.Availability(
            person_id=p1, department_id=h.seed['department_id'],
            start=aware('2026-10-05T08:00:00+02:00'), end=aware('2026-10-05T12:00:00+02:00'),
            kind='approved_leave', private_reason=secret_note_p1,
            recorded_by=h.seed['identities']['coordinator'],
        ))
    raw_sensitive = [
        {
            'code': 'UNAVAILABLE', 'severity': 'error',
            'message': f'Do not leak {secret_note_p0} or {secret_override}',
            'shift_id': s1['shift_id'], 'person_id': p0,
            'start': start, 'end': end, 'rule_id': None, 'rule_version': None,
            'remediation_type': 'override',
            'detail': {'override_reason': secret_override, 'note': secret_note_p0},
        },
        {
            'code': 'UNAVAILABLE', 'severity': 'error',
            'message': f'Colleague secret {secret_note_p1}',
            'shift_id': s2['shift_id'], 'person_id': p1,
            'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00',
            'rule_id': None, 'rule_version': None, 'remediation_type': 'override',
            'detail': {'note': secret_note_p1},
        },
        {
            'code': 'COVERAGE_GAP', 'severity': 'error',
            'message': 'Department staffing gap',
            'shift_id': s1['shift_id'], 'person_id': None,
            'start': start, 'end': end, 'rule_id': 'rule-cover', 'rule_version': 3,
            'remediation_type': 'schedule',
        },
    ]
    with transaction(h.app.state.engine) as db:
        staff_actor = SimpleNamespace(
            identity_id=h.seed['identities']['staff'],
            organisation_id=h.seed['organisation_id'],
            department_id=h.seed['department_id'],
            person_id=p0,
            roles=frozenset({'staff'}),
            permits=lambda *roles: 'staff' in roles,
        )
        redacted = staff_safe_findings(db, staff_actor, raw_sensitive, own_shift_ids={s1['shift_id']})
    redacted_text = json.dumps(redacted)
    assert len(redacted) == 1
    assert redacted[0]['code'] == 'UNAVAILABLE'
    assert redacted[0]['person_id'] == p0
    assert redacted[0]['remediation_type'] == 'override'
    assert redacted[0].get('detail') is None
    assert secret_note_p0 not in redacted_text
    assert secret_note_p1 not in redacted_text
    assert secret_override not in redacted_text

    # Surface 6a: Server HTML print renders canonical validation findings summary and redacts for staff.
    team_print = h.client('coordinator').get(f'/api/reports/{pub_id}?format=print&layout=week&on=2026-10-04')
    assert team_print.status_code == 200
    assert 'Validation findings' in team_print.text
    assert 'MAX_DUTIES' in team_print.text
    assert f'v{r_p0["revision"]}' in team_print.text
    assert 'override' in team_print.text
    assert 'style=' not in team_print.text

    staff_print = h.client('staff').get(f'/api/reports/{pub_id}?format=print&layout=week&on=2026-10-04')
    assert staff_print.status_code == 200
    assert 'Validation findings' in staff_print.text
    assert 'MAX_DUTIES' in staff_print.text
    assert 'SCOPED_COVERAGE_GAP' not in staff_print.text
    assert 'COVERAGE_TARGET' not in staff_print.text
    assert 'style=' not in staff_print.text
    # One identity on every surface.
    with transaction(h.app.state.engine) as db:
        canonical = next(f for f in db.get(m.Publication, pub_id).validation['findings']
                         if f['code'] == 'MAX_DUTIES' and f['person_id'] == p0)['finding_key']
    assert f'data-finding-key="{canonical}"' in team_print.text
    assert own_finding['finding_key'] == canonical
    assert f'data-finding-key="{canonical}"' in staff_print.text
    with transaction(h.app.state.engine) as db:
        colleague_keys = {f['finding_key'] for f in db.get(m.Publication, pub_id).validation['findings']
                          if f['person_id'] != p0}
    assert colleague_keys
    names = [person['display_name'] for person in h.snapshot(w)['people'].values() if person['id'] != p0]
    for private in (p1, *names, *colleague_keys):
        assert private not in json.dumps(staff_resp['findings'])
        assert private not in staff_print.text

    # Surface 6b: Schedule CSV export appends Validation findings section when include_findings=True without breaking default CSV.
    pub_meta = h.get('coordinator', f'/api/publications/{pub_id}')['publication']
    source = {
        'kind': 'published', 'id': pub_id, 'sequence': pub_meta['sequence'],
        'current': pub_meta['current'], 'in_force_until': pub_meta['effective_until'] or pub_meta['ends_on'],
    }
    plain_csv = h.client('coordinator').post(s.SCHEDULE_EXPORT_PATH, json={
        'source': source, 'format': 'csv', 'grouping': 'day',
    })
    assert plain_csv.status_code == 200
    assert 'Validation findings' not in plain_csv.text

    with_findings_csv = h.client('coordinator').post(s.SCHEDULE_EXPORT_PATH, json={
        'source': source, 'format': 'csv', 'grouping': 'day', 'include_findings': True,
    })
    assert with_findings_csv.status_code == 200
    rows = list(csv.reader(StringIO(with_findings_csv.content.decode('utf-8-sig'), newline='')))
    assert ['Validation findings'] in rows
    idx = rows.index(['Validation findings'])
    assert canonical in {row[export_files.FINDING_COLUMNS.index('Finding key')] for row in rows[idx + 2:] if row}
    assert tuple(rows[idx + 1]) == export_files.FINDING_COLUMNS
    finding_rows = rows[idx + 2:]
    assert any(r[0] == 'MAX_DUTIES' and r[3] == str(r_p0['revision']) and r[4] == 'override' for r in finding_rows)

    staff_findings_csv = h.client('staff').post(s.SCHEDULE_EXPORT_PATH, json={
        'source': source, 'format': 'csv', 'grouping': 'day', 'include_findings': True,
    })
    assert staff_findings_csv.status_code == 200
    srows = list(csv.reader(StringIO(staff_findings_csv.content.decode('utf-8-sig'), newline='')))
    sidx = srows.index(['Validation findings'])
    sfindings = srows[sidx + 2:]
    own = dict(zip(export_files.FINDING_COLUMNS, sfindings[0]))
    assert len(sfindings) == 1 and own['Code'] == 'MAX_DUTIES' and own['Session ID'] == s1['shift_id']
    assert own['Person'] == dict(zip(srows[0], srows[1]))['Person'] != ''


def test_evidence_state_separates_missing_records_from_records_that_rule_a_person_out(h):
    from packages.domain.validation import qualification_evidence_state, record_completeness_issues
    person = h.seed['people'][0]
    snapshot = h.snapshot(h.shift(h.workspace(), people=[person])['workspace'])
    snapshot['policies'] = []
    snapshot.pop('_person_rows', None)  # Rows are edited in place below; read them, not the index.
    [shift] = snapshot['shifts']
    definition = shift['type_snapshot']['definition']
    a, b = aware(shift['start']), aware(shift['end'])

    def states():
        return {f['code']: qualification_evidence_state(snapshot, person, shift, f)
                for f in qualification_failures(snapshot, person, shift, definition, a, b)}

    def finding():
        return next(f for f in evaluate(snapshot, explain_findings=False)['findings'] if f['code'] == 'NOT_ELIGIBLE')

    def pool():
        return {row['code']: row for row in record_completeness_issues(snapshot, [shift])}

    eligibilities, memberships = snapshot['eligibilities'], snapshot['memberships']
    snapshot['eligibilities'] = [row for row in eligibilities if row['person_id'] != person]
    assert states() == {'ELIGIBILITY_MISSING': 'unknown'}
    assert finding()['evidence_state'] == 'unknown' and 'evidence_state' not in finding()['detail']
    missing = pool()['ELIGIBILITY_MISSING']
    assert missing['evidence_state'] == 'unknown'

    # The same clinic with an ended record is confirmed, not missing.
    snapshot['eligibilities'] = [{**row, 'ends_on': '2026-10-01'} for row in eligibilities]
    assert states() == {'ELIGIBILITY_MISSING': 'confirmed_ineligible'}
    assert finding()['evidence_state'] == 'confirmed_ineligible'
    assert pool()['ELIGIBILITY_ENDED']['evidence_state'] == 'confirmed_ineligible'
    snapshot['eligibilities'] = eligibilities

    # No rank on file cannot confirm that the rank is refused; a recorded other rank does.
    definition['allowed_category_ids'] = ['another-rank']
    assert states() == {'RANK_NOT_ALLOWED': 'confirmed_ineligible'}
    snapshot['memberships'] = [row for row in memberships if row['person_id'] != person]
    assert states() == {'MEMBERSHIP_MISSING': 'unknown', 'RANK_NOT_ALLOWED': 'unknown'}
    assert finding()['evidence_state'] == 'unknown'
    snapshot['people'][person]['active'] = False
    assert states() == {'PERSON_INACTIVE': 'confirmed_ineligible'}

    # The pool issue keeps its identity as people's records are filled in.
    snapshot['people'][person]['active'] = True
    snapshot['memberships'], definition['allowed_category_ids'] = memberships, []
    snapshot['eligibilities'] = []
    everyone = pool()['ELIGIBILITY_MISSING']
    assert everyone['sample_person_ids'] != missing['sample_person_ids']
    assert everyone['finding_key'] == missing['finding_key']


def test_precheck_groups_carry_evidence_state_and_owner_only_when_known():
    from packages.domain.solver_progress import precheck_issues
    known = {'code': 'PROGRAMME_MISSING', 'evidence_state': 'confirmed_ineligible',
             'owner_roles': ['programme_lead'], 'remediation_path': 'People'}
    [group] = precheck_issues([known, {**known, 'evidence_state': 'unknown'}, known], 'unresolved')
    assert (group['evidence_state'], group['owner_roles'], group['remediation_path']) == (
        'unknown', ['programme_lead'], 'People')
    assert 'finding_key' not in group
    s.AutoschedulePrecheckIssue.model_validate(group)
    [plain] = precheck_issues([{'code': 'TIME_OVERLAP'}], 'protected')
    assert not {'evidence_state', 'owner_roles', 'remediation_path'} & (
        plain.keys() | s.AutoschedulePrecheckIssue.model_validate(plain).model_dump().keys())


def test_materialized_keys_match_every_observation_without_changing_the_input():
    import copy
    from packages.domain.validation import finding_observations, materialize_finding_keys
    child = {'code': 'SCOPED_COVERAGE_GAP', 'severity': 'error', 'start': 'a', 'end': 'b',
             'detail': {'required': 2, 'available': 1}}
    parent = {**child, 'shift_id': 's', 'person_id': None, 'rule_id': 'r', 'detail': {'derived_findings': [child]}}
    source = [parent, {**parent, 'detail': None}]
    before = copy.deepcopy(source)
    keyed = materialize_finding_keys(source)
    assert source == before
    observations = list(finding_observations({'findings': keyed}))
    assert len(observations) == 3
    # The abbreviated child is read in its parent's context, so all three belong to one issue.
    assert {f['finding_key'] for f in observations} == {public_finding_key(parent)}


def test_whole_partial_scoped_and_quota_checks_publish_the_same_keys(h):
    from packages.domain.validation import finding_observations, rotation_leave_findings
    from packages.domain.validation_scope import evaluate_assignments
    person = h.seed['people'][0]
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': person})
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
              'comparison': 'minimum', 'amount': 9}, {'person_id': person})
    snapshot = h.snapshot(h.shift(h.workspace(), people=[person])['workspace'])
    [first] = snapshot['shifts']
    second = {**deepcopy(first), 'id': 'second'}
    snapshot.update(shifts=[first, second], focus_ids=[first['id'], 'second'],
        rotations=[{'id': 'rotation', 'person_id': person, 'rotation_type_id': 'leave-type',
                    'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}],
        rotation_types={'leave-type': {'leave_policy': 'not_allowed'}},
        rotation_leave_availability=[{'id': 'away', 'person_id': person, 'kind': 'recorded_leave',
                                      'start': first['start'], 'end': first['end']}])
    scope = {'shifts': {first['id'], 'second'}, 'people': {person}}

    def published(findings):
        rows = list(finding_observations({'findings': findings}))
        assert rows and all(row['finding_key'] == public_finding_key(row) for row in rows)
        return {(row['code'], row['rule_id'], row['shift_id'], row['person_id'], row['start']): row['finding_key']
                for row in rows}

    whole = published(evaluate(snapshot)['findings'])
    parts = evaluate({**snapshot, '_partial': scope})
    partial = published([*parts['session_findings'], *parts['person_findings']])
    assert {'TIME_OVERLAP', 'MAX_DUTIES', 'QUOTA_BELOW_MINIMUM'} <= {code for code, *_ in partial}
    assert partial.items() <= whole.items()
    assert published(evaluate_assignments(snapshot, scope)['findings']) == partial
    assert published(evaluate(snapshot, quota_only=True)['findings']).items() <= whole.items()
    assert published(rotation_leave_findings(snapshot)).items() <= whole.items()


def test_partial_improvement_keeps_the_same_finding_and_constraint():
    from packages.domain.feasibility import _comparison_parts, compare_findings
    from packages.domain.validation import materialize_finding_keys
    gap = {'code': 'SCOPED_COVERAGE_GAP', 'severity': 'error', 'shift_id': 's', 'person_id': None, 'rule_id': 'r',
           'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}
    two, one = materialize_finding_keys([{**gap, 'detail': {'required': 2, 'available': n}} for n in (0, 1)])
    assert two['finding_key'] == one['finding_key']
    assert _comparison_parts(two)[0] == _comparison_parts(one)[0]
    assert compare_findings({'findings': [two]}, {'findings': [one]})['new_or_worse_findings'] == []
    assert len(compare_findings({'findings': [one]}, {'findings': [two]})['new_or_worse_findings']) == 1


def test_one_companion_does_not_resolve_a_gap_that_needs_two(h):
    from packages.domain.rota_summary import issue_key
    from .test_browser_rule_catalogue import catalogue_rule, line
    trigger, companion, _ = h.seed['people']
    rule = catalogue_rule(h, 'companion_cover', [line({'min': {'value': 2, 'level': 'mandatory'}},
        who={'conditions': [{'field': 'person_ids', 'values': [companion]}]},
        settings={'minimum_cover': {'when_person_ids': [trigger]}})])
    saved = h.shift(h.workspace(), people=[trigger])
    w = saved['workspace']
    finding = next(f for f in w['validation']['findings'] if f['rule_id'] == rule['id'])
    for key in (issue_key(finding), finding['finding_key']):
        reply = h.client('coordinator').post('/api/planner/fill-options', json={
            'workspace_id': w['id'], 'shift_id': saved['shift_id'], 'expected_revision': w['revision'],
            'finding_key': key})
        assert reply.status_code == 200, reply.text
        eligible = [c for c in reply.json()['candidates'] if c['status'] in ('ok', 'warn')]
        assert eligible and all(c['resolves'] is False for c in eligible)


def test_shared_finding_key_holds_nothing_the_staff_row_hides(h):
    from types import SimpleNamespace
    from apps.api.services.schedule_view import staff_safe_findings
    person, colleague, other = h.seed['people'][:3]
    base = {'code': 'MAX_DUTIES', 'severity': 'warning', 'message': 'Too many duties', 'shift_id': 'own',
            'person_id': person, 'rule_id': 'rule', 'rule_version': 1,
            'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}
    actor = SimpleNamespace(identity_id=h.seed['identities']['staff'], organisation_id=h.seed['organisation_id'],
                            department_id=h.seed['department_id'], person_id=person, roles=frozenset({'staff'}),
                            permits=lambda *roles: 'staff' in roles)

    def shown(finding):
        with transaction(h.app.state.engine) as db:
            [row] = staff_safe_findings(db, actor, [finding], own_shift_ids={'own'})
        return row

    # Hidden detail never changes the key, so the key cannot confirm a guess about it.
    first, second = (shown({**base, 'detail': {'partner_id': pid}}) for pid in (colleague, other))
    assert first == second and colleague not in json.dumps(first)
    # It can be rebuilt from the row staff read, and planners get the same one.
    assert first['finding_key'] == public_finding_key(first) == public_finding_key(base)
    assert public_finding_key({**base, 'start': '2026-10-04T09:00:00+02:00'}) != first['finding_key']
    # Staff are told a turn is out of order, not which check said so: neither does the key.
    turns = {shown({**base, 'code': code})['finding_key'] for code in DUTY_TURN_CODES}
    assert turns == {public_finding_key({**base, 'code': 'DUTY_ALTERNATION_SPLIT'})}


def _stored_before_keys(finding):
    """The finding as an earlier version stored it, at every depth."""
    if isinstance(finding, dict):
        return {k: _stored_before_keys(v) for k, v in finding.items() if k not in {'finding_key', 'evidence_state'}}
    return [_stored_before_keys(v) for v in finding] if isinstance(finding, list) else finding


def _keyed(shift, person, **values):
    from packages.domain.validation import materialize_finding_keys
    child = {'code': 'RANK_NOT_ALLOWED', 'severity': 'error', 'rule_id': None, 'shift_id': shift, 'person_id': person,
             'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00', 'detail': {'required': 1}, **values}
    [finding] = materialize_finding_keys([{**child, 'code': 'UNAVAILABLE', 'detail': {'derived_findings': [child]}}])
    return finding


def test_issues_from_a_check_stored_before_keys_can_still_be_resolved(monkeypatch):
    from types import SimpleNamespace
    from apps.api.errors import Problem
    from apps.api.services import issues
    fresh = _keyed('one', 'a', evidence_state='confirmed_ineligible')
    stored = _stored_before_keys(fresh)
    workspace = SimpleNamespace(validation={'fingerprint': 'old', 'findings': [stored]})
    monkeypatch.setattr(issues, 'fingerprint', lambda db, w: 'current')
    monkeypatch.setattr(issues, 'domain_snapshot', lambda db, w: {})
    monkeypatch.setattr(issues, 'evaluate', lambda source: {'findings': [fresh]})
    assert issues.chosen(None, workspace, [issues.issue_key(stored)]) == [stored]
    fresh['severity'] = 'warning'
    with pytest.raises(Problem) as error:
        issues.chosen(None, workspace, [issues.issue_key(stored)])
    assert error.value.code == 'STALE_CHECK'


def test_first_edit_after_a_check_stored_before_keys_sends_only_what_changed():
    from types import SimpleNamespace
    from apps.api.services.planning import edit_delta
    findings = [_keyed('one', 'a'), _keyed('two', 'b')]

    def sent(after):
        delta = edit_delta({'workspace': {'revision': 1}, 'shifts': []}, SimpleNamespace(revision=2, validation={}),
                           [{'id': 'one', 'participants': [{'person_id': 'a'}]}], [],
                           {'findings': _stored_before_keys(findings)}, {'findings': after}, current_fingerprint='current')
        return {row['shift_id'] for row in delta['findings']['items']}

    assert sent(findings) == {'one'}
    assert sent([findings[0], {**findings[1], 'severity': 'warning'}]) == {'one', 'two'}


def test_receipt_from_before_finding_keys_is_checked_again(h):
    from apps.api.services import planning
    from apps.api.services.rota_summary import reusable_check
    from packages.domain.validation import ENGINE_VERSION
    workspace = h.shift(h.workspace(), people=[])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        options = db.get(m.Department, row.department_id).generation_defaults
        current = planning.revalidate(db, row, include_internal=True)
        assert current['findings'] and all(f['finding_key'] for f in current['findings'])
        assert reusable_check(row.validation, current['fingerprint'], options)
        stale = {**row.validation, 'engine_version': 'manual-core-74', 'findings': [
            {k: v for k, v in f.items() if k not in {'finding_key', 'evidence_state'}} for f in row.validation['findings']]}
        assert not reusable_check(stale, current['fingerprint'], options)
        row.validation = stale
        again = planning.revalidate(db, row, reuse=True)
        assert again['engine_version'] == ENGINE_VERSION
        assert [f['finding_key'] for f in again['findings']] == [f['finding_key'] for f in current['findings']]


def test_one_finding_key_reads_everywhere_and_targets_the_same_finding(h):
    from packages.domain.rota_summary import issue_key
    person = h.seed['people'][0]
    rule = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {}, severity='advisory')
    w = h.workspace('Synthetic shared finding key')
    for day in ('04', '05'):
        w = h.shift(w, start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00', people=[person])['workspace']
    finding = next(f for f in h.detail(w)['workspace']['validation']['findings'] if f['rule_id'] == rule['id'])
    key, raw = finding['finding_key'], issue_key(finding)
    assert key != raw

    # Read: every fix-list part names the finding by the planner's key; cause lists keep the issue key.
    summary = h.get('coordinator', f"/api/workspaces/{w['id']}/summary")
    [listed] = [f for f in summary['findings'] if f['rule_id'] == rule['id']]
    assert (listed['key'], listed['finding_key']) == (raw, key)
    [observed] = [o for o in summary['observations'] if o['rule_id'] == rule['id']]
    assert (observed['issue_key'], observed['finding_key']) == (raw, key)
    [task] = [t for t in summary['repair_tasks'] if observed['id'] in t['observation_ids']]
    assert raw in task['finding_keys'] and key in task['canonical_finding_keys']
    fix_list = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list?view=full")
    [cause] = [c for c in fix_list['causes'] if raw in c['finding_keys']]
    assert {(row['issue_key'], row['finding_key']) for row in cause['evidence']} == {(raw, key)}

    # Target: either key finds it for a fill and for a rule adjustment; a key of nothing does not.
    def fill(finding_key):
        return h.client('coordinator').post('/api/planner/fill-options', json={
            'workspace_id': w['id'], 'shift_id': finding['shift_id'] or h.detail(w)['shifts'][0]['id'],
            'expected_revision': w['revision'], 'finding_key': finding_key})

    def adjust(finding_key, status=200):
        return h.command('coordinator', 'workspace.rule_adjust', {
            'policy_id': rule['id'], 'mode': 'set', 'amount': 3, 'finding_key': finding_key,
            'reason': 'Allow this week'}, w['id'], w['revision'], status=status)

    assert fill('0' * 64).json()['error']['code'] == 'ISSUE_GONE'
    assert adjust('0' * 64, status=409)['error']['code'] == 'STALE_FINDING'
    replies = [fill(k) for k in (key, raw)]
    assert [r.status_code for r in replies] == [200, 200], [r.text for r in replies]
    assert replies[0].json()['candidates'] == replies[1].json()['candidates']
    for each in (key, raw):
        adjusted = adjust(each)['workspace']
        assert len(adjusted['rule_adjustments']) == 1
        w = h.command('coordinator', 'workspace.undo', {'reason': 'Undo the allowance'},
                      adjusted['id'], adjusted['revision'])['workspace']
        assert not w['rule_adjustments']

    # Published: planners, staff and every export give the same key.
    _assert_published_readers_give(h, h.publish(w)['publication_id'], rule['id'], key)


def test_rota_published_before_finding_keys_reads_with_the_same_key_everywhere(h):
    from packages.domain.validation import finding_observations
    person = h.seed['people'][0]
    rule = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {}, severity='advisory')
    w = h.workspace('Synthetic rota published before finding keys')
    for day in ('04', '05'):
        w = h.shift(w, start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00', people=[person])['workspace']
    [key] = [f['finding_key'] for f in w['validation']['findings'] if f['rule_id'] == rule['id']]
    stored = []

    def issue_as_before(_mapper, _connection, publication):
        # An issued check cannot be edited, so it is written the way the earlier version wrote it.
        old = _stored_before_keys({**publication.validation, 'engine_version': 'manual-core-74'})
        first = next(f for f in old['findings'] if f['rule_id'] == rule['id'])
        old['findings'].append({**first, 'code': 'UNAVAILABLE', 'rule_id': None, 'detail': {'derived_findings': [first]}})
        publication.validation = old
        stored.append(deepcopy(old))

    event.listen(m.Publication, 'before_insert', issue_as_before)
    try:
        pub_id = h.publish(w)['publication_id']
    finally:
        event.remove(m.Publication, 'before_insert', issue_as_before)
    [old] = stored
    assert 'finding_key' not in json.dumps(old)

    _assert_published_readers_give(h, pub_id, rule['id'], key)
    planner = h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')['findings']
    assert all(f['finding_key'] == public_finding_key(f) for f in finding_observations({'findings': planner}))
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, pub_id).validation == old  # Reading never rewrites the issued check.


def _assert_published_readers_give(h, pub_id, rule_id, key):
    """Planner and staff schedules, both prints, CSV and XLSX all name the rule's one finding by `key`."""
    import io
    import zipfile
    for reader in ('coordinator', 'staff'):
        shown = h.get(reader, '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')['findings']
        assert [f.get('finding_key') for f in shown if f['rule_id'] == rule_id] == [key]
    for reader in ('coordinator', 'staff'):
        printed = h.client(reader).get(f'/api/reports/{pub_id}?format=print&layout=week&on=2026-10-04')
        assert f'data-finding-key="{key}"' in printed.text
    publication = h.get('coordinator', f'/api/publications/{pub_id}')['publication']
    source = {'kind': 'published', 'id': pub_id, 'sequence': publication['sequence'], 'current': publication['current'],
              'in_force_until': publication['effective_until'] or publication['ends_on']}
    for shape in ({'format': 'csv', 'grouping': 'day'}, {'format': 'xlsx'}):
        exported = h.client('coordinator').post(s.SCHEDULE_EXPORT_PATH, json={
            'source': source, 'include_findings': True, **shape})
        assert exported.status_code == 200, exported.text
        body = exported.content
        if shape['format'] == 'xlsx':
            with zipfile.ZipFile(io.BytesIO(body)) as book:
                body = b''.join(book.read(name) for name in book.namelist() if name.endswith('.xml'))
        assert key.encode() in body


def test_saved_acknowledgement_hash_is_unchanged_by_the_published_key():
    import hashlib
    from packages.domain.rota_summary import fix_list, issue_key
    finding = {'code': 'MAX_DUTIES', 'severity': 'warning', 'message': 'Too many duties', 'shift_id': 'x', 'person_id': 'p',
               'rule_id': 'r', 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00', 'detail': None}
    [cause] = fix_list({'findings': [finding], 'coverage': []}, {
        'sessions': [], 'places_filled': 0, 'places_needed': 0, 'places_open': 0})['causes']
    # As hashed before rows had two keys: `finding_key` held the issue key and there was no `issue_key`.
    before = [{**{k: v for k, v in row.items() if k != 'issue_key'}, 'finding_key': issue_key(finding)}
              for row in cause['evidence']]
    assert cause['evidence_hash'] == hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()


@pytest.mark.parametrize('seed', range(6))
def test_record_completeness_asks_once_for_duties_that_share_an_answer(h, monkeypatch, seed):
    """Grouping duties changes the work, never the issues: records end inside the rota and duties differ in every
    way that qualification reads."""
    from packages.domain import validation
    from tests.scheduler_departments import department
    data, info = department(h, seed, people=14, days=14, rules='none')
    rng = Random(seed)
    data['programmes'] = {name: {'id': name, 'name': name, 'active': True, 'ends_on': ends}
                          for name, ends in (('first', None), ('second', '2026-10-12'))}
    data['programme_memberships'] = [
        {'id': f'{pid}-{name}', 'person_id': pid, 'programme_id': name, 'department_id': None}
        for pid in data['people'] for name in ('first', 'second') if rng.random() < .5]
    days = rng.sample([f'2026-10-{day:02}' for day in range(4, 20)], 4)
    for name in ('memberships', 'eligibilities', 'programme_memberships'):
        for row in data[name]:
            if rng.random() < .4:
                row[rng.choice(('starts_on', 'ends_on'))] = rng.choice(days)
    for person in rng.sample(list(data['people'].values()), 3):
        person.update(active=False, inactive_from=rng.choice(days))
    ranks = sorted({row['category_id'] for row in data['memberships']})
    for shift in data['shifts']:
        definition = shift['type_snapshot']['definition']
        change = rng.randrange(6)
        if change == 0:
            shift['required_programme_ids'] = [rng.choice(('first', 'second'))]
        elif change == 1:
            definition['required_programme_ids'] = [rng.choice(('first', 'second'))]
        elif change == 2:
            definition['supervision'] = {'programme_required': True, 'trainee_category_ids': [rng.choice(ranks)]}
        elif change == 3:
            definition['allowed_category_ids'] = [rng.choice(ranks)]
    data.pop('_person_rows', None)  # Rows were edited in place.
    offered = {(shift['id'], pid) for shift in data['shifts'] for pid in data['people'] if rng.random() < .3}
    grouped, asked = validation._completeness_peers, []
    answer = validation.qualification_failures
    monkeypatch.setattr(validation, 'qualification_failures', lambda *args: asked.append(1) or answer(*args))

    def issues(population_filter, peers):
        asked.clear()
        monkeypatch.setattr(validation, '_completeness_peers', peers)
        return validation.record_completeness_issues(data, data['shifts'], population_filter=population_filter), len(asked)

    def one_by_one(source, shifts):
        return [peer for shift in shifts for peer in grouped(source, [shift])]

    for population_filter in (None, lambda shift, pid: (shift['id'], pid) in offered):
        expected, every_duty = issues(population_filter, one_by_one)
        found, once = issues(population_filter, grouped)
        # Effective record states are part of the grouped answer. Keep this explicit so a
        # future grouping change cannot silently choose a different duty's state per person.
        expected_programme_states = [
            (row['assignment_type_id'], row.get('effective_state_counts'), row.get('effective_state'))
            for row in expected if row['code'] == 'PROGRAMME_MISSING'
        ]
        found_programme_states = [
            (row['assignment_type_id'], row.get('effective_state_counts'), row.get('effective_state'))
            for row in found if row['code'] == 'PROGRAMME_MISSING'
        ]
        assert found_programme_states == expected_programme_states
        assert found == expected and len({row['code'] for row in found}) >= 3
        assert once < every_duty


def test_record_completeness_population_filter_is_order_independent_for_effective_states(monkeypatch):
    """S1(K1, historical), S2(K2, missing), S3(K1, historical) stays stable when grouped."""
    from packages.domain import validation

    person_id = 'p1'
    historical_programme = 'K1'
    missing_programme = 'K2'
    data = {
        'organisation': {'timezone': 'UTC'},
        'workspace': {'department_id': 'd1', 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'},
        'people': {person_id: {'id': person_id, 'active': True}},
        'types': {'duty-type': {'definition': {}}},
        'memberships': [], 'eligibilities': [], 'grants': [], 'availability': [],
        'rotations': [], 'mentorships': [], 'programme_memberships': [],
        'programmes': {
            historical_programme: {'id': historical_programme, 'active': True, 'starts_on': '2020-01-01'},
            missing_programme: {'id': missing_programme, 'active': True, 'starts_on': '2020-01-01'},
        },
    }
    first = {
        'id': 'template-1', 'start': '2026-10-02T08:00:00Z', 'end': '2026-10-02T12:00:00Z',
        'assignment_type_id': 'duty-type', 'service_ids': [], 'participants': [],
        'type_snapshot': {'definition': {}},
    }
    second = {**first, 'id': 'template-2'}
    data['programme_memberships'] = [{
        'id': 'historical-membership', 'person_id': person_id, 'programme_id': historical_programme,
        'department_id': None, 'starts_on': '2020-01-01', 'ends_on': '2026-10-01',
    }]

    shifts = []
    for index, (source, programme_id) in enumerate(((first, historical_programme),
                                                    (second, missing_programme),
                                                    (first, historical_programme))):
        shift = deepcopy(source)
        shift['id'] = f'S{index + 1}'
        shift['type_snapshot']['definition']['required_programme_ids'] = [programme_id]
        shift['participants'] = []
        shifts.append(shift)
    data['shifts'] = shifts

    monkeypatch.setattr(
        validation,
        'qualification_failures',
        lambda _data, _pid, shift, _definition, _a, _b: [{
            'code': 'PROGRAMME_MISSING', 'department_id': 'd1',
            'programme_ids': [historical_programme if shift['id'] != 'S2' else missing_programme],
        }],
    )

    grouped_peers = validation._completeness_peers

    def one_by_one(source, duties):
        return [peer for duty in duties for peer in grouped_peers(source, [duty])]

    def population_filter(shift, pid):
        return shift['id'] in {'S2', 'S3'}

    monkeypatch.setattr(validation, '_completeness_peers', one_by_one)
    one_by_one_result = validation.record_completeness_issues(
        data, shifts, population_filter=population_filter,
    )
    monkeypatch.setattr(validation, '_completeness_peers', grouped_peers)
    grouped = validation.record_completeness_issues(
        data, shifts, population_filter=population_filter,
    )
    assert grouped == one_by_one_result
    programme_issue = next(row for row in grouped if row['code'] == 'PROGRAMME_MISSING')
    assert programme_issue['evidence_state'] == 'unknown'
    assert programme_issue['effective_state_counts'] == {'missing': 1}


def test_record_completeness_work_does_not_grow_with_repeated_duties(h, monkeypatch):
    from packages.domain import validation
    from tests.scheduler_departments import department
    data, _ = department(h, 0, people=14, days=28, rules='none')
    asked = []
    answer = validation.qualification_failures
    monkeypatch.setattr(validation, 'qualification_failures', lambda *args: asked.append(1) or answer(*args))
    validation.record_completeness_issues(data, data['shifts'])
    assert len(data['shifts']) == 28 * 3
    assert len(asked) == len(data['people']) * 3  # no record starts or ends in these weeks: one answer per duty type


def test_duties_share_a_completeness_answer_only_when_every_record_it_reads_is_the_same(h):
    from packages.domain import validation
    from tests.scheduler_departments import department
    data, _ = department(h, 0, people=4, days=7, rules='none')
    data['memberships'][0]['ends_on'] = '2026-10-10'
    data.pop('_person_rows', None)
    duty = data['shifts'][0]
    duty['type_snapshot']['definition']['supervision'] = {'programme_required': True, 'trainee_category_ids': ['one']}

    def groups(edit):
        other = deepcopy(duty)
        edit(other, other['type_snapshot']['definition'])
        return len(validation._completeness_peers(data, [duty, other]))

    def move(day):
        return lambda shift, _: shift.update(start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00')

    assert groups(lambda shift, _: shift.update(id='another')) == 1
    assert groups(move('09')) == 1  # the last day of the membership that ends
    for edit in (move('10'),
                 lambda shift, _: shift.update(service_ids=['another']),
                 lambda shift, _: shift.update(assignment_type_id='another'),
                 lambda shift, _: shift.update(programme_required=True),
                 lambda shift, _: shift.update(required_programme_ids=['one']),
                 lambda _, definition: definition.update(programme_required=True),
                 lambda _, definition: definition.update(required_programme_ids=['one']),
                 lambda _, definition: definition.update(allowed_category_ids=['one']),
                 lambda _, definition: definition['supervision'].update(programme_required=False),
                 lambda _, definition: definition['supervision'].update(trainee_category_ids=['two'])):
        assert groups(edit) == 2


def test_a_programme_that_ends_only_in_todays_list_separates_the_duties_around_its_end(h):
    """A rota with a saved baseline reads programme dates from today's list, not from the list it was saved with."""
    from packages.domain import validation
    from tests.scheduler_departments import department
    data, _ = department(h, 0, people=4, days=7, rules='none')
    programme = {'id': 'one', 'name': 'one', 'active': True, 'ends_on': None}
    data['programmes'], data['_duty_programmes'] = {'one': programme}, {'one': {**programme, 'ends_on': '2026-10-08'}}
    data['programme_memberships'] = [{'id': f'{pid}-one', 'person_id': pid, 'programme_id': 'one', 'department_id': None}
                                     for pid in data['people']]
    data.pop('_person_rows', None)
    before = data['shifts'][0]
    before['required_programme_ids'] = ['one']
    before.update(start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00')
    after = {**deepcopy(before), 'id': 'after', 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00'}

    def codes(shifts):
        return {row['code'] for row in validation.record_completeness_issues(data, shifts)}

    assert 'PROGRAMME_MISSING' not in codes([before])
    assert 'PROGRAMME_MISSING' in codes([after]) and 'PROGRAMME_MISSING' in codes([before, after])

"""#4779: programme eligibility limits explain the missing programme across rota check, candidate list and Fix list."""
import copy
import json
import subprocess
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import staffing
from apps.api.services.schedule_view import staff_safe_findings
from packages.contracts import schemas as s
from packages.domain.rota_summary import fix_list, fix_list_context, rota_summary
from packages.domain.validation import (
    INELIGIBLE_DUTY_MESSAGE,
    evaluate,
    not_eligible_message,
    programme_missing_message,
    required_programme_names,
)


def test_programme_missing_message_and_department_visibility():
    base = s.FINDING_MESSAGES['PROGRAMME_MISSING']
    assert programme_missing_message() == base
    assert programme_missing_message(['', '  ']) == base
    assert programme_missing_message(['Track A']) == f'{base}: Track A'
    assert programme_missing_message(['Track A', 'Track A']) == f'{base}: Track A'
    assert programme_missing_message(['Track A', 'Track B']) == f'{base}: Track A or Track B'
    assert programme_missing_message(['Track A', 'Track B', 'Track C']) == f'{base}: Track A, Track B or Track C'
    assert programme_missing_message(['A', 'B', 'C', 'D', 'E']) == f'{base}: A, B, C, or 2 more'

    # Only same-department or org-wide programme names are disclosed.
    data = {
        'programmes': {
            'p-own': {'id': 'p-own', 'name': 'Own Track', 'department_id': 'dept-a'},
            'p-org': {'id': 'p-org', 'name': 'Org Track', 'department_id': None},
            'p-other': {'id': 'p-other', 'name': 'Private Other Dept Track', 'department_id': 'dept-b'},
        },
    }
    assert required_programme_names(data, ['p-own', 'p-org', 'p-other'], department_id='dept-a') == [
        'Own Track', 'Org Track',
    ]

    # Non-programme failures return None so callers retain exact existing wording.
    assert not_eligible_message({'qualification_failures': ['RANK_NOT_ALLOWED']}) is None
    assert not_eligible_message({'qualification_failures': ['ELIGIBILITY_MISSING']}) is None
    assert not_eligible_message({'qualification_failures': ['MEMBERSHIP_MISSING']}) is None
    assert not_eligible_message({'qualification_failures': ['PROGRAMME_MISSING']}) == base
    assert not_eligible_message({
        'qualification_failures': ['PROGRAMME_MISSING'],
        'required_programme_names': ['Track A'],
    }) == f'{base}: Track A'


def _three_surfaces(h, duty_type_id, outsider_id, *, with_policy=False):
    """Read rota check, candidate list (fill-options), and Fix list (full & lean) for the same person and duty."""
    if with_policy:
        h.policy({'kind': 'min_rest', 'hours': 11})

    # 1) Candidate list (fill-options) on an open session
    open_ws = h.shift(h.workspace('Open for candidates'), typ=duty_type_id, people=[])
    open_shift_id = open_ws['shift_id']
    resp = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': open_ws['workspace']['id'],
        'shift_id': open_shift_id,
        'expected_revision': open_ws['workspace']['revision'],
        'person_id': outsider_id,
    })
    assert resp.status_code == 200, resp.text
    candidate = resp.json()['candidates'][0]

    # 2) Rota check + Fix list (full & lean) on a draft where the outsider is assigned
    assigned_ws = h.shift(h.workspace('Assigned outsider'), typ=duty_type_id, people=[outsider_id])['workspace']
    snap = h.snapshot(assigned_ws)
    before_snap = copy.deepcopy(snap)
    checked = evaluate(snap)
    assert snap == before_snap  # zero caller snapshot mutation

    detail = h.detail(assigned_ws)
    check_findings = [f for f in checked['findings'] if f['code'] == 'NOT_ELIGIBLE' and f['person_id'] == outsider_id]
    api_findings = [f for f in detail['workspace']['validation']['findings']
                    if f['code'] == 'NOT_ELIGIBLE' and f['person_id'] == outsider_id]

    full_resp = h.client('coordinator').get(f"/api/workspaces/{assigned_ws['id']}/fix-list?view=full")
    lean_resp = h.client('coordinator').get(f"/api/workspaces/{assigned_ws['id']}/fix-list?view=lean")
    assert full_resp.status_code == 200, full_resp.text
    assert lean_resp.status_code == 200, lean_resp.text

    full_causes = [c for c in full_resp.json()['causes']
                   if outsider_id in c['person_ids'] and any(e['code'] == 'NOT_ELIGIBLE' for e in c['evidence'])]
    lean_causes = [c for c in lean_resp.json()['causes'] if c['id'] in {x['id'] for x in full_causes}]
    return {
        'check': check_findings,
        'api_check': api_findings,
        'candidate': candidate,
        'fix_full': full_causes,
        'fix_lean': lean_causes,
        'workspace': assigned_ws,
    }


@pytest.mark.parametrize('with_policy', [False, True], ids=['fast-path', 'validator-path'])
@pytest.mark.parametrize('named_count', [0, 1, 2], ids=['any-programme', 'one-programme', 'two-programmes'])
def test_whole_duty_programme_limit_agrees_across_rota_check_candidates_and_fix_list(h, named_count, with_policy):
    outsider, member = h.seed['people'][:2]
    prog_a = h.configure('programmes', {'name': 'Synthetic Residency Track A', 'starts_on': '2020-01-01'})['record']
    prog_b = h.configure('programmes', {'name': 'Synthetic Fellowship Track B', 'starts_on': '2020-01-01'})['record']
    required = [prog_a, prog_b][:named_count]
    required_ids = [p['id'] for p in required]
    expected_msg = programme_missing_message([p['name'] for p in required])

    # Member is enrolled in prog_a (still eligible — wording only, who may work does not change).
    h.configure('programme_memberships', {
        'person_id': member, 'programme_id': prog_a['id'],
        'starts_on': '2020-01-01', 'ends_on': '2030-01-01',
    })

    duty_type = h.configure('assignment_types', {
        'name': f'Whole-duty programme clinic ({named_count})',
        'starts_on': '2020-01-01',
        'definition': {
            'purpose': 'staffed',
            'requirements': [{'minimum': 1}],
            'programme_required': True,
            'required_programme_ids': required_ids,
        },
    })['record']['id']

    surfaces = _three_surfaces(h, duty_type, outsider, with_policy=with_policy)

    # 1) Rota check (domain + API detail)
    [check_f] = surfaces['check']
    [api_f] = surfaces['api_check']
    assert check_f['message'] == api_f['message'] == expected_msg
    assert check_f['detail']['qualification_failures'] == ['PROGRAMME_MISSING']
    assert [hint['action'] for hint in check_f['fix_hints']] == ['open_programmes']
    assert check_f['fix_hints'][0]['prefill']['person_id'] == outsider
    if required_ids:
        assert check_f['detail']['programme_ids'] == required_ids
        assert check_f['detail']['required_programme_names'] == [p['name'] for p in required]
        assert check_f['fix_hints'][0]['prefill']['programme_ids'] == required_ids
    else:
        assert 'programme_ids' not in check_f['detail']

    # 2) Candidate list (fill-options)
    cand = surfaces['candidate']
    assert cand['status'] == 'blocked'
    [prog_cand_f] = [f for f in cand['findings'] if f['code'] == 'PROGRAMME_MISSING']
    assert prog_cand_f['message'] == expected_msg
    assert cand['reason_short'] == expected_msg

    # 3) Fix list (full & lean)
    [full_cause] = surfaces['fix_full']
    [lean_cause] = surfaces['fix_lean']
    assert full_cause['sentence'] == lean_cause['sentence'] == expected_msg
    assert full_cause['action']['kind'] == lean_cause['action']['kind'] == 'open_programmes'
    assert lean_cause['action']['label'] == s.FIX_ACTION_LABELS['open_programmes']
    assert full_cause['action']['scope']['person_ids'] == [outsider]
    assert full_cause['action']['scope']['prefills'][0]['person_id'] == outsider
    if required_ids:
        assert full_cause['action']['scope']['prefills'][0]['programme_ids'] == required_ids
    assert full_cause['evidence'][0]['message'] == expected_msg
    assert full_cause['evidence'][0]['reason'] == expected_msg

    # Enrolled member stays eligible (who may work did not change).
    member_ws = h.shift(h.workspace('Member ok'), typ=duty_type, people=[member])['workspace']
    member_check = evaluate(h.snapshot(member_ws))
    assert not [f for f in member_check['findings'] if f['code'] == 'NOT_ELIGIBLE']


@pytest.mark.parametrize('with_policy', [False, True], ids=['fast-path', 'validator-path'])
def test_trainee_only_programme_limit_agrees_across_rota_check_candidates_and_fix_list(h, with_policy):
    outsider_trainee, senior = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == outsider_trainee)):
            row.category_id = h.seed['trainee_category']
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    duty_type = h.configure('assignment_types', {
        'name': 'Trainee programme ward round',
        'starts_on': '2020-01-01',
        'definition': {
            'purpose': 'staffed',
            'requirements': [{'minimum': 1}],
            'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': None,
                'programme_required': True,
            },
        },
    })['record']['id']

    expected_msg = s.FINDING_MESSAGES['PROGRAMME_MISSING']
    surfaces = _three_surfaces(h, duty_type, outsider_trainee, with_policy=with_policy)

    [check_f] = surfaces['check']
    [api_f] = surfaces['api_check']
    assert check_f['message'] == api_f['message'] == expected_msg
    assert check_f['detail']['qualification_failures'] == ['PROGRAMME_MISSING']
    assert [hint['action'] for hint in check_f['fix_hints']] == ['open_programmes']
    assert check_f['fix_hints'][0]['prefill']['person_id'] == outsider_trainee

    cand = surfaces['candidate']
    assert cand['status'] == 'blocked'
    [prog_cand_f] = [f for f in cand['findings'] if f['code'] == 'PROGRAMME_MISSING']
    assert prog_cand_f['message'] == expected_msg
    assert cand['reason_short'] == expected_msg

    [full_cause] = surfaces['fix_full']
    [lean_cause] = surfaces['fix_lean']
    assert full_cause['sentence'] == lean_cause['sentence'] == expected_msg
    assert full_cause['action']['kind'] == lean_cause['action']['kind'] == 'open_programmes'
    assert full_cause['evidence'][0]['message'] == expected_msg
    assert full_cause['evidence'][0]['reason'] == expected_msg

    # Non-trainee without programme membership remains eligible on trainee-only duty.
    senior_ws = h.shift(h.workspace('Senior ok'), typ=duty_type, people=[senior])['workspace']
    assert not [f for f in evaluate(h.snapshot(senior_ws))['findings'] if f['code'] == 'NOT_ELIGIBLE']


@pytest.mark.parametrize('failure_kind', ['rank', 'clinic', 'membership'])
def test_non_programme_eligibility_reasons_keep_exact_existing_wording(h, failure_kind):
    person, colleague = h.seed['people'][:2]
    duty_type = h.seed['type']
    if failure_kind == 'rank':
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.scalars(select(m.Membership).where(m.Membership.person_id == colleague)):
                row.category_id = h.seed['trainee_category']
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        duty_type = h.configure('assignment_types', {
            'name': 'Trainee-only rank clinic',
            'starts_on': '2020-01-01',
            'definition': {
                'purpose': 'staffed',
                'requirements': [{'minimum': 1}],
                'allowed_category_ids': [h.seed['trainee_category']],
            },
        })['record']['id']
        expected_code = 'RANK_NOT_ALLOWED'
    elif failure_kind == 'clinic':
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.scalars(select(m.Eligibility).where(m.Eligibility.person_id == person)):
                db.delete(row)
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        expected_code = 'ELIGIBILITY_MISSING'
    else:
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.scalars(select(m.Membership).where(m.Membership.person_id == person)):
                db.delete(row)
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        expected_code = 'MEMBERSHIP_MISSING'

    # Open session candidate check via check_people (works even when membership is deleted).
    open_ws = h.shift(h.workspace(f'Open {failure_kind}'), typ=duty_type, people=[])
    open_snap = h.snapshot(open_ws['workspace'])
    [cand], _ = staffing.check_people(open_snap, open_snap['shifts'][0], None, {person}, include_reason_short=True)
    assert cand['status'] == 'blocked'
    assert any(f['code'] == expected_code and f['message'] == s.FINDING_MESSAGES[expected_code] for f in cand['findings'])

    # Colleague covers minimum=1 so the finding is pure NOT_ELIGIBLE; exact existing text and action stay unchanged.
    assigned_ws = h.shift(h.workspace(f'Assigned {failure_kind}'), typ=duty_type, people=[colleague, person])['workspace']
    snap = h.snapshot(assigned_ws)
    ev = evaluate(snap)
    [check_f] = [f for f in ev['findings'] if f['code'] == 'NOT_ELIGIBLE' and f['person_id'] == person]
    assert check_f['message'] == INELIGIBLE_DUTY_MESSAGE
    assert 'fix_hints' not in check_f
    assert 'programme_ids' not in (check_f.get('detail') or {})

    ev['fix_list_context'] = fix_list_context(snap)
    fl = rota_summary(ev, snap['shifts'])['fix_list']
    [cause] = [c for c in fl['causes'] if any(e['code'] == 'NOT_ELIGIBLE' for e in c['evidence'])]
    assert cause['sentence'] == s.FINDING_MESSAGES['NOT_ELIGIBLE']
    assert cause['action']['kind'] != 'open_programmes'


def test_fix_list_keeps_programme_and_non_programme_ineligibility_separate_and_handles_legacy_checks(h):
    p_prog, p_rank, colleague = h.seed['people'][:3]
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == colleague)):
            row.category_id = h.seed['trainee_category']
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    prog = h.configure('programmes', {'name': 'Synthetic Core Programme', 'starts_on': '2020-01-01'})['record']
    h.configure('programme_memberships', {
        'person_id': colleague, 'programme_id': prog['id'],
        'starts_on': '2020-01-01', 'ends_on': '2030-01-01',
    })
    prog_type = h.configure('assignment_types', {
        'name': 'Programme clinic',
        'starts_on': '2020-01-01',
        'definition': {'purpose': 'staffed', 'requirements': [{'minimum': 1}],
                       'programme_required': True, 'required_programme_ids': [prog['id']]},
    })['record']['id']
    rank_type = h.configure('assignment_types', {
        'name': 'Trainee rank clinic',
        'starts_on': '2020-01-01',
        'definition': {'purpose': 'staffed', 'requirements': [{'minimum': 1}],
                       'allowed_category_ids': [h.seed['trainee_category']]},
    })['record']['id']

    ws = h.workspace('Mixed ineligibility')
    ws = h.shift(ws, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', typ=prog_type, people=[colleague, p_prog])['workspace']
    ws = h.shift(ws, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', typ=rank_type, people=[colleague, p_rank])['workspace']

    fl = h.client('coordinator').get(f"/api/workspaces/{ws['id']}/fix-list?view=full").json()
    ne_causes = [c for c in fl['causes'] if any(e['code'] == 'NOT_ELIGIBLE' for e in c['evidence'])]
    assert len(ne_causes) == 2
    by_person = {c['person_ids'][0]: c for c in ne_causes}
    assert by_person[p_prog]['sentence'] == f"{s.FINDING_MESSAGES['PROGRAMME_MISSING']}: {prog['name']}"
    assert by_person[p_prog]['action']['kind'] == 'open_programmes'
    assert by_person[p_rank]['sentence'] == s.FINDING_MESSAGES['NOT_ELIGIBLE']
    assert by_person[p_rank]['action']['kind'] != 'open_programmes'

    # A legacy stored check (old INELIGIBLE_DUTY_MESSAGE, no fix_hints) still renders the programme reason & action.
    legacy = {
        'findings': [{
            'code': 'NOT_ELIGIBLE', 'severity': 'error', 'person_id': p_prog, 'shift_id': 's-old',
            'rule_id': None, 'message': INELIGIBLE_DUTY_MESSAGE,
            'detail': {'qualification_failures': ['PROGRAMME_MISSING']},
        }],
        'fix_list_context': {'workspace': {'id': 'w-old', 'starts_on': '2026-10-01', 'ends_on': '2026-10-31'},
                             'people': {p_prog: 'Outsider'}, 'sessions': {}, 'sources': {}},
    }
    legacy_causes = fix_list(legacy, {'places_filled': 0, 'places_needed': 0, 'places_open': 0})['causes']
    assert legacy_causes[0]['sentence'] == s.FINDING_MESSAGES['PROGRAMME_MISSING']
    assert legacy_causes[0]['action']['kind'] == 'open_programmes'
    assert legacy_causes[0]['evidence'][0]['reason'] == s.FINDING_MESSAGES['PROGRAMME_MISSING']


def test_staff_safe_findings_preserves_required_programme_names(h):
    person = h.seed['people'][0]
    prog = h.configure('programmes', {'name': 'Synthetic Staff Programme', 'starts_on': '2020-01-01'})['record']
    duty_type = h.configure('assignment_types', {
        'name': 'Staff prog clinic',
        'starts_on': '2020-01-01',
        'definition': {'purpose': 'staffed', 'requirements': [{'minimum': 1}],
                       'programme_required': True, 'required_programme_ids': [prog['id']]},
    })['record']['id']
    ws = h.shift(h.workspace('Staff safe prog'), typ=duty_type, people=[person])['workspace']
    checked = evaluate(h.snapshot(ws))
    with transaction(h.app.state.engine) as db:
        actor = SimpleNamespace(
            id='staff-reader', organisation_id=h.seed['organisation_id'],
            department_id=h.seed['department_id'], person_id=person, roles=['staff'],
            permits=lambda *roles: 'staff' in roles,
        )
        safe = staff_safe_findings(db, actor, checked['findings'], person_id=person)
    [row] = [f for f in safe if f['code'] == 'NOT_ELIGIBLE']
    assert row['message'] == f"{s.FINDING_MESSAGES['PROGRAMME_MISSING']}: {prog['name']}"
    assert row['detail'] == {
        'qualification_failures': ['PROGRAMME_MISSING'],
        'required_programme_names': [prog['name']],
    }


def test_client_findings_module_preserves_named_programme_on_both_panel_and_picker(client_modules):
    expected_named = f"{s.FINDING_MESSAGES['PROGRAMME_MISSING']}: Track A or Track B"
    panel = [{
        'code': 'NOT_ELIGIBLE', 'severity': 'error', 'message': expected_named,
        'detail': {
            'qualification_failures': ['PROGRAMME_MISSING'],
            'required_programme_names': ['Track A', 'Track B'],
        },
    }]
    picker = [{
        'code': 'PROGRAMME_MISSING', 'severity': 'error', 'message': expected_named,
        'detail': {'required_programme_names': ['Track A', 'Track B']},
    }]
    picker_plain = [{
        'code': 'PROGRAMME_MISSING', 'severity': 'error', 'message': expected_named, 'detail': None,
    }]
    script = (
        f"const m=await import({json.dumps((client_modules / 'findings.js').as_uri())});"
        "const i=JSON.parse(process.argv[1]);"
        "const panelOut=m.plainFindings({findings:i.panel}).findings[0].message;"
        "const pickerOut=m.plainFindings({findings:i.picker}).findings[0].message;"
        "const pickerPlainOut=m.plainFindings({findings:i.pickerPlain}).findings[0].message;"
        "const sayOut=m.sayFinding(i.picker[0]);"
        "console.log(JSON.stringify([panelOut,pickerOut,pickerPlainOut,sayOut]));"
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script,
         json.dumps({'panel': panel, 'picker': picker, 'pickerPlain': picker_plain})],
        capture_output=True, text=True, check=True, timeout=15,
    )
    assert json.loads(out.stdout) == [expected_named, expected_named, expected_named, expected_named]

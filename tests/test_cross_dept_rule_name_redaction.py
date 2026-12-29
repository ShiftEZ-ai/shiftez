"""#4893: cross-department rest and next-day findings keep rule names and IDs private."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from apps.api.services.schedule_view import staff_safe_findings

from .test_cross_rota_scoped_rest_safety import (
    A, B, LATE, MORNING, limited, published_elsewhere, rota,
)


PRIVATE_RULE = "Synthetic Department B private rest policy"


def _cross_department_case(h, limit, *, local_people=None):
    late, day, code = limited(h, 'rest for every duty' if limit == 'rest' else 'no day duty after a late')
    with transaction(h.app.state.engine, write=True) as db:
        policy = db.scalar(select(m.Policy).order_by(m.Policy.created_at.desc(), m.Policy.id.desc()))
        policy_id = policy.id
        db.get(m.Policy, policy_id).name = PRIVATE_RULE
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    foreign = ('Department B rota', A, LATE, late)
    local = ('Department A rota', B, MORNING, day)
    published_elsewhere(h, foreign, h.seed['people'][0], owner='the other department')
    workspace = rota(h, *local, local_people or [h.seed['people'][0]])
    return workspace, code, policy_id, day


def _assert_redacted(payload, policy_id, *, limit, expected_wording=True):
    blob = json.dumps(payload)
    assert PRIVATE_RULE not in blob, blob
    assert policy_id not in blob, blob
    if expected_wording:
        expected_prefix = (
            "Next-day rule of another department"
            if limit == "next-day"
            else "Rest rule of another department"
        )
        assert expected_prefix in blob, blob
        assert "duty in another department" in blob, blob
        assert "Move this duty, or ask the other department's coordinator." in blob, blob


@pytest.mark.parametrize('limit', ['rest', 'next-day'])
def test_cross_department_detail_fix_list_summary_and_submit_redact_across_roles(h, limit):
    workspace, code, policy_id, _ = _cross_department_case(h, limit)

    # Every reader role in Department A sees generic wording and zero rule name/ID disclosure.
    for role in ('coordinator', 'approver', 'auditor'):
        detail = h.client(role).get(f"/api/workspaces/{workspace['id']}")
        assert detail.status_code == 200, (role, detail.text)
        body = detail.json()
        _assert_redacted(body, policy_id, limit=limit)
        finding = next(row for row in body['workspace']['validation']['findings'] if row['code'] == code)
        assert finding['severity'] == 'error'
        assert finding['rule_id'] is None
        assert 'other_duty' not in (finding.get('detail') or {})

        for path in (
            f"/api/workspaces/{workspace['id']}/fix-list?view=lean",
            f"/api/workspaces/{workspace['id']}/fix-list?view=full",
            f"/api/workspaces/{workspace['id']}/summary?view=full",
            f"/api/workspaces/{workspace['id']}/summary?view=causes",
        ):
            reply = h.client(role).get(path)
            assert reply.status_code == 200, (role, path, reply.text)
            data = reply.json()
            assert PRIVATE_RULE not in json.dumps(data), (role, path)
            assert policy_id not in json.dumps(data), (role, path)
            if '/fix-list' in path:
                assert data['summary']['submit_blocked'] is True
                assert any(c['level'] == 'must' and c['safety'] and not c['acknowledgeable']
                           for c in data['causes'])

    # Command surfaces (validate + submit refusal) stay fail-closed and fully redacted.
    validated = h.lifecycle(workspace, 'validate')
    _assert_redacted(validated, policy_id, limit=limit)
    refusal = h.lifecycle(workspace, 'submit', status=422)
    assert refusal['error']['code'] == 'VALIDATION_FAILED'
    _assert_redacted(refusal, policy_id, limit=limit)

    # Authoritative stored DB validation keeps its original rule identity intact.
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, workspace['id']).validation
        stored_finding = next(row for row in stored['findings'] if row['code'] == code)
        assert stored_finding['rule_id'] == policy_id


@pytest.mark.parametrize('limit', ['rest', 'next-day'])
def test_planner_fill_options_why_preview_and_suggestions_redact_rule_name_and_id(h, limit):
    workspace, code, policy_id, day = _cross_department_case(h, limit, local_people=[h.seed['people'][1]])
    shift = h.detail(workspace)['shifts'][0]
    tired = h.seed['people'][0]

    # Fill options: redacted, fail-closed (override_allowed=False), and batched (<= 1 Policy SELECT).
    policy_queries = []

    def count_policy_sql(_conn, _cursor, statement, _params, _context, _many):
        if 'FROM policies' in statement or 'from policies' in statement:
            policy_queries.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', count_policy_sql)
    try:
        response = h.client('coordinator').post('/api/planner/fill-options', json={
            'workspace_id': workspace['id'], 'expected_revision': workspace['revision'], 'shift_id': shift['id'],
        })
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', count_policy_sql)
    assert response.status_code == 200, response.text
    fill_body = response.json()
    candidate = next(row for row in fill_body['candidates'] if row['person_id'] == tired)
    assert code in {row['code'] for row in candidate['findings']}
    assert candidate['status'] == 'blocked'
    assert candidate['override_allowed'] is False
    _assert_redacted(candidate, policy_id, limit=limit)

    # Planner Why tab redacts rule name and ID cleanly.
    why_reply = h.client('coordinator').post('/api/planner/why', json={
        'workspace_id': workspace['id'],
        'expected_revision': workspace['revision'],
        'shift_ids': [shift['id']],
    })
    assert why_reply.status_code == 200, why_reply.text
    _assert_redacted(why_reply.json(), policy_id, limit=limit)

    # Planner preview redacts rule name and ID cleanly.
    preview_reply = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'shift.create',
        'expected_revision': workspace['revision'],
        'payload': {
            'workspace_id': workspace['id'],
            'assignment_type_id': day,
            'location_id': h.seed['locations'][0],
            'service_ids': [h.seed['services'][0]],
            'start': MORNING[0],
            'end': MORNING[1],
            'attributes': {},
            'participants': [{'person_id': tired, 'start': MORNING[0], 'end': MORNING[1]}],
        },
    })
    assert preview_reply.status_code == 200, preview_reply.text
    _assert_redacted(preview_reply.json(), policy_id, limit=limit)

    # Staffing suggestions redacts rule name and ID cleanly.
    sug_reply = h.client('coordinator').post('/api/planner/staffing-suggestions', json={
        'workspace_id': workspace['id'],
        'expected_revision': workspace['revision'],
        'shift_id': shift['id'],
    })
    assert sug_reply.status_code == 200, sug_reply.text
    _assert_redacted(sug_reply.json(), policy_id, limit=limit, expected_wording=False)


@pytest.mark.parametrize('limit', ['rest', 'next-day'])
def test_swap_refusal_staff_safe_findings_and_published_change_redact_rule_name_and_id(h, limit):
    tired, giver, _rested = h.seed['people']
    late, day, code = limited(h, 'rest for every duty' if limit == 'rest' else 'no day duty after a late')
    with transaction(h.app.state.engine, write=True) as db:
        policy = db.scalar(select(m.Policy).order_by(m.Policy.created_at.desc(), m.Policy.id.desc()))
        policy_id = policy.id
        policy.name = PRIVATE_RULE
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    published_elsewhere(h, ('Department B rota', A, LATE, late), tired, owner='the other department')
    current = rota(h, 'Department A rota', B, MORNING, day, [giver])
    issued = h.publish(current)['publication_id']
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, issued)
        shift = next(row for row in publication.snapshot['shifts']
                     if row['participants'] and row['participants'][0]['person_id'] == giver)
        result = swaps.Eligibility(db, publication).pair(
            shift['participants'][0]['id'], None, recipient_id=tired)
        assert not result['eligible']
        assert code in {row['code'] for row in result['findings']}
        assert PRIVATE_RULE not in json.dumps(result)
        assert policy_id not in json.dumps(result)

        # Staff-safe findings view also redacts rule name and rule ID cleanly.
        staff_actor = SimpleNamespace(
            organisation_id=h.seed['organisation_id'],
            department_id=h.seed['department_id'],
            identity_id=h.seed['identities']['staff'],
            person_id=tired,
            roles=frozenset({'staff'}),
            support_grant_id=None,
            permits=lambda *roles: bool(frozenset({'staff'}).intersection(roles)),
        )
        raw_finding = {
            'code': code,
            'severity': 'error',
            'message': PRIVATE_RULE,
            'shift_id': shift['id'],
            'person_id': tired,
            'start': MORNING[0],
            'end': MORNING[1],
            'rule_id': policy_id,
            'rule_version': 1,
            'detail': {'other_duty': {'rota': 'Department B rota'}},
        }
        staff_projected = staff_safe_findings(
            db, staff_actor, [raw_finding], own_shift_ids={shift['id']}, person_id=tired,
        )
        assert len(staff_projected) == 1
        assert staff_projected[0]['rule_id'] is None
        _assert_redacted(staff_projected, policy_id, limit=limit)


def test_rest_after_duty_run_from_other_department_is_redacted(h):
    from apps.api.services.finding_privacy import redact_validation
    workspace, _code, policy_id, _ = _cross_department_case(h, 'rest')
    with transaction(h.app.state.engine) as db:
        actor = SimpleNamespace(
            organisation_id=h.seed['organisation_id'],
            department_id=h.seed['department_id'],
            identity_id=h.seed['identities']['coordinator'],
        )
        payload = {
            'findings': [{
                'code': 'REST_AFTER_DUTY_RUN',
                'severity': 'error',
                'message': PRIVATE_RULE,
                'shift_id': 'shift-1',
                'person_id': h.seed['people'][0],
                'start': MORNING[0],
                'end': MORNING[1],
                'rule_id': policy_id,
                'rule_version': 2,
                'detail': {'run_days': 4, 'required_hours': 48, 'actual_hours': 24, 'line': 0, 'line_id': 'dept-b-line'},
            }],
            'fix_list_context': {
                'sources': {
                    json.dumps([policy_id, 0, 'min']): {
                        'kind': 'rest_after_duty_run',
                        'name': PRIVATE_RULE,
                        'line_id': 'dept-b-line',
                    }
                }
            },
        }
        redacted = redact_validation(db, actor, payload)
        _assert_redacted(redacted, policy_id, limit='rest')
        assert 'dept-b-line' not in json.dumps(redacted)
        assert redacted['findings'][0]['code'] == 'REST_AFTER_DUTY_RUN'
        assert redacted['findings'][0]['severity'] == 'error'
        assert redacted['findings'][0]['rule_id'] is None
        assert redacted['findings'][0]['detail']['required_hours'] == 48
        assert redacted['findings'][0]['detail']['actual_hours'] == 24


def test_same_department_and_org_wide_rules_keep_exact_names_and_ids(h):
    late, day, code = limited(h, 'rest for every duty')
    with transaction(h.app.state.engine, write=True) as db:
        policy = db.scalar(select(m.Policy).order_by(m.Policy.created_at.desc(), m.Policy.id.desc()))
        own_policy_id = policy.id
        db.get(m.Policy, own_policy_id).name = PRIVATE_RULE
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    workspace = h.workspace('Same department rota', A[0], B[1])
    workspace = h.shift(workspace, *LATE, people=[h.seed['people'][0]], typ=late)['workspace']
    workspace = h.shift(workspace, *MORNING, people=[h.seed['people'][0]], typ=day)['workspace']
    finding = next(row for row in h.detail(workspace)['workspace']['validation']['findings']
                   if row['code'] == code)
    assert PRIVATE_RULE in finding['message']
    assert finding['rule_id'] == own_policy_id

    # Org-wide rule (department_id=None) keeps its exact name and ID in validation and fix_list.
    from apps.api.services.finding_privacy import redact_fix_list, redact_validation
    org_policy_id = 'org-wide-rest-policy'
    org_policy_name = 'Synthetic organisation-wide rest standard'
    actor = SimpleNamespace(
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        identity_id=h.seed['identities']['coordinator'],
    )
    cache = {org_policy_id: (None, org_policy_name, {'rule': {'kind': 'min_rest', 'hours': 11}})}
    validation = {
        'findings': [{
            'code': 'MIN_REST',
            'severity': 'error',
            'message': org_policy_name,
            'rule_id': org_policy_id,
            'detail': {'required_hours': 11, 'actual_hours': 10},
        }],
        'fix_list_context': {
            'sources': {
                json.dumps([org_policy_id, None, None]): {
                    'kind': 'min_rest',
                    'name': org_policy_name,
                }
            }
        },
    }
    projected = redact_validation(object(), actor, validation, cache=cache)
    assert projected is validation
    assert projected['findings'][0]['message'] == org_policy_name
    assert projected['findings'][0]['rule_id'] == org_policy_id

    fix_list_payload = {
        'causes': [{
            'id': 'cause-1',
            'sentence': f'Conflict with {org_policy_name}',
            'meta': org_policy_name,
            'rule_lines': [{'rule_id': org_policy_id, 'name': org_policy_name}],
            'evidence': [validation['findings'][0]],
            'finding_keys': [f'MIN_REST|{org_policy_id}|s1|p1|t1'],
        }],
    }
    projected_fix = redact_fix_list(object(), actor, fix_list_payload, cache=cache)
    assert projected_fix is fix_list_payload
    assert projected_fix['causes'][0]['rule_lines'][0]['rule_id'] == org_policy_id


def test_batched_candidate_redaction_uses_single_policy_query(h):
    from apps.api.services.finding_privacy import redact_candidates
    _workspace, code, policy_id, _ = _cross_department_case(h, 'rest')
    actor = SimpleNamespace(
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        identity_id=h.seed['identities']['coordinator'],
    )
    candidates = [
        {
            'person_id': f'p-{idx}',
            'reason_short': PRIVATE_RULE,
            'findings': [{
                'code': code,
                'severity': 'error',
                'message': PRIVATE_RULE,
                'rule_id': policy_id,
                'detail': {'required_hours': 11, 'actual_hours': 10},
            }],
        }
        for idx in range(25)
    ]
    queries = []

    def track(_conn, _cursor, statement, _params, _context, _many):
        if 'FROM policies' in statement or 'from policies' in statement:
            queries.append(statement)

    with transaction(h.app.state.engine) as db:
        event.listen(h.app.state.engine, 'before_cursor_execute', track)
        try:
            projected = redact_candidates(db, actor, candidates)
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', track)

    assert len(queries) == 1, f"Expected 1 batched Policy query across 25 candidates, got {len(queries)}"
    assert len(projected) == 25
    assert PRIVATE_RULE not in json.dumps(projected)
    assert policy_id not in json.dumps(projected)

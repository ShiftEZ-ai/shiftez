"""#4893: cross-department rest and next-day findings keep rule names and IDs private."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from apps.api.services.schedule_view import staff_safe_findings

from .test_cross_rota_scoped_rest_safety import (
    A, B, LATE, MORNING, limited_with_policy, published_elsewhere, rota,
)


PRIVATE_RULE = "Synthetic Department B private rest policy"


def _private_limit(h, limit):
    rule = 'rest for every duty' if limit == 'rest' else 'no day duty after a late'
    late, day, code, policy_id = limited_with_policy(h, rule)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, policy_id).name = PRIVATE_RULE
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    return late, day, code, policy_id


def _cross_department_case(h, limit, *, local_people=None):
    late, day, code, policy_id = _private_limit(h, limit)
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


def test_private_rule_matches_the_finding_when_a_seeded_policy_has_a_later_timestamp(h):
    with transaction(h.app.state.engine, write=True) as db:
        seeded = db.scalar(select(m.Policy).where(m.Policy.department_id == h.seed['department_id']))
        seeded_id, seeded_name = seeded.id, seeded.name
        seeded.created_at = m.now() + timedelta(days=1)

    workspace, code, policy_id, _ = _cross_department_case(h, 'rest')
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, workspace['id']).validation
        finding = next(row for row in stored['findings'] if row['code'] == code)
        rule = db.get(m.Policy, finding['rule_id'])
        seeded = db.get(m.Policy, seeded_id)
        assert seeded.created_at > rule.created_at
        assert seeded.name == seeded_name
        assert (rule.id, rule.name) == (policy_id, PRIVATE_RULE)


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
        assert 'stood_on' not in (finding.get('detail') or {})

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
    late, day, code, policy_id = _private_limit(h, limit)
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
    late, day, code, own_policy_id = _private_limit(h, 'rest')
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


def test_score_uses_policy_ownership_when_a_local_line_id_matches_a_foreign_policy():
    from copy import deepcopy
    from unittest.mock import Mock

    from apps.api.services.finding_privacy import redact_validation, seed_policy_cache
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.score import schedule_score
    from tests.test_rule_catalogue_guard import catalogue, line
    from tests.test_schedule_score import data, shift

    local_line = line(numbers={'priority': {'value': -1, 'level': 'medium'}})
    local = catalogue('preferences', local_line)
    local['department_id'] = 'd'
    local['definition'] = PolicyDefinition.model_validate(local['definition']).model_dump(mode='json')
    source = data([shift('s1', 1, ['a'])], [local])
    source['people'] = {'a': source['people']['a']}
    original = deepcopy(source)
    score = schedule_score(source, {'coverage': [], 'findings': []})
    assert source == original
    actor = SimpleNamespace(department_id='d')
    db = SimpleNamespace(execute=Mock(return_value=[]))
    cache = {}
    seed_policy_cache(cache, source['policies'])
    foreign_id = local_line['id']
    assert foreign_id not in cache
    stored = deepcopy(score)
    projected = redact_validation(db, actor, {'score': score}, cache=cache)
    db.execute.assert_not_called()
    assert projected['score'] == stored
    [row] = projected['score']['contributions']
    assert (row['rule_id'], row['rule_source_id'], row['line_id']) == (local['id'], local['id'], foreign_id)
    other = SimpleNamespace(department_id='other')
    [masked] = redact_validation(db, other, {'score': score}, cache=cache)['score']['contributions']
    assert all(masked[field] is None for field in ('rule_id', 'rule_source_id', 'line_id', 'line', 'slot'))
    assert masked['points'] == row['points']
    assert score == stored

    # Only the real policy owns this finding, even when the local line has the same ID.
    db.execute.return_value = [SimpleNamespace(
        id=foreign_id, department_id=other.department_id, name=PRIVATE_RULE,
        definition={'rule': {'kind': 'min_rest', 'hours': 11}},
    )]
    finding = {'code': 'MIN_REST', 'severity': 'error', 'message': PRIVATE_RULE, 'rule_id': foreign_id, 'detail': {}}
    validation = {'findings': [finding], 'score': score}
    original_validation = deepcopy(validation)
    projected = redact_validation(db, actor, validation, cache=cache)
    db.execute.assert_called_once()
    [hidden] = projected['findings']
    assert hidden['severity'] == 'error' and hidden['rule_id'] is None
    assert PRIVATE_RULE not in hidden['message']
    assert projected['score'] == stored
    assert validation == original_validation


def test_seeded_policy_cache_avoids_db_queries_and_supports_stub_db(h):
    from apps.api.services.finding_privacy import (
        redact_candidates,
        redact_findings,
        redact_validation,
        seed_policy_cache,
    )

    workspace, code, foreign_id, _ = _cross_department_case(h, 'rest')
    own_policy = h.policy({'kind': 'min_rest', 'hours': 10})
    own_rule = own_policy['name']
    org_policy_id = 'org-wide-rest-policy'
    actor = SimpleNamespace(
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        identity_id=h.seed['identities']['coordinator'],
    )
    in_memory_policies = [
        {
            'id': foreign_id,
            'department_id': 'other-dept',
            'name': PRIVATE_RULE,
            'definition': {'rule': {'kind': 'min_rest', 'hours': 11}},
        },
        {
            'id': own_policy['id'],
            'department_id': h.seed['department_id'],
            'name': own_rule,
            'definition': {'rule': {'kind': 'min_rest', 'hours': 10}},
        },
        {
            'id': org_policy_id,
            'department_id': None,
            'name': 'Organisation rest rule',
            'definition': {'rule': {'kind': 'min_rest', 'hours': 9}},
        },
    ]
    candidates = [{
        'person_id': h.seed['people'][0],
        'reason_short': PRIVATE_RULE,
        'findings': [
            {'code': code, 'severity': 'error', 'message': PRIVATE_RULE, 'rule_id': foreign_id, 'detail': {}},
            {'code': code, 'severity': 'error', 'message': own_rule, 'rule_id': own_policy['id'], 'detail': {}},
            {'code': code, 'severity': 'error', 'message': 'Organisation rest rule', 'rule_id': org_policy_id, 'detail': {}},
        ],
    }]

    queries = []

    def track(_conn, _cursor, statement, _params, _context, _many):
        if 'FROM policies' in statement or 'from policies' in statement:
            queries.append(statement)

    # 1. Real SQLAlchemy session seeded from in-memory policies runs 0 extra Policy SELECTs.
    with transaction(h.app.state.engine) as db:
        seed_policy_cache(db, in_memory_policies)
        event.listen(h.app.state.engine, 'before_cursor_execute', track)
        try:
            projected = redact_candidates(db, actor, candidates)
            validation = redact_validation(db, actor, {'findings': candidates[0]['findings']})
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', track)

    assert queries == [], f"Expected 0 Policy SELECTs when seeded, got {len(queries)}"
    assert projected[0]['findings'][0]['rule_id'] is None
    assert PRIVATE_RULE not in json.dumps(projected)
    assert foreign_id not in json.dumps(projected)
    assert projected[0]['findings'][1]['rule_id'] == own_policy['id']
    assert projected[0]['findings'][2]['rule_id'] == org_policy_id
    assert validation['findings'][0]['rule_id'] is None

    # 2. Unseeded real session on non-rest findings runs 0 Policy SELECTs.
    with transaction(h.app.state.engine) as db:
        event.listen(h.app.state.engine, 'before_cursor_execute', track)
        try:
            non_rest = redact_validation(db, actor, {
                'findings': [
                    {'code': 'MAX_DUTIES', 'severity': 'warning', 'message': 'Too many duties',
                     'rule_id': own_policy['id'], 'detail': {}},
                ],
            })
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', track)

    assert queries == [], f"Expected 0 Policy SELECTs for non-rest findings, got {len(queries)}"
    assert non_rest['findings'][0]['rule_id'] == own_policy['id']

    # 3. Stub db without .execute (unit-test SimpleNamespace) never raises AttributeError
    #    and still redacts accurately from in-memory policies.
    stub_db = SimpleNamespace(scalar=lambda *args: None)
    stub_projected = redact_candidates(stub_db, actor, candidates, policies=in_memory_policies)
    assert stub_projected[0]['findings'][0]['rule_id'] is None
    assert PRIVATE_RULE not in json.dumps(stub_projected)
    assert stub_projected[0]['findings'][1]['rule_id'] == own_policy['id']
    # Unknown policy ID with stub db does not crash and fails closed.
    unseeded_stub = redact_findings(stub_db, actor, [{
        'code': 'MIN_REST', 'severity': 'error', 'message': f'{PRIVATE_RULE}: 8h rest',
        'rule_id': 'missing-id', 'outside_rota': True, 'detail': {'other_duty': 'Secret Ward'},
    }])
    assert unseeded_stub[0]['rule_id'] is None
    assert PRIVATE_RULE not in json.dumps(unseeded_stub)
    assert 'missing-id' not in json.dumps(unseeded_stub)
    assert 'other_duty' not in unseeded_stub[0]['detail']
    assert 'Rest rule of another department' in unseeded_stub[0]['message']
    assert workspace['id']


def test_deleted_or_unresolved_sibling_policy_fails_closed(h):
    from sqlalchemy import delete
    from apps.api.services.finding_privacy import (
        is_other_department_rest_finding,
        redact_candidates,
        redact_cause_summary,
        redact_findings,
        redact_fix_list,
        redact_validation,
        redact_why,
        seed_policy_cache,
    )

    workspace, code, foreign_id, _ = _cross_department_case(h, 'rest')
    own_policy = h.policy({'kind': 'min_rest', 'hours': 10})
    own_rule = own_policy['name']
    org_policy_id = 'org-wide-snapshot-rest-policy'

    # Remove the sibling policy row from the live policies table (simulating deleted / snapshot-only rule).
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.Policy).where(m.Policy.id == foreign_id))

    # Every API read surface on the stored workspace validation MUST still fail closed.
    for path in (
        f"/api/workspaces/{workspace['id']}",
        f"/api/workspaces/{workspace['id']}/fix-list?view=lean",
        f"/api/workspaces/{workspace['id']}/fix-list?view=full",
        f"/api/workspaces/{workspace['id']}/summary?view=full",
        f"/api/workspaces/{workspace['id']}/summary?view=causes",
    ):
        reply = h.client('coordinator').get(path)
        assert reply.status_code == 200, (path, reply.text)
        blob = json.dumps(reply.json())
        assert PRIVATE_RULE not in blob, (path, blob)
        assert foreign_id not in blob, (path, blob)
        assert 'other_duty' not in blob, (path, blob)
        assert 'stood_on' not in blob, (path, blob)
        if path.endswith(workspace['id']):
            assert 'Rest rule of another department' in blob, blob

    # Unresolved rule_id with db=None fails closed across every redaction surface and helper.
    actor = SimpleNamespace(department_id=h.seed['department_id'])
    deleted_id = 'deleted-sibling-id'
    deleted_finding = {
        'code': 'MIN_REST',
        'severity': 'error',
        'message': f'Sibling private rule: insufficient rest',
        'rule_id': deleted_id,
        'rule_name': 'Sibling private rule',
        'outside_rota': True,
        'issue_key': f'MIN_REST|{deleted_id}|shift-1|person-1|2026-10-10T12:00:00+00:00',
        'detail': {'other_duty': 'Secret Sibling Ward', 'stood_on': 'secret-sibling-shift'},
    }
    assert is_other_department_rest_finding(deleted_finding, {}, actor.department_id) is True

    proj_findings = redact_findings(None, actor, [deleted_finding])
    assert proj_findings[0]['rule_id'] is None
    assert 'Sibling private rule' not in json.dumps(proj_findings)
    assert deleted_id not in json.dumps(proj_findings)
    assert 'other_duty' not in proj_findings[0]['detail']
    assert 'stood_on' not in proj_findings[0]['detail']
    assert 'secret-sibling-shift' not in json.dumps(proj_findings)
    assert 'Rest rule of another department' in proj_findings[0]['message']

    proj_validation = redact_validation(None, actor, {
        'findings': [deleted_finding],
        'score': {
            'score': 59,
            'gate': {'code': 'MIN_REST', 'message': 'Sibling private rule: insufficient rest'},
            'why': [{'component': 'gate', 'rule_id': deleted_id,
                     'text': 'Capped at 59: not publishable until the rota check errors are fixed (Sibling private rule)'}],
            'contributions': [{'component': 'gate', 'rule_id': deleted_id,
                               'text': 'Capped at 59: not publishable until the rota check errors are fixed (Sibling private rule)'}],
            'people': {'p1': {'issues': [{'points': 41.0,
                                          'text': 'Capped at 59: not publishable until the rota check errors are fixed (Sibling private rule)'}]}},
        },
        'fix_list_context': {
            'sources': {
                json.dumps([deleted_id, None, None]): {'kind': 'min_rest', 'name': 'Sibling private rule'},
                deleted_id: {'kind': 'min_rest', 'name': 'Sibling private rule'},
            },
        },
    })
    assert 'Sibling private rule' not in json.dumps(proj_validation)
    assert deleted_id not in json.dumps(proj_validation)

    proj_fix = redact_fix_list(None, actor, {
        'causes': [{
            'id': 'cause-deleted',
            'rule_id': deleted_id,
            'sentence': 'Staff 01 blocked by Sibling private rule',
            'meta': '11–17 Oct 2026 · Sibling private rule',
            'finding_keys': [deleted_finding['issue_key']],
            'evidence': [deleted_finding],
        }],
    })
    assert 'Sibling private rule' not in json.dumps(proj_fix)
    assert deleted_id not in json.dumps(proj_fix)

    proj_summary = redact_cause_summary(None, actor, {
        'findings': [deleted_finding],
        'fix_list': {
            'causes': [{
                'id': 'cause-deleted',
                'rule_id': deleted_id,
                'sentence': 'Staff 01 blocked by Sibling private rule',
                'meta': '11–17 Oct 2026 · Sibling private rule',
                'evidence': [deleted_finding],
            }],
        },
    })
    assert 'Sibling private rule' not in json.dumps(proj_summary)
    assert deleted_id not in json.dumps(proj_summary)

    proj_candidates = redact_candidates(None, actor, [{
        'person_id': 'p1',
        'reason_short': 'Blocked by Sibling private rule',
        'findings': [deleted_finding],
    }])
    assert 'Sibling private rule' not in json.dumps(proj_candidates)
    assert deleted_id not in json.dumps(proj_candidates)

    proj_why = redact_why(None, actor, {'sessions': [{'shift_id': 's1', 'rows': [{'findings': [deleted_finding]}]}]})
    assert 'Sibling private rule' not in json.dumps(proj_why)
    assert deleted_id not in json.dumps(proj_why)

    # Snapshot-seeded own-department and org-wide rules stay visible even when deleted from live DB,
    # while snapshot-seeded foreign rules redact with their captured name.
    snapshot_cache = {}
    seed_policy_cache(snapshot_cache, [
        {'id': own_policy['id'], 'department_id': h.seed['department_id'], 'name': own_rule,
         'definition': {'rule': {'kind': 'min_rest', 'hours': 10}}},
        {'id': org_policy_id, 'department_id': None, 'name': 'Organisation rest rule',
         'definition': {'rule': {'kind': 'min_rest', 'hours': 9}}},
        {'id': foreign_id, 'department_id': 'other-dept', 'name': PRIVATE_RULE,
         'definition': {'rule': {'kind': 'min_rest', 'hours': 11}}},
    ])
    mixed = redact_findings(None, actor, [
        {'code': 'MIN_REST', 'severity': 'error', 'message': own_rule, 'rule_id': own_policy['id'], 'detail': {'stood_on': 'own-shift'}},
        {'code': 'MIN_REST', 'severity': 'error', 'message': 'Organisation rest rule', 'rule_id': org_policy_id, 'detail': {}},
        {'code': 'MIN_REST', 'severity': 'error', 'message': PRIVATE_RULE, 'rule_id': foreign_id,
         'detail': {'other_duty': 'Secret Ward', 'stood_on': 'resolved-sibling-shift'}},
    ], cache=snapshot_cache)
    assert mixed[0]['rule_id'] == own_policy['id'] and mixed[0]['message'] == own_rule
    assert mixed[0]['detail'].get('stood_on') == 'own-shift'
    assert mixed[1]['rule_id'] == org_policy_id and mixed[1]['message'] == 'Organisation rest rule'
    assert mixed[2]['rule_id'] is None and PRIVATE_RULE not in mixed[2]['message']
    assert 'other_duty' not in mixed[2]['detail'] and 'stood_on' not in mixed[2]['detail']
    assert 'resolved-sibling-shift' not in json.dumps(mixed[2])


def test_synthetic_non_policy_ids_are_preserved_while_unresolved_policies_fail_closed():
    from apps.api.services.finding_privacy import redact_fix_list, redact_validation

    actor = SimpleNamespace(department_id='dept-a')
    event_rule_id = 'event:2f3648b6-e06e-53e8-88f6-16b47bb5125e:353e4b20-785e-4123-9c7c-d6da443cb267:0'
    deleted_policy_id = 'deleted-sibling-policy-id'
    event_weight = {
        'rule_id': event_rule_id, 'severity': 'mandatory', 'strength': 'medium',
        'weight': 3, 'line': 0, 'slot': 'apply',
    }
    deleted_weight = {
        'rule_id': deleted_policy_id, 'severity': 'mandatory', 'strength': 'medium',
        'weight': 3, 'line': 0, 'slot': 'apply',
    }
    validation = {
        'findings': [
            {
                'code': 'MIN_REST', 'severity': 'error', 'rule_id': deleted_policy_id,
                'message': f'{PRIVATE_RULE}: insufficient rest', 'outside_rota': True,
                'detail': {'other_duty': 'Secret Ward'},
            },
        ],
        'score': {
            'score': 59,
            'gate': {'code': 'MIN_REST', 'message': f'{PRIVATE_RULE}: insufficient rest'},
            'why': [
                {'component': 'rules', 'rule_id': event_rule_id, 'text': 'Protected event time'},
                {'component': 'gate', 'rule_id': deleted_policy_id,
                 'text': f'Capped at 59: not publishable ({PRIVATE_RULE})'},
            ],
            'contributions': [
                {'component': 'rules', 'rule_id': event_rule_id, 'text': 'Protected event time'},
                {'component': 'gate', 'rule_id': deleted_policy_id,
                 'text': f'Capped at 59: not publishable ({PRIVATE_RULE})'},
            ],
            'rule_weights': [event_weight, deleted_weight],
        },
    }
    projected = redact_validation(None, actor, validation)
    # Synthetic blocking-event entry is preserved intact; deleted sibling policy fails closed.
    assert projected['score']['rule_weights'] == [event_weight]
    assert projected['score']['why'][0]['rule_id'] == event_rule_id
    assert projected['score']['why'][1]['rule_id'] is None
    assert PRIVATE_RULE not in json.dumps(projected)
    assert deleted_policy_id not in json.dumps(projected)

    # Validation containing only a synthetic blocking-event rule_weight stays identical.
    event_only = {'findings': [], 'score': {'rule_weights': [event_weight]}}
    assert redact_validation(None, actor, event_only) == event_only

    # Fix-list rule_lines preserve synthetic event entries while dropping deleted sibling policies.
    event_line = {'rule_id': event_rule_id, 'name': 'Department teaching'}
    deleted_line = {'rule_id': deleted_policy_id, 'name': PRIVATE_RULE}
    fix_list = {
        'causes': [{
            'id': 'mixed-cause',
            'rule_lines': [event_line, deleted_line],
            'evidence': [validation['findings'][0]],
        }],
    }
    projected_fix = redact_fix_list(None, actor, fix_list)
    assert projected_fix['causes'][0]['rule_lines'] == [event_line]
    assert PRIVATE_RULE not in json.dumps(projected_fix)
    assert deleted_policy_id not in json.dumps(projected_fix)


def test_malformed_legacy_finding_shapes_do_not_crash_redaction():
    from apps.api.services.finding_privacy import (
        redact_cause_summary,
        redact_findings,
        redact_fix_list,
        redact_result,
        redact_validation,
        redact_why,
    )

    foreign_id = 'foreign-rest-rule'
    actor = SimpleNamespace(department_id='dept-a')
    policies = [{
        'id': foreign_id,
        'department_id': 'dept-b',
        'name': PRIVATE_RULE,
        'definition': {'rule': {'kind': 'min_rest', 'hours': 11}},
    }]
    valid_sibling = {
        'code': 'MIN_REST',
        'severity': 'error',
        'message': f'Violated {PRIVATE_RULE}',
        'rule_id': foreign_id,
        'detail': {'other_duty': 'Secret Ward'},
    }
    malformed_findings = [
        {'code': 'QUOTA_BELOW_MINIMUM', 'message': 'Own', 'fix_hints': 3, 'detail': 42},
        {'code': 'MIN_REST', 'message': 'Legacy', 'rule_id': [], 'fix_hints': 3, 'detail': {'rule_lines': 99, 'derived_findings': 7}},
        {'code': [], 'message': 'Bad code', 'rule_id': foreign_id},
        valid_sibling,
    ]
    projected_findings = redact_findings(None, actor, malformed_findings, policies=policies)
    assert projected_findings[-1]['rule_id'] is None
    assert PRIVATE_RULE not in projected_findings[-1]['message']
    assert 'other_duty' not in projected_findings[-1]['detail']

    malformed_fix_list = {
        'causes': [
            {
                'id': 'c-malformed',
                'rule_id': foreign_id,
                'rule_ids': 123,
                'finding_keys': 456,
                'session_findings': 789,
                'rule_lines': 11,
                'fixes': 3,
                'action': {'kind': 'open_line', 'scope': 3},
                'evidence': 99,
                'sentence': f'Blocked by {PRIVATE_RULE}',
            },
            {
                'id': 'c-valid',
                'rule_id': foreign_id,
                'sentence': f'Blocked by {PRIVATE_RULE}',
                'evidence': [valid_sibling],
            },
        ],
    }
    projected_fix = redact_fix_list(None, actor, malformed_fix_list, policies=policies)
    assert PRIVATE_RULE not in json.dumps(projected_fix)

    malformed_summary = {
        'findings': malformed_findings,
        'observations': 3,
        'repair_tasks': 3,
        'cause_groups': [{'rule_ids': 3, 'finding_keys': 3, 'fix_hints': 3}],
        'score': {'contributions': 3, 'why': 3, 'rule_weights': 3},
        'fix_list': malformed_fix_list,
    }
    projected_summary = redact_cause_summary(None, actor, malformed_summary, policies=policies)
    assert PRIVATE_RULE not in json.dumps(projected_summary)

    projected_validation = redact_validation(None, actor, {
        'findings': malformed_findings,
        'change_findings': 3,
        'score': {'contributions': 3, 'why': 3, 'rule_weights': 3},
        'fix_list_context': {'sources': 3},
        'fix_list': malformed_fix_list,
    }, policies=policies)
    assert projected_validation['findings'][-1]['rule_id'] is None

    projected_why = redact_why(None, actor, {
        'sessions': [{'shift_id': 's1', 'rows': 3}, {'shift_id': 's2', 'rows': [{'findings': malformed_findings}]}],
    }, policies=policies)
    assert projected_why['sessions'][1]['rows'][0]['findings'][-1]['rule_id'] is None

    projected_result = redact_result(None, actor, {
        'issues': {'added': malformed_findings, 'removed': 3},
        'validation': {'findings': malformed_findings},
    }, policies=policies)
    assert projected_result['validation']['findings'][-1]['rule_id'] is None

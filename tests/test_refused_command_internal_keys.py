"""#5081: refused lifecycle commands and check replies never return internal `_`-prefixed keys."""
import copy
import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.serialization import without_round_evidence
from apps.api.services import acknowledged_gaps, finding_privacy, planning
from packages.contracts.schemas import INTERNAL_CHECK_KEYS
from packages.domain.rota_summary import normalized_check, public_check
from tests.test_draft_catalogue_safety import catalogue, change_place
from tests.test_publish_mandatory import activate_cap, overtime_duty_type, place_two_duties
from tests.unit_seed import SqliteScenarioPool


def underscore_keys(value, path=''):
    """Return dotted paths for every dict key starting with `_` anywhere in `value`."""
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            here = f'{path}.{key}' if path else str(key)
            if isinstance(key, str) and key.startswith('_'):
                found.append(here)
            found.extend(underscore_keys(item, here))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(underscore_keys(item, f'{path}[{index}]'))
    return found


@pytest.fixture(scope='module')
def _refused_keys_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('refused-internal-keys'), template_path, seed)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(_refused_keys_pool):
    return _refused_keys_pool.prepare_test()


def _room_capacity_draft(h):
    room = change_place(h, catalogue(h, 'locations', h.seed['locations'][0]),
                        name='Synthetic Room A', capacity=2)
    draft = h.shift(h.workspace('Internal key refusal check'))['workspace']
    draft = h.shift(draft, location=0, people=h.seed['people'][1:2])['workspace']
    validated = h.lifecycle(draft, 'validate')['workspace']
    assert validated['validation']['valid']
    return room, validated


@pytest.mark.parametrize('gate', ['submit', 'approve', 'publish'])
def test_refused_submit_approve_and_publish_omit_internal_keys(h, gate):
    room, draft = _room_capacity_draft(h)

    if gate == 'submit':
        change_place(h, room, capacity=1)
        reply = h.lifecycle(draft, 'submit', status=422)
    elif gate == 'approve':
        submitted = h.lifecycle(draft, 'submit')['workspace']
        change_place(h, room, capacity=1)
        reply = h.lifecycle(submitted, 'approve', 'approver', status=422)
    else:
        submitted = h.lifecycle(draft, 'submit')['workspace']
        approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
        change_place(h, room, capacity=1)
        reply = h.lifecycle(approved, 'publish', status=422)

    error = reply['error']
    assert error['code'] == 'VALIDATION_FAILED', reply
    assert underscore_keys(reply) == [], f'unexpected internal keys in refused {gate}: {underscore_keys(reply)}'
    assert any(row['code'] == 'RESOURCE_CAPACITY' and row['severity'] == 'error'
               for row in error['details']['findings'])
    assert error['details']['fix_list']['summary']['submit_blocked'] is True
    for hidden_key in ('weekly_rounds', 'rejected_rounds', 'ranked_turns', 'rejected_turns'):
        assert hidden_key not in error['details']

    # Stored validation keeps its internal incremental cache keys intact.
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, draft['id']).validation
        assert INTERNAL_CHECK_KEYS <= set(stored)


def test_refused_publish_late_mandatory_cap_omits_internal_keys(h):
    draft = place_two_duties(h, h.workspace('Publish cap refusal'), overtime_duty_type(h))
    submitted = h.lifecycle(draft, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    cap = activate_cap(h, draft, amount=1)

    reply = h.lifecycle(approved, 'publish', status=422)
    error = reply['error']
    assert error['code'] == 'VALIDATION_FAILED', reply
    assert error['details']['stale_approval']['code'] == 'STALE_APPROVAL'
    assert any(row['code'] == 'QUOTA_ABOVE_MAXIMUM' and row['rule_id'] == cap['id']
               for row in error['details']['findings'])
    assert underscore_keys(reply) == []


def test_refused_require_accepted_strips_round_and_pending_internal_keys(h):
    room, draft = _room_capacity_draft(h)
    change_place(h, room, capacity=1)

    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        checked = planning.revalidate(db, workspace, store=False, include_internal=True,
                                      current_place_capacity=True)
        assert INTERNAL_CHECK_KEYS <= set(checked)
        with_extra_internal = {
            **checked,
            '_rounds_pending': True,
            '_ranked_pending': True,
            '_pending_assignment_coverage': [],
            '_counted_sessions': {'inputs': [0, 0], 'shift_ids': []},
            '_apply_rounds': [],
            '_command_scope': {'shifts': [], 'people': []},
            '_amendment_balance_goals': [],
            'weekly_rounds': {'decision': 'ok'},
            'rejected_rounds': [{'reason': 'internal'}],
            'ranked_turns': {'decision': 'ok'},
            'rejected_turns': [{'reason': 'internal'}],
        }
        snapshot_before = copy.deepcopy(with_extra_internal)
        actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'],
                      h.seed['organisation_id'], 'Coordinator', frozenset({'coordinator'}), None, '')
        with pytest.raises(Exception) as exc_info:
            acknowledged_gaps.require_accepted(db, actor, workspace, with_extra_internal)

        error = exc_info.value
        assert error.code == 'VALIDATION_FAILED'
        assert underscore_keys(error.details) == []
        for round_key in ('weekly_rounds', 'rejected_rounds', 'ranked_turns', 'rejected_turns'):
            assert round_key not in error.details
        assert any(row['code'] == 'RESOURCE_CAPACITY' for row in error.details['findings'])
        assert with_extra_internal == snapshot_before


def test_refused_stale_inputs_and_live_publication_coverage_omit_internal_keys(h, monkeypatch):
    draft = place_two_duties(h, h.workspace('Stale inputs internal keys'), overtime_duty_type(h))
    validated = h.lifecycle(draft, 'validate')['workspace']

    # Mutate the workspace revision between the repeatable-read check and the writer lock
    # to exercise commands.py's 409 STALE_INPUTS validation payload on a single-department rota.
    real_check = planning.review_gate_check

    def bump_during_check(db, workspace, **kwargs):
        result, data = real_check(db, workspace, **kwargs)
        assert INTERNAL_CHECK_KEYS <= set(result)
        with transaction(h.app.state.engine, write=True) as writer_db:
            row = writer_db.get(m.Workspace, workspace.id)
            row.content_revision += 1
        return result, data

    monkeypatch.setattr(planning, 'review_gate_check', bump_during_check)
    stale_reply = h.lifecycle(validated, 'submit', status=409)
    assert stale_reply['error']['code'] == 'STALE_INPUTS', stale_reply
    assert 'validation' in stale_reply['error']['details']
    assert underscore_keys(stale_reply) == []

    monkeypatch.undo()
    # Re-read after the simulated bump and publish, then verify GET /api/publications/{id}/coverage.
    current = h.detail(validated)['workspace']
    published = h.publish(current)
    coverage_response = h.client('coordinator').get(f"/api/publications/{published['publication_id']}/coverage")
    assert coverage_response.status_code == 200, coverage_response.text
    coverage_body = coverage_response.json()
    assert 'evaluation' in coverage_body and coverage_body['evaluation']['coverage']
    assert underscore_keys(coverage_body) == []


def test_public_check_without_round_evidence_and_redact_validation_strip_internal_keys(h):
    single_check = {
        'valid': False,
        'error_count': 1,
        'warning_count': 0,
        'findings': [{'code': 'RESOURCE_CAPACITY', 'severity': 'error', 'message': 'Too many people'}],
        'coverage': [],
        '_person_parts': {'p1': [0]},
        '_session_parts': [0],
        '_rounds_pending': True,
        '_ranked_pending': True,
        '_pending_assignment_coverage': [],
        '_counted_sessions': {'inputs': [1, 1], 'shift_ids': []},
        '_apply_rounds': [],
        '_command_scope': {'shifts': [], 'people': []},
        '_amendment_balance_goals': [],
        'weekly_rounds': {'decision': 'ok'},
        'rejected_rounds': [],
        'ranked_turns': {'decision': 'ok'},
        'rejected_turns': [],
    }
    envelope = {
        **single_check,
        'validation': {'_person_parts': {'p1': [0]}, '_session_parts': [0], 'valid': True},
        'checks': {'current': {'_person_parts': {'p1': [0]}, '_rounds_pending': True, 'valid': True}},
    }
    single_before = copy.deepcopy(single_check)
    envelope_before = copy.deepcopy(envelope)

    assert underscore_keys(public_check(single_check)) == []
    assert 'weekly_rounds' not in public_check(single_check)
    assert underscore_keys(normalized_check(single_check)) == []
    stripped = without_round_evidence(envelope)
    assert underscore_keys(stripped) == []
    assert stripped['validation'] == {'valid': True}
    assert stripped['checks'] == {'current': {'valid': True}}

    with transaction(h.app.state.engine) as db:
        actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'],
                      h.seed['organisation_id'], 'Coordinator', frozenset({'coordinator'}), None, '')
        redacted = finding_privacy.redact_validation(db, actor, {
            'valid': True,
            'findings': [],
            '_person_parts': {'p1': [0]},
            '_session_parts': [0],
            '_rounds_pending': True,
        })
        assert redacted == {'valid': True, 'findings': []}

    assert single_check == single_before
    assert envelope == envelope_before

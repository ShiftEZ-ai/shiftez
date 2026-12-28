"""Ranked fair turns stay read-only until their own switch is on (issue 3851, reader first)."""
import pytest

from apps.api.errors import Problem, incompatible_supervision, ranked_turn_format, require_compatible_supervision
from packages.contracts import schemas
from packages.contracts.schemas import RANKED_TURNS

RULE = {'kind': 'balance_goal', 'metric': 'duties', 'aim': RANKED_TURNS, 'tiers': [{'match': 'all', 'conditions': []}]}
LINE_SETTINGS = {'settings': {'balance_goal': {'aim': RANKED_TURNS}}}
REPORT = {'validation': {'ranked_turns': {'decision': 'proven', 'pools': [], 'rows': [], 'reason': 'OPTIMAL'}}}
PENDING = {'check': {'engine_version': 'synthetic', 'findings': [], 'valid': False, '_ranked_pending': True}}
LEGACY = {'rule': {'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share'}}
WEEKLY = {'rule': {'kind': 'allocation_preference', 'strict_weekly_group': 1}}
# Same key names in unrelated shapes: an objective list's tiers, another kind's aim, a list under ranked_turns.
UNRELATED = [{'tiers': [{'name': 'coverage'}], 'aim': RANKED_TURNS},
             {'kind': 'block_quota', 'aim': RANKED_TURNS},
             {'balance_goal': 'tiered_turns'}, {'ranked_turns': ['proven']},
             {'kind': 'balance_goal', 'aim': 'equal_share', 'tiers': []},
             # A pending flag outside a validation result, or not set, is someone else's payload.
             {'note': {'_ranked_pending': True}}, {'check': {'engine_version': 'x', 'findings': [], '_ranked_pending': False}}]


@pytest.mark.parametrize('value', [RULE, LINE_SETTINGS, REPORT, PENDING, [{'nested': (RULE,)}]])
def test_every_new_shape_is_refused_while_the_switch_is_off(value):
    assert ranked_turn_format(value)
    with pytest.raises(Problem) as refused:
        require_compatible_supervision(value)
    assert refused.value.code == 'RANKED_TURNS_READ_ONLY'


@pytest.mark.parametrize('value', UNRELATED)
def test_unrelated_payloads_with_the_same_keys_are_not_matched(value):
    assert not ranked_turn_format(value)
    require_compatible_supervision(value)


@pytest.mark.parametrize('supervision,ranked', [(True, False), (False, True)])
def test_each_switch_governs_only_its_own_format(monkeypatch, supervision, ranked):
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', supervision)
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', ranked)
    assert incompatible_supervision(WEEKLY) is not supervision
    assert ranked_turn_format(RULE) is not ranked
    for value, allowed in ((WEEKLY, supervision), (RULE, ranked)):
        if allowed:
            require_compatible_supervision(value)
        else:
            with pytest.raises(Problem):
                require_compatible_supervision(value)


def test_the_switch_is_off_in_this_release():
    assert schemas.CANDIDATE_TIER_WRITES is False


@pytest.mark.parametrize('supervision,ranked', [(False, False), (True, False), (False, True), (True, True)])
def test_a_joint_write_needs_every_switch_its_formats_need_and_legacy_writes_need_none(monkeypatch, supervision, ranked):
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', supervision)
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', ranked)
    require_compatible_supervision([LEGACY, {'settings': {'balance_goal': {'aim': 'equal_share'}}}])
    joint = [LEGACY, WEEKLY, RULE]
    if supervision and ranked:
        require_compatible_supervision(joint)
        return
    with pytest.raises(Problem) as refused:
        require_compatible_supervision(joint)
    assert refused.value.code == ('SUPERVISION_READ_ONLY' if not supervision else 'RANKED_TURNS_READ_ONLY')


@pytest.mark.parametrize('field', ['person_ids', 'category_ids'])
def test_a_tier_names_only_this_departments_records(h, field):
    """Issue 3851: tier eligibility is admitted like any scope; a record outside this department (or none at all)
    is refused, by direct authoring and by every expanded catalogue line (both read policy_references)."""
    from uuid import uuid4
    known = {'person_ids': h.seed['people'][0], 'category_ids': h.get('admin', '/api/catalogues')['categories'][0]['id']}

    def definition(value):
        return {'severity': 'mandatory', 'rule': {
            'kind': 'balance_goal', 'metric': 'duties', 'service_ids': [h.seed['services'][0]], 'aim': RANKED_TURNS,
            'turn_period': 'rota', 'history_length': 0,
            'tiers': [{'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [value]}]}]}}
    client = h.client('coordinator')
    assert client.post('/api/policies/check', json={'definition': definition(known[field])}).status_code == 200
    refused = client.post('/api/policies/check', json={'definition': definition(str(uuid4()))})
    assert refused.status_code == 404, refused.json()


def test_a_check_waiting_for_its_ranked_proof_is_never_reused(h):
    """Issue 3851: like a check waiting for its weekly rounds, a check whose ranked proof is still pending is never
    reused as the rota's current check."""
    from sqlalchemy.orm.attributes import set_committed_value
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services.rota_summary import current_check
    from apps.api.snapshots import fingerprints
    workspace = h.shift(h.workspace())['workspace']
    h.lifecycle(workspace, 'validate')
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        current = fingerprints(db, [row])[row.id]
        assert current_check(db, row, current)  # control: the saved check is current
        set_committed_value(row, 'validation', {**row.validation, '_ranked_pending': True})
        assert not current_check(db, row, current)


@pytest.mark.parametrize('ranked', [False, True])
def test_a_ranked_preview_is_refused_before_any_snapshot_or_proof(h, monkeypatch, ranked):
    """Issue 3851: the rule form preview never runs the whole-rota ranked proof inside its read transaction. With the
    switch off a ranked line is refused as read-only; with it on the preview is unavailable. Either way no snapshot is
    built and no proof starts, for every role allowed to preview. An ordinary Balance goal still previews."""
    from apps.api import snapshots
    from packages.domain import ranked_turns
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', ranked)
    draft = h.workspace()['id']  # created before the spies: every draft's own check reads its ranked report
    built = []
    real = snapshots.domain_snapshot
    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *args, **kwargs: built.append(1) or real(*args, **kwargs))

    def never(*_args, **_kwargs):
        raise AssertionError('a ranked preview started its proof')
    monkeypatch.setattr(ranked_turns, '_prove', never)
    strict = {'severity': 'mandatory', 'rule': {
        'kind': 'balance_goal', 'metric': 'duties', 'service_ids': [h.seed['services'][0]], 'aim': RANKED_TURNS,
        'turn_period': 'rota', 'history_length': 0, 'tiers': [{'match': 'all', 'conditions': [
            {'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][0]]}]}]}}
    for role in ('coordinator', 'approver', 'admin'):
        refused = h.client(role).post('/api/fairness/preview', json={'workspace_id': draft, 'definition': strict})
        assert refused.status_code == 409, refused.text
        assert refused.json()['error']['code'] == ('RANKED_PREVIEW_UNAVAILABLE' if ranked else 'RANKED_TURNS_READ_ONLY')
    assert h.client('staff').post('/api/fairness/preview', json={'workspace_id': draft, 'definition': strict}).status_code == 403
    assert not built
    ordinary = {'severity': 'advisory', 'rule': {'kind': 'balance_goal', 'metric': 'duties', 'period': 'month'}}
    allowed = h.client('coordinator').post('/api/fairness/preview', json={'workspace_id': draft, 'definition': ordinary})
    assert allowed.status_code == 200, allowed.text
    assert 'score' in allowed.json() and 'ranked_turns' not in allowed.json() and built == [1]


def test_a_pending_order_changes_the_saved_checks_stamp():
    """The stamp says whether a stored answer is still the current one, so it reads the pending mark of both strict orders."""
    from apps.api.services.workspace_reads import _validation_stamp_summary
    check = {'findings': [], 'coverage': [], 'valid': True, 'engine_version': 'synthetic'}
    stamps = [_validation_stamp_summary({**check, **mark})
              for mark in ({}, {'_rounds_pending': True}, {'_ranked_pending': True})]
    assert all(a != b for n, a in enumerate(stamps) for b in stamps[:n])


def test_one_quick_pass_never_misses_a_format_the_exact_checks_refuse():
    from apps.api import errors
    from apps.api.errors import Problem, require_compatible_overtime_lines, require_compatible_supervision
    ordinary = {'shifts': [{'participants': [{'segments': ()}]}] * 3, 'generation_options': {'mode': 'fill_gaps'},
                'policies': [{'status': 'active', 'definition': {'rule': {'kind': 'balance_goal', 'aim': 'even', 'within': 'week',
                              'per_person': [{'settings': {'mode': 'spread', 'required_policy_ids': None}}]}}}],
                'phases': [{'name': 'stability', 'proven_optimal': True}], 'ranked_turns': None, '_ranked_pending': False}
    supervision = [*({key: None} for key in ('strict_weekly_group', 'strict_weekly_rounds', 'weekly_rounds', 'rejected_rounds',
                                             '_rounds_pending')),
                   {'name': 'weekly_staffing', 'proven_optimal': False},
                   *({'settings': value} for value in ({'holder': None}, {'within': 1}, {'mode': 'levelled'}, {'mode': 'maximum_gap'}))]
    ranked = [{'kind': 'balance_goal', 'aim': RANKED_TURNS}, {'balance_goal': {'aim': RANKED_TURNS}},
              {'ranked_turns': {'decision': 'x', 'pools': []}}, {'rejected_turns': {'decision': 'x', 'pools': []}},
              {'_ranked_pending': True, 'engine_version': '1', 'findings': []}]
    overtime = [{'overtime_pins': [1]}, {'per_person': [{'settings': {'required_policy_ids': []}}]}]
    for wrap in (lambda value: value, lambda value: {**ordinary, 'nested': [({'deep': value},)]}):
        assert not errors.may_hold_new_format(wrap({}))
        for rows, exact in ((supervision, errors.incompatible_supervision), (ranked, errors.ranked_turn_format),
                            (overtime, errors.incompatible_overtime_lines)):
            for row in rows:
                assert exact(wrap(row)) and errors.may_hold_new_format(wrap(row)), row
    for row in [*supervision, *ranked]:
        with pytest.raises(Problem):
            require_compatible_supervision([ordinary, row])
    for row in overtime:
        with pytest.raises(Problem):
            require_compatible_overtime_lines([ordinary, row])
    # A retired rule matches the quick pass; the exact check still lets its department leave the format.
    retired = {'status': 'retired', 'definition': {'rule': ranked[0]}}
    assert errors.may_hold_new_format(retired) and not errors.ranked_turn_format(retired)
    require_compatible_supervision(retired)


def test_an_ordinary_run_is_walked_once_for_each_guard(monkeypatch):
    from apps.api import errors

    def never(_value):
        raise AssertionError('an ordinary run reached an exact check')
    for name in ('incompatible_supervision', 'ranked_turn_format', 'incompatible_overtime_lines'):
        monkeypatch.setattr(errors, name, never)
    run = {'policies': [{'definition': {'rule': {'aim': 'even', 'per_person': [{'settings': {'maximum': 2}}]}}}] * 20}
    errors.require_compatible_supervision(run)
    errors.require_compatible_overtime_lines(run)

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

"""Pure resolution of saved limits. All identifiers and terms are synthetic."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import MAX_DB_INT, PlanLimitValues
from packages.domain.entitlements import RESOURCE_KEYS, quota_value, resolve_entitlements

ORG = '00000000-0000-0000-0000-000000000001'
SUB = '00000000-0000-0000-0000-000000000002'
PLAN = '00000000-0000-0000-0000-000000000003'
OTHER = '00000000-0000-0000-0000-000000000004'
BINDING = {'organisation_id': ORG, 'subscription_id': SUB, 'agreement': 1}
AGREED = dict.fromkeys(RESOURCE_KEYS, 12)
CURRENT = {**BINDING, 'revision': 3, 'limits': AGREED}
SNAPSHOT = {'plan_id': PLAN, 'revision': 2, 'limits': dict.fromkeys(RESOURCE_KEYS, 6)}
OVERRIDE = {**BINDING, 'choices': {'people': None}}
TRIAL = {**CURRENT, 'agreement': 0}
TRIAL_OVERRIDE = {**OVERRIDE, 'agreement': 0, 'trial_revision': TRIAL['revision']}


@pytest.mark.parametrize('limits', [{}, {'people': 1}, {'departments': None, 'solver_jobs': MAX_DB_INT}, AGREED])
def test_no_override_preserves_saved_limit_defaults_and_quota_lookup(limits):
    expected = PlanLimitValues.model_validate(limits)
    result = resolve_entitlements(ORG, {**CURRENT, 'limits': limits})
    assert result.override_status == 'none'
    assert result.limits == expected
    for resource in RESOURCE_KEYS:
        assert quota_value(limits, resource) == getattr(expected, resource)


def test_absent_subscription_is_distinct_from_unlimited_and_cannot_be_overridden():
    absent = resolve_entitlements(ORG, None)
    assert (absent.limits, absent.override_status) == (None, 'none')
    orphan = resolve_entitlements(ORG, None, OVERRIDE)
    assert (orphan.limits, orphan.override_status) == (None, 'stale')
    assert resolve_entitlements(ORG, {**CURRENT, 'limits': {}}).limits == PlanLimitValues()
    with pytest.raises(ValueError):
        quota_value(None, 'people')
    with pytest.raises(ValueError, match='Unknown quota resource'):
        quota_value({}, 'unknown')


@pytest.mark.parametrize('resource', sorted(RESOURCE_KEYS))
@pytest.mark.parametrize('value', [None, 1, MAX_DB_INT])
@pytest.mark.parametrize('plan', [None, SNAPSHOT])
def test_only_explicit_choices_replace_the_agreement_or_entire_snapshot(resource, value, plan):
    record = {**BINDING, 'plan': deepcopy(plan), 'choices': {resource: value}}
    before = deepcopy(record)
    result = resolve_entitlements(ORG, CURRENT, record)
    assert record == before
    assert result.override_status == 'applied'
    inherited = plan['limits'] if plan else AGREED
    assert result.limits.model_dump() == {**inherited, resource: value}


def test_snapshot_alone_is_a_copy_including_explicit_unlimited_limits():
    subscription = deepcopy(CURRENT)
    record = {**BINDING, 'plan': deepcopy(SNAPSHOT)}
    record['plan']['limits']['people'] = None
    before = deepcopy((subscription, record))
    result = resolve_entitlements(ORG, subscription, record)
    assert (subscription, record) == before
    record['plan']['limits']['people'] = 5
    subscription['limits']['people'] = 8
    assert result.override_status == 'applied'
    assert result.limits.model_dump() == {**SNAPSHOT['limits'], 'people': None}


def test_paid_revision_change_keeps_override_but_new_agreement_or_subscription_expires_it():
    revised = {**CURRENT, 'revision': CURRENT['revision'] + 1}
    result = resolve_entitlements(ORG, revised, OVERRIDE)
    assert result.override_status == 'applied'
    assert result.limits.people is None
    for change in ({'agreement': 2}, {'subscription_id': OTHER}):
        updated = {**revised, **change, 'limits': {'people': 2}}
        stale = resolve_entitlements(ORG, updated, {**OVERRIDE, 'plan': SNAPSHOT})
        assert stale.override_status == 'stale'
        assert stale.limits == PlanLimitValues(people=2)


def test_trial_revision_guards_plan_switch_return_and_extension_even_at_agreement_zero():
    result = resolve_entitlements(ORG, TRIAL, TRIAL_OVERRIDE)
    assert result.override_status == 'applied'
    assert result.limits.people is None
    switched = {**TRIAL, 'revision': 4, 'limits': {'people': 3}}
    returned = {**TRIAL, 'revision': 5}
    extended = {**TRIAL, 'revision': 4}
    for current in (switched, returned, extended, CURRENT):
        stale = resolve_entitlements(ORG, current, TRIAL_OVERRIDE)
        assert stale.override_status == 'stale'
        assert stale.limits == PlanLimitValues.model_validate(current['limits'])
    assert resolve_entitlements(ORG, TRIAL, OVERRIDE).override_status == 'stale'


@pytest.mark.parametrize(('current', 'record'), [
    (CURRENT, {**OVERRIDE, 'organisation_id': OTHER}),
    ({**CURRENT, 'organisation_id': OTHER}, OVERRIDE),
    ({**CURRENT, 'organisation_id': OTHER}, {**OVERRIDE, 'organisation_id': OTHER}),
    (None, {**OVERRIDE, 'organisation_id': OTHER}),
])
def test_organisation_mismatch_is_invalid_even_if_both_records_match_each_other(current, record):
    with pytest.raises(ValueError, match='organisation mismatch'):
        resolve_entitlements(ORG, current, record)


@pytest.mark.parametrize('bad', [False, True, '1', 1.0, 0, -1, MAX_DB_INT + 1])
def test_invalid_counts_are_never_masked_by_a_higher_precedence_layer_or_staleness(bad):
    invalid = {**AGREED, 'people': bad}
    with pytest.raises(ValueError):
        quota_value(invalid, 'departments')
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, {**CURRENT, 'limits': invalid}, {**OVERRIDE, 'plan': SNAPSHOT})
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, CURRENT, {**OVERRIDE, 'plan': {**SNAPSHOT, 'limits': invalid}})
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, CURRENT, {**OVERRIDE, 'agreement': 2, 'choices': {'people': None, 'ai_jobs': bad}})


@pytest.mark.parametrize('missing', sorted(RESOURCE_KEYS))
def test_incomplete_plan_cannot_silently_grant_unlimited_capacity(missing):
    partial = {key: value for key, value in AGREED.items() if key != missing}
    with pytest.raises(ValueError, match='every limit'):
        resolve_entitlements(ORG, CURRENT, {**OVERRIDE, 'plan': {**SNAPSHOT, 'limits': partial}})


@pytest.mark.parametrize('record', [
    {}, BINDING, {**BINDING, 'choices': {}}, {**OVERRIDE, 'choices': None},
    {**OVERRIDE, 'choices': {'unknown': None}}, {**OVERRIDE, 'reason': 'unexpected'},
    {**OVERRIDE, 'trial_revision': 3}, {**OVERRIDE, 'agreement': 0},
    *({**TRIAL_OVERRIDE, 'trial_revision': value} for value in (None, True, 0, '3', MAX_DB_INT + 1)),
    *({**OVERRIDE, 'plan': plan} for plan in (
        {}, {'plan_id': PLAN, 'limits': AGREED}, {'revision': 1, 'limits': AGREED},
        {**SNAPSHOT, 'price_minor': 0}, {**SNAPSHOT, 'plan_id': ''},
        {**SNAPSHOT, 'revision': True}, {**SNAPSHOT, 'revision': 0},
        {**SNAPSHOT, 'limits': {**AGREED, 'unknown': 1}},
    )),
])
def test_malformed_overrides_raise_instead_of_granting_or_falling_back(record):
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, CURRENT, record)


@pytest.mark.parametrize('key', BINDING)
def test_every_binding_component_is_required_on_both_records(key):
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, {k: v for k, v in CURRENT.items() if k != key}, OVERRIDE)
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, CURRENT, {k: v for k, v in OVERRIDE.items() if k != key})


@pytest.mark.parametrize('invalid', [
    {'organisation_id': ''}, {'subscription_id': 'invalid'}, {'subscription_id': SUB + ' '},
    *({'agreement': value} for value in (None, True, 1.0, '1', -1, MAX_DB_INT + 1)),
])
def test_invalid_identifiers_or_agreement_are_not_treated_as_stale(invalid):
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, {**CURRENT, **invalid}, OVERRIDE)
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, CURRENT, {**OVERRIDE, **invalid})


@pytest.mark.parametrize('invalid', [
    {}, BINDING, {**BINDING, 'revision': 1}, {**BINDING, 'limits': AGREED},
    {**CURRENT, 'limits': None}, {**CURRENT, 'limits': {'unknown': 1}}, {**CURRENT, 'revision': False},
])
def test_broken_subscription_is_never_treated_as_absent(invalid):
    with pytest.raises(ValueError):
        resolve_entitlements(ORG, invalid, OVERRIDE)

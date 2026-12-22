"""Frozen preparation and fresh generation must cite the same quota opportunity."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.api.workspace_baselines import _reviewed_rules
from apps.worker import main as worker
from packages.contracts.schemas import GenerationOptions, PolicyDefinition, SchedulingFactInput
from packages.domain import input_manifest, solver_resume
from packages.domain.conditions import active_rules, resolved_rule_context, with_tags
from packages.domain.cp_sat import generate
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.rule_lines import fact_policy
from .test_autoschedule_budget_api import budget_h, start
from .test_finding_cause_api import ended_lead_draft
from .test_finding_cause_edges import ended_monday
from .test_finding_causes import policy, quota, uid
from .test_overtime_extra_cover import extra_type
from .test_quota_repeating_validity import legacy_bound_counting_rule
from .test_resources_calendars import update
from .test_solver_search_budget import store_checkpoints


@pytest.fixture(scope='module')
def extension(scale_harness):
    h = scale_harness()
    typ = extra_type(h, extra_cover=False)
    draft, _, _ = ended_monday(h, typ['id'], minimum_types=[])
    draft = h.shift(draft, people=[])['workspace']
    data = h.snapshot(draft)
    field = {'key': 'capacity', 'label': 'Capacity', 'kind': 'number', 'minimum': 0, 'maximum': 10, 'required': True}
    update(h, 'assignment_types', typ, definition={**typ['definition'], 'fields': [field]})
    delta = h.snapshot(draft)['_series_write_types']
    assert typ['id'] in delta
    data.pop('_catalogue_v2_materialized', None)
    data.update(policies=[], source_bindings=[], scheduling_facts=[])
    return data, h.seed['people'][0], delta


def workload(data, pid, where=None):
    body = SchedulingFactInput.model_validate({
        'kind': 'workload', 'person_id': pid, 'reason': 'Synthetic workload', 'catalogue_id': 'workload_limit',
        'line': {'id': uid('minimum-line'), 'measure': 'duties', 'where': where,
                 'period': {'kind': 'calendar_week', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
                 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}
    }).model_dump(mode='json', exclude={'reason', 'replaces_id', 'expected_revision'})
    return {'id': uid('fact'), 'revision': 3, 'status': 'active', 'person_id': pid, 'kind': 'workload',
            'department_id': data['workspace']['department_id'], 'data': body}


def keys(data):
    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    return (solver_resume.resume_key(data, options, False, False),
            solver_resume.resume_key(data, options, False, False, legacy=True),
            solver_resume.in_memory_preparation_key(data, options, True, False))


def tagged(extension, source, field, member):
    data, pid, delta = deepcopy(extension)
    # The raw minimum was added after capture. Supply the complete quota window the API would load.
    data['quota_context'] = {'complete': True, 'start': '2026-10-01T00:00:00+02:00',
                             'end': '2026-11-01T00:00:00+02:00', 'publications': []}
    [series] = data['recurring_series']
    typ = series['assignment_type_id']
    kind, ident = {'service_ids': ('services', series['definition']['service_ids'][0]),
                   'assignment_type_ids': ('assignment_types', typ),
                   'location_ids': ('locations', series['location_id'])}[field]
    tag = uid('selector')
    data['tags'] = {tag: {'id': tag, 'name': 'Selected', 'members': {
        kind: [ident if member else uid('other')], 'people': [pid]}}}
    live = uid('live')
    data['_current_safety_scope_inputs'] = {
        'tags': {live: {'id': live, 'name': 'Current', 'members': {'people': [pid]}}},
        '_safety_person_tags': {pid: {'tags': []}}}
    where = {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [tag]}]}
    if source in ('direct', 'partial', 'unrelated'):
        if source == 'partial':
            where['conditions'][0]['values'].append(uid('already-expanded'))
        types = [] if field == 'assignment_type_ids' else [typ]
        if source == 'unrelated':
            types = [data['shifts'][0]['assignment_type_id']]
        quota(data, pid, scope={'conditions': where}, assignment_type_ids=types, overtime='include')
    else:
        # Keep the ordinary service-matched shift outside this personal minimum.
        where['conditions'].append({'field': 'assignment_type_ids', 'op': 'any', 'values': [typ]})
        fact = workload(data, pid, where)
        if source == 'fact':
            data['scheduling_facts'] = [fact]
        else:
            row = fact_policy(fact)
            data['policies'] = [{k: v for k, v in row.items() if not k.startswith('_')}]
    return data, {**data, '_series_write_types': delta}


@pytest.mark.parametrize('member', [False, True])
@pytest.mark.parametrize('source,field', [
    ('direct', 'service_ids'), ('direct', 'assignment_type_ids'), ('direct', 'location_ids'),
    ('partial', 'service_ids'), ('fact', 'service_ids'), ('catalogue', 'service_ids'), ('unrelated', 'service_ids'),
])
def test_tagged_series_currency(extension, source, field, member):
    before, after = tagged(extension, source, field, member)
    frozen = deepcopy((before, after))
    affected = member and source != 'unrelated'
    original, edited = [input_manifest.manifest(d, include_review=True) for d in (before, after)]
    assert (original['token'] != edited['token']) is affected
    assert original['review_token'] == edited['review_token']
    assert input_manifest.feasibility_token({'input_manifest': original}) == input_manifest.feasibility_token(
        {'input_manifest': edited})
    old, new = keys(before), keys(after)
    assert all(old) and all(new)
    assert [a != b for a, b in zip(old, new)] == [affected] * 3
    assert worker.generation_preparation_key(after) == new[0]
    assert (before, after) == frozen


@pytest.mark.parametrize('source,field,member', [
    ('direct', 'service_ids', True), ('direct', 'service_ids', False),
    ('direct', 'assignment_type_ids', True), ('direct', 'location_ids', True),
    ('partial', 'service_ids', True), ('fact', 'service_ids', True), ('catalogue', 'service_ids', True),
])
def test_tagged_advice_matches_cold_generation_both_directions(extension, source, field, member):
    check_replay(tagged(extension, source, field, member), member)


def check_replay(snapshots, member):
    frozen = deepcopy(snapshots)
    ended, short = 'RECURRING_SESSIONS_ENDED', 'PERSON_MINIMUM_SHORTFALL'

    def advice(result):
        assert 'precheck_issues' in result, (result['status'], result.get('issues'), result.get('diagnostics'))
        return {i['code'] for i in result['precheck_issues']} & {ended, short}

    saved = []
    for data, expected in zip(snapshots, (ended if member else short, short)):
        states = []
        cold = generate(data, 10, deterministic=True, checkpoint=store_checkpoints(states))
        assert advice(cold) == {expected}
        [checkpoint] = states
        current, legacy, _ = keys(data)
        assert checkpoint['key'] == current != legacy
        saved.append((cold, [solver_resume.compress_state({**checkpoint, 'key': k}) for k in (current, legacy)]))
    for target, data in enumerate(snapshots):
        for origin, (_, checkpoints) in enumerate(saved):
            for state in checkpoints:
                replay = generate(data, 10, deterministic=True, resume_state=deepcopy(state))
                assert replay['preparation_reused'] is (not member or origin == target)
                assert advice(replay) == advice(saved[target][0])
    assert snapshots == frozen


@pytest.mark.parametrize('member', [False, True])
@pytest.mark.parametrize('source', ['direct', 'catalogue', 'fact'])
def test_raw_readiness_matches_resolved_and_cold(extension, source, member):
    before, after = tagged(extension, source, 'service_ids', member)
    frozen = deepcopy((before, after))
    for data in (before, after, before):
        expected = 'RECURRING_SESSIONS_ENDED' if member and data is before else 'PERSON_MINIMUM_SHORTFALL'
        cold = generate(data, 10, deterministic=True)
        assert expected in {i['code'] for i in cold['precheck_issues']}
        resolved = quota_shortfalls(resolved_rule_context(data))
        assert [i['code'] for i in resolved] == [expected]
        assert quota_shortfalls(data) == resolved
    assert (before, after) == frozen


def live_restriction(extension, change):
    before, _ = tagged(extension, 'direct', 'service_ids', True)
    pid = extension[1]
    [series] = before['recurring_series']
    scope = {'assignment_type_id': series['assignment_type_id'], 'conditions': {
        'match': 'all', 'conditions': [{'field': 'tags', 'op': 'any', 'values': ['Night']}]}}
    restriction = policy(before, {'kind': 'restriction', 'weekdays': [0]}, scope, name='Monday restriction')
    if change != 'public':
        restriction['_current_safety_scope'] = True
    current = before if change == 'public' else before['_current_safety_scope_inputs']
    if change == 'category':
        category = next(m['category_id'] for m in before['memberships'] if m['person_id'] == pid)
        restriction['definition']['scope']['conditions']['conditions'][0].update(
            field='category_ids', values=[category])
        current['categories'] = deepcopy(before['categories'])
        after = deepcopy(before)
        current['categories'][category]['ends_on'] = '2026-10-05'
        return before, after
    if change != 'text':
        current['tags'][uid('night')] = {'id': uid('night'), 'name': 'Night', 'members': {'people': []}}
    after = deepcopy(before)
    live = after if change == 'public' else after['_current_safety_scope_inputs']
    if change != 'text':
        live['tags'][uid('night')]['members']['people'].append(pid)
    else:
        live['_safety_person_tags'][pid]['tags'].append('Night')
    return before, after


@pytest.mark.parametrize('change', ['text', 'membership', 'public', 'category'])
def test_live_restriction_rebuilds_safety_and_preparation(extension, change):
    snapshots = live_restriction(extension, change)
    frozen = deepcopy(snapshots)
    first, second = [input_manifest.manifest(d, include_review=True) for d in snapshots]
    assert first['token'] != second['token']
    assert first['review_token'] != second['review_token']
    assert input_manifest.feasibility_token({'input_manifest': first}) != input_manifest.feasibility_token(
        {'input_manifest': second})
    old, new = map(keys, snapshots)
    assert all(old) and all(new) and all(a != b for a, b in zip(old, new))
    assert [worker.generation_preparation_key(d) for d in snapshots] == [old[0], new[0]]
    assert snapshots == frozen


@pytest.mark.parametrize('change', ['text', 'membership', 'public', 'category'])
def test_live_restriction_replay_both_directions(extension, change):
    check_replay(live_restriction(extension, change), True)


@pytest.fixture(scope='module')
def lead_skill(scale_harness):
    h = scale_harness()
    draft, series, _, _ = ended_lead_draft(h, 'qualified', None)
    data = h.snapshot(h.shift(draft, people=[])['workspace'])
    [ordinary] = data['shifts']
    assert ordinary['assignment_type_id'] != series['assignment_type_id']
    assert not ordinary['type_snapshot']['definition'].get('lead')
    [skill] = data['types'][series['assignment_type_id']]['definition']['lead']['capability_ids']
    data['_duty_capabilities'] = deepcopy(data['capabilities'])
    expired = deepcopy(data)
    expired['_duty_capabilities'][skill]['ends_on'] = '2026-10-05'
    return data, expired


def duty_authority_pair(lead_skill, dependency):
    data = deepcopy(lead_skill[0])
    grant = next(g for g in data['grants'] if g['starts_on'] == '2026-10-05')
    [series] = data['recurring_series']
    lead = data['types'][series['assignment_type_id']]['definition']['lead']
    if dependency == 'booked_skill':
        skill = grant['capability_id']
        grant['starts_on'] = '2020-01-01'
        data.update(recurring_series=[], policies=[])
        [shift] = data['shifts']
        for typ in (shift['type_snapshot'], data['types'][shift['assignment_type_id']]):
            typ['definition']['requirements'][0]['capabilities'] = [{'capability_id': skill, 'minimum': 1}]
        changed = deepcopy(data)
        changed['_duty_capabilities'][skill]['active'] = False
    else:
        membership = next(m for m in data['memberships'] if m['person_id'] == grant['person_id'])
        rank = membership['category_id']
        data['_duty_categories'] = deepcopy(data['categories'])
        if dependency == 'lead_rank':
            lead['category_ids'] = [rank]
            other = uid('other-rank')
            data['_duty_categories'][other] = data['categories'][other] = {**data['categories'][rank], 'id': other}
            data['memberships'].append({**membership, 'id': uid('extra-membership'), 'category_id': other})
        changed = deepcopy(data)
        changed['_duty_categories'][rank]['ends_on'] = '2026-10-05'
    return data, changed


@pytest.mark.parametrize('dependency', ['lead_rank', 'membership', 'booked_skill'])
def test_duty_authority_currency_and_reversal(lead_skill, dependency):
    pair = duty_authority_pair(lead_skill, dependency)
    frozen = deepcopy(pair)
    first, second = pair
    assert first['fingerprint'] == second['fingerprint'] and first['input_manifest'] == second['input_manifest']
    assert input_manifest.manifest(first)['token'] != input_manifest.manifest(second)['token']
    old, new = map(keys, pair)
    assert all(old) and all(new) and all(a != b for a, b in zip(old, new))
    assert [worker.generation_preparation_key(d) for d in pair] == [old[0], new[0]]
    if dependency != 'booked_skill':
        check_replay(pair, True)
    for origin, target in (pair, pair[::-1]):
        states = []
        cold = generate(origin, 10, deterministic=True, checkpoint=store_checkpoints(states))
        [saved] = states
        fresh = generate(target, 10, deterministic=True)
        if dependency == 'booked_skill':
            assert (cold['status'], cold.get('additions')) != (fresh['status'], fresh.get('additions'))
        # Even a matching old key cannot vouch for the saved private duty authority.
        for key in keys(target)[:2]:
            state = solver_resume.compress_state({**saved, 'key': key})
            replay = generate(target, 10, deterministic=True, resume_state=state)
            assert not replay['preparation_reused']
            assert replay['status'] == fresh['status'] and replay.get('precheck_issues') == fresh.get('precheck_issues')
            assert replay['additions'] == fresh['additions']
    assert pair == frozen


def test_projected_lead_currency_and_readiness(lead_skill):
    frozen = deepcopy(lead_skill)
    eligible, expired = lead_skill
    for data, expected in ((eligible, True), (expired, False), (eligible, True)):
        [row] = quota_shortfalls(data)
        assert [row] == quota_shortfalls(resolved_rule_context(data))
        assert row['possible'] == 0
        assert (row['code'], row['series_ids']) == (
            ('RECURRING_SESSIONS_ENDED', [data['recurring_series'][0]['id']]) if expected
            else ('PERSON_MINIMUM_SHORTFALL', []))
    assert eligible['fingerprint'] == expired['fingerprint']
    first, second = [input_manifest.manifest(d, include_review=True) for d in lead_skill]
    assert first['token'] != second['token']
    assert first['review_token'] == second['review_token']
    assert input_manifest.feasibility_token({'input_manifest': first}) == input_manifest.feasibility_token(
        {'input_manifest': second})
    old, new = map(keys, lead_skill)
    assert all(old) and all(new) and all(a != b for a, b in zip(old, new))
    assert [worker.generation_preparation_key(d) for d in lead_skill] == [old[0], new[0]]
    assert lead_skill == frozen


def test_projected_lead_replay(lead_skill):
    check_replay(lead_skill, True)


def test_projected_lead_unrelated_skill_reuses(lead_skill):
    data = deepcopy(lead_skill[0])
    other = uid('unused-skill')
    data['_duty_capabilities'][other] = {'id': other, 'department_id': data['workspace']['department_id']}
    data['capabilities'][other] = deepcopy(data['_duty_capabilities'][other])
    grant = next(g for g in data['grants'] if g['starts_on'] == '2026-10-05')
    data['grants'].append({**grant, 'id': uid('unused-grant'), 'capability_id': other})
    changed = deepcopy(data)
    changed['_duty_capabilities'][other]['ends_on'] = '2026-10-05'
    frozen = deepcopy((data, changed))
    assert input_manifest.manifest(data)['token'] == input_manifest.manifest(changed)['token']
    assert keys(data)[:2] == keys(changed)[:2]
    assert worker.generation_preparation_key(data) == worker.generation_preparation_key(changed)
    states = []
    cold = generate(data, 10, deterministic=True, checkpoint=store_checkpoints(states))
    [saved] = states
    for key in keys(data)[:2]:
        replay = generate(changed, 10, deterministic=True,
                          resume_state=solver_resume.compress_state({**saved, 'key': key}))
        assert replay['preparation_reused'] and replay['precheck_issues'] == cold['precheck_issues']
    assert (data, changed) == frozen


@pytest.mark.parametrize('dependency', ['skill', 'category'])
def test_omitted_authority_in_prior_preparation(extension, lead_skill, dependency):
    snapshots = lead_skill if dependency == 'skill' else live_restriction(extension, 'category')
    frozen = deepcopy(snapshots)
    for origin, target in (snapshots, snapshots[::-1]):
        states = []
        old = generate(origin, 10, deterministic=True, checkpoint=store_checkpoints(states))
        [saved] = states
        fresh = generate(target, 10, deterministic=True)
        assert old['precheck_issues'] != fresh['precheck_issues']
        # Simulate a persisted identity that omitted the changed private authority.
        omitted = deepcopy(origin)
        if dependency == 'skill':
            del omitted['_duty_capabilities']
        else:
            del omitted['_current_safety_scope_inputs']['categories']
        for key in keys(omitted)[:2]:
            state = solver_resume.compress_state({**saved, 'key': key})
            replay = generate(target, 10, deterministic=True, resume_state=state)
            assert not replay['preparation_reused']
            assert replay['precheck_issues'] == fresh['precheck_issues']
    assert snapshots == frozen


def test_old_keys_omitting_live_tags_cannot_restore_even_after_overlay_removal(extension):
    original, blocked = live_restriction(extension, 'text')
    removed = {k: v for k, v in original.items() if k != '_current_safety_scope_inputs'}
    frozen = deepcopy((original, blocked, removed))
    states = []
    cold = generate(blocked, 10, deterministic=True, checkpoint=store_checkpoints(states))
    [saved] = states
    assert {i['code'] for i in cold['precheck_issues']} == {'PERSON_MINIMUM_SHORTFALL'}
    # Before this change neither persisted key included the private overlay.
    for old_key in keys(removed)[:2]:
        assert old_key not in keys(original)[:2] + keys(blocked)[:2]
        state = solver_resume.compress_state({**saved, 'key': old_key})
        for data in (original, removed):
            replay = generate(data, 10, deterministic=True, resume_state=deepcopy(state))
            assert not replay['preparation_reused']
            assert {i['code'] for i in replay['precheck_issues']} == {'RECURRING_SESSIONS_ENDED'}
    assert (original, blocked, removed) == frozen


def test_live_restriction_keeps_unrelated_reuse(extension):
    data, _ = live_restriction(extension, 'text')
    unrelated = deepcopy(data)
    unrelated['_series_write_types'] = {uid('other-type'): None}
    assert keys(data) == keys(unrelated)
    states = []
    cold = generate(data, 10, deterministic=True, checkpoint=store_checkpoints(states))
    [saved] = states
    for key in keys(unrelated)[:2]:
        state = solver_resume.compress_state({**saved, 'key': key})
        replay = generate(unrelated, 10, deterministic=True, resume_state=state)
        assert replay['preparation_reused'] and replay['precheck_issues'] == cold['precheck_issues']


@pytest.mark.parametrize('member', [False, True])
def test_reversal_checks_saved_tagged_edit_omitted_from_old_key(extension, member):
    original, edited = tagged(extension, 'direct', 'service_ids', member)
    frozen = deepcopy((original, edited))
    states = []
    changed = generate(edited, 10, deterministic=True, checkpoint=store_checkpoints(states))
    [saved] = states
    fresh = generate(original, 10, deterministic=True)
    assert (changed['precheck_issues'] != fresh['precheck_issues']) is member
    # Before tag resolution the edited input was hashed exactly like the unedited input.
    for old_key in keys(original)[:2]:
        checkpoint = solver_resume.compress_state({**saved, 'key': old_key})
        resumed = generate(original, 10, deterministic=True, resume_state=checkpoint)
        assert resumed['preparation_reused'] is not member
        assert resumed['precheck_issues'] == fresh['precheck_issues']
    assert (original, edited) == frozen


DAMAGED_NESTED = {'kind': 'catalogue', 'id': 'workload_limit',
                  'lines': [{'id': uid('inactive'), 'where': {'match': 'all'}}]}


@pytest.mark.parametrize('status,enabled', [('retired', True), ('active', False)])
@pytest.mark.parametrize('broken', ['definition', None, [], {'kind': 'catalogue', 'id': 'workload_limit', 'lines': [None]},
                                    DAMAGED_NESTED, {'kind': 'block_quota'}])
def test_damaged_inactive_rule_is_not_an_obligation(extension, status, enabled, broken):
    data, pid, _ = deepcopy(extension)
    damaged = quota(data, pid)
    damaged.update(status=status, active=enabled)
    damaged['definition']['rule'] = broken
    if broken == 'definition':
        del damaged['definition']
    if broken == {'kind': 'block_quota'}:
        del damaged['definition']['scope']
    if broken is not None:
        data['tags'] = {uid('people'): {'name': 'Group', 'members': {'people': [pid]}}}
    before = deepcopy(data)
    assert resolved_rule_context(data)['policies'] == []
    assert all(keys(data))
    assert worker.generation_preparation_key(data) == keys(data)[0]
    saved = []
    result = generate(data, 10, deterministic=True, checkpoint=store_checkpoints(saved))
    assert result['status'] == 'candidate_feasible'
    [checkpoint] = saved
    for key in keys(data)[:2]:
        replay = generate(data, 10, deterministic=True, resume_state={**checkpoint, 'key': key})
        assert replay['preparation_reused'] and replay['status'] == result['status']
    assert data == before


@pytest.mark.parametrize('broken', [None, DAMAGED_NESTED])
def test_damaged_retired_intermediate_keeps_source_revision_and_successor(broken):
    source, target, context = legacy_bound_counting_rule()
    retired = {**target, 'status': 'retired', 'revision': 2}
    bridge = {**retired, 'id': uid('intermediate'), 'approved_by': uid('approver'),
              'definition': {'rule': broken, 'replaces_id': target['id']}}
    replacement = {**target, 'id': uid('replacement'), 'replaces_id': bridge['id']}
    chain = [retired, bridge, replacement]
    context['tags'] = {uid('people'): {'name': 'Group', 'members': {'people': []}}}
    before = deepcopy((chain, context))
    [result] = active_rules(chain, context=context)
    assert resolved_rule_context({**context, 'policies': chain})['policies'] == [result]
    [expected] = active_rules([target], context=context)
    assert result['id'] == source['id']
    assert result['revision'] == expected['revision'] + 2
    assert result['definition'] == expected['definition']
    assert (chain, context) == before


def test_proposed_rule_still_resolves_tagged_preview(extension):
    data, _ = tagged(extension, 'direct', 'service_ids', True)
    data['policies'][0].update(status='proposed', active=False)
    frozen = deepcopy(data)
    [preview] = with_tags(dict(data))['policies']
    [condition] = preview['definition']['scope']['conditions']['conditions']
    assert data['recurring_series'][0]['definition']['service_ids'][0] in condition['values']
    assert data == frozen


def frozen_source(data, pid, broken, *, bound=False, **changes):
    if isinstance(broken, str) and broken in OUTER_DAMAGE:
        return damaged_policy_row(data, pid, broken)
    if broken == 'protection_missing':
        fact = protected_assignment(data, pid)
        data['_catalogue_v2_materialized'] = True
        return fact
    if broken in ('range_copy', 'native_missing', 'fact_id', 'line_map', 'missing_goal'):
        return incomplete_authority(data, pid, broken)
    if broken in ('destinations', 'assembled', 'ambiguous', 'cycle', 'converted_policy_id'):
        return damaged_conversion(data, pid, broken)
    if broken == 'partial':
        _, _, second = converted_pair(data, pid, flat=False)
        data['source_bindings'] = [data['source_bindings'][0]]
        return second
    if broken == 'offer':
        from apps.api.snapshots import has_overtime_offers
        assert has_overtime_offers(data) and not data.get('_deferred_generation')
        row = next(p for p in data['policies'] if p['id'] == changes['quota_id'])
        assert row['definition']['rule']['kind'] == 'block_quota'
        del row['definition']
        return row
    if broken in ('definition', 'null_definition'):
        row = quota(data, pid)
        if broken == 'definition':
            del row['definition']
        else:
            row['definition'] = None
        return row
    if bound:
        from packages.domain.rule_catalogue_migration import plan_v2

        source = quota(data, pid, **changes)
        plan = plan_v2([source], department_id=source['department_id'])
        assert not plan['blocked']
        [fact] = plan['scheduling_facts']
        data.update(policies=[], source_bindings=plan['bindings'])
        assert any(d['kind'] == 'fact' and d['id'] == fact['id']
                   for binding in plan['bindings'] for d in binding['destinations'])
    else:
        fact = workload(data, pid)
        data['source_bindings'] = []
    if broken in ('subject', 'nested_only'):
        del fact['person_id']
        if broken == 'subject':
            del fact['data']['person_id']
    elif broken == 'conflicting':
        fact['data']['person_id'] = uid('other-person')
    elif broken == 'invalid_person':
        fact['data']['person_id'] = fact['person_id'] = 'invalid'
    elif broken == 'kind':
        fact['kind'] = fact['data']['kind'] = 'overtime_offer'
    elif broken == 'mismatch':
        fact['data']['kind'] = 'target'
    elif broken == 'goal':
        fact = personal_target(data, pid)
    elif broken == 'bad_goal':
        fact['data']['goal_ref'] = {'revision': 3}
    elif broken == 'missing':
        del fact['data']['line']
    elif broken == 'body':
        fact['data'] = ['invalid']
    elif broken == 'catalogue':
        del fact['data']['catalogue_id']
    elif broken == 'version':
        fact['data']['catalogue_version'] = []
    elif broken == 'unknown':
        fact['data']['catalogue_id'] = 'unknown'
    elif broken == 'pins':
        fact['data']['line']['source_bindings'] = ['invalid']
    elif broken == 'pin':
        fact['data']['line']['source_bindings'] = {'min': None}
    elif broken == 'flat':
        fact.update(fact.pop('data'))
    else:
        fact['data']['line'] = broken
    data.pop('_catalogue_v2_materialized', None)
    data['scheduling_facts'] = [fact]
    return fact


OUTER_DAMAGE = {'policy_id': 'id', 'unhashable_id': 'id', 'missing_status': 'status',
                'missing_revision': 'revision', 'null_policy': 'policy'}


def damaged_policy_row(data, pid, damage):
    from packages.domain.rule_lines import bound_policies

    _, b, _ = converted_pair(data, pid, False)
    data['policies'] = bound_policies([], data)
    row = next(p for p in data['policies'] if p['id'] == b['id'])
    if damage == 'null_policy':
        data['policies'][data['policies'].index(row)] = None
        return {'id': None, 'revision': None}
    if damage == 'unhashable_id':
        row['id'] = []
    else:
        del row[OUTER_DAMAGE[damage]]
    if damage == 'missing_revision':
        row['definition'] = None
    return {'id': None if OUTER_DAMAGE[damage] == 'id' else b['id'], 'revision': row.get('revision')}


def source_error_field(broken):
    if isinstance(broken, str) and broken in OUTER_DAMAGE:
        return OUTER_DAMAGE[broken]
    field = {'subject': 'person_id', 'nested_only': 'person_id', 'conflicting': 'person_id', 'kind': 'kind',
             'invalid_person': 'person_id', 'mismatch': 'kind', 'partial': 'data.line.source_bindings',
             'offer': 'definition', 'goal': 'data.goal_ref', 'definition': 'definition',
             'null_definition': 'definition', 'body': 'data',
             'catalogue': 'data.catalogue_id', 'unknown': 'data.catalogue_id', 'version': 'data.catalogue_version',
             'pins': 'data.line.source_bindings', 'pin': 'data.line.source_bindings.min'}.get(broken, 'data.line')
    if broken in ('protection_missing', 'range_copy', 'native_missing', 'stale_copy', 'scoped_off', 'pinned_copy', 'predicate'):
        field = 'data.line.source_bindings'
    elif broken in ('fact_id', 'invalid_id', 'history_id'):
        field = 'id'
    elif broken == 'line_map':
        field = '_v2_source_lines'
    elif broken in ('missing_goal', 'missing_goal_line', 'missing_amount'):
        field = 'data.goal_ref'
    elif broken.startswith('converted_'):
        field = 'data.goal_ref'
    elif broken in ('assembled', 'marked', 'assembled_line'):
        field = 'data.line.source_bindings'
    elif broken in ('ambiguous', 'cycle'):
        field = 'source_bindings.destinations.replaces_id'
    elif broken.startswith('destination.'):
        field = 'source_bindings.destinations.' + broken.split('.')[1]
    elif broken in ('source_order', 'source_policy_id', 'source_revision', 'destinations', 'source', 'source_kind',
                    'source_catalogue_id', 'rule_shape'):
        field = 'source_bindings.' + broken
    return field


def assert_source_error(issues, fact, broken):
    assert_issue(issues, fact, source_error_field(broken))


def assert_issue(issues, source, field):
    [issue] = issues
    kind = 'policy' if field in ('definition', '_v2_source_lines') or field.startswith('source_bindings.') else 'fact'
    if field in ('policy', 'revision', 'status') or field == 'id' and source['id'] is None:
        kind = 'policy'
    assert (issue['code'], issue['field'], issue['source_kind'], issue['rule_id'], issue['rule_revision']) == (
        'INVALID_RULE_DEFINITION', field, kind, source['id'], source['revision'])


@pytest.mark.parametrize('broken', ['missing', 'body', 'catalogue', 'pins', 'bad_goal'])
@pytest.mark.parametrize('status,on', [('retired', True), ('active', False)])
def test_inactive_damaged_fact_is_ignored(extension, status, on, broken):
    data, pid, _ = deepcopy(extension)
    fact = frozen_source(data, pid, broken)
    fact.update(status=status, on=on)
    frozen = deepcopy(data)
    assert _reviewed_rules(data, SimpleNamespace(**data['workspace'])) == ({}, {})
    assert resolved_rule_context(data)['policies'] == []
    assert all(keys(data)) and worker.generation_preparation_key(data) == keys(data)[0]
    assert input_manifest.manifest(data)['token']
    assert generate(data, 10, deterministic=True)['status'] == 'candidate_feasible'
    assert data == frozen


def test_flat_legacy_workload_stays_readable(extension):
    nested, _ = tagged(extension, 'fact', 'service_ids', True)
    data = deepcopy(nested)
    [fact] = data['scheduling_facts']
    fact.update(fact.pop('data'))
    frozen = deepcopy(data)
    assert all(keys(data))
    assert quota_shortfalls(data) == quota_shortfalls(nested)
    assert generate(data, 10, deterministic=True)['precheck_issues'] == generate(
        nested, 10, deterministic=True)['precheck_issues']
    assert data == frozen


def test_flat_legacy_bound_workload_preserves_source(extension):
    data, _ = tagged(extension, 'direct', 'service_ids', True)
    data['policies'] = []
    typ = data['recurring_series'][0]['assignment_type_id']
    fact = frozen_source(data, extension[1], 'flat', bound=True, assignment_type_ids=[typ])
    frozen = deepcopy(data)
    nested = deepcopy(data)
    [row] = nested['scheduling_facts']
    row['data'] = {k: row.pop(k) for k in ('catalogue_id', 'catalogue_version', 'line', 'exception_allowed')}
    assert fact['line']['source_bindings']
    assert all(keys(data)) and worker.generation_preparation_key(data) == keys(data)[0]
    resolved = resolved_rule_context(data)['policies']
    assert resolved and resolved == resolved_rule_context(nested)['policies']
    assert resolved[0]['id'] == data['source_bindings'][0]['source_policy_id']
    [short] = quota_shortfalls(data)
    assert short['rule_ids'] == [resolved[0]['id']]
    assert [short] == quota_shortfalls(nested)
    assert generate(data, 10, deterministic=True)['precheck_issues'] == generate(
        nested, 10, deterministic=True)['precheck_issues']
    assert data == frozen


@pytest.mark.parametrize('broken,bound', [(None, False), ([], False), ('missing', False), ('body', False),
                                          ('missing', True), ('body', True), ('definition', False),
                                          ('catalogue', False), ('catalogue', True), ('pins', False), ('pins', True),
                                          ('pin', False), ('pin', True), ('unknown', False), ('version', True),
                                          ('subject', False), ('nested_only', False), ('conflicting', False),
                                          ('kind', False), ('invalid_person', False), ('mismatch', False)])
def test_bad_fact_is_refused_before_binding_or_restore(extension, monkeypatch, broken, bound):
    from packages.domain import rule_lines

    data, pid, _ = deepcopy(extension)
    saved = []
    generate(data, 10, deterministic=True, checkpoint=store_checkpoints(saved))
    [checkpoint] = saved
    legacy = keys(data)[1]
    fact = frozen_source(data, pid, broken, bound=bound)
    frozen = deepcopy(data)
    monkeypatch.setattr(rule_lines, 'bound_policies', lambda *a, **kw: pytest.fail('Malformed fact reached binding'))
    monkeypatch.setattr(solver_resume, 'decompress_state', lambda *a, **kw: pytest.fail('Checkpoint read'))
    assert keys(data) == (None, None, None)
    assert worker.generation_preparation_key(data) is None
    for state in (None, checkpoint, {**checkpoint, 'key': legacy}):
        progress = []
        result = generate(data, 5, resume_state=state, progress=progress.append)
        assert result['status'] == 'unsupported_rules'
        assert result['additions'] == result['removals'] == []
        assert_source_error(result['issues'], fact, broken if isinstance(broken, str) else 'line')
        if broken != 'definition':
            assert all(fact['id'] not in str(p.get('precheck_issues')) for p in progress)
        assert generate(data, 5, resume_state=state, cancelled=lambda: True)['status'] == 'cancelled'
        assert data == frozen


@pytest.mark.parametrize('rule', [{'kind': 'allocation_overtime'}, {'kind': 'catalogue', 'id': 'overtime_offers'}])
def test_damaged_history_does_not_hide_overtime_offers(rule):
    from apps.api.snapshots import has_overtime_offers

    rows = [{}, {'definition': None}, {'definition': {'rule': []}}]
    assert not has_overtime_offers({'policies': rows})
    assert has_overtime_offers({'policies': [*rows, {'definition': {'rule': rule}}]})


@pytest.mark.parametrize('path', ['continue', 'worker'])
@pytest.mark.parametrize('broken', ['line', 'missing', 'body', 'catalogue', 'pins', 'definition', 'null_definition',
                                    'goal', 'subject', 'offer', 'partial', 'destinations', 'assembled',
                                    'ambiguous', 'cycle', 'converted_policy_id', 'range_copy', 'native_missing',
                                    'fact_id', 'line_map', 'missing_goal', 'protection_missing', *OUTER_DAMAGE])
def test_bad_fact_retains_identity_on_job_boundary(budget_h, path, broken):
    h = budget_h
    changes = {}
    if broken == 'offer':
        scope = {'person_id': h.seed['people'][0]}
        h.policy({'kind': 'allocation_overtime'}, scope, severity='advisory')
        rule = {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                'metric': 'duties', 'comparison': 'maximum', 'amount': 2}
        changes['quota_id'] = h.policy(rule, scope)['id']
    _, job = start(h, {'search_minutes': 5})
    engine = h.app.state.engine
    if path == 'continue':
        from packages.domain import cp_sat
        from packages.domain.solver_control import SolverControl

        claim = retry_write(engine, worker.claim_job)
        data = claim['input']
        options = GenerationOptions.model_validate(data['generation_options'])
        prepared = cp_sat._prepare(data, 3, 1, SolverControl(), options, False, False)
        state = solver_resume.prepared_state(worker.generation_preparation_key(data), prepared)
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
        result = {'status': 'unknown_time_limit', 'algorithm_version': data['compiler_version'],
                  'input_fingerprint': data['fingerprint'], 'additions': [], 'removals': []}
        assert retry_write(engine, lambda db: worker.finish_job(db, claim, result, None))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        snapshot = deepcopy(row.input_snapshot)
        value = (None if path == 'continue' else []) if broken == 'line' else broken
        fact = frozen_source(snapshot, h.seed['people'][0], value, bound=broken == 'pins', **changes)
        # A reconstructed source indexes its original lines by integer in memory.
        # Freeze the same JSON key types as the job before checking for mutation.
        snapshot = json.loads(json.dumps(snapshot))
        row.input_snapshot = snapshot
        fingerprint = row.input_fingerprint
    if path == 'continue':
        response = h.command('coordinator', 'job.continue', {'reason': 'Check retained inputs'}, job['id'], status=422)
        assert response['error']['code'] == 'SOLVER_RULE_INCOMPATIBLE'
        assert_source_error(response['error']['details'], fact, broken)
    else:
        assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        if path == 'worker':
            assert row.result['status'] == 'unsupported_rules'
            assert_source_error(row.result['issues'], fact, broken)
            # Finishing a job records its receipt. Every frozen source must survive unchanged.
            receipt = row.input_snapshot['generation_manifest']
            snapshot['generation_manifest'] = {**snapshot['generation_manifest'],
                                               'job': receipt['job'], 'result': receipt['result']}
        else:
            assert row.resume_state and row.result['status'] == 'unknown_time_limit'
        assert row.input_fingerprint == fingerprint
        assert row.input_snapshot == snapshot


def personal_target(data, pid):
    return {'id': uid('target'), 'revision': 3, 'status': 'active', 'kind': 'target', 'person_id': pid,
            'department_id': data['workspace']['department_id'],
            'data': {'catalogue_id': 'fair_share', 'catalogue_version': 2,
                     'line': {'id': uid('target-line'), 'numbers': {'target': {'value': 7, 'level': 'medium'}},
                              'settings': {'balance_goal': {'metric': 'hours', 'aim': 'target'}}},
                     'goal_ref': {'policy_id': uid('goal'), 'revision': 1, 'slot': 'target'}}}


def assert_incompatible(data, fact, field, monkeypatch):
    frozen = deepcopy(data)
    monkeypatch.setattr(solver_resume, 'decompress_state', lambda *a, **kw: pytest.fail('Checkpoint read'))
    assert keys(data) == (None, None, None) and worker.generation_preparation_key(data) is None
    for state in (None, {'key': 'old'}):
        assert generate(data, 5, resume_state=state, cancelled=lambda: True)['status'] == 'cancelled'
        result = generate(data, 5, resume_state=state)
        assert result['status'] == 'unsupported_rules' and not result['additions'] and not result['removals']
        assert_issue(result['issues'], fact, field)
    assert data == frozen


@pytest.mark.parametrize('damage', ['missing', 'stale', 'line', 'absent', 'malformed', 'slot'])
def test_personal_goal_requires_exact_source(extension, monkeypatch, damage):
    data, pid, _ = deepcopy(extension)
    fact = personal_target(data, pid)
    data['scheduling_facts'] = [fact]
    if damage != 'missing':
        definition = {'rule': {'kind': 'balance_goal', 'metric': 'hours', 'aim': 'target', 'amount': 10},
                      'severity': 'advisory'}
        data['policies'] = [{'id': uid('goal'), 'revision': 1, 'status': 'active', 'active': True,
                             'kind': 'balance_goal', 'name': 'Goal', 'department_id': fact['department_id'],
                             'definition': PolicyDefinition.model_validate(definition).model_dump(mode='json')}]
        assert all(keys(data))
        if damage == 'slot':
            fact['data']['goal_ref']['slot'] = 'max'
        elif damage == 'stale':
            fact['data']['goal_ref']['revision'] += 1
        elif damage == 'line':
            fact['data']['goal_ref']['line_id'] = uid('missing-line')
        elif damage == 'absent':
            del fact['data']['goal_ref']
        else:
            del fact['data']['goal_ref']['policy_id']
    assert_incompatible(data, fact, 'data.goal_ref', monkeypatch)


def converted_pair(data, pid, flat):
    from packages.domain.rule_catalogue_migration import plan_v2

    data.pop('_catalogue_v2_materialized', None)
    a = quota(data, pid)
    b = quota(data, pid, amount=2)
    b['id'] = uid('second-quota')
    plan = plan_v2([a, b], department_id=a['department_id'])
    assert not plan['blocked']
    data.update(policies=[], source_bindings=plan['bindings'], scheduling_facts=plan['scheduling_facts'])
    [second] = [f for f in data['scheduling_facts']
                if f['data']['line']['source_bindings']['min']['policy_id'] == b['id']]
    if flat:
        second.update(second.pop('data'))
    data['source_bindings'].sort(key=lambda row: row['source_policy_id'] != a['id'])
    return a, b, second


@pytest.mark.parametrize('flat', [False, True])
def test_partial_conversion_cannot_drop_a_personal_minimum(extension, monkeypatch, flat):
    data, pid, _ = deepcopy(extension)
    a, b, second = converted_pair(data, pid, flat)
    assert all(keys(data))
    assert {p['id'] for p in resolved_rule_context(data)['policies']} == {a['id'], b['id']}
    data['source_bindings'] = [data['source_bindings'][0]]
    second['status'] = 'retired'
    assert all(keys(data))
    assert [p['id'] for p in resolved_rule_context(data)['policies']] == [a['id']]
    second['status'] = 'active'
    assert_incompatible(data, second, 'data.line.source_bindings', monkeypatch)


def test_unused_duty_rank_keeps_persisted_reuse(lead_skill):
    data = deepcopy(lead_skill[0])
    rank = uid('unused-rank')
    data['_duty_categories'] = deepcopy(data['categories'])
    data['_duty_categories'][rank] = {'id': rank, 'active': True, 'department_id': data['workspace']['department_id']}
    changed = deepcopy(data)
    changed['_duty_categories'][rank]['active'] = False
    assert keys(data)[:2] == keys(changed)[:2]
    states = []
    cold = generate(data, 10, deterministic=True, checkpoint=store_checkpoints(states))
    [saved] = states
    for key in keys(data)[:2]:
        replay = generate(changed, 10, deterministic=True,
                          resume_state=solver_resume.compress_state({**saved, 'key': key}))
        assert replay['preparation_reused'] and replay['precheck_issues'] == cold['precheck_issues']


def test_calendar_protection_retains_its_own_subject(extension):
    data, _, _ = deepcopy(extension)
    fact = {'id': uid('calendar-fact'), 'revision': 1, 'status': 'active', 'kind': 'protected_time',
            'department_id': data['workspace']['department_id'], 'calendar_entry_id': uid('calendar-entry'),
            'data': {'catalogue_id': 'protected_time', 'catalogue_version': 1,
                     'line': {'id': uid('protection'), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}}}}
    data['scheduling_facts'] = [fact]
    frozen = deepcopy(data)
    assert all(keys(data))
    [rule] = resolved_rule_context(data)['policies']
    assert rule['id'] == fact['id'] and rule['definition']['severity'] == 'mandatory'
    assert rule['definition']['rule']['kind'] == 'restriction'
    assert data == frozen


def converted_amounts(data, pid, *, catalogue=False):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2

    goal = {'kind': 'balance_goal', 'metric': 'hours', 'aim': 'target', 'period': 'custom',
            'starts_on': '2026-01-01', 'ends_on': '2028-01-01', 'person_amounts': {pid: 500, uid('peer'): 600}}
    if catalogue:
        goal = {'kind': 'catalogue', 'id': 'fair_share', 'lines': [
            {'id': uid('annual-line'), 'numbers': {'apply': {'value': None, 'level': 'medium'}},
             'settings': {'balance_goal': {k: v for k, v in goal.items() if k != 'kind'}}},
            {'id': uid('sibling'), 'numbers': {'target': {'value': 5, 'level': 'medium'}},
             'settings': {'balance_goal': {'metric': 'duties', 'aim': 'target'}}}]}
    source = {'id': uid('annual'), 'revision': 4, 'status': 'active', 'active': True, 'kind': goal['kind'],
              'name': 'Annual', 'starts_on': '2026-01-01', 'ends_on': None,
              'department_id': data['workspace']['department_id'],
              'definition': PolicyDefinition.model_validate({
                  'rule': goal, 'severity': 'mandatory' if catalogue else 'advisory'}).model_dump(mode='json')}
    plan = plan_v2([source], department_id=source['department_id'])
    data.update(after_snapshot({'policies': [source]}, plan))
    data.pop('_catalogue_v2_materialized', None)
    return next(f for f in data['scheduling_facts'] if f['person_id'] == pid)


def damaged_conversion(data, pid, damage):
    from packages.domain.rule_lines import bound_policies

    if damage.startswith('converted_'):
        fact = converted_amounts(data, pid)
        field = damage.removeprefix('converted_')
        fact['data']['goal_ref'][field] = {'revision': 3, 'slot': 'max'}.get(field, uid('unrelated'))
        return fact
    if damage == 'assembled_line':
        from packages.domain.rule_catalogue_migration import plan_v2

        lines = [{'id': uid('line' + str(value)), 'numbers': {'min': {'value': value, 'level': 'mandatory'}},
                  'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [pid]}]},
                  'settings': {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}}}
                 for value in (1, 2)]
        source = policy(data, {'kind': 'catalogue', 'id': 'duties_per_period', 'lines': lines})
        plan = plan_v2([source], department_id=source['department_id'])
        assert not plan['blocked']
        data.update(policies=[], scheduling_facts=plan['scheduling_facts'], source_bindings=plan['bindings'])
        data['policies'] = bound_policies([], data)
        assert all(keys(data))
        data['policies'][0]['definition']['rule']['lines'].pop()
        return data['scheduling_facts'][1]
    a, b, fact = converted_pair(data, pid, flat=False)
    binding = data['source_bindings'][1]
    if damage in ('assembled', 'marked'):
        data['policies'] = [p for p in bound_policies([], data) if p['id'] == a['id']]
        if damage == 'marked':
            data['_catalogue_v2_materialized'] = True
        return fact
    if damage in ('ambiguous', 'cycle'):
        fact['status'] = 'retired'
        replacement = {**deepcopy(fact), 'id': uid('next'), 'replaces_id': fact['id'], 'status': 'active'}
        data['scheduling_facts'].append(replacement)
        if damage == 'cycle':
            fact['replaces_id'] = replacement['id']
        else:
            data['scheduling_facts'].append({**deepcopy(replacement), 'id': uid('another')})
    elif damage.startswith('destination.'):
        del binding['destinations'][0][damage.split('.')[1]]
    else:
        del binding[damage]
    return b


@pytest.mark.parametrize('damage', ['assembled', 'marked', 'assembled_line', 'destinations', 'source_order', 'source_revision', 'source_policy_id',
                                    'source', 'source_kind', 'rule_shape', 'source_catalogue_id', 'destination.id', 'destination.kind',
                                    'destination.source_line_index', 'destination.source_line_id', 'destination.line_id',
                                    'ambiguous', 'cycle', 'converted_policy_id', 'converted_line_id',
                                    'converted_revision', 'converted_slot'])
def test_invalid_conversion_refused(extension, monkeypatch, damage):
    data, pid, _ = deepcopy(extension)
    source = damaged_conversion(data, pid, damage)
    assert_incompatible(data, source, source_error_field(damage), monkeypatch)


@pytest.mark.parametrize('flat', [False, True])
@pytest.mark.parametrize('replace', [False, True])
def test_bound_minimum_keeps_approved_subject(extension, flat, replace):
    from packages.domain.validation import evaluate

    data, pid, _ = deepcopy(extension)
    data['quota_context'] = {'complete': True, 'start': '2026-10-01T00:00:00+02:00',
                             'end': '2026-11-01T00:00:00+02:00', 'publications': []}
    other = next(m['person_id'] for m in data['memberships'] if m['person_id'] != pid
                 and m['department_id'] == data['workspace']['department_id'])
    data['applied_planning_population'] = [pid, other]
    quota(data, other)  # Verify the peer can independently owe the same duties.

    def minima():
        report = evaluate(data, quota_only=True)['quota_report']
        assert report['complete']
        return sorted((r['policy_id'], r['person_id'], r['amount']) for r in report['rows']
                      if r['comparison'] == 'minimum' and r['severity'] == 'mandatory')

    assert minima() == [(uid('quota'), other, 1)]
    data['policies'] = []
    a, b, fact = converted_pair(data, pid, flat)
    if replace:
        fact.update(status='retired', revision=2)
        fact = {**deepcopy(fact), 'id': uid('successor'), 'replaces_id': fact['id'], 'status': 'active'}
        data['scheduling_facts'].append(fact)
    expected = sorted([(a['id'], pid, 1), (b['id'], pid, 2)])
    assert minima() == expected
    fact.get('data', fact)['line']['who'] = None
    frozen = deepcopy(data)
    assert all(keys(data))
    assert minima() == expected
    assert solver_minima(data) == expected
    [result] = [p for p in active_rules(data) if p['id'] == b['id']]
    # Retiring the original and approving the replacement each advance the source.
    assert result['revision'] == b['revision'] + (2 if replace else 0)
    assert data == frozen

    if not replace:
        # The independent fact path also retains its subject with no inner filter.
        data.update(source_bindings=[], scheduling_facts=[fact])
        assert minima() == solver_minima(data) == [(fact['id'], pid, 2)]


def solver_minima(data):
    from packages.domain import cp_sat
    from packages.domain.solver_control import SolverControl
    from packages.domain.solver_provenance import requirement

    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    prepared = cp_sat._prepare(data, 10, 1, SolverControl(), options, True, False)
    assert 'model' in prepared, prepared.get('status')
    rules = [requirement(c.name, prepared['data']) for c in prepared['model'].proto.constraints
             if c.name.startswith('policy:')]
    return sorted((r['rule_id'], person, r['amount']) for r in rules if r.get('comparison') == 'minimum'
                  for person in r['person_ids'])


def test_complete_assembly_preserves_retirement_and_rota_adjustment(extension):
    from apps.api.services.planning import adjusted_rules
    from packages.domain.rule_lines import bound_policies

    data, pid, _ = deepcopy(extension)
    a, b, second = converted_pair(data, pid, flat=False)
    assembled = bound_policies([], data)
    assert bound_policies(assembled, data) == assembled
    assert active_rules(active_rules(data), context=data) == active_rules(data)
    assert all(keys({**data, 'policies': assembled}))
    adjustment = {'policy_id': b['id'], 'mode': 'off'}
    remaining = [p for source in assembled if (p := adjusted_rules(source, [adjustment])) is not None]
    assert [p['id'] for p in remaining] == [a['id']]
    adjusted = {**data, 'workspace': {**data['workspace'], 'rule_adjustments': [adjustment]},
                'policies': remaining, '_catalogue_v2_materialized': True}
    assert all(keys(adjusted))
    assert [p['id'] for p in active_rules(adjusted)] == [a['id']]
    second['status'] = 'retired'
    data['policies'] = remaining
    assert all(keys(data))
    assert [p['id'] for p in active_rules(data)] == [a['id']]


def test_partial_split_minimum_cannot_be_covered_by_another_person(extension, monkeypatch):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.rule_lines import bound_policies, named_people

    data, pid, _ = deepcopy(extension)
    peer = next(person for person in data['people'] if person != pid)
    source = quota(data, pid, scope={'person_id': None, 'person_ids': [pid, peer]})
    data = after_snapshot(data, plan_v2([source], department_id=source['department_id']))
    own = next(f for f in data['scheduling_facts'] if f['person_id'] == pid)
    own['data']['line']['numbers']['min']['value'] = 2
    data['policies'] = bound_policies([], data)
    assert all(keys(data))
    copies = active_rules(data)
    assert len(copies) == 2
    assert active_rules(copies, context=data) == copies
    variants = data['policies'][0]['_v2_base_variants']
    variants.remove(next(v for v in variants if named_people(v['line']) == [pid]))
    assert_incompatible(data, own, 'data.line.source_bindings', monkeypatch)


@pytest.mark.parametrize('history', ['body', 'goal'])
def test_converted_goal_replacement_keeps_original_reference_and_review_history(extension, history):
    from packages.domain.rule_lines import bound_policies
    from packages.domain.solver_rules import compatibility_issues

    data, pid, _ = deepcopy(extension)
    original = converted_amounts(data, pid)
    assert not compatibility_issues(data)
    [source] = active_rules(data)
    assert source['definition']['rule']['person_amounts'] == {pid: 500, uid('peer'): 600}
    successor = {**deepcopy(original), 'id': uid('new-amount'), 'replaces_id': original['id'], 'revision': 2}
    successor['data']['line']['numbers']['target']['value'] = 525
    data['scheduling_facts'].append(successor)
    original.update(status='retired', revision=2)
    if history == 'goal':
        original['data']['goal_ref'] = {'revision': 3}
    else:
        original['data'] = ['formerly readable']
    frozen = deepcopy(data)
    assert all(keys(data))
    [source] = bound_policies(data['policies'], data, match_goal_sources=True)
    assert (source['id'], source['revision']) == (uid('annual'), 6)
    assert source['definition']['rule']['person_amounts'] == {pid: 525, uid('peer'): 600}
    reviewed, _ = _reviewed_rules(data, SimpleNamespace(**data['workspace']), captured=True)
    assert reviewed[uid('annual')] == active_rules(data)
    assert data == frozen


def test_bound_group_preserves_individual_filters_and_count_paths(extension):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.validation import named_people

    data, pid, _ = deepcopy(extension)
    peer = next(person for person in data['people'] if person != pid)
    count = {'match': 'all', 'count': 'each', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'count': 'each', 'values': list(data['services'])[:2]}]}
    source = quota(data, pid, scope={'person_id': None, 'person_ids': [pid, peer], 'conditions': count})
    plan = plan_v2([source], department_id=source['department_id'])
    converted = after_snapshot(data, plan)
    [before] = active_rules(data)
    [group] = active_rules(converted)
    assert group['definition'] == before['definition']
    for fact in converted['scheduling_facts']:
        fact['data']['line']['who'] = None
    [group] = active_rules(converted)
    assert named_people(group['definition']['scope']) == {pid, peer}
    assert group['definition']['scope']['conditions'] == before['definition']['scope']['conditions']
    one = next(f for f in converted['scheduling_facts'] if f['person_id'] == pid)
    one['data']['line']['who'] = {'match': 'any', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': [peer]},
        {'field': 'category_ids', 'op': 'any', 'values': [uid('narrow-rank')]}]}
    copies = active_rules(converted)
    assert len(copies) == 2
    [own] = [p for p in copies if named_people(p['definition']['scope']) == {pid}]
    assert uid('narrow-rank') in str(own['definition']['scope']['conditions'])
    assert any(named_people(p['definition']['scope']) == {peer} for p in copies)


@pytest.mark.parametrize('corrupt', ['goal', 'pin', 'policy'])
def test_personal_amount_cannot_move_to_a_sibling_goal(extension, monkeypatch, corrupt):
    data, pid, _ = deepcopy(extension)
    fact = converted_amounts(data, pid, catalogue=True)
    assert all(keys(data))
    amounts = {p['template_line']['id']: p['definition']['rule']['person_amounts'] for p in active_rules(data)}
    assert amounts == {uid('annual-line'): {pid: 500, uid('peer'): 600}, uid('sibling'): {}}
    field = 'data.goal_ref'
    if corrupt == 'goal':
        fact['data']['goal_ref']['line_id'] = uid('sibling')
    else:
        pin = fact['data']['line']['source_bindings']['target']
        if corrupt == 'pin':
            pin['line_id'] = uid('sibling')
        else:
            pin['revision'] += 1
        field = 'data.line.source_bindings'
    assert_incompatible(data, fact, field, monkeypatch)


@pytest.fixture
def personal_case():
    """Three bookable duties, with no database or recurring-series overlay."""
    from .test_plan_202612_workload_resolution import _month_snapshot

    data, ids = _month_snapshot()
    data['workspace'].update(starts_on='2026-10-04', ends_on='2026-10-11')
    data['shifts'] = data['shifts'][3:6]
    for row in data['shifts']:
        for key in ('start', 'end'):
            row[key] = row[key].replace('2027-01', '2026-10')
    for row in data['memberships'] + data['eligibilities']:
        row['starts_on'] = '2025-01-01'
    data.update(focus_ids=[row['id'] for row in data['shifts']], source_bindings=[], scheduling_facts=[],
                recurring_series=[], input_manifest={'dirty_hint': {'revision': 1}})
    data['quota_context'].update(start='2026-10-01T00:00:00+02:00', end='2026-11-01T00:00:00+02:00')
    return data, ids['trainees'][0]


def incomplete_authority(data, pid, damage):
    from packages.domain.rule_catalogue_migration import plan_v2
    from packages.domain.rule_lines import bound_policies

    data.pop('_catalogue_v2_materialized', None)
    data.update(policies=[], scheduling_facts=[], source_bindings=[])
    if damage == 'assembled_line':
        return damaged_conversion(data, pid, damage)
    if damage in ('range_copy', 'scoped_off', 'pinned_copy'):
        source = quota(data, pid, comparison='range', maximum_amount=3)
        plan = plan_v2([source], department_id=source['department_id'])
        data.update(policies=[], source_bindings=plan['bindings'], scheduling_facts=plan['scheduling_facts'])
        [fact] = data['scheduling_facts']
        copies = active_rules(data)
        assert [p['definition']['rule']['comparison'] for p in copies] == ['minimum', 'maximum']
        assert all(keys({**data, 'policies': copies}))
        data['policies'] = copies[1:]
        if damage == 'scoped_off':
            line = data['source_bindings'][0]['destinations'][0]['source_line_id']
            data['workspace']['rule_adjustments'] = [{'id': uid('adjust'), 'policy_id': source['id'], 'mode': 'off',
                'line_id': line, 'number': 'max', 'person_id': uid('peer'), 'starts_on': '2026-10-05', 'ends_on': '2026-10-06'}]
        elif damage == 'pinned_copy':
            data['source_bindings'] = []
        return fact
    if damage == 'native_missing':
        fact = workload(data, pid)
        data.update(scheduling_facts=[fact], _catalogue_v2_materialized=True)
        assert all(keys({**data, 'policies': [fact_policy(fact)]}))
        return fact
    if damage.startswith('missing_'):
        fact = converted_amounts(data, pid, catalogue=damage == 'missing_goal_line')
        assert all(keys(data))
        if damage == 'missing_goal_line':
            [policy] = data['policies']
            lines = policy['definition']['rule']['lines']
            lines[:] = [line for line in lines if 'target' in line['numbers']]
            assert len(lines) == 1
        elif damage == 'missing_amount':
            data['policies'] = bound_policies(data['policies'], data)
            del data['policies'][0]['definition']['rule']['person_amounts'][pid]
        else:
            data['policies'] = []
        return fact
    _, b, fact = converted_pair(data, pid, False)
    if damage in ('fact_id', 'invalid_id', 'history_id'):
        original = deepcopy(fact)
        if damage == 'history_id':
            fact['status'] = 'retired'
            data['scheduling_facts'].append({**original, 'id': uid('later'), 'replaces_id': original['id']})
        if damage == 'fact_id':
            del fact['id']
        else:
            fact['id'] = []
        return original
    data['policies'] = bound_policies([], data)
    if damage == 'line_map':
        next(p for p in data['policies'] if p['id'] == b['id'])['_v2_source_lines'] = None
        return b
    if damage == 'predicate':
        fact['data']['line']['who'] = {'match': 'all', 'conditions': [
            {'field': 'category_ids', 'op': 'any', 'values': [uid('absent')]}]}
    else:
        fact.update(status='retired', revision=2)
        fact = {**deepcopy(fact), 'id': uid('replacement'), 'replaces_id': fact['id'], 'status': 'active'}
        fact['data']['line']['numbers']['min']['value'] = 4
        data['scheduling_facts'].append(fact)
        [current] = [p for p in active_rules({**data, 'policies': []}) if p['id'] == b['id']]
        assert current['definition']['rule']['amount'] == 4
    return fact


@pytest.mark.parametrize('damage', ['assembled_line', 'range_copy', 'scoped_off', 'native_missing', 'stale_copy', 'predicate',
                                    'pinned_copy', 'fact_id', 'invalid_id', 'history_id', 'line_map',
                                    'missing_goal', 'missing_goal_line', 'missing_amount'])
def test_incomplete_personal_authority(personal_case, monkeypatch, damage):
    data, pid = personal_case
    source = incomplete_authority(data, pid, damage)
    if damage not in ('scoped_off', 'native_missing'):
        assert_incompatible(data, source, source_error_field(damage), monkeypatch)
    data['_catalogue_v2_materialized'] = True
    assert_incompatible(data, source, source_error_field(damage), monkeypatch)


def test_review_rejects_unhashable_source_identity(personal_case):
    from packages.domain.rule_lines import RuleBindingError

    data, pid = personal_case
    _, b, _ = converted_pair(data, pid, False)
    data['source_bindings'][1]['source_policy_id'] = []
    with pytest.raises(RuleBindingError) as error:
        _reviewed_rules(data, SimpleNamespace(**data['workspace']))
    assert error.value.field == 'source_bindings.source_policy_id'
    assert error.value.source['id'] == b['id']


@pytest.mark.parametrize('flat', [False, True])
def test_unpinned_preparation_requires_personal_scope(personal_case, monkeypatch, flat):
    data, pid = personal_case
    peer = next(m['person_id'] for m in data['memberships'] if m['person_id'] != pid
                and m['department_id'] == data['workspace']['department_id'])
    data['applied_planning_population'] = [pid, peer]
    a, b, fact = converted_pair(data, pid, flat)
    for row in data['scheduling_facts']:
        row.get('data', row)['line']['source_bindings'] = {}
    fact.get('data', fact)['line']['who'] = None
    assert solver_minima(data) == sorted([(a['id'], pid, 1), (b['id'], pid, 2)])
    current = keys(data)[:2]
    assert worker.generation_preparation_key(data) == current[0]
    saved = []
    fresh = generate(data, 10, deterministic=True, checkpoint=store_checkpoints(saved))
    [state] = saved
    # Same inputs, before personal conversions contributed their scope format to the key.
    with monkeypatch.context() as prior:
        prior.setattr(solver_resume, 'raw_personal_conversion', lambda snapshot: False)
        old = keys(data)[:2]
    assert len(set(current)) == len(set(old)) == 2 and set(old).isdisjoint(current)
    for key in (*old, *current):
        initial = []
        prepared = {**state, 'key': key}
        if key in old:
            prepared['checkpoint_assignments'] = [[s['id'], peer] for s in data['shifts']]
        replay = generate(data, 10, deterministic=True, checkpoint=lambda row: initial.append(deepcopy(row)),
                          resume_state=solver_resume.compress_state(prepared))
        if key in old:
            assert 'model' in initial[0] and not initial[0].get('checkpoint_assignments')
        assert replay['preparation_reused'] is (key in current)
        for field in ('status', 'precheck_issues', 'additions', 'removals'):
            assert replay.get(field) == fresh.get(field)


@pytest.mark.parametrize('grouped', [False, True])
@pytest.mark.parametrize('matches', [False, True])
def test_projected_default_intersects_authored_alternatives(personal_case, grouped, matches):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.validation import evaluate
    from .test_simplify_source_variants_proof import legacy_policy

    data, first = personal_case
    others = [m['person_id'] for m in data['memberships'] if m['person_id'] != first
              and m['department_id'] == data['workspace']['department_id']][:2 if grouped else 1]
    assert len(others) == (2 if grouped else 1)
    people = [first, *others]
    data['applied_planning_population'] = people
    scope = {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': people}]}}
    source = legacy_policy(602, {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum',
                           'amount': 12, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'},
                           scope=scope, rows=[{'person_id': first, 'amount': 8}], department_id=data['workspace']['department_id'])
    data['policies'] = [source]
    plan = plan_v2([source], department_id=source['department_id'])
    for row in plan['scheduling_facts']:
        if row['person_id'] in others:
            row['data']['line']['who'] = {'match': 'any', 'conditions': [
                {'field': 'person_ids', 'op': 'any', 'values': people if matches else [first]},
                {'field': 'category_ids', 'op': 'any', 'values': [uid('absent')]}]}
    bound = after_snapshot(data, plan)
    data['scheduling_facts'] = plan['scheduling_facts']
    expected = sorted([(first, 8)] + ([(person, 12) for person in others] if matches else []))
    for snapshot in (bound, data):
        copies = active_rules(snapshot)
        assert active_rules(copies, context=snapshot) == copies
        assert all(keys({**snapshot, 'policies': copies}))
        report = evaluate(snapshot, quota_only=True)['quota_report']
        assert report['complete']
        assert sorted((r['person_id'], r['amount']) for r in report['rows']
                      if r['severity'] == 'mandatory' and r['comparison'] == 'maximum') == expected


def test_scoped_pause_preserves_other_personal_numbers(personal_case, monkeypatch):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.rule_lines import bound_policies
    from packages.domain.rule_map import adjusted_rules

    data, pid = personal_case
    peer = next(person for person in data['people'] if person != pid)
    line = {'id': uid('range'), 'numbers': {'min': {'value': 1, 'level': 'mandatory'},
            'max': {'value': 3, 'level': 'mandatory'}},
            'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [pid, peer]}]},
            'settings': {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}}}
    source = policy(data, {'kind': 'catalogue', 'id': 'duties_per_period', 'lines': [line]})
    data = after_snapshot(data, plan_v2([source], department_id=source['department_id']))
    [assembled] = bound_policies(data['policies'], data)
    entries = [{'id': uid('pause'), 'policy_id': source['id'], 'mode': 'off', 'line_id': line['id'],
                'number': 'max', 'person_id': peer, 'starts_on': '2026-10-05', 'ends_on': '2026-10-06'}]
    data['workspace']['rule_adjustments'] = entries
    data.update(policies=[adjusted_rules(assembled, entries)], _catalogue_v2_materialized=True)
    copies = active_rules(data)
    assert all(keys(data))
    assert all(keys({**data, 'policies': copies}))
    assert solver_minima(data) == sorted([(source['id'], pid, 1), (source['id'], peer, 1)])
    data['policies'] = [p for p in copies if p['definition']['rule']['comparison'] != 'minimum']
    assert data['policies']
    assert_incompatible(data, data['scheduling_facts'][0], 'data.line.source_bindings', monkeypatch)


def test_captured_goal_distinguishes_undo_history_from_future_authority(personal_case):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.rule_lines import bound_policies

    data, pid = personal_case
    goal = {'id': uid('goal'), 'name': 'Hours', 'department_id': data['workspace']['department_id'],
            'revision': 1, 'status': 'active', 'active': True, 'kind': 'balance_goal',
            'starts_on': '2026-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({'severity': 'advisory', 'rule': {
                'kind': 'balance_goal', 'metric': 'hours', 'aim': 'target', 'amount': 10}}).model_dump(mode='json')}
    data['policies'] = [goal]
    data = after_snapshot(data, plan_v2([goal], department_id=goal['department_id']))
    [original] = data['policies']
    original.update(revision=3)
    undone = deepcopy(original)
    undone.update(id=uid('undone'), status='retired', approved_by=uid('approver'))
    undone['definition']['replaces_id'] = original['id']
    undone['definition']['rule']['lines'][0]['numbers']['target']['value'] = 20
    declined = {**undone, 'id': uid('declined'), 'approved_by': None}
    data['policies'].extend([undone, declined])
    fact = personal_target(data, pid)
    fact['data']['goal_ref'] = {'policy_id': goal['id'], 'revision': goal['revision'] + 4}
    data['scheduling_facts'] = [fact]
    workspace = SimpleNamespace(**data['workspace'])
    live, _ = _reviewed_rules(data, workspace)
    [resolved] = live[goal['id']]
    assert resolved['revision'] == goal['revision'] + 4
    assert resolved['definition']['rule']['amount'] == 10
    assert resolved['definition']['rule']['person_amounts'] == {pid: 7}
    data['policies'].append({**undone, 'id': uid('future'), 'status': 'active', 'revision': 2})
    assert _reviewed_rules(data, workspace, captured=True) == (live, live)
    rows = bound_policies(data['policies'], data, match_goal_sources=True)
    assert {row['id'] for row in rows if row['status'] == 'retired'} == {undone['id'], declined['id']}
    [captured] = active_rules(rows)
    assert captured == resolved
    assert captured['revision'] == resolved['revision']
    assert captured['definition']['rule']['person_amounts'] == {pid: 7}


def test_repeated_mixed_source_reconstructs_personal_bound(personal_case, monkeypatch):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.rule_lines import bound_policies

    data, pid = personal_case
    source = quota(data, pid, scope={'person_id': None}, comparison='maximum', amount=8)
    source['definition']['per_person'] = [{'person_id': pid, 'amount': 3}]
    data = after_snapshot(data, plan_v2([source], department_id=source['department_id']))
    [destination] = data['policies']
    destination['revision'] = 2
    [fact] = data['scheduling_facts']
    data['policies'] = bound_policies(data['policies'], data)
    data['_catalogue_v2_materialized'] = True
    assert all(keys(data))
    assert {p['definition']['rule']['amount'] for p in active_rules(data)} == {3, 8}
    fact['data']['line']['numbers']['max']['value'] = 2
    assert_incompatible(data, fact, 'data.line.source_bindings', monkeypatch)


def test_mixed_pause_clear_and_older_wrapper(personal_case, monkeypatch):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.rule_lines import bound_policies
    from packages.domain.rule_map import adjusted_rules

    data, pid = personal_case
    source = quota(data, pid, scope={'person_id': None}, comparison='maximum', amount=8)
    source['definition']['per_person'] = [{'person_id': pid, 'amount': 3}]
    data = after_snapshot(data, plan_v2([source], department_id=source['department_id']))
    [destination] = data['policies']
    destination['revision'] = 2
    [fact] = data['scheduling_facts']
    [assembled] = bound_policies([destination], data)
    entries = [{'policy_id': source['id'], 'mode': 'off'}]
    assert adjusted_rules(assembled, entries) is None
    data.update(policies=[], _catalogue_v2_materialized=True)
    data['workspace']['rule_adjustments'] = entries
    assert all(keys(data)) and not active_rules(data)
    data['workspace']['rule_adjustments'] = []
    assert keys(data) == (None, None, None)
    older = {k: v for k, v in assembled.items() if k not in ('_v2_department_lines', '_v2_policy_delta')}
    for rows in ([older], [assembled], active_rules([assembled])):
        data['policies'] = rows
        assert all(keys(data))
        assert sorted(p['definition']['rule']['amount'] for p in active_rules(data)) == [3, 8]
    lost = [{k: v for k, v in p.items() if k != '_v2_department_lines'} for p in rows]
    assert_incompatible({**data, 'policies': lost}, source, 'source_bindings.destinations', monkeypatch)
    incomplete = [p for p in rows if p['definition']['rule']['amount'] == 3]
    assert_incompatible({**data, 'policies': incomplete}, fact, 'data.line.source_bindings', monkeypatch)
    fact.update(status='retired', revision=2)
    [remaining] = bound_policies([destination], {**data, '_catalogue_v2_materialized': False})
    assert all(keys({**data, 'policies': [remaining]}))
    assert [p['definition']['rule']['amount'] for p in active_rules([remaining])] == [8]
    assert_incompatible(data, fact, 'data.line.source_bindings', monkeypatch)


def test_mixed_tagged_department_pause_keeps_all_fragments(personal_case, monkeypatch):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from packages.domain.rule_lines import bound_policies
    from packages.domain.rule_map import adjusted_rules

    data, pid = personal_case
    tag = uid('duty-group')
    typ = data['shifts'][0]['assignment_type_id']
    data['tags'] = {tag: {'name': 'Group', 'members': {'assignment_types': [typ]}}}
    line = {'id': uid('department'), 'numbers': {'min': {'value': 1, 'level': 'mandatory'},
            'max': {'value': 3, 'level': 'mandatory'}}, 'where': {'match': 'all', 'conditions': [
                {'field': 'assignment_type_ids', 'op': 'any', 'values': [tag]}]},
            'settings': {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}}}
    personal = {**line, 'id': uid('personal'), 'where': None, 'who': {'match': 'all', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': [pid]}]}}
    source = policy(data, {'kind': 'catalogue', 'id': 'duties_per_period', 'lines': [line, personal]})
    data = after_snapshot(data, plan_v2([source], department_id=source['department_id']))
    [assembled] = bound_policies(data['policies'], data)
    entries = [{'id': uid('pause'), 'policy_id': source['id'], 'mode': 'off', 'line_id': line['id'],
                'number': 'max', 'starts_on': '2026-10-05', 'ends_on': '2026-10-06'}]
    data['workspace']['rule_adjustments'] = entries
    data.update(policies=[adjusted_rules(assembled, entries)], _catalogue_v2_materialized=True)
    with_tags(data)
    copies = active_rules(data)
    department = [p for p in copies if p['template_line']['id'] == line['id']]
    assert sorted(p['template_line']['slot'] for p in department) == ['max', 'max', 'min']
    assert all(typ in str(p['definition']['scope']) for p in department)
    for rows in (data['policies'], copies):
        assert all(keys({**data, 'policies': rows}))
    old_fragments = {k: v for k, v in data['policies'][0].items() if k != '_v2_department_lines'}
    assert_incompatible({**data, 'policies': [old_fragments]}, source, 'source_bindings.destinations', monkeypatch)
    copies.remove(department[-1])
    assert_incompatible({**data, 'policies': copies}, data['scheduling_facts'][0], 'data.line.source_bindings', monkeypatch)


@pytest.mark.parametrize('native', [False, True])
def test_materialized_department_owns_each_bound(personal_case, monkeypatch, native):
    from packages.domain.rule_catalogue_migration import plan_v2
    from packages.domain.validation import evaluate

    data, pid = personal_case
    if native:
        fact = workload(data, pid)
        data.update(scheduling_facts=[fact], policies=[fact_policy(fact)])
        ident = fact['id']
    else:
        source = quota(data, pid, comparison='range', maximum_amount=3)
        plan = plan_v2([source], department_id=source['department_id'])
        data.update(policies=[], source_bindings=plan['bindings'], scheduling_facts=plan['scheduling_facts'])
        [fact] = data['scheduling_facts']
        ident = source['id']
        data['policies'] = active_rules(data)
    data['applied_planning_population'] = [pid]
    for marked in (False, True):
        data['_catalogue_v2_materialized'] = marked
        assert all(keys(data))
        assert solver_minima(data) == [(ident, pid, 1)]
        report = evaluate(data, quota_only=True)['quota_report']
        assert [(r['policy_id'], r['person_id'], r['amount']) for r in report['rows']
                if r['comparison'] == 'minimum'] == [(ident, pid, 1)]
        other = uid('another-department')
        other_fact = {**workload(data, pid), 'id': uid('other-workload'), 'department_id': other}
        multi = {**data, 'scheduling_facts': [fact, other_fact], 'policies': [*data['policies'], fact_policy(other_fact)]}
        assert all(keys(multi)) and solver_minima(multi) == [(ident, pid, 1)]
        damaged = deepcopy(data)
        damaged['policies'][0]['department_id'] = other
        assert_incompatible(damaged, fact, 'data.line.source_bindings', monkeypatch)


def protected_assignment(data, pid, *, live=False, event=False):
    shift = data['shifts'][0]
    shift['participants'] = [{'id': uid('assigned'), 'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                              'participation': 'staff', 'overtime': False, 'team_lead': False}]
    fact = {'id': uid('protection'), 'revision': 1, 'status': 'active', 'kind': 'protected_time',
            'department_id': data['workspace']['department_id'], 'person_id': pid,
            'data': {'catalogue_id': 'protected_time', 'catalogue_version': 1,
                     'line': {'id': uid('restriction'), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}}}}
    if live:
        fact['_current_safety_scope'] = True
        tag = uid('live-group')
        fact['data']['line']['where'] = {'match': 'all', 'conditions': [
            {'field': 'assignment_type_ids', 'op': 'any', 'values': [tag]}]}
        data['_current_safety_scope_inputs'] = {'tags': {tag: {'name': 'Live', 'members': {
            'assignment_types': [shift['assignment_type_id']]}}}}
    if event:
        fact.update(person_id=None, event_occurrence_id=uid('event'))
        fact['data']['interval'] = {'start': shift['start'], 'end': shift['end']}
        fact['data']['line']['who'] = {'match': 'all', 'conditions': [
            {'field': 'person_ids', 'op': 'any', 'values': [pid]}]}
    data.update(scheduling_facts=[fact], policies=[], source_bindings=[])
    return fact


@pytest.mark.parametrize('damage', ['omitted', 'subject', 'live', 'event'])
def test_materialized_protection_matches_assignment(personal_case, monkeypatch, damage):
    from packages.domain.validation import evaluate

    data, pid = personal_case
    fact = protected_assignment(data, pid, live=damage == 'live', event=damage == 'event')
    materialized = with_tags(deepcopy(data))
    for valid in (data, materialized):
        assert all(keys(valid))
        assert any(r['code'] == 'RESTRICTION' and r['person_id'] == pid for r in evaluate(resolved_rule_context(valid))['findings'])
    [policy_copy] = materialized['policies']
    if damage == 'omitted':
        materialized['policies'] = []
    elif damage == 'live':
        del policy_copy['_current_safety_scope']
    elif damage == 'event':
        policy_copy['_protected_interval'] = {k: data['shifts'][1][k] for k in ('start', 'end')}
    else:
        policy_copy['definition']['rule']['lines'][0]['who']['conditions'][0]['values'] = [uid('other-person')]
    assert_incompatible(materialized, fact, 'data.line.source_bindings', monkeypatch)


def test_materialized_protection_separates_old_persisted_keys(personal_case, monkeypatch):
    data, pid = personal_case
    protected_assignment(data, pid)
    missing = {**data, '_catalogue_v2_materialized': True}
    assert keys(missing) == (None, None, None)
    options = GenerationOptions()
    old = [solver_resume._checked_resume_key(missing, options, False, False, advice=(None, {}, {}), legacy=legacy)
           for legacy in (False, True)]
    assert all(keys(data)) and len(set(old)) == 2 and set(keys(data)[:2]).isdisjoint(old)
    assert worker.generation_preparation_key(data) == keys(data)[0]
    with monkeypatch.context() as guard:
        guard.setattr(solver_resume, 'decompress_state', lambda *a, **kw: pytest.fail('Checkpoint read'))
        for key in keys(data)[:2]:
            assert generate(missing, 5, resume_state={'key': key})['status'] == 'unsupported_rules'


def assert_placement_parity(result, cold):
    for field in ('status', 'solver_status', 'weighted_status', 'optimality_proven', 'stop_reason',
                  'validation', 'additions', 'removals'):
        assert result[field] == cold[field]
    assert result['search_stop']['reason'] == cold['search_stop']['reason']
    assert result.get('issues', []) == cold.get('issues', [])


def check_protected_progress(data, result, progress, prepared_issues):
    [fact] = data['scheduling_facts']
    shift = data['shifts'][0]
    sid, pid = shift['id'], fact['person_id']
    rebalance = data.get('generation_options', {}).get('mode') == 'rebalance'
    restored = result['preparation_reused']
    parent = prepared_issues[0] if prepared_issues else {}
    restriction_sample = {'shift_id': sid, 'person_id': pid, 'rule_id': fact['id'],
                          'start': parent.get('start', shift['start']), 'end': parent.get('end', shift['end'])}
    if parent.get('message'):
        restriction_sample['message'] = parent['message'] if restored else parent['message'].rsplit(': ', 1)[-1]
    child = (parent.get('detail') or {}).get('derived_findings', [{}])[0] if parent else {}
    gap_sample = {'shift_id': sid, 'start': child.get('start', parent.get('start', shift['start'])),
                  'end': child.get('end', parent.get('end', shift['end']))}
    if child.get('message'):
        gap_sample['message'] = child['message']
    restriction = {'classification': 'protected', 'severity': 'warning', 'failure_class': 'configuration',
                   'remediation_type': 'schedule', 'rule_version': fact['revision'], 'code': 'RESTRICTION', 'count': 1,
                   'samples': [restriction_sample]}
    gap = {'classification': 'protected', 'severity': 'warning', 'failure_class': 'configuration',
           'remediation_type': 'schedule', 'rule_version': None, 'code': 'COVERAGE_GAP', 'count': 1,
           'samples': [gap_sample]}
    # Restore publishes the parent issue. Its derived gap is in the preparation until validation
    # replaces the original findings with those for the new assignments.
    checking = [] if restored else [('checking', None)]
    if not restored and not rebalance:
        checking.extend([('checking', [restriction]), ('checking', [gap, restriction])])
    assert progress[:len(checking)] == checking
    remaining = progress[len(checking):]
    assert remaining[0][0] == 'preparing'
    expected = [restriction] if restored else [gap, restriction]
    if rebalance:
        expected = [] if restored else None
    assert all(rows == expected for _, rows in remaining)
    if 'precheck_issues' in result:
        assert result['precheck_issues'] == expected
    assert result['validation']['valid'] is rebalance
    assert result['validation']['error_count'] == int(not rebalance)
    if rebalance:
        assert not prepared_issues and not result.get('issues')
        return
    [parent] = prepared_issues
    [final] = result['issues']
    for issue in (parent, final):
        assert issue['protected'] and issue['detail']['rule_severity'] == 'mandatory'
        assert (issue['code'], issue['shift_id'], issue['person_id'], issue['rule_id']) == (
            'RESTRICTION', sid, pid, fact['id'])
    [child] = parent['detail']['derived_findings']
    assert (child['code'], child['severity'], child['shift_id'], child['person_id'], child['rule_id']) == (
        'COVERAGE_GAP', 'error', sid, None, None)
    assert (child['start'], child['end']) == (parent['start'], parent['end'])
    assert child['detail'] == {'required': 1, 'available': 0}


@pytest.fixture
def placement_trace(monkeypatch):
    """Give each generation its own observations before search can replace incoming hints."""
    from packages.domain import cp_sat
    from packages.domain.solver_control import SolverControl

    search, solve, reuse = cp_sat._search, SolverControl.solve, cp_sat._reuse_preparation

    def run(data, *, reused=False, **kwargs):
        entries, progress, hits = [], [], []

        def observe(*args, **kw):
            hint = kw['model'].proto.solution_hint
            entries.append({
                'staffing': set(kw['saved_staffing']), 'fixations': kw['checkpoint_fixations'],
                'prefix': list(kw['hint']), 'solution': kw['has_solution'], 'verified': kw['hint_verified'],
                'confirmed': deepcopy(kw['confirmed_hint']), 'hints': dict(zip(hint.vars, hint.values)),
                'issues': deepcopy(kw['result'].get('issues', [])), 'repair': False, 'first_solve': None,
                'decisions': {pair: kw['choices'][pair].index for pair in kw['decisions'] if pair[0] in kw['selected']},
            })
            return search(*args, **kw)

        def observe_solve(control, solver, model, tier):
            [entry] = entries
            if tier == 'repair':
                entry['repair'] = True
            status = solve(control, solver, model, tier)
            if entry['first_solve'] is None:
                entry['first_solve'] = (tier, status)
            return status

        def observe_hit(kept, *args):
            hits.append(kept)
            return reuse(kept, *args)

        def report(row):
            progress.append((row['stage'], deepcopy(row.get('precheck_issues'))))

        with monkeypatch.context() as spy:
            spy.setattr(cp_sat, '_search', observe)
            spy.setattr(cp_sat, '_reuse_preparation', observe_hit)
            spy.setattr(SolverControl, 'solve', observe_solve)
            result = generate(data, 10, deterministic=True, progress=report, **kwargs)
        [entry] = entries
        assert len(hits) == int(reused and '_prepared_cache' in kwargs)
        assert result['preparation_reused'] is reused
        if not kwargs.get('feasibility_only'):
            check_protected_progress(data, result, progress, entry['issues'])
        return result, entry

    return run


def worker_checkpoint(data, row):
    immutable = {k: v for k, v in row.items() if k not in worker.RESUME_CHECKPOINT_FIELDS}
    checkpoint = worker.checkpoint_fields(row, data['fingerprint'])
    assert immutable['key'] == checkpoint['key']
    return {**solver_resume.compress_state(immutable), 'checkpoint': deepcopy(checkpoint)}


def interrupted_preparation(data, state=None, *, feasibility_only=False):
    from packages.domain import cp_sat
    saved = []

    def interrupt(row):
        saved.append(deepcopy(row))
        raise SystemExit('Lease lost after preparation')

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(cp_sat, '_search', lambda *a, **kw: pytest.fail('Search before interrupted checkpoint'))
        with pytest.raises(SystemExit, match='Lease lost after preparation'):
            generate(data, 10, deterministic=True, resume_state=state, checkpoint=interrupt,
                     feasibility_only=feasibility_only, _recovering_checkpoint=True)
    [prepared] = saved
    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    assert prepared['model'] and prepared['key'] == solver_resume.resume_key(data, options, feasibility_only, False)
    assert prepared['hint'] == [] and prepared['has_solution'] is False
    return prepared


def assert_no_incumbent(entry):
    assert entry['solution'] is False and entry['verified'] is False
    assert entry['prefix'] == [] and entry['confirmed'] is None


@pytest.mark.parametrize('materialized', [False, True])
@pytest.mark.parametrize('mode', [None, 'fill_gaps', 'rebalance'])
def test_missing_protection_cannot_seed_rebuilt_duties(personal_case, placement_trace, materialized, mode):
    raw, pid = personal_case
    protected_assignment(raw, pid)
    if mode is not None:
        raw['generation_options'] = {'mode': mode}
    data = with_tags(deepcopy(raw)) if materialized else raw
    missing = {**raw, '_catalogue_v2_materialized': True}
    options = GenerationOptions.model_validate(raw.get('generation_options', {}))
    current = keys(data)[:2]
    assert all(current) and len(set(current)) == 2
    cold, initial = placement_trace(data)
    assert_no_incumbent(initial)
    assert initial['decisions'] and not initial['staffing'] and initial['fixations'] is None
    assert not initial['repair'] and initial['first_solve'] is not None
    assert cold['status'] == ('candidate_feasible' if mode == 'rebalance' else 'candidate_with_gaps')
    assert len(cold['additions']) == 3
    assert [row['person_id'] for row in cold['removals']] == ([pid] if mode == 'rebalance' else [])
    # Two edits plus the retained incumbent. The stale model must never reach the model reader.
    peer = next(person for person in raw['people'] if person != pid)
    pairs = [[shift['id'], peer if i else pid] for i, shift in enumerate(raw['shifts'])]
    assert len(set(map(tuple, pairs)) & initial['decisions'].keys()) == 2
    for legacy in (False, True):
        old = solver_resume._checked_resume_key(missing, options, False, False, advice=(None, {}, {}), legacy=legacy)
        assert old not in current
        state = worker_checkpoint(data, {'key': old, 'model': 'invalid model', 'checkpoint_assignments': pairs,
                                         'hint': [1], 'has_solution': True, 'confirmed': {'hint': [0]}})
        saved = []
        replay, replay_trace = placement_trace(data, resume_state=state, checkpoint=lambda row: saved.append(deepcopy(row)))
        assert saved[0]['model'] and 'checkpoint_assignments' not in saved[0]
        lease, lease_trace = placement_trace(data, resume_state=state, _recovering_checkpoint=True)
        rebuilt = interrupted_preparation(data, state)
        assert 'checkpoint_assignments' not in rebuilt
        restored, restored_trace = placement_trace(data, reused=True, resume_state=worker_checkpoint(data, rebuilt),
                                                    _recovering_checkpoint=True)
        for result, entry in ((replay, replay_trace), (lease, lease_trace), (restored, restored_trace)):
            assert entry == initial
            assert_placement_parity(result, cold)


@pytest.mark.parametrize('materialized', [False, True])
@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('mode', [None, 'fill_gaps', 'rebalance'])
def test_matching_personal_assignments_survive_lease_loss(personal_case, placement_trace, materialized, legacy, mode):
    from ortools.sat.python import cp_model

    data, pid = personal_case
    protected_assignment(data, pid)
    if mode is not None:
        data['generation_options'] = {'mode': mode}
    if materialized:
        data = with_tags(data)
    saved = []
    cold, initial = placement_trace(data, checkpoint=store_checkpoints(saved))
    assert_no_incumbent(initial)
    [complete] = saved
    pairs = complete['checkpoint_assignments']
    current = keys(data)[:2]
    assert all(current) and current[0] != current[1]
    key = current[legacy]
    matching = worker_checkpoint(data, {**complete, 'key': key})
    restored, loaded = placement_trace(data, reused=True, resume_state=matching)
    assert loaded['solution'] and loaded['prefix'] == complete['hint'] and loaded['prefix']
    assert_placement_parity(restored, cold)
    flat = {'key': key, 'checkpoint_assignments': pairs}
    rebuilt = interrupted_preparation(data, worker_checkpoint(data, flat))
    assert rebuilt['checkpoint_assignments'] == pairs
    expected = {tuple(pair) for pair in pairs}
    ordinary, repair = placement_trace(data, resume_state=flat)
    assert_no_incumbent(repair)
    assert repair['staffing'] == expected and repair['fixations'] is None and repair['repair']
    assert_placement_parity(ordinary, cold)
    for state, reused in ((flat, False), (worker_checkpoint(data, rebuilt), True)):
        result, entry = placement_trace(data, reused=reused, resume_state=state, _recovering_checkpoint=True)
        assert_no_incumbent(entry)
        assert entry['staffing'] == expected
        fixed = {index: int(pair in expected) for pair, index in entry['decisions'].items()}
        assert set(fixed.values()) == {0, 1}
        assert entry['fixations'] == fixed
        assert {index: entry['hints'][index] for index in fixed} == fixed
        tier, status = entry['first_solve']
        assert tier is None and status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        assert not entry['repair']
        assert_placement_parity(result, cold)


@pytest.mark.parametrize('kind', ['person', 'event', 'converted', 'flat'])
@pytest.mark.parametrize('materialized', [False, True])
def test_personal_placements_require_consistent_identity(personal_case, monkeypatch, kind, materialized):
    data, pid = personal_case
    if kind in ('person', 'event'):
        protected_assignment(data, pid, event=kind == 'event')
    else:
        converted_pair(data, pid, flat=kind == 'flat')
    bound = with_tags(deepcopy(data))
    data, other = (bound, data) if materialized else (data, bound)
    normal, legacy = keys(data)[:2]
    assert normal and legacy and normal != legacy
    other_keys = keys(other)[:2]
    assert all(other_keys) and set(other_keys).isdisjoint((normal, legacy))
    with monkeypatch.context() as prior:
        prior.setattr(solver_resume, 'raw_personal_conversion', lambda snapshot: False)
        unversioned = keys(data)[:2]
    assert ((normal, legacy) == unversioned) is materialized
    if not materialized:
        assert set(unversioned).isdisjoint((normal, legacy))
    pairs = [[data['shifts'][1]['id'], pid]]
    with monkeypatch.context() as guard:
        guard.setattr(solver_resume, 'decompress_state', lambda *a, **kw: pytest.fail('Checkpoint read'))
        assert generate(data, 5, cancelled=lambda: True, resume_state={'key': normal})['status'] == 'cancelled'
    for state in (
        {'checkpoint_assignments': pairs},
        {'key': other_keys[0], 'checkpoint_assignments': pairs},
        {'key': other_keys[1], 'checkpoint_assignments': pairs},
        {'checkpoint': {'key': normal, 'checkpoint_assignments': pairs}},
        {'key': normal, 'model': 'invalid model', 'checkpoint': {'checkpoint_assignments': pairs}},
        {'key': normal, 'checkpoint_assignments': pairs, 'checkpoint': {'key': legacy}},
        {'key': legacy, 'checkpoint_assignments': pairs, 'checkpoint': {'key': normal}},
    ):
        assert 'checkpoint_assignments' not in interrupted_preparation(data, state)


@pytest.mark.parametrize('inactive', [{'status': 'retired'}, {'on': False}])
def test_inactive_protection_preserves_unrelated_recovery(personal_case, inactive):
    data, pid = personal_case
    protected_assignment(data, pid).update(inactive)
    pairs = [[data['shifts'][1]['id'], pid]]
    rebuilt = interrupted_preparation(data, {'key': 'old', 'checkpoint_assignments': pairs})
    assert rebuilt['checkpoint_assignments'] == pairs


@pytest.fixture
def feasibility_hit(placement_trace, monkeypatch):
    from ortools.sat.python import cp_model
    from packages.domain.solver_control import SolverControl

    def run(data, state):
        cache = {}
        # Only an unsolved model is kept. Exercise the real cache insertion and lookup.
        with monkeypatch.context() as first:
            first.setattr(SolverControl, '_solve_once', lambda *a, **kw: cp_model.UNKNOWN)
            warm, initial = placement_trace(data, feasibility_only=True, _prepared_cache=cache)
        assert warm['status'] == 'unknown_time_limit' and len(cache) == 1
        assert initial['first_solve'][1] == cp_model.UNKNOWN
        assert_no_incumbent(initial)
        result, entry = placement_trace(data, reused=True, feasibility_only=True, _prepared_cache=cache,
                                        resume_state=state, _recovering_checkpoint=True)
        assert entry['first_solve'] is not None
        assert not entry['staffing'] and not entry['repair']
        assert entry['hints'] == initial['hints'] and entry['decisions'] == initial['decisions']
        return result, entry

    return run


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('materialized', [False, True])
def test_personal_feasibility_cache_checks_checkpoint_identity(personal_case, placement_trace, feasibility_hit,
                                                              legacy, materialized):
    data, pid = personal_case
    protected_assignment(data, pid)
    data['generation_options'] = {'mode': 'rebalance'}
    # Force a mix of selected and unselected decisions even for a zero-objective probe.
    for shift in data['shifts']:
        shift['type_snapshot']['definition']['requirements'][0]['maximum'] = 1
    if materialized:
        data = with_tags(data)
    options = GenerationOptions.model_validate(data['generation_options'])
    key, other = [solver_resume.resume_key(data, options, True, False, legacy=value) for value in (legacy, not legacy)]
    assert key and other and key != other
    saved = []
    cold, initial = placement_trace(data, feasibility_only=True, checkpoint=store_checkpoints(saved))
    assert cold['status'] == 'candidate_feasible'
    [complete] = saved
    pairs, prefix = complete['checkpoint_assignments'], complete['hint']
    assert pairs and prefix and complete['has_solution']
    assignments = {'checkpoint_assignments': pairs}
    solution = {**assignments, 'hint': prefix, 'has_solution': True, 'provisional': False,
                'confirmed': {'hint': prefix, 'has_solution': True, 'provisional': False}}
    for payload in (assignments, solution):
        matching = worker_checkpoint(data, {**payload, 'key': key})
        result, entry = feasibility_hit(data, matching)
        assert result['status'] == cold['status']
        for field in ('validation', 'additions', 'removals', 'weighted_status'):
            assert result[field] == cold[field]
        if payload is solution:
            assert entry['prefix'] == entry['confirmed'] == prefix
            assert entry['solution'] and entry['verified'] and entry['fixations'] is None
        else:
            assert_no_incumbent(entry)
            chosen = set(map(tuple, pairs))
            expected = {index: int(pair in chosen) for pair, index in entry['decisions'].items()}
            assert set(expected.values()) == {0, 1}
            assert entry['fixations'] == expected
        for rejected in (
            payload,
            {**payload, 'key': 'stale'},
            {**solver_resume.compress_state({'key': key}), 'checkpoint': payload},
            {**payload, 'key': key, 'checkpoint': {'key': other}},
        ):
            replay, observed = feasibility_hit(data, rejected)
            assert_no_incumbent(observed)
            assert observed['fixations'] is None and observed == initial
            assert_placement_parity(replay, cold)


@pytest.mark.parametrize('authority', ['live', 'advice', 'duty'])
def test_reverted_personal_authority_rejects_equal_key_placements(personal_case, extension, monkeypatch,
                                                                 feasibility_hit, placement_trace, authority):
    # Older writers omitted a private overlay. Reverting it recreates the old key, but the
    # saved preparation still contains the overlay and can disprove the match.
    if authority == 'advice':
        target, origin = tagged(extension, 'direct', 'service_ids', True)
        fact = protected_assignment(deepcopy(target), extension[1])
        for snapshot in (target, origin):
            snapshot['scheduling_facts'] = [fact]
        field, projection = '_series_write_types', input_manifest.quota_advice_inputs
    else:
        origin, pid = personal_case
        protected_assignment(origin, pid, live=authority == 'live')
        origin['generation_options'] = {'mode': 'rebalance'}
        target = deepcopy(origin)
        if authority == 'live':
            target.pop('_current_safety_scope_inputs')
            field, projection = '_current_safety_scope_inputs', input_manifest.live_safety_scope_inputs
        else:
            rank = origin['memberships'][0]['category_id']
            origin['_duty_categories'] = deepcopy(origin['categories'])
            origin['_duty_categories'][rank]['ends_on'] = '2026-10-05'
            field, projection = '_duty_categories', input_manifest.duty_authority_changes
    omitted = {k: value for k, value in origin.items() if k != field}
    assert projection(origin) != projection(target)
    assert solver_resume.has_active_personal_scope(target)
    options = GenerationOptions.model_validate(target.get('generation_options', {}))
    subject = target['scheduling_facts'][0]['person_id']
    pairs = [[target['shifts'][0]['id'], next(pid for pid in target['people'] if pid != subject)]]
    restore = solver_resume.restore
    restored = []

    def observe_restore(*args, **kwargs):
        prepared = restore(*args, **kwargs)
        if prepared is not None:
            restored.append(projection({**target, field: prepared['data'][field]}))
        return prepared

    monkeypatch.setattr(solver_resume, 'restore', observe_restore)
    for feasibility in (False, True):
        saved = interrupted_preparation(origin, feasibility_only=feasibility)
        current = [solver_resume.resume_key(target, options, feasibility, False, legacy=legacy)
                   for legacy in (False, True)]
        assert all(current) and current[0] != current[1] and saved['key'] not in current
        assert current == [solver_resume.resume_key(omitted, options, feasibility, False, legacy=legacy)
                           for legacy in (False, True)]
        if feasibility:
            cold, initial = placement_trace(target, feasibility_only=True)
            assert cold['status'] in ('candidate_feasible', 'requirements_conflict')
        for key in current:
            for solved in (False, True):
                restored.clear()
                row = {**saved, 'key': key, 'checkpoint_assignments': pairs}
                if solved:
                    row.update(hint=[1], has_solution=True, provisional=False, confirmed={'hint': [0]})
                state = worker_checkpoint(target, row)
                if feasibility:
                    replay, entry = feasibility_hit(target, state)
                    assert_no_incumbent(entry)
                    assert entry['fixations'] is None and entry == initial
                    if cold['status'] == 'candidate_feasible':
                        assert_placement_parity(replay, cold)
                    else:
                        assert replay['status'] == cold['status'] and replay['solver_status'] == cold['solver_status']
                else:
                    rebuilt = interrupted_preparation(target, state)
                    assert 'checkpoint_assignments' not in rebuilt
                assert restored == [projection(origin)]


def test_retired_last_fact_rejects_stale_copies(personal_case, monkeypatch):
    from packages.domain.rule_lines import bound_policies

    data, pid = personal_case
    a, b, second = converted_pair(data, pid, False)
    stale = bound_policies([], data)
    second.update(status='retired', revision=2)
    assert [p['id'] for p in active_rules(data)] == [a['id']]
    assert any(p['id'] == b['id'] for p in stale)
    for marked in (False, True):
        data['_catalogue_v2_materialized'] = marked
        assert all(keys({**data, 'policies': [p for p in stale if p['id'] != b['id']]}))
        assert_incompatible({**data, 'policies': stale}, second, 'data.line.source_bindings', monkeypatch)


def test_native_target_requires_materialized_attachment(personal_case, monkeypatch):
    from packages.domain.rule_lines import bound_policies

    data, pid = personal_case
    fact = personal_target(data, pid)
    goal = {'id': uid('goal'), 'revision': 1, 'status': 'active', 'active': True, 'kind': 'balance_goal',
            'name': 'Goal', 'department_id': fact['department_id'],
            'definition': PolicyDefinition.model_validate({'severity': 'advisory', 'rule': {
                'kind': 'balance_goal', 'metric': 'hours', 'aim': 'target', 'amount': 10}}).model_dump(mode='json')}
    data['scheduling_facts'] = [fact]
    data['policies'] = bound_policies([goal], data)
    data['_catalogue_v2_materialized'] = True
    assert all(keys(data))
    del data['policies'][0]['definition']['rule']['person_amounts'][pid]
    assert_incompatible(data, fact, 'data.goal_ref', monkeypatch)
    fact['data']['goal_ref']['revision'] += 1
    assert all(keys(data))


@pytest.mark.parametrize('damage', OUTER_DAMAGE)
def test_malformed_policy_envelope_refused_before_indexing(personal_case, monkeypatch, damage):
    from packages.domain.rule_lines import RuleBindingError

    data, pid = personal_case
    source = damaged_policy_row(data, pid, damage)
    field = OUTER_DAMAGE[damage]
    with pytest.raises(RuleBindingError) as error:
        _reviewed_rules(data, SimpleNamespace(**data['workspace']))
    assert error.value.field == field and error.value.kind == 'policy'
    assert_incompatible(data, source, field, monkeypatch)

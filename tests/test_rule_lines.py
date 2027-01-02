"""The one resolver (docs/design/rule-catalogue.md §3): a catalogue rule's lines as the old rule copies every check reads,
most specific line wins only between lines with the same where, safety entries never outrank."""
import gc
import time
import uuid
from datetime import datetime, timezone

import pytest

from packages.domain import rule_lines
from packages.domain.conditions import OUTRANKED, active_rules, conditions_match, scope_tree
from packages.domain.solver_rules import compatibility_issues, definition_issues

A, B, C, PROG, CLINIC, VIP = (str(uuid.uuid4()) for _ in range(6))


def line(**fields):
    return {'id': str(uuid.uuid4()), **fields}


def person(*people):
    return {'conditions': [{'field': 'person_ids', 'values': list(people)}]}


def rule(entry, *lines, settings=None, **row):
    return {'id': str(uuid.uuid4()), 'name': entry, 'kind': 'catalogue', 'status': 'active', 'active': True, 'department_id': 'd',
            'revision': 1, 'starts_on': '2026-01-01', 'ends_on': None, **row,
            'definition': {'rule': {'kind': 'catalogue', 'id': entry, 'settings': settings or {}, 'lines': list(lines)}}}


def internal(copy):
    tree = copy['definition']['scope'].get('conditions') or {'conditions': []}
    return [{**c, 'values': [v.rsplit(':', 1)[-1] for v in c['values']]} if c['field'] == OUTRANKED else c
            for c in tree['conditions'] if 'conditions' not in c and c['field'] in (OUTRANKED, 'person_ids') and c['op'] == 'none']


def test_seeded_lines_attach_only_to_their_exact_revision_and_are_idempotent():
    from copy import deepcopy

    original = rule('fair_share', line(numbers={'apply': {'level': 'medium'}}))
    original['revision'] = 3
    extra = line(numbers={'apply': {'level': 'high'}}, settings={'balance_goal': {'metric': 'hours'}})
    seeds = [{'policy_id': original['id'], 'policy_revision': 3, 'line': extra}]
    before = deepcopy(original)
    [composed] = rule_lines.seeded_policies([original], seeds)
    assert composed['definition']['rule']['lines'] == before['definition']['rule']['lines'] + [extra]
    assert rule_lines.seeded_policies([composed], seeds) == [composed]
    assert original == before
    assert rule_lines.seeded_policies([{**original, 'revision': 2}], seeds) == [{**original, 'revision': 2}]
    assert rule_lines.seeded_policies([{**original, 'revision': 4}], seeds) == [{**original, 'revision': 4}]


def test_nested_rule_defaults_remain_json_values():
    assert rule_lines._defaults('balance_goal')['share_adjustment'] == {'mode': 'percent', 'value': 100}


@pytest.mark.parametrize('complete', [False, True])
@pytest.mark.parametrize('whole_context', [False, True])
def test_active_rules_keeps_caller_data_unchanged_with_fair_share_findings(h, complete, whole_context):
    from copy import deepcopy

    from apps.api.snapshots import DomainSnapshot
    from packages.domain.validation import evaluate, prepare_assignment_trials
    goal = rule('fair_share', line(numbers={'apply': {'level': 'medium'}},
                                 settings={'balance_goal': {'metric': 'duties'} if complete else {}}))
    snapshot = h.snapshot(h.workspace())
    snapshot['policies'].append(goal)
    snapshot.pop('_fair_share_goal_findings', None)
    snapshot.pop('_fair_share_goal_read_quality', None)
    original = deepcopy(snapshot)
    resolved = active_rules(snapshot) if whole_context else active_rules(snapshot['policies'], context=snapshot)
    assert (goal['id'] in {policy['id'] for policy in resolved}) == complete
    assert snapshot == original
    materialized = DomainSnapshot(deepcopy(snapshot), read_quality=deepcopy(snapshot.read_quality))
    materialized['policies'] = rule_lines.bound_policies(materialized['policies'], materialized,
                                                       read_quality=materialized.read_quality)
    materialized['_catalogue_v2_materialized'] = True
    for prepared in (snapshot, prepare_assignment_trials(snapshot),
                     materialized, prepare_assignment_trials(materialized)):
        findings = [finding for finding in evaluate(prepared)['findings']
                    if finding['code'] == 'FAIR_SHARE_GOAL_INCOMPLETE']
        assert [finding['rule_id'] for finding in findings] == ([] if complete else [goal['id']])
        if findings:
            assert findings[0]['severity'] == 'warning'
            assert findings[0]['detail'] == {'stored_incomplete': True, 'policy_id': goal['id']}
    assert snapshot == original


def test_each_number_is_the_old_kind_it_writes_in_the_order_checks_read():
    week = {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-11-01', 'window_alignment': 'calendar_week'}}
    r = rule('duties_per_week', line(numbers={'min': {'value': 1}, 'max': {'value': 4}, 'target': {'value': 2, 'level': 'high'}}, settings=week),
             line(numbers={'max': {'value': 5}}, settings={'max_duties': {}}))
    copies = active_rules([r])
    assert [(c['kind'], c['definition']['rule'].get('comparison'), c['template_line']['slot']) for c in copies] == [
        ('block_quota', 'minimum', 'min'), ('block_quota', 'maximum', 'max'), ('max_duties', None, 'max'), ('block_quota', 'target', 'target')]
    assert {c['id'] for c in copies} == {r['id']} and [c['template_line']['line'] for c in copies] == [0, 0, 1, 0]
    target = copies[-1]['definition']
    assert (target['severity'], target['strength'], target['exception_allowed'], target['rule']['amount']) == ('advisory', 'high', False, 2.0)
    assert copies[2]['definition']['rule'] == {'kind': 'max_duties', 'maximum': 5, 'window': 'week', 'window_days': 7,
                                               'include_overtime': True, 'group_by': 'all'}
    assert active_rules(copies) == copies  # idempotent


def test_numbers_of_one_check_are_one_copy_and_a_preference_is_never_mandatory():
    [run] = active_rules([rule('days_in_a_row', line(numbers={'min': {'value': 2, 'level': 'low'}, 'max': {'value': 5, 'level': 'low'}},
                                                         settings={'run_length': {}}))])
    assert (run['kind'], run['definition']['rule']['minimum'], run['definition']['rule']['maximum'], run['template_line']['slot']) == (
        'run_length', 2, 5, 'min+max')
    [limit] = active_rules([rule('days_in_a_row', line(numbers={'max': {'value': 6}}))])
    assert limit['kind'] == 'max_consecutive_days' and limit['definition']['severity'] == 'mandatory'
    with pytest.raises(ValueError, match='preference'):
        active_rules([rule('days_in_a_row', line(numbers={'max': {'value': 6}}, settings={'run_length': {}}))])


def test_who_and_where_land_where_the_old_scopes_had_them():
    [c] = active_rules([rule('duties_per_week', line(numbers={'max': {'value': 3}}, weekdays=[0, 1], start_time='08:00', end_time='16:00',
        who={'conditions': [{'field': 'programme_ids', 'values': [PROG]}, {'field': 'tags', 'values': ['VIP']}]},
        where={'conditions': [{'field': 'service_ids', 'values': [CLINIC]}, {'field': 'assignment_type_ids', 'values': [A, B]}]}))])
    scope = c['definition']['scope']
    assert (scope['programme_id'], scope['service_ids'], scope['weekdays'], scope['start_time']) == (PROG, [CLINIC], [0, 1], '08:00')
    assert scope['conditions']['conditions'] == [{'field': 'tags', 'op': 'any', 'values': ['VIP']},
                                                 {'field': 'assignment_type_ids', 'op': 'any', 'values': [A, B]}]


def test_most_specific_line_wins_only_on_the_same_where():
    everyone, mine, vip = line(numbers={'max': {'value': 5}}), line(who=person(A), numbers={'max': {'value': 3}}), \
        line(who=person(A), where={'conditions': [{'field': 'service_ids', 'values': [VIP]}]}, numbers={'max': {'value': 2}})
    copies = {c['template_line']['id']: c for c in active_rules([rule('duties_per_week', everyone, mine, vip)])}
    assert internal(copies[everyone['id']]) == [{'field': OUTRANKED, 'op': 'none', 'values': [mine['id']]}]
    assert internal(copies[mine['id']]) == [] and internal(copies[vip['id']]) == []  # a different where: both apply


def test_equal_tiers_other_dates_and_other_settings_both_apply():
    ranks = line(who={'conditions': [{'field': 'category_ids', 'values': [B]}]}, numbers={'max': {'value': 4}})
    tagged = line(who={'conditions': [{'field': 'tags', 'values': ['exceptional_trainee']}]}, numbers={'max': {'value': 6}})
    copies = {c['template_line']['id']: c for c in active_rules([rule('duties_per_week', ranks, tagged)])}
    assert internal(copies[ranks['id']]) == internal(copies[tagged['id']]) == []
    early = line(numbers={'max': {'value': 5}}, ends_on='2026-12-01')
    later = line(who=person(A), numbers={'max': {'value': 3}}, starts_on='2027-01-01')
    other = line(who=person(C), numbers={'max': {'value': 3}}, settings={'max_duties': {'include_overtime': False}})
    copies = {c['template_line']['id']: c for c in active_rules([rule('duties_per_week', early, later, other)])}
    assert all(internal(c) == [] for c in copies.values())


def test_lines_measuring_different_things_neither_outrank_nor_duplicate():
    from packages.domain.rule_lines import duplicates
    block = {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-11-01'}}
    week = line(numbers={'max': {'value': 5}}, settings={'max_duties': {}})
    day = line(who=person(A), numbers={'max': {'value': 1}}, settings={'max_duties': {'window': 'day'}})
    quota = line(who=person(A), numbers={'min': {'value': 1}, 'max': {'value': 3}}, settings=block)
    r = rule('duties_per_period', week, day, quota)
    assert r['definition']['rule']['lines'] and all(internal(c) == [] for c in active_rules([r]))  # a week, a day, a block
    assert duplicates(r['definition']['rule']) == []
    again = line(who=person(A), numbers={'max': {'value': 2}}, settings={'max_duties': {'window': 'day'}})
    assert duplicates(rule('duties_per_period', week, day, again)['definition']['rule']) == [(1, 2)]
    mondays = {**again, 'weekdays': [0]}  # another set of days counts other duties: both apply
    assert duplicates(rule('duties_per_period', week, day, mondays)['definition']['rule']) == []


def test_safety_lines_never_outrank():
    copies = active_rules([rule('people_per_session', line(numbers={'min': {'value': 2}}),
                                line(who={'conditions': [{'field': 'category_ids', 'values': [B]}]}, numbers={'min': {'value': 1}}))])
    assert all(internal(c) == [] for c in copies)


def test_a_quota_line_a_person_outranks_leaves_them_out_for_the_block():
    block = {'block_quota': {'starts_on': '2026-10-04', 'ends_on': '2026-11-01'}}
    everyone, mine = line(numbers={'max': {'value': 5}}, settings=block), line(who=person(A), numbers={'max': {'value': 2}}, settings=block)
    copies = {c['template_line']['id']: c for c in active_rules([rule('duties_per_period', everyone, mine)])}
    assert internal(copies[everyone['id']]) == [{'field': 'person_ids', 'op': 'none', 'values': [A]}]


def holds(data, policy, person_id, day):
    a = datetime.fromisoformat(f'{day}T00:00:00+00:00')
    b = datetime.fromisoformat(f'{day}T23:00:00+00:00')
    return conditions_match(data, scope_tree(policy['definition']['scope']), person_id, None, a, b)


def test_the_outranked_line_stops_for_that_person_only_while_the_winner_holds():
    everyone, mine = line(numbers={'max': {'value': 5}}), line(who=person(A), numbers={'max': {'value': 3}}, starts_on='2026-10-10')
    row = rule('duties_per_week', everyone, mine)
    copies = active_rules([row])
    data = {'organisation': {'timezone': 'UTC'}, 'people': {A: {}, B: {}}, 'policies': copies}
    loser = next(c for c in copies if c['template_line']['id'] == everyone['id'])
    assert not holds(data, loser, A, '2026-10-12') and holds(data, loser, B, '2026-10-12')
    assert holds(data, loser, A, '2026-10-05')  # before A's own line starts, the line for everyone is theirs
    stored = {**data, 'policies': [row]}  # a reader holding the same stored rule reads the same
    assert not holds(stored, loser, A, '2026-10-12') and holds(stored, loser, B, '2026-10-12')


def test_a_rule_switched_off_has_no_copies():
    assert active_rules([rule('keep_off', line(numbers={'apply': {'value': None}}), **{})]) != []
    off = rule('keep_off', line(numbers={'apply': {'value': None}}))
    off['definition']['rule']['on'] = False
    assert active_rules([off]) == []


def test_definition_issues_name_the_line():
    good = rule('duties_per_week', line(numbers={'max': {'value': 5}}))['definition']
    assert definition_issues(good) == []
    # A copy is checked with its own scope (pooled cover needs its clinics): a valid pooled line is no issue.
    pooled_ok = rule('people_per_session', line(where={'conditions': [{'field': 'service_ids', 'values': [CLINIC]}]}, numbers={'min': {'value': 2}},
                                                 settings={'minimum_cover': {'aggregation': 'service_group'}}))['definition']
    assert definition_issues(pooled_ok) == []
    no_block = rule('duties_per_month', line(numbers={'max': {'value': 5}}))['definition']
    [issue] = definition_issues(no_block)
    assert issue['field'] == 'definition.rule.lines.0' and issue['message'].startswith('Line 1:')
    pooled = rule('people_per_session', line(numbers={'min': {'value': 2}}, settings={'minimum_cover': {'aggregation': 'service_group'}}))['definition']
    assert 'Pooled coverage requires' in definition_issues(pooled)[0]['message']  # the old safety validations still apply
    fine = rule('hours_per_period', line(numbers={'max': {'value': 1 / 3}}, settings={'block_quota': {}}, starts_on='2026-10-01',
                                         ends_on='2026-11-01'))['definition']
    assert definition_issues(fine)[0]['code'] == 'UNSUPPORTED_SOLVER_PRECISION'


def hours(value, side='max', **block):
    return line(numbers={side: {'value': value}}, settings={'block_quota': block},
                starts_on='2026-10-01', ends_on='2026-11-01')


def precision_issue(index):
    return {'field': f'definition.rule.lines.{index}.rule.amount', 'code': 'UNSUPPORTED_SOLVER_PRECISION',
            'message': 'Use a simpler fraction for this value.'}


@pytest.fixture
def expansions(monkeypatch):
    calls = []
    expand = rule_lines.expand

    def record(policy, outrank=True, *, stored_goal=True):
        copies = expand(policy, outrank, stored_goal=stored_goal)
        calls.append((policy['id'], outrank, stored_goal, len(copies)))
        return copies

    monkeypatch.setattr(rule_lines, 'expand', record)
    return calls


def test_compatibility_expands_once_then_runtime_applies_precedence(expansions):
    from copy import deepcopy

    everyone = line(numbers={'max': {'value': 5}})
    mine = line(who=person(A), numbers={'max': {'value': 3}})
    policy = rule('duties_per_week', everyone, mine)
    data = {'policies': [policy], '_catalogue_v2_materialized': True}
    before = deepcopy(data)
    assert compatibility_issues(data) == []
    broad, specific = active_rules(data)
    assert internal(broad) == [{'field': OUTRANKED, 'op': 'none', 'values': [mine['id']]}]
    assert internal(specific) == []
    assert expansions == [('', False, False, 2), (policy['id'], True, True, 2)]
    assert data == before


def test_disjoint_quota_is_a_successful_empty_expansion(expansions):
    disjoint = hours(1 / 3, starts_on='2026-11-01', ends_on='2026-12-01')
    assert definition_issues(rule('hours_per_period', disjoint)['definition']) == []
    assert expansions == [('', False, False, 0)]


def test_precision_uses_strict_copy_order_even_when_switched_off(expansions):
    definition = rule('hours_per_period', hours(1 / 3), hours(2 / 3, 'min'))['definition']
    definition['rule']['on'] = False
    assert definition_issues(definition) == [precision_issue(1), precision_issue(0)]
    assert expansions == [('', False, False, 2)]
    assert definition['rule']['on'] is False
    assert rule_lines.issues(definition) == []


def test_combined_failure_without_line_issues_retries_for_precision(monkeypatch):
    definition = rule('hours_per_period', hours(1 / 3), hours(2 / 3, 'min'))['definition']
    original = rule_lines.expand
    calls = []

    def fail_combined(policy, outrank=True, *, stored_goal=True):
        count = len(policy['definition']['rule']['lines'])
        calls.append((count, outrank, stored_goal))
        if count == 2 and not stored_goal:
            raise ValueError('Only the combined strict expansion fails')
        return original(policy, outrank, stored_goal=stored_goal)

    monkeypatch.setattr(rule_lines, 'expand', fail_combined)
    assert rule_lines.issues(definition) == []
    assert calls == [(2, False, False), (1, True, False), (1, True, False)]
    calls.clear()
    assert definition_issues(definition) == [precision_issue(1), precision_issue(0)]
    assert calls == [(2, False, False), (1, True, False), (1, True, False), (2, False, True)]


def test_reversed_bounds_stop_before_expansion(expansions):
    reversed_bounds = hours(3)
    reversed_bounds['numbers']['min'] = {'value': 5}
    definition = rule('hours_per_period', hours(1 / 3), reversed_bounds)['definition']
    assert definition_issues(definition)[0]['field'] == 'definition.rule.catalogue.lines.1.numbers.max'
    assert definition_issues(definition, historical=True) == rule_lines.issues(definition) == [
        {'field': 'definition.rule.lines.1.numbers', 'code': 'INVALID_RULE_DEFINITION',
         'message': 'Line 2: minimum must not exceed target or maximum of the same measure'}]
    assert expansions == []


def test_line_errors_precede_precision_and_keep_source_order():
    missing = [line(numbers={'max': {'value': n}}, settings={'block_quota': {}}) for n in (3, 4)]
    definition = rule('hours_per_period', hours(1 / 3), *missing)['definition']
    definition['rule']['on'] = False
    assert definition_issues(definition) == rule_lines.issues(definition) == [
        {'field': f'definition.rule.lines.{n}', 'code': 'INVALID_RULE_DEFINITION',
         'message': f'Line {n + 1}: Input should be a valid date'} for n in (1, 2)]


def test_historical_limits_and_stored_quotas_still_use_strict_copies(monkeypatch, expansions):
    from packages.contracts import schemas

    zero = rule('days_in_a_row', line(numbers={'max': {'value': 0}}))['definition']
    zero['rule']['catalogue_version'] = 2
    assert definition_issues(zero)[0]['field'] == 'definition.rule.catalogue.lines.0.numbers.max'
    assert definition_issues(zero, historical=True) == []
    monkeypatch.setattr(schemas, 'QUOTA_PRORATION_WRITES', False)
    quota = rule('hours_per_period', hours(1 / 3, proration_bounds='none'))['definition']
    assert schemas.QUOTA_PRORATION_READ_ONLY in definition_issues(quota)[0]['message']
    assert definition_issues(quota, stored_quota=True) == [precision_issue(0)]
    assert expansions == [('', False, False, 1)] * 2


def test_goal_weight_is_strict_unless_deferred():
    goal = line(numbers={'apply': {'level': 'medium'}}, settings={'balance_goal': {'metric': 'duties', 'weight': 0.03125}})
    definition = rule('fair_share', goal)['definition']
    assert definition_issues(definition, historical=True, defer_goals=True) == []
    assert definition_issues(definition, historical=True) == [
        {'field': 'definition.rule.lines.0', 'code': 'INVALID_RULE_DEFINITION',
         'message': 'Line 1: Use at most four decimal places for fairness weights and shares'}]


def test_compatibility_cancellation_stops_before_next_expansion(expansions):
    policies = [rule('duties_per_week', line(numbers={'max': {'value': n}})) for n in (3, 4)]
    checks = 0

    def check_budget():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise RuntimeError('cancelled')

    with pytest.raises(RuntimeError, match='cancelled'):
        compatibility_issues({'policies': policies, '_check_budget': check_budget})
    assert expansions == [('', False, False, 1)]


@pytest.fixture(scope='module')
def department_active_rules():
    clinics = [str(uuid.uuid4()) for _ in range(7)]
    lines = [line(numbers={'max': {'value': 3 + n % 3}}, who=person(str(uuid.uuid4())) if n % 10 else None,
                  where={'conditions': [{'field': 'service_ids', 'values': [clinics[n % 7]]}]}) for n in range(1000)]
    big = rule('duties_per_week', *lines)
    gc.collect()  # Exclude prior fixtures; collection stays enabled during this cold expansion.
    began = time.process_time()
    first = active_rules([big])
    cold = time.process_time() - began
    warm = []
    for _ in range(3):  # the best of three: a collector pause is not the resolver
        began = time.process_time()
        again = active_rules([big])
        warm.append(time.process_time() - began)
    warm = min(warm)
    print('active rules CPU seconds', {'cold': cold, 'warm': warm})
    return first, again, warm, cold, rule_lines._expanded.cache_info().hits


def test_active_rules_stays_within_budget_at_department_scale(department_active_rules):
    first, again, _, _, cache_hits = department_active_rules
    assert len(first) == len(again) == 1000
    assert cache_hits >= 1
    assert again[0] is not first[0] and again[0]['definition']['rule'] is not first[0]['definition']['rule']  # own copies each call


@pytest.mark.cpu_budget
def test_active_rules_stays_within_budget_at_department_scale_cpu_budget(department_active_rules):
    import coverage
    _, _, warm, cold, _ = department_active_rules
    # About 0.08 s cold (once per process and rule version) and 0.005 s warm on a developer machine; coverage tracing
    # (CI) is several times slower. CPU time excludes contention from parallel test workers.
    scale = 6 if coverage.Coverage.current() else 1
    assert warm < 0.05 * scale and cold < 1.0 * scale, (warm, cold)


def test_tags_on_lines_read_as_their_members_and_a_tagged_who_is_a_group():
    from packages.domain.conditions import with_tags
    team, clinic_tag = str(uuid.uuid4()), str(uuid.uuid4())
    tags = {team: {'name': 'exceptional_trainee', 'members': {'people': [A, B]}}, clinic_tag: {'name': 'VIP_Clinics', 'members': {'services': [VIP]}}}
    everyone, group, mine = line(numbers={'max': {'value': 5}}), line(who=person(team), numbers={'max': {'value': 4}}), \
        line(who=person(A), numbers={'max': {'value': 3}})
    vip = line(where={'conditions': [{'field': 'service_ids', 'values': [clinic_tag]}]}, numbers={'max': {'value': 2}})
    data = with_tags({'tags': tags, 'people': {A: {}, B: {}}, 'policies': [rule('duties_per_week', everyone, group, mine, vip)]})
    copies = {c['template_line']['id']: c for c in active_rules(data['policies'])}
    assert copies[vip['id']]['definition']['scope']['service_ids'] == [clinic_tag, VIP]
    assert internal(copies[group['id']]) == [{'field': OUTRANKED, 'op': 'none', 'values': [mine['id']]}]  # the tag is a group
    assert internal(copies[everyone['id']]) == [{'field': OUTRANKED, 'op': 'none', 'values': [group['id'], mine['id']]}]


def test_damaged_fair_share_settings_types_are_skipped_when_inactive_and_reported_when_active():
    from copy import deepcopy

    from pydantic import ValidationError
    from packages.domain.conditions import with_tags
    from packages.domain.rule_map import rule_number

    shapes = [
        {'settings': 'x', 'lines': []},
        {'settings': {'balance_goal': 'x'}, 'lines': []},
        {'lines': [{'id': 'l1', 'numbers': {}, 'settings': 'x'}]},
        {'lines': [{'id': 'l1', 'numbers': {}, 'settings': {'balance_goal': 'x'}}]},
        {'lines': [{'id': 'l1', 'numbers': {}, 'settings': ['x']}]},
        {'lines': [{'id': 'l1', 'numbers': {}, 'settings': {'balance_goal': 5}}]},
        {'lines': [{'id': 'l1', 'numbers': 'x', 'settings': {'balance_goal': {'metric': 'duties'}}}]},
        {'lines': [{'id': 'l1', 'numbers': {'target': 'x'}, 'settings': {'balance_goal': {'metric': 'duties'}}}]},
        {'lines': None},
        {'lines': 'x'},
        {'lines': [None]},
    ]
    tags = {str(uuid.uuid4()): {'name': 'Synthetic tag', 'members': {'people': [A]}}}

    for extra in shapes:
        base_rule = {'kind': 'catalogue', 'id': 'fair_share', 'catalogue_version': 2, 'on': True,
                     'settings': {}, 'lines': [], **extra}
        for state in ({'status': 'retired'}, {'active': False}):
            inactive = {'id': str(uuid.uuid4()), 'name': 'Fair share', 'kind': 'catalogue',
                        'status': 'active', 'active': True, 'department_id': 'd', 'revision': 1,
                        'definition': {'rule': deepcopy(base_rule)}, **state}
            assert rule_lines.unreadable_history(inactive) is True
            for ctx in (None, {'fairness_default_window': {'period': 'rota'}}, {'scoring_version': 'legacy'}):
                rq = {}
                assert active_rules([deepcopy(inactive)], context=ctx, read_quality=rq) == []
                assert rq.get('_fair_share_goal_findings', []) == []
            tagged = with_tags({'tags': tags, 'people': {A: {}}, 'policies': [deepcopy(inactive)]})
            assert tagged['policies'] == []

        active = {'id': str(uuid.uuid4()), 'name': 'Fair share', 'kind': 'catalogue',
                  'status': 'active', 'active': True, 'department_id': 'd', 'revision': 1,
                  'definition': {'rule': deepcopy(base_rule)}}
        assert rule_lines.unreadable_history(active) is False
        original = deepcopy(active)
        for ctx in (None, {'fairness_default_window': {'period': 'rota'}}, {'scoring_version': 'legacy'}):
            rq = {}
            assert active_rules([active], context=ctx, read_quality=rq) == []
            findings = rq.get('_fair_share_goal_findings', [])
            assert len(findings) == 1
            assert findings[0]['code'] == 'FAIR_SHARE_GOAL_INVALID'
            assert findings[0]['rule_id'] == active['id']
        tagged = with_tags({'tags': tags, 'people': {A: {}}, 'policies': [deepcopy(active)]})
        rq = {}
        assert active_rules(tagged['policies'], read_quality=rq) == []
        assert [f['code'] for f in rq.get('_fair_share_goal_findings', [])] == ['FAIR_SHARE_GOAL_INVALID']
        assert active == original

    with pytest.raises(ValidationError):
        rule_lines.fair_share_goal_settings({'kind': 'catalogue', 'id': 'fair_share', 'settings': 'x'})
    with pytest.raises(ValidationError):
        rule_lines.fair_share_goal_settings({'kind': 'catalogue', 'id': 'fair_share'}, {'id': 'l1', 'settings': 'x'})
    with pytest.raises(ValidationError):
        rule_lines.fair_share_goal_settings({'kind': 'catalogue', 'id': 'fair_share'},
                                            {'id': 'l1', 'settings': {'balance_goal': 'x'}})
    assert rule_number({'kind': 'catalogue', 'id': 'duties_per_week',
                        'lines': [{'id': 'l1', 'numbers': {'max': {'value': 3}}, 'settings': 'x'}]}) is None


@pytest.mark.parametrize('version,catalogue_id,metric', [
    (1, 'other_counts_per_period', 'session_units'),
    (1, 'duties_per_period', 'duties'),
    (2, 'workload_limit', 'duties'),
    (2, 'workload_limit', 'session_units'),
])
@pytest.mark.parametrize('bound,level', [
    ('min', 'mandatory'),
    ('max', 'mandatory'),
    ('target', 'medium'),
])
def test_undated_counting_rule_matches_dated_twin_without_mutating_input(version, catalogue_id, metric, bound, level):
    from copy import deepcopy

    line_id = str(uuid.uuid4())
    base_line = {
        'id': line_id,
        'numbers': {bound: {'value': 2, 'level': level}},
        'settings': {'block_quota': {'metric': metric}},
    }
    undated = rule(catalogue_id, base_line, starts_on='2026-10-01', ends_on=None)
    undated['definition']['rule']['catalogue_version'] = version
    twin = rule(catalogue_id, {**base_line, 'starts_on': '2026-10-01', 'ends_on': '2027-10-01'},
                id=undated['id'], starts_on='2026-10-01', ends_on=None)
    twin['definition']['rule']['catalogue_version'] = version

    original = deepcopy(undated)
    copies = active_rules([undated])
    twin_copies = active_rules([twin])
    assert copies == twin_copies
    assert len(copies) == 1
    assert copies[0]['starts_on'] == '2026-10-01'
    assert copies[0]['ends_on'] == '2027-10-01'
    assert copies[0]['definition']['rule']['starts_on'] == '2026-10-01'
    assert copies[0]['definition']['rule']['ends_on'] == '2027-10-01'
    assert copies[0]['_quota_full_window'] == ('2026-10-01', '2027-10-01')
    assert rule_lines.source_lines(undated) == rule_lines.source_lines(twin)
    assert rule_lines.unresolved_lines(undated) == []
    assert undated == original


def test_undated_counting_rule_keeps_explicit_rule_end_and_normalizes_repeating_quota():
    # A rule with its own end date keeps that exact block interval (never stretched to a year).
    short = rule('other_counts_per_period',
                 line(numbers={'min': {'value': 2, 'level': 'mandatory'}},
                      settings={'block_quota': {'metric': 'session_units'}}),
                 starts_on='2026-10-01', ends_on='2026-12-01')
    [short_copy] = active_rules([short])
    assert (short_copy['starts_on'], short_copy['ends_on']) == ('2026-10-01', '2026-12-01')
    assert short_copy['_quota_full_window'] == ('2026-10-01', '2026-12-01')

    # A repeating monthly quota stored without line dates or explicit repeat matches with_blocks.
    raw_line = line(numbers={'min': {'value': 1, 'level': 'mandatory'}})
    repeating = rule('duties_per_month', raw_line, starts_on='2026-10-01', ends_on=None)
    [dated_line] = rule_lines.with_blocks('duties_per_month', {}, [raw_line], '2026-10-01', 1)
    twin = rule('duties_per_month', dated_line, id=repeating['id'], starts_on='2026-10-01', ends_on=None)
    assert active_rules([repeating]) == active_rules([twin])
    [rep_copy] = active_rules([repeating])
    assert rep_copy['definition']['rule']['repeat'] is True
    assert rep_copy['definition']['rule']['starts_on'] == '2026-10-01'
    assert rep_copy['definition']['rule']['ends_on'] is None

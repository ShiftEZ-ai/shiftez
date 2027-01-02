"""Eligibility reads share rule inputs only while the audience facts stay fixed."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from apps.api.services import fairness as service
from packages.contracts.schemas import PolicyDefinition
from packages.domain import conditions, fairness as f
from packages.domain.rule_lines import RuleBindingError
from tests.test_engine_fairness_review import A, B, DEPT, duty, policy, uid, world
from tests.test_fairness_context_cache import modern


def count_resolutions(monkeypatch):
    calls = []
    resolve = conditions.resolved_rule_context
    eligible = f.eligible_people

    def counted(data):
        calls.append(data)
        return resolve(data)

    def audience(*args, **kwargs):
        # Other readers, such as proration, may resolve their own rules independently.
        with monkeypatch.context() as patch:
            patch.setattr(conditions, 'resolved_rule_context', counted)
            return eligible(*args, **kwargs)

    monkeypatch.setattr(f, 'eligible_people', audience)
    return calls


def test_history_and_reports_resolve_once_each_and_keep_ordered_results(monkeypatch):
    data = modern(world([duty(1, 12, [A]), duty(2, 16, [B])], '2026-10-11', '2026-10-18'))
    goals = [{**policy({'metric': metric, 'period': period}), 'id': uid(200 + n)}
             for n, (metric, period) in enumerate((('duties', 'month'), ('hours', 'month'), ('session_units', 'rota')))]
    data.update(policies=goals, fairness_history_start='2026-10-01')
    db = SimpleNamespace(scalars=lambda _: [], execute=lambda _: [('duties', A, date(2026, 10, 4), 1)])
    calls = count_resolutions(monkeypatch)
    assert f.goal_reports(data, []) == [] and not calls
    history = service.history(db, data, goals)
    assert len(calls) == 1
    assert history[f.goal_identity(goals[0])]['people'][A]['value'] == 1
    data['fairness_history'] = history
    before = deepcopy(data)
    groups = f.goal_groups(data)
    reports = f.goal_reports(data, groups)
    assert len(calls) == 2
    assert [r['metric'] for r in reports] == ['duties', 'hours', 'session_units']
    assert reports == [f.goal_report(data, f.comparison_goal(group)) for group in groups]
    assert len(calls) == 5
    assert data == before


def test_each_publication_resolves_its_own_qualification_facts(monkeypatch):
    skill = uid(80)
    goals = [{**policy({'metric': metric, 'period': 'month', 'share_by': 'equal'}), 'id': uid(200 + n)}
             for n, metric in enumerate(('duties', 'hours'))]
    restriction = {**goals[0], 'id': uid(300), 'definition': PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'capability_ids': [skill]}, 'rule': {'kind': 'restriction'},
    }, context={'historical': True}).model_dump(mode='json')}
    data = modern(world([], '2026-10-11', '2026-10-18'))
    data.update(policies=[*goals, restriction], capabilities={skill: {}}, exceptions=[], fairness_history_start='2026-10-01')

    def published(day, blocked):
        grant = {'person_id': blocked, 'department_id': DEPT, 'capability_id': skill,
                 'service_id': None, 'starts_on': '2020-01-01'}
        return SimpleNamespace(id=uid(400 + day), starts_on=date(2026, 10, day), ends_on=date(2026, 10, day + 3),
                               effective_until=None, snapshot={'shifts': [duty(1, day)], 'fairness_qualification': {
                                   'grants': [grant]}})

    # Same shift id, different grants, with Oct 4–6 uncovered between publications.
    publications = [published(1, A), published(7, B)]
    db = SimpleNamespace(scalars=lambda _: iter(publications), execute=lambda _: [])
    before = deepcopy((data, publications))
    calls = count_resolutions(monkeypatch)
    history = service.history(db, data, goals)
    assert [[grant['person_id'] for grant in ctx['grants']] for ctx in calls] == [[], [A], [B]]
    assert [sorted(row['people']) for row in history.values()] == [[A, B], [A, B]]
    assert (data, publications) == before
    publications.pop()
    assert [list(row['people']) for row in service.history(db, data, goals).values()] == [[B], [B]]


def test_changed_facts_reenter_the_resolver_and_budget_checks_are_never_cached(monkeypatch):
    data = modern(world([duty(1, 5)]))
    goal = policy({'metric': 'duties'})
    data.update(policies=[goal], tags={uid(90): {'name': 'Team', 'members': {'people': [A]}}})
    before = deepcopy(data)
    calls = count_resolutions(monkeypatch)
    shared = {**data, '_eligibility_rule_cache': {}}

    def audience(view):
        return f.eligible_people(view, goal, [A, B])

    assert audience(shared) == audience(shared) == [A, B]
    assert len(calls) == 1
    changes = {
        'memberships': [{**data['memberships'][0], 'ends_on': '2026-10-05'}, data['memberships'][1]],
        'people': {**data['people'], B: {**data['people'][B], 'active': False}},
        'generation_role_bindings': {A: [uid(91)]}, 'tags': {}, '_current_safety_scope_inputs': {'tags': {}},
        'source_bindings': [], 'scheduling_facts': [], 'policy_seed_lines': [], 'policies': [],
        'organisation': {**data['organisation'], 'id': uid(92)}, 'workspace': {**data['workspace'], 'department_id': uid(93)},
    }
    for key, value in changes.items():
        expected = audience({**data, key: value})
        count = len(calls)
        assert audience({**shared, key: value}) == expected
        assert len(calls) == count + 1, key
    checks = []
    budgeted = {**shared, '_check_budget': lambda: checks.append(True)}
    assert audience({**data, '_check_budget': budgeted['_check_budget']}) == [A, B]
    per_call = len(checks)
    checks.clear()
    count = len(calls)
    assert audience(budgeted) == audience(budgeted) == [A, B]
    assert len(calls) == count + 2 and len(checks) == 2 * per_call > 0
    assert data == before


def test_resized_bindings_still_fail_closed():
    data = modern(world([duty(1, 5)]))
    data.update(_eligibility_rule_cache={}, source_bindings=[])
    goal = policy({'metric': 'duties'})
    assert f.eligible_people(data, goal, [A, B]) == [A, B]
    data['source_bindings'].append({'data': {}})
    with pytest.raises(RuleBindingError):
        f.eligible_people(data, goal, [A, B])


def test_resolved_inputs_keep_each_goals_own_caches_and_focus():
    data = modern(world([duty(1, 5)]))
    data.update(_eligibility_rule_cache={}, _line_index_cache={}, _policy_applies_cache={})
    first = f._eligibility_context(data)
    first['_line_index_cache']['only-first'] = True
    second = {**data, 'focus_ids': [], '_line_index_cache': {}, '_policy_applies_cache': {}}
    view = f._eligibility_context(second)
    assert view['policies'] is first['policies']
    assert view['_line_index_cache'] is second['_line_index_cache'] and not view['_line_index_cache']
    assert view['_policy_applies_cache'] is second['_policy_applies_cache']
    assert f.eligible_people(second, policy({'metric': 'duties'}), [A, B]) == []

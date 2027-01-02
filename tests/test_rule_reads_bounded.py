"""Rule reads do work once per distinct answer and say exactly what the longer way round says."""
import random
from collections import Counter
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import rule_catalogue
from packages.contracts.rule_catalogue import catalogue_entry
from packages.domain import rule_lines as R
from packages.domain import rule_map
from packages.domain.conditions import scope_applies, scope_matches_throughout
from packages.domain.rule_lines import scope_of
from packages.domain.time import local_midnight
from packages.domain.validation import index_person_rows
from . import once_a_minute
from .test_rule_check_segmentation import U, catalogue, department, who, window
from .test_rule_lines_scale import L, made, random_line


def test_check_reuses_precedence_only_for_the_same_tagged_deduplicated_lines(monkeypatch):
    from apps.api.services import people, policies

    data, (a, b, c), ranks, *_ = department(people_n=3, zone='UTC')
    data.update(programme_memberships=[], rotations=[], people={p: {'id': p, 'active': True} for p in (a, b, c)})
    data['memberships'] = [{'id': U('membership'), 'person_id': b, 'department_id': 'dept',
                            'category_id': ranks[1], 'starts_on': '2026-07-01'}]
    tag = U('group')
    pair = who('person_ids', a, b)
    scopes = [pair, pair, who('person_ids', a), who('person_ids', b, c), who('person_ids', tag), who('category_ids', ranks[1])]
    lines = [{'id': L(n), 'who': scope, 'numbers': {'max': {'value': 5, 'level': 'mandatory'}},
              'starts_on': '2026-07-01', 'ends_on': '2026-07-08'} for n, scope in enumerate(scopes)]
    lines[3]['starts_on'] = '2026-07-03'
    original = deepcopy(lines)

    def period(db, actor, first, last):
        member = b if actor.organisation_id == 'one' else c
        tags = {tag: {'name': 'group', 'members': {'people': [member]}}}
        return {**data, 'tags': tags}, local_midnight(first, 'UTC'), local_midnight(last, 'UTC')

    monkeypatch.setattr(rule_catalogue, 'catalogue_version', lambda *args: None)
    monkeypatch.setattr(policies, 'people_period', period)
    monkeypatch.setattr(people, 'period_records', lambda *args: {'memberships': data['memberships']})
    both_apply = R.both_apply
    checked = []

    def compare(row, **kwargs):
        with (patch.object(R, '_by_number', wraps=R._by_number) as groups,
              patch.object(R, 'outranking_by_number', wraps=R.outranking_by_number) as precedence):
            pairs = both_apply(row, **kwargs)
            assert groups.call_count == precedence.call_count == 0
        assert pairs == both_apply(row)
        checked.append(pairs)
        return pairs

    monkeypatch.setattr(R, 'both_apply', compare)
    for organisation, expected in [('one', [(0, 3, '2026-07-03'), (4, 5, None)]), ('two', [(0, 3, '2026-07-03')])]:
        actor = SimpleNamespace(department_id='dept', organisation_id=organisation)
        result = rule_catalogue._check(None, actor, catalogue_entry('duties_per_week', 1), {'lines': lines},
                                       check_day=date(2026, 7, 1))
        assert result['issues'] == []
        assert [d['lines'] for d in result['duplicates']] == [[0, 1]]
        assert [(o['line'], o['winners']) for o in result['overlaps']] == [(0, [2]), (4, [0, 2, 3]), (5, [0, 2, 3])]
        assert [(w['other'], w['line'], w.get('from')) for w in result['warnings'] if w['kind'] == 'both'] == expected
        assert lines == original
    assert checked == [[(0, 2), (3, 4)]] * 2


def test_only_quota_maxima_need_precedence_to_check_for_uncounted_work():
    limit = {'id': L(0), 'numbers': {'max': {'value': 5}}}
    own = {'id': L(1), 'who': who('person_ids', U('one')), 'numbers': {'max': {'value': 7}}}
    policy = made('duties_per_week', [limit, own], {'max_duties': {}, 'block_quota': {'window_alignment': 'calendar_week'}})
    with patch.object(R, 'outranking_by_number', wraps=R.outranking_by_number) as precedence:
        assert R.uncounted_elsewhere(policy) == []
        precedence.assert_not_called()
    # The minimum makes the maximum a quota, even without explicit line settings.
    own['numbers']['min'] = {'value': 1}
    assert R.uncounted_elsewhere(policy) == [(1, 0)]
    own['numbers']['max']['value'] = 4
    assert R.uncounted_elsewhere(policy) == []


# One reader's people side ---------------------------------------------------------------------------------------------

def random_tree(r, facts, depth=0):
    def leaf():
        field = r.choice(['service_ids', 'location_ids', 'assignment_type_ids', *facts])
        values = r.sample(facts[field], r.randint(1, 2)) if field in facts else [U(field)]
        return {'field': field, 'op': r.choice(['any', 'any', 'none', 'all']), 'values': values}
    children = [random_tree(r, facts, depth + 1) if depth < 2 and r.random() < .3 else leaf() for _ in range(r.randint(1, 3))]
    return {'match': r.choice(['all', 'all', 'any']), 'conditions': children}


@pytest.mark.parametrize('seed', range(120))
def test_the_people_side_of_a_scope_reaches_the_same_people(seed):
    r = random.Random(seed)
    data, people, ranks, programmes, rotation_types = department(people_n=12)
    data = {**data, '_person_rows': index_person_rows(data), '_line_index_cache': {}}
    facts = {'person_ids': people, 'category_ids': ranks, 'programme_ids': programmes, 'rotation_type_ids': rotation_types,
             'tags': ['night', 'senior']}
    line = {'where': r.choice([None, random_tree(r, {})]), 'who': r.choice([None, random_tree(r, facts)]),
            'weekdays': r.sample(range(7), r.randint(1, 7)), 'start_time': r.choice(['00:00', '08:00'])}
    scope = {**scope_of(line), **r.choice([{}, {'conditions': random_tree(r, facts)}]), '_current_safety_scope': False}
    kept = deepcopy(scope)
    side = rule_map.person_side_scope(scope)
    assert scope == kept
    a, b = window(data)
    middle = local_midnight(date(2024, 5, 1), 'Europe/London')
    for lo, hi in ((a, b), (a, middle), (middle, b)):
        for person in people:
            for ask in (scope_applies, scope_matches_throughout):
                assert ask(data, side, person, None, lo, hi) == ask(data, scope, person, None, lo, hi), (scope, side)


def clinic_lines(count):
    clinics = [U(f'clinic{n}') for n in range(count)]
    return clinics, [{'id': U(f'at {clinic}'), 'where': {'match': 'all', 'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
                      'who': who('category_ids', U('rank0')), 'weekdays': [n % 7], 'numbers': {'max': {'value': 3}}}
                     for n, clinic in enumerate(clinics)]


def test_lines_that_differ_only_in_their_clinic_ask_each_person_once(monkeypatch):
    data, people, *_ = department(people_n=20)
    _, lines = clinic_lines(40)
    asked = Counter()

    def counted(data, scope, person, *args):
        asked[person] += 1
        return scope_applies(data, scope, person, *args)
    monkeypatch.setattr(rule_catalogue, 'scope_applies', counted)
    a, b = window(data)
    would, _ = rule_catalogue._reach(data, [catalogue(lines)], a, b, include_held=False)
    assert max(asked.values()) == 1 and len({frozenset(found) for found in would.values()}) == 1
    monkeypatch.undo()
    for line in lines[:3]:
        assert would[line['id']] == rule_catalogue._reach(data, [catalogue([line])], a, b, include_held=False)[0][line['id']]


def test_reached_people_of_many_clinics_match_each_line_alone(monkeypatch):
    data, people, *_ = department(people_n=20)
    clinics, lines = clinic_lines(30)
    data['services'] = {clinic: {'id': clinic, 'active': True, 'department_id': 'dept'} for clinic in clinics}
    a, b = window(data)

    def found(lines):
        row = catalogue(lines)
        return rule_map.reach(data, [row], a, b, details=True)['details'][row['id']]['lines']
    alone = [{**row, 'line': n} for n, line in enumerate(lines) for row in found([line])]
    calls = Counter()

    def counted(view, scope, person, shift, *args, **kwargs):
        calls[person, *args] += 1
        return scope_matches_throughout(view, scope, person, shift, *args, **kwargs)
    monkeypatch.setattr(rule_map, 'scope_matches_throughout', counted)
    assert found(lines) == alone and any(row['people'] for row in alone)
    assert max(calls.values()) == 1


def test_reach_of_chosen_rules_is_their_part_of_the_whole():
    data, people, ranks, *_ = department(people_n=20)
    rows = [{**catalogue([{'id': U(f'{name} {n}'), 'who': side, 'numbers': {'max': {'value': 3 + n}}}
                          for n, side in enumerate((None, who('category_ids', ranks[0]), who('person_ids', people[0])))]), 'id': U(name)}
            for name in ('one', 'two')]
    a, b = window(data)
    whole = rule_catalogue._reach(data, rows, a, b)
    chosen = rule_catalogue._reach(data, rows, a, b, only={rows[1]['id']})
    mine = {line['id'] for line in rows[1]['definition']['rule']['lines']}
    assert chosen == tuple({line: people for line, people in part.items() if line in mine} for part in whole)


# How lines relate -----------------------------------------------------------------------------------------------------

def pairwise_relations(policy, would=None):
    """Every line against every broader one, each with everything it could say."""
    rule = policy['definition']['rule']
    lines, entry, out = rule['lines'], R._entry(rule), {}
    tiers, spans, takes_over = [R.tier(line) for line in lines], R._spans(rule, lines, policy), R._strength_takes_over(policy, R._entry(rule))
    where = [(R._canonical_tree(line.get('where')), sorted(line.get('weekdays') or range(7)), line.get('start_time', '00:00'),
              line.get('end_time', '24:00')) for line in lines]
    for n, line in enumerate(lines):
        candidates, strictest = [], {}
        for k, other in enumerate(lines):
            shared = set(line['numbers']) & set(other['numbers'])
            if (tiers[k] >= tiers[n] or not R._meets(spans[k], spans[n]) or not shared
                    or would is not None and not would.get(line['id'], set()) & would.get(other['id'], set())):
                continue
            settings = all(R._group(rule, line, key, list(line['numbers'])) == R._group(rule, other, key, list(other['numbers'])) for key in shared)
            safety = any(R._slot(entry, key, rule, line, list(line['numbers']))['kind'] in R.NEVER_OVERRIDDEN for key in shared)
            reason = ('safety' if safety else 'where_differs' if where[n] != where[k] else 'settings_differ' if not settings else
                      'strength_differs' if not all(takes_over(key, k, n) for key in shared) else None)
            effective = {}
            for key in shared:
                values = [x['numbers'][key]['value'] for x in (line, other) if x['numbers'][key]['value'] is not None]
                own = line['numbers'][key]['value']
                effective[key] = own if own is not None else values[0] if values else None
                if reason is not None:
                    strictest.setdefault(key, []).extend(values)
            candidates.append(((reason is None, where[n] == where[k], settings, tiers[k], -k), k, reason, effective, shared))
        if not candidates:
            continue
        (_, same_where, *_), k, reason, effective, shared = max(candidates, key=lambda found: found[0])
        if reason is not None:
            effective.update({key: (min if key == 'max' else max)(values) for key, values in strictest.items() if values})
        out[line['id']] = {
            'line_id': lines[k]['id'], 'line_no': k + 1, 'overrides': reason is None, 'reason': reason, 'both_apply': reason is not None,
            'fix': {'strength_differs': 'match_strength', 'settings_differ': 'match_settings' if same_where else None}.get(reason),
            'default_settings': R._settings(rule, lines[k]), 'effective_numbers': effective,
            'default_severity': {key: lines[k]['numbers'][key].get('level', 'mandatory') for key in shared}}
    return out


@pytest.mark.parametrize('seed', range(200))
def test_relations_say_what_every_pair_says(seed):
    r = random.Random(seed)
    entry = r.choice(['duties_per_month', 'duties_per_week', 'rest_between_duties'])
    policy = made(entry, [random_line(r, i, entry) for i in range(r.randint(2, 14))])
    lines = policy['definition']['rule']['lines']
    would = {line['id']: set(r.sample('abcdef', r.randint(0, 4))) for line in lines}
    for reached in (None, would):
        whole = pairwise_relations(policy, reached)
        assert R.line_relations(policy, reached) == whole
        asked = {line['id'] for line in lines if r.random() < .5}
        assert R.line_relations(policy, reached, only=asked) == {line: found for line, found in whole.items() if line in asked}


def test_equal_tiers_are_never_paired_for_who_wins(monkeypatch):
    people = [{'conditions': [{'field': 'person_ids', 'values': [L(1000 + n)]}]} for n in range(200)]
    policy = made('duties_per_week', [{'id': L(n), 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}, **({'who': people[n]} if n else {})}
                                      for n in range(200)])
    pairs = []
    sweep = R._cross_tier_pairs
    monkeypatch.setattr(R, '_cross_tier_pairs', lambda *args: pairs.extend(found := list(sweep(*args))) or found)
    assert R.outranking_by_number(policy) == {(0, 'max'): list(range(1, 200))}
    assert len(pairs) == 199  # one broad line against each narrow one, not the 19,900 pairs of the rule


def test_saved_lines_are_found_by_id_once(monkeypatch):
    lines = [{'id': L(n), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}, 'weekdays': [n % 7]} for n in range(50)]
    current = m.Policy(definition={'rule': {'kind': 'catalogue', 'id': 'duties_per_month', 'lines': lines}}, starts_on=date(2026, 1, 1))
    calls = []
    block_calls = []
    monkeypatch.setattr(rule_catalogue, '_by_id', lambda given, by_id=rule_catalogue._by_id: calls.append(1) or by_id(given))
    original_blocks = rule_catalogue.with_blocks
    monkeypatch.setattr(rule_catalogue, 'with_blocks', lambda *args, **kwargs: block_calls.append(1) or original_blocks(*args, **kwargs))
    today = date(2026, 10, 4)
    dated, _ = rule_catalogue._dated_lines(current, 'duties_per_month', {}, deepcopy(lines), 1, today, today)
    assert len(calls) == 1
    assert len(block_calls) == 1
    assert [line.get('starts_on') for line in dated] == [
        rule_catalogue._dated_lines(current, 'duties_per_month', {}, [line], 1, today, today)[0][0].get('starts_on') for line in lines]


def test_date_sweeps_do_not_recheck_proven_overlaps(monkeypatch):
    """The active-window invariants reject disjoint dates before the general overlap helper is reached."""
    calls = []
    monkeypatch.setattr(R, '_meets', lambda *args: calls.append(args) or True)
    spans = [('2026-01-01', '2026-03-01'), ('2026-02-01', '2026-04-01'), ('2026-04-01', '2026-05-01')]
    assert R._pairs([0, 1, 2], spans) == [(0, 1)]
    assert list(R._cross_tier_pairs([0, 1, 2], [1, 2, 2], spans)) == [(0, 1)]

    policy = made('duties_per_week', [
        {'id': L(0), 'numbers': {'max': {'value': 5, 'level': 'mandatory'}},
         'starts_on': '2026-01-01', 'ends_on': '2026-03-01'},
        {'id': L(1), 'who': {'conditions': [{'field': 'person_ids', 'values': [L(1000)]}]},
         'numbers': {'max': {'value': 3, 'level': None}},
         'starts_on': '2026-02-01', 'ends_on': '2026-04-01'},
    ])
    assert R.outranking_by_number(policy) == {(0, 'max'): [1]}
    assert calls == []


@pytest.mark.parametrize('spans', [
    [('2026-03-01', '2026-03-01'), ('2026-02-01', '2026-04-01')],
    [('2026-04-01', '2026-02-01'), ('2026-02-01', '2026-05-01')],
])
def test_empty_or_inverted_spans_are_never_pairs(spans):
    """Policy and block-quota clipping can produce empty or inverted half-open spans."""
    assert not R._meets(spans[0], spans[1])
    assert R._pairs([0, 1], spans) == []
    assert list(R._cross_tier_pairs([0, 1], [1, 2], spans)) == []


def test_inherited_rejects_empty_target_and_sources():
    policy = made('duties_per_week', [
        {'id': L(0), 'numbers': {'max': {'value': 5, 'level': 'mandatory'}},
         'starts_on': '2026-01-01', 'ends_on': '2026-01-01'},
        {'id': L(1), 'who': {'conditions': [{'field': 'person_ids', 'values': [L(1000)]}]},
         'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
         'starts_on': '2026-01-01', 'ends_on': '2026-01-01'},
    ])
    assert R.inherited(policy) == {}


@pytest.mark.parametrize('empty_index', [0, 1])
@pytest.mark.parametrize('empty_dates', [
    ('2026-04-01', '2026-03-01'),
    ('2026-04-01', '2026-04-01'),
])
def test_inherited_rejects_nested_empty_or_inverted_source_and_target(empty_index, empty_dates):
    """An empty span nested in a real span cannot provide or receive an inherited number."""
    broad = {'id': L(0), 'numbers': {'max': {'value': 5, 'level': 'mandatory'}},
             'settings': {'block_quota': {'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}},
             'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}
    narrow = {'id': L(1), 'who': who('person_ids', L(1000)),
              'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
              'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}
    empty = {**(broad if empty_index == 0 else narrow), 'starts_on': empty_dates[0], 'ends_on': empty_dates[1]}
    policy = made('duties_per_week', [empty, narrow] if empty_index == 0 else [broad, empty])
    assert R.inherited(policy) == {}


def _bounded_lines(*, ended=None, block=None):
    broad = {'id': L(0), 'numbers': {'max': {'value': 5, 'level': 'mandatory'}},
             'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}
    narrow = {'id': L(1), 'numbers': {'max': {'value': 3, 'level': 'mandatory'}},
              'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}
    narrow['who'] = who('person_ids', L(1000))
    if ended:
        narrow['ends_on'] = ended
    if block:
        broad['settings'] = {'block_quota': block}
    return broad, narrow


def test_empty_spans_are_rejected_by_all_high_level_rule_readers():
    broad, ended = _bounded_lines(ended='2026-01-01')
    policy = made('duties_per_week', [broad, ended])
    rule = policy['definition']['rule']
    assert R.duplicates(rule) == []
    assert R.outranking_by_number(policy) == {}
    assert R.line_relations(policy) == {}

    first, second = _bounded_lines(ended='2026-01-01')
    equal = made('duties_per_week', [{**first, 'who': who('person_ids', L(1000))},
                                     {**second, 'who': {'conditions': [{'field': 'person_ids', 'values': [L(1000), L(1001)]}]}}])
    assert R.both_apply(equal) == []
    issues = R.attention([equal], {L(0): {L(1000)}, L(1): {L(1000)}}, '2026-01-02')
    assert not any(issue['kind'] in {'both', 'inherits', 'duplicate'} for issue in issues)


@pytest.mark.parametrize('ended', ['2026-03-01', '2026-04-01'])
def test_block_quota_clamped_empty_or_inverted_line_is_not_a_duplicate(ended):
    block = {'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}
    empty = {'id': L(0), 'numbers': {'max': {'value': 5, 'level': 'mandatory'}},
             'settings': {'block_quota': block}, 'starts_on': '2026-04-01', 'ends_on': ended}
    active = {'id': L(1), 'numbers': {'max': {'value': 5, 'level': 'mandatory'}},
              'settings': {'block_quota': block}, 'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}
    assert R.duplicates(made('duties_per_week', [empty, active])['definition']['rule']) == []


def test_block_quota_clamped_empty_span_cannot_inherit_or_contradict():
    broad, narrow = _bounded_lines(block={'starts_on': '2026-04-01', 'ends_on': '2026-03-01'})
    broad['numbers'] = {'max': {'value': 0, 'level': 'mandatory'}}
    narrow['numbers'] = {'min': {'value': 1, 'level': 'mandatory'}}
    policy = made('duties_per_week', [broad, narrow])
    assert R.inherited(policy) == {}
    assert R.contradictions(policy) == []


def test_dated_lines_accepts_an_iterator():
    lines = ({'id': L(n), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}, 'weekdays': [n % 7]}
             for n in range(3))
    dated, ended = rule_catalogue._dated_lines(None, 'duties_per_month', {}, lines, 1, date(2026, 10, 4), date(2026, 10, 4))
    assert len(dated) == 3 and ended == []


# What a read loads ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('path', ['/api/policies/groups', '/api/rules/catalogue/migration', '/api/conditions/catalogue'])
def test_rule_reads_leave_the_rotas_saved_checks_unread(h, path):
    h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')
    client, statements = h.client('coordinator'), []

    def seen(_connection, _cursor, statement, *_args):
        statements.append(statement.lower())
    once_a_minute.listen(h.app.state.engine, seen)
    try:
        assert client.get(path).status_code == 200
    finally:
        once_a_minute.remove(h.app.state.engine, seen)
    assert any('workspaces' in statement for statement in statements)
    assert not any('workspaces.validation' in statement for statement in statements)


def test_impact_of_a_rule_in_force_uses_the_rotas_current_check(h, monkeypatch):
    from apps.api.services import policies
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    with transaction(h.app.state.engine) as db:
        findings = db.get(m.Workspace, draft['id']).validation['findings']
        rule = next(row.id for row in db.query(m.Policy).filter_by(status='active', department_id=h.seed['department_id'])
                    if not any(found.get('rule_id') == row.id for found in findings))
    checks, evaluate = [], policies.evaluate
    monkeypatch.setattr(policies, 'evaluate', lambda *args, **kwargs: checks.append(1) or evaluate(*args, **kwargs))
    assert h.get('approver', f'/api/policies/{rule}/impact') == {'impact': []}
    assert checks == []
    with transaction(h.app.state.engine, write=True) as db:  # a check of other inputs is no proof
        row = db.get(m.Workspace, draft['id'])
        row.validation = {**row.validation, 'fingerprint': 'stale'}
    assert h.get('approver', f'/api/policies/{rule}/impact') == {'impact': []}
    assert checks == [1]


def test_impact_is_worked_out_when_the_check_names_the_rule():
    from apps.api.services.policies import _checked_without
    grouped = {'findings': [{'rule_id': 'a', 'detail': {'derived_findings': [{'rule_id': 'b', 'shift_id': 's', 'person_id': None}]}}]}
    assert _checked_without(grouped, {'c'})
    assert not _checked_without(grouped, {'a'}) and not _checked_without(grouped, {'b'})
    assert not _checked_without(None, {'c'}) and not _checked_without({}, {'c'})


def test_review_compares_twin_lines_of_different_strength_once(h):
    """Two lines of a waiting rule become the same line when a person gets the rank: the approver reads what the rule's
    own check says of the narrower line, which the copy must not change."""
    rank = h.configure('categories', {'name': 'Synthetic new rank', 'starts_on': '2020-01-01'})['record']['id']
    with transaction(h.app.state.engine) as db:
        member = db.scalars(select(m.Membership).where(m.Membership.department_id == h.seed['department_id'])).first()
        person = member.person_id
    day = {'max_duties': {'window': 'day'}}
    lines = [{'id': U('everyone'), 'numbers': {'max': {'value': 1, 'level': 'low'}}, 'settings': day},
             {'id': U('advice'), 'who': who('category_ids', rank), 'numbers': {'max': {'value': 3, 'level': 'low'}}, 'settings': day},
             {'id': U('must'), 'who': who('category_ids', rank), 'numbers': {'max': {'value': 2, 'level': 'mandatory'}}},
             {'id': U('own'), 'who': who('person_ids', person), 'numbers': {'max': {'value': 4, 'level': 'mandatory'}}, 'settings': day}]
    policy = h.command('coordinator', 'rule.propose', {'catalogue_id': 'workload_limit', 'catalogue_version': 2,
                                                       'reason': 'Synthetic reason for the review', 'lines': lines})['record']
    with transaction(h.app.state.engine) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == person)):
            row.category_id = rank
    found = h.client('approver').get(f"/api/policies/{policy['id']}/review").json()['relations']
    own = found[U('own')]
    assert (own['reason'], own['both_apply'], own['effective_numbers']) == ('strength_differs', True, {'max': 1})
    assert not {U('advice'), U('must')} & found.keys()  # that they are the same line is said instead

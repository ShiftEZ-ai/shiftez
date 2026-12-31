"""Conflicting lines end to end (docs/design/rule-catalogue.md §1, §5): what the check says about duplicates, overlaps
and warnings, that rule.propose refuses duplicate lines but accepts ordered overrides without acknowledgement,
that approvers see the same on the waiting version, and that the validator and the scheduler apply the
line the check says wins."""
import copy
import re
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import cp_sat
from packages.domain.validation import evaluate
from tests.test_rule_catalogue_in_force import add_policy


def line(**fields):
    return {'id': str(uuid.uuid4()), **fields}


def person(*people):
    return {'conditions': [{'field': 'person_ids', 'values': list(people)}]}


def rank(category):
    return {'conditions': [{'field': 'category_ids', 'values': [category]}]}


def most(n):
    return {'max': {'value': n}}


def check(h, catalogue_id, lines, role='coordinator'):
    response = h.client(role).post(f'/api/rules/catalogue/{catalogue_id}/check', json={'lines': lines})
    assert response.status_code == 200, response.text
    return response.json()


def propose(h, catalogue_id, lines, status=200, revision=None, acknowledged=(), policy_id=None):
    return h.command('coordinator', 'rule.propose', {'catalogue_id': catalogue_id, 'expected_policy_id': policy_id, 'expected_revision': revision, 'lines': lines,
                                                    'acknowledged_overlaps': list(acknowledged), 'reason': 'Conflict check'}, status=status)


def approve(h, record):
    return h.command('approver', 'policy.activate', {'reason': 'Independent review'}, record['id'], record['revision'])['record']


def tag_people(h, name, people):
    """A department tag labelling these people, as the people form saves it; its id."""
    for pid in people:
        p = next(x for x in h.get('admin', '/api/catalogues')['people'] if x['id'] == pid)
        h.configure('people', {k: p[k] for k in ('display_name', 'active', 'title', 'short_code', 'colour')} | {'tags': [name]}, p['id'], p['revision'])
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(m.Tag.id).where(m.Tag.name == name))


def lines_for(h, case):
    """A case's lines on the demo department: people a, b, c, all of the demo rank; a tag naming a."""
    a, b, c = h.seed['people']
    category, clinic = h.seed['category'], {'conditions': [{'field': 'service_ids', 'values': [h.seed['services'][0]]}]}
    tag = tag_people(h, 'exceptional_trainee', [a]) if 'tag' in case else None
    return {
        'identical': ('duties_per_week', [line(numbers=most(5)), line(numbers=most(4))]),
        'other days': ('duties_per_week', [line(numbers=most(5), weekdays=[0, 1]), line(numbers=most(4), weekdays=[2, 3])]),
        'other hours': ('duties_per_week', [line(numbers=most(5), start_time='08:00', end_time='12:00'), line(numbers=most(4))]),
        'other dates': ('duties_per_week', [line(numbers=most(5), ends_on='2026-11-01'), line(numbers=most(4), starts_on='2026-11-02')]),
        'dates partly overlapping': ('duties_per_week', [line(numbers=most(5), ends_on='2026-11-02'), line(numbers=most(4), starts_on='2026-11-01')]),
        'other measure': ('duties_per_period', [line(numbers=most(5), settings={'max_duties': {}}),
                                                line(who=person(a), numbers=most(1), settings={'max_duties': {'window': 'day'}})]),
        'person over everyone': ('duties_per_week', [line(numbers=most(5)), line(who=person(a), numbers=most(3))]),
        'person over rank over everyone': ('duties_per_week', [line(numbers=most(5)), line(who=rank(category), numbers=most(4)),
                                                               line(who=person(a), numbers=most(3))]),
        'other where': ('duties_per_week', [line(numbers=most(5)), line(who=person(a), where=clinic, numbers=most(2))]),
        'tag and rank': ('duties_per_week', [line(who=rank(category), numbers=most(4)), line(who=person(tag), numbers=most(6))]),
        'person over tag': ('duties_per_week', [line(who=person(tag), numbers=most(4)), line(who=person(a), numbers=most(2))]),
        'migrated settings and a new line': ('duties_per_week', [
            line(numbers=most(5), settings={'max_duties': {'window': 'week', 'window_days': 7, 'include_overtime': True, 'group_by': 'all'}}),
            line(who=person(b), numbers=most(3))]),
        # Blank inherits, read on effective numbers: a "max 0" line takes everyone's min 2 (min above max) unless None.
        'inherits a conflict': ('duties_per_month', [line(numbers={'min': {'value': 2}, 'max': {'value': 5}}), line(who=person(a), numbers=most(0))]),
        'None removes the conflict': ('duties_per_month', [line(numbers={'min': {'value': 2}, 'max': {'value': 5}}),
                                                           line(who=person(a), numbers={'min': {'value': None}, 'max': {'value': 0}})]),
        'safety weaker': ('rest_between_duties', [line(numbers={'min': {'value': 11}}), line(who=rank(category), numbers={'min': {'value': 8}})]),
        'safety stricter': ('rest_between_duties', [line(numbers={'min': {'value': 11}}), line(who=person(a), numbers={'min': {'value': 12}})]),
        'safety cap weaker': ('people_per_session', [line(numbers=most(2)), line(who=rank(category), numbers=most(3))]),
        'safety minimum of a kind': ('people_per_session', [line(numbers={'min': {'value': 2}}), line(who=rank(category), numbers={'min': {'value': 1}})]),
    }[case]


# case: (duplicates, [(loser, [winners], people)], warnings by kind, line_overlaps {line: [(other, winner or None)]}, propose status)
CASES = {
    'identical': ([[0, 1]], [], [], {}, 422),
    'other days': ([], [], [], {}, 200),
    'other hours': ([], [], ['no_effect'], {}, 200),  # at most 5 in the morning beside at most 4 all day
    'other dates': ([], [], [], {}, 200),
    'dates partly overlapping': ([[0, 1]], [], [], {}, 422),
    'other measure': ([], [], [], {}, 200),
    'person over everyone': ([], [(0, [1], 1)], [], {0: [(1, 1)], 1: [(0, 1)]}, 200),
    'person over rank over everyone': ([], [(0, [1, 2], 3), (1, [2], 1)], [],
                                       {0: [(1, 1), (2, 2)], 1: [(0, 1), (2, 2)], 2: [(0, 2), (1, 2)]}, 200),
    'other where': ([], [], [], {}, 200),
    'tag and rank': ([], [], ['both'], {0: [(1, None)], 1: [(0, None)]}, 200),
    'person over tag': ([], [(0, [1], 1)], [], {0: [(1, 1)], 1: [(0, 1)]}, 200),
    'migrated settings and a new line': ([], [(0, [1], 1)], [], {0: [(1, 1)], 1: [(0, 1)]}, 200),
    'inherits a conflict': ([], [(0, [1], 1)], ['inherits'], {0: [(1, 1)], 1: [(0, 1)]}, 200),
    'None removes the conflict': ([], [(0, [1], 1)], [], {0: [(1, 1)], 1: [(0, 1)]}, 200),
    'safety weaker': ([], [], ['weaker'], {}, 200),
    'safety stricter': ([], [], [], {}, 200),
    'safety cap weaker': ([], [], ['weaker'], {}, 200),
    'safety minimum of a kind': ([], [], [], {}, 200),
}


@pytest.mark.parametrize('legacy_op,typed_op', [('any', 'is'), ('none', 'is_not'), ('any', 'any')])
@pytest.mark.parametrize('wrapped', [False, True])
def test_check_and_propose_refuse_mixed_format_duplicate_lines(h, legacy_op, typed_op, wrapped):
    person_id = h.seed['people'][0]
    operand = {'kind': 'absolute', 'value': person_id} if wrapped else person_id
    lines = [line(who={'conditions': [{'field': 'person_ids', 'op': legacy_op, 'values': [person_id]}]}, numbers=most(5)),
             line(who={'conditions': [{'field': 'person_ids', 'op': typed_op, 'value': operand}]}, numbers=most(4))]
    found = check(h, 'duties_per_week', lines)
    assert found['issues'] == []
    assert [duplicate['lines'] for duplicate in found['duplicates']] == [[0, 1]]
    refused = propose(h, 'duties_per_week', lines, status=422)
    assert refused['error']['code'] == 'DUPLICATE_LINES'


@pytest.mark.parametrize('case', list(CASES))
def test_the_check_and_propose_agree_case_by_case(h, case):
    entry, lines = lines_for(h, case)
    same, overlaps, warnings, line_overlaps, status = CASES[case]
    found = check(h, entry, lines)
    ids = [x['id'] for x in lines]
    assert found['issues'] == []
    assert [d['lines'] for d in found['duplicates']] == same
    assert [(o['line'], o['winners'], o['people']) for o in found['overlaps']] == overlaps
    assert [o['winner_ids'] for o in found['overlaps']] == [[ids[w] for w in o[1]] for o in overlaps]
    assert sorted(w['kind'] for w in found['warnings']) == warnings
    assert {ids.index(k): [(ids.index(o['line_id']), o['winner'] and ids.index(o['winner'])) for o in v] for k, v in found['line_overlaps'].items()} == {
        k: [(o, w) for o, w in v] for k, v in line_overlaps.items()}
    # Ordered overrides are quiet relations; duplicate lines still refuse the proposal.
    response = propose(h, entry, lines, status=status)
    if status == 422:
        assert response['error']['code'] == 'DUPLICATE_LINES'
    else:
        assert response['record']['status'] == 'proposed'
        assert response['check']['line_replaces'] == found['line_replaces']
        expected = {}
        for loser, winners, _ in overlaps:
            for winner in winners:
                expected.setdefault(ids[winner], []).append({'replaced_line_id': ids[loser],
                    'numbers': sorted(set(lines[loser]['numbers']) & set(lines[winner]['numbers']))})
        assert found['line_replaces'] == expected


def test_people_session_advisory_targets_have_no_pairwise_both_warnings(h):
    person_id = h.seed['people'][0]
    person = next(
        p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == person_id)
    tags = [f'additive_trait_{n}' for n in range(5)]
    fields = {k: person[k] for k in
              ('display_name', 'active', 'title', 'short_code', 'colour')}
    h.configure('people', fields | {'tags': tags}, person_id, person['revision'])
    lines = [line(who={'conditions': [{'field': 'tags', 'values': [tag]}]},
                  numbers={'target': {'value': 1, 'level': 'medium'}}) for tag in tags]

    found = check(h, 'people_per_session', lines)

    assert not [warning for warning in found['warnings'] if warning['kind'] == 'both']
    assert not [overlap for overlap in found['overlaps'] if overlap['line'] in range(5)]


def test_people_session_mandatory_bounds_still_emit_both_warnings(h):
    person_id = h.seed['people'][0]
    person = next(
        p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == person_id)
    tags = [f'conflict_trait_{n}' for n in range(2)]
    fields = {k: person[k] for k in
              ('display_name', 'active', 'title', 'short_code', 'colour')}
    h.configure('people', fields | {'tags': tags}, person_id, person['revision'])
    who = lambda tag: {'conditions': [{'field': 'tags', 'values': [tag]}]}  # noqa: E731
    minimums = [line(who=who(tag), numbers={'min': {'value': n, 'level': 'mandatory'}})
                for tag, n in zip(tags, (1, 2), strict=True)]
    caps = [line(who=who(tag), numbers={'max': {'value': n, 'level': 'mandatory'}})
            for tag, n in zip(tags, (3, 4), strict=True)]

    minimum_result = check(h, 'people_per_session', minimums)
    cap_result = check(h, 'people_per_session', caps)

    minimum_both = [w['kind'] for w in minimum_result['warnings']].count('both')
    cap_both = [w['kind'] for w in cap_result['warnings']].count('both')
    assert minimum_both == cap_both == 1


def relations_in(alone, sent, original):
    """The relations said without a copy, each with the number its line has among all that were sent, copies included."""
    place = {row['id']: n for n, row in enumerate(sent, 1)}
    return {ident: {**said, 'line_no': place[said['line_id']]} for ident, said in alone['relations'].items() if ident != original['id']}


def numbers_name_the_lines(found, sent):
    """Every line number in the answer, in a field or in the words, is the place of the line it names among all that were sent."""
    for row in [*found['overlaps'], *found['warnings']]:
        named = [(row[at], row[ident]) for at, ident in (('line', 'line_id'), ('other', 'other_id')) if ident in row]
        named += list(zip(row.get('winners', []), row.get('winner_ids', []), strict=True))
        assert [sent[n]['id'] for n, _ in named] == [ident for _, ident in named], row
        said = {int(n) for part in re.findall(r'[Ll]ines? \d+(?: and \d+)?', row['message']) for n in re.findall(r'\d+', part)}
        assert said <= {n + 1 for n, _ in named}, row


@pytest.mark.parametrize('case', [case for case, row in CASES.items() if not row[0]])
def test_a_line_that_is_there_twice_silences_no_other_line(h, case):
    """The second copy, with another number, is refused as a copy; everything said of the others stays word for word."""
    entry, lines = lines_for(h, case)
    alone = check(h, entry, lines)
    for n, original in enumerate(lines):
        copy_of = {**copy.deepcopy(original), 'id': str(uuid.uuid4())}
        found = check(h, entry, [*lines, copy_of])
        assert [d['lines'] for d in found['duplicates']] == [[n, len(lines)]] and found['issues'] == []
        for part in ('overlaps', 'line_overlaps', 'line_replaces', 'warnings'):
            assert found[part] == alone[part], (n, part)
        assert found['relations'] == relations_in(alone, [*lines, copy_of], original)
        numbers_name_the_lines(found, [*lines, copy_of])
        assert {ident: found['inherited'].get(ident) for ident in alone['inherited']} == alone['inherited']
    assert any(alone[part] for part in ('overlaps', 'warnings', 'relations')) or case.startswith('other') or case == 'safety minimum of a kind'
    refused = propose(h, entry, [*lines, copy_of], status=422)
    assert refused['error']['code'] == 'DUPLICATE_LINES'


def by_id(found):
    """What the check says of the lines, by their ids: a copy in front moves every number in the words, and says nothing new."""
    named = ('line_id', 'other_id', 'kind', 'people', 'numbers', 'winner_ids')
    rows = lambda part: sorted((sorted((key, row[key]) for key in named if key in row) for row in found[part]), key=str)  # noqa: E731
    ordered = lambda part: {ident: sorted(xs, key=str) for ident, xs in found[part].items()}  # noqa: E731
    return {'overlaps': rows('overlaps'), 'warnings': rows('warnings'), 'line_overlaps': ordered('line_overlaps'), 'line_replaces': ordered('line_replaces')}


@pytest.mark.parametrize('case', [case for case, row in CASES.items() if not row[0]])
def test_the_line_in_force_keeps_its_hints_wherever_a_copy_stands(h, case):
    """The hints stay with the line that is stored, by its id: a copy in front, between, at the end or on both sides, and one
    that differs only in its note or the order of its conditions, carries none and takes none away. The copy is refused and stores nothing."""
    entry, lines = lines_for(h, case)
    record = approve(h, propose(h, entry, lines)['record'])

    def in_force():
        with transaction(h.app.state.engine) as db:
            return [(p.id, p.status, p.revision, copy.deepcopy(p.definition)) for p in db.scalars(select(m.Policy).order_by(m.Policy.id))]
    before = in_force()
    [policy] = [definition['rule'] for _, status, _, definition in before if status == 'active' and definition['rule'].get('id') == entry]
    lines = policy['lines']
    alone, asked = check(h, entry, lines), 0
    for n, original in enumerate(lines):
        def copy_of(**more):
            return {**copy.deepcopy(original), 'id': str(uuid.uuid4()), **more}
        turned = {side: {**tree, 'conditions': [{**c, 'values': c['values'][::-1]} if 'values' in c else c for c in tree['conditions'][::-1]]}
                  for side in ('who', 'where') if (tree := original.get(side)) and tree.get('conditions')}
        for at, extra in ((0, [copy_of()]), (1, [copy_of()]), (len(lines), [copy_of()]), (0, [copy_of(), copy_of(note='Written again')]), (0, [copy_of(**turned)])):
            sent = [*lines[:at], *extra, *lines[at:]]
            found = check(h, entry, sent)
            assert found['duplicates'] and found['issues'] == [], (n, at)
            assert by_id(found) == by_id(alone), (n, at)
            assert found['relations'] == relations_in(alone, sent, original), (n, at)
            numbers_name_the_lines(found, sent)
            assert {ident: found['inherited'].get(ident) for ident in alone['inherited']} == alone['inherited'], (n, at)
            asked += 1
        sent = [copy_of(), *lines, copy_of()]
        both_sides = check(h, entry, sent)
        assert by_id(both_sides) == by_id(alone)
        assert both_sides['relations'] == relations_in(alone, sent, original)
        numbers_name_the_lines(both_sides, sent)
        refused = h.command('coordinator', 'rule.propose', {'catalogue_id': entry, 'expected_policy_id': record['id'], 'expected_revision': record['revision'],
                                                            'lines': [copy_of(), *lines], 'acknowledged_overlaps': [], 'reason': 'A copy in front'}, status=422)
        assert refused['error']['code'] == 'DUPLICATE_LINES'
    assert in_force() == before  # nothing the rota check or the auto-schedule reads has moved
    assert asked == 5 * len(lines)


def test_a_copy_of_another_strength_lends_it_to_no_other_line(h):
    """A strength an older rule left blank is a broader line's: here advice, as of the rank. A copy of the rank's line that is a
    must makes it none: this person's number would seem to replace the must of everyone."""
    a, week = h.seed['people'][0], {'max_duties': {'window': 'week'}}

    def limit(value, level, who=None):
        return line(numbers={'max': {'value': value, 'level': level}}, settings=week, **({'who': who} if who else {}))

    def checked(lines):
        response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines})
        assert response.status_code == 200, response.text
        return response.json()
    lines = [limit(6, 'mandatory'), limit(4, 'medium', rank(h.seed['category'])), limit(5, None, person(a))]
    add_policy(h, {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': lines}, approved_by=h.seed['identities']['approver'])
    alone = checked(lines)
    assert [(row['line_id'], row['winner_ids']) for row in alone['overlaps']] == [(lines[1]['id'], [lines[2]['id']])]
    for at in range(4):
        found = checked([*lines[:at], limit(4, 'mandatory', rank(h.seed['category'])), *lines[at:]])
        assert len(found['duplicates']) == 1 and found['issues'] == []
        assert by_id(found) == by_id(alone), at


def test_a_larger_weekly_maximum_wins_in_a_mixed_safety_rule(h):
    p = h.seed['people'][0]
    anchor = line(numbers=most(5), settings={'max_duties': {'window': 'week'}})
    personal = line(who=person(p), numbers=most(6), settings=anchor['settings'])
    restriction = line(numbers={'apply': {}}, weekdays=[0], settings={'restriction': {}})
    response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check',
        json={'catalogue_version': 2, 'lines': [anchor, personal, restriction]})
    assert response.status_code == 200, response.text
    found = response.json()
    assert found['issues'] == []
    assert found['line_replaces'] == {
        personal['id']: [{'replaced_line_id': anchor['id'], 'numbers': ['max']}]}
    assert found['warnings'] == []


def test_safety_weaker_warning_requires_shared_people(h):
    a, b, _ = h.seed['people']
    group = tag_people(h, 'Synthetic disjoint group', [b])
    everyone = line(numbers={'min': {'value': 11}})
    tagged = line(who=person(group), numbers={'min': {'value': 10}})
    own = line(who=person(a), numbers={'min': {'value': 8}})

    found = check(h, 'rest_between_duties', [everyone, tagged, own])
    assert found['issues'] == []
    assert found['line_replaces'] == {} and found['overlaps'] == []
    assert [(w['kind'], w['line_id'], w['other_id']) for w in found['warnings']] == [
        ('weaker', tagged['id'], everyone['id']), ('weaker', own['id'], everyone['id'])]


def test_approvers_see_the_check_of_the_waiting_version_and_the_page_reads_what_the_check_said(h):
    a, b, _ = h.seed['people']
    everyone, mine = line(numbers=most(5)), line(who=person(a), numbers=most(3))
    found = check(h, 'duties_per_week', [everyone, mine])
    first = propose(h, 'duties_per_week', [everyone, mine], acknowledged=[everyone['id']])['record']
    waiting = next(e for e in h.get('approver', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_week')['proposed']
    assert waiting['check'] == {k: found[k] for k in (
        'duplicates', 'overlaps', 'warnings', 'issues', 'counting_attention', 'block_years', 'applied_strengths')}
    live = approve(h, first)
    shown = next(e for e in h.get('auditor', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_week')
    assert shown['line_overlaps'] == found['line_overlaps'] and shown['overlaps'] == 1
    # Removing or adding ordered exceptions needs no acknowledgement; the active version stays unchanged.
    removed = propose(h, 'duties_per_week', [everyone], policy_id=live['id'], revision=live['revision'])['record']
    assert [x['id'] for x in removed['definition']['rule']['lines']] == [everyone['id']]
    h.command('coordinator', 'policy.decline', {'reason': 'Withdrawn with Undo by the person who proposed it'}, removed['id'], removed['revision'])
    ranked = line(who=rank(h.seed['category']), numbers=most(4))
    added = propose(h, 'duties_per_week', [everyone, mine, ranked], policy_id=live['id'], revision=live['revision'])
    assert added['record']['status'] == 'proposed'
    assert added['check']['line_replaces'][mine['id']] == [
        {'replaced_line_id': everyone['id'], 'numbers': ['max']}, {'replaced_line_id': ranked['id'], 'numbers': ['max']}]
    shown = next(e for e in h.get('coordinator', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_week')
    assert shown['line_overlaps'] == found['line_overlaps']  # the rule in force is unchanged


def test_the_validator_and_the_scheduler_apply_the_line_the_check_says_wins(h):
    a, b, c = h.seed['people']
    everyone, mine = line(numbers=most(1)), line(who=person(a), numbers=most(3))
    [overlap] = check(h, 'duties_per_week', [everyone, mine])['overlaps']
    assert overlap['line_id'] == everyone['id'] and overlap['winner_ids'] == [mine['id']]
    live = approve(h, propose(h, 'duties_per_week', [everyone, mine], acknowledged=[everyone['id']])['record'])
    w = h.workspace(start='2026-10-04', end='2026-10-11')
    days = ('05', '06', '07', '08', '09')
    for day, people in zip(days, ([a], [a], [a], [b], [b])):
        w = h.shift(w, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=people)['workspace']
    data = h.snapshot(w)
    flagged = {f.get('person_id') for f in evaluate(data)['findings'] if f.get('rule_id') == live['id']}
    assert flagged == {b}  # a's own line (3) holds for a; b works 2 against the line for everyone (1)
    # Five sessions, one person each: a may take 3 and everyone else 1, so a schedule exists only with a's own line.
    for s in data['shifts']:
        s['participants'] = []
    run = cp_sat.generate(copy.deepcopy(data), 10, 1, deterministic=True)
    added = [(x.get('participant') or x)['person_id'] for x in run['additions']]
    assert run['status'] == 'candidate_feasible' and len(added) == 5
    assert added.count(a) == 3 and added.count(b) == 1 and added.count(c) == 1


def test_needs_attention_reads_the_rules_in_force_and_the_drafts_they_block(h):
    a, b, c = h.seed['people']
    everyone, mine = line(numbers=most(1)), line(who=person(a), numbers=most(3))
    ending = line(where={'conditions': [{'field': 'service_ids', 'values': [h.seed['services'][0]]}]}, numbers=most(4), ends_on='2026-10-20')
    assert h.get('auditor', '/api/rules/catalogue')['attention'] == []
    live = approve(h, propose(h, 'duties_per_week', [everyone, mine, ending], acknowledged=[everyone['id']])['record'])
    found = h.get('auditor', '/api/rules/catalogue')['attention']
    assert [(x['kind'], x['line_ids'], x['fixes'][0]['kind']) for x in found] == [
        ('ending', [ending['id']], 'acknowledge')]
    assert all(x['rule_id'] == live['id'] for x in found)
    # b works twice in a week against the line for everyone (1): the draft is blocked by that mandatory line.
    w = h.workspace(start='2026-10-04', end='2026-10-11')
    for day in ('05', '06'):
        w = h.shift(w, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=[b])['workspace']
    blocks = [x for x in h.get('coordinator', '/api/rules/catalogue')['attention'] if x['kind'] == 'blocks']
    assert [(x['facts']['workspace_ids'], x['fixes'][0]) for x in blocks] == [
        ([w['id']], {'kind': 'resolve', 'recommended': True, 'ops': [], 'workspace_id': w['id'], 'workspace': w['name']})]
    assert blocks[0]['facts']['count'] >= 1 and everyone['id'] in blocks[0]['line_ids'] and mine['id'] not in blocks[0]['line_ids']
    assert [f['kind'] for f in blocks[0]['fixes']] == ['resolve', 'advisory']
    # Only rotas being planned count: one already over (2026-09) and a discarded one do not. A second draft blocked
    # by the same line joins the same issue.
    def blocked(start, end, days):
        other = h.workspace(name=f'Rota from {start}', start=start, end=end)
        for day in days:
            other = h.shift(other, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[b])['workspace']
        return other
    blocked('2026-09-20', '2026-09-27', ('2026-09-21', '2026-09-22'))
    second = blocked('2026-10-11', '2026-10-18', ('2026-10-12', '2026-10-13'))
    discarded = blocked('2026-10-18', '2026-10-25', ('2026-10-19', '2026-10-20'))
    h.command('coordinator', 'workspace.archive', {'reason': 'Not needed'}, discarded['id'], discarded['revision'])
    [blocks] = [x for x in h.get('coordinator', '/api/rules/catalogue')['attention'] if x['kind'] == 'blocks']
    assert sorted(blocks['facts']['workspace_ids']) == sorted([w['id'], second['id']])
    assert [f['workspace_id'] for f in blocks['fixes'] if f['kind'] == 'resolve'] == [d['workspace_id'] for d in blocks['facts']['drafts']]


def test_reach_counts_people_by_the_clinics_they_can_work_at_and_an_empty_group_is_kept(h):
    """A who of "can work at" clinics (as Fair share lines migrated) reaches the people allowed there today, never 0;
    a rotation nobody is on today reaches nobody but holds again when someone rotates in: keep it, not remove it."""
    clinic = h.seed['services'][0]
    allowed = {e['person_id'] for e in h.get('admin', '/api/catalogues')['eligibilities'] if e['service_id'] == clinic}
    visiting = h.configure('rotation_types', {'name': 'Visiting rotation', 'starts_on': '2026-01-01'})['record']
    works_there = line(who={'conditions': [{'field': 'eligible_service_ids', 'values': [clinic]}]}, numbers=most(4))
    approve(h, propose(h, 'duties_per_week', [works_there])['record'])
    off = line(who={'conditions': [{'field': 'rotation_type_ids', 'values': [visiting['id']]}]}, numbers={'apply': {}})
    approve(h, propose(h, 'keep_off', [off])['record'])
    page = h.get('auditor', '/api/rules/catalogue')
    week = next(e for e in page['entries'] if e['id'] == 'duties_per_week')
    assert allowed and week['reach'] == {works_there['id']: len(allowed)} and week['people'] == len(allowed)
    [nobody] = [x for x in page['attention'] if x['kind'] == 'nobody']
    assert nobody['line_ids'] == [off['id']] and nobody['facts'] == {'group': True}
    assert [(f['kind'], f['recommended']) for f in nobody['fixes']] == [('acknowledge', True), ('remove', False)]


def test_acknowledgements_are_shared_audited_undone_and_expire_when_the_issue_changes(h):
    """rule.acknowledge / rule.unacknowledge: coordinators and admins acknowledge Needs attention issues for everyone
    (who, when, note); ordered winners stay quiet, while a changed issue expires its acknowledgement."""
    _, groups = lines_for(h, 'tag and rank')
    ending = line(where={'conditions': [{'field': 'service_ids', 'values': [h.seed['services'][0]]}]}, numbers=most(4), ends_on='2026-10-20')
    live = approve(h, propose(h, 'duties_per_week', [*groups, ending])['record'])
    attention = {item['kind']: item for item in h.get('auditor', '/api/rules/catalogue')['attention']}
    both, soon = attention['both'], attention['ending']
    assert 'overlap' not in attention and both['acknowledged'] is None
    assert h.command('coordinator', 'rule.acknowledge', {'fingerprints': [both['fingerprint']], 'note': 'Both groups reviewed'})['acknowledged'] == 1
    both = next(x for x in h.get('auditor', '/api/rules/catalogue')['attention'] if x['kind'] == 'both')
    assert both['acknowledged']['note'] == 'Both groups reviewed' and both['acknowledged']['by']
    assert soon['kind'] == 'ending' and soon['acknowledged'] is None
    for role in ('auditor', 'approver', 'staff'):
        h.command(role, 'rule.acknowledge', {'fingerprints': [soon['fingerprint']]}, status=403)
    assert h.command('admin', 'rule.acknowledge', {'fingerprints': [soon['fingerprint']], 'note': 'Winter only, ends as planned'})['acknowledged'] == 1
    seen = {x['kind']: x for x in h.get('coordinator', '/api/rules/catalogue')['attention']}
    assert seen['ending']['acknowledged']['note'] == 'Winter only, ends as planned' and seen['ending']['acknowledged']['at']
    assert h.command('coordinator', 'rule.acknowledge', {'fingerprints': [soon['fingerprint']]})['acknowledged'] == 0  # who and when stay
    stale = h.command('coordinator', 'rule.acknowledge', {'fingerprints': ['0' * 64]}, status=409)
    assert stale['error']['code'] == 'ISSUE_CHANGED'
    with transaction(h.app.state.engine) as db:
        assert [e.action for e in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.like('rule.%acknowledge')))] == ['rule.acknowledge'] * 3
    # Undo takes it back for everyone; acknowledging again restores it.
    assert h.command('coordinator', 'rule.unacknowledge', {'fingerprints': [soon['fingerprint']]})['unacknowledged'] == 1
    assert next(x for x in h.get('auditor', '/api/rules/catalogue')['attention'] if x['kind'] == 'ending')['acknowledged'] is None
    with transaction(h.app.state.engine) as db:  # who acknowledged it, and when, stay in the history
        kept = [(x.reason, x.snapshot['note']) for x in db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == 'rule_acknowledgement', m.DefinitionHistory.object_id.in_(
                select(m.DefinitionHistory.object_id).where(m.DefinitionHistory.reason == 'Taken back'))).order_by(m.DefinitionHistory.object_revision))]
        assert kept == [('Winter only, ends as planned', 'Winter only, ends as planned'), ('Taken back', 'Winter only, ends as planned')]
    h.command('coordinator', 'rule.acknowledge', {'fingerprints': [soon['fingerprint']], 'note': 'Ends as planned'})
    # A new version changing only the ending line: its acknowledgement expires; the equal-tier conflict's holds.
    approve(h, propose(h, 'duties_per_week', [*groups, {**ending, 'ends_on': '2026-10-25'}], policy_id=live['id'], revision=live['revision'])['record'])
    after = {x['kind']: x for x in h.get('auditor', '/api/rules/catalogue')['attention']}
    assert after['ending']['acknowledged'] is None and after['ending']['fingerprint'] != soon['fingerprint']
    assert after['both']['fingerprint'] == both['fingerprint'] and after['both']['acknowledged'] == both['acknowledged']


def test_a_blank_number_is_inherited_and_shown_and_none_removes_it(h):
    """Blank inherits (docs/design/rule-catalogue.md §2): the check and the page name each blank number's value and the
    line it comes from; the overlap names only the numbers replaced; an explicit None is proposed and removes it."""
    a = h.seed['people'][0]
    everyone = line(numbers={'min': {'value': 1}, 'max': {'value': 20}})
    alex = line(who=person(a), numbers={'max': {'value': 10}})
    found = check(h, 'duties_per_month', [everyone, alex])
    assert found['inherited'] == {alex['id']: {'min': {'value': 1.0, 'level': 'mandatory', 'from': everyone['id']}}}
    [overlap] = found['overlaps']
    assert overlap['numbers'] == ['max'] and overlap['people'] == 1 and 'on its max' in overlap['message']
    assert found['line_replaces'] == {alex['id']: [{'replaced_line_id': everyone['id'], 'numbers': ['max']}]}
    live = approve(h, propose(h, 'duties_per_month', [everyone, alex], acknowledged=[everyone['id']])['record'])
    shown = next(e for e in h.get('auditor', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_month')
    assert shown['inherited'] == {alex['id']: {'min': {'value': 1.0, 'level': 'mandatory', 'from': everyone['id']}}}
    none = {**alex, 'numbers': {'min': {'value': None}, 'max': {'value': 10}}}
    found = check(h, 'duties_per_month', [everyone, none])
    assert found['inherited'] == {} and found['overlaps'][0]['numbers'] == ['max', 'min']
    assert found['line_replaces'] == {alex['id']: [{'replaced_line_id': everyone['id'], 'numbers': ['max', 'min']}]}
    record = propose(h, 'duties_per_month', [everyone, none], policy_id=live['id'], revision=live['revision'], acknowledged=[everyone['id']])['record']
    assert record['definition']['rule']['lines'][1]['numbers']['min']['value'] is None

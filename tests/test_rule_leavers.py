"""Who leaves, or joins, a mandatory line when a proposed version takes the place of the rule in force."""
import copy
from datetime import date

import pytest

from apps.api.services.rule_leavers import leavers
from packages.domain.rule_lines import _entry, unlimited_copies  # noqa: F401 - the catalogue is loaded with it
from packages.domain.time import local_midnight

DEPARTMENT, ZONE = 'dept', 'Asia/Dubai'
SENIOR, JUNIOR = 'senior', 'junior'
PEOPLE = {'ana': SENIOR, 'ben': SENIOR, 'cem': JUNIOR}
TODAY, LATER = '2026-12-25', '2027-12-26'
# The cases name people, ranks, clinics and lines in words; the rule is read with real ids, in the same order.
NAMES = sorted(['a', 'all', 'ana', 'b', 'ben', 'both', 'cem', DEPARTMENT, 'ended', 'free', JUNIOR, 'juniors', 'other', 'rest', 'rule-1', SENIOR, 'seniors', 'tag',
                'weekend', 'wish'])
IDS = {name: f'{n:08x}-0000-4000-8000-000000000000' for n, name in enumerate(NAMES, 1)}
WORDS = {'match', 'op', 'level', 'name', 'after'}


def named(value, ids, key=None):
    if isinstance(value, dict):
        return {ids.get(k, k): named(v, ids, k) for k, v in value.items()}
    if isinstance(value, list):
        return [named(v, ids, key) for v in value]
    return ids.get(value, value) if isinstance(value, str) and key not in WORDS else value


def data(**more):
    return {'organisation': {'timezone': ZONE, 'week_start': 0},
            'people': {p: {'id': p, 'active': True} for p in PEOPLE},
            'categories': {c: {'id': c} for c in (SENIOR, JUNIOR)}, 'tags': {}, 'services': {}, 'locations': {}, 'types': {}, 'capabilities': {},
            'programmes': {}, 'rotation_types': {}, 'cohorts': {}, 'date_sets': [], 'grants': [], 'programme_memberships': [], 'rotations': [],
            'eligibilities': [], 'memberships': [{'person_id': p, 'department_id': DEPARTMENT, 'category_id': c, 'starts_on': '2026-01-01', 'ends_on': None,
                                                 'active': True} for p, c in PEOPLE.items()], **more}


def people(*names):
    return {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': list(names)}]}


def rank(category):
    return {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [category]}]}


def clinics(*names):
    return {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': list(names)}]}


def most(value, level='mandatory'):
    return {'max': {'value': value, 'level': level}}


def minimum(value, level='mandatory'):
    return {'min': {'value': value, 'level': level}}


def line(ident, numbers, **fields):
    return {'id': ident, 'numbers': numbers, **fields}


def rule(*lines, entry='workload_limit', on=True, **settings):
    week = {'max_duties': {'window': 'week'}} if entry == 'workload_limit' else {}
    return {'id': 'rule-1', 'name': 'Rule', 'kind': 'catalogue', 'status': 'active', 'active': True, 'revision': 1, 'department_id': DEPARTMENT,
            'starts_on': '2026-01-01', 'ends_on': None,
            'definition': {'rule': {'kind': 'catalogue', 'id': entry, 'catalogue_version': 2, 'on': on, 'settings': {**week, **settings},
                                    'lines': copy.deepcopy(list(lines))}}}


def compare(before, after, facts=None):
    found = leavers(named(facts or data(), IDS), [named(before, IDS)], named(after, IDS), local_midnight(date.fromisoformat(TODAY), ZONE), local_midnight(date.fromisoformat(LATER), ZONE))
    return named(found, {ident: name for name, ident in IDS.items()})


def said(rows):
    return [(row['line_id'], row['after'], row['person_ids'], [(d['starts_on'], d['ends_on']) for d in row['days']]) for row in rows]


ALL, SOME = ['ana', 'ben', 'cem'], ['ana', 'ben']
EVERYONE = line('all', most(5))
SENIORS = line('seniors', most(4), who=rank(SENIOR))
ANA = line('ana', most(5), who=people('ana'))
WITHOUT_ANA = {**SENIORS, 'who': {'match': 'all', 'conditions': [*rank(SENIOR)['conditions'], {**people('ana')['conditions'][0], 'op': 'none'}]}}
LEAVE = [
    ('nothing changed', [EVERYONE, SENIORS], [SENIORS, EVERYONE], []),
    ('a note is no change', [SENIORS], [{**SENIORS, 'note': 'Agreed'}], []),
    ('the whole line goes and nothing takes its place', [EVERYONE], [line('other', most(3), who=people('ana'))], [('all', 'nothing', ['ben', 'cem'], [])]),
    ('a person is taken out by hand', [SENIORS], [{**SENIORS, 'who': people('ana')}], [('seniors', 'nothing', ['ben'], [])]),
    ('the line becomes a wish', [SENIORS], [{**SENIORS, 'numbers': most(4, 'high')}], [('seniors', 'wish', SOME, [])]),
    ('a more specific line says "no limit"', [EVERYONE], [EVERYONE, line('free', most(None), who=people('cem'))], [('all', 'nothing', ['cem'], [])]),
    ('a wish beside a must takes nobody', [EVERYONE], [EVERYONE, line('wish', most(3, 'high'), who=people('cem'))], []),
    ('taken out in favour of a wish', [EVERYONE], [{**EVERYONE, 'who': rank(SENIOR)}, line('wish', most(6, 'high'), who=people('cem'))],
     [('all', 'wish', ['cem'], [])]),
    ('the broader mandatory line holds now, and asks less', [EVERYONE, SENIORS], [EVERYONE], [('seniors', 'weaker', SOME, [])]),
    ('the broader mandatory line asks as much', [line('all', most(4)), SENIORS], [line('all', most(4))], []),
    ('the same line with a higher number keeps everyone', [SENIORS], [{**SENIORS, 'numbers': most(6)}], []),
    ('the same line without a limit', [SENIORS], [{**SENIORS, 'numbers': most(None)}], [('seniors', 'nothing', SOME, [])]),
    ('the same line with a higher number, as a wish', [SENIORS], [{**SENIORS, 'numbers': most(6, 'high')}], [('seniors', 'wish', SOME, [])]),
    ('the same line with a higher number on fewer days', [SENIORS], [{**SENIORS, 'numbers': most(6), 'weekdays': [0, 1]}], [('seniors', 'partly', SOME, [])]),
    ('the same line with a higher number at one clinic', [SENIORS], [{**SENIORS, 'numbers': most(6), 'where': clinics('a')}], [('seniors', 'partly', SOME, [])]),
    ('it ends earlier', [SENIORS], [{**SENIORS, 'ends_on': '2027-03-01'}], [('seniors', 'nothing', SOME, [('2027-03-01', None)])]),
    ('it begins later', [SENIORS], [{**SENIORS, 'starts_on': '2027-02-01'}], [('seniors', 'nothing', SOME, [(TODAY, '2027-02-01')])]),
    # Ana was taken out of the seniors' line in favour of her own, and later that one changes: nobody touches the seniors' line.
    ('the line that won becomes a wish', [WITHOUT_ANA, ANA], [WITHOUT_ANA, {**ANA, 'numbers': most(5, 'high')}], [('ana', 'wish', ['ana'], [])]),
    ('the line that won ends', [WITHOUT_ANA, ANA], [WITHOUT_ANA, {**ANA, 'ends_on': '2027-03-01'}], [('ana', 'nothing', ['ana'], [('2027-03-01', None)])]),
    ('the line that won moves to one clinic', [WITHOUT_ANA, ANA], [WITHOUT_ANA, {**ANA, 'where': clinics('a')}], [('ana', 'partly', ['ana'], [])]),
    ('the line that won is for somebody else', [WITHOUT_ANA, ANA], [WITHOUT_ANA, {**ANA, 'who': people('cem')}], [('ana', 'nothing', ['ana'], [])]),
    ('the line that won goes', [WITHOUT_ANA, ANA], [WITHOUT_ANA], [('ana', 'nothing', ['ana'], [])]),
    ('days already gone count for nobody', [{**SENIORS, 'starts_on': '2026-02-01'}], [{**SENIORS, 'starts_on': '2026-10-01'}], []),
    ('it had ended', [EVERYONE, {**SENIORS, 'ends_on': '2026-11-01'}], [EVERYONE], []),
    ('fewer days of the week', [SENIORS], [{**SENIORS, 'weekdays': [0, 1, 2, 3, 4]}], [('seniors', 'partly', SOME, [])]),
    ('one clinic only', [SENIORS], [{**SENIORS, 'where': clinics('a')}], [('seniors', 'partly', SOME, [])]),
    ('one of two clinics', [{**SENIORS, 'where': clinics('a', 'b')}], [{**SENIORS, 'where': clinics('b')}], [('seniors', 'partly', SOME, [])]),
    ('at more clinics', [{**SENIORS, 'where': clinics('a')}], [{**SENIORS, 'where': clinics('a', 'b')}], []),
    ('five days and two days are not one week', [SENIORS],
     [{**SENIORS, 'weekdays': [0, 1, 2, 3, 4]}, {**SENIORS, 'id': 'weekend', 'weekdays': [5, 6]}], [('seniors', 'partly', SOME, [])]),
]


@pytest.mark.parametrize('case, before, after, leave', LEAVE, ids=[c[0] for c in LEAVE])
def test_who_leaves_and_what_holds_then(case, before, after, leave):
    found = compare(rule(*before), rule(*after))
    assert found['complete'] and said(found['leave']) == leave
    assert all(row['people'] == len(row['person_ids']) for row in found['leave'])


def test_a_rule_switched_off_leaves_everybody_without():
    found = compare(rule(EVERYONE, SENIORS), rule(EVERYONE, SENIORS, on=False))
    assert said(found['leave']) == [('seniors', 'nothing', SOME, []), ('all', 'nothing', ['cem'], [])]


def test_who_is_left_with_nothing_stands_first():
    before = rule(EVERYONE, SENIORS)
    found = compare(before, rule(line('wish', most(4, 'high'), who=rank(SENIOR))))
    assert said(found['leave']) == [('all', 'nothing', ['cem'], []), ('seniors', 'wish', SOME, [])]
    assert found['leave'][1]['now'] == [{'line_id': 'wish', 'number': 'max', 'level': 'high'}]


def test_who_joins_is_named_too():
    found = compare(rule(SENIORS, line('wish', most(5, 'high'), who=people('cem'))), rule(EVERYONE, SENIORS))
    assert found['leave'] == [] and said(found['join']) == [('all', 'wish', ['cem'], [])]
    found = compare(rule(SENIORS), rule(EVERYONE))
    assert said(found['leave']) == [('seniors', 'weaker', SOME, [])] and said(found['join']) == [('all', 'nothing', ['cem'], [])]


def test_a_rank_that_changes_later_counts_from_that_day():
    facts = data()
    facts['memberships'] = [row for row in facts['memberships'] if row['person_id'] != 'cem'] + [
        {'person_id': 'cem', 'department_id': DEPARTMENT, 'category_id': JUNIOR, 'starts_on': '2026-01-01', 'ends_on': '2027-02-01', 'active': True},
        {'person_id': 'cem', 'department_id': DEPARTMENT, 'category_id': SENIOR, 'starts_on': '2027-02-01', 'ends_on': None, 'active': True}]
    found = compare(rule(EVERYONE), rule({**EVERYONE, 'who': rank(SENIOR)}), facts)
    assert said(found['leave']) == [('all', 'nothing', ['cem'], [(TODAY, '2027-02-01')])]


def test_who_has_left_the_department_leaves_no_line():
    facts = data()
    facts['memberships'][1]['ends_on'] = '2026-12-01'
    assert said(compare(rule(SENIORS), rule(EVERYONE | {'who': rank(JUNIOR)}), facts)['leave']) == [('seniors', 'nothing', ['ana'], [])]


def test_lines_judged_at_each_duty_add_up_over_the_week():
    rest = {'min': {'value': 11, 'level': 'mandatory'}}
    whole = rule(line('rest', rest), entry='duty_spacing')
    split = rule(line('rest', rest, weekdays=[0, 1, 2, 3, 4]), line('weekend', rest, weekdays=[5, 6]), entry='duty_spacing')
    assert compare(whole, split)['leave'] == []
    gone = compare(whole, rule(line('rest', rest, weekdays=[0, 1, 2, 3, 4]), entry='duty_spacing'))['leave']
    assert said(gone) == [('rest', 'partly', ALL, [])]


def test_companion_cover_service_narrowing_is_keyed_to_the_changed_line_and_trigger():
    broad = line('broad', minimum(1), where=clinics('a', 'b', 'other'))
    conditional = line('conditional', minimum(1), where=clinics('a', 'b'),
                       settings={'minimum_cover': {'when_person_ids': ['ana']}})
    before = rule(broad, conditional, entry='companion_cover')
    after = rule(broad, {**conditional, 'where': clinics('a')}, entry='companion_cover')
    snapshot = copy.deepcopy(before)

    found = compare(before, after)

    assert said(found['leave']) == [('conditional', 'partly', ['ana'], [])]
    assert before == snapshot


def test_companion_cover_disjoint_companions_and_named_trigger_warn_on_disable():
    companion = line('comp', minimum(1), who=people('cem'), where=clinics('a', 'b'),
                     settings={'minimum_cover': {'when_person_ids': ['ana']}})
    found = compare(rule(companion, entry='companion_cover'), rule(companion, entry='companion_cover', on=False))
    assert said(found['leave']) == [('comp', 'nothing', ['cem'], [])]


def test_companion_cover_disjoint_companions_and_named_trigger_warn_on_service_narrowing():
    companion = line('comp', minimum(1), who=people('cem'), where=clinics('a', 'b'),
                     settings={'minimum_cover': {'when_person_ids': ['ana']}})
    found = compare(rule(companion, entry='companion_cover'),
                    rule({**companion, 'where': clinics('a')}, entry='companion_cover'))
    assert said(found['leave']) == [('comp', 'partly', ['cem'], [])]


def test_companion_cover_disjoint_companions_and_condition_trigger_warn_on_delete():
    companion = line('comp', minimum(1), who=rank(SENIOR), where=clinics('a', 'b'),
                     settings={'minimum_cover': {'when_conditions': rank(JUNIOR)}})
    found = compare(rule(companion, entry='companion_cover'),
                    rule(entry='companion_cover', on=False))
    assert said(found['leave']) == [('comp', 'nothing', ['ana', 'ben'], [])]


def test_companion_cover_trigger_narrowing_reports_only_removed_trigger():
    companion = line('comp', minimum(1), where=clinics('a', 'b'),
                     settings={'minimum_cover': {'when_person_ids': ['ana', 'ben']}})
    found = compare(rule(companion, entry='companion_cover'),
                    rule({**companion, 'settings': {'minimum_cover': {'when_person_ids': ['ana']}}}, entry='companion_cover'))
    assert said(found['leave']) == [('comp', 'nothing', ['ben'], [])]


def test_companion_cover_role_trigger_without_bindings_is_incomplete():
    companion = line('comp', minimum(1), where=clinics('a', 'b'),
                     settings={'minimum_cover': {'when_conditions': {'conditions': [
                         {'field': 'roles', 'op': 'any', 'values': ['supervisor']} ]}}})
    found = compare(rule(companion, entry='companion_cover'),
                    rule(companion, entry='companion_cover', on=False))
    assert found == {'complete': False, 'leave': [], 'join': []}


def test_at_each_duty_service_drop_and_who_drop_reports_kept_service_loss():
    facts = data(eligibilities=[
        {'id': 'eligibility-ana-b', 'person_id': 'ana', 'service_id': 'b', 'starts_on': TODAY, 'ends_on': None},
        {'id': 'eligibility-ben-a', 'person_id': 'ben', 'service_id': 'a', 'starts_on': TODAY, 'ends_on': None},
    ])
    old = line('rest', minimum(11), who=people('ana', 'ben'), where=clinics('a', 'b'))
    new = {**old, 'who': people('ana'), 'where': clinics('a')}
    found = compare(rule(old, entry='duty_spacing'), rule(new, entry='duty_spacing'), facts)
    assert said(found['leave']) == [('rest', 'nothing', ['ben'], []), ('rest', 'partly', ['ana'], [])]


def test_unchanged_sibling_covering_old_services_replaces_narrowed_line():
    old = line('l1', minimum(1), where=clinics('a', 'b'))
    sibling = line('l2', minimum(1), where=clinics('a', 'b', 'other'))
    found = compare(rule(old, sibling, entry='duty_spacing'),
                    rule({**old, 'where': clinics('a')}, sibling, entry='duty_spacing'))
    assert found['leave'] == []


def test_companion_cover_broad_sibling_with_many_clinicians_stays_out_of_diff():
    people_ids = [f'{n + 1:08x}-0000-4000-8000-000000000000' for n in range(24)]
    facts = data(people={pid: {'id': pid, 'active': True} for pid in people_ids},
                 memberships=[{'person_id': pid, 'department_id': DEPARTMENT, 'category_id': SENIOR,
                               'starts_on': '2026-01-01', 'ends_on': None, 'active': True} for pid in people_ids])
    services = [f'{n + 41:08x}-0000-4000-8000-000000000000' for n in range(3)]
    broad = line('00000031-0000-4000-8000-000000000000', minimum(1),
                 where={'conditions': [{'field': 'service_ids', 'values': services}]})
    conditional = line('00000032-0000-4000-8000-000000000000', minimum(1),
                       where={'conditions': [{'field': 'service_ids', 'values': services[:2]}]},
                       settings={'minimum_cover': {'when_person_ids': [people_ids[0]]}})
    before = rule(broad, conditional, entry='companion_cover')
    after = rule(broad, {**conditional, 'where': {'conditions': [{'field': 'service_ids', 'values': services[:1]}]}}, entry='companion_cover')
    before['id'] = after['id'] = '00000033-0000-4000-8000-000000000000'
    found = leavers(facts, [before], after,
                    local_midnight(date.fromisoformat(TODAY), ZONE), local_midnight(date.fromisoformat(LATER), ZONE))
    assert said(found['leave']) == [(conditional['id'], 'partly', [people_ids[0]], [])]


def test_companion_cover_condition_trigger_is_used_for_service_narrowing():
    conditional = line('conditional', minimum(1), where=clinics('a', 'b'),
                       settings={'minimum_cover': {'when_conditions': rank(SENIOR)}})
    found = compare(rule(conditional, entry='companion_cover'),
                    rule({**conditional, 'where': clinics('a')}, entry='companion_cover'))
    assert said(found['leave']) == [('conditional', 'partly', ['ana', 'ben'], [])]


def test_service_narrowing_only_warns_eligible_people_for_the_removed_service():
    facts = data(eligibilities=[{'id': 'eligibility-ana-b', 'person_id': 'ana', 'service_id': 'b',
                                'starts_on': TODAY, 'ends_on': None}])
    broad = line('cover', minimum(1), where=clinics('a', 'b'))
    found = compare(rule(broad, entry='people_per_session'),
                    rule({**broad, 'where': clinics('a')}, entry='people_per_session'), facts)
    assert said(found['leave']) == [('cover', 'partly', ['ana'], [])]


def test_a_blank_strength_is_read_for_each_person():
    """A blank strength is a must for who takes it from a mandatory line and a wish for the others."""
    blank = line('tag', most(3, None), who=people('ana', 'cem'))
    before = rule(EVERYONE, blank)
    after = rule({**EVERYONE, 'who': rank(SENIOR)}, line('juniors', most(6, 'high'), who=rank(JUNIOR)), blank)
    assert said(compare(before, after)['leave']) == [('tag', 'wish', ['cem'], [])]


@pytest.fixture
def proposal(monkeypatch):
    """`of_proposal` of synthetic rows without a database, and how often it read the department's people."""
    from types import SimpleNamespace

    from apps.api import serialization, snapshots
    from apps.api.services import independence, policies, rule_family, rule_leavers, scoring_defaults
    read, tags = [], {}
    monkeypatch.setattr(serialization, 'record', lambda row: copy.deepcopy(row.row))
    monkeypatch.setattr(snapshots, 'tag_data', lambda db, departments: tags)
    monkeypatch.setattr(independence, 'today', lambda db, department: date.fromisoformat(TODAY))
    monkeypatch.setattr(rule_family, 'as_department_rules', lambda db, actor, rows: rows)
    monkeypatch.setattr(scoring_defaults, 'seeded_rows', lambda db, rows: rows)

    def period(db, actor, first, last):
        read.append((first, last))
        return {**named(data(), IDS), 'tags': tags}, local_midnight(first, ZONE), local_midnight(last, ZONE)
    monkeypatch.setattr(policies, 'people_period', period)

    def ask(before, after, ends_on=None):
        read.clear()
        rows = [SimpleNamespace(status='active', row=named(before, IDS))]
        found = rule_leavers.of_proposal(None, SimpleNamespace(department_id=IDS[DEPARTMENT]), named(after, IDS)['definition'], rows, ends_on)
        return named(found, {ident: name for name, ident in IDS.items()}), len(read)
    ask.tags = tags
    return ask


NOBODY = {'complete': True, 'leave': [], 'join': []}
WISH = line('wish', most(6, 'high'), who=people('cem'))
NO_READ = [
    ('a note', [EVERYONE, SENIORS, ANA], [{**EVERYONE, 'note': 'Agreed'}, SENIORS, ANA]),
    ('another order', [EVERYONE, SENIORS, ANA], [ANA, EVERYONE, SENIORS]),
    ('advice changes its number', [EVERYONE, WISH], [EVERYONE, {**WISH, 'numbers': most(7, 'low')}]),
    ('advice ends', [EVERYONE, WISH], [EVERYONE, {**WISH, 'ends_on': '2027-03-01'}]),
    ('advice goes', [EVERYONE, WISH], [EVERYONE]),
    ('a rule of advice alone', [WISH], [{**WISH, 'numbers': most(2, 'high')}]),
]


@pytest.mark.parametrize('case, before, after', NO_READ, ids=[c[0] for c in NO_READ])
def test_nobody_is_read_when_no_mandatory_number_changes(proposal, case, before, after):
    """Also of a rule that began long before today, as almost every rule in force did."""
    assert proposal(rule(*before), rule(*after)) == (NOBODY, 0)


def test_an_end_of_the_rule_itself_is_never_taken_for_no_change(proposal):
    """The same lines word for word: the versions are compared, up to the end of the proposal."""
    assert proposal(rule(EVERYONE, SENIORS), rule(EVERYONE, SENIORS), ends_on='2027-03-01') == (NOBODY, 1)


MOVED = [('it ends earlier', {'ends_on': '2027-03-01'}, [('seniors', 'nothing', SOME, [('2027-03-01', None)])]),
         ('it begins later', {'starts_on': '2027-02-01'}, [('seniors', 'nothing', SOME, [(TODAY, '2027-02-01')])])]


@pytest.mark.parametrize('case, dates, leave', MOVED, ids=[c[0] for c in MOVED])
def test_a_mandatory_line_whose_dates_move_is_always_compared(proposal, case, dates, leave):
    found, read = proposal(rule(SENIORS), rule({**SENIORS, **dates}))
    assert read == 1 and found['complete'] and said(found['leave']) == leave


def test_a_line_that_takes_people_from_an_unchanged_one_is_compared(proposal):
    """The line for everyone reads the same on both sides; whom it holds does not."""
    found, read = proposal(rule(EVERYONE), rule(EVERYONE, line('free', most(None), who=people('cem'))))
    assert read == 1 and said(found['leave']) == [('all', 'nothing', ['cem'], [])]


def test_a_persons_line_takes_them_from_an_unchanged_line_for_a_tag(proposal):
    """A tag is kept as an id among the people of a line. Its line is one for a group, so a person's own comes before it."""
    proposal.tags[IDS['tag']] = {'id': IDS['tag'], 'name': 'Group', 'members': {'people': [IDS['ana'], IDS['ben']]}}
    group = line('both', most(5), who=people('tag'))
    found, read = proposal(rule(group), rule(group, line('free', most(None), who=people('ana'))))
    assert read == 1 and said(found['leave']) == [('both', 'nothing', ['ana'], [])]


def test_a_rule_of_many_dated_lines_asks_only_the_days_two_lines_share(monkeypatch):
    """Four lines for each of 20 weeks, and one week changes: the others are neither compared nor asked of anybody."""
    from datetime import timedelta

    from apps.api.services import rule_leavers
    asked, segments = [], rule_leavers.scope_segments
    monkeypatch.setattr(rule_leavers, 'scope_segments', lambda *a, **k: asked.append(a[2]) or segments(*a, **k))
    first = date.fromisoformat(TODAY)
    weeks = [{'starts_on': str(first + timedelta(days=7 * n)), 'ends_on': str(first + timedelta(days=7 * n + 7))} for n in range(20)]
    lines = [line(f'{n}-{who}', most(3 + n % 3), who=people(who), **week) for n, week in enumerate(weeks) for who in ALL]
    found = compare(rule(*lines), rule(*lines[:30], {**lines[30], 'numbers': most(None)}, *lines[31:]))
    assert said(found['leave']) == [('10-ana', 'nothing', ['ana'], [])]
    assert len(asked) == 1


def test_not_worked_out_is_never_nobody(monkeypatch):
    from apps.api.services import rule_leavers
    from packages.domain.conditions import ScopeContextLimit

    def limit(*a, **k):
        raise ScopeContextLimit('too many')
    monkeypatch.setattr(rule_leavers, 'scope_segments', limit)
    assert compare(rule(SENIORS), rule(EVERYONE)) == {'complete': False, 'leave': [], 'join': []}


def left_out(found):
    return [(row['person_ids'], [(x['line_id'], x['people']) for x in row['left_out_of']]) for row in found['leave']]


GONE_LATER = [('a wish', [{**ANA, 'numbers': most(5, 'high')}]), ('ended', [{**ANA, 'ends_on': '2027-03-01'}]),
              ('for somebody else', [{**ANA, 'who': people('cem')}]), ('deleted', [])]


@pytest.mark.parametrize('later', [x[1] for x in GONE_LATER], ids=[x[0] for x in GONE_LATER])
def test_the_line_they_were_left_out_of_is_named(later):
    assert left_out(compare(rule(WITHOUT_ANA, ANA), rule(WITHOUT_ANA, *later))) == [(['ana'], [('seniors', 1)])]


def test_no_warning_while_another_mandatory_line_covers_them():
    """The line that won goes, and a line for everyone with the same number still holds Ana."""
    assert compare(rule(EVERYONE, WITHOUT_ANA, ANA), rule(EVERYONE, WITHOUT_ANA))['leave'] == []


def test_a_line_that_would_not_hold_them_anyway_is_not_named():
    juniors = line('juniors', most(4), who={'match': 'all', 'conditions': [*rank(JUNIOR)['conditions'], {**people('ana')['conditions'][0], 'op': 'none'}]})
    wish = {**WITHOUT_ANA, 'id': 'wish', 'numbers': most(3, 'high')}
    ended = {**WITHOUT_ANA, 'id': 'ended', 'ends_on': '2026-11-01'}
    assert left_out(compare(rule(juniors, wish, ended, ANA), rule(juniors, wish, ended))) == [(['ana'], [])]


def test_how_many_of_them_a_line_left_out():
    """Two people lose the line that won; only one of them had been taken out of the seniors' line, the other was never in it."""
    both = line('both', most(5), who=people('ana', 'cem'))
    found = compare(rule(WITHOUT_ANA, both), rule(WITHOUT_ANA))
    assert left_out(found) == [(['ana', 'cem'], [('seniors', 1)])]


def test_an_exclusion_by_rank_is_named_as_well():
    others = {**EVERYONE, 'who': {'match': 'all', 'conditions': [{**rank(SENIOR)['conditions'][0], 'op': 'none'}]}}
    assert left_out(compare(rule(others, SENIORS), rule(others))) == [(SOME, [('all', 2)])]


OWN_DAYS = {**ANA, 'numbers': most(8), 'starts_on': '2027-02-10', 'ends_on': '2027-03-05'}
WISHED = {**EVERYONE, 'numbers': most(5, 'high')}
FOUR_WEEKS = {'metric': 'duties', 'window_alignment': 'fixed', 'window_days': 28, 'repeat': True, 'starts_on': '2026-01-04'}
DATED = [
    ('no limit for them on those days', [EVERYONE], [EVERYONE, {**OWN_DAYS, 'numbers': most(None)}], [('all', 'nothing', ['ana'], [('2027-02-10', '2027-03-05')])]),
    ("everyone's number becomes a wish", [EVERYONE, OWN_DAYS], [WISHED, OWN_DAYS], [('all', 'wish', ALL, [])]),
    ("their own goes and everyone's, the stricter, takes its days", [EVERYONE, OWN_DAYS], [EVERYONE], []),
    ('their own goes and was the stricter one', [EVERYONE, {**OWN_DAYS, 'numbers': most(3)}], [EVERYONE], [('ana', 'weaker', ['ana'], [])]),
    ("their own takes over the days on which everyone's is only a wish now", [EVERYONE, OWN_DAYS], [WISHED, {**OWN_DAYS, 'starts_on': None, 'ends_on': None}],
     [('all', 'wish', ['ben', 'cem'], []), ('all', 'weaker', ['ana'], [])]),
]


def checked(before, after, ends_on=None):
    """What the check of a change says (`_say_leavers`), for a version in force with its own dates."""
    from types import SimpleNamespace

    from apps.api.services import rule_catalogue
    row, proposed = named(before, IDS), named(after, IDS)['definition']
    current = SimpleNamespace(status='active', row=row, definition=row['definition'], starts_on=row['starts_on'], ends_on=row['ends_on'])
    found = {'issues': [], 'duplicates': [], 'lines': proposed['rule']['lines']}
    rule_catalogue._say_leavers(None, SimpleNamespace(department_id=IDS[DEPARTMENT]), found, current, proposed, ends_on)
    return named(found['leavers'], {ident: name for name, ident in IDS.items()})


def everybody(ident, after, now=(), days=(), number='max'):
    return {'line_id': ident, 'number': number, 'after': after, 'people': 3, 'now': list(now),
            'days': [{'starts_on': first, 'ends_on': last} for first, last in days], 'person_ids': ALL, 'left_out_of': []}


BLOCK = {'metric': 'duties', 'starts_on': '2026-06-01', 'ends_on': '2027-05-31'}
SHORT, LATE = {**BLOCK, 'ends_on': '2027-02-28'}, {**BLOCK, 'starts_on': '2027-02-28'}


def counted(block, *lines, **more):
    """A rule whose lines count over this block."""
    row = rule(*lines, **more)
    row['definition']['rule']['settings'] = {'block_quota': block}
    return row


def own_block(block):
    return {**EVERYONE, 'settings': {'block_quota': block}}


CAP = {'metric': 'duties', 'aim': 'equal_share', 'distribution': 'share', 'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota',
       'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': ['a']}]}}


def shares(goal):
    return rule(line('all', {'apply': {'value': None, 'level': 'mandatory'}}), entry='fair_share', balance_goal=goal)


EACH_DAY = {'line_id': 'all', 'number': 'max', 'level': 'mandatory'}
PARTLY = {'complete': True, 'leave': [everybody('all', 'partly', [EACH_DAY])], 'join': []}
OTHER_SHARE = {'complete': True, 'leave': [everybody('all', 'partly', [{**EACH_DAY, 'number': 'apply'}], number='apply')], 'join': []}


def without(*days, number='max'):
    return {'complete': True, 'leave': [everybody('all', 'nothing', days=days, number=number)], 'join': []}


def joining(*days):
    return {'complete': True, 'leave': [], 'join': [everybody('all', 'nothing', days=days)]}


# (what changes, the dates of the version in force, the two rules with the same lines, the end of the proposal, the whole answer)
BESIDE_THE_LINES = [
    ('the version in force ends first', {'ends_on': '2027-03-01'}, rule(EVERYONE), rule(EVERYONE), None, joining(('2027-03-01', None))),
    ('the version in force has yet to begin', {'starts_on': '2027-02-01'}, rule(EVERYONE), rule(EVERYONE), None, joining((TODAY, '2027-02-01'))),
    ('the version in force ends before the proposal', {'ends_on': '2027-03-01'}, rule(EVERYONE), rule(EVERYONE), '2027-06-01', joining(('2027-03-01', None))),
    ("the rule's block ends earlier", {}, counted(BLOCK, EVERYONE), counted(SHORT, EVERYONE), None, without(('2027-02-28', '2027-05-31'))),
    ("the rule's block begins later", {}, counted(BLOCK, EVERYONE), counted(LATE, EVERYONE), None, without((TODAY, '2027-02-28'))),
    ("a line's block ends earlier", {}, counted(BLOCK, own_block(BLOCK)), counted(BLOCK, own_block(SHORT)), None, without(('2027-02-28', '2027-05-31'))),
    ("a line's block begins later", {}, counted(BLOCK, own_block(BLOCK)), counted(BLOCK, own_block(LATE)), None, without((TODAY, '2027-02-28'))),
    ('the rule counts a day', {}, rule(EVERYONE), rule(EVERYONE, max_duties={'window': 'day'}), None, PARTLY),
    ('a line counts a day', {}, rule(EVERYONE), rule({**EVERYONE, 'settings': {'max_duties': {'window': 'day'}}}), None, PARTLY),
    ('the rule counts hours', {}, counted(BLOCK, EVERYONE), counted({**BLOCK, 'metric': 'scheduled_hours'}, EVERYONE), None, PARTLY),
    ('a share cap grows', {}, shares(CAP), shares({**CAP, 'target_share': 0.7}), None, OTHER_SHARE),
    ('a share cap leaves fixed duties out', {}, shares(CAP), shares({**CAP, 'exclude_fixed_schedule': True}), None, OTHER_SHARE),
    ('a share cap gets an aim it cannot have', {}, shares(CAP), shares({**CAP, 'aim': 'target'}), None, without(number='apply')),
]


@pytest.mark.parametrize('case, dates, before, after, ends_on, answer', BESIDE_THE_LINES, ids=[c[0] for c in BESIDE_THE_LINES])
def test_the_same_lines_are_compared_when_anything_beside_them_changes(proposal, case, dates, before, after, ends_on, answer):
    assert checked({**before, **dates}, after, ends_on) == answer


@pytest.mark.parametrize('counted', [None, FOUR_WEEKS], ids=['a week', 'four weeks'])
@pytest.mark.parametrize('case, before, after, leave', DATED, ids=[c[0] for c in DATED])
def test_a_number_of_their_own_replaces_everyones_on_its_days_only(counted, case, before, after, leave):
    """Also where duties are counted over a period: everyone's number holds for a person on each day their own does not."""
    rules = [rule(*lines) for lines in (before, after)]
    for row in rules if counted else ():
        row['definition']['rule']['settings'] = {'block_quota': counted}
    found = compare(*rules)
    assert found['complete'] and said(found['leave']) == leave


@pytest.mark.parametrize('level, counted, complete', [(None, 'each', False), (None, None, True), ('mandatory', 'each', True)])
def test_a_strength_for_each_choice_is_not_answered_for_the_whole_line(level, counted, complete):
    """A line without a strength takes one for each choice it counts by itself (#4933): that is said as not worked out, never as nobody."""
    facts = data(date_sets={name: {'id': name, 'name': name, 'department_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1,
                                   'entries': [{'id': name, 'name': name, 'first_day': day, 'last_day': day}]}
                            for name, day in (('a', '2027-02-01'), ('b', '2027-02-06'))})
    sets = {'match': 'all', 'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': ['a', 'b'], **({'count': counted} if counted else {})}]}
    everyone, own = {**EVERYONE, 'where': sets}, {**ANA, 'numbers': most(5, level), 'where': sets}
    advice = {**SENIORS, 'numbers': most(4, 'high'), 'where': sets, 'ends_on': '2027-02-04'}
    rules = [rule(everyone, own), rule(everyone, advice, own)]
    for row in rules:
        row['definition']['rule']['settings'] = {'block_quota': FOUR_WEEKS}
    assert compare(*rules, facts=facts)['complete'] is complete

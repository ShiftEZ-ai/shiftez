"""Why conflicts: a line that names people is asked of nobody else, and the session counts are those of a full scan."""
from copy import deepcopy
from datetime import date, timedelta
import random
from types import SimpleNamespace
import uuid

import pytest

from apps.api.services import rule_catalogue
from packages.domain import conditions
from packages.domain.rule_lines import catalogue_display_policies, scope_of
from packages.domain.time import local_midnight
from packages.domain.validation import within_dates
from tests import test_rule_catalogue_conflicts as check_cases


def U(name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'why-work:' + name))


def P(n):
    return f'00000000-0000-4000-8000-{n:012}'  # in reading order


ZONE, FIRST, LAST, DAY = 'Etc/GMT-2', date(2026, 10, 1), date(2026, 10, 29), timedelta(days=1)
SERVICES, TYPES = (U('clinic-a'), U('clinic-b')), (U('ward'), U('on-call'))
LOCATIONS = WING, ROOM, ANNEX = U('wing'), U('room'), U('annex')
JUNIOR, SENIOR, TRIAGE, TRAINING, BLOCK, COHORT = map(U, ('junior', 'senior', 'triage', 'training', 'block', 'cohort'))


def full_scan(data, *, starts_on=None, ends_on=None, rule_ids=None):
    """The projection as it was before #4541: every overlapping pair asks every person about every session."""
    data = {**data, 'policies': catalogue_display_policies(data.get('policies') or [], data)}
    workspace = data.get('workspace') or {}
    zone = data['organisation']['timezone']
    first = starts_on or date.fromisoformat(str(workspace['starts_on']))
    last = ends_on or date.fromisoformat(str(workspace['ends_on']))
    a, b = local_midnight(first, zone), local_midnight(last, zone)
    rows = [row for row in data.get('policies') or ()
            if (rule_ids is None or row['id'] in rule_ids)
            and (not workspace.get('department_id') or row.get('department_id') == workspace['department_id'])
            and row.get('status') == 'active' and row.get('active', True)
            and row.get('definition', {}).get('rule', {}).get('kind') == 'catalogue'
            and row.get('definition', {}).get('rule', {}).get('lines')]
    if not rows:
        return []
    tagged = rule_catalogue._tagged(data, rows)
    would, _ = rule_catalogue._reach(data, tagged, a, b, include_held=False)
    focus = set(data.get('focus_ids') or ())
    people = tuple(sorted(data.get('people') or {}))
    conflicts = []
    for row in sorted(tagged, key=lambda item: item['id']):
        lines = row['definition']['rule'].get('lines') or []
        for left, right, _ in rule_catalogue._both(row, would, include_safety=True):
            first_line, second_line = lines[left], lines[right]
            line_ids = [first_line['id'], second_line['id']]
            sessions = 0
            for shift in sorted(data.get('shifts') or (), key=lambda item: (item.get('start', ''), item['id'])):
                if focus and shift['id'] not in focus:
                    continue
                if shift.get('cancelled') or not within_dates(shift, a, b, zone):
                    continue
                if any(conditions.scope_applies(data, scope_of(first_line), person_id, shift, a, b)
                       and conditions.scope_applies(data, scope_of(second_line), person_id, shift, a, b)
                       for person_id in people):
                    sessions += 1
            conflicts.append({
                'sentence': f"{row.get('name') or 'This rule'} has overlapping lines that apply together.",
                'line_ids': line_ids, 'rule_ids': [row['id'], row['id']], 'line_refs': [left + 1, right + 1],
                'reach': {'sessions_count': sessions},
            })
    return conflicts


def when(field, *values, op='any'):
    return {'field': field, 'op': op, 'values': list(values)}


def tree(*lines, match='all'):
    return {'match': match, 'conditions': list(lines)}


def rota(people, sessions):
    """A synthetic department. Ranks change on 15 Oct for every third person; skills are held at one clinic or at all."""
    ids = [P(n) for n in range(people)]
    active = {'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    own = {'department_id': 'd', **active}
    return {
        'organisation': {'timezone': ZONE, 'week_start': 0},
        'workspace': {'id': 'rota', 'department_id': 'd', 'starts_on': str(FIRST), 'ends_on': str(LAST)},
        'people': {pid: {'display_name': pid, 'tags': ['night'] if n % 4 == 0 else []} for n, pid in enumerate(ids)},
        'categories': {JUNIOR: own, SENIOR: own}, 'capabilities': {TRIAGE: own}, 'programmes': {TRAINING: own},
        'rotation_types': {BLOCK: own}, 'cohorts': {COHORT: own}, 'date_sets': {},
        'services': {s: own for s in SERVICES},
        'types': {t: {**own, 'definition': {'purpose': 'staffed'}} for t in TYPES},
        'locations': {WING: {**own, 'parent_id': None}, ROOM: {**own, 'parent_id': WING}, ANNEX: {**own, 'parent_id': None}},
        'memberships': [row for n, pid in enumerate(ids) for row in (
            [{**own, 'person_id': pid, 'category_id': JUNIOR, 'ends_on': '2026-10-15'},
             {**own, 'person_id': pid, 'category_id': SENIOR, 'starts_on': '2026-10-15'}] if n % 3 == 0 else
            [{**own, 'person_id': pid, 'category_id': (JUNIOR, SENIOR)[n % 2]}])],
        'grants': [{**own, 'person_id': pid, 'capability_id': TRIAGE, 'revoked': False,
                    'service_id': SERVICES[0] if n % 2 else None} for n, pid in enumerate(ids) if n % 5 < 2],
        'programme_memberships': [{**own, 'person_id': pid, 'programme_id': TRAINING, 'starts_on': '2026-10-08', 'ends_on': '2027-01-01'}
                                  for n, pid in enumerate(ids) if n % 4 == 1],
        'rotations': [{**own, 'person_id': pid, 'rotation_type_id': BLOCK, 'cohort_id': COHORT, 'ends_on': '2026-10-12'}
                      for n, pid in enumerate(ids) if n % 6 == 2],
        'eligibilities': [{**own, 'person_id': pid, 'service_id': SERVICES[n % 2]} for n, pid in enumerate(ids)],
        'shifts': [{'id': f'session-{n:03}', 'service_ids': [SERVICES[n % 2]], 'location_id': LOCATIONS[n % 3],
                    'assignment_type_id': TYPES[n // 2 % 2], 'cancelled': n % 11 == 10,
                    'start': f'{FIRST + (n % 28) * DAY}T08:00:00+02:00', 'end': f'{FIRST + (n % 28) * DAY}T12:00:00+02:00'}
                   for n in reversed(range(sessions))],
        'policies': [],
    }


def rule(lines, name='weekly', kind='duties_per_week', **more):
    return {'id': str(uuid.uuid5(uuid.NAMESPACE_URL, name)), 'name': name, 'department_id': 'd', 'revision': 1,
            'status': 'active', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {'rule': {'kind': 'catalogue', 'id': kind, 'settings': {}, 'lines': lines},
                           'scope': {}, 'severity': 'mandatory'}, **more}


def most(ident, value=3, **fields):
    return {'id': ident, 'numbers': {'max': {'value': value}}, **fields}


def rest(ident, hours=11, **fields):
    return {'id': ident, 'numbers': {'min': {'value': hours}}, **fields}


def same(data, **window):
    """Both projections agree byte for byte and leave the caller's snapshot alone; the conflicts."""
    before = deepcopy(data)
    found = rule_catalogue.explained_conflicts(data, **window)
    expected = full_scan(data, **window)
    conflict_ids = [uuid.UUID(conflict['conflict_id']) for conflict in found]
    assert all(conflict_id.version == 5 for conflict_id in conflict_ids)
    assert len(conflict_ids) == len(set(conflict_ids))
    fields = ('sentence', 'line_ids', 'rule_ids', 'line_refs', 'reach')
    assert [{field: conflict[field] for field in fields} for conflict in found] == expected
    assert data == before
    return found


def counts(conflicts):
    return {tuple(c['line_refs']): c['reach']['sessions_count'] for c in conflicts}


AUDIENCES = {
    'everyone': None,
    'person': tree(when('person_ids', P(0), P(3))),
    'other person': tree(when('person_ids', P(1))),
    'all but one': tree(when('person_ids', P(0), op='none')),
    'nobody here': tree(when('person_ids', P(999))),
    'dated rank': tree(when('category_ids', JUNIOR)),
    'not a rank': tree(when('category_ids', JUNIOR, op='none')),
    'tag': tree(when('tags', 'night')),
    'programme': tree(when('programme_ids', TRAINING)),
    'rotation': tree(when('rotation_type_ids', BLOCK)),
    'cohort': tree(when('cohort_ids', COHORT)),
    'eligible': tree(when('eligible_service_ids', SERVICES[0])),
    'skill': tree(when('capability_ids', TRIAGE)),
    'every skill': tree(when('capability_ids', TRIAGE, op='all')),
    'no skill': tree(when('capability_ids', TRIAGE, op='none')),
    'either': tree(when('category_ids', SENIOR), when('tags', 'night'), match='any'),
    'nested': tree(when('category_ids', SENIOR),
                   tree(when('programme_ids', TRAINING), when('capability_ids', TRIAGE, op='none'), match='any')),
}
PLACES = {
    'anywhere': {}, 'clinic': {'where': tree(when('service_ids', SERVICES[0]))},
    'not the clinic': {'where': tree(when('service_ids', SERVICES[0], op='none'))},
    'place': {'where': tree(when('location_ids', WING))}, 'type': {'where': tree(when('assignment_type_ids', TYPES[1]))},
    'days': {'weekdays': [0, 1]}, 'hours': {'start_time': '09:00', 'end_time': '10:00'},
    'early': {'ends_on': '2026-10-10'}, 'late': {'starts_on': '2026-10-20'},
}


@pytest.mark.parametrize('kind,make', [('duties_per_week', most), ('rest_between_duties', rest)], ids=['workload', 'safety'])
def test_every_audience_pair_reads_as_the_full_scan_does(kind, make):
    data = rota(12, 24)
    lines = [make(f'line-{n:02}', n + 1, **({'who': who} if who else {})) for n, who in enumerate(AUDIENCES.values())]
    data['policies'] = [rule(lines, kind=kind)]
    found = counts(same(data))
    assert any(found.values())
    if kind == 'rest_between_duties':  # safety lines meet across tiers, so nearly every audience meets another
        assert len(found) > 90
        assert not all(n == max(found.values()) for n in found.values())


@pytest.mark.parametrize('seed', range(4))
def test_scaled_rota_reads_as_the_full_scan_does(seed):
    pick = random.Random(seed)
    data = rota(40, 60)
    data['policies'] = [
        rule([make(f'{name}-{n}', n + 1, **{**({'who': who} if who else {}), **place})
              for n in range(9)
              for who, place in [(pick.choice(list(AUDIENCES.values())), pick.choice(list(PLACES.values())))]], name, kind)
        for name, kind, make in (('weekly', 'duties_per_week', most), ('rest', 'rest_between_duties', rest))]
    data['policies'] += [{**data['policies'][0], 'id': 'waiting', 'status': 'proposed'},
                         {**data['policies'][1], 'id': 'other-department', 'department_id': 'e'}]
    assert any(counts(same(data)).values())
    same(data, starts_on=date(2026, 10, 14), ends_on=date(2026, 10, 15))
    same(data, rule_ids={data['policies'][1]['id']})
    same({**data, 'focus_ids': [shift['id'] for shift in data['shifts'][:7]]})
    same({**data, 'shifts': []})


GROUP, HOLIDAY = U('tag'), U('holiday')
# What a pair's lines share beside their people, and the sessions that takes, worked out without the condition evaluator.
WHERES = {
    'anywhere': ({}, lambda s: True),
    'clinic': (PLACES['clinic'], lambda s: s['service_ids'] == [SERVICES[0]]),
    'not the clinic': (PLACES['not the clinic'], lambda s: s['service_ids'] == [SERVICES[1]]),
    'tagged clinic': ({'where': tree(when('service_ids', GROUP))}, lambda s: s['service_ids'] == [SERVICES[1]]),
    'place and everything in it': (PLACES['place'], lambda s: s['location_id'] in (WING, ROOM)),
    'type': (PLACES['type'], lambda s: s['assignment_type_id'] == TYPES[1]),
    'clinic and type': ({'where': tree(when('service_ids', SERVICES[0]), when('assignment_type_ids', TYPES[1]))},
                        lambda s: s['service_ids'] == [SERVICES[0]] and s['assignment_type_id'] == TYPES[1]),
    'clinic or type': ({'where': tree(when('service_ids', SERVICES[0]), when('assignment_type_ids', TYPES[1]), match='any')},
                       lambda s: s['service_ids'] == [SERVICES[0]] or s['assignment_type_id'] == TYPES[1]),
    'usual assignee': ({'where': tree(when('usual_assignee_ids', P(2)))}, lambda s: 'series_snapshot' in s),
    'duty date': ({'where': tree({'field': 'date', 'op': 'on_or_after', 'value': '2026-10-15'})},
                  lambda s: s['start'][:10] >= '2026-10-15'),
    'date set': ({'where': tree(when('date_set_ids', HOLIDAY))}, lambda s: '2026-10-05' <= s['start'][:10] <= '2026-10-08'),
    # A line's own dates, days and hours are not compared with a session: the count has always read the whole rota.
    'days': (PLACES['days'], lambda s: True), 'hours': (PLACES['hours'], lambda s: True),
    'early': (PLACES['early'], lambda s: True), 'late': (PLACES['late'], lambda s: True),
    'late at the clinic': ({**PLACES['clinic'], **PLACES['late']}, lambda s: s['service_ids'] == [SERVICES[0]]),
}


@pytest.mark.parametrize('kind', ['rest_between_duties', 'allocation_order'], ids=['safety', 'ordered'])
@pytest.mark.parametrize('place', WHERES)
def test_every_where_counts_the_sessions_it_takes(place, kind):
    where, takes = WHERES[place]
    data = rota(8, 36)
    data['tags'] = {GROUP: {'name': 'Group', 'members': {'people': [P(1), P(4)], 'services': [SERVICES[1]]}}}
    data['date_sets'] = {HOLIDAY: {'name': 'Holiday', 'active': True, 'entries': [
        {'id': U('entry'), 'name': 'Holiday', 'repeat': 'once', 'first_day': '2026-10-05', 'last_day': '2026-10-08',
         'last_day_of_month': False, 'overrides': []}]}}
    for shift in data['shifts'][::3]:
        shift['series_snapshot'] = {'definition': {'default_person_ids': [P(2)]}}
    # The first two are exceptions that share most people, so their count is every session the where takes.
    audiences = [AUDIENCES['all but one'], tree(when('person_ids', P(1), op='none')), None, tree(when('person_ids', GROUP)),
                 *(AUDIENCES[name] for name in ('person', 'dated rank', 'not a rank', 'tag', 'skill', 'no skill', 'either'))]

    def numbered(n, **fields):
        if kind == 'rest_between_duties':
            return rest(f'line-{n:02}', n + 1, **fields)
        return {'id': f'line-{n:02}', 'numbers': {'session_priority': {'value': n + 1, 'level': 'medium'}}, **fields}

    row = rule([numbered(n, **({'who': who} if who else {}), **where) for n, who in enumerate(audiences)], kind=kind)
    if kind == 'allocation_order':
        row['definition']['rule']['settings'] = {'allocation_preference': {'priority': 0}}
    data['policies'] = [row]
    found = counts(same(data))
    taken = sum(takes(shift) for shift in data['shifts'] if not shift['cancelled'])
    assert taken and found[1, 2] == max(found.values()) == taken


def test_people_who_match_outside_a_lines_own_dates_still_count():
    """Rule reach stops at each line's dates; the session count reads the whole rota, so reach alone may not narrow it."""
    data = rota(3, 4)
    a, b, _ = data['people']
    own = {'department_id': 'd', 'active': True}
    data['memberships'] = [{**own, 'person_id': a, 'category_id': JUNIOR, 'starts_on': '2020-01-01', 'ends_on': '2026-10-10'},
                           {**own, 'person_id': b, 'category_id': JUNIOR, 'starts_on': '2026-10-20', 'ends_on': None}]
    data['grants'] = [{**own, 'person_id': person, 'capability_id': TRIAGE, 'service_id': clinic, 'revoked': False,
                       'starts_on': '2020-01-01', 'ends_on': None} for person, clinic in ((a, SERVICES[0]), (b, SERVICES[1]))]
    data['policies'] = [rule([rest('dated', who=tree(when('category_ids', JUNIOR)), starts_on='2026-10-20'),
                              rest('skilled', 12, who=AUDIENCES['skill'])], kind='rest_between_duties')]
    first, last = local_midnight(FIRST, ZONE), local_midnight(LAST, ZONE)
    would, _ = rule_catalogue._reach(data, data['policies'], first, last)
    assert would == {'dated': {b}, 'skilled': {a, b}}
    # Sessions at the first clinic count through a, whom reach leaves out of the dated line.
    assert counts(same(data)) == {(1, 2): 4}


def test_a_dated_line_at_a_skills_clinic_counts_the_whole_rota():
    """One person fits before the line begins and at one clinic only, the other after and at the other clinic."""
    data = rota(2, 24)
    a, b = data['people']
    own = {'department_id': 'd', 'active': True}
    data['memberships'] = [{**own, 'person_id': a, 'category_id': JUNIOR, 'starts_on': '2020-01-01', 'ends_on': '2026-10-10'},
                           {**own, 'person_id': b, 'category_id': JUNIOR, 'starts_on': '2026-10-20', 'ends_on': None}]
    data['grants'] = [{**own, 'person_id': person, 'capability_id': TRIAGE, 'service_id': clinic, 'revoked': False,
                       'starts_on': '2020-01-01', 'ends_on': None} for person, clinic in ((a, SERVICES[0]), (b, SERVICES[1]))]
    ward = {'where': tree(when('assignment_type_ids', TYPES[0]))}
    data['policies'] = [rule([rest('dated', who=AUDIENCES['dated rank'], starts_on='2026-10-20', ends_on='2026-10-25', **ward),
                              rest('skilled', 12, who=AUDIENCES['skill'], **ward)], kind='rest_between_duties')]
    # Every ward session but the cancelled one: those at the first clinic through a, the others through b.
    assert counts(same(data)) == {(1, 2): 11}


@pytest.mark.parametrize('clock,sessions', [
    ({'weekdays': [1]}, 0), ({'weekdays': [2]}, 22), ({'start_time': '20:00', 'end_time': '22:00'}, 22),
    ({'starts_on': '2026-10-14', 'ends_on': '2026-10-15'}, 22)], ids=['another day', 'that day', 'evening', 'that date'])
def test_days_hours_and_dates_are_read_against_the_window_not_the_session(clock, sessions):
    """Read for Wednesday 14 October: all sessions of the rota count or none. They run in the morning on 24 dates, so picking
    sessions by a line's days, hours or dates would change the answer."""
    data = rota(12, 24)
    data['policies'] = [rule([rest('all', **clock), rest('most', 12, who=AUDIENCES['all but one'], **clock)], kind='rest_between_duties')]
    assert counts(same(data, starts_on=date(2026, 10, 14), ends_on=date(2026, 10, 15))) == {(1, 2): sessions}


MUST, ADVICE, BLANK = 'mandatory', 'medium', None
# Every line but the first names P(0) by a rank, a tag, an exception or by name, so each pair of them has a person.
STACK = [(None, MUST, {}), (AUDIENCES['dated rank'], ADVICE, {}), (AUDIENCES['tag'], BLANK, {}), (AUDIENCES['not a rank'], MUST, {}),
         *((tree(when('person_ids', P(0), P(other))), strength, dates) for other, strength, dates in (
             (3, BLANK, {}), (5, ADVICE, {}), (7, MUST, {}), (9, BLANK, PLACES['late'])))]
NUMBERS = {'duties_per_week': 'max', 'rest_between_duties': 'min', 'allocation_order': 'session_priority'}


def stacked(kind, lines, name='stack'):
    """A rule of (who, strength, other fields) lines. A place in the allocation order is always advice: its must is the strongest."""
    strong = {MUST: 'critical'} if kind == 'allocation_order' else {}
    row = rule([{'id': f'{name}-{n:02}', 'numbers': {NUMBERS[kind]: {'value': n + 1, 'level': strong.get(strength, strength)}},
                 **({'who': who} if who else {}), **fields} for n, (who, strength, fields) in enumerate(lines)], name, kind)
    if kind == 'allocation_order':
        row['definition']['rule']['settings'] = {'allocation_preference': {'priority': 0}}
    return row


@pytest.mark.parametrize('kind', NUMBERS)
def test_a_blank_strength_between_a_must_and_advice_changes_no_count(kind):
    """Since #4577 a must holds beside advice. Strength decides which number binds, never who and which sessions two lines share."""
    data = rota(12, 24)
    lines = [(who, strength, {**PLACES['clinic'], **fields}) for who, strength, fields in STACK]
    data['policies'] = [stacked(kind, lines)]
    found = same(data)
    ranks, people = [(2, 3), (2, 4), (3, 4)], [(k, n) for k in range(5, 9) for n in range(k + 1, 9)]
    pairs = [(k, n) for k in range(1, 9) for n in range(k + 1, 9)] if kind == 'rest_between_duties' else ranks + people
    assert counts(found) == dict.fromkeys(pairs, 11)  # the first clinic's twelve sessions but the cancelled one, all through P(0)
    data['policies'] = [stacked(kind, [(who, MUST, fields) for who, _, fields in lines])]
    assert same(data) == found


@pytest.mark.parametrize('seed', range(6))
def test_mixed_strengths_read_as_the_full_scan_does(seed):
    pick = random.Random(seed)
    data = rota(12, 24)
    data['policies'] = [stacked(kind, [(AUDIENCES['all but one'], MUST, {}), (AUDIENCES['dated rank'], ADVICE, {}), *(
        (pick.choice(list(AUDIENCES.values())), pick.choice([MUST, ADVICE, BLANK]), pick.choice(list(PLACES.values())))
        for _ in range(12))], kind) for kind in NUMBERS]
    assert any(counts(same(data)).values())
    same(data, starts_on=date(2026, 10, 14), ends_on=date(2026, 10, 15))


@pytest.mark.parametrize('case', check_cases.CASES)
def test_the_checks_cases_read_as_the_full_scan_does_with_a_copy_and_without_sessions(monkeypatch, case):
    """The lines the check is tested with, as a rule in force. A line that is there twice hides no conflict of the others, and
    a rota without sessions still names every conflict, each with none."""
    data = rota(3, 24)
    people = sorted(data['people'])
    data['tags'] = {GROUP: {'name': 'Group', 'members': {'people': people[:1]}}}
    monkeypatch.setattr(check_cases, 'tag_people', lambda *_: GROUP)
    kind, lines = check_cases.lines_for(SimpleNamespace(seed={'people': people, 'category': JUNIOR, 'services': SERVICES}), case)
    year = {'starts_on': '2026-01-01', 'ends_on': '2026-12-31'}  # a monthly minimum needs an end
    data['policies'] = [rule(lines, kind=kind, **year)]
    alone = counts(same(data))
    assert counts(same({**data, 'shifts': []})) == dict.fromkeys(alone, 0)
    if case.startswith('safety') or case == 'tag and rank':
        assert alone and all(alone.values())
    for original in lines:
        data['policies'] = [rule([*lines, {**deepcopy(original), 'id': str(uuid.uuid4())}], kind=kind, **year)]
        assert alone.items() <= counts(same(data)).items()


def test_a_skill_held_at_one_clinic_is_lacking_at_the_other():
    data = rota(1, 4)
    data['grants'] = [{'person_id': P(0), 'department_id': 'd', 'capability_id': TRIAGE, 'revoked': False,
                       'service_id': SERVICES[0], 'starts_on': '2020-01-01', 'ends_on': None}]
    data['policies'] = [rule([rest('all'), rest('unskilled', 12, who=AUDIENCES['no skill'])], kind='rest_between_duties')]
    assert counts(same(data)) == {(1, 2): 2}


@pytest.fixture
def session_checks(monkeypatch):
    """The scope checks that name a session of the rota: how many, about whom, and which sessions."""
    asked, original = [], conditions.scope_applies

    def counted(data, scope, person_id, shift, a, b):
        if shift is not None and not shift.get('_quota_subject_context'):  # rule reach tries out duties of its own
            asked.append((person_id, shift['id']))
        return original(data, scope, person_id, shift, a, b)

    for module in (conditions, rule_catalogue):
        monkeypatch.setattr(module, 'scope_applies', counted)

    def work(read, data):
        asked.clear()
        read(data)
        return len(asked), {person_id for person_id, _ in asked}, {session for _, session in asked}
    return work


def test_lines_without_a_shared_person_never_read_a_session(session_checks):
    data = rota(40, 60)
    data['policies'] = [rule([rest(f'own-{n}', who=tree(when('person_ids', P(n)))) for n in range(10)],
                             kind='rest_between_duties')]
    assert rule_catalogue.explained_conflicts(data) == []
    assert session_checks(rule_catalogue.explained_conflicts, data) == (0, set(), set())


@pytest.mark.parametrize('first,second', [('clinic', 'not the clinic'), ('clinic', 'anywhere'), ('days', 'anywhere'), ('hours', 'anywhere')])
def test_lines_at_different_places_or_times_never_read_a_session(session_checks, first, second):
    """Only lines with the same where, days and hours are ever paired, so these make no conflict and no session is looked at."""
    data = rota(12, 24)
    data['policies'] = [rule([rest('first', **PLACES[first]), rest('second', 12, **PLACES[second])],
                             kind='rest_between_duties')]
    assert same(data) == []
    assert session_checks(rule_catalogue.explained_conflicts, data) == (0, set(), set())


@pytest.mark.parametrize('place', ['anywhere', 'type', 'duty date', 'late', 'closed'])
def test_a_line_asks_only_the_people_it_names_once_per_kind_of_session(session_checks, place):
    closed, elsewhere = U('closed'), U('clinic-c')
    where, takes = {**WHERES, 'closed': ({'where': tree(when('location_ids', closed))}, lambda s: False)}[place]
    data = rota(40, 24)
    data['locations'][closed] = {**data['locations'][ANNEX]}
    data['services'][elsewhere] = {**data['services'][SERVICES[0]]}
    held = {shift['id'] for shift in data['shifts'] if not shift['cancelled']}
    taken = [shift for shift in data['shifts'] if shift['id'] in held and takes(shift)]
    setups = {(shift['assignment_type_id'], *shift['service_ids'], shift['location_id']) for shift in taken}
    shared = P(39)
    # Five lines each name a separate group plus one shared person, whose skill holds only at a clinic no session uses:
    # the lines meet, yet no session counts.
    data['grants'] = [{'person_id': shared, 'department_id': 'd', 'active': True, 'capability_id': TRIAGE, 'revoked': False,
                       'service_id': elsewhere, 'starts_on': '2020-01-01', 'ends_on': None}]
    groups = [[P(n) for n in range(k * 3, k * 3 + 3)] + [shared] for k in range(5)]
    data['policies'] = [rule([rest(f'group-{k}', who=tree(when('person_ids', *people), when('capability_ids', TRIAGE)), **where)
                              for k, people in enumerate(groups)], kind='rest_between_duties')]
    pairs = 10
    assert list(counts(same(data)).values()) == [0] * pairs
    assert session_checks(full_scan, data) == (pairs * len(held) * 40, set(data['people']), held)
    asked, people, sessions = session_checks(rule_catalogue.explained_conflicts, data)
    # A skill depends on the clinic, so each clinic, place and type is asked about once: by line, not by pair or session.
    assert asked == len(groups) * 4 * len(setups)
    assert people == ({person for group in groups for person in group} if taken else set())
    assert len(sessions) == len(setups) and sessions <= {shift['id'] for shift in taken}


@pytest.mark.parametrize('size', [100, 200, 400])
def test_work_follows_the_lines_as_people_and_lines_grow(session_checks, size):
    """People grow with the lines, and each dated personal line meets two others: twice the lines are twice the work. Asking
    everyone about each line would make it fourfold. Counted, not timed."""
    data = rota(size // 5, 12)
    ids, ward = sorted(data['people']), PLACES['clinic']
    held = {shift['id'] for shift in data['shifts'] if not shift['cancelled']}
    taken = {shift['id'] for shift in data['shifts'] if shift['id'] in held and WHERES['clinic'][1](shift)}

    def personal(n):
        """One person and the next, for five days; a must, a blank and advice follow each other."""
        period, k = divmod(n, len(ids))
        return {'id': f'own-{n:03}', 'numbers': {'max': {'value': n % 7 + 1, 'level': (MUST, BLANK, ADVICE)[n % 3]}},
                'who': tree(when('person_ids', ids[k], ids[(k + 1) % len(ids)])), **ward,
                'starts_on': str(FIRST + (1 + 5 * period) * DAY), 'ends_on': str(FIRST + (6 + 5 * period) * DAY)}

    # One line for everyone and one for a rank give the blank ones their strength. Neither shares its tier, so neither conflicts.
    data['policies'] = [rule([{**most('everyone', 9), **ward}, {'id': 'rank', 'numbers': {'max': {'value': 8, 'level': ADVICE}},
                                                             'who': AUDIENCES['dated rank'], **ward}, *map(personal, range(size))])]
    reference, found = [], []
    before, _, _ = session_checks(lambda given: reference.extend(full_scan(given)), data)
    after, _, sessions = session_checks(lambda given: found.extend(rule_catalogue.explained_conflicts(given)), data)
    conflict_ids = [uuid.UUID(conflict['conflict_id']) for conflict in found]
    assert all(conflict_id.version == 5 for conflict_id in conflict_ids)
    assert len(conflict_ids) == len(set(conflict_ids))
    fields = ('sentence', 'line_ids', 'rule_ids', 'line_refs', 'reach')
    assert [{field: conflict[field] for field in fields} for conflict in found] == reference
    assert [c['reach']['sessions_count'] for c in found] == [len(taken)] * size  # a ring of pairs in each period
    assert after == 2 * size and sessions <= taken  # the two people of each line, once
    assert before >= size * len(held - taken) * len(ids)

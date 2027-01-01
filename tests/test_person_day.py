"""Which rule applies? for one person on one day holds exactly the lines the rota check applies to a session of that day:
weekdays, hours, dates, date sets, places and duty types, in the department's own time zone. A duty belongs to the day it
begins on, so a line that it only meets after midnight stands on that day too, with the time the duty ends."""
from collections import Counter
from copy import deepcopy
from datetime import date, datetime, timedelta
from itertools import product
import uuid
from zoneinfo import ZoneInfo

import pytest

from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2
from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import ScopeContextLimit, active_rules, with_tags
from packages.domain.person_day import holds_on_day, night_duties, night_duty
from packages.domain.time import local_midnight
from packages.domain.validation import applicable_restriction_intervals, index_person_rows, policy_applies
from .test_one_reach_answer import among, clinic_skill, limit, number, on, tree
from .test_rule_catalogue_api import approve, line, propose

WEEK = [date(2026, 10, 4) + timedelta(days=n) for n in range(7)]  # Sunday to Saturday
SUNDAY, MONDAY, TUESDAY = WEEK[:3]
OFF = {'numbers': {'apply': number()}}


def rule(h, entry, *lines):
    definition = {'rule': {'kind': 'catalogue', 'id': entry, 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': list(lines)}}
    return {'id': str(uuid.uuid4()), 'name': entry, 'kind': 'catalogue', 'status': 'active', 'active': True, 'revision': 1,
            'department_id': h.seed['department_id'], 'starts_on': '2026-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate(definition).model_dump(mode='json')}


def resolved(facts, *rules):
    """The facts of a rota with only these rules, resolved as every check resolves them."""
    data = with_tags({**facts, 'policies': list(rules), '_catalogue_v2_materialized': True})
    return {**data, 'policies': active_rules(data['policies'], context=data), '_person_rows': index_person_rows(data),
            '_line_index_cache': {}, '_person_dates_cache': {}}


def bounds(data, day):
    zone = data['organisation']['timezone']
    return local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)


def listed(data, person, day):
    return {c['template_line']['id'] for c in data['policies'] if holds_on_day(data, c, person, *bounds(data, day))}


def sessions(data, day):
    """Every duty type, clinic and place at four times of the day, as sessions of a rota."""
    zone = ZoneInfo(data['organisation']['timezone'])
    example = data['shifts'][0]
    for kind, clinic, place, hour in product(data['types'], data['services'], data['locations'], (3, 9, 14, 20)):
        start = datetime(day.year, day.month, day.day, hour, tzinfo=zone)
        yield {**example, 'id': f'{kind}{clinic}{place}{hour}{day}', 'assignment_type_id': kind, 'service_ids': [clinic], 'location_id': place,
               'start': start.isoformat(), 'end': (start + timedelta(hours=3)).isoformat()}


def checked(data, person, day):
    """The lines the rota check applies to this person in one of those sessions."""
    found, duties = set(), [(s, datetime.fromisoformat(s['start']), datetime.fromisoformat(s['end'])) for s in sessions(data, day)]
    for copy in data['policies']:
        for shift, start, end in duties:
            if policy_applies(data, copy, person, shift, start, end) and (
                    copy['kind'] != 'restriction' or any(True for _ in applicable_restriction_intervals(data, copy, person, shift, start, end))):
                found.add(copy['template_line']['id'])
                break
    return found


@pytest.fixture
def facts(h):
    return h.snapshot(h.shift(h.workspace(), people=[])['workspace'])


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_the_window_holds_the_lines_of_that_day_only(database, request):
    h = request.getfixturevalue(database)
    a, b = h.seed['people'][:2]
    holiday = h.configure('date_sets', {'name': 'Synthetic holiday', 'entries': [
        {'name': 'One day', 'repeat': 'once', 'first_day': str(TUESDAY), 'last_day': str(TUESDAY)}]})['record']
    lines = {'every day': limit(6), 'Monday': limit(5, weekdays=[0]), 'weekend': limit(4, weekdays=[5, 6]),
             'Monday for another person': limit(3, weekdays=[0], who=tree(among('person_ids', b))),
             'from Tuesday': limit(5, weekdays=[0, 1], starts_on=str(TUESDAY)), 'until Sunday': limit(3, who=tree(among('person_ids', a, b)), where=tree(among('assignment_type_ids', h.seed['type'])),
                                                                                                starts_on='2026-10-01', ends_on=str(MONDAY)),
             'on Monday the 5th': limit(4, where=on(MONDAY)), 'holiday': limit(2, where=tree(among('date_set_ids', holiday['id']))),
             'a clinic on Monday': limit(2, weekdays=[0], where=tree(among('service_ids', h.seed['services'][0]))),
             'no duties on Tuesday': line(**OFF, settings={'restriction': {'weekdays': [1]}})}
    approve(h, propose(h, 'workload_limit', list(lines.values()), catalogue_version=2)['record'])
    names = {source['id']: name for name, source in lines.items()}

    def window(person, day):
        rows = h.get('coordinator', f'/api/policies/applies?person_id={person}&day={day}')['rules']
        return {names[row['own_line']['id']] for row in rows if row['own_line']['id'] in names}

    assert window(a, SUNDAY) == {'every day', 'weekend', 'until Sunday'}
    assert window(a, MONDAY) == {'every day', 'Monday', 'on Monday the 5th', 'a clinic on Monday'}
    assert window(b, MONDAY) == {'every day', 'Monday for another person', 'on Monday the 5th', 'a clinic on Monday'}
    assert window(a, TUESDAY) == {'every day', 'from Tuesday', 'holiday', 'no duties on Tuesday'}


def test_every_family_gives_the_answer_of_the_rota_check(h, facts):
    people, (clinic, other), kind = h.seed['people'], h.seed['services'][:2], h.seed['type']
    place = h.seed['locations'][0]
    rank = among('category_ids', h.seed['category'])
    own = {'consecutive_duty_days': ({'max': number(2)}, {'max_consecutive_duty_days': {'assignment_type_ids': [kind]}}),
           'rest_after_duty_run': ({'min': number(12)}, {'rest_after_duty_run': {'assignment_type_ids': [kind], 'run_days': 2}}),
           'rest_after_series': (None, {'shift_succession': {'from_type_ids': [kind], 'series_length': 2, 'rest_days': 2}}),
           'travel_between_places': (None, {'travel_buffer': {'from_location_id': place, 'to_location_id': h.seed['locations'][1]}}),
           'together_apart': (None, {'together_apart': {'mode': 'apart', 'person_ids': people[:2]}}),
           'day_pairing_limit': (None, {'day_pairing_limit': {'first_where': tree(among('assignment_type_ids', kind)),
                                                              'second_start_time': '12:00', 'second_end_time': '24:00'}}),
           'companion_cover': (None, {'minimum_cover': {'when_person_ids': [people[0]]}}),
           'fair_share': (None, {'balance_goal': {'metric': 'duties'}})}
    left_out = {'handover_overlap', 'shift_order', 'weekend_shape'}  # they need settings that are not about who, where or when
    when = [{'weekdays': [0]}, {'weekdays': [5, 6], 'start_time': '08:00', 'end_time': '12:00'}, {'starts_on': str(MONDAY), 'ends_on': str(TUESDAY)},
            {'start_time': '18:00', 'end_time': '24:00', 'weekdays': [1, 2]}]
    where = [None, tree(among('service_ids', clinic)), tree(among('location_ids', place), among('service_ids', other)), on(TUESDAY)]
    who = [None, tree(among('person_ids', people[0])), tree(rank), tree({**rank, 'op': 'none'})]
    rules, count = [], Counter()
    for n, entry in enumerate(e for e in RULE_CATALOGUE_V2 if e['id'] not in left_out):
        numbers, settings = own.get(entry['id'], (None, {}))
        lines = [line(**{key: value for key, value in {'numbers': numbers or deepcopy(entry['default_line']['numbers']), 'settings': settings,
                         'who': who[(n + i) % 4], 'where': where[(n + 2 * i + i // 2) % 4], **when[i]}.items() if value}) for i in range(4)]
        rules.append(rule(h, entry['id'], *lines))
        count[entry['id']] += len(lines)
    rules.append(rule(h, 'workload_limit', line(**OFF, settings={'restriction': {'weekdays': [2]}}),
                      line(**OFF, who=who[1], settings={'restriction': {'start_time': '19:00', 'end_time': '22:00'}})))
    data = resolved(facts, *rules)
    assert len(count) >= 20 and sum(count.values()) >= 80
    answers = Counter()
    for person, day in product(people, WEEK):
        window = listed(data, person, day)
        assert window == checked(data, person, day), (person, day)
        answers.update({True: len(window), False: len(data['policies']) - len(window)})
    assert answers[True] > 150 and answers[False] > 1000  # neither answer wins by always being given


def test_a_line_no_session_of_the_day_can_meet_is_left_out(h):
    a, b = h.seed['people'][:2]
    first, second = h.seed['services'][:2]
    kind, second = h.seed['type'], str(uuid.uuid4())
    skill = clinic_skill(h, a)  # held at the first clinic only
    facts = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    facts['types'] = {**facts['types'], second: {**facts['types'][kind], 'id': second}}
    lines = {'here': limit(1, who=tree(among('capability_ids', skill)), where=tree(among('service_ids', first))),
             'not there': limit(2, who=tree(among('capability_ids', skill)), where=tree(among('service_ids', second))),
             'two duty types at once': limit(3, where=tree(among('assignment_type_ids', kind), among('assignment_type_ids', second))),
             'Sunday night': limit(4, weekdays=[6], start_time='22:00', end_time='24:00'),
             'last month': limit(5, starts_on='2026-09-01', ends_on='2026-10-01')}
    names = {source['id']: name for name, source in lines.items()}
    data = resolved(facts, rule(h, 'workload_limit', *lines.values()))
    assert {names[i] for i in listed(data, a, MONDAY)} == {'here'} and not listed(data, b, MONDAY)
    assert {names[i] for i in listed(data, a, SUNDAY)} == {'here', 'Sunday night'}
    assert all(listed(data, person, day) == checked(data, person, day) for person, day in product((a, b), WEEK))


@pytest.mark.parametrize('zone,monday', [('Pacific/Kiritimati', '2026-10-04T10:00:00+00:00'), ('Pacific/Pago_Pago', '2026-10-05T11:00:00+00:00')])
def test_the_day_is_the_department_s_own(h, facts, zone, monday):
    person = h.seed['people'][0]
    mondays, dated = limit(5, weekdays=[0]), limit(4, where=on(MONDAY))
    data = resolved({**facts, 'organisation': {**facts['organisation'], 'timezone': zone}}, rule(h, 'workload_limit', mondays, dated))
    assert bounds(data, MONDAY)[0] == datetime.fromisoformat(monday)
    assert listed(data, person, MONDAY) == {mondays['id'], dated['id']} == checked(data, person, MONDAY)
    assert not listed(data, person, SUNDAY) and not listed(data, person, TUESDAY)


def test_hours_that_the_clocks_skip_leave_the_day_readable(h, facts):
    person, spring = h.seed['people'][0], date(2027, 3, 28)
    sunday, monday = limit(5, weekdays=[6], start_time='01:30', end_time='05:00'), limit(4, weekdays=[0], start_time='01:30', end_time='05:00')
    data = resolved({**facts, 'organisation': {**facts['organisation'], 'timezone': 'Europe/London'}}, rule(h, 'workload_limit', sunday, monday))
    assert [listed(data, person, spring + timedelta(days=n)) for n in (-1, 0, 1)] == [set(), {sunday['id']}, {monday['id']}]


def test_many_clinics_in_one_line_stay_one_question(h, facts, monkeypatch):
    """Thirteen clinics that can share a session have thousands of combinations; a line only asks whether one is named."""
    from packages.domain import person_day
    a, department = h.seed['people'][0], h.seed['department_id']
    clinics, skill = [str(uuid.uuid4()) for _ in range(13)], str(uuid.uuid4())
    kind = h.seed['type']
    row = facts['services'][h.seed['services'][0]]
    facts['services'] = {**facts['services'], **{clinic: {**row, 'id': clinic} for clinic in clinics}}
    facts['types'] = {kind: {**facts['types'][kind], 'definition': {**facts['types'][kind]['definition'], 'allow_shared_services': True}}}
    source = limit(3, who=tree(among('capability_ids', skill)), where=tree(among('service_ids', *clinics)))
    facts['capabilities'] = {**facts['capabilities'], skill: {'id': skill, 'name': skill, 'active': True, 'department_id': department}}
    data, tried = resolved(facts, rule(h, 'workload_limit', source)), []
    ask = person_day.scope_applies
    monkeypatch.setattr(person_day, 'scope_applies', lambda *args: tried.append(1) or ask(*args))
    assert not listed(data, a, MONDAY) and len(tried) < 20


def test_a_line_with_too_many_kinds_of_session_is_named_not_guessed(h, facts, monkeypatch):
    """A line that cannot be settled is neither "holds" nor "does not hold"; the lines after it keep their answer."""
    from packages.domain import person_day
    a, clinic, other = h.seed['people'][0], *h.seed['services'][:2]
    never = limit(3, who=tree(among('capability_ids', str(uuid.uuid4()))), where=tree(among('service_ids', clinic)))
    easy, wrong_day = limit(2, where=tree(among('service_ids', other))), limit(1, weekdays=[1], where=tree(among('service_ids', clinic)))
    data = resolved(facts, rule(h, 'workload_limit', never, easy, wrong_day))
    by_line = {c['template_line']['id']: c for c in data['policies']}
    monkeypatch.setattr(person_day, 'MAX_SESSIONS', 1)

    def answer(source, budget):
        data['_quota_subject_context_budget'] = [budget]
        try:
            return holds_on_day(data, by_line[source['id']], a, *bounds(data, MONDAY))
        except ScopeContextLimit:
            return None
    assert answer(wrong_day, 0) is False  # needs no session: settled without the budget
    assert answer(easy, 0) is None and answer(easy, 9) in (True, None)
    monkeypatch.setattr(person_day, 'MAX_SESSIONS', 4096)
    assert answer(easy, 9) is True and answer(easy, 0) is None
    night = {'assignment_type_id': h.seed['type'], 'start': bounds(data, MONDAY)[0] + timedelta(hours=20), 'end': bounds(data, MONDAY)[1] + timedelta(hours=6)}
    data['_quota_subject_context_budget'] = [0]
    with pytest.raises(ScopeContextLimit):
        night_duty(data, by_line[easy['id']], a, [night])


def test_duties_over_midnight_give_the_answer_of_the_rota_check(h, facts):
    """Every kind of line against duties over midnight, a whole day long, over a month's end and over a leap day."""
    a, b = h.seed['people'][:2]
    clinic, place, zone = h.seed['services'][0], h.seed['locations'][0], ZoneInfo(facts['organisation']['timezone'])
    lines = [limit(n + 1, **when, **({'who': who} if who else {}), **({'where': where} if where else {}))
             for n, (when, who, where) in enumerate(product(
                 [{'weekdays': [4]}, {'weekdays': [3], 'start_time': '22:00', 'end_time': '24:00'}, {'start_time': '00:00', 'end_time': '03:00', 'weekdays': [0, 4]},
                  {'starts_on': '2026-10-09', 'ends_on': '2026-10-10'}, {'starts_on': '2026-11-01'}, {'starts_on': '2028-02-29', 'ends_on': '2028-03-01'}],
                 [None, tree(among('person_ids', a))], [None, tree(among('service_ids', clinic)), on(date(2026, 10, 8)), on(date(2026, 10, 9))]))]
    off = [line(**OFF, settings={'restriction': {'weekdays': [4], 'start_time': '00:00', 'end_time': '06:00'}})]
    data, count = resolved(facts, rule(h, 'workload_limit', *lines, *off)), Counter()
    for day, (start, hours) in product([date(2026, 10, 7), date(2026, 10, 8), date(2026, 10, 9), date(2026, 10, 31), date(2028, 2, 28), date(2028, 2, 29)],
                                       [(23, 3), (8, 24), (20, 4), (20, 10)]):
        begin = datetime(day.year, day.month, day.day, start, tzinfo=zone)
        end = begin + timedelta(hours=hours)
        duty = {**data['shifts'][0], 'id': f'{begin}', 'location_id': place, 'service_ids': [clinic], 'start': begin.isoformat(), 'end': end.isoformat()}
        nights = night_duties(data, [duty], day, *bounds(data, day))
        assert len(nights) == (end.date() > day and end != datetime(end.year, end.month, end.day, tzinfo=zone))
        for person, copy in product((a, b), data['policies']):
            check = policy_applies(data, copy, person, duty, begin, end) and (copy['kind'] != 'restriction' or any(
                True for _ in applicable_restriction_intervals(data, copy, person, duty, begin, end)))
            within, over = holds_on_day(data, copy, person, *bounds(data, day)), night_duty(data, copy, person, nights)
            assert within or over or not check, (day, start, copy['template_line'])
            assert over is None or check  # nothing beyond what that duty brings
            count['over midnight only'] += bool(over) and not within
    assert count['over midnight only'] > 40


def window(h, person, day, role='coordinator'):
    return {row['own_line']['id']: row for row in h.get(role, f'/api/policies/applies?person_id={person}&day={day}')['rules']}


def test_a_line_that_a_night_duty_reaches_says_until_when(h):
    person, thursday, friday = h.seed['people'][0], date(2026, 10, 8), date(2026, 10, 9)
    fridays, elsewhere = limit(5, weekdays=[4]), limit(4, weekdays=[4], where=tree(among('service_ids', h.seed['services'][1])))
    approve(h, propose(h, 'workload_limit', [fridays, elsewhere], catalogue_version=2)['record'])
    assert not {fridays['id'], elsewhere['id']} & set(window(h, person, thursday))  # no duty over midnight: nothing changes

    h.shift(h.workspace(), '2026-10-08T23:00:00+02:00', '2026-10-09T02:00:00+02:00', people=[])
    rows = window(h, person, thursday)
    assert elsewhere['id'] not in rows and rows[fridays['id']]['until'] == '2026-10-09T02:00:00+02:00'
    assert rows[fridays['id']]['why'].startswith('For a duty that runs until Fri 02:00. Line 1 of this rule')
    assert 'until' not in window(h, person, friday)[fridays['id']]
    assert fridays['id'] not in window(h, person, WEEK[3])

    # A draft that only its owner sees does not show through in somebody else's answer.
    assert fridays['id'] in window(h, person, thursday, 'approver')
    private = h.command('coordinator', 'workspace.create', {'name': 'Synthetic private draft', 'starts_on': '2026-10-18', 'ends_on': '2026-10-25',
                                                            'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    h.shift(private, '2026-10-22T23:00:00+02:00', '2026-10-23T02:00:00+02:00', people=[])
    assert fridays['id'] in window(h, person, date(2026, 10, 22)) and fridays['id'] not in window(h, person, date(2026, 10, 22), 'approver')


def test_usual_times_and_recurring_sessions_know_nights_without_a_rota(h):
    person, thursday = h.seed['people'][0], date(2027, 6, 3)
    fridays = limit(5, weekdays=[4])
    approve(h, propose(h, 'workload_limit', [fridays], catalogue_version=2)['record'])
    series = h.configure('recurring_series', {'name': 'Synthetic nights', 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
        'starts_on': '2027-06-01', 'ends_on': '2027-06-08', 'definition': {'timezone': 'Etc/GMT-2', 'anchor': '2027-06-01', 'service_ids': [h.seed['services'][0]],
        'days': [{'weekday': 3, 'start_time': '20:00', 'end_time': '06:00'}]}})['record']
    assert series['active'] and window(h, person, thursday)[fridays['id']]['until'] == '2027-06-04T06:00:00+02:00'
    assert fridays['id'] not in window(h, person, thursday + timedelta(days=7))  # the recurring session has ended

    kind = next(row for row in h.get('admin', '/api/catalogues')['assignment_types'] if row['id'] == h.seed['type'])
    h.configure('assignment_types', {'name': kind['name'], 'starts_on': kind['starts_on'], 'ends_on': kind['ends_on'],
                                       'definition': {**kind['definition'], 'default_timing': {'start_time': '21:00', 'end_time': '03:00'}}},
                target=kind['id'], revision=kind['revision'])
    assert window(h, person, thursday + timedelta(days=7))[fridays['id']]['until'] == '2027-06-11T03:00:00+02:00'

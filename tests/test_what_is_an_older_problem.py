"""One table: for each kind of mandatory problem and each way a published rota changes, whether the problem is older or new (#4952).

A problem is new unless all of this holds: the same rule and time; every number as good; nobody in it who comes new to the duty or
gets a new role, lead or supervisor there; no duty of it with another type, place or time than a part of the old one. Whoever is
away and is taken off a duty leaves nothing older behind: the duty is compared as it was planned. What a person's own duties add
up to is judged by its number, and a rest by its length while only the time of the same two duties changes; a role is no part of
either. The answers are written by hand."""
from copy import deepcopy
from datetime import timedelta

import pytest

from packages.domain.published_problems import compare_with_published, stops_change
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import CLINIC, ROOM, own_shifts, policy, snapshot, uid, with_places

OLDER, NEW, GONE = 'older', 'new', 'gone'
DAY, LATE, NIGHT = 'day', 'late', 'night'
SINCE = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
SKILL, OTHER_SKILL, SENIOR, JUNIOR, ROOM_2 = (uid(name) for name in ('a skill', 'another skill', 'senior', 'junior', 'room two'))
ROOM_3 = uid('room three')  # inside room two
ELSEWHERE = 9  # the number of the duty on another day, which no problem of the table touches


# What a change does: each step edits {(duty, person): their role there} and {duty: its other facts}.
def on(person, duty=0, **role):
    return lambda seats, duties: seats.__setitem__((duty, person), dict(role))


def off(person, duty=0):
    return lambda seats, duties: seats.pop((duty, person))


def role(person, duty=0, **values):
    return lambda seats, duties: seats[duty, person].update(values)


def moved(duty=0, **values):
    """`start` and `end` are hours later than before."""
    return lambda seats, duties: duties.setdefault(duty, {}).update(values)


class Kind:
    """A published rota with one problem `code`, and what each change makes of it."""

    def __init__(self, code, seats, ways, rule=None, duties=(), scope=None, away=(), data=None, issued=(), definition=None, beside=(), sound=False):
        self.code, self.seats, self.ways, self.rule, self.scope, self.away = code, {key: dict(role) for key, role in seats.items()}, ways, rule, scope, away
        self.duties, self.data, self.issued, self.definition = duties, data, issued, definition or {}
        self.sound = sound  # the published rota has nothing wrong, so only the change can cause it
        self.beside = beside  # duties of a neighbouring published rota: [day, kind, person]

    def build(self, away=(), on_leave=True):
        duties = [[0, DAY], *self.duties]
        duties += [[3, DAY]] * (ELSEWHERE + 1 - len(duties))
        data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 10, 'rules': [], 'placed': [], 'duties': duties, 'neighbours': [list(row) for row in self.beside],
                         'cover': {kind: [0, None] for kind in (DAY, LATE, NIGHT)}, 'leave': [[person, 0] for person in (*self.away, *away) if on_leave]})
        data['workspace'].update(ends_on='2027-07-12', base_publication_id=uid('publication'))
        data['person_rule_subjects'] = set(data['people'])
        room, rank = next(iter(data['locations'].values())), next(iter(data['categories'].values()))
        data['locations'].update({ROOM_2: {**room, 'id': ROOM_2, 'name': 'Synthetic room two'}, ROOM_3: {**room, 'id': ROOM_3, 'name': 'Synthetic room three', 'parent_id': ROOM_2}})
        data['categories'].update({ident: {**rank, 'id': ident, 'name': name} for ident, name in ((SENIOR, 'Senior'), (JUNIOR, 'Junior'))})
        data['capabilities'] = {ident: {'id': ident, 'name': 'Synthetic skill', **SINCE} for ident in (SKILL, OTHER_SKILL)}
        if self.rule:
            data['policies'] = [policy('the rule', self.rule, self.scope)]
        for row in [*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])]:
            for key, value in deepcopy(self.definition).items():
                if key == 'requirements':
                    row['definition'][key][0].update(value)
                else:
                    row['definition'][key] = value
        if self.data:
            self.data(data)
        if not on_leave:
            on_rotation(*self.away, *away)(data)
        return data

    def check(self, change, away=(), on_leave=True):
        """{the problem's answer: how many times} after this change, and the check itself."""
        data, seats, duties = self.build(away, on_leave), deepcopy(self.seats), {}
        for step in self.issued:
            step(seats, duties)
        published = self.rota(data, seats, duties)
        for step in change:
            step(seats, duties)
        after = self.rota(data, seats, duties)
        after.update(_published_sessions=own_shifts(published), _published_session_checks=set(data['focus_ids']), _staged_absences=())
        check = compare_with_published(after, evaluate(after, explain_findings=False, _skip_rounds=True))
        return check, [f for f in finding_observations(check) if f['code'] == self.code and f['severity'] == 'error']

    @staticmethod
    def rota(data, seats, duties):
        rota = with_places(data, {(uid(f'd{duty}'), uid(f'p{person}')) for duty, person in seats})
        rows = {row['id']: row for row in rota['shifts']}
        for duty, values in duties.items():
            row, values = rows[uid(f'd{duty}')], dict(values)
            for key in ('start', 'end'):
                if hours := values.pop(key, 0):
                    for part in (row, *row['participants']):
                        part[key] = (aware(part[key]) + timedelta(hours=hours)).isoformat()
            row.update(values)
        for (duty, person), values in seats.items():
            seat = next(p for p in rows[uid(f'd{duty}')]['participants'] if p['person_id'] == uid(f'p{person}'))
            for key, value in values.items():
                if key == 'under':
                    seat['supervisor_person_id'] = None if value is None else uid(f'p{value}')
                else:
                    seat[key] = value
        return rota


LEAD, TRAINEE = {'team_lead': True}, {'participation': 'trainee'}
OTHER_TYPE, OTHER_PLACE = {'assignment_type_id': uid(LATE)}, {'location_id': ROOM_2}


# Somebody whom rank and skill made a trainee or a supervisor, and the same place after a planner has saved it again: nobody chose
# a role, so none is stored any more, and they are on the duty what they were.
BY_RANK, SAVED = {'participation': 'trainee', 'source': 'auto_schedule'}, {'participation': 'staff', 'source': 'manual'}


def under(person):
    return {'participation': 'trainee', 'under': person}


def skilled(*people, skill=SKILL):
    def grant(data):
        data['grants'] += [{'id': uid(f'{skill}-{n}'), 'person_id': uid(f'p{n}'), 'capability_id': skill, 'department_id': data['department']['id'],
                            'service_id': None, 'location_id': None, 'assignment_type_id': None, **SINCE} for n in people]
    return grant


def both(*edits):
    return lambda data: [edit(data) for edit in edits]


def ranked(rank, *people):
    def edit(data):
        for row in data['memberships']:
            if row['person_id'] in {uid(f'p{n}') for n in people}:
                row['category_id'] = rank
    return edit


# Every session's problem: the change is elsewhere; the duty gets another type or place, begins later, or is cut shorter.
def moves(shorter=OLDER):
    return {'change elsewhere': ([on(8, ELSEWHERE)], OLDER), 'nothing changes': ([], OLDER),
            'another type': ([moved(**OTHER_TYPE)], NEW), 'another place': ([moved(**OTHER_PLACE)], NEW),
            'an hour later': ([moved(start=1, end=1)], NEW), 'an hour longer': ([moved(end=1)], NEW),
            'an hour shorter': ([moved(end=-1)], shorter)}


# Too few people: 0 and 1 are there, four are needed, 5 is as good as they are. `ab`: 0 was planned and is away.
def too_few(**values):
    return {**moves(), 'one more, still too few': ([on(5, **values)], OLDER), 'one for another': ([off(1), on(5, **values)], OLDER),
            'one taken off': ([off(1)], NEW), 'one of no use comes': ([on(7)], OLDER), 'one of no use for a good one': ([off(1), on(7)], NEW),
            'absent, stays': ([on(8, ELSEWHERE)], OLDER, 0), 'absent, taken off': ([off(0)], NEW, 0),
            'absent, one for them': ([off(0), on(5, **values)], OLDER, 0), 'absent, one of no use for them': ([off(0), on(7)], NEW, 0),
            'absent, one more and they stay': ([on(5, **values)], OLDER, 0)}


SUPERVISED = {'trainee_category_ids': [JUNIOR], 'capability_id': SKILL, 'trainees_per_supervisor': None, 'require_pairing': False}
TWO_SKILLS = [{'capability_id': ident, 'minimum': 2} for ident in (SKILL, OTHER_SKILL)]


def attached(data):
    data['mentorships'] = [{'id': uid('attachment'), 'person_id': uid('p1'), 'mentor_id': uid('p5'), 'strength': 'required', **SINCE}]


def closed(data):
    data['closures'] = [{'id': uid('closure'), 'location_id': row['id'], 'start': '2027-06-14T00:00:00+00:00', 'end': '2027-06-15T00:00:00+00:00'}
                        for row in data['locations'].values()]


def one_at_a_time(data):
    for row in data['locations'].values():
        row['capacity'] = 1


def one_pool(data):
    pool = uid('pool')
    data['resource_pools'] = {pool: {'id': pool, 'name': 'Synthetic pool', 'capacity': 1, 'location_id': None, **SINCE}}
    for row in [*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])]:
        row['definition']['resources'] = [{'resource_pool_id': pool, 'units': 1, 'from_minute': 0, 'to_minute': None}]


def only_for(*people):
    def edit(data):
        data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] in {uid(f'p{n}') for n in people}]
    return edit


def on_rotation(*people):
    def edit(data):
        data['rotations'] = [{'id': uid(f'rotation-{n}'), 'person_id': uid(f'p{n}'), 'rotation_type_id': None, 'department_available': False,
                              'starts_on': '2027-06-14', 'ends_on': '2027-06-15', 'active': True} for n in people]
    return edit


# A person who may not be on the duty: 0 is on it and may not; nor may 6, whom a change can bring.
MAY_NOT = {**moves(), 'another who may not': ([off(0), on(6)], NEW), 'another who may not, beside them': ([on(6)], NEW),
           'somebody free comes': ([on(5)], OLDER), 'they become the lead': ([role(0, **LEAD)], NEW),
           'they get another role': ([role(0, participation='observer')], NEW), 'they are taken off': ([off(0)], GONE)}
# A person's own duties: 0 has them, 5 takes them over. A role, a lead or another supervisor is no part of it.
OWN = {'change elsewhere': ([on(8, ELSEWHERE)], OLDER), 'nothing changes': ([], OLDER), 'they become the lead': ([role(0, 1, **LEAD)], OLDER),
       'they get another supervisor': ([role(0, 1, under=7)], OLDER)}
TAKEN_OVER = [off(0), on(5), off(0, 1), on(5, 1)]
WEEK = [[1, DAY], [2, DAY], [3, DAY], [4, NIGHT], [5, NIGHT]]
THREE = {(0, 0): {}, (1, 0): {}, (2, 0): {}}
BY_NUMBER = {**OWN, 'one duty for another as long': ([off(0, 2), on(0, 3)], OLDER), 'one duty more': ([on(0, 3)], NEW),
             'the same for another person': ([off(0), on(5), off(0, 1), on(5, 1), off(0, 2), on(5, 2)], NEW)}
A_RUN = {**OWN, 'one day less': ([off(0, 2)], OLDER), 'one day more': ([on(0, 3)], NEW), 'the run moves on a day': ([off(0), on(0, 3)], NEW),
         'the same for another person': ([off(0), on(5), off(0, 1), on(5, 1), off(0, 2), on(5, 2)], NEW)}
LEADS = {'kind': 'team_lead_requirement', 'minimum': 0, 'maximum': 1}
# 0 and 5 each have a duty the next morning in a rota of its own, published too. Duty 1, days later, is another one of 0's.
NEXT_DAY = [[1, DAY, 0], [1, DAY, 5]]
BESIDE_ANOTHER_ROTA = {
    'change elsewhere': ([on(8, ELSEWHERE)], OLDER), 'another duty of theirs is taken off': ([off(0, 1)], OLDER), 'another duty of theirs to somebody else': ([off(0, 1), on(5, 1)], OLDER),
    'they get a duty on another day': ([on(0, ELSEWHERE)], OLDER), 'they get a duty next to their other one': ([on(0, 2)], NEW), 'they become the lead': ([role(0, **LEAD)], OLDER), 'cut shorter': ([moved(end=-1)], OLDER),
    'ends an hour later': ([moved(end=1)], NEW), 'earlier, longer, still too short': ([moved(start=-1, end=-1)], OLDER), 'another type': ([moved(**OTHER_TYPE)], NEW),
    'another place': ([moved(**OTHER_PLACE)], NEW), 'to somebody with such a duty too': ([off(0), on(5)], NEW), 'to somebody without': ([off(0), on(8)], GONE)}

KINDS = {
    'people': Kind('COVERAGE_GAP', {(0, 0): {}, (0, 1): {}}, {**too_few(), 'one of no use comes': ([on(6)], OLDER), 'one of no use for a good one': ([off(1), on(6)], NEW),
                   'absent, one of no use for them': ([off(0), on(6)], NEW, 0)}, definition={'requirements': {'minimum': 4}}, data=only_for(*{*range(10)} - {6})),
    'people by a rule': Kind('SCOPED_COVERAGE_GAP', {(0, 0): {}, (0, 1): {}}, too_few(), {'kind': 'minimum_cover', 'minimum': 4}, scope={'category_ids': [SENIOR]},
                             data=ranked(SENIOR, 0, 1, 5)),
    'people because of one of them': Kind('SCOPED_COVERAGE_GAP', {(0, 0): {}, (0, 1): {}}, {
        **moves(), 'one more, still too few': ([on(5)], OLDER), 'one who needs nobody for another': ([off(1), on(5)], OLDER), 'another who needs them, for the one': ([off(0), on(6)], NEW),
        'another who needs them comes too': ([on(6)], NEW), 'the one who needs them goes': ([off(0)], GONE)},
        {'kind': 'minimum_cover', 'minimum': 4, 'when_person_ids': [uid('p0'), uid('p6')]}),
    'trainees beside a supervisor': Kind('SCOPED_COVERAGE_GAP', {(0, 0): {}, (0, 1): under(0), (0, 2): under(0), (0, 5): {}, (0, 3): under(5), (0, 4): under(5), (0, 7): under(5)}, {
        **moves(), 'somebody comes': ([on(8)], OLDER), 'another supervisor with too few': ([on(6), role(1, under=6)], NEW)},
        {'kind': 'minimum_cover', 'minimum': 3, 'companion_count': 'supervisor', 'when_conditions': {'conditions': [{'field': 'category_ids', 'values': [SENIOR]}]}},
        definition={'supervision': SUPERVISED}, data=both(skilled(0, 5, 6), ranked(SENIOR, 0, 5, 6))),
    'a skill': Kind('CAPABILITY_GAP', {(0, 0): {}, (0, 1): {}}, too_few(), definition={'requirements': {'capabilities': [{'capability_id': SKILL, 'minimum': 4}]}},
                    data=skilled(0, 1, 5)),
    'two skills, two people': Kind('DISTINCT_PERSON_GAP', {(0, 0): {}, (0, 1): {}}, too_few(), data=both(skilled(0, 1, 5), skilled(0, 1, 5, skill=OTHER_SKILL)),
                                   definition={'requirements': {'capabilities': TWO_SKILLS, 'distinct_capability_seats': True}}),
    'too few leads': Kind('LEAD_GAP', {(0, 0): LEAD, (0, 1): LEAD}, {**too_few(**LEAD), 'the lead given up': ([role(1, team_lead=False)], NEW),
                          'absent, the lead given up': ([role(0, team_lead=False)], NEW, 0), 'absent, the lead to another': ([role(0, team_lead=False), on(5, **LEAD)], OLDER, 0)},
                          {'kind': 'team_lead_requirement', 'minimum': 4}),
    'too many leads': Kind('LEAD_GAP', {(0, 0): LEAD, (0, 1): LEAD, (0, 2): LEAD, (0, 3): {}}, {**moves(), 'one lead less, still too many': ([role(2, team_lead=False)], OLDER),
                           'the lead to somebody there': ([role(2, team_lead=False), role(3, **LEAD)], NEW), 'a new lead for one of them': ([off(2), on(5, **LEAD)], NEW),
                           'one lead more': ([on(5, **LEAD)], NEW), 'somebody comes who does not lead': ([on(5)], OLDER)}, LEADS),
    'a lead who may not': Kind('LEAD_NOT_QUALIFIED', {(0, 0): LEAD, (0, 3): {}}, {**moves(), 'another who may not': ([role(0, team_lead=False), role(3, **LEAD)], NEW),
                               'somebody comes': ([on(5)], OLDER)}, definition={'lead': {'minimum': 0, 'maximum': None, 'capability_ids': [SKILL]}}),
    'too many people': Kind('MAXIMUM_PARTICIPANTS', {(0, 0): {}, (0, 1): {}, (0, 2): {}}, {**moves(), 'one less, still too many': ([off(2)], OLDER),
                            'somebody new for one of them': ([off(2), on(5)], NEW), 'one more': ([on(5)], NEW)}, definition={'requirements': {'maximum': 1}}),
    'too many by a rule': Kind('SCOPED_PARTICIPANT_LIMIT', {(0, 0): {}, (0, 1): {}, (0, 2): {}}, {**moves(), 'one less, still too many': ([off(2)], OLDER),
                               'somebody new for one of them': ([off(2), on(5)], NEW), 'one more': ([on(5)], NEW), 'one more the rule does not count': ([on(7)], OLDER)},
                               {'kind': 'maximum_participants', 'maximum': 1}, scope={'category_ids': [SENIOR]}, data=ranked(SENIOR, 0, 1, 2, 5)),
    'supervision': Kind('SUPERVISION_GAP', {(0, 0): {}, (0, 1): TRAINEE, (0, 2): TRAINEE, (0, 3): TRAINEE, (0, 4): {}}, {
        **moves(), 'one supervisor more, still too few': ([on(5)], OLDER), 'one supervisor for another': ([off(0), on(5)], OLDER), 'one trainee less': ([off(3)], OLDER),
        'one trainee for another': ([off(3), on(6, **TRAINEE)], NEW), 'one trainee more': ([on(6, **TRAINEE)], NEW), 'somebody there becomes a trainee': ([off(3), role(4, **TRAINEE)], NEW),
        'the supervisor taken off': ([off(0)], NEW), 'absent, the supervisor taken off': ([off(0)], NEW, 0), 'absent, the supervisor stays': ([on(8, ELSEWHERE)], OLDER, 0)},
        definition={'supervision': {**SUPERVISED, 'trainees_per_supervisor': 1}}, data=skilled(0, 5)),
    'supervision, the roles by rank': Kind('SUPERVISION_GAP', {(0, 0): {'participation': 'supervisor', 'source': 'auto_schedule'}, (0, 1): BY_RANK, (0, 2): BY_RANK, (0, 3): BY_RANK, (0, 4): {}}, {
        **moves(), 'saved again': ([role(n, **SAVED) for n in (0, 1, 2, 3)], OLDER), 'cut shorter, so all are saved again': ([moved(end=-1), *(role(n, **SAVED) for n in (0, 1, 2, 3))], OLDER),
        'a planner says what the rank says': ([role(1, participation='trainee', source='manual')], OLDER), 'a planner makes somebody else a trainee': ([off(3), role(4, participation='trainee', source='manual')], NEW),
        'one who supervises, for one more trainee by rank': ([off(0), on(6)], NEW), 'one of no use for the supervisor': ([off(0), on(7)], NEW), 'a trainee by rank for one who is none': ([off(4), on(6)], NEW),
        'a trainee by rank for a trainee by rank': ([off(3), on(6)], NEW), 'one supervisor by rank for another': ([off(0), on(5)], OLDER),
        'absent, the supervisor saved again': ([role(0, **SAVED)], OLDER, 0), 'absent, the supervisor taken off': ([off(0)], NEW, 0)},
        definition={'supervision': {**SUPERVISED, 'trainees_per_supervisor': 1}}, data=both(skilled(0, 5), ranked(JUNIOR, 1, 2, 3, 6))),
    'supervision that is there': Kind('SUPERVISION_GAP', {(0, 0): {'participation': 'supervisor', 'source': 'auto_schedule'}, (0, 1): BY_RANK, (0, 4): {}}, {
        'nothing changes': ([], GONE), 'saved again': ([role(n, **SAVED) for n in (0, 1)], GONE), 'one of no use for the supervisor': ([off(0), on(7)], NEW), 'a trainee by rank for the supervisor': ([off(0), on(6)], NEW),
        'a trainee by rank for one who is none': ([off(4), on(6)], NEW), 'one supervisor by rank for another': ([off(0), on(5)], GONE)},
        definition={'supervision': {**SUPERVISED, 'trainees_per_supervisor': 1}}, data=both(skilled(0, 5), ranked(JUNIOR, 1, 6)), sound=True),
    'supervision, a rank that ended': Kind('SUPERVISION_GAP', {(0, 0): {}, (0, 1): BY_RANK, (0, 2): BY_RANK, (0, 4): BY_RANK}, {
        **moves(), 'whoever it is no longer about is saved again': ([role(4, **SAVED)], OLDER), 'they are taken off': ([off(4)], OLDER), 'a planner keeps them a trainee': ([role(4, participation='trainee', source='manual')], NEW)},
        definition={'supervision': {**SUPERVISED, 'trainees_per_supervisor': 1}}, data=both(skilled(0, 5), ranked(JUNIOR, 1, 2))),
    'away, the role by rank': Kind('UNAVAILABLE', {(0, 0): {}, (0, 1): BY_RANK}, {
        'saved again': ([role(1, **SAVED)], OLDER), 'cut shorter, so all are saved again': ([moved(end=-1), role(1, **SAVED)], OLDER), 'a planner makes them a supervisor': ([role(1, participation='supervisor', source='manual')], NEW)},
        definition={'supervision': SUPERVISED}, data=both(skilled(0), ranked(JUNIOR, 1)), away=[1]),
    'the handover': Kind('HANDOVER_OVERLAP', {(0, 0): {}, (1, 1): {}}, {
        'change elsewhere': ([on(8, ELSEWHERE)], OLDER), 'one for another': ([off(0), on(5)], OLDER), 'one more': ([on(5)], OLDER), 'nobody hands over': ([off(0)], NEW),
        'half an hour shorter': ([moved(end=-.5)], NEW), 'half an hour longer, still too short': ([moved(end=.5)], NEW), 'long enough': ([moved(end=1)], GONE)},
        {'kind': 'handover_overlap', 'service_id': CLINIC, 'from_type_id': uid(DAY), 'from_start': '08:00', 'from_days_before': 0, 'to_type_id': uid(LATE), 'to_start': '14:00', 'minutes': 180},
        duties=[[0, LATE]]),
    'the handover of somebody away': Kind('HANDOVER_OVERLAP', {(0, 0): {}, (1, 1): {}}, {
        'change elsewhere': ([on(8, ELSEWHERE)], OLDER), 'taken off': ([off(0)], NEW), 'another for them': ([off(0), on(5)], GONE)},
        {'kind': 'handover_overlap', 'service_id': CLINIC, 'from_type_id': uid(DAY), 'from_start': '08:00', 'from_days_before': 0, 'to_type_id': uid(LATE), 'to_start': '14:00', 'minutes': 60},
        duties=[[0, LATE]], away=[0]),
    'a trainee without a supervisor': Kind('SUPERVISION_PAIRING', {(0, 0): {}, (0, 1): under(0), (0, 6): {}, (0, 5): {}}, {
        **moves(), 'another wrong supervisor': ([role(1, under=6)], NEW), 'none any more': ([role(1, under=None)], NEW), 'their supervisor taken off': ([off(0)], NEW),
        'their supervisor taken off, none named': ([off(0), role(1, under=None)], NEW), 'their supervisor becomes the lead': ([role(0, **LEAD)], NEW),
        'a right supervisor': ([role(1, under=5)], GONE), 'a second trainee with them': ([on(2, **under(0))], NEW), 'somebody comes': ([on(7)], OLDER)},
        definition={'supervision': {**SUPERVISED, 'require_pairing': True}}, data=skilled(5)),
    'a trainee whose supervisor is away': Kind('SUPERVISION_PAIRING', {(0, 0): {}, (0, 1): under(0), (0, 5): {}}, {
        **moves(), 'taken off, none named': ([off(0), role(1, under=None)], NEW), 'taken off, another named': ([off(0), role(1, under=5)], GONE), 'somebody comes': ([on(7)], OLDER)},
        definition={'supervision': {**SUPERVISED, 'require_pairing': True}}, data=skilled(0, 5), away=[0]),
    'a trainee beside the one they belong to': Kind('ATTACHMENT_PAIRING', {(0, 0): {}, (0, 1): under(0), (0, 4): {}, (0, 5): {}}, {
        **moves(), 'another wrong supervisor': ([role(1, under=4)], NEW), 'the right one': ([role(1, under=5)], GONE), 'somebody comes': ([on(7)], OLDER)},
        definition={'supervision': SUPERVISED}, data=both(skilled(0, 4, 5), attached)),
    'a supervisor with too many': Kind('SUPERVISOR_CAPACITY', {(0, 0): {}, (0, 5): {}, (0, 1): under(0), (0, 2): under(0), (0, 3): under(0), (0, 4): under(5)}, {
        **moves(), 'one trainee less, still too many': ([off(3)], OLDER), 'one trainee to another supervisor': ([role(3, under=None)], OLDER),
        'a new trainee for one of them': ([off(3), on(6, **under(0))], NEW), 'one trainee more': ([on(6, **under(0))], NEW), 'one there comes to them': ([off(3), role(4, under=0)], NEW)},
        definition={'supervision': {**SUPERVISED, 'trainees_per_supervisor': 1}}, data=skilled(0, 5)),
    'a supervisor with too many by a rule': Kind('SUPERVISOR_SCOPED_CAPACITY', {(0, 0): {}, (0, 5): {}, (0, 1): under(0), (0, 2): under(0), (0, 3): under(0), (0, 4): under(5)}, {
        **moves(), 'one trainee less, still too many': ([off(3)], OLDER), 'a new trainee for one of them': ([off(3), on(6, **under(0))], NEW),
        'one there comes to them': ([off(3), role(4, under=0)], NEW)}, {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1},
        definition={'supervision': SUPERVISED}, data=skilled(0, 5)),
    'a trainee the supervisor may not take': Kind('SUPERVISION_RANK', {(0, 0): {}, (0, 5): {}, (0, 1): under(0)}, {
        **moves(), 'another who may not': ([role(1, under=5)], NEW), 'a new trainee': ([off(1), on(2, **under(0))], NEW), 'somebody comes': ([on(7)], OLDER)},
        {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [SENIOR]}, definition={'supervision': SUPERVISED}, data=skilled(0, 5)),
    'a room too full': Kind('RESOURCE_CAPACITY', {(0, 0): {}, (1, 1): {}}, {
        'change elsewhere': ([on(8, ELSEWHERE)], OLDER), 'another type': ([moved(**OTHER_TYPE)], NEW), 'one for another': ([off(0), on(5)], OLDER), 'an hour later': ([moved(start=1, end=1)], NEW),
        'an hour shorter': ([moved(end=-1)], OLDER), 'the other one an hour later': ([moved(1, start=1, end=1)], NEW), 'a third duty comes in': ([moved(2, start=-8, end=-8)], NEW)},
        duties=[[0, DAY], [0, NIGHT]], data=one_at_a_time),
    'things for one duty only': Kind('POOLED_RESOURCE_CAPACITY', {(0, 0): {}, (1, 1): {}}, {
        'change elsewhere': ([on(8, ELSEWHERE)], OLDER), 'one for another': ([off(0), on(5)], OLDER), 'an hour later': ([moved(start=1, end=1)], NEW), 'another place': ([moved(**OTHER_PLACE)], NEW)},
        duties=[[0, DAY]], data=one_pool),
    'a closed place': Kind('LOCATION_CLOSED', {(0, 0): {}, (0, 1): {}}, {**moves(), 'somebody comes': ([on(5)], NEW), 'one for another': ([off(0), on(5)], NEW), 'one taken off': ([off(0)], OLDER)}, data=closed),
    'away': Kind('UNAVAILABLE', {(0, 0): {}}, MAY_NOT, away=[0, 6]),
    'on another rotation': Kind('EXTERNAL_ROTATION', {(0, 0): {}}, MAY_NOT, data=on_rotation(0, 6)),
    'not eligible': Kind('NOT_ELIGIBLE', {(0, 0): {}}, MAY_NOT, data=only_for(*{*range(10)} - {0, 6})),
    'restricted': Kind('RESTRICTION', {(0, 0): {}}, MAY_NOT, {'kind': 'restriction', 'weekdays': [0]}, scope={'category_ids': [JUNIOR]}, data=ranked(JUNIOR, 0, 6)),
    'rest': Kind('MIN_REST', {(0, 0): {}, (1, 0): {}}, {
        **OWN, 'later, longer, still too short': ([moved(1, start=1, end=1)], OLDER), 'only the end is later': ([moved(1, end=1)], OLDER), 'an hour less': ([moved(1, start=-1)], NEW),
        'later and in another place': ([moved(1, start=1, end=1, **OTHER_PLACE)], NEW), 'another type': ([moved(1, **OTHER_TYPE)], NEW), 'the first in another place': ([moved(**OTHER_PLACE)], NEW),
        'the first cut shorter': ([moved(end=-1)], OLDER), 'the same for another person': (TAKEN_OVER, NEW), 'the second is given to them': ([off(0, 1), on(5, 1), on(5)], NEW),
        'the same duties, another day between': ([on(0, 3)], OLDER)},
        {'kind': 'min_rest', 'hours': 20}, duties=[[1, DAY], [2, DAY], [5, DAY]]),
    'rest to a duty in another rota': Kind('MIN_REST', {(0, 0): {}, (1, 0): {}}, BESIDE_ANOTHER_ROTA, {'kind': 'min_rest', 'hours': 20}, duties=[[5, DAY], [6, DAY]], beside=NEXT_DAY),
    'a duty in another rota that may not follow': Kind('FORBIDDEN_TRANSITION', {(0, 0): {}, (1, 0): {}}, {
        **BESIDE_ANOTHER_ROTA, 'another type': ([moved(**OTHER_TYPE)], GONE), 'earlier, longer, still too short': ([moved(start=-1, end=-1)], NEW)},
        {'kind': 'forbidden_transition', 'from_type_ids': [uid(DAY)], 'to_type_ids': [uid(DAY)]}, duties=[[5, DAY], [6, DAY]], beside=NEXT_DAY),
    'the way between two places': Kind('TRAVEL_BUFFER', {(0, 0): {}, (1, 0): {}}, {
        **OWN, 'later, longer, still too short': ([moved(1, start=1, end=1)], OLDER), 'an hour less': ([moved(1, start=-1)], NEW), 'another type': ([moved(1, **OTHER_TYPE)], NEW),
        'the first of another type': ([moved(**OTHER_TYPE)], NEW), 'another room there': ([moved(1, location_id=ROOM_3)], NEW), 'the same for another person': (TAKEN_OVER, NEW)},
        {'kind': 'travel_buffer', 'minutes': 1200, 'from_location_id': ROOM, 'to_location_id': ROOM_2}, duties=[[1, DAY]], issued=[moved(1, **OTHER_PLACE)]),
    'two duties that may not follow': Kind('FORBIDDEN_TRANSITION', {(0, 0): {}, (1, 0): {}}, {
        **OWN, 'an hour later': ([moved(1, start=1, end=1)], NEW), 'another place': ([moved(1, **OTHER_PLACE)], NEW), 'cut shorter': ([moved(1, end=-1)], OLDER), 'the same for another person': (TAKEN_OVER, NEW)},
        {'kind': 'forbidden_transition', 'from_type_ids': [uid(DAY)], 'to_type_ids': [uid(DAY)]}, duties=[[1, DAY]]),
    'two duties at once': Kind('TIME_OVERLAP', {(0, 0): {}, (1, 0): {}}, {
        **OWN, 'an hour later': ([moved(start=1, end=1)], NEW), 'another place': ([moved(**OTHER_PLACE)], NEW), 'cut shorter': ([moved(end=-1)], OLDER), 'the same for another person': (TAKEN_OVER, NEW)},
        duties=[[0, LATE]]),
    'hours': Kind('MAX_HOURS', THREE, {**BY_NUMBER, 'one hour more': ([moved(2, end=1)], NEW), 'one hour less': ([moved(2, end=-1)], OLDER), 'as long at another time': ([moved(2, start=1, end=1)], OLDER)},
                  {'kind': 'max_hours', 'hours': 10, 'window': 'week'}, duties=WEEK),
    'duties': Kind('MAX_DUTIES', THREE, BY_NUMBER, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, duties=WEEK),
    'duties of one kind': Kind('MAX_DUTIES', {(4, 0): {}, (5, 0): {}, (0, 0): {}}, {'one of another kind more': ([on(0, 2)], OLDER), 'one of another kind for another': ([off(0), on(0, 2)], OLDER),
                               'one of this kind for another kind': ([off(0), on(0, 6)], NEW)}, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, scope={'assignment_type_id': uid(NIGHT)}, duties=[*WEEK, [2, NIGHT]]),
    'days in a row': Kind('CONSECUTIVE_DAYS', THREE, A_RUN, {'kind': 'max_consecutive_days', 'maximum': 1}, duties=WEEK),
    'duty days in a row': Kind('CONSECUTIVE_DUTY_DAYS', THREE, A_RUN, {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [uid(DAY)], 'maximum': 1}, duties=WEEK),
    'weekends in a row': Kind('CONSECUTIVE_WEEKENDS', {(1, 0): {}, (2, 0): {}}, {**OWN, 'one weekend more': ([on(0, 3)], NEW), 'the same for another person': ([off(0, 1), on(5, 1), off(0, 2), on(5, 2)], NEW)},
                              {'kind': 'max_consecutive_weekends', 'maximum': 1}, duties=[[5, DAY], [12, DAY], [19, DAY]]),
    'rest after a run': Kind('REST_AFTER_DUTY_RUN', {(0, 0): {}, (1, 0): {}}, {**OWN, 'an hour less': ([moved(1, start=-1)], NEW), 'the same for another person': (TAKEN_OVER, NEW)},
                             {'kind': 'rest_after_duty_run', 'assignment_type_ids': [uid(DAY)], 'run_days': 1, 'hours': 60}, duties=[[1, LATE]]),
}


ROWS = [(name, way, on_leave) for name, kind in KINDS.items() for way, (_, _, *away) in kind.ways.items()
        for on_leave in ((True, False) if (away or kind.away) and kind.code != 'UNAVAILABLE' else (True,))]


@pytest.mark.parametrize('name,way,on_leave', ROWS, ids=[f"{name}: {way}{'' if on_leave else ', on another rotation'}" for name, way, on_leave in ROWS])
def test_a_problem_is_older_only_where_all_of_it_is_shown(name, way, on_leave):
    """Whoever is away in a row is on leave that day, and once more on another rotation."""
    kind = KINDS[name]
    change, expected, *away = kind.ways[way]
    check, found = kind.check(change, away, on_leave)
    assert bool(kind.check([], away, on_leave)[1]) is not kind.sound, 'the published rota has this problem'
    marks = [bool(f.get('already_published')) for f in found]
    assert (GONE if not found else OLDER if all(marks) else NEW) == expected, found
    # The setting: with it on every one of them stops the change, with it off only what is new.
    for stops in (True, False):
        assert [stops_change({**check, 'older_problems_stop': stops}, f) for f in found] == [stops or not older for older in marks]

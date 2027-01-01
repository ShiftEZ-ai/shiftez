"""A colleague who already has the session is refused for that reason alone, and every problem a swap makes still stops it."""
from datetime import timedelta

import pytest

from apps.api import models as m
from .governance_support import assert_neutral_offer_error, identity, swap_automation, swap_refusal, transition
from .test_older_problems_stop import before_the_duties, store, switch_older_problems  # noqa: F401

MON, THU, FRI = '2026-10-05', '2026-10-08', '2026-10-09'
RECORDS = ['one hour', 'a reported absence', 'a weekly pattern', 'a rotation elsewhere']
KINDS = ['give', 'exchange']
SETTINGS = pytest.mark.parametrize('stops', [False, True], ids=['older problems pass', 'older problems stop'])
ALONE = 'This swap fails a required scheduling check. Ask the coordinator to arrange cover.'
NOT_FREE = {'code': 'COLLEAGUE_NOT_FREE', 'message': "Can't take this duty."}


def hours(day, start='08', end='12'):
    return f'{day}T{start}:00:00+02:00', f'{day}T{end}:00:00+02:00'


class Session:
    """Monday's session is held by the one who offers it and by a colleague. That colleague has Thursday too, a third person Friday."""

    def __init__(self, h, people=(0, 1), given_back=(1,), minimum=1, skill=None):
        self.h, self.people = h, h.seed['people']
        self.mine, self.colleague, self.third = self.people
        duty = h.configure('assignment_types', {'name': 'Clinic', 'starts_on': '2020-01-01', 'definition': {'purpose': 'staffed', 'requirements': [
            {'minimum': minimum, **({'capabilities': [{'capability_id': skill, 'minimum': 1}]} if skill else {})}]}})['record']['id']
        plain = h.configure('assignment_types', {'name': 'Office', 'starts_on': '2020-01-01', 'definition': {'purpose': 'staffed', 'requirements': [{'minimum': 1}]}})['record']['id']
        rota = h.shift(h.workspace('Synthetic rota'), *hours(MON), people=[self.people[n] for n in people], typ=duty)['workspace']
        rota = h.shift(rota, *hours(THU), people=[self.people[n] for n in given_back], typ=plain)['workspace']
        rota = h.shift(rota, *hours(FRI), people=[self.third], typ=plain)['workspace']
        swap_automation(h, prepare=False, publish=False)
        identity(h, 'colleague', ['staff'], self.colleague)
        identity(h, 'third', ['staff'], self.third)
        self.publication = h.publish(rota)['publication_id']
        rows = h.get('coordinator', '/api/publications/' + self.publication)['snapshot']['shifts']
        self.seats = {(row['start'][:10], p['person_id']): p['id'] for row in rows for p in row['participants']}
        self.offered = self.seats[MON, self.mine]

    def record(self, kind, person, day=MON):
        """Something recorded about this person after publication, over that day's session or a part of it."""
        h = self.h
        if kind == 'a weekly pattern':
            role = {self.mine: 'staff', self.colleague: 'colleague', self.third: 'third'}[person]
            row = h.command(role, 'availability_pattern.propose', {'person_id': person, 'weekdays': [0 if day == MON else 3], 'start_time': '08:00',
                                                                   'end_time': '12:00', 'starts_on': '2026-10-01'})['pattern']
            h.command('coordinator', 'availability_pattern.decide', {'decision': 'approve', 'reason': 'Synthetic pattern'}, row['id'], row['revision'])
        elif kind == 'a rotation elsewhere':
            dates = {'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}
            programme = h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']['id']
            h.configure('programme_memberships', {'person_id': person, 'programme_id': programme, **dates}, role='coordinator')
            cohort = h.configure('cohorts', {'name': 'Synthetic cohort', 'programme_id': programme, **dates})['record']['id']
            h.configure('rotations', {'person_id': person, 'cohort_id': cohort, 'service_id': h.seed['services'][0], 'starts_on': day,
                                      'ends_on': f'{day[:8]}{int(day[8:]) + 1:02}', 'department_available': False})
        else:
            start, end = hours(day, '09', '10') if kind == 'one hour' else hours(day, '00', '23')
            h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'protected_time' if kind == 'one hour' else 'actual_absence',
                                                             'start': start, 'end': end, 'private_reason': 'PRIVATE'})

    def options(self, kind):
        return self.h.get('staff', f'/api/swaps/options?assignment_id={self.offered}&kind={kind}')

    def row(self, reply, person):
        return next(row for row in reply['recipients'] if row['id'] == person)

    def offer(self, person, kind='give', status=200):
        return self.h.command('staff', 'swap.offer', {'publication_id': self.publication, 'assignment_id': self.offered, 'recipient_person_id': person, 'kind': kind,
            'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over'}, status=status)


def refused_colleague(row):
    return row['eligible'] is False and row['findings'] == [NOT_FREE] and row['message'] == NOT_FREE['message']


def refused_alone(row):
    return row['eligible'] is False and row['findings'] == [{'code': 'DUPLICATE_PARTICIPATION', 'message': ALONE}] and row['message'] == ALONE


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('record', RECORDS)
@pytest.mark.parametrize('nobody', [False, True], ids=['a third person can take it', 'nobody can take it'])
def test_a_colleague_already_on_the_session_is_refused_for_that_reason_alone(store, record, kind, nobody):
    """The whole reply stays as it was: their own row, the row of somebody who has nothing to do with it, and its sentence."""
    session = Session(store)
    if nobody:
        eligibility = next(row for row in store.snapshot(store.workspace('Look', base=session.publication))['eligibilities']
                           if row['person_id'] == session.third and row['service_id'] == store.seed['services'][0])
        store.command('credentialer', 'eligibility.end', {'ends_on': '2026-10-01', 'reason': 'Synthetic end'}, eligibility['id'], eligibility['revision'])
    before = session.options(kind)
    assert refused_colleague(session.row(before, session.colleague))
    assert session.row(before, session.third)['eligible'] is not nobody and bool(before['no_eligible_recipients_reason']) is nobody
    session.record(record, session.colleague)
    assert session.options(kind) == before
    refused = session.offer(session.colleague, kind, status=422)['error']
    assert refused['message'] == NOT_FREE['message'] and refused['details']['findings'] == [NOT_FREE]


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('record', RECORDS)
def test_the_reason_stays_the_same_where_older_problems_stop_a_change(store, record, kind):
    session = Session(store)
    switch_older_problems(store, True)
    session.record(record, session.colleague)
    assert refused_colleague(session.row(session.options(kind), session.colleague))


@pytest.mark.parametrize('record', RECORDS)
def test_who_offers_already_stands_on_the_only_duty_that_could_be_given_back(store, record):
    """Thursday's duty is held by both, so the colleague cannot give it back; what is recorded of them changes nothing in the reply."""
    session = Session(store, people=(0,), given_back=(0, 1))
    before = session.options('exchange')
    assert refused_colleague(session.row(before, session.colleague))
    assert refused_alone(swap_refusal(store, session.publication, session.offered, session.colleague))
    session.record(record, session.colleague, THU)
    assert session.options('exchange') == before


@SETTINGS
@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('record', RECORDS)
def test_a_colleague_who_is_not_free_and_not_on_the_session_is_still_refused(store, record, kind, stops):
    session = Session(store, people=(0, 2))
    switch_older_problems(store, stops)
    assert session.row(session.options(kind), session.colleague)['eligible'] is True
    session.record(record, session.colleague)
    row = session.row(session.options(kind), session.colleague)
    assert refused_colleague(row) and 'PRIVATE' not in str(row)
    assert_neutral_offer_error(session.offer(session.colleague, kind, status=422)['error'])


@pytest.mark.parametrize('record', RECORDS)
def test_the_planner_goes_on_reading_what_is_wrong_with_the_session(store, record):
    session = Session(store)
    session.record(record, session.colleague)
    found = store.get('coordinator', f'/api/publications/{session.publication}/coverage')['evaluation']['findings']
    assert session.colleague in {f['person_id'] for f in found if f['code'] in ('UNAVAILABLE', 'EXTERNAL_ROTATION') and f['severity'] == 'error'}


class Skilled:
    """The session needs a skill that the two of the swap have and the third person on it has not. The third person is away: an older
    problem. Then the colleague's skill ends, so that the session would lack it: a new one, that the swap makes."""

    def __init__(self, h, older):
        self.h = h
        self.skill = h.configure('capabilities', {'name': 'Synthetic skill', 'starts_on': '2020-01-01'})['record']['id']
        self.grants = [h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': self.skill, 'starts_on': '2020-01-01',
                                                                  'evidence': 'Synthetic certificate'})['record'] for person in h.seed['people'][:2]]
        self.session = Session(h, people=(0, 2), minimum=2 if older else 1, skill=self.skill)
        if older:
            self.session.record('a reported absence', self.session.third)

    def ends(self):
        self.h.command('credentialer', 'grant.revoke', {'ends_on': '2026-10-01', 'reason': 'Synthetic end'}, self.grants[1]['id'], self.grants[1]['revision'])


@pytest.mark.parametrize('older', [False, True], ids=['alone', 'beside an older problem'])
@pytest.mark.parametrize('step', ['options', 'offer', 'confirm', 'prepare', 'submit', 'publish'])
def test_a_problem_that_the_swap_makes_stops_it_at_every_step(store, step, older):
    h, duty = store, Skilled(store, older)
    session = duty.session
    gap = 'This swap would leave a duty without the required skills.'

    def names_the_gap(reply):
        return gap in str(reply['error']) or 'CAPABILITY_GAP' in str(reply['error'])
    if step == 'options':
        assert session.row(session.options('give'), session.colleague)['eligible'] is True
        duty.ends()
        row = session.row(session.options('give'), session.colleague)
        assert refused_colleague(row)
        return
    if step == 'offer':
        duty.ends()
        refused = session.offer(session.colleague, status=422)['error']
        assert refused['message'] == NOT_FREE['message'] and refused['details']['findings'] == [NOT_FREE]
        return
    row = transition(h, session.offer(session.colleague)['swap'], 'accept', 'colleague')['swap']
    if step == 'confirm':
        duty.ends()
        refused = transition(h, row, 'confirm', status=422)['error']
        assert refused['message'] == NOT_FREE['message'] and refused['details']['findings'] == [NOT_FREE]
        return
    row = transition(h, row, 'confirm')['swap']
    if step == 'prepare':
        duty.ends()
        assert names_the_gap(transition(h, row, 'prepare', 'coordinator', status=422))
        return
    change = transition(h, row, 'prepare', 'coordinator')['workspace']
    if step == 'submit':
        duty.ends()
        assert names_the_gap(h.lifecycle(h.detail(change)['workspace'], 'submit', status=422))
        return
    approved = h.lifecycle(h.lifecycle(change, 'submit')['workspace'], 'approve', 'approver')['workspace']
    duty.ends()
    assert names_the_gap(h.lifecycle(approved, 'publish', status=422))


def test_an_agreed_swap_beside_an_older_problem_goes_through_every_step(store):
    """The counterpart: the same rota with the same person away, and nothing new."""
    h, session = store, Skilled(store, True).session
    row = transition(h, session.offer(session.colleague)['swap'], 'accept', 'colleague')['swap']
    change = transition(h, transition(h, row, 'confirm')['swap'], 'prepare', 'coordinator')['workspace']
    approved = h.lifecycle(h.lifecycle(change, 'submit')['workspace'], 'approve', 'approver')['workspace']
    assert 'publication_id' in h.lifecycle(approved, 'publish')

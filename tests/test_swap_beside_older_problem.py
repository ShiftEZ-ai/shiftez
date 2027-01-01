"""A swap beside a problem it does not touch: a third person got leave for their own duty at the same time (#4952)."""
from datetime import timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from packages.domain.validation import finding_observations
from .governance_support import identity, swap_automation, transition
from .test_older_problems_stop import OK, before_the_duties, store, switch_older_problems  # noqa: F401

DAY = '2026-10-05T{}:00:00+02:00'.format


@pytest.fixture(autouse=True)
def read_both_ways(monkeypatch):
    """What a session lacks is read once for all colleagues: each time it is, reading everything for this one says the same."""
    marked, seen = swaps.Eligibility.marked, []

    def both(self, errors, trial, shifts, focus, sessions, whole):
        found = marked(self, errors, trial, shifts, focus, sessions, whole)
        if not whole:
            seen.append(found)
            assert found == marked(self, errors, trial, shifts, focus, sessions, True)
        return found
    monkeypatch.setattr(swaps.Eligibility, 'marked', both)
    return seen


class Beside:
    """Monday 8 to 12 is offered. A third person works 9 to 13 elsewhere, or `together` on it, and got leave after publication. The
    colleague's own duty is on Thursday, or at `skilled` and asks for a skill that only they have; then the offered one needs two."""

    def __init__(self, h, together=False, skilled=None):
        self.h = h
        self.mine, self.colleague, self.third = h.seed['people']
        duty = h.configure('assignment_types', {'name': 'Clinic', 'starts_on': '2020-01-01', 'definition': {
            'purpose': 'staffed', 'requirements': [{'minimum': 2 if skilled else 0}]}})['record']['id']
        given = duty
        if skilled:
            skill = h.configure('capabilities', {'name': 'Synthetic skill', 'starts_on': '2020-01-01'})['record']['id']
            h.command('credentialer', 'grant.create', {'person_id': self.colleague, 'capability_id': skill, 'starts_on': '2020-01-01', 'evidence': 'Synthetic certificate'})
            given = h.configure('assignment_types', {'name': 'Skilled clinic', 'starts_on': '2020-01-01', 'definition': {'purpose': 'staffed', 'requirements': [
                {'minimum': 1, 'capabilities': [{'capability_id': skill, 'minimum': 1}]}]}})['record']['id']
        rota = h.shift(h.workspace('Synthetic rota'), DAY('08'), DAY('12'), people=[self.mine, *([self.third] if together else [])], typ=duty)['workspace']
        if not together:
            rota = h.shift(rota, DAY('09'), DAY('13'), people=[self.third], typ=duty, location=1)['workspace']
        rota = h.shift(rota, *(skilled or ('2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00')), people=[self.colleague], typ=given)['workspace']
        swap_automation(h, prepare=False, publish=False)
        identity(h, 'colleague', ['staff'], self.colleague)
        self.publication = h.publish(rota)['publication_id']
        rows = sorted(h.get('coordinator', '/api/publications/' + self.publication)['snapshot']['shifts'], key=lambda row: row['start'])
        self.offered, self.given_back = (next(p['id'] for row in rows for p in row['participants'] if p['person_id'] == person) for person in (self.mine, self.colleague))

    def leave(self, person):
        self.h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'start': DAY('00'),
                                                              'end': DAY('23'), 'private_reason': 'PRIVATE LEAVE'})

    def options(self, role='staff', kind='give'):
        return self.h.get(role, f'/api/swaps/options?assignment_id={self.offered}&kind={kind}')

    def offer(self, kind='give', status=OK):
        return self.h.command('staff', 'swap.offer', {'publication_id': self.publication, 'assignment_id': self.offered,
            'recipient_person_id': self.colleague, 'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over',
            'kind': kind}, status=status)


@pytest.mark.parametrize('kind', ['give', 'exchange'])
def test_a_third_persons_leave_never_stands_in_the_way(store, kind, read_both_ways):
    swap = Beside(store)
    swap.leave(swap.third)
    assert 'not free' not in str(swap.options(kind=kind))
    assert any(finding.get('already_published') for found in read_both_ways for finding in found)
    row = swap.offer(kind, status=200)['swap']
    row = (transition(store, row, 'accept', 'colleague') if kind == 'give' else
           transition(store, row, 'counteroffer', 'colleague', {'assignment_id': swap.given_back, 'reason': 'This one instead'}))['swap']
    row = transition(store, row, 'confirm')['swap']
    sent = store.lifecycle(transition(store, row, 'prepare', 'coordinator')['workspace'], 'submit')['workspace']
    approved = store.lifecycle(sent, 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


@pytest.mark.parametrize('stops', [False, True])
def test_the_leave_of_the_one_who_would_take_the_duty_still_counts(store, stops):
    swap = Beside(store)
    switch_older_problems(store, stops)
    swap.leave(swap.colleague)
    refused = swap.offer()['error']
    assert refused['code'] == 'SWAP_INELIGIBLE' and 'wait until' not in str(refused) and 'PRIVATE' not in str(refused)


def test_with_the_setting_on_staff_read_one_neutral_sentence(store):
    swap = Beside(store)
    switch_older_problems(store, True)
    swap.leave(swap.third)
    refused = swap.offer()['error']
    sentence = swaps.COLLEAGUE_NOT_FREE_MESSAGE
    assert refused['message'] == sentence and [f['message'] for f in refused['details']['findings']] == [sentence]
    seen = str(swap.options())
    assert sentence in seen and not any(word in seen for word in ('not free', 'unavailable', 'PRIVATE'))


def test_with_the_setting_on_the_agreed_swap_waits_and_only_the_coordinator_reads_why(store):
    swap = Beside(store)
    row = swap.offer(status=200)['swap']
    row = transition(store, row, 'accept', 'colleague')['swap']
    switch_older_problems(store, True)
    swap.leave(swap.third)
    refused = transition(store, row, 'confirm', status=422)['error']
    assert [f['message'] for f in refused['details']['findings']] == ['Swaps wait until the rota has been corrected.']
    # What the check itself knows, as a reader of the whole rota gets it.
    with transaction(store.app.state.engine) as db:
        found = swaps.Eligibility(db, db.get(m.Publication, swap.publication)).pair(swap.offered, None, recipient_id=swap.colleague)['findings']
    assert {f['code'] for f in found} == {'SWAP_WAITS'} and all('Clinic Mon 05 Oct 09:00' in f['message'] for f in found)


@pytest.mark.parametrize('day', ['2026-10-05', '2026-10-06'], ids=['the same day', 'the day after'])
def test_a_new_problem_of_a_duty_that_the_older_one_does_not_name_is_still_found(store, day, read_both_ways):
    """The offered duty lacks a person because somebody else on it is away. The duty given back would lack its skill: that is new."""
    swap = Beside(store, together=True, skilled=(f'{day}T13:00:00+02:00', f'{day}T17:00:00+02:00'))
    swap.leave(swap.third)
    sentence = swaps.COLLEAGUE_NOT_FREE_MESSAGE
    colleague = next(row for row in swap.options(kind='exchange')['recipients'] if row['id'] == swap.colleague)
    assert colleague['eligible'] is False and [f['message'] for f in colleague['findings']] == [sentence]
    assert [f['message'] for f in swap.offer('exchange', status=422)['error']['details']['findings']] == [sentence]
    # The gap of the offered duty, shown with the absence, is older; that of the other one is not.
    marks = {(row['code'], bool(f.get('already_published'))) for found in read_both_ways for f in found for row in finding_observations({'findings': [f]})}
    assert {('UNAVAILABLE', True), ('COVERAGE_GAP', True), ('CAPABILITY_GAP', False)} <= marks and ('CAPABILITY_GAP', True) not in marks
    # Given away, the duty with the skill stays with the colleague, and nothing new is left.
    assert next(row for row in swap.options(kind='give')['recipients'] if row['id'] == swap.colleague)['eligible'] is True


def test_open_offer_single_colleague_hides_swap_waits_for_staff_and_keeps_it_for_planners(store):
    swap = Beside(store)
    switch_older_problems(store, True)
    swap.leave(swap.third)
    payload = {'publication_id': swap.publication, 'assignment_id': swap.offered, 'recipient_person_id': None,
               'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic open offer', 'kind': 'give'}
    staff_refused = store.command('staff', 'swap.offer', payload, status=422)['error']
    assert staff_refused['code'] == 'SWAP_NO_RECIPIENTS'
    assert staff_refused['message'] == 'Nobody can take this duty — ask your coordinator.'
    assert swaps.SWAP_WAITS_MESSAGE not in staff_refused['message']
    for role in ('coordinator', 'approver'):
        identity(store, 'also_' + role, ['staff', role], swap.mine)
        exact = store.command('also_' + role, 'swap.offer', payload, status=422)['error']
        assert exact['code'] == 'SWAP_NO_RECIPIENTS'
        assert exact['message'] == 'Nobody can take this duty — ask your coordinator. ' + swaps.SWAP_WAITS_MESSAGE
    # Making the single colleague unavailable produces the exact same staff answer (no availability oracle).
    swap.leave(swap.colleague)
    away_refused = store.command('staff', 'swap.offer', payload, status=422)['error']
    assert away_refused['code'] == 'SWAP_NO_RECIPIENTS'
    assert away_refused['message'] == staff_refused['message']

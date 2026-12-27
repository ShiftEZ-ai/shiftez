"""A swap beside a problem it does not touch: a third person got leave for their own duty at the same time (#4952)."""
from datetime import timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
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
    """Monday 8 to 12 is offered. A third person works 9 to 13 elsewhere, or `together` on it, and got leave after publication."""

    def __init__(self, h, together=False):
        self.h = h
        self.mine, self.colleague, self.third = h.seed['people']
        duty = h.configure('assignment_types', {'name': 'Clinic', 'starts_on': '2020-01-01', 'definition': {
            'purpose': 'staffed', 'requirements': [{'minimum': 0}]}})['record']['id']
        rota = h.shift(h.workspace('Synthetic rota'), DAY('08'), DAY('12'), people=[self.mine, *([self.third] if together else [])], typ=duty)['workspace']
        if not together:
            rota = h.shift(rota, DAY('09'), DAY('13'), people=[self.third], typ=duty, location=1)['workspace']
        rota = h.shift(rota, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[self.colleague], typ=duty)['workspace']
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
    sentence = 'Swaps wait until the rota has been corrected.'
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

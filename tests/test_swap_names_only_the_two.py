"""A swap's refusal names only what concerns the two colleagues, and what they agreed holds for the change as it is made (#4952)."""
from datetime import timedelta

import pytest

from apps.api import models as m
from .governance_support import identity, swap_automation, transition
from .test_amendment_supervision import OLD, OTHER, Published
from .test_older_problems_stop import before_the_duties, store, switch_older_problems  # noqa: F401
from .test_swap_beside_older_problem import Beside, read_both_ways  # noqa: F401

NOT_ELIGIBLE, NOT_FREE = 'The person taking this duty is not eligible for', "Can't take this duty."


@pytest.mark.parametrize('stops', [False, True], ids=['older problems pass', 'older problems stop'])
@pytest.mark.parametrize('kind', ['give', 'exchange'])
def test_a_third_persons_absence_is_no_reason_about_the_colleague(store, kind, stops):
    """The colleague is free and may not work there; somebody else on that duty is away."""
    swap = Beside(store, together=True)
    switch_older_problems(store, stops)
    swap.leave(swap.third)
    eligibility = next(row for row in store.snapshot(store.workspace('Look', base=swap.publication))['eligibilities']
                       if row['person_id'] == swap.colleague and row['service_id'] == store.seed['services'][0])
    store.command('credentialer', 'eligibility.end', {'ends_on': '2026-10-01', 'reason': 'Synthetic end'}, eligibility['id'], eligibility['revision'])
    refused = swap.offer(kind, status=422)['error']
    assert refused['message'] == NOT_FREE and 'SWAP_WAITS' not in str(refused)
    row = next(row for row in swap.options(kind=kind)['recipients'] if row['id'] == swap.colleague)
    assert row['message'] == NOT_FREE and 'SWAP_WAITS' not in str(row)
    # A coordinator reading the same options sees the colleague's own eligibility finding, never the third person's absence.
    identity(store, 'coordinator_staff', ['staff', 'coordinator'], store.seed['people'][0])
    exact = next(r for r in store.get('coordinator_staff', f'/api/swaps/options?assignment_id={swap.offered}&kind={kind}')['recipients']
                 if r['id'] == swap.colleague)
    assert exact['message'].startswith(NOT_ELIGIBLE) and 'SWAP_WAITS' not in str(exact)
    # Their own absence is one about them, and staff still read the one neutral answer.
    swap.leave(swap.colleague)
    assert NOT_FREE in str(swap.offer(kind, status=422)['error'])


@pytest.mark.parametrize('kind', ['give', 'exchange'])
def test_an_agreed_swap_of_a_duty_type_that_asks_for_supervision_since_publication_goes_out(store, kind):
    """Whoever comes is a trainee there by today's rules, in what the two agreed as in the change that is made of it."""
    ward, h = Published(store), store
    new, giver = {'starts_on': '2020-01-01'}, ward.clinicians[0]
    ward.duty = h.configure('assignment_types', {**new, 'name': 'Ward round', 'definition': ward.definition()})['record']
    rota = h.shift(h.workspace('Issued rota'), *OLD, people=[giver, ward.lead], typ=ward.duty['id'])['workspace']
    rota = h.shift(rota, *OTHER, people=[ward.trainee])['workspace']
    ward.publication = h.publish(rota)['publication_id']
    ward.change(ward.definition([ward.rank]))
    swap_automation(h, prepare=False, publish=False)
    identity(h, 'giver', ['staff'], giver)
    seats = {p['person_id']: p['id'] for row in h.get('coordinator', '/api/publications/' + ward.publication)['snapshot']['shifts'] for p in row['participants']}
    row = h.command('giver', 'swap.offer', {'publication_id': ward.publication, 'assignment_id': seats[giver], 'recipient_person_id': ward.trainee, 'kind': kind,
                                            'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over'})['swap']
    row = (transition(h, row, 'accept') if kind == 'give' else transition(h, row, 'counteroffer', 'staff', {'assignment_id': seats[ward.trainee], 'reason': 'This one instead'}))['swap']
    row = transition(h, row, 'confirm', 'giver')['swap']
    made = transition(h, row, 'prepare', 'coordinator')['workspace']
    assert {p['person_id']: p['participation'] for p in h.detail(made)['shifts'][0]['participants']}[ward.trainee] == 'trainee'
    approved = h.lifecycle(h.lifecycle(made, 'submit')['workspace'], 'approve', 'approver')['workspace']
    assert 'publication_id' in h.lifecycle(approved, 'publish')

"""A change that takes away who supervises a trainee has made that problem, also when the supervisor was away before it (#4952)."""
from datetime import timedelta

import pytest

from apps.api import models as m
from apps.api.services import swaps
from .governance_support import identity, swap_automation, transition
from .test_older_problems_stop import before_the_duties, store, switch_older_problems  # noqa: F401
from .test_published_replace_hands_over import colleague
from .test_reason_stays_with_its_person import FIRST, send
from .test_published_supervision_notice import with_a_trainee
from .test_published_supervisor_for_who_stays import absent, pairing, seat, supervise

OK = (200, 409, 422)


class Away:
    """A trainee whose supervisor was recorded as away after publication: the published rota lacks a supervisor by then."""

    def __init__(self, h, older_stops):
        self.h = h
        self.older_stops = older_stops
        self.supervisor, self.trainee, self.here, self.publication, self.duty = with_a_trainee(h, needed=True)
        h.command('coordinator', 'availability.record', {'person_id': self.supervisor, 'kind': 'recorded_leave',
                                                         'start': FIRST[0], 'end': FIRST[1], 'private_reason': 'PRIVATE LEAVE'})
        switch_older_problems(h, older_stops)

    def change(self, after=None, status=200, **values):
        return self.h.command('coordinator', 'publication.change', {'shift_id': self.duty['id'], 'reason': 'Change of plan', **values},
                              target=self.publication, revision=after['workspace']['revision'] if after else None, status=status)

    def sent(self, changed):
        reply = self.h.command('coordinator', 'publication.changes.submit', {'reason': 'Review it'}, target=self.publication,
                               revision=changed['workspace']['revision'], status=OK)
        return 'error' not in reply

    def drafted(self, *people):
        """The duty with these people in an amendment draft, sent for review."""
        draft = self.h.workspace('Synthetic amendment', base=self.publication)
        row, = self.h.detail(draft)['shifts']
        saved = self.h.command('coordinator', 'shift.update', {
            **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
            'workspace_id': draft['id'], 'shift_id': row['id'], 'override_reason': 'Change of plan',
            'participants': [{'start': row['start'], 'end': row['end'], **person} for person in people]}, revision=draft['revision'], status=OK)
        if 'error' in saved:
            return saved
        return self.h.command('coordinator', 'workspace.submit', {'reason': 'Review the change'}, draft['id'], saved['workspace']['revision'], status=OK)


@pytest.fixture(params=[False, True], ids=['older problems pass', 'older problems stop'])
def away(request, store):  # noqa: F811
    return Away(store, request.param)


@pytest.mark.parametrize('how', ['absence', 'replace'])
def test_in_the_list_it_stops_and_the_question_is_asked(away, how):
    if how == 'absence':
        # Under Setting 2 = True (default), an uncovered absence still records the mandatory supervision error,
        # surfaces it first as an absence open point, and requires explicit per-point confirmation.
        changed = absent(away.h, away.publication, away.duty, away.supervisor)
        assert pairing(changed['validation']['findings']) == [(away.trainee, 'error')]
        assert any(p['point_kind'] == 'supervision' and p['person_id'] == away.trainee
                   for p in changed['absence_open_points'])
        # Under Setting 2 = False, the same absence stops submission directly until a supervisor is named.
        switch_older_problems(away.h, away.older_stops, absence_can_publish_uncovered=False)
        pending = away.h.get('coordinator', f'/api/publications/{away.publication}/pending-changes')
        changed = {**changed, 'change': pending['changes'][0]}
    else:
        step = {'kind': 'replace', 'assignment_id': seat(away.duty, away.supervisor),
                'person_id': colleague(away.h, 'Fictional newcomer', supervises=False)}
        asked = away.change(**step, status=422)['error']
        assert asked['code'] == 'HANDOVER_REQUIRED' and asked['details']['trainee_person_ids'] == [away.trainee]
        changed = away.change(**step, handover={'team_lead_person_id': None, 'supervisors': [
            {'trainee_person_id': away.trainee, 'supervisor_person_id': None}]})
    assert pairing(changed['change']['must_fix']) == [(away.trainee, 'error')]
    refused = send(away.h, away.publication, changed, status=422)['error']
    assert pairing(refused['details']['findings']) == [(away.trainee, 'error')]
    # Somebody who is there can still be named, and then the changes go.
    named = supervise(away.h, away.publication, away.duty, away.trainee, away.here, after=changed)
    assert not pairing(named['validation']['findings']) and away.sent(named)


def test_in_the_list_absence_confirms_open_supervision_when_setting_2_is_on(away):
    """Under default Setting 2 = True, sending an absence that leaves a trainee unpaired passes only with explicit
    per-point confirmation bound to the exact supervision open-point evidence."""
    changed = absent(away.h, away.publication, away.duty, away.supervisor)
    sent = send(away.h, away.publication, changed)
    ws, items = sent['workspace'], sent['review_items']
    assert any(i['kind'] == 'absence_open_point' and i['source']['point_kind'] == 'supervision'
               and i['source']['person_id'] == away.trainee for i in items)
    assert away.h.command('approver', 'workspace.approve', {'reason': 'Missing'}, ws['id'], ws['revision'],
                          status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
    approved = away.h.command('approver', 'workspace.approve', {
        'reason': 'Confirmed supervision gap',
        'decisions': [{'item_id': i['id'], 'kind': 'absence_open_point', 'accept': True,
                       'evidence_hash': i['source']['evidence_hash']} for i in items],
    }, ws['id'], ws['revision'])
    assert approved['workspace']['status'] == 'approved'


def test_in_an_amendment_draft_it_stops(away):
    reply = away.drafted({'person_id': away.here, 'participation': 'supervisor'}, {'person_id': away.trainee, 'participation': 'trainee'})
    assert reply['error']['code'] == 'VALIDATION_FAILED' and (away.trainee, 'error') in pairing(reply['error']['details']['findings'])


@pytest.mark.parametrize('may', [False, True], ids=['who comes may not supervise', 'who comes may supervise'])
def test_a_duty_given_away_between_colleagues(away, may):
    """Without a supervisor for the trainee the duty stays, and the two colleagues read no name and no reason."""
    h = away.h
    newcomer = colleague(h, 'Fictional newcomer', supervises=may)
    identity(h, 'newcomer', ['staff'], newcomer)
    swap_automation(h, prepare=False, publish=False)
    payload = {'publication_id': away.publication, 'assignment_id': seat(away.duty, away.supervisor),
               'recipient_person_id': newcomer, 'kind': 'give', 'reason': 'Synthetic hand-over',
               'expires_at': (m.now() + timedelta(days=1)).isoformat()}
    offered = h.command('staff', 'swap.offer', payload, status=OK)
    if not may:
        assert offered['error']['message'] == swaps.COLLEAGUE_NOT_FREE_MESSAGE and offered['error']['details'] == {
            'findings': [{'code': swaps.COLLEAGUE_NOT_FREE, 'message': swaps.COLLEAGUE_NOT_FREE_MESSAGE}]}
        identity(h, 'coordinator_staff', ['staff', 'coordinator'], away.supervisor)
        exact = h.command('coordinator_staff', 'swap.offer', payload, status=OK)
        sentence = 'This swap would leave a duty without the required supervision.'
        assert exact['error']['message'] == sentence and exact['error']['details'] == {
            'findings': [{'code': 'SUPERVISION_PAIRING', 'message': sentence}]}
        return
    row = transition(h, transition(h, offered['swap'], 'accept', 'newcomer')['swap'], 'confirm')['swap']
    prepared = transition(h, row, 'prepare', 'coordinator')['workspace']
    assert not pairing(h.detail(prepared)['workspace']['validation']['findings'])


@pytest.mark.parametrize('quiet', ['another is named in the same change', 'the trainee is absent too', 'the session is cancelled',
                                   'only somebody else on the duty changes'])
def test_what_takes_nothing_from_the_trainee_is_not_stopped_by_it(store, quiet):  # noqa: F811
    away = Away(store, False)
    if quiet == 'another is named in the same change':
        changed = absent(away.h, away.publication, away.duty, away.supervisor, {away.trainee: away.here})
    elif quiet == 'the trainee is absent too':
        changed = absent(away.h, away.publication, away.duty, away.trainee)
        changed = absent(away.h, away.publication, away.duty, away.supervisor, after=changed)
    elif quiet == 'the session is cancelled':
        changed = away.change(kind='cancel')
    else:
        newcomer = colleague(away.h, 'Fictional newcomer')
        changed = away.change(kind='replace', assignment_id=seat(away.duty, away.here), person_id=newcomer)
        older = [f for f in changed['change']['findings'] if f['code'] == 'SUPERVISION_PAIRING']
        assert [(f['person_id'], f['already_published'], f['level']) for f in older] == [(away.trainee, True, 'could')]
    assert not changed['change']['must_fix'] and away.sent(changed)

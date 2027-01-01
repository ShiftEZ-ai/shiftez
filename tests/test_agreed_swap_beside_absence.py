"""An agreed swap is prepared, sent and published by itself while somebody else's absence is unresolved (#5091)."""
from datetime import datetime, timedelta, timezone

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .clock_support import freeze_clock
from .governance_support import identity, swap_automation, transition

MON, TUE, THU = '2026-10-05', '2026-10-06', '2026-10-08'


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
def store(request):
    return request.getfixturevalue(request.param)


@pytest.fixture(autouse=True)
def before_the_duties(monkeypatch):
    real = m.clock_now
    ahead = datetime(2026, 9, 18, 10, tzinfo=timezone.utc) - real()
    freeze_clock(monkeypatch, lambda: real() + ahead)


@pytest.mark.parametrize('absent', [False, True], ids=['nobody away', 'somebody else away'])
@pytest.mark.parametrize('kind', ['give', 'exchange'])
def test_an_agreed_swap_goes_through_beside_somebody_elses_absence(store, kind, absent):
    h = store
    mine, colleague, third = h.seed['people']
    rota = h.workspace('Synthetic rota')
    for day, person in ((MON, mine), (TUE, third), (THU, colleague)):
        rota = h.shift(rota, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[person])['workspace']
    swap_automation(h, prepare=True, publish=True)
    identity(h, 'colleague', ['staff'], colleague)
    publication = h.publish(rota)['publication_id']
    rows = sorted(h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts'], key=lambda row: row['start'])
    offered, _, given_back = (row['participants'][0]['id'] for row in rows)
    row = h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': offered, 'recipient_person_id': colleague,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over', 'kind': kind})['swap']
    row = (transition(h, row, 'accept', 'colleague') if kind == 'give' else
           transition(h, row, 'counteroffer', 'colleague', {'assignment_id': given_back, 'reason': 'This one instead'}))['swap']
    if absent:  # the third person's own duty, on another day, that neither of the two has anything to do with
        h.command('coordinator', 'availability.record', {'person_id': third, 'kind': 'recorded_leave', 'start': f'{TUE}T00:00:00+02:00',
                                                         'end': f'{TUE}T23:00:00+02:00', 'private_reason': 'PRIVATE LEAVE'})
    transition(h, row, 'confirm')

    def stored():
        with transaction(h.app.state.engine) as db:
            swap = db.get(m.SwapRequest, row['id'])
            refused = [e.detail for e in db.query(m.SwapEvent).filter_by(swap_id=swap.id) if e.action.endswith('_refused')]
            return swap.status, swap.workspace_id, refused

    status, workspace, refused = stored()
    assert (status, refused) == ('reviewing', []), 'both agreed, and the absence is not about them'
    sent = h.get('approver', f'/api/workspaces/{workspace}')['workspace']
    assert sent['status'] == 'submitted'
    if absent:  # the approver still reads whose duty is open to question
        causes = h.get('approver', f'/api/workspaces/{workspace}/fix-list')['causes']
        assert ('UNAVAILABLE', third) in {(e['code'], e['person_id']) for c in causes for e in c['evidence']}
    h.lifecycle(sent, 'approve', 'approver')
    assert stored()[0::2] == ('published', [])

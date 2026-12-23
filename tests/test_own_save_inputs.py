"""A command's reply says whether that save itself raised the input revisions (`inputs_moved`).

The page that sent it skips the live update of its own save only then: anything else that raised them is read. Whether a
kind of command raises them depends on the department, so the kind cannot tell. (tests/api_command_sweep.py compares every kind.)"""
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import event

from apps.api import commands
from apps.api import models as m
from apps.api.db import transaction
from packages.domain import time as clock

from .test_overtime_offered_api import observed_offer  # noqa: F401
from .test_wish_reservation_stamp import DATABASES, scene


def revisions(h):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Organisation, h.seed['organisation_id'])
        return row.input_revision, row.availability_revision


def send(h, kind, payload, target=None, revision=None, role='coordinator', key=None):
    reply = h.client(role).post('/api/commands', headers={'idempotency-key': key or str(uuid.uuid4())},
                                json={'kind': kind, 'payload': payload, 'target_id': target, 'expected_revision': revision})
    assert reply.status_code == 200, reply.text
    return reply.json()


def says(h, *args, **more):
    """What the reply says, held against what the save did."""
    before = revisions(h)
    reply = send(h, *args, **more)
    assert reply['inputs_moved'] is (revisions(h) != before), args[0]
    return reply['inputs_moved']


def session(h, rota, day='2026-10-06', services=None):
    return ('shift.create', {'workspace_id': rota['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
            'service_ids': h.seed['services'][:1] if services is None else services, 'start': f'{day}T08:00:00+02:00',
            'end': f'{day}T12:00:00+02:00', 'participants': []}, None, rota['revision'])


@pytest.mark.parametrize('database', DATABASES)
def test_a_submitted_rota_raises_them_only_where_another_rota_reads_its_status(database, request):
    h = request.getfixturevalue(database)
    settled, _ = scene(h)  # it shares its wish period with another rota
    alone = h.shift(h.workspace('Alone', '2027-03-01', '2027-03-08'), people=[h.seed['people'][1]],
                    start='2027-03-02T08:00:00+02:00', end='2027-03-02T12:00:00+02:00')['workspace']
    assert says(h, 'workspace.submit', {'reason': 'Synthetic review'}, alone['id'], alone['revision']) is False
    assert says(h, 'workspace.reopen', {'reason': 'Synthetic change'}, settled['id'], settled['revision']) is True


def test_a_draft_edit_raises_them_only_where_overtime_offers_read_it(h, observed_offer):  # noqa: F811
    _, services, _, _ = observed_offer
    assert says(h, *session(h, h.workspace('Observed rota'), '2026-10-05', services)) is True
    assert says(h, *session(h, h.workspace('Ordinary rota'))) is False


@pytest.mark.parametrize('database', DATABASES)
def test_it_never_speaks_for_somebody_else_and_a_repeat_says_the_same(database, request):
    h = request.getfixturevalue(database)
    rota, key = h.workspace(), str(uuid.uuid4())
    tag = ('catalogue.create', {'catalogue': 'tags', 'value': {'name': 'Synthetic tag', 'labels': ['people']}, 'reason': 'Synthetic'})
    first = send(h, *tag, role='admin', key=key)
    assert first['inputs_moved'] is True
    assert send(h, *session(h, rota))['inputs_moved'] is False  # they moved a moment ago, not by this edit
    before = revisions(h)
    assert send(h, *tag, role='admin', key=key) == first  # the repeat of a lost reply saves nothing
    assert revisions(h) == before


def test_it_costs_no_statement(h, monkeypatch):
    # The first save of each clock minute also deletes expired request counters, and a session's activity is written at most
    # once a minute. The uncounted save does both; every save starts at the same instant, so no minute turns between them.
    monkeypatch.setattr(clock, '_offset', clock._offset)  # pin_clock sets it; this puts it back
    at = clock.now().replace(second=0, microsecond=0) + timedelta(minutes=2)

    def statements(rota):
        clock.pin_clock(at)
        seen = []
        listen = lambda *args: seen.append(args[2])  # noqa: E731
        event.listen(h.app.state.engine, 'before_cursor_execute', listen)
        try:
            send(h, *session(h, rota))
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', listen)
        return len(seen)

    rotas = [h.workspace('Rota ' + str(n)) for n in range(3)]
    statements(rotas[0])  # what the first edit reads and keeps
    now = statements(rotas[1])
    monkeypatch.setattr(commands, 'inputs_moved', lambda *_: False)
    assert now == statements(rotas[2])

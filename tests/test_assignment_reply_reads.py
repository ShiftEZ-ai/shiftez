"""Choosing a participant-edit reply must stay cheap without changing who qualifies."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from packages.contracts import schemas as s
from tests.clock_support import freeze_clock
from tests.test_prepared_assignment_edit import between
from tests.test_publication_facts import statements
from tests.test_shift_update_currency import edit_payload


def test_workerless_probe_only_reads_the_heartbeat():
    queries = []
    tx = object()
    db = SimpleNamespace(info={}, get_transaction=lambda: tx, scalar=queries.append,
                         get_bind=lambda: SimpleNamespace(get_execution_options=dict))
    command = s.Command(kind='shift.update', expected_fingerprint='a' * 64, payload={
        'workspace_id': m.uid(), 'shift_id': m.uid(), 'assignment_type_id': m.uid(), 'location_id': m.uid(),
        'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z', 'service_ids': [m.uid()],
    })
    assert planning.assignment_reply_available(db, command) is False
    query, = queries
    assert query.get_final_froms() == [m.WorkerHeartbeat.__table__]


def test_validate_before_worker_lookup_and_skip_unrelated_commands():
    command = s.Command(kind='shift.update', payload={'start': 'invalid'})
    with pytest.raises(ValidationError) as expected:
        s.ShiftEdit.model_validate(command.payload)
    with pytest.raises(ValidationError) as actual:
        planning.assignment_reply_available(None, command)
    assert actual.value.errors() == expected.value.errors()
    assert not planning.assignment_reply_available(None, command.model_copy(update={'preview_job_id': m.uid()}))
    assert not planning.assignment_reply_available(None, s.Command(kind='publication.change'))


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_assignment_probe_freshness_structure_and_writer_recheck(h, monkeypatch):
    now = freeze_clock(monkeypatch)
    engine = h.app.state.engine
    workspace = h.shift(h.workspace())['workspace']
    shift, = h.detail(workspace)['shifts']
    payload = edit_payload(workspace, shift, participants=[])

    def probe(expected, count, **changes):
        command = s.Command(kind='shift.update', expected_fingerprint='a' * 64, payload={**payload, **changes})
        with transaction(engine, snapshot=True) as db:
            db.connection()
            with statements(engine) as seen:
                assert planning.assignment_reply_available(db, command) is expected
        assert len(seen) == count, seen

    probe(False, 1)
    cutoff = now - timedelta(seconds=h.settings.worker_heartbeat_max_age_seconds)
    with transaction(engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id='synthetic', started_at=cutoff, last_seen_at=cutoff))
    probe(True, 4)
    for key in ('workspace_id', 'shift_id', 'assignment_type_id', 'location_id'):
        probe(False, 3, **{key: m.uid()})
    probe(False, 3, attributes={'changed': True})
    probe(False, 4, service_ids=[])

    # The worker ages out between the initial snapshot and the serialized write.
    expired = between(monkeypatch, lambda: freeze_clock(monkeypatch, now + timedelta(seconds=1)))
    refused = h.command('coordinator', 'shift.update', payload, revision=workspace['revision'], status=409)
    assert expired and refused['error']['code'] == 'STALE_INPUTS'
    assert h.detail(workspace)['workspace']['revision'] == workspace['revision']
    probe(False, 1)

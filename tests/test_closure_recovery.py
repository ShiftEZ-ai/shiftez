"""Exercise the audited closure boundary with synthetic database and reply failures."""
import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeout

from apps.api import main
from apps.api.db import DatabaseCommitUnconfirmed, DatabaseWriteTimeout
from packages.contracts import schemas as s
from .test_absence_closure_automation import _absence_policy, _series_with_type, _zero_min_type
from .test_closure_proposal import away_all_week, changes
from .test_series_reconciliation import materialise


@pytest.mark.parametrize('committed', [False, True])
def test_closure_timeout_readback_and_same_key_apply_once(h, monkeypatch, committed):
    person = h.seed['people'][0]
    template = _series_with_type(h, 'Optional Monday', 0, [person], 0, type_id=_zero_min_type(h))
    away_all_week(h, person)
    w = materialise(h, template, h.workspace())
    _absence_policy(h, allow_closure=True, auto_close=True)
    before = changes(h, w)
    client = h.client('coordinator')
    path = f"/api/workspaces/{w['id']}"
    key = str(uuid.uuid4())

    def send():
        return client.post(f"{path}/reconcile-closures?expected_revision={w['revision']}",
                           headers={'Idempotency-Key': key})

    execute = main.execute

    def interrupted(*args, **kwargs):
        execute(*args, **kwargs)
        raise DatabaseCommitUnconfirmed()

    def before_commit(_connection, _cursor, statement, *_args):
        # Both the edit and its receipt have reached the DB, but neither can survive rollback.
        if statement.startswith('INSERT INTO command_receipts'):
            raise DatabaseWriteTimeout()

    if committed:
        with monkeypatch.context() as patch:
            patch.setattr(main, 'execute', interrupted)
            lost = send()
    else:
        engine = h.app.state.engine
        event.listen(engine, 'after_cursor_execute', before_commit)
        try:
            lost = send()
        finally:
            event.remove(engine, 'after_cursor_execute', before_commit)
    assert lost.status_code == 503 and lost.json()['error']['code'] == s.COMMAND_WRITE_TIMEOUT
    stored = h.committed('coordinator', key)
    detail = h.detail(w)
    [shift] = detail['shifts']
    assert shift['cancelled'] is committed
    assert detail['workspace']['revision'] == w['revision'] + int(committed)
    assert changes(h, w) == before + int(committed)
    if not committed:
        assert stored is None
        stored = send().json()
    assert stored['closed_shift_ids'] == [shift['id']]
    assert send().json() == stored == h.committed('coordinator', key)
    assert h.detail(w)['shifts'][0]['auto_closed'] is True
    assert changes(h, w) == before + 1


def test_closure_preview_database_timeout_is_read_only_and_retryable(h):
    w = h.workspace()
    client, engine = h.client('coordinator'), h.app.state.engine
    path = f"/api/workspaces/{w['id']}/closure-proposal"
    before = changes(h, w)

    def exhausted(*_args):
        raise PoolTimeout('Synthetic pool timeout')

    event.listen(engine, 'before_cursor_execute', exhausted)
    try:
        assert client.get('/health/live').status_code == 200
        for read in (path, f"/api/workspaces/{w['id']}/quotas?format=json", '/api/catalogues?include=policies'):
            failed = client.get(read)
            assert failed.status_code == 503 and failed.json()['error']['code'] == s.DATABASE_READ_TIMEOUT
    finally:
        event.remove(engine, 'before_cursor_execute', exhausted)
    assert client.get(path).json()['sessions'] == []
    assert changes(h, w) == before

"""Closure failure envelopes and transaction exit handling without a database."""
import hashlib
import json
import sqlite3
import traceback
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import IntegrityError, StatementError

from apps.api import db as database
from apps.api.errors import Problem, problem_payload
from apps.api.logging_setup import JsonFormatter
from apps.api.services import organisation_closure as closure

_PRIVATE = ('synthetic SQL text', 'synthetic-key@example.invalid', 'synthetic driver detail',
            'synthetic metadata', 'synthetic artifact', 'ZZZ99')
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _driver_error(state, code=None):
    original = ValueError(_PRIVATE[2])
    original.sqlstate = state
    original.sqlite_errorcode = code
    original.diag = {'detail': _PRIVATE[3]}
    return IntegrityError(_PRIVATE[0], {'id': _PRIVATE[1]}, original)


def _diagnostics(caplog, error=None):
    rendered = [JsonFormatter().format(r) for r in caplog.records]
    if error is not None:
        rendered.extend([str(error), repr(error), ''.join(traceback.format_exception(error)),
                         json.dumps(problem_payload(error))])
    for sentinel in _PRIVATE:
        assert all(sentinel not in item for item in rendered)
    return [(r.operation, r.phase, r.reason) for r in caplog.records if r.name == closure.__name__]


@pytest.mark.parametrize('state,code,expected', [
    ('42501', None, 'privilege_denied'), ('55P03', None, 'lock_unavailable'),
    (None, sqlite3.SQLITE_BUSY_SNAPSHOT, 'lock_unavailable'), (None, sqlite3.SQLITE_LOCKED, 'lock_unavailable'),
    ('23503', None, 'rolled_back'), ('40001', None, 'rolled_back'), ('57014', None, 'rolled_back'),
    (_PRIVATE[5], None, 'rolled_back'), ('42501 ' + _PRIVATE[2], None, 'rolled_back'),
    (['55P03'], '5', 'rolled_back'), (None, None, 'rolled_back')])
def test_only_bounded_codes_reach_the_blocked_event(state, code, expected, caplog):
    refusal = closure._failure('purge', 'write', _driver_error(state, code))
    assert _diagnostics(caplog, refusal) == [('purge', 'write', expected)]
    db = Mock()
    row = SimpleNamespace(organisation_id='synthetic', state='pending', revision=9)
    assert not closure._block(db, row, 'purge_' + refusal.reason)
    event, = db.add.call_args.args
    assert (row.state, row.revision, event.action, event.detail) == ('blocked', 10, 'blocked', {'reason': 'purge_' + expected})
    for invalid in (*_PRIVATE, 'purge_42501', 'purge_commit_unconfirmed'):
        with pytest.raises(ValueError, match='Unknown closure reason'):
            closure._block(db, row, invalid)
    db.add.assert_called_once()


@pytest.fixture
def engine():
    return SimpleNamespace(dialect=SimpleNamespace(loaded_dbapi=sqlite3))


@pytest.mark.parametrize('phase', ['write', 'commit'])
@pytest.mark.parametrize('error', [
    _driver_error(_PRIVATE[5]), StatementError(_PRIVATE[2], _PRIVATE[0], {'key': _PRIVATE[1]}, ValueError(_PRIVATE[3])),
    sqlite3.IntegrityError(_PRIVATE[2]), closure.PurgeIncomplete(_PRIVATE[1])])
def test_inner_transaction_logs_and_propagated_errors_are_redacted(monkeypatch, caplog, engine, phase, error):
    @contextmanager
    def fail(_engine, *, context, **_kwargs):
        with database._write_phase({'context': context}, phase):
            if phase == 'commit':
                yield
            raise error

    monkeypatch.setattr(closure, 'transaction', fail)
    with pytest.raises(Problem) as refusal, closure.write_transaction(engine):
        assert phase == 'commit'
    assert refusal.value.code == 'CLOSURE_WRITE_FAILED'
    assert refusal.value.details is None
    assert _diagnostics(caplog, refusal.value) == [
        ('replacement', 'write' if phase == 'write' else 'flush_or_commit', 'rolled_back')]
    assert [r.error_code for r in caplog.records if r.getMessage() == 'write_phase_failed'] == ['redacted']


@pytest.mark.parametrize('state,expected', [
    ('42501', 'privilege_denied'), ('55P03', 'lock_unavailable'), ('23503', 'rolled_back'),
    (None, 'commit_unconfirmed')])
def test_failed_commit_never_reports_completion_or_blocks_an_uncertain_result(
        monkeypatch, caplog, engine, state, expected):
    artifact = _PRIVATE[4].encode()
    row = SimpleNamespace(organisation_id='synthetic', revision=7, export_artifact=artifact, exported_at=_NOW,
                          export_sha256=hashlib.sha256(artifact).hexdigest(), retention_until=_NOW)
    restored = SimpleNamespace(organisation_id='synthetic', revision=7, state='pending')
    attempts = []

    @contextmanager
    def fail_commit(_engine, *, context, **_kwargs):
        attempts.append(context['operation'])
        db = Mock()
        if len(attempts) == 1:
            db.scalar.return_value = row
            yield db
            assert row.state == 'purged' and row.revision == 8
            if state is None:
                raise database.DatabaseCommitUnconfirmed()
            raise _driver_error(state)
        db.scalar.return_value = restored
        yield db
        assert db.add.call_args.args[0].detail == {'reason': 'purge_' + expected}

    monkeypatch.setattr(closure, 'transaction', fail_commit)
    monkeypatch.setattr(closure, 'organisation_engine', lambda engine, _org: engine)
    monkeypatch.setattr(closure, '_hold_guard', lambda: lambda *_: True)
    monkeypatch.setattr(closure, '_cleared', lambda *_: True)
    monkeypatch.setattr(closure, '_fence', lambda *_: None)
    monkeypatch.setattr(closure, '_snapshot', lambda *_: ({}, artifact))
    monkeypatch.setattr(closure, 'purge_plan', lambda *_: SimpleNamespace(owned={}, protected={}))
    monkeypatch.setattr(closure, '_scope', lambda *_: {})
    monkeypatch.setattr(closure, '_tenant_tables', lambda *_: ())
    if state is None:
        with pytest.raises(database.DatabaseCommitUnconfirmed):
            closure.purge_one(engine, organisation_id='synthetic', now=_NOW)
        assert attempts == ['organisation_closure.purge']
    else:
        assert not closure.purge_one(engine, organisation_id='synthetic', now=_NOW)
        assert attempts == ['organisation_closure.purge', 'organisation_closure.blocked']
        assert (restored.state, restored.revision) == ('blocked', 8)
    assert _diagnostics(caplog) == [('purge', 'flush_or_commit', expected)]


@pytest.mark.parametrize('replacing', [True, False])
@pytest.mark.parametrize('state,expected', [
    ('42501', 'privilege_denied'), ('55P03', 'lock_unavailable'), (_PRIVATE[5], 'rolled_back')])
def test_retention_fence_refusal_does_not_expose_or_change_evidence(monkeypatch, caplog, replacing, state, expected):
    from contextlib import nullcontext
    from datetime import timedelta

    artifact = _PRIVATE[4].encode()
    row = SimpleNamespace(id=_PRIVATE[1], organisation_id='synthetic', revision=4, state='blocked',
                          export_artifact=artifact, exported_at=_NOW, retention_until=_NOW + timedelta(days=1),
                          export_sha256=hashlib.sha256(artifact).hexdigest())
    original = vars(row).copy()
    db = SimpleNamespace(begin_nested=nullcontext)
    checked = Mock(return_value=True)
    monkeypatch.setattr(closure, '_cleared', checked)
    monkeypatch.setattr(closure, '_fence', Mock(side_effect=_driver_error(state)))
    error = None
    if expected == 'rolled_back':
        with pytest.raises(Problem) as refused:
            closure._artifact_cleared(db, row, 'synthetic', replacing=replacing)
        error = refused.value
    else:
        assert not closure._artifact_cleared(db, row, 'synthetic', replacing=replacing)
    checked.assert_called_once()
    assert vars(row) == original
    assert _diagnostics(caplog, error) == [('replacement' if replacing else 'retention_expiry', 'fence', expected)]


def test_unsafe_operation_cannot_reach_inner_logs(engine, caplog):
    with pytest.raises(ValueError, match='Unknown closure operation'), closure.write_transaction(engine, operation=_PRIVATE[3]):
        pytest.fail('unrecognised operation')
    assert not caplog.records


def test_ordinary_write_diagnostics_keep_the_driver_code():
    assert database._write_error_code({'context': {}}, _driver_error('23503')) == '23503'

"""The notification listener must recover independently of how busy the outbox is."""
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock, call

import psycopg
import pytest

from apps.api import live
from apps.worker import main as worker


@pytest.fixture
def loop(monkeypatch):
    clock = SimpleNamespace(now=0)
    stopped = threading.Event()
    waits = []

    def wait(seconds):
        waits.append(seconds)
        clock.now += seconds
        if len(waits) > 30:
            pytest.fail("listener did not recover")

    monkeypatch.setattr(stopped, 'wait', wait)
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    connect = Mock()
    monkeypatch.setattr(psycopg, 'connect', connect)
    dispatch = Mock(return_value=False)
    monkeypatch.setattr(worker, 'process_push_one', dispatch)
    engine = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))
    settings = SimpleNamespace(database_url='postgresql+psycopg://user:private@localhost/test',
                               worker_notification_poll_seconds=10, db_pool_timeout_seconds=5)
    return SimpleNamespace(engine=engine, settings=settings, stopped=stopped, clock=clock,
                           connect=connect, dispatch=dispatch, waits=waits)


def test_listen_and_due_reconnect_precede_even_continuously_successful_dispatch(loop, caplog):
    partial, recovered, wake = Mock(), Mock(), Mock()
    partial.execute.side_effect = OSError('private')
    partial.close.side_effect = OSError('private')
    recovered.notifies.return_value = iter([SimpleNamespace(payload='{"scope":"inbox"}'),
                                             SimpleNamespace(payload='{"scope":"jobs"}')])
    loop.connect.side_effect = [partial, recovered]
    attempts = []

    def busy(*args, **kwargs):
        attempts.append((loop.clock.now, loop.connect.call_count, partial.close.call_count))
        loop.clock.now += .5
        if len(attempts) == 5:
            loop.stopped.set()
        return len(attempts) != 4  # Only idle after recovery was already due.

    loop.dispatch.side_effect = busy
    worker.notification_loop(loop.engine, loop.settings, loop.stopped, wake)
    assert attempts[:4] == [(0, 1, 1), (.5, 1, 1), (1, 2, 1), (1.5, 2, 1)]
    assert not loop.waits
    assert recovered.notifies.call_args_list == [call(timeout=0, stop_after=1), call(timeout=10, stop_after=1)]
    wake.set.assert_called_once_with()
    assert [(r.message, r.error_code) for r in caplog.records] == [
        ('notification_listener_unavailable', 'OSError'), ('notification_listener_close_failed', 'OSError')]
    for listener in (partial, recovered):
        listener.execute.assert_called_once_with(f'LISTEN {live.CHANNEL}')
        listener.close.assert_called_once_with()
    assert 'private' not in repr([record.__dict__ for record in caplog.records])


def test_listener_failure_polls_until_retry_and_keeps_the_entire_recovered_batch(loop):
    first, recovered, wake = Mock(), Mock(), Mock()
    first.notifies.side_effect = OSError('disconnected')
    loop.connect.side_effect = [first, recovered]

    def batch(**kwargs):
        loop.stopped.set()
        yield SimpleNamespace(payload='[]')
        for scope in ('workspace', live.WORKER_JOB_WAKE_SCOPE, live.WORKER_JOB_WAKE_SCOPE):
            yield SimpleNamespace(payload=json.dumps({'scope': scope}))

    recovered.notifies.side_effect = batch
    worker.notification_loop(loop.engine, loop.settings, loop.stopped, wake)
    assert loop.waits == [1]
    assert loop.dispatch.call_count == 3
    first.close.assert_called_once_with()
    recovered.close.assert_called_once_with()
    recovered.notifies.assert_called_once_with(timeout=10, stop_after=1)
    assert wake.set.call_count == 2


def test_listener_only_backoff_is_capped_and_resets_after_recovery(loop):
    attempts = []
    recovered, final, wake = Mock(), Mock(), Mock()

    def connect(*args, **kwargs):
        attempts.append(loop.clock.now)
        if len(attempts) <= 7:
            raise OSError('offline')
        return recovered if len(attempts) == 8 else final

    loop.connect.side_effect = connect
    recovered.notifies.side_effect = [iter([SimpleNamespace(payload='other')]), OSError('dropped')]

    def finish(**kwargs):
        loop.stopped.set()
        return ()

    final.notifies.side_effect = finish
    worker.notification_loop(loop.engine, loop.settings, loop.stopped, wake, dispatch=False)
    assert attempts == [0, 1, 3, 7, 15, 31, 63, 123, 124]
    assert max(loop.waits) == 10
    assert sum(loop.waits) == 124
    wake.set.assert_called_once_with()
    loop.dispatch.assert_not_called()
    recovered.close.assert_called_once_with()
    final.close.assert_called_once_with()


def test_non_postgres_keeps_polling_without_a_listener(loop):
    loop.engine.dialect.name = 'sqlite'
    loop.stopped.wait = Mock(side_effect=lambda seconds: loop.stopped.set())
    worker.notification_loop(loop.engine, loop.settings, loop.stopped)
    loop.connect.assert_not_called()
    loop.stopped.wait.assert_called_once_with(10)
    assert loop.dispatch.call_args == call(loop.engine, loop.settings, record_worker_heartbeat=False)


def test_shutdown_during_listen_closes_before_dispatch_or_wait(loop):
    listener = loop.connect.return_value
    listener.execute.side_effect = lambda statement: loop.stopped.set()
    worker.notification_loop(loop.engine, loop.settings, loop.stopped)
    listener.close.assert_called_once_with()
    listener.notifies.assert_not_called()
    loop.dispatch.assert_not_called()
    assert not loop.waits

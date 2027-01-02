"""The worker wakes on committed job notifications and keeps a bounded fallback poll."""

from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call

import psycopg

from apps.worker import main as worker


def test_job_notification_wakes_claim_loop_but_other_scopes_do_not():
    wake = Event()
    worker._wake_job_waiter(SimpleNamespace(payload='{"scope":"rules"}'), wake)
    assert not wake.is_set()
    worker._wake_job_waiter(SimpleNamespace(payload='{"scope":"jobs"}'), wake)
    assert wake.is_set()


def test_malformed_notification_is_ignored():
    wake = Event()
    worker._wake_job_waiter(SimpleNamespace(payload='not-json'), wake)
    assert not wake.is_set()


def test_job_wakes_before_the_next_outbox_batch(monkeypatch):
    engine = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))
    settings = worker.Settings(database_url='postgresql://example/test')
    stopped, wake = Event(), Event()
    listener = Mock()
    connect = Mock(return_value=listener)
    monkeypatch.setattr(psycopg, 'connect', connect)
    inbox = SimpleNamespace(payload='{"scope":"inbox"}')
    job = SimpleNamespace(payload='{"scope":"jobs"}')
    listener.notifies.side_effect = [(inbox, job), (inbox,), (), (job,)]
    wakes = []

    def dispatch(*args, **kwargs):
        wakes.append(wake.is_set())
        wake.clear()
        if len(wakes) == 5:
            stopped.set()
        return len(wakes) != 4  # Three busy passes, an idle wait, then stop during dispatch.

    monkeypatch.setattr(worker, 'process_push_one', dispatch)
    worker.notification_loop(engine, settings, stopped, wake)

    assert wakes == [False, True, False, False, True]
    assert listener.notifies.call_args_list == [call(timeout=0, stop_after=1)] * 3 + [
        call(timeout=settings.worker_notification_poll_seconds, stop_after=1),
    ]
    connect.assert_called_once()
    listener.execute.assert_called_once_with(f'LISTEN {worker.live.CHANNEL}')
    listener.close.assert_called_once_with()


def test_polling_claims_after_a_missed_notification(monkeypatch):
    """A lost LISTEN notification cannot strand a queued job behind the bounded poll."""

    stopped, passes, waits = Event(), [], []

    def process_one(*args, **kwargs):
        passes.append(kwargs.get('kinds'))
        if len(passes) == 2:
            stopped.set()
            return True  # the poll found the job even though no wake event was set
        return False

    class Wake:
        def wait(self, seconds):
            waits.append(seconds)

        def clear(self):
            pass

    monkeypatch.setattr(worker, 'process_one', process_one)
    worker.interactive_loop(None, worker.Settings(), stopped, Wake(), worker.CHECK_KINDS)
    assert passes == [worker.CHECK_KINDS, worker.CHECK_KINDS]
    assert waits == [worker.Settings().worker_poll_seconds]

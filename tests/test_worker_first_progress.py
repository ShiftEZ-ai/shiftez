"""The worker wakes on committed job notifications and keeps a bounded fallback poll."""

from types import SimpleNamespace
from threading import Event

from apps.worker.main import _wake_job_waiter


def test_job_notification_wakes_claim_loop_but_other_scopes_do_not():
    wake = Event()
    _wake_job_waiter(SimpleNamespace(payload='{"scope":"rules"}'), wake)
    assert not wake.is_set()
    _wake_job_waiter(SimpleNamespace(payload='{"scope":"jobs"}'), wake)
    assert wake.is_set()


def test_malformed_notification_is_ignored():
    wake = Event()
    _wake_job_waiter(SimpleNamespace(payload='not-json'), wake)
    assert not wake.is_set()


def test_polling_claims_after_a_missed_notification(monkeypatch):
    """A lost LISTEN notification cannot strand a queued job behind the bounded poll."""
    from apps.worker import main as worker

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

"""Control elapsed time only for the calendar feed's best-effort write."""
from types import SimpleNamespace

from apps.api import db
from apps.api.services import calendar_feeds


def control_usage_clock(monkeypatch, *, elapsed_after_write=None):
    write = calendar_feeds.liveness_write

    def timed_write(engine, operation, **kwargs):
        elapsed = 0.0

        def touch(session):
            nonlocal elapsed
            result = operation(session)
            if elapsed_after_write is not None:
                elapsed = elapsed_after_write(session)
            return result

        # The real transaction checks its deadline again before committing.
        # Replace the DB module's time reference, never time.monotonic itself.
        with monkeypatch.context() as patch:
            patch.setattr(db, 'time', SimpleNamespace(monotonic=lambda: elapsed))
            return write(engine, touch, **kwargs)

    monkeypatch.setattr(calendar_feeds, 'monotonic', lambda: 0.0)
    monkeypatch.setattr(calendar_feeds, 'liveness_write', timed_write)

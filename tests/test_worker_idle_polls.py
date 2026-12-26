"""What an idle worker reads: a fixed number of statements, however many departments there are."""
from contextlib import contextmanager

from sqlalchemy import event

from apps.worker import main as worker


@contextmanager
def statements(engine):
    seen = []

    def note(_connection, _cursor, statement, *_rest):
        seen.append(statement)
    event.listen(engine, 'before_cursor_execute', note)
    try:
        yield seen
    finally:
        event.remove(engine, 'before_cursor_execute', note)


def test_an_idle_claim_poll_reads_only_the_job_statuses(h):
    engine = h.app.state.engine
    with statements(engine) as seen:
        assert worker.claim_pending(engine) is None
        assert worker.check_admitted(engine) is False
    assert len(seen) == 2 and all('jobs.status' in text and 'departments' not in text for text in seen)


def test_the_finished_supersession_backfill_is_not_read_on_every_pass(h):
    engine = h.app.state.engine
    worker.fill_supersessions(engine)
    worker._supersessions_filled.pop(engine, None)
    with statements(engine) as seen:
        for _ in range(3):
            assert worker.fill_supersessions(engine) == 0
    assert len(seen) == 1

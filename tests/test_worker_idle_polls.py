"""What an idle worker reads: a fixed number of statements, however many departments there are."""
from contextlib import contextmanager

from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import announcements, events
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


def test_daily_rechecks_poll_a_fixed_number_of_statements(h):
    """The poll agrees with the pass it announces, however many departments hold notices or events."""
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        first = db.get(m.Department, h.seed['department_id'])
        departments = [first, *(m.Department(name=f'Synthetic unit {n}', organisation_id=first.organisation_id)
                                for n in range(5))]
        db.add_all(departments)
        db.flush()
        day = m.now().date()
        for row in departments:
            db.add(m.DepartmentContent(department_id=row.id, name='Synthetic notice', active=True, starts_on=day,
                                       audience={'everyone': True}, kind='announcement', receipts_checked_on=day))
    with transaction(engine) as db, statements(engine) as seen:
        assert not announcements.reconcile(db, pending_only=True)
        assert not events.reconcile(db, pending_only=True)
    assert len(seen) <= 4
    with transaction(engine, write=True) as db:
        db.scalars(select(m.DepartmentContent).order_by(m.DepartmentContent.id)).first().receipts_checked_on = None
    with transaction(engine) as db:
        assert announcements.reconcile(db, pending_only=True)

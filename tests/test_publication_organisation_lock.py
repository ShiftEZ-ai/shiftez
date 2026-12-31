"""Publication checks exclude ordinary writers and other publishers in the same organisation."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from apps.api import db


def _write(engine, department_id):
    with db.transaction(engine, write=True, context={"department_id": department_id}) as session:
        return session.scalar(text("SELECT pg_backend_pid()"))


@pytest.mark.postgres
@pytest.mark.parametrize("holder,contender", [
    ("publish", "publish"), ("publish", "ordinary"), ("ordinary", "publish"),
])
def test_publication_contenders_wait_for_the_actual_blocker(pg, monkeypatch, caplog, holder, contender):
    base = pg.app.state.engine
    organisation = pg.seed["organisation_id"]
    engines = {"publish": db.publication_engine(base, organisation), "ordinary": base}
    waiting = Event()

    def blocking_lock(_connection, _cursor, statement, *_):
        if statement.startswith("SELECT pg_advisory_xact_lock"):
            waiting.set()

    monkeypatch.setattr(db, "_lock_diagnostic_last_at", None)
    event.listen(base, "before_cursor_execute", blocking_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with db.transaction(engines[holder], write=True,
                                context={"department_id": pg.seed["department_id"]}) as session:
                pid = session.scalar(text("SELECT pg_backend_pid()"))
                other_department = str(uuid4())
                future = pool.submit(_write, engines[contender], other_department)
                assert waiting.wait(10), "The competing write never reached a blocking lock"
                assert not future.done()
                record, = [r for r in caplog.records if r.message == "write_lock_wait"
                           and r.department_id == other_department]
                assert record.lock_scope == ("organisation" if holder == contender else "installation")
                assert [row["pid"] for row in record.blockers] == [pid]
            assert future.result(timeout=10) != pid
    finally:
        event.remove(base, "before_cursor_execute", blocking_lock)


@pytest.mark.postgres
def test_distinct_organisations_can_publish_concurrently(pg):
    base = pg.app.state.engine
    first = db.publication_engine(base, pg.seed["organisation_id"])
    second = db.publication_engine(base, str(uuid4()))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction(first, write=True) as session:
            pid = session.scalar(text("SELECT pg_backend_pid()"))
            assert pool.submit(_write, second, str(uuid4())).result(timeout=10) != pid

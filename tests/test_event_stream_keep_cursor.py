"""Deterministic backend event-stream tests for keeping the stream open on job unwatch (Refs #1227).

Verifies all six invariants on the real /api/events and /api/pulse routes:
1. One stream (single open stream lease held across job completion and subsequent department updates)
2. Cursor correctness (topics/seen cursor stays continuous after watched job finishes; exact scoped changes delivered)
3. Tenant scoping (foreign job_id rejected with 404; foreign department events never wake or leak; deleted job workspace triggers error retry)
4. Reconnect catch-up (reconnected stream delivers current full pulse with changes=None and updated activity)
5. Lost / replayed event reload behavior (history eviction / invalidate delivers changes=None for full reload)
6. Polling fallback (/api/pulse returns current state independently and enforces tenant/workspace scoping)
"""
import asyncio
import json
import threading
from datetime import date

import pytest
from sqlalchemy import select
from starlette.requests import Request

from apps.api import live, models as m
from apps.api.db import transaction
from tests.governance_support import second_department
from tests.test_autoschedule_live_worker import generation_job


def _parse_sse(chunk: str):
    event = data = None
    for line in chunk.splitlines():
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data = json.loads(line[6:])
    return event, data


def test_kept_job_stream_preserves_cursor_across_unwatch_and_eviction(h, monkeypatch):
    """Invariants 1, 2, 4, 5: one stream stays open after job completion, delivers exact scoped
    department changes from its continuous cursor, falls back to changes=None on lost history,
    and catches up with a full pulse on reconnect."""
    workspace, job = generation_job(h)
    cookie = h.client("coordinator").cookies["rota_session"]
    endpoint = next(route.endpoint for route in h.app.routes if route.path == "/api/events")
    dept_id = h.seed["department_id"]

    # Skip the 300 ms burst sleep in deterministic unit tests.
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(live, "_history_topics", 2)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def scenario():
        live.attach(asyncio.get_running_loop())
        try:
            request = Request(
                {"type": "http", "path": "/api/events",
                 "headers": [(b"cookie", f"rota_session={cookie}".encode())]},
                receive,
            )
            response = await endpoint(request, once=False, workspace_id=None, job_id=[job["id"]])
            body = response.body_iterator
            try:
                assert await anext(body) == ": connected\n\n"
                ev0, initial = _parse_sse(await anext(body))
                assert ev0 == "pulse" and initial["changes"] is None

                # 1. The watched job's own topic delivers its exact event, including on a first unseen topic.
                live.changed(live.job_topic(dept_id, job["id"]), scope="jobs", id=job["id"])
                await real_sleep(0)
                ev1, done_pulse = _parse_sse(await anext(body))
                assert ev1 == "pulse"
                assert done_pulse["changes"] == [{"scope": "jobs", "id": job["id"]}]

                # 2. Client unwatches job without reconnecting: stream stays open and cursor continues.
                live.changed(dept_id, scope="availability", id=h.seed["people"][0])
                await real_sleep(0)
                ev2, next_pulse = _parse_sse(await anext(body))
                assert ev2 == "pulse"
                assert next_pulse["changes"] == [{"scope": "availability", "id": h.seed["people"][0]}]

                # 3. Evict both subscribed topics, then wake the department. The lost cursor must reload fully.
                live._bump(live.job_topic(dept_id, "eviction-a"), {"scope": "inbox", "id": "a"})
                live._bump(live.job_topic(dept_id, "eviction-b"), {"scope": "inbox", "id": "b"})
                live.changed(dept_id, scope="availability", id=h.seed["people"][0])
                await real_sleep(0)
                ev3, lost_pulse = _parse_sse(await anext(body))
                assert ev3 == "pulse" and lost_pulse["changes"] is None
            finally:
                await body.aclose()
        finally:
            live.detach(asyncio.get_running_loop())

    asyncio.run(scenario())

    # 4. Reconnect catch-up after a write while disconnected delivers full pulse with higher activity.
    before = h.get("coordinator", "/api/pulse")
    h.workspace("Created while stream disconnected")
    reconnected = h.client("coordinator").get("/api/events?once=true")
    assert reconnected.status_code == 200
    lines = reconnected.text.splitlines()
    pulse_data = json.loads(next(line[6:] for line in lines if line.startswith("data: ")))
    assert pulse_data["changes"] is None
    assert pulse_data["activity"] > before["activity"]


def _job(h, workspace, kind="validation"):
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, workspace["id"])
        job = m.Job(department_id=row.department_id, workspace_id=row.id, kind=kind, status="running",
                    requested_by=row.created_by, input_fingerprint="f" * 64, input_snapshot={})
        db.add(job)
        db.flush()
        return job.id


def _ends(h, job_id, status="succeeded"):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job_id).status = status


def _tell_job(h, job_id):
    live.changed(live.job_topic(h.seed["department_id"], job_id), scope="jobs", id=job_id)


def _tell_department(h, record_id="leave"):
    live.changed(h.seed["department_id"], scope="availability", id=record_id)


def _on_stream(h, monkeypatch, job_ids, scenario):
    """Runs `scenario(pulse)` on one open /api/events stream; `pulse()` is the changes the next pulse names, `pulse.read()`
    the next event whole."""
    cookie = h.client("coordinator").cookies["rota_session"]
    endpoint = next(route.endpoint for route in h.app.routes if route.path == "/api/events")
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _delay: real_sleep(0))  # no 300 ms burst pause

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def run():
        live.attach(asyncio.get_running_loop())
        request = Request({"type": "http", "path": "/api/events",
                           "headers": [(b"cookie", f"rota_session={cookie}".encode())]}, receive)
        body = (await endpoint(request, once=False, workspace_id=None, job_id=job_ids)).body_iterator

        async def read():
            return _parse_sse(await asyncio.wait_for(anext(body), 30))

        async def pulse():
            event, data = await read()
            assert event == "pulse" and not [key for key in data if key.startswith("_")]
            return data["changes"]

        pulse.read = read
        try:
            assert await anext(body) == ": connected\n\n"
            assert await pulse() is None
            await scenario(pulse)
        finally:
            await body.aclose()
            live.detach(asyncio.get_running_loop())

    asyncio.run(run())


LEAVE = {"scope": "availability", "id": "leave"}


def test_terminal_job_topic_is_dropped_after_its_final_event(h, monkeypatch):
    """The last watched job ends: its own event is named, no full refresh follows, and its topic is waited for no more."""
    job = _job(h, h.workspace())

    async def scenario(pulse):
        _ends(h, job)
        _tell_job(h, job)
        assert await pulse() == [{"scope": "jobs", "id": job}]
        _tell_job(h, job)  # still waited for, it would be named before or beside the leave
        _tell_department(h)
        assert await pulse() == [LEAVE]

    _on_stream(h, monkeypatch, [job], scenario)


def test_a_job_that_ends_while_the_pulse_is_read_is_named_in_it(h, monkeypatch):
    workspace = h.workspace()
    first, second = _job(h, workspace), _job(h, workspace)
    captured = live.changes_since

    async def scenario(pulse):
        def then_it_ends(*args):
            found = captured(*args)
            monkeypatch.setattr(live, "changes_since", captured)
            _ends(h, first)
            _tell_job(h, first)
            return found
        monkeypatch.setattr(live, "changes_since", then_it_ends)
        _tell_department(h)
        assert await pulse() == [LEAVE, {"scope": "jobs", "id": first}]
        _tell_job(h, second)  # the other one is still waited for
        assert await pulse() == [{"scope": "jobs", "id": second}]

    _on_stream(h, monkeypatch, [first, second], scenario)


def test_a_job_end_only_the_periodic_check_finds_names_nothing(h, monkeypatch):
    """Nobody announced it, so something else may have gone unannounced too: the page reads everything again."""
    job, waited = _job(h, h.workspace()), live.wait

    async def scenario(pulse):
        async def tick(*_args):
            monkeypatch.setattr(live, "wait", waited)
        _ends(h, job, "failed")  # moves no counter of the pulse
        monkeypatch.setattr(live, "wait", tick)  # the 20 s deadline: no version moved
        assert await pulse() is None

    _on_stream(h, monkeypatch, [job], scenario)


def test_watched_jobs_keep_the_order_they_were_asked_for(h, monkeypatch):
    workspace = h.workspace()
    jobs = [_job(h, workspace) for _ in range(3)]

    async def scenario(pulse):
        for job in jobs:
            _tell_job(h, job)
            assert await pulse() == [{"scope": "jobs", "id": job}]

    for order in (jobs, jobs[::-1]):
        with monkeypatch.context() as patch:
            _on_stream(h, patch, order, scenario)


def test_a_finished_generation_is_still_heard_when_somebody_continues_it(h, monkeypatch):
    """Continue anyway queues the same run again (requeue_conflicted_generation) and announces it on its own topic only."""
    job = _job(h, h.workspace(), "generation")

    async def scenario(pulse):
        for status in ("succeeded", "queued"):
            _ends(h, job, status)
            _tell_job(h, job)
            assert await pulse() == [{"scope": "jobs", "id": job}]

    _on_stream(h, monkeypatch, [job], scenario)


def _access_goes(h, how):
    """The reader's coordinator role goes, all their roles (`moved`: to another department), their session or their account."""
    who, here = h.seed["identities"]["coordinator"], h.seed["department_id"]
    elsewhere = second_department(h) if how == "moved" else None
    with transaction(h.app.state.engine, write=True) as db:
        if how == "signed out":
            for session in db.scalars(select(m.Session).filter_by(identity_id=who)):
                session.revoked = True
        elif how == "removed":
            db.get(m.Identity, who).disabled = True
        else:
            for binding in db.scalars(select(m.RoleBinding).filter_by(identity_id=who, department_id=here)):
                binding.revoked = how == "moved" or binding.role == "coordinator"
        if elsewhere:
            db.add(m.RoleBinding(identity_id=who, department_id=elsewhere, role="coordinator", starts_on=date(2020, 1, 1)))


def _also_staff(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed["identities"]["coordinator"], department_id=h.seed["department_id"],
                             role="staff", starts_on=date(2020, 1, 1)))


BOTH = pytest.mark.parametrize("h", ["sqlite", "postgresql"], indirect=True)


@BOTH
@pytest.mark.parametrize("heard", [True, False], ids=["end heard", "end not heard yet"])
@pytest.mark.parametrize("how,told", [("role", "pulse"), ("moved", "error"), ("signed out", "expired"), ("removed", "expired")])
def test_a_finished_checks_notice_names_nothing_after_a_change_of_access(h, monkeypatch, how, told, heard):
    """The roles of now are told on the same stream, and no job is named. Without any access left the stream ends."""
    _also_staff(h)
    rota = h.workspace()
    job, other = _job(h, rota), _job(h, rota)

    async def scenario(pulse):
        _ends(h, job)
        if heard:
            _tell_job(h, job)
            assert await pulse() == [{"scope": "jobs", "id": job}]
        _access_goes(h, how)
        for ident in (job, other):
            _tell_job(h, ident)
        _tell_department(h)
        event, state = await pulse.read()
        assert event == told
        said = [state]
        if told == "pulse":
            assert state["roles"] == ["staff"]
            for ident in (job, other):
                _tell_job(h, ident)
            _tell_department(h, "later")
            said.append(await pulse.read())
        else:
            with pytest.raises(StopAsyncIteration):
                await pulse.read()
        assert not [ident for ident in (job, other, rota["id"]) if ident in json.dumps(said)]

    _on_stream(h, monkeypatch, [job], scenario)


@BOTH
@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_check_still_going_ends_the_stream_after_a_change_of_role(h, monkeypatch, status):
    """Beside a finished one too."""
    _also_staff(h)
    rota = h.workspace()
    done, going = _job(h, rota), _job(h, rota)
    _ends(h, going, status)

    async def scenario(pulse):
        _ends(h, done)
        _access_goes(h, "role")
        _tell_job(h, done)
        assert await pulse.read() == ("error", {"retry": True})
        with pytest.raises(StopAsyncIteration):
            await pulse.read()

    _on_stream(h, monkeypatch, [done, going], scenario)


def test_a_finished_check_deleted_with_its_rota_leaves_the_stream_open(h, monkeypatch):
    job = _job(h, h.workspace())

    async def scenario(pulse):
        _ends(h, job)
        _tell_job(h, job)
        assert await pulse() == [{"scope": "jobs", "id": job}]
        with transaction(h.app.state.engine, write=True) as db:
            db.delete(db.get(m.Job, job))
        _tell_department(h)
        assert await pulse() == [LEAVE]

    _on_stream(h, monkeypatch, [job], scenario)


def test_a_listener_reconnect_is_never_hidden_by_the_next_named_event():
    """The stream reads at that moment, on a topic nothing was heard on yet: what was missed stays missing."""
    async def scenario():
        live.attach(asyncio.get_running_loop())
        try:
            for heard_before in (False, True):
                topic = f"department-{heard_before}"
                if heard_before:
                    live._bump(topic, LEAVE)
                seen = live.version((topic,))
                live.invalidate()
                live._bump(topic, LEAVE)
                assert live.changes_since((topic,), seen) is None
                seen = live.version((topic,))
                live._bump(topic, LEAVE)
                assert live.changes_since((topic,), seen) == [LEAVE]
        finally:
            live.detach(asyncio.get_running_loop())

    asyncio.run(scenario())


def test_stopping_a_listener_closes_its_connection_before_join(monkeypatch):
    class Connection:
        closed = False

        def close(self):
            self.closed = True

    class Listener:
        def __init__(self):
            self.joined = None

        def join(self, timeout):
            self.joined = timeout

    connection, listener = Connection(), Listener()
    monkeypatch.setattr(live, "_stop", threading.Event())
    monkeypatch.setattr(live, "_listener_connection", connection)
    monkeypatch.setattr(live, "_listener_thread", listener)

    live._stop_listener()

    assert connection.closed and listener.joined == 1
    assert live._listener_connection is None and live._listener_thread is None


def test_kept_job_stream_enforces_tenant_scoping_deleted_workspace_retry_and_pulse_fallback(h, monkeypatch):
    """Invariants 3 & 6: foreign job_id is 404, foreign department events never wake or leak into a
    kept job stream, deleting the unwatched job's workspace emits event:error so the client reconnects
    without the stale job_id, and /api/pulse serves as the tenant-scoped polling fallback."""
    workspace, job = generation_job(h)
    with transaction(h.app.state.engine, write=True) as db:
        orig_ws = db.get(m.Workspace, workspace["id"])
        orig_dept = db.get(m.Department, h.seed["department_id"])
        other_dept = m.Department(organisation_id=orig_dept.organisation_id, name="Foreign synthetic dept")
        db.add(other_dept)
        db.flush()
        other_ws = m.Workspace(
            department_id=other_dept.id, name="Foreign synthetic rota",
            starts_on=orig_ws.starts_on, ends_on=orig_ws.ends_on,
            created_by=orig_ws.created_by, last_edited_by=orig_ws.last_edited_by,
        )
        db.add(other_ws)
        db.flush()
        other_job = m.Job(
            department_id=other_dept.id, workspace_id=other_ws.id, kind="validation",
            status="queued", requested_by=orig_ws.created_by,
            input_fingerprint="f" * 64, input_snapshot={},
        )
        db.add(other_job)
        db.flush()
        foreign_dept_id, foreign_ws_id, foreign_job_id = other_dept.id, other_ws.id, other_job.id

    # Foreign job_id is rejected on /api/events; foreign workspace_id is rejected on /api/pulse.
    h.get("coordinator", f"/api/events?once=true&job_id={foreign_job_id}", status=404)
    h.get("coordinator", f"/api/pulse?workspace_id={foreign_ws_id}", status=404)
    # Staff cannot subscribe to a coordinator job_id.
    h.get("staff", f"/api/events?once=true&job_id={job['id']}", status=403)
    # Polling fallback works independently and returns current department state.
    poll = h.get("coordinator", "/api/pulse")
    assert poll["department_id"] == h.seed["department_id"]
    assert isinstance(poll["activity"], int)

    cookie = h.client("coordinator").cookies["rota_session"]
    endpoint = next(route.endpoint for route in h.app.routes if route.path == "/api/events")
    dept_id = h.seed["department_id"]
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def scenario():
        live.attach(asyncio.get_running_loop())
        try:
            request = Request(
                {"type": "http", "path": "/api/events",
                 "headers": [(b"cookie", f"rota_session={cookie}".encode())]},
                receive,
            )
            response = await endpoint(request, once=False, workspace_id=None, job_id=[job["id"]])
            body = response.body_iterator
            try:
                assert await anext(body) == ": connected\n\n"
                ev0, _ = _parse_sse(await anext(body))
                assert ev0 == "pulse"

                # Foreign department event must NOT wake this stream; own department event wakes it with only own change.
                live.changed(dept_id, scope="requests", id=None)
                live.changed(foreign_dept_id, scope="workspace", id=foreign_ws_id)
                live.changed(live.job_topic(foreign_dept_id, foreign_job_id), scope="jobs", id=foreign_job_id)
                await real_sleep(0)
                ev1, own_pulse = _parse_sse(await anext(body))
                assert ev1 == "pulse"
                assert own_pulse["department_id"] == dept_id
                assert own_pulse["changes"] == [{"scope": "requests", "id": None}]

                # If the unwatched job is deleted while the stream is still open,
                # the next tick emits event: error {"retry": true} so the client reconnects cleanly without job_id.
                with transaction(h.app.state.engine, write=True) as db:
                    db.delete(db.get(m.Job, job["id"]))
                live.changed(dept_id, scope="workspace", id=workspace["id"])
                await real_sleep(0)
                ev2, err_data = _parse_sse(await anext(body))
                assert ev2 == "error" and err_data == {"retry": True}
            finally:
                await body.aclose()
        finally:
            live.detach(asyncio.get_running_loop())

    asyncio.run(scenario())

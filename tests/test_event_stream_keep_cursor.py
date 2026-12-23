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

from starlette.requests import Request

from apps.api import live, models as m
from apps.api.db import transaction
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
                live._bump("eviction-a", {"scope": "inbox", "id": "a"})
                live._bump("eviction-b", {"scope": "inbox", "id": "b"})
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


def test_terminal_job_topic_is_dropped_after_its_final_event(h, monkeypatch):
    """A kept stream stops waiting on a job topic after the job leaves the running states."""
    _, job = generation_job(h)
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
                _, initial = _parse_sse(await anext(body))
                assert initial["changes"] is None

                with transaction(h.app.state.engine, write=True) as db:
                    db.get(m.Job, job["id"]).status = "succeeded"
                live.changed(live.job_topic(dept_id, job["id"]), scope="jobs", id=job["id"])
                await real_sleep(0)
                event, final = _parse_sse(await anext(body))
                assert event == "pulse"
                assert final["changes"] == [{"scope": "jobs", "id": job["id"]}]

                # A later event for the finished job must not wake this stream. The department topic remains live.
                live.changed(live.job_topic(dept_id, job["id"]), scope="jobs", id=job["id"])
                await real_sleep(0)
                try:
                    await asyncio.wait_for(anext(body), 0.1)
                except asyncio.TimeoutError:
                    pass
                else:
                    raise AssertionError("finished job topic remained subscribed")
            finally:
                await body.aclose()
        finally:
            live.detach(asyncio.get_running_loop())

    asyncio.run(scenario())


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

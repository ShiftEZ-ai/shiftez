"""Jobs and outbox events written while #4098 was live hold `_trace` and `phase_timings`. They still read and run."""
from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.worker import main as worker

TRACE = {"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01", "correlation_id": "synthetic-legacy-correlation"}


def test_rows_holding_trace_metadata_read_and_process(h):
    engine = h.app.state.engine
    workspace = h.workspace("Synthetic traced rota")
    job_id = h.command("coordinator", "job.create", {"kind": "validation", "workspace_id": workspace["id"]},
                       revision=workspace["revision"])["job"]["id"]
    notice = h.configure("department_content", {
        "name": "Synthetic traced notice", "description": "Synthetic body", "starts_on": "2020-01-01",
        "audience": {"everyone": True}, "notify": False}, role="coordinator")["record"]
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.status == "queued"
        job.read_metadata = {**job.read_metadata, "_trace": TRACE, "phase_timings": {"queue_wait_ms": 5.0}}
        event = m.Outbox(department_id=h.seed["department_id"], event_key=m.uid(), kind="announcement",
                         payload={"content_id": notice["id"], "revision": notice["revision"], "_trace": TRACE})
        db.add(event)
        db.flush()
        event_id = event.id

    def reads():
        with transaction(engine) as db:
            job, event = db.get(m.Job, job_id), db.get(m.Outbox, event_id)
            assert job.read_metadata["_trace"] == event.payload["_trace"] == TRACE  # the stored rows still hold it
            assert "_trace" not in record(event)["payload"]
            assert "read_metadata" not in record(job)
        for role, path in (("coordinator", f"/api/jobs/{job_id}"), ("coordinator", f"/api/jobs/{job_id}/status"),
                           ("coordinator", "/api/jobs"), ("operator", "/api/jobs"), ("operator", "/api/operations")):
            response = h.client(role).get(path)
            assert response.status_code == 200, (role, path, response.text)
            assert TRACE["correlation_id"] not in response.text and "_trace" not in response.text, (role, path)

    reads()
    assert worker.process_one(engine)
    with transaction(engine) as db:
        job, event = db.get(m.Job, job_id), db.get(m.Outbox, event_id)
        assert (job.status, job.error_code) == ("succeeded", None)
        assert (event.state, event.last_error) == ("available_in_app", None)
        assert db.query(m.Notification).filter_by(outbox_id=event_id).count()
    reads()

"""Tenant files are checked before multipart spooling, persistence and command receipt replay."""
from base64 import b64encode
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from starlette.requests import Request

from apps.api import models as m
from apps.api.commands import execute
from apps.api.data_regions import DataRegions, SINGLE_REGION
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import feedback, score_check, score_check_ai
from packages.contracts import schemas as s
from . import test_organisation_isolation as isolation
from .test_feedback_api import PNG, detail, screenshot, submit, update
from .test_score_check import internal_upload
from .test_score_check_ai import actor, enable, profile
from .test_score_check_frontend_api import upload
from .test_score_check_regions import assign

tenants = isolation.tenants
runtime = isolation.runtime

REMOTE = "other-private-region"
MESSAGE = "Synthetic confidential message"
NAME = "private-rota.csv"
DATA = b"Person,Date,Code,Clinic,Start,End\nStaff 02(test),2026-10-05,Clinical review session,Continuity clinic,08:00,12:00\n"
REPORT = {"kind": "problem", "message": MESSAGE, "route": "#planner"}
BLOCKED = "INCOMPATIBLE_DATA_REGION"


def refused(reply):
    assert reply["error"] == {
        "code": BLOCKED, "message": "This deployment cannot accept uploads for this organisation", "details": None,
    }
    assert "result" not in reply
    for marker in (REMOTE, NAME, MESSAGE, "residents.csv", "Staff 02", screenshot()["data"]):
        assert marker not in str(reply)


def denied(response):
    assert response.status_code == 409, response.text
    refused(response.json())


def unexpected(*args, **kwargs):
    pytest.fail("A refused upload reached multipart parsing, image decoding, notification or extraction")


def test_services_refuse_before_staging_any_writes_even_without_a_request_transaction():
    db = Mock(info={"rota_organisation_id": "owner"})
    db.execute.return_value.one_or_none.return_value = SimpleNamespace(data_region=REMOTE)
    who = SimpleNamespace(organisation_id="owner", department_id="department", identity_id="coordinator")
    settings = SimpleNamespace(data_regions=SINGLE_REGION)
    files = [{"file_name": NAME, "content_base64": b64encode(DATA).decode()}]
    for store, value in (
        (score_check.upload, s.Command(kind="score_check.upload", payload={"files": files})),
        (score_check.add_files, s.Command(kind="score_import.add_files", expected_revision=1,
                                         payload={"files": files, "import_id": str(uuid4())})),
        (feedback.create, {**REPORT, "screenshot": screenshot()}),
    ):
        with pytest.raises(Problem) as caught:
            store(db, who, value, settings)
        assert (caught.value.status, caught.value.code) == (409, BLOCKED)
    db.add.assert_not_called()
    db.flush.assert_not_called()


def evidence(h):
    with transaction(h.app.state.engine) as db:
        return (
            set(db.execute(select(m.ScoreCheckImportBatch.id, m.ScoreCheckImportBatch.revision,
                                  m.ScoreCheckImportBatch.privacy_acknowledged_at))),
            set(db.execute(select(m.ImportSource.id, m.ImportSource.content, m.ImportSource.extraction_job_id))),
            set(db.scalars(select(m.ScoreCheckExtractionJob.id))),
            set(db.execute(select(m.FeedbackReport.id, m.FeedbackReport.revision, m.FeedbackReport.occurrences,
                                  m.FeedbackReport.status, m.FeedbackReport.resolved_in, m.FeedbackReport.screenshot))),
            set(db.scalars(select(m.Outbox.event_key).where(m.Outbox.kind == "feedback"))),
            set(db.scalars(select(m.CommandReceipt.key))),
            set(db.scalars(select(m.AuditEvent.id).where(m.AuditEvent.action.in_(
                ["feedback.create", "score_check.upload", "score_import.upload", "score_import.add_files"])))),
        )


@pytest.mark.usefixtures("score_check_enabled")
class TestScoreUpload:
    def test_region_is_checked_before_multipart_spooling_and_both_receipt_reads(self, h, monkeypatch):
        client = h.client("coordinator")
        staff = h.client("staff")
        first, second = str(uuid4()), str(uuid4())
        assign(h, None)
        batch = upload(h, key=first)
        path = f"/api/score-imports/{batch['id']}/sources"
        fields = {"revision": str(batch["revision"])}
        files = {"files": (NAME, DATA, "text/csv")}
        assign(h, h.settings.data_regions.storage)
        added = client.post(path, files=files, data=fields, headers={"idempotency-key": second})
        assert added.status_code == 200, added.text
        assert len(added.json()["sources"]) == 2
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(m.ImportSource.content).where(m.ImportSource.file_name == NAME)) == DATA

        assign(h, REMOTE)
        before = evidence(h)
        with monkeypatch.context() as guard:
            guard.setattr(Request, "form", unexpected)
            assert staff.post("/api/score-imports", files=files).status_code == 403
            for key in (first, second):
                denied(client.get("/api/commands/" + key))
            refused(upload(h, key=first, status=409))
            refused(upload(h, status=409))
            for key in (second, str(uuid4())):
                denied(client.post(path, files=files, data=fields, headers={"idempotency-key": key}))
            denied(client.post("/api/bulk/leave-file", files={"file": (NAME, DATA)}))
        assert evidence(h) == before
        assign(h, None)
        assert upload(h, key=first) == batch
        assert client.get("/api/commands/" + second).json()["result"]["sources"] == added.json()["sources"]

    @pytest.mark.parametrize("append", [False, True])
    def test_writer_rechecks_after_multipart_before_consent_or_job_creation(self, h, monkeypatch, append):
        provider = profile(h, enabled=True)
        enable(h)
        client = h.client("coordinator")
        fields = {"profile_revision": str(provider["revision"]), "privacy_acknowledged": "true"}
        files = {"files": (NAME, DATA)}
        path = "/api/score-imports"
        if append:
            initial = client.post(path, files=files, data={**fields, "profile_id": provider["id"]},
                                  headers={"idempotency-key": str(uuid4())})
            assert initial.status_code == 200, initial.text
            batch = initial.json()
            path += f"/{batch['id']}/sources"
            fields["revision"] = str(batch["revision"])
        else:
            fields["profile_id"] = provider["id"]
        before = evidence(h)

        def move_after_admission(*args, **kwargs):
            assign(h, REMOTE)
            return execute(*args, **kwargs)

        key = str(uuid4())
        with monkeypatch.context() as guard:
            guard.setattr("apps.api.main.execute", move_after_admission)
            guard.setattr(score_check_ai, "queue_file", unexpected)
            denied(client.post(path, files=files, data=fields, headers={"idempotency-key": key}))
        assert evidence(h) == before
        assign(h, None)
        retry = client.post(path, files=files, data=fields, headers={"idempotency-key": key})
        assert retry.status_code == 200, retry.text
        assert len(retry.json()["sources"]) == (2 if append else 1)
        with transaction(h.app.state.engine) as db:
            assert len(list(db.scalars(select(m.ScoreCheckExtractionJob.id)))) == (2 if append else 1)

    def test_legacy_upload_rejects_new_files_and_replay_without_returning_extraction(self, h):
        key = str(uuid4())
        payload = {"files": [{"file_name": NAME, "content_base64": b64encode(DATA).decode()}]}
        saved = internal_upload(h, payload, key=key)
        assert saved["batch"]["files"][0]["file_name"] == NAME
        assign(h, REMOTE)
        before = evidence(h)
        for attempt in (key, str(uuid4())):
            reply = internal_upload(h, payload, key=attempt, status=409)
            assert reply["error"]["code"] == BLOCKED
            assert REMOTE not in str(reply) and NAME not in str(reply)
        denied(h.client("coordinator").get("/api/commands/" + key))
        assert evidence(h) == before


@pytest.mark.parametrize("image", [False, True])
def test_feedback_rejects_reports_duplicates_and_replay_before_side_effects(h, monkeypatch, image):
    client = h.client("staff")
    key, next_key = str(uuid4()), str(uuid4())
    body = {**REPORT, "screenshot": screenshot() if image else None}
    assign(h, None)
    first = client.post("/api/feedback", json=body, headers={"idempotency-key": key})
    assert first.status_code == 200, first.text
    root = first.json()["id"]
    update(h, detail(h, root), status="fixed", resolved_in="0.8.1")
    with transaction(h.app.state.engine) as db:
        assert db.get(m.FeedbackReport, root).screenshot == (PNG if image else None)

    assign(h, REMOTE)
    before = evidence(h)
    with monkeypatch.context() as guard:
        guard.setattr(feedback, "_image", unexpected)
        guard.setattr(feedback, "_notify", unexpected)
        denied(client.get("/api/commands/" + key))
        for attempt in (key, next_key):
            denied(client.post("/api/feedback", json=body, headers={"idempotency-key": attempt}))
        refused(h.command("staff", "feedback.create", {**body, "route": "#home"}, status=409))
    assert evidence(h) == before

    assign(h, h.settings.data_regions.storage)
    assert client.post("/api/feedback", json=body, headers={"idempotency-key": key}).json() == first.json()
    duplicate = client.post("/api/feedback", json=body, headers={"idempotency-key": next_key})
    assert duplicate.json()["matched_report_id"] == root
    restored = detail(h, root)
    assert restored["occurrences"] == 2 and restored["status"] == "new"


def test_service_reads_current_assignment_even_when_the_session_retains_a_legacy_owner(h):
    assign(h, None)
    with transaction(h.app.state.engine, write=True) as db:
        who = actor(h, db, "staff")
        bind_organisation(db, who.organisation_id)
        cached = db.get(m.Organisation, who.organisation_id)
        table = m.Organisation.__table__
        db.connection().execute(table.update().where(table.c.id == who.organisation_id).values(data_region=REMOTE))
        assert cached.data_region is None
        with pytest.raises(Problem) as caught:
            feedback.create(db, who, REPORT, h.settings)
        assert caught.value.code == BLOCKED
        assert db.scalar(select(m.FeedbackReport.id)) is None


def test_uploads_require_the_bound_departments_actual_owner(tenants):
    h, owner, other, _ = tenants
    regions = DataRegions(storage="local", rows=[{"key": "local"}, {"key": REMOTE}])
    object.__setattr__(h.settings, "data_regions", regions)
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = REMOTE
        db.get(m.Organisation, other["organisation_id"]).data_region = regions.storage
    refused(submit(h, status=409, screenshot=screenshot()))
    saved = submit(h, isolation.OTHER + "staff", screenshot=screenshot())
    with transaction(owner, write=True) as db:
        assert db.get(m.FeedbackReport, saved["id"]).department_id == other["department_id"]
        who = actor(h, db, "staff")
        bind_organisation(db, other["organisation_id"])
        # Even a matching actor and transaction cannot give the first department a different owner.
        forged = replace(who, organisation_id=other["organisation_id"])
        with pytest.raises(Problem) as caught:
            feedback.create(db, forged, REPORT, h.settings)
        assert caught.value.code == BLOCKED
        assert list(db.scalars(select(m.FeedbackReport.id))) == [saved["id"]]

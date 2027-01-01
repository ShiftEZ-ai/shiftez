"""Score Check record relationships on synthetic rows, without a database or a provider."""
from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy.dialects import postgresql, sqlite

from apps.api import live, models as m
from apps.api.errors import Problem
from apps.api.services import score_check, score_check_api
from apps.worker import score_check as worker
from packages.contracts import schemas as s


@pytest.fixture
def reading(monkeypatch):
    job = m.ScoreCheckExtractionJob(id="job", kind="extraction", source_id="source", department_id="here",
        profile_id="profile", profile_revision=1, requested_by="actor", state="running", revision=1,
        claim_token="lease", lease_expires_at=m.now() + timedelta(minutes=1), privacy_acknowledged_at=m.now())
    source = m.ImportSource(id="source", department_id="here", batch_id="batch", status="reading",
                            revision=1, extraction_job_id="job", sha256="a" * 64, format="png")
    batch = m.ScoreCheckImportBatch(id="batch", department_id="here", status="reading", revision=1)
    profile = m.AiProviderProfile(id="profile", department_id="here", enabled=True, key_ciphertext="synthetic",
                                  revision=1, kind="openai_chat", model="synthetic")
    department = m.Department(id="here", organisation_id="org", score_check_enabled=True, ai_enabled=True)
    rows = (job, source, batch, profile, department, m.Identity(id="actor", disabled=False))
    by_id = {(type(row), row.id): row for row in rows}
    db = Mock(info={"rota_organisation_id": "org"})
    db.get.side_effect = lambda cls, key: by_id.get((cls, key))
    db.scalars.side_effect = lambda query: [source] if query.column_descriptions[0]["entity"] is m.ImportSource else []
    monkeypatch.setattr(worker, "current_roles", lambda *_: {"coordinator"})
    return db, job, source, batch


def values(*rows):
    return deepcopy([{c.key: getattr(row, c.key) for c in row.__table__.columns} for row in rows])


@pytest.mark.parametrize("fault", ["foreign", "source", "batch", "reassigned", "removed", "saved", "discarded"])
@pytest.mark.parametrize("error", ["SCORE_SOURCE_CHANGED", None])
def test_rejected_file_is_unchanged_on_failure_or_late_success(reading, fault, error):
    db, job, source, batch = reading
    if fault in {"foreign", "source"}:
        source.department_id = "elsewhere"
    if fault in {"foreign", "batch"}:
        batch.department_id = "elsewhere"
    if fault == "reassigned":
        source.extraction_job_id = "replacement"
    if fault == "removed":
        source.removed_at = m.now()
    if fault in {"saved", "discarded"}:
        batch.status = fault
    before = values(source, batch)
    with pytest.raises(Problem) as refused:
        worker._context(db, job)
    assert refused.value.code == "SCORE_SOURCE_CHANGED"
    worker._store(db, job, {"files": [{}], "assignments": []}, error)
    assert values(source, batch) == before
    assert (job.state, job.error_code, job.result) == ("failed", "SCORE_SOURCE_CHANGED", {})
    assert job.lease_expires_at is None and job.completed_at is not None
    assert [topic for topic, _ in db.info["_live_changes"]] == [live.job_topic("here", "job")]


@pytest.mark.parametrize(("error", "status", "batch_status"), [
    ("SCORE_AI_CONSENT", "failed", "failed"), (None, "ready", "check")])
def test_current_file_and_batch_finish_together(reading, error, status, batch_status):
    db, job, source, batch = reading
    assert worker._context(db, job)[2:] == (source, batch)
    reply = {"files": [{}], "assignments": []}
    worker._store(db, job, reply, error)
    assert (job.state, job.error_code) == ("failed" if error else "completed", error)
    assert (source.status, source.error_code, source.revision, batch.status) == (status, error, 2, batch_status)
    assert source.extraction == (None if error else reply)
    assert job.result == ({} if error else {"assignments": 0, "unparsed": 0})


@pytest.mark.parametrize("state", ["queued", "running", "failed"])
@pytest.mark.parametrize("change", [{}, {"department_id": "sibling"}, {"source_id": "different"}, {"kind": "test"}])
def test_restore_trusts_only_the_files_own_reading(reading, state, change):
    db, job, source, _ = reading
    job.state, job.error_code = state, "SCORE_PROVIDER_INTERRUPTED"
    for key, value in change.items():
        setattr(job, key, value)
    before = values(job)
    restored = score_check_api._restore_reading(db, source)
    if change:
        assert restored and (source.status, source.error_code) == ("failed", "SCORE_READING_INTERRUPTED")
    elif state == "failed":
        assert restored and (source.status, source.error_code) == ("failed", job.error_code)
    else:
        assert not restored and (source.status, source.error_code) == ("reading", None)
    assert values(job) == before


def sql(query, dialect):
    return str(query.compile(dialect=dialect, compile_kwargs={"literal_binds": True})).split("WHERE ")[-1]


@pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect()])
def test_batch_queries_require_both_department_and_batch(reading, dialect):
    db, _, _, batch = reading
    for lookup, table in ((score_check._sources, "import_sources"), (score_check._decisions, "score_check_gap_decisions")):
        lookup(db, batch)
        where = sql(db.scalars.call_args.args[0], dialect)
        assert f"{table}.batch_id = 'batch'" in where
        assert f"{table}.department_id = 'here'" in where

    db.scalar.return_value = None
    with pytest.raises(Problem) as missing:
        score_check._gap_source(db, batch, {"source_id": "outside"})
    assert missing.value.code == "NOT_FOUND"
    gap = sql(db.scalar.call_args.args[0], dialect)
    assert "import_sources.id = 'outside'" in gap and "import_sources.removed_at IS NULL" in gap

    db.execute.return_value.one.return_value = (0, s.SCORE_CHECK_LIMITS["files"])
    with pytest.raises(Problem) as full:
        score_check._read_files(db, None, batch, [object()], None)
    assert full.value.code == "UPLOAD_LIMIT"
    totals = sql(db.execute.call_args.args[0], dialect)
    for where in (gap, totals):
        assert "import_sources.batch_id = 'batch'" in where and "import_sources.department_id = 'here'" in where
    assert "removed_at" not in totals  # Removed files still count towards the upload limits.


def test_lease_cannot_follow_a_job_into_another_department(reading):
    db, job, *_ = reading
    claim = {"id": job.id, "token": job.claim_token, "department_id": job.department_id}
    assert worker._current(db, claim) is job
    job.department_id = "sibling"
    with pytest.raises(Problem) as refused:
        worker._current(db, claim)
    assert refused.value.code == "SCORE_JOB_LEASE"


@pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect()])
def test_only_owned_pending_calls_can_be_finished(reading, monkeypatch, dialect):
    db, job, source, _ = reading
    claim = {"id": job.id, "token": job.claim_token, "department_id": job.department_id}
    monkeypatch.setattr(worker, "retry_write", lambda engine, write: write(db))
    event = {"attempt": 1, "result": "valid", "profile_id": job.profile_id, "file_sha256": source.sha256,
             "kind": "openai_chat", "model": "synthetic", "input_tokens": 3}
    db.scalar.return_value = None
    with pytest.raises(Problem) as refused:
        worker._audit(None, claim, event)
    assert refused.value.code == "SCORE_PROVIDER_AUDIT"
    completion = sql(db.scalar.call_args.args[0], dialect)
    assert "ai_calls.attempt = 1" in completion

    worker._store(db, job, None, "SCORE_PROVIDER_INTERRUPTED")
    cleanup, = [sql(call.args[0], dialect) for call in db.scalars.call_args_list
                if call.args[0].column_descriptions[0]["entity"] is m.AiCall]
    for where in (cleanup, completion):
        for field, expected in (("job_id", "job"), ("department_id", "here"), ("profile_id", "profile"),
                                ("actor_id", "actor"), ("result", "pending")):
            assert f"ai_calls.{field} = '{expected}'" in where


def test_even_an_unrelated_reservation_prevents_a_repeat(reading, monkeypatch):
    db, job, source, _ = reading
    claim = {"id": job.id, "token": job.claim_token, "department_id": job.department_id}
    monkeypatch.setattr(worker, "retry_write", lambda engine, write: write(db))
    db.scalar.return_value = "reserved"
    with pytest.raises(Problem) as refused:
        worker._audit(None, claim, {"attempt": 1, "result": "started", "profile_id": job.profile_id,
                                    "kind": "openai_chat", "model": "synthetic", "file_sha256": source.sha256})
    assert refused.value.code == "SCORE_PROVIDER_INTERRUPTED"
    where = sql(db.scalar.call_args.args[0], postgresql.dialect())
    assert "ai_calls.job_id = 'job'" in where and "department_id" not in where and "attempt" not in where
    db.add.assert_not_called()


@pytest.mark.parametrize("change", [{"profile_id": "other"}, {"file_sha256": "b" * 64},
                                     {"kind": "another"}, {"model": "different"}])
def test_a_changed_provider_or_file_is_refused_before_reservation(reading, monkeypatch, change):
    db, job, source, _ = reading
    claim = {"id": job.id, "token": job.claim_token, "department_id": job.department_id}
    monkeypatch.setattr(worker, "retry_write", lambda engine, write: write(db))
    db.scalar.return_value = None
    with pytest.raises(Problem) as refused:
        worker._audit(None, claim, {"attempt": 1, "result": "started", "profile_id": job.profile_id,
            "kind": "openai_chat", "model": "synthetic", "file_sha256": source.sha256, **change})
    assert refused.value.code == "SCORE_PROVIDER_AUDIT"
    db.add.assert_not_called()


def test_a_valid_repair_keeps_the_original_attribution_and_usage(reading, monkeypatch):
    db, job, source, _ = reading
    claim = {"id": job.id, "token": job.claim_token, "department_id": job.department_id}
    monkeypatch.setattr(worker, "retry_write", lambda engine, write: write(db))
    for attempt, result in ((1, "invalid"), (2, "valid")):
        event = {"attempt": attempt, "profile_id": job.profile_id, "kind": "openai_chat",
                 "model": "synthetic", "file_sha256": source.sha256}
        db.scalar.return_value = None
        worker._audit(None, claim, {**event, "result": "started"})
        call = db.add.call_args.args[0]
        assert (call.job_id, call.department_id, call.profile_id, call.actor_id) == ("job", "here", "profile", "actor")
        assert (call.result, call.file_sha256, call.attempt) == ("pending", source.sha256, attempt)
        db.scalar.return_value = call
        worker._audit(None, claim, {**event, "result": result, "input_tokens": 3, "output_tokens": 2, "duration_ms": 7})
        assert (call.result, call.input_tokens, call.output_tokens, call.duration_ms) == (result, 3, 2, 7)
        assert call.completed_at is not None
    assert db.add.call_count == 2


@pytest.mark.parametrize("owned", [False, True])
def test_expired_job_is_never_requeued_after_a_reservation(reading, owned):
    db, job, source, _ = reading
    job.lease_expires_at = m.now() - timedelta(seconds=1)
    call = m.AiCall(job_id=job.id, department_id="here" if owned else "sibling", profile_id=job.profile_id,
                    actor_id=job.requested_by, attempt=1, result="pending")
    before = values(call)
    db.get_bind.return_value.get_execution_options.return_value = {"rota_write_settings": Mock(worker_batch_size=1)}
    rows = {m.ScoreCheckExtractionJob: [job], m.ImportSource: [source], m.AiCall: [call] if owned else []}
    db.scalars.side_effect = lambda query: rows.get(query.column_descriptions[0]["entity"], [])
    db.scalar.side_effect = ["reservation", None]
    assert worker.claim_job(db, "org") is None
    check = sql(db.scalar.call_args_list[0].args[0], postgresql.dialect())
    assert "ai_calls.job_id = 'job'" in check and "department_id" not in check
    assert (job.state, job.error_code, source.status) == ("failed", "SCORE_PROVIDER_INTERRUPTED", "failed")
    if owned:
        assert (call.result, call.error_code) == ("error", job.error_code) and call.completed_at is not None
    else:
        assert values(call) == before

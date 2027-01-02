"""Read back the latest identity while the verified capture stays with its creating edit."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from apps.api import models as m, snapshots, workspace_baselines as baselines
from apps.api.db import transaction
from apps.api.errors import Problem
from .test_published_change_single_edit_perf import _seed_published_rota

both = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)


@pytest.fixture
def capture(monkeypatch):
    workspace = m.Workspace(id="draft", revision=3)
    payload = {"departments": {"dept": {}}}
    row = m.WorkspaceBaseline(id="new", workspace_id=workspace.id, workspace_revision=workspace.revision,
                              schema_version=1, included_sources=[], canonical_payload=payload,
                              payload_hash=snapshots.snapshot_hash(payload))
    monkeypatch.setattr(baselines, "capture", lambda *args, **kwargs: row)
    db = Mock(info={})
    db.scalar.return_value = row
    db.execute.return_value.first.return_value = SimpleNamespace(
        id=row.id, workspace_id=row.workspace_id, workspace_revision=row.workspace_revision, payload_hash=row.payload_hash)
    return db, workspace, row


def test_capture_confirms_latest_without_selecting_the_payload(capture):
    db, workspace, row = capture
    assert baselines.capture_draft_baseline(db, workspace, "actor") is row
    queries = [args[0] for reader in (db.execute, db.scalar) for args, _ in reader.call_args_list]
    assert len(queries) == 1
    assert set(queries[0].selected_columns.keys()) == {"id", "workspace_id", "workspace_revision", "payload_hash"}
    assert baselines.baseline_rows(db)[workspace.id, workspace.revision] is row


@pytest.mark.parametrize("different", ["missing", "id", "workspace_id", "workspace_revision", "payload_hash"])
def test_capture_refuses_missing_or_stale_readback(capture, different):
    db, workspace, _ = capture
    if different == "missing":
        db.execute.return_value.first.return_value = None
        db.scalar.return_value = None
    else:
        setattr(db.execute.return_value.first.return_value, different, "different")
    with pytest.raises(Problem) as error:
        baselines.capture_draft_baseline(db, workspace, "actor")
    assert error.value.code == "BASELINE_CAPTURE_FAILED"
    assert not baselines.baseline_rows(db)


def test_matching_identity_still_requires_an_intact_payload(capture):
    db, workspace, row = capture
    row.canonical_payload["departments"].clear()
    with pytest.raises(Problem) as error:
        baselines.capture_draft_baseline(db, workspace, "actor")
    assert error.value.code == "BASELINE_INVALID"
    assert not baselines.baseline_rows(db)


@both
def test_rolled_back_capture_cannot_supply_the_next_edit(h):
    draft = h.workspace("Baseline savepoint")
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        original, payload = snapshots._verified_baseline(db, workspace)
        point = db.begin_nested()
        workspace.revision += 1
        replacement = baselines.capture_draft_baseline(db, workspace, workspace.created_by)
        assert replacement.id != original.id
        assert snapshots._verified_baseline(db, workspace)[0] is replacement
        point.rollback()
        # Repeat the same revision on a real edit, after the proposed baseline was discarded.
        workspace.revision += 1
        assert snapshots._verified_baseline(db, workspace) == (original, payload)


@both
def test_first_cancellation_keeps_the_verified_capture_in_each_pass(h, monkeypatch):
    publication, shifts = _seed_published_rota(h, n_days=1)
    captures, rereads = [], []
    original_capture, original_read = baselines.capture_draft_baseline, baselines.latest_for_verified

    def saved(*args, **kwargs):
        row = original_capture(*args, **kwargs)
        captures.append((row.workspace_id, row.id, row.payload_hash))
        return row

    def read(db, workspace_id, organisation_id):
        rereads.append(workspace_id)
        return original_read(db, workspace_id, organisation_id)

    monkeypatch.setattr(baselines, "capture_draft_baseline", saved)
    monkeypatch.setattr(baselines, "latest_for_verified", read)
    change = h.command("coordinator", "publication.change", {
        "kind": "cancel", "shift_id": shifts[0]["id"], "reason": "Cancel one published duty",
    }, target=publication, hydrate_validation=False)
    draft = change["workspace"]
    assert [item[0] for item in captures] == [draft["id"], draft["id"]]
    assert draft["id"] not in rereads
    committed = captures[-1]
    with transaction(h.app.state.engine) as db:
        baseline = baselines.latest(db, draft["id"])
        assert (baseline.workspace_id, baseline.id, baseline.payload_hash) == committed
        assert baselines.verify(baseline) == baseline.canonical_payload
        assert db.scalar(select(m.Shift.cancelled).where(m.Shift.workspace_id == draft["id"])) is True
        assert db.scalar(select(m.ChangeSet.id).where(m.ChangeSet.workspace_id == draft["id"]))
        assert db.scalar(select(m.AuditEvent.id).where(
            m.AuditEvent.action == "publication.change", m.AuditEvent.target_id == publication))
    h.command("coordinator", "publication.change.undo", {
        "change_id": change["change"]["id"], "reason": "Restore the published duty",
    }, target=publication, revision=draft["revision"], hydrate_validation=False)
    with transaction(h.app.state.engine) as db:
        assert baselines.latest(db, draft["id"]).id == committed[1]
        assert db.scalar(select(m.Shift.cancelled).where(m.Shift.workspace_id == draft["id"])) is False

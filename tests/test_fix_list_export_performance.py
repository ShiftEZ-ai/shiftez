"""An export may reuse compact causes, never a previous reader's authority or file."""
import time
import zipfile
from collections import OrderedDict
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.errors import Problem
from apps.api.services import duty_relative, finding_privacy, planning_groups, rota_summary, schedule_export
from packages.domain import rota_summary as domain


class _Engine:
    def __init__(self):
        self.pool = Mock()


@pytest.fixture
def export_case(monkeypatch):
    monkeypatch.setattr(schedule_export, "_EXPORT_SUMMARIES", OrderedDict(), raising=False)
    workspace = m.Workspace(
        id="rota", department_id="dept", name="Synthetic", revision=3, content_revision=2,
        created_by="planner", starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
        access_version_id="access", status="draft", accepted_issues=[], rule_adjustments=[], target_overrides=[],
        access_version=m.WorkspaceAccessVersion(id="access", workspace_id="rota", visibility="shared",
                                                purpose="alternative", revision=1),
    )
    actor = Actor("planner", "dept", "org", "Synthetic", frozenset({"coordinator"}), None, "session")
    engine, audits = _Engine(), []
    db = SimpleNamespace(info={}, new=[], dirty=[], deleted=[], get_bind=lambda: SimpleNamespace(engine=engine),
                         get=lambda *_args, **_kw: workspace, add=audits.append)
    check = {
        "findings": [{"code": "MAX_DUTIES", "severity": "error", "message": "Synthetic duty limit",
                      "person_id": "person", "rule_id": "rule", "detail": None}],
        "coverage": [], "evaluated_at": "2026-10-04T07:00:00+00:00", **rota_summary.NO_CHECK_JOB,
    }
    live = Mock(return_value=("fingerprint", check, [], check["evaluated_at"]))
    monkeypatch.setattr(rota_summary, "summary_check", live)
    builds = Mock(wraps=domain.fix_list)
    monkeypatch.setattr(domain, "fix_list", builds)
    groups = Mock(return_value=[])
    monkeypatch.setattr(planning_groups, "load_groups", groups)
    review = Mock(side_effect=lambda _db, _ws, result, **_kw: result)
    monkeypatch.setattr(planning_groups, "review_projection", review)
    monkeypatch.setattr(duty_relative, "rota_notices", lambda *_: {workspace.id: []})

    def download(reader=actor, **options):
        return schedule_export.fix_list_export(db, reader, workspace.id, **options)

    return SimpleNamespace(workspace=workspace, actor=actor, db=db, engine=engine, audits=audits,
                           check=check, live=live, builds=builds, groups=groups, review=review, download=download)


@pytest.mark.unit
def test_repeated_downloads_reuse_causes_across_formats_but_audit_each_request(export_case):
    case = export_case
    cold = case.download(correlation_id="first")
    warm = case.download(correlation_id="second")
    html = case.download(export_format="html", stylesheet_url="/print.css", correlation_id="third")
    assert cold.body == warm.body and cold.headers == warm.headers
    assert cold.headers["x-diagnostics-total-causes"] == "1"
    assert b"/print.css" in html.body
    assert case.live.call_count == 3
    assert [a.correlation_id for a in case.audits] == ["first", "second", "third"]
    assert all(a.action == "schedule.export" and a.target_id == "rota" for a in case.audits)
    assert [a.detail["format"] for a in case.audits] == ["csv", "csv", "html"]
    assert case.builds.call_count == 1
    case.groups.assert_not_called()
    case.review.assert_not_called()


@pytest.mark.unit
def test_warm_export_rechecks_root_name_before_rendering_title_and_filename(export_case):
    case = export_case
    root = "Ward · swap week"
    case.workspace.name = f"{root} · swap Synthetic peer"
    case.db.execute = Mock()
    case.db.execute.return_value.all.side_effect = [[(case.workspace.id, root)], []]

    verified = case.download(export_format="html")
    unverified = case.download(export_format="html")
    assert root.encode() in verified.body
    assert "Ward-swap-week" in verified.headers["content-disposition"]
    assert "Ward — Reconciled diagnostics".encode() in unverified.body
    assert "rota-diagnostics-Ward-2026" in unverified.headers["content-disposition"]
    for response in (verified, unverified):
        assert b"Synthetic peer" not in response.body
        assert "Synthetic-peer" not in response.headers["content-disposition"]
    case.builds.assert_called_once()


@pytest.mark.unit
@pytest.mark.parametrize("fmt", ["csv", "html", "xlsx"])
def test_export_matches_full_fix_list_bytes_and_headers(export_case, monkeypatch, fmt):
    case = export_case
    # Hold the ZIP member timestamps fixed so two independently rendered workbooks compare byte for byte.
    monkeypatch.setattr(zipfile, "time", SimpleNamespace(time=lambda: 1791097200, localtime=time.gmtime))
    full = rota_summary.workspace_fix_list(case.db, case.actor, case.workspace)
    options = dict(export_format=fmt, level="must", sort="new", stylesheet_url="/print.css")
    expected = schedule_export._diagnostics_response(
        full["causes"], title="Synthetic — Reconciled diagnostics", file_label="Synthetic",
        kind="diagnostics", first=case.workspace.starts_on, last=case.workspace.ends_on,
        metadata={"group_version_id": "", "workspace_id": "rota", "revision": 3, "fingerprint": "fingerprint"},
        **options,
    )
    assert case.download(level="could").headers["x-diagnostics-total-causes"] == "0"
    actual = case.download(**options)
    assert actual.body == expected.body and actual.headers == expected.headers
    assert actual.headers["x-diagnostics-total-causes"] == "1"
    assert case.builds.call_count == 2  # full read and first export


@pytest.mark.unit
def test_same_version_still_rechecks_evidence_policy_ownership_group_and_stale_pins(export_case, monkeypatch):
    case = export_case
    case.check["findings"][0].update(code="MIN_REST", rule_id="synthetic-rest-rule")
    case.groups.return_value = [{"id": "group"}]
    policies = Mock(return_value={"synthetic-rest-rule": ("dept", "Synthetic rest", {})})
    monkeypatch.setattr(finding_privacy, "_lookup_policies", policies)
    original = case.download(group_version_id="group")
    assert b"synthetic-rest-rule" in original.body
    policies.return_value = {"synthetic-rest-rule": ("another-department", "Synthetic rest", {})}
    redacted = case.download(group_version_id="group")
    assert b"synthetic-rest-rule" not in redacted.body
    assert case.builds.call_count == 1
    case.groups.return_value = []
    for params, code in [({"group_version_id": "group"}, "GROUP_VERSION_SCOPE"),
                         ({"revision": 2}, "STALE_REVISION"), ({"fingerprint": "old"}, "STALE_INPUTS")]:
        with pytest.raises(Problem) as error:
            case.download(**params)
        assert error.value.code == code
    assert len(case.audits) == 2
    case.check["findings"].clear()
    assert case.download().headers["x-diagnostics-total-causes"] == "0"
    assert case.builds.call_count == 2


@pytest.mark.unit
def test_reuse_is_bound_to_live_reader_database_workspace_and_access_version(export_case):
    case = export_case
    original = case.download()
    variants = [
        {"identity_id": "peer"}, {"roles": frozenset({"coordinator", "approver"})},
        {"organisation_id": "other"}, {"person_id": "linked"}, {"support_grant_id": "support"},
        {"agent_grant_id": "agent"}, {"session_id": "new-session"}, {"is_test": True},
    ]
    for changes in variants:
        case.builds.reset_mock()
        assert case.download(replace(case.actor, **changes)).body == original.body
        assert case.download().body == original.body
        case.builds.assert_called_once()
    for target, attr, value in [(case.engine, "pool", Mock()), (case.workspace, "revision", 4),
                                (case.workspace, "content_revision", 3), (case.workspace.access_version, "revision", 2),
                                (case.workspace, "department_id", "other-dept")]:
        case.builds.reset_mock()
        setattr(target, attr, value)
        case.download(replace(case.actor, department_id=case.workspace.department_id))
        case.builds.assert_called_once()
    case.builds.reset_mock()
    case.workspace.id = case.workspace.access_version.workspace_id = "another-rota"
    case.download(replace(case.actor, department_id=case.workspace.department_id))
    case.builds.assert_called_once()


@pytest.mark.unit
def test_switch_to_private_refuses_previous_reader_and_omits_target_from_audit(export_case):
    case = export_case
    peer = replace(case.actor, identity_id="peer")
    case.download(peer)
    case.download()
    case.workspace.access_version.visibility = "private"
    with pytest.raises(Problem) as hidden:
        case.download(peer)
    assert hidden.value.status == 404
    with pytest.raises(Problem) as revoked:
        case.download(replace(case.actor, roles=frozenset({"staff"})))
    assert revoked.value.status == 403
    for _ in range(2):
        case.download()
        assert case.audits[-1].detail == {"private": True}
        assert case.audits[-1].target_id is None
    assert case.builds.call_count == 4
    assert len(case.audits) == 4


@pytest.mark.unit
def test_reuse_expires_without_sliding_and_bypasses_writes_and_oversized_entries(export_case, monkeypatch):
    case = export_case
    now = Mock(return_value=0)
    monkeypatch.setattr(schedule_export, "monotonic", now)
    case.download()
    now.return_value = schedule_export._EXPORT_TTL_SECONDS - 1
    case.download()
    assert case.builds.call_count == 1
    now.return_value += 1
    case.download()
    assert case.builds.call_count == 2
    case.db.dirty.append(case.workspace)
    case.download()
    case.db.dirty.clear()
    case.db.info["_snapshot_input_revisions"] = {"org"}
    case.download()
    assert case.builds.call_count == 4
    case.db.info.clear()
    monkeypatch.setattr(schedule_export, "_EXPORT_ENTRY_BYTES", 1)
    case.workspace.revision += 1
    case.download()
    case.download()
    assert case.builds.call_count == 6


@pytest.mark.unit
def test_reuse_evicts_the_least_recently_used_scope(export_case, monkeypatch):
    case = export_case
    monkeypatch.setattr(schedule_export, "_EXPORT_SLOTS", 2)
    peer = replace(case.actor, identity_id="peer")
    case.download()
    case.download(peer)
    case.download()
    case.download(replace(case.actor, identity_id="third"))
    case.builds.reset_mock()
    case.download()
    case.builds.assert_not_called()
    case.download(peer)
    case.builds.assert_called_once()


@pytest.mark.integration
@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_group_download_rechecks_effective_version_and_active_grants(h, monkeypatch):
    from sqlalchemy import select
    from apps.api.db import transaction
    from .governance_support import identity
    from .test_planning_groups_drafts import REASON, group

    reader_id = identity(h, "export-reader", ["auditor", "staff"])
    workspace = h.shift(h.workspace(), people=[])["workspace"]
    workspace = h.lifecycle(workspace, "validate")["workspace"]
    version = group(h)
    reader = h.client("export-reader")
    path = f"/api/workspaces/{workspace['id']}/fix-list"
    query = {"group_version_id": version["id"]}
    full = reader.get(path, params=query)
    assert full.status_code == 200, full.text
    causes = full.json()["causes"]
    assert causes and all(cause["attribution"] for cause in causes)
    url = path + "/export"
    first = reader.get(url, params=query)
    assert first.status_code == 200, first.text
    assert all(cause["id"].encode() in first.content for cause in causes)
    assert version["id"].encode() in first.content

    # Exercise real request sessions, including the independent audit commit after each download.
    builds = Mock(wraps=domain.fix_list)
    monkeypatch.setattr(domain, "fix_list", builds)
    second = reader.get(url, params=query)
    assert second.status_code == 200 and second.content == first.content
    builds.assert_not_called()
    h.command("admin", "planning_group.update", {"definition": {
        **version["definition"], "name": "Replacement group"}, "reason": REASON},
        version["group_id"], version["revision"])
    outdated = reader.get(url, params=query)
    assert outdated.status_code == 422 and outdated.json()["error"]["code"] == "GROUP_VERSION_SCOPE"

    with transaction(h.app.state.engine, write=True) as db:
        events = list(db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.actor_id == reader_id, m.AuditEvent.action == "schedule.export",
            m.AuditEvent.target_id == workspace["id"])))
        assert len(events) == 2 and events[0].correlation_id != events[1].correlation_id
        assert all(event.detail["filters"] == query for event in events)
        grant = db.scalar(select(m.RoleBinding).where(
            m.RoleBinding.identity_id == reader_id, m.RoleBinding.role == "auditor"))
        grant.revoked = True
        grant_id = grant.id
    assert reader.get(url).status_code == 403
    with transaction(h.app.state.engine, write=True) as db:
        grant = db.get(m.RoleBinding, grant_id)
        grant.revoked = False
        grant.ends_on = date(2021, 1, 1)
    assert reader.get(url).status_code == 403

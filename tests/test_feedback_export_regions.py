"""Feedback previews stay local. Only an approved repository may receive a create or recovery request."""
from datetime import date
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.data_regions import DataRegions
from apps.api.db import transaction
from apps.api.services import feedback, github_integrations
from .test_feedback_api import submit
from .test_feedback_github_recovery import ISSUE, REPO, TOKEN, export, setup as setup_environment
from .test_github_integrations import configure, connect, read
from . import test_organisation_isolation as isolation

tenants = isolation.tenants
runtime = isolation.runtime

COMMAND = "feedback.export_github"
REMOTE = "south-private"
APP_REPO = "Synthetic/Department-Feedback"
APP_TOKEN = "AppOpaqueFictionalCredential"
MESSAGE = "FictionalPrivateDiagnostics"


def registry(*local, remote=()):
    def providers(repos):
        return [{"kind": "github", "target": repo.lower()} for repo in repos]

    return DataRegions(storage="default", rows=(
        {"key": "default", "providers": providers(local)},
        {"key": REMOTE, "providers": providers(remote)},
    ))


@pytest.fixture
def github(monkeypatch):
    remote = Mock()
    remote.create.return_value = ISSUE
    remote.find.return_value = ISSUE
    monkeypatch.setattr(feedback, "create_github_issue", remote.create)
    monkeypatch.setattr(feedback, "find_github_issue", remote.find)
    monkeypatch.setattr(github_integrations, "check_repository", lambda *args: (True, None))
    return remote


def refused(reply):
    assert reply["error"]["code"] == "INCOMPATIBLE_DATA_REGION"
    assert reply["error"]["details"] is None
    assert all(text not in str(reply) for text in (REMOTE, REPO, APP_REPO, TOKEN, APP_TOKEN, MESSAGE))
    assert "body" not in reply and "result" not in reply


def assert_uncommitted(h, report_id, key, reservation=None):
    with transaction(h.app.state.engine) as db:
        report = db.get(m.FeedbackReport, report_id)
        assert report.github_export_repo == reservation and report.github_issue_url is None
        assert db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.key == key)) is None


@pytest.mark.parametrize("app", [False, True], ids=["environment", "department"])
def test_denied_destination_does_not_reserve_or_fall_back_and_can_be_corrected(h, github, app):
    report_id = setup_environment(h, f"{MESSAGE} {TOKEN} {APP_TOKEN}" if app else f"{MESSAGE} {TOKEN}")
    repo, token = (APP_REPO, APP_TOKEN) if app else (REPO, TOKEN)
    if app:
        configure(h)
        connect(h, repo=repo, token=token)
    # Approving only the fallback must not allow an unapproved department override.
    configure(h, data_regions=registry(REPO if app else REPO + "-other", remote=[repo]))
    payload = {"id": report_id, "include_message": True}
    preview = h.command("operator", COMMAND, payload)
    assert preview["configured"] and MESSAGE in preview["body"]
    assert token not in str(preview) and TOKEN not in str(preview)
    key = str(uuid4())
    create = {**payload, "create_issue": True}
    refused(h.command("operator", COMMAND, create, key=key, status=409))
    assert github.mock_calls == []
    assert_uncommitted(h, report_id, key)
    if app:
        assert read(h)["last_used_at"] is None

    configure(h, data_regions=registry(repo))
    github.create.return_value = f"https://github.com/{repo}/issues/42"
    result = h.command("operator", COMMAND, create, key=key)
    assert result["github_issue_url"] == github.create.return_value
    assert result["body"] == preview["body"]
    github.create.assert_called_once_with(repo, token, preview["title"], preview["body"])
    if app:
        assert read(h)["last_used_at"] is not None
    # Existing links and local receipt reads need no outbound provider.
    configure(h, data_regions=registry())
    assert h.command("operator", COMMAND, create, key=key) == result
    assert export(h, report_id)["github_issue_url"] == result["github_issue_url"]
    github.create.assert_called_once()
    github.find.assert_not_called()


def test_recovery_rechecks_approval_and_preserves_uncertainty(h, github):
    report_id = setup_environment(h)
    configure(h, data_regions=registry(REPO))
    key = str(uuid4())
    github.create.side_effect = httpx.ReadTimeout("synthetic timeout")
    assert export(h, report_id, status=502, key=key)["error"]["code"] == "FEEDBACK_GITHUB_UNCERTAIN"
    configure(h, data_regions=registry())
    refused(export(h, report_id, status=409, key=key))
    assert_uncommitted(h, report_id, key, REPO)
    github.find.assert_not_called()
    configure(h, data_regions=registry(REPO))
    assert export(h, report_id, key=key)["github_issue_url"] == ISSUE
    assert export(h, report_id, key=key)["github_issue_url"] == ISSUE
    github.create.assert_called_once()
    github.find.assert_called_once_with(REPO, TOKEN, report_id)


@pytest.mark.parametrize("create", [False, True], ids=["preview", "issue"])
def test_incompatible_storage_blocks_new_exports_and_both_receipt_reads(h, github, create):
    report_id = setup_environment(h, MESSAGE)
    configure(h, data_regions=registry(REPO))
    payload = {"id": report_id, "include_message": True, "create_issue": create}
    key = str(uuid4())
    original = h.command("operator", COMMAND, payload, key=key)
    assert MESSAGE in original["body"]
    github.reset_mock()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = REMOTE
    h.command("staff", COMMAND, payload, status=403)
    refused(h.command("operator", COMMAND, payload, status=409))
    refused(h.command("operator", COMMAND, payload, key=key, status=409))
    refused(h.get("operator", "/api/commands/" + key, status=409))
    assert github.mock_calls == []
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = None
    assert h.get("operator", "/api/commands/" + key)["result"] == original


def test_local_preview_needs_no_connection_or_provider(h, github):
    configure(h, data_regions=registry())
    report_id = submit(h)["id"]
    preview = h.command("operator", COMMAND, {"id": report_id})
    assert not preview["configured"] and feedback.github_marker(report_id) in preview["body"]
    assert export(h, report_id)["body"] == preview["body"]
    assert github.mock_calls == []


def test_approved_destination_cannot_override_the_current_organisations_region(tenants, github):
    h, owner, other, _ = tenants
    first = setup_environment(h, MESSAGE)
    configure(h, data_regions=registry(REPO))
    second_actor = isolation.OTHER + "admin"
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = REMOTE
        db.get(m.Organisation, other["organisation_id"]).data_region = "default"
        db.add(m.RoleBinding(identity_id=other["identities"][second_actor], department_id=other["department_id"],
                             role="operator", starts_on=date(2020, 1, 1)))
    second = submit(h, isolation.OTHER + "staff")["id"]
    refused(export(h, first, status=409))
    h.command(second_actor, COMMAND, {"id": first, "create_issue": True}, status=404)
    assert github.mock_calls == []
    result = h.command(second_actor, COMMAND, {"id": second, "create_issue": True})
    assert result["github_issue_url"] == ISSUE
    github.create.assert_called_once_with(REPO, TOKEN, result["title"], result["body"])
    assert feedback.github_marker(second) in result["body"] and first not in result["body"]
    github.find.assert_not_called()

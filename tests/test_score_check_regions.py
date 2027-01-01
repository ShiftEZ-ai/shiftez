"""Score Check regional approvals are for one effective endpoint and one current owner."""
from dataclasses import replace
from datetime import date
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.data_regions import DataRegions, SINGLE_REGION
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import score_check_ai as ai, score_check_provider as provider
from apps.api.services.score_check_parser import parse_score_check_file
from apps.worker import score_check as worker
from .test_score_check_ai import SECRET, actor, command, enable, profile, queued_file
from .test_score_check_provider import Reply, setup  # noqa: F401

TARGET = "https://example.com/v1/chat/completions"
OTHER = "https://example.com/other/chat/completions"
BLOCKED = "INCOMPATIBLE_DATA_REGION"


def registry(*targets):
    return DataRegions(storage="north", rows=[
        {"key": "north", "providers": [{"kind": "score_check", "target": target} for target in targets]},
        {"key": "south", "providers": [{"kind": "score_check", "target": "https://south.example.test/messages"}]},
    ])


def test_score_check_matches_the_wire_endpoint_including_deployment_and_version():
    base = "https://Provider.example.test:443/openai/deployments/TeamA"
    query = "?api-version=2024-10-21"
    endpoint = provider.provider_endpoint({"kind": "azure", "base_url": base + query})
    target = "https://provider.example.test/openai/deployments/TeamA/chat/completions" + query
    regions = registry(target)
    assert regions.permits_provider("score_check", endpoint)
    assert target not in repr(regions)
    for other in (
        endpoint.replace("TeamA", "teama"), endpoint.replace(":443", ":8443"),
        endpoint.replace("https:", "http:"), endpoint.replace("Provider.", "elsewhere."),
        endpoint.replace("chat/completions", "responses"), endpoint.replace("2024", "2025"),
        endpoint.removesuffix(query), "https://south.example.test/messages",
    ):
        assert not regions.permits_provider("score_check", other)


@pytest.mark.parametrize("target", [
    "https://private.test", "https://private.test/v1", "https://*.private.test/messages",
    "https://private.test:443/responses", "https://private.test:0/messages", "https://Private.test/messages",
    "https://key@private.test/messages", "https://private.test/messages#secret",
    "https://private.test/v1/../messages", "https://private.test/%2f/messages",
    "https://private.test/messages?key=secret", "https://private.test/messages?api-version=v1&key=secret",
])
def test_bad_approvals_fail_startup_without_disclosing_targets(monkeypatch, target):
    monkeypatch.setenv("ROTA_STORAGE_REGION", "north")
    monkeypatch.setenv("ROTA_DATA_REGIONS", json.dumps([
        {"key": "north", "providers": [{"kind": "score_check", "target": target}]},
    ]))
    with pytest.raises(RuntimeError, match="invalid row 1") as caught:
        DataRegions.from_env()
    assert "private.test" not in str(caught.value) and "secret" not in str(caught.value)


def forbidden(*args, **kwargs):
    pytest.fail("Denied before provider I/O")


@pytest.mark.parametrize("mode", ["connection", "file"])
def test_explicit_default_denies_actual_endpoint_before_audit_or_network(setup, monkeypatch, mode):
    settings, configured, source = setup
    settings = replace(settings, data_regions=DataRegions(storage="default", rows=[{"key": "default"}]))
    monkeypatch.setattr(provider, "_send", forbidden)
    with pytest.raises(Problem) as caught:
        if mode == "connection":
            provider.test_connection(configured, settings=settings, audit=forbidden)
        else:
            provider.extract(configured, "read", [source], Reply, settings=settings, audit=forbidden)
    assert caught.value.code == BLOCKED
    assert configured.base_url not in str(caught.value)


def test_provider_rechecks_destination_before_reserving_a_repair(setup, monkeypatch):
    settings, configured, _ = setup
    settings = replace(settings, data_regions=registry(provider.provider_endpoint(configured)))
    events, sends = [], []

    def send(endpoint, *args):
        sends.append(endpoint)
        return b"{}"

    def audit(event):
        events.append(event)
        if event["result"] == "invalid":
            object.__setattr__(settings, "data_regions", registry())

    monkeypatch.setattr(provider, "_send", send)
    with pytest.raises(Problem) as caught:
        provider.test_connection(configured, settings=settings, audit=audit)
    assert caught.value.code == BLOCKED
    assert [event["result"] for event in events] == ["started", "invalid"]
    assert sends == [provider.provider_endpoint(configured)]
    assert configured.base_url not in json.dumps(events)


@pytest.mark.parametrize(("owner", "current"), [(None, "bound"), (SimpleNamespace(data_region=None), "other")])
def test_a_missing_or_foreign_owner_cannot_inherit_storage(owner, current):
    db = SimpleNamespace(info={"rota_organisation_id": "bound"}, get=lambda model, key: owner)
    with pytest.raises(Problem) as caught:
        worker._require_delivery(db, SimpleNamespace(organisation_id=current), None, registry(TARGET))
    assert caught.value.code == BLOCKED


def assign(h, region):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = region


def queue(h, mode):
    if mode == "file":
        configured, _, source_id, job_id = queued_file(h)
        return configured["id"], job_id, source_id
    configured = profile(h, enabled=True)
    enable(h)
    job = command(h, "ai_provider.test", {"reason": "Test synthetic provider"},
                  configured["id"], configured["revision"])["job"]
    return configured["id"], job["id"], None


def reply(value):
    return json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(value)}}]}).encode()


@pytest.mark.usefixtures("score_check_enabled")
class TestDispatch:
    @pytest.mark.parametrize("mode", ["file", "connection"])
    @pytest.mark.parametrize("change", ["organisation", "approval", "destination"])
    def test_recheck_queued_job_before_preparation_or_provider_io(self, h, mode, change, monkeypatch, caplog):
        assign(h, "north")
        profile_id, job_id, source_id = queue(h, mode)
        regions = registry(TARGET)
        if change == "organisation":
            assign(h, "south")
        elif change == "approval":
            regions = registry()
        else:
            with transaction(h.app.state.engine, write=True) as db:
                db.get(m.AiProviderProfile, profile_id).base_url = OTHER
        monkeypatch.setattr(provider, "_send", forbidden)
        monkeypatch.setattr(provider, "decrypt_key", forbidden)
        assert worker.process_one(h.app.state.engine, replace(h.settings, data_regions=regions))
        with transaction(h.app.state.engine) as db:
            job = db.get(m.ScoreCheckExtractionJob, job_id)
            assert (job.state, job.error_code, job.lease_expires_at) == ("failed", BLOCKED, None)
            assert db.scalar(select(m.AiCall.id)) is None
            if source_id:
                source = db.get(m.ImportSource, source_id)
                assert (source.status, source.error_code) == ("failed", BLOCKED)
            evidence = json.dumps([ai.job_record(job), ai.recent_calls(db, actor(h, db))]) + caplog.text
        for private in (SECRET, "example.com", "Fictional Private Staff", "private-staff.csv"):
            assert private not in evidence

    @pytest.mark.parametrize("mode", ["file", "connection"])
    @pytest.mark.parametrize("attempt", [1, 2])
    @pytest.mark.parametrize(("change", "code"), [
        ("organisation", BLOCKED), ("unapproved", BLOCKED), ("approved", "STALE_REVISION"),
    ])
    def test_live_change_before_attempt_never_reserves_or_sends_it(self, h, mode, attempt, change, code, monkeypatch):
        assign(h, "north")
        profile_id, job_id, _ = queue(h, mode)
        settings = replace(h.settings, data_regions=registry(TARGET, OTHER))
        sends = []
        request = provider._request

        def prepare(*args):
            body = request(*args)
            if len(sends) + 1 == attempt:
                if change == "organisation":
                    assign(h, "south")
                else:
                    with transaction(h.app.state.engine, write=True) as db:
                        # Even with an unchanged revision, a different deployment cannot receive this attempt.
                        db.get(m.AiProviderProfile, profile_id).base_url = (
                            OTHER if change == "approved" else "https://example.com/unapproved")
            return body

        monkeypatch.setattr(provider, "_request", prepare)
        monkeypatch.setattr(provider, "_send", lambda endpoint, *args: sends.append(endpoint) or b"{}")
        assert worker.process_one(h.app.state.engine, settings)
        assert sends == [TARGET] * (attempt - 1)
        with transaction(h.app.state.engine) as db:
            job = db.get(m.ScoreCheckExtractionJob, job_id)
            assert (job.state, job.error_code) == ("failed", code)
            calls = db.scalars(select(m.AiCall).where(m.AiCall.job_id == job_id))
            assert [(c.attempt, c.result, c.error_code) for c in calls] == [
                (1, "invalid", "SCORE_PROVIDER_REPLY")] * (attempt - 1)

    @pytest.mark.parametrize("mode", ["file", "connection"])
    @pytest.mark.parametrize("stored", ["default", None, "north"])
    def test_compatible_and_legacy_jobs_keep_their_paid_attempts(self, h, mode, stored, monkeypatch):
        assign(h, stored)
        _, job_id, source_id = queue(h, mode)
        settings = replace(h.settings, data_regions=SINGLE_REGION if stored == "default" else registry(TARGET))
        sends = []
        value = {"ok": True}
        if source_id:
            with transaction(h.app.state.engine) as db:
                source = db.get(m.ImportSource, source_id)
                value = parse_score_check_file(source.content, source.file_name, file_ref=source.file_ref, group=source.group)

        def send(endpoint, *args):
            sends.append(endpoint)
            return b"{}" if len(sends) == 1 else reply(value)

        monkeypatch.setattr(provider, "_send", send)
        assert worker.process_one(h.app.state.engine, settings)
        assert sends == [TARGET, TARGET]
        with transaction(h.app.state.engine) as db:
            job = db.get(m.ScoreCheckExtractionJob, job_id)
            assert (job.state, job.error_code) == ("completed", None)
            calls = db.scalars(select(m.AiCall).where(m.AiCall.job_id == job_id).order_by(m.AiCall.attempt))
            assert [(c.attempt, c.result, c.file_sha256 is not None) for c in calls] == [
                (1, "invalid", bool(source_id)), (2, "valid", bool(source_id))]

    def test_denial_leaves_another_organisations_connection_test_intact(self, h, monkeypatch):
        assign(h, "south")
        _, denied, _ = queue(h, "file")
        engine = h.app.state.engine
        with transaction(engine, write=True) as db:
            org = m.Organisation(name="Synthetic other", data_region="north")
            db.add(org)
            db.flush()
            department = m.Department(name="Synthetic other", organisation_id=org.id, score_check_enabled=True)
            db.add(department)
            db.flush()
            db.add(m.RoleBinding(identity_id=h.seed["identities"]["operator"], department_id=department.id,
                                 role="operator", starts_on=date(2020, 1, 1)))
            other = SimpleNamespace(app=h.app, settings=h.settings, seed={
                **h.seed, "organisation_id": org.id, "department_id": department.id})
        _, allowed, _ = queue(other, "connection")
        sends = []
        monkeypatch.setattr(provider, "_send", lambda endpoint, *args: sends.append(endpoint) or reply({"ok": True}))
        settings = replace(h.settings, data_regions=registry(TARGET))
        assert worker.process_one(engine, settings)
        assert worker.process_one(engine, settings)
        assert sends == [TARGET]
        with transaction(engine) as db:
            assert db.get(m.ScoreCheckExtractionJob, denied).error_code == BLOCKED
            assert db.get(m.ScoreCheckExtractionJob, allowed).state == "completed"
            assert list(db.scalars(select(m.AiCall.job_id))) == [allowed]

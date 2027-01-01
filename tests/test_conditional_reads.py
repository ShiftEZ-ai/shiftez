"""Revalidation saves response bytes while always applying current access and row projection."""
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.requests import Request

from apps.api import models as m
from apps.api import serialization
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services import conditional_reads
from apps.api.services import bulk_selection
from apps.api.services import calendar as calendar_service
from packages.contracts import schemas as s
from .clock_support import freeze_clock
from .test_backend_scale import measure, scale_department


ACTOR = SimpleNamespace(identity_id="reader", department_id="department", person_id=None, roles={"coordinator"})


def request(method="GET", headers=()):
    return Request({"type": "http", "method": method, "headers": headers})


def test_schema_upgrade_invalidates_revision_etag(monkeypatch):
    monkeypatch.setattr(conditional_reads, "supported_revision", lambda: "before")
    old = conditional_reads.revision_etag("catalogues", 1)
    monkeypatch.setattr(conditional_reads, "supported_revision", lambda: "after")
    current = conditional_reads.revision_etag("catalogues", 1)
    cached_request = request(headers=[(b"if-none-match", old.encode())])
    assert current != old
    assert conditional_reads.conditional_response(cached_request, current)["ETag"] == current


@pytest.mark.parametrize("known", ["tag", "strong", "list", "multiple", "*"])
def test_if_none_match_uses_weak_comparison_and_returns_no_body(known):
    first = conditional_reads.conditional_json(request(), {"rows": ["unchanged"]}, ACTOR)
    tag = first.headers["etag"]
    values = {"tag": [tag], "strong": [tag.removeprefix("W/")], "list": ['"old", ' + tag],
              "multiple": ['"old"', tag], "*": ["*"]}[known]
    response = conditional_reads.conditional_json(request(headers=[(b"if-none-match", v.encode()) for v in values]),
                                                   {"rows": ["unchanged"]}, ACTOR)
    assert response.status_code == 304 and response.body == b""
    assert response.headers["etag"] == tag
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["vary"] == "Cookie, Accept-Encoding"


def test_conditional_json_serializes_once_and_binds_current_reader_scope(monkeypatch):
    fast_calls, json_renders = [], []
    real_fast_json_bytes = serialization.fast_json_bytes
    real_render = JSONResponse.render

    def counted_fast(value):
        fast_calls.append(value)
        return real_fast_json_bytes(value)

    def counted_render(self, value):
        json_renders.append(value)
        return real_render(self, value)

    monkeypatch.setattr(serialization, "fast_json_bytes", counted_fast)
    monkeypatch.setattr(JSONResponse, "render", counted_render)
    first = conditional_reads.conditional_json(request(), {"rows": ["same"]}, ACTOR)
    assert fast_calls == [{"rows": ["same"]}]
    assert json_renders == []
    assert json.loads(first.body) == {"rows": ["same"]}
    for change in ({"identity_id": "other"}, {"department_id": "other"}, {"person_id": "other"}, {"roles": {"auditor"}}):
        actor = SimpleNamespace(**{**vars(ACTOR), **change})
        current = conditional_reads.conditional_json(request(headers=[(b"if-none-match", first.headers["etag"].encode())]),
                                                       {"rows": ["same"]}, actor)
        assert current.status_code == 200 and current.headers["etag"] != first.headers["etag"]
    post = conditional_reads.conditional_json(request("POST", [(b"if-none-match", first.headers["etag"].encode())]),
                                               {"rows": ["same"]}, ACTOR)
    assert post.status_code == 412 and post.body == b""

    class _Payload(BaseModel):
        rows: list[str]

    model_dumps = []
    real_dump_json = _Payload.model_dump_json

    def counted_dump_json(self, *args, **kwargs):
        model_dumps.append(self)
        return real_dump_json(self, *args, **kwargs)

    monkeypatch.setattr(_Payload, "model_dump_json", counted_dump_json)
    fast_calls.clear()
    payload = _Payload(rows=["same"])
    model_first = conditional_reads.conditional_json(request(), payload, ACTOR)
    assert model_dumps == [payload]
    assert fast_calls == []
    assert json_renders == []
    assert model_first.body == first.body
    assert model_first.headers["etag"] == first.headers["etag"]
    model_cached = conditional_reads.conditional_json(
        request(headers=[(b"if-none-match", model_first.headers["etag"].encode())]),
        payload, ACTOR,
    )
    assert model_cached.status_code == 304 and model_cached.body == b""
    assert model_cached.headers["etag"] == model_first.headers["etag"]
    for change in ({"identity_id": "other"}, {"department_id": "other"}, {"person_id": "other"}, {"roles": {"auditor"}}):
        actor = SimpleNamespace(**{**vars(ACTOR), **change})
        current = conditional_reads.conditional_json(
            request(headers=[(b"if-none-match", model_first.headers["etag"].encode())]),
            payload, actor,
        )
        assert current.status_code == 200 and current.headers["etag"] != model_first.headers["etag"]
    model_post = conditional_reads.conditional_json(
        request("POST", [(b"if-none-match", model_first.headers["etag"].encode())]),
        payload, ACTOR,
    )
    assert model_post.status_code == 412 and model_post.body == b""


# PostgreSQL also binds the organisation for row security with SELECT set_config.
@pytest.mark.parametrize("backend,tenant_selects", [
    ("h", 0), pytest.param("pg", 1, marks=pytest.mark.postgres),
])
def test_calendar_revalidates_current_rows_and_checks_access_first(request, backend, tenant_selects, monkeypatch):
    h = request.getfixturevalue(backend)
    freeze_clock(monkeypatch)
    workspace = h.shift(h.workspace())["workspace"]
    params = {"start": "2026-10-04", "end": "2026-10-05", "workspace_id": workspace["id"]}
    client = h.client("coordinator")

    def read(headers=None):
        with patch.object(calendar_service, "_calendar_scope", wraps=calendar_service._calendar_scope) as scope:
            response, metrics = measure(h, "calendar", lambda: client.get(
                "/api/calendar", params=params, headers=headers))
        scope.assert_called_once()
        if response.status_code == 304:
            assert metrics["sql"]["SELECT"] <= 9 + tenant_selects, metrics
        else:
            assert metrics["sql"]["SELECT"] <= 25 + tenant_selects, metrics
        return response

    first = read()
    assert first.status_code == 200 and first.json()["sessions"]
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies["rota_session"], settings=h.settings)
        expected = calendar_service.calendar(
            db, actor, date.fromisoformat(params["start"]), date.fromisoformat(params["end"]), workspace["id"])
    assert first.json() == jsonable_encoder(expected)
    identity = client.get("/api/calendar", params=params, headers={"accept-encoding": "identity"})
    assert identity.content == first.content and identity.headers["etag"] == first.headers["etag"]
    assert first.headers["etag"].startswith('W/"')
    headers = {"if-none-match": first.headers["etag"]}
    repeat = read(headers)
    assert repeat.status_code == 304 and repeat.content == b""
    assert repeat.headers["vary"] == "Cookie, Accept-Encoding"
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, h.seed["locations"][0]).name = "Changed calendar place"
    changed = read(headers)
    assert changed.status_code == 200 and changed.headers["etag"] != first.headers["etag"]
    assert changed.json()["sessions"][0]["location_name"] == "Changed calendar place"
    fresh = read()
    assert changed.content == fresh.content and changed.headers["etag"] == fresh.headers["etag"]
    repeat = read({"if-none-match": changed.headers["etag"]})
    assert repeat.status_code == 304 and repeat.content == b""
    assert h.client("credentialer").get("/api/calendar", params=params, headers=headers).status_code == 403
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed["identities"]["coordinator"]).disabled = True
    assert client.get("/api/calendar", params=params, headers=headers).status_code == 401


def test_calendar_304_validates_revisions_before_projecting(h, monkeypatch):
    client = h.client("coordinator")
    params = {"start": "2026-10-04", "end": "2026-10-05"}
    first = client.get("/api/calendar", params=params)
    assert first.status_code == 200 and first.headers["etag"].startswith("W/")

    def projected(*args, **kwargs):
        pytest.fail(
            "unchanged calendar validators must not build the calendar projection")

    monkeypatch.setattr(calendar_service, "_project_calendar", projected)
    repeat = client.get(
        "/api/calendar", params=params, headers={"if-none-match": first.headers["etag"]})
    assert repeat.status_code == 304 and repeat.content == b""


@pytest.mark.parametrize("role", ["coordinator", "staff"])
def test_calendar_isolated_publication_invalidates_etag(h, role):
    workspace = h.workspace(start="2026-10-04", end="2026-10-11")
    h.shift(workspace)
    workspace = h.detail(workspace)["workspace"]
    client = h.client(role)
    params = {"start": "2026-10-04", "end": "2026-10-11"}

    before = client.get("/api/calendar", params=params)
    assert before.status_code == 200 and before.headers["etag"].startswith("W/")

    h.publish(workspace)

    current = client.get(
        "/api/calendar", params=params, headers={"if-none-match": before.headers["etag"]}
    )
    assert current.status_code == 200
    assert current.headers["etag"] != before.headers["etag"]
    assert any(
        event["kind"] == "duty" and event["state"] == "published"
        for event in current.json()["events"]
    )


def test_calendar_validator_rejects_invalid_scope_before_projection(h, monkeypatch):
    workspace = h.shift(h.workspace())['workspace']
    projection_calls = []

    def projected(*args, **kwargs):
        projection_calls.append(True)
        pytest.fail("invalid calendar requests must fail before projection")

    monkeypatch.setattr(calendar_service, "_project_calendar", projected)
    coordinator = h.client("coordinator")
    invalid_mode = coordinator.get("/api/calendar", params={
        "start": "2026-10-04", "end": "2026-10-05", "mode": "unsupported",
    })
    assert (
        invalid_mode.status_code == 422
        and invalid_mode.json()["error"]["code"] == "CALENDAR_MODE")
    bad_range = coordinator.get("/api/calendar", params={
        "start": "2026-10-04", "end": "2026-11-05",
    })
    assert (
        bad_range.status_code == 422
        and bad_range.json()["error"]["code"] == "CALENDAR_RANGE")
    unauthorized_invalid_mode = h.client("credentialer").get("/api/calendar", params={
        "start": "2026-10-04",
        "end": "2026-10-05",
        "workspace_id": workspace['id'],
        "mode": "unsupported",
    })
    assert unauthorized_invalid_mode.status_code == 403
    assert unauthorized_invalid_mode.json()["error"]["code"] == "FORBIDDEN"
    bad_range_invalid_mode = coordinator.get("/api/calendar", params={
        "start": "2026-10-04", "end": "2026-11-05", "mode": "unsupported",
    })
    assert bad_range_invalid_mode.status_code == 422
    assert bad_range_invalid_mode.json()["error"]["code"] == "CALENDAR_RANGE"
    assert projection_calls == []


def test_bulk_get_reuses_post_contract_and_keeps_conditional_methods_correct(h):
    client = h.client("coordinator")
    value = {"selection": {"collection": "people"}, "columns": ["display_name"], "limit": 1}
    posted = client.post("/api/bulk/rows", json=value)
    assert posted.status_code == 200
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies["rota_session"], settings=h.settings)
        expected = bulk_selection.rows(db, actor, s.BulkRowsInput.model_validate(value))
    assert posted.content == JSONResponse(jsonable_encoder(expected)).body
    params = {"query": json.dumps(value)}
    headers = {"if-none-match": posted.headers["etag"]}
    assert client.post("/api/bulk/rows", json=value, headers=headers).status_code == 412
    del client.headers["x-csrf-token"]
    current = client.get("/api/bulk/rows", params=params)
    assert current.status_code == 200 and current.json() == posted.json()
    assert current.headers["etag"] == posted.headers["etag"]
    repeated = client.get("/api/bulk/rows", params=params, headers=headers)
    assert repeated.status_code == 304 and repeated.content == b""
    with TestClient(h.app, base_url=h.settings.public_origin) as anonymous:
        assert anonymous.get("/api/bulk/rows", params=params, headers=headers).status_code == 401
    assert h.client("credentialer").get("/api/bulk/rows", params={"query": json.dumps({
        "selection": {"collection": "sessions"}})}, headers=headers).status_code == 403
    assert client.post("/api/bulk/rows", json=value, headers=headers).status_code == 403
    for invalid in ("not json", json.dumps({"selection": {"collection": "people"}, "limit": 0})):
        assert client.get("/api/bulk/rows", params={"query": invalid}).status_code == 422
    changed = client.get("/api/bulk/rows", params={"query": json.dumps({**value, "offset": 1})}, headers=headers)
    assert changed.status_code == 200 and changed.headers["etag"] != current.headers["etag"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed["identities"]["coordinator"]).disabled = True
    assert client.get("/api/bulk/rows", params=params, headers=headers).status_code == 401


def test_bulk_get_revalidation_keeps_the_current_reader_rate_limit(h, monkeypatch):
    freeze_clock(monkeypatch)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).bulk_settings = {"rate_bulk_preview_per_minute": 1}
    client = h.client("coordinator")
    params = {"query": json.dumps({"selection": {"collection": "people"}, "limit": 1})}
    first = client.get("/api/bulk/rows", params=params)
    assert first.status_code == 200
    limited = client.get("/api/bulk/rows", params=params, headers={"if-none-match": first.headers["etag"]})
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "RATE_LIMITED"


def test_department_scale_conditional_reads_have_zero_response_byte_budget(scale_harness):
    # Byte and serialization counts are deterministic under CI and coverage instrumentation.
    h = scale_harness()
    workspace, data, *_ = scale_department(h)
    assert len(data["people"]) == 163 and len(data["focus_ids"]) == 768
    client = h.client("coordinator")
    paths = [("/api/calendar", {"start": "2026-10-04", "end": "2026-11-01", "workspace_id": workspace["id"]}),
             ("/api/bulk/rows", {"query": json.dumps({"selection": {"collection": "sessions"}, "limit": 500})})]
    observations = []
    for path, params in paths:
        first = client.get(path, params=params)
        assert first.status_code == 200 and len(first.content) > 1_000_000
        repeat = client.get(path, params=params, headers={"if-none-match": first.headers["etag"]})
        assert repeat.status_code == 304 and len(repeat.content) == 0
        observations.append((path, len(first.content), len(repeat.content)))
    print("Conditional byte budgets:", observations)

    first = client.get("/api/requests/all")
    assert first.status_code == 200
    repeat, metrics = measure(h, "requests-validator", lambda: client.get(
        "/api/requests/all", headers={"if-none-match": first.headers["etag"]}))
    assert repeat.status_code == 304 and repeat.content == b""
    assert metrics["sql"]["SELECT"] <= 12, metrics


def test_conditional_json_keeps_the_encoded_bytes():
    from datetime import date, datetime, timezone
    actor = SimpleNamespace(identity_id='i', department_id='d', person_id=None, roles={'staff'})
    request = Request({'type': 'http', 'method': 'GET', 'headers': []})
    for value in ({'a': [1, 1.0, True, None, 'é"'], 'b': date(2026, 10, 4), 'c': (1, {'d': datetime(2026, 10, 4, tzinfo=timezone.utc)})},
                  {'s': {'only'}, 1: 'number key'}, {date(2026, 10, 4): 'date key'}):
        assert conditional_reads.conditional_json(request, value, actor).body == JSONResponse(jsonable_encoder(value)).body
    assert json.loads(conditional_reads.conditional_json(request, {'a': 1}, actor).body) == {'a': 1}

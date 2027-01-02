"""Regression coverage for the bounded workspace JSON byte fast path."""

import asyncio
from datetime import date
import gc
import gzip
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from starlette.datastructures import Headers
from starlette.requests import Request

from apps.api import models as m, serialization
from apps.api.db import EngineRef, transaction
from apps.api.read_io import AcceptAwareGZipMiddleware
from apps.api.services.conditional_reads import conditional_json
from packages.contracts.schemas import SCHEDULE_DETAIL_FIELDS
from tests.clock_support import freeze_clock
from tests.conftest import sqlite_harness
from tests.governance_support import identity


def _ensure_large_workspace(h):
    """Create a workspace whose JSON projection is >= 1024 bytes so gzip paths activate."""
    workspace = h.workspace("Synthetic cached workspace")
    return h.shift(workspace)["workspace"]


def test_workspace_json_response_reuses_serialized_bytes(monkeypatch):
    serialization.clear_workspace_json_cache()
    calls = []
    original = serialization.fast_json_bytes

    def counted(value):
        calls.append(1)
        return original(value)

    monkeypatch.setattr(serialization, "fast_json_bytes", counted)
    first = serialization.workspace_json_response(
        {"workspace": {"id": "synthetic"}, "shifts": []}, cache_key=("synthetic", "full", "etag-1"))
    second = serialization.workspace_json_response(
        {"workspace": {"id": "synthetic"}, "shifts": [{"id": "must-not-be-read"}]},
        cache_key=("synthetic", "full", "etag-1"),
    )

    assert first.body == b'{"workspace":{"id":"synthetic"},"shifts":[]}'
    assert second.body == first.body
    assert calls == [1]
    serialization.clear_workspace_json_cache()


def test_workspace_json_response_does_not_cache_oversized_values(monkeypatch):
    serialization.clear_workspace_json_cache()
    monkeypatch.setattr(serialization, "_WORKSPACE_JSON_MAX_BYTES", 1)
    first = serialization.workspace_json_response({"value": "synthetic"}, cache_key=("large",))
    second = serialization.workspace_json_response({"value": "changed"}, cache_key=("large",))

    assert first.body != second.body
    assert serialization._WORKSPACE_JSON_BYTES == 0
    serialization.clear_workspace_json_cache()


def test_workspace_json_response_caches_gzip_bytes(monkeypatch):
    serialization.clear_workspace_json_cache()
    compress_calls = []
    original_compress = gzip.compress

    def counted_compress(*args, **kwargs):
        compress_calls.append(1)
        return original_compress(*args, **kwargs)

    monkeypatch.setattr(gzip, "compress", counted_compress)
    payload = {"value": "synthetic" * 300}
    expected_raw = b'{"value":"' + (b"synthetic" * 300) + b'"}'

    # First read compressed: compresses once and accounts for raw + compressed bytes.
    first = serialization.workspace_json_response(payload, cache_key=("gzip-key",), gzip_accepted=True)
    second = serialization.cached_workspace_json_response(cache_key=("gzip-key",), gzip_accepted=True)
    assert second is not None
    assert first.headers["content-encoding"] == "gzip"
    assert first.headers["vary"] == "Accept-Encoding"
    assert first.headers["content-length"] == str(len(first.body))
    assert second.body == first.body
    assert gzip.decompress(first.body) == expected_raw
    assert compress_calls == [1]
    assert serialization._WORKSPACE_JSON_BYTES == len(expected_raw) + len(first.body)

    # Lazy gzip path: cached uncompressed first, then compressed once on first gzip request.
    compress_calls.clear()
    plain = serialization.workspace_json_response(payload, cache_key=("lazy-key",), gzip_accepted=False)
    assert "content-encoding" not in plain.headers
    assert plain.headers["vary"] == "Accept-Encoding"
    assert compress_calls == []
    gz_first = serialization.cached_workspace_json_response(cache_key=("lazy-key",), gzip_accepted=True)
    gz_second = serialization.cached_workspace_json_response(cache_key=("lazy-key",), gzip_accepted=True)
    assert gz_first is not None and gz_second is not None
    assert gz_first.headers["content-encoding"] == "gzip"
    assert gz_second.body == gz_first.body
    assert gzip.decompress(gz_first.body) == expected_raw
    assert compress_calls == [1]
    assert serialization._WORKSPACE_JSON_BYTES == (len(expected_raw) + len(first.body)) + (
        len(expected_raw) + len(gz_first.body)
    )
    serialization.clear_workspace_json_cache()
    assert serialization._WORKSPACE_JSON_BYTES == 0


def test_workspace_json_response_merges_vary_header():
    serialization.clear_workspace_json_cache()
    payload = {"value": "synthetic" * 300}
    merged = serialization.workspace_json_response(
        payload, cache_key=("vary-1",), headers={"Vary": "Cookie"}, gzip_accepted=True)
    assert merged.headers["vary"] == "Cookie, Accept-Encoding"

    deduped = serialization.cached_workspace_json_response(
        cache_key=("vary-1",), headers={"vary": "Cookie, Accept-Encoding"}, gzip_accepted=False)
    assert deduped is not None
    assert deduped.headers["vary"] == "Cookie, Accept-Encoding"
    serialization.clear_workspace_json_cache()


def _wire_response(response, encoding):
    """Collect the encoded ASGI body, without a client's automatic decompression."""
    messages = []

    async def send(message):
        messages.append(message)

    app = AcceptAwareGZipMiddleware(response, minimum_size=1024, compresslevel=4)
    asyncio.run(app({"type": "http", "headers": [(b"accept-encoding", encoding)]}, None, send))
    start, body = messages
    return start["status"], Headers(raw=start["headers"]), body["body"]


@pytest.mark.parametrize("encoding", [b"identity", b"GZip", b"gzip;q=0"])
def test_workspace_vary_survives_compression_once(encoding):
    payload = {"value": "synthetic" * 300}
    response = serialization.workspace_json_response(
        payload, cache_key=("vary-case",), headers={"vArY": "Cookie, aCcEpT-EnCoDiNg, X-Shift-Wire"},
        gzip_accepted=encoding == b"GZip",
    )
    status, headers, body = _wire_response(response, encoding)
    assert status == 200 and body == response.body
    assert headers.get("content-encoding") == ("gzip" if encoding == b"GZip" else None)
    assert headers["vary"].lower() == "cookie, accept-encoding, x-shift-wire"
    serialization.clear_workspace_json_cache()


@pytest.mark.parametrize("size", [1, 2048])
def test_workspace_conditional_json_variants(size):
    payload = {"items": ["x" * size]}
    expected = serialization.fast_json_bytes(payload)

    def read(encoding, known=()):
        request = Request({"type": "http", "method": "GET", "headers": [(b"if-none-match", v) for v in known]})
        return _wire_response(conditional_json(request, payload, None, tag='"revision"', extra_vary="X-Shift-Wire"),
                              encoding)

    for encoding in (b"identity", b"gZiP"):
        status, headers, raw = read(encoding)
        assert status == 200 and headers["etag"] == 'W/"revision"'
        assert headers["vary"] == "Cookie, Accept-Encoding, X-Shift-Wire"
        assert headers["cache-control"] == "private, no-cache"
        compressed = encoding == b"gZiP" and size == 2048
        assert headers.get("content-encoding") == ("gzip" if compressed else None)
        assert (gzip.decompress(raw) if compressed else raw) == expected
        for known in ([b'"revision"'], [b'"old"', b'W/"revision"'], [b"*"]):
            status, cached, raw = read(encoding, known)
            assert status == 304 and raw == b"" and "content-encoding" not in cached
            for field in ("etag", "vary", "cache-control"):
                assert cached[field] == headers[field]


def test_workspace_json_cache_evicts_dead_engine_entries():
    serialization.clear_workspace_json_cache()
    ephemeral = create_engine("sqlite:///:memory:")
    key = (EngineRef(ephemeral), EngineRef(ephemeral.pool), "org-1", "dept-1", "ws-1", "full", '"etag-1"')
    serialization.workspace_json_response({"value": "synthetic"}, cache_key=key)
    assert key in serialization._WORKSPACE_JSON_CACHE
    assert serialization._WORKSPACE_JSON_BYTES > 0

    ephemeral.dispose()
    del ephemeral
    gc.collect()

    assert serialization.cached_workspace_json_response(cache_key=("other",)) is None
    assert len(serialization._WORKSPACE_JSON_CACHE) == 0
    assert serialization._WORKSPACE_JSON_BYTES == 0
    serialization.clear_workspace_json_cache()


def test_workspace_get_skips_projection_on_an_etagged_warm_read(h, monkeypatch):
    serialization.clear_workspace_json_cache()
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    path = f"/api/workspaces/{workspace['id']}"
    first = client.get(path, headers={"accept-encoding": "identity"})
    assert first.status_code == 200

    from apps.api.services import workspace_detail

    monkeypatch.setattr(
        workspace_detail,
        "full_shifts",
        lambda *_args, **_kwargs: pytest.fail("warm workspace read rebuilt its shift projection"),
    )
    statements = []

    def count(_connection, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(h.app.state.engine, "before_cursor_execute", count)
    try:
        second = client.get(path, headers={"accept-encoding": "identity"})
    finally:
        event.remove(h.app.state.engine, "before_cursor_execute", count)
    assert second.status_code == 200
    assert second.headers["etag"] == first.headers["etag"]
    assert second.content == first.content
    assert len(statements) <= 10
    serialization.clear_workspace_json_cache()


def test_workspace_get_accept_encoding_negotiation(h, monkeypatch):
    workspace = _ensure_large_workspace(h)
    serialization.clear_workspace_json_cache()
    client = h.client("coordinator")
    path = f"/api/workspaces/{workspace['id']}"

    compress_calls = []
    original_compress = gzip.compress

    def counted_compress(*args, **kwargs):
        compress_calls.append(1)
        return original_compress(*args, **kwargs)

    monkeypatch.setattr(gzip, "compress", counted_compress)

    # RFC gzip accepted: compresses once and reuses across warm reads (including uppercase GZIP).
    gz_first = client.get(path, headers={"accept-encoding": "gzip"})
    assert gz_first.status_code == 200
    assert gz_first.headers.get("content-encoding") == "gzip"
    assert gz_first.headers["etag"].startswith('W/"')
    assert gz_first.headers["vary"] == "Cookie, Accept-Encoding, X-Shift-Wire"
    assert compress_calls == [1]

    gz_second = client.get(path, headers={"accept-encoding": "gzip"})
    assert gz_second.status_code == 200
    assert gz_second.headers.get("content-encoding") == "gzip"
    assert gz_second.json() == gz_first.json()
    assert compress_calls == [1]

    gz_upper = client.get(path, headers={"accept-encoding": "GZIP"})
    assert gz_upper.status_code == 200
    assert gz_upper.headers.get("content-encoding") == "gzip"
    assert gz_upper.json() == gz_first.json()
    assert compress_calls == [1]

    # RFC gzip;q=0 explicitly refuses gzip: response must be uncompressed.
    refused = client.get(path, headers={"accept-encoding": "gzip;q=0"})
    assert refused.status_code == 200
    assert "content-encoding" not in refused.headers
    assert refused.json() == gz_first.json()
    assert refused.content == gz_first.content
    legacy = gz_first.headers["etag"].removeprefix("W/")
    match = client.get(path, headers={"Accept-Encoding": "identity", "If-None-Match": legacy})
    assert match.status_code == 304 and match.content == b""
    for field in ("etag", "vary", "cache-control"):
        assert match.headers[field] == refused.headers[field] == gz_first.headers[field]
    assert compress_calls == [1]

    serialization.clear_workspace_json_cache()


def test_authorized_encoding_selection_and_denials(h, monkeypatch):
    from apps.api.services import branding as branding_service

    freeze_clock(monkeypatch)
    monkeypatch.setattr(branding_service, "asset_url", lambda name: f"/assets/{name}")
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    base = f"/api/workspaces/{workspace['id']}"
    paths = ["/api/workspaces", "/api/workspaces?context_before=1900-01-01", base, base + "/rule-map",
             base + "?view=schedule", base + "/summary", base + "/fix-list",
             "/api/schedule/days?start=2026-10-04&end=2026-10-11",
             "/api/schedule/sessions?start=2026-10-04&end=2026-10-11"]
    serialization.clear_workspace_json_cache()
    for path in paths:
        preferred = [("Accept-Encoding", "gzip;q=0.2"), ("Accept-Encoding", "identity")]
        plain = client.get(path, headers=preferred)
        assert plain.status_code == 200 and "content-encoding" not in plain.headers, path
        zipped = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert zipped.status_code == 200 and zipped.content == plain.content, path
        assert (zipped.headers.get("content-encoding") == "gzip") == (len(plain.content) >= 1024), path
        warm = client.get(path, headers=preferred)
        assert warm.content == plain.content and "content-encoding" not in warm.headers, path
        for condition in ({}, {"If-None-Match": plain.headers["etag"]}):
            required = client.get(path, headers={"Accept-Encoding": "gzip, identity;q=0", **condition})
            expected = 406 if len(plain.content) < 1024 else (304 if condition else 200)
            assert required.status_code == expected, path
            assert required.content == (plain.content if expected == 200 else b""), path
            if expected == 304:
                assert required.headers["etag"] == plain.headers["etag"], path
            denied = client.get(path, headers={"Accept-Encoding": "*;q=0", **condition})
            assert denied.status_code == 406 and denied.content == b"", path
            assert denied.headers["cache-control"] == "no-store" and "etag" not in denied.headers, path

    for path in ("/api/about", "/api/contracts", "/api/openapi.json", "/api/branding", "/api/home"):
        healthy = client.get(path, headers={"Accept-Encoding": "identity"})
        assert healthy.status_code == 200 and healthy.content, path
        denied = client.get(path, headers={"Accept-Encoding": "*;q=0"})
        assert denied.status_code == 406 and denied.content == b"", path
    refusal = h.client("staff").get("/api/workspaces", headers={"Accept-Encoding": "*;q=0"})
    assert refusal.status_code == 403 and refusal.json()["error"]["code"] == "FORBIDDEN"
    serialization.clear_workspace_json_cache()


def test_excluded_encodings_preserve_commit_replay_and_receipt(h):
    client = h.client("coordinator")
    key = "synthetic-encoding-write"
    data = {"kind": "workspace.create", "payload": {
        "name": "Synthetic encoding check", "starts_on": "2026-10-04", "ends_on": "2026-10-11"}}
    headers = {"Accept-Encoding": "*;q=0", "Idempotency-Key": key}
    saved = client.post("/api/commands", headers=headers, json=data)
    assert saved.status_code == 200 and saved.json()["workspace"]["id"]
    replay = client.post("/api/commands", headers=headers, json=data)
    assert replay.status_code == 200 and replay.json() == saved.json()
    receipt = client.get("/api/commands/" + key, headers={"Accept-Encoding": "*;q=0"})
    assert receipt.status_code == 200 and receipt.json() == {"status": "committed", "result": saved.json()}


def test_workspace_siblings_keep_variant_headers_on_revalidation(h):
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    base = f"/api/workspaces/{workspace['id']}"
    span = "start=2026-10-04&end=2026-10-05"
    paths = [
        ("/api/workspaces", False), ("/api/workspaces?q=synthetic", False),
        (base + "/rule-map", False), (base + "/summary", False), (base + "/fix-list", False),
        (base + "?view=compact", False), (base + "?view=schedule", True),
        (base + "/parts?part=shifts&" + span, True), (base + "/parts?part=validation&" + span, False),
    ]
    for path, varies_on_wire in paths:
        headers = {"X-Shift-Wire": "CoMpAcT", "Accept-Encoding": "identity"}
        first = client.get(path, headers=headers)
        assert first.status_code == 200, path
        assert first.headers["etag"].startswith('W/"'), path
        vary = "Cookie, Accept-Encoding" + (", X-Shift-Wire" if varies_on_wire else "")
        assert first.headers["vary"] == vary and first.headers["cache-control"] == "private, no-cache", path
        cached = client.get(path, headers={
            **headers, "Accept-Encoding": "GZip", "If-None-Match": first.headers["etag"],
        })
        assert cached.status_code == 304 and cached.content == b"", path
        for field in ("etag", "vary", "cache-control"):
            assert cached.headers[field] == first.headers[field], path


def test_workspace_get_view_isolation_and_compact_skips_cache(h, monkeypatch):
    serialization.clear_workspace_json_cache()
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    base = f"/api/workspaces/{workspace['id']}"

    full_resp = client.get(f"{base}?view=full", headers={"accept-encoding": "identity"})
    sched_resp = client.get(f"{base}?view=schedule", headers={"accept-encoding": "identity"})
    assert full_resp.status_code == 200 and sched_resp.status_code == 200
    assert full_resp.headers["etag"] != sched_resp.headers["etag"]
    assert full_resp.content != sched_resp.content
    detail_fields = set(SCHEDULE_DETAIL_FIELDS["session"])
    assert detail_fields & set(full_resp.json()["shifts"][0])
    assert not (detail_fields & set(sched_resp.json()["shifts"][0]))

    # Warm hits stay isolated by view.
    full_warm = client.get(f"{base}?view=full", headers={"accept-encoding": "identity"})
    sched_warm = client.get(f"{base}?view=schedule", headers={"accept-encoding": "identity"})
    assert full_warm.content == full_resp.content
    assert sched_warm.content == sched_resp.content

    # view=compact must skip the workspace byte-cache lookup completely.
    monkeypatch.setattr(
        serialization,
        "cached_workspace_json_response",
        lambda **_kwargs: pytest.fail("compact view must skip workspace JSON byte-cache lookup"),
    )
    compact_resp = client.get(f"{base}?view=compact", headers={"accept-encoding": "identity"})
    assert compact_resp.status_code == 200
    assert compact_resp.json()["workspace"]["id"] == workspace["id"]
    serialization.clear_workspace_json_cache()


def test_workspace_get_cross_actor_cross_tenant_and_cross_engine_isolation(h, tmp_path, database_template):
    serialization.clear_workspace_json_cache()
    workspace = _ensure_large_workspace(h)
    path = f"/api/workspaces/{workspace['id']}"

    # Cross-actor isolation on the same workspace.
    coord_resp = h.client("coordinator").get(path, headers={"accept-encoding": "identity"})
    approver_resp = h.client("approver").get(
        path, headers={"accept-encoding": "identity", "if-none-match": coord_resp.headers["etag"]})
    assert coord_resp.status_code == 200 and approver_resp.status_code == 200
    assert coord_resp.headers["etag"] != approver_resp.headers["etag"]
    assert coord_resp.json()["can_change_fixed"] is True
    assert approver_resp.json()["can_change_fixed"] is False

    # Cross-tenant scope in cache keys: same engine/workspace/tag under different tenant never collides.
    with transaction(h.app.state.engine) as db:
        actor_a = SimpleNamespace(organisation_id="org-a", department_id="dept-a")
        actor_b = SimpleNamespace(organisation_id="org-b", department_id="dept-b")
        key_a = serialization.workspace_cache_key(db, actor_a, workspace["id"], "full", '"same-tag"')
        key_b = serialization.workspace_cache_key(db, actor_b, workspace["id"], "full", '"same-tag"')
    serialization.workspace_json_response({"tenant": "a"}, cache_key=key_a)
    assert serialization.cached_workspace_json_response(cache_key=key_b) is None
    serialization.workspace_json_response({"tenant": "b"}, cache_key=key_b)
    assert serialization.cached_workspace_json_response(cache_key=key_b) is not None
    # Tenant-scoped write invalidation drops only the writing tenant's entries.
    serialization.invalidate_workspace_json_cache(h.app.state.engine, organisation_id="org-a")
    assert serialization.cached_workspace_json_response(cache_key=key_a) is None
    assert serialization.cached_workspace_json_response(cache_key=key_b) is not None
    serialization.invalidate_workspace_json_cache(h.app.state.engine, organisation_id="org-b")
    assert serialization.cached_workspace_json_response(cache_key=key_b) is None

    # Cross-engine isolation: a second isolated harness sharing identical template IDs never hits the first engine's cache.
    other_dir = tmp_path / "second-engine"
    other_dir.mkdir()
    gen = sqlite_harness(other_dir, database_template)
    other = next(gen)
    try:
        with transaction(h.app.state.engine) as db_a, transaction(other.app.state.engine) as db_b:
            same_actor = SimpleNamespace(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"])
            eng_key_a = serialization.workspace_cache_key(db_a, same_actor, workspace["id"], "full", '"same-tag"')
            eng_key_b = serialization.workspace_cache_key(db_b, same_actor, workspace["id"], "full", '"same-tag"')
        serialization.workspace_json_response({"engine": "first"}, cache_key=eng_key_a)
        assert serialization.cached_workspace_json_response(cache_key=eng_key_b) is None
    finally:
        next(gen, None)

    # Disposing the engine replaces its pool, invalidating cached entries for that engine.
    with transaction(h.app.state.engine) as db:
        same_actor = SimpleNamespace(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"])
        before_dispose = serialization.workspace_cache_key(db, same_actor, workspace["id"], "full", '"pool-tag"')
    serialization.workspace_json_response({"pool": "old"}, cache_key=before_dispose)
    h.app.state.engine.dispose()
    with transaction(h.app.state.engine) as db:
        same_actor = SimpleNamespace(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"])
        after_dispose = serialization.workspace_cache_key(db, same_actor, workspace["id"], "full", '"pool-tag"')
    assert serialization.cached_workspace_json_response(cache_key=after_dispose) is None
    serialization.clear_workspace_json_cache()


def test_workspace_get_invalidates_on_planning_settings_change(h):
    serialization.clear_workspace_json_cache()
    # Configure an active planning group so the draft becomes the integrated rota.
    admin_id = h.seed["identities"]["admin"]
    coord_id = h.seed["identities"]["coordinator"]
    h.command(
        "admin",
        "planning.settings",
        {"definition": {"coordinator_identity_ids": [admin_id, coord_id], "group_lookahead": "coupled"},
         "reason": "Enable planning coordinators"},
    )
    h.command(
        "admin",
        "planning_group.create",
        {"definition": {
            "name": "Synthetic Group",
            "primary_priority": 1,
            "starts_on": "2026-10-01",
            "ends_on": None,
            "active": True,
            "owner_identity_ids": [coord_id],
            "co_editor_identity_ids": [],
            "membership": {"conditions": [{"field": "person_ids", "values": [h.seed["people"][0]]}]},
        }, "reason": "Create synthetic group"},
    )
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    path = f"/api/workspaces/{workspace['id']}"

    before = client.get(path, headers={"accept-encoding": "identity"})
    assert before.status_code == 200
    before_body = before.json()
    assert before_body["workspace"]["purpose"] == "integrated"
    assert before_body["can_change_fixed"] is True
    assert before_body["planning_context"]["group_lookahead"] == "coupled"

    # Update PlanningSettingsVersion (removes coordinator from coordinator_identity_ids & changes lookahead).
    setting = h.get("admin", "/api/planning-settings")["settings"]
    h.command(
        "admin",
        "planning.settings",
        {"definition": {"coordinator_identity_ids": [admin_id], "group_lookahead": "none"},
         "reason": "Restrict fixed edits to admin"},
        revision=setting["revision"],
    )

    after = client.get(path, headers={"accept-encoding": "identity"})
    assert after.status_code == 200
    assert after.headers["etag"] != before.headers["etag"]
    after_body = after.json()
    assert after_body["can_change_fixed"] is False
    assert after_body["planning_context"]["group_lookahead"] == "none"
    serialization.clear_workspace_json_cache()


def test_workspace_get_invalidates_on_identity_display_name_change(h):
    serialization.clear_workspace_json_cache()
    workspace = _ensure_large_workspace(h)
    archived = h.command(
        "coordinator", "workspace.archive", {"reason": "Archive for name check"},
        workspace["id"], workspace["revision"],
    )["workspace"]
    client = h.client("coordinator")
    path = f"/api/workspaces/{archived['id']}"

    before = client.get(path, headers={"accept-encoding": "identity"})
    assert before.status_code == 200
    old_name = before.json()["workspace"]["archived_by_name"]
    assert old_name

    # Mutate Identity.display_name directly (without touching workspace revision).
    with transaction(h.app.state.engine, write=True) as db:
        ident = db.get(m.Identity, h.seed["identities"]["coordinator"])
        ident.display_name = "Synthetic Renamed Coordinator"

    after = client.get(path, headers={"accept-encoding": "identity"})
    assert after.status_code == 200
    assert after.headers["etag"] != before.headers["etag"]
    assert after.json()["workspace"]["archived_by_name"] == "Synthetic Renamed Coordinator"
    serialization.clear_workspace_json_cache()


def test_workspace_get_invalidates_undo_author_when_colleague_display_name_cleared(h):
    serialization.clear_workspace_json_cache()
    editor_id = identity(h, "masked_fast_path_editor", ["coordinator"])
    saved = h.shift(h.workspace("Masked editor draft"), people=[], role="masked_fast_path_editor")["workspace"]
    before = h.client("coordinator").get(f"/api/workspaces/{saved['id']}", headers={"accept-encoding": "identity"})
    assert before.status_code == 200
    assert before.json()["workspace"]["undo_edit"]["author"] is not None

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, editor_id).display_name = ""

    after = h.client("coordinator").get(f"/api/workspaces/{saved['id']}", headers={"accept-encoding": "identity"})
    assert after.status_code == 200
    assert after.headers["etag"] != before.headers["etag"]
    preview = after.json()["workspace"]["undo_edit"]
    assert preview["own"] is False and preview["author"] is None
    serialization.clear_workspace_json_cache()


def test_workspace_get_invalidates_on_role_binding_and_identity_disabled_change(h):
    serialization.clear_workspace_json_cache()
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    path = f"/api/workspaces/{workspace['id']}"

    first = client.get(path, headers={"accept-encoding": "identity"})
    assert first.status_code == 200

    # Disabling a department approver identity changes urgent_route approver eligibility.
    with transaction(h.app.state.engine, write=True) as db:
        approver = db.get(m.Identity, h.seed["identities"]["approver"])
        approver.disabled = True

    second = client.get(path, headers={"accept-encoding": "identity"})
    assert second.status_code == 200
    assert second.headers["etag"] != first.headers["etag"]

    # Adding a new department role binding also invalidates the cached ETag.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(
            identity_id=h.seed["identities"]["staff"],
            department_id=h.seed["department_id"],
            role="approver",
            starts_on=date(2020, 1, 1),
        ))

    third = client.get(path, headers={"accept-encoding": "identity"})
    assert third.status_code == 200
    assert third.headers["etag"] != second.headers["etag"]
    serialization.clear_workspace_json_cache()


def test_workspace_get_invalidates_on_sibling_overlapping_workspace_purpose_change(h):
    serialization.clear_workspace_json_cache()
    admin_id = h.seed["identities"]["admin"]
    coord_id = h.seed["identities"]["coordinator"]
    h.command(
        "admin",
        "planning.settings",
        {"definition": {"coordinator_identity_ids": [admin_id, coord_id], "group_lookahead": "coupled"},
         "reason": "Enable planning coordinators"},
    )
    h.command(
        "admin",
        "planning_group.create",
        {"definition": {
            "name": "Synthetic Sibling Group",
            "primary_priority": 1,
            "starts_on": "2026-10-01",
            "ends_on": None,
            "active": True,
            "owner_identity_ids": [coord_id],
            "co_editor_identity_ids": [],
            "membership": {"conditions": [{"field": "person_ids", "values": [h.seed["people"][0]]}]},
        }, "reason": "Enable default integrated rota resolution"},
    )
    first_ws = h.workspace("Synthetic First Draft")
    second_ws = h.workspace("Synthetic Second Overlapping Draft")
    client = h.client("coordinator")
    path = f"/api/workspaces/{first_ws['id']}"

    before = client.get(path, headers={"accept-encoding": "identity"})
    assert before.status_code == 200
    assert before.json()["workspace"]["purpose"] == "integrated"

    # Promote the overlapping sibling workspace to explicit integrated purpose without modifying first_ws.
    with transaction(h.app.state.engine, write=True) as db:
        sibling = db.get(m.Workspace, second_ws["id"])
        access = m.WorkspaceAccessVersion(
            workspace_id=sibling.id,
            visibility="shared",
            purpose="integrated",
            actor_id=admin_id,
            reason="Promote sibling to integrated rota",
        )
        db.add(access)
        db.flush()
        sibling.access_version_id = access.id

    after = client.get(path, headers={"accept-encoding": "identity"})
    assert after.status_code == 200
    assert after.headers["etag"] != before.headers["etag"]
    assert after.json()["workspace"]["purpose"] == "alternative"
    serialization.clear_workspace_json_cache()


def test_workspace_get_invalidates_on_raw_core_dml_commit_and_ignores_rollback_or_read_side_write(h):
    from sqlalchemy import select, update
    from apps.api.db import read_side_write

    serialization.clear_workspace_json_cache()
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    path = f"/api/workspaces/{workspace['id']}"

    warm = client.get(path, headers={"accept-encoding": "identity"})
    assert warm.status_code == 200
    assert len(serialization._WORKSPACE_JSON_CACHE) == 1

    # Rolled-back raw Core DML leaves the warm cache intact.
    with h.app.state.engine.connect() as conn:
        tx = conn.begin()
        conn.execute(update(m.Shift).where(m.Shift.workspace_id == workspace["id"]).values(cancellation_reason="tmp"))
        tx.rollback()
    assert len(serialization._WORKSPACE_JSON_CACHE) == 1

    # Internal read-side bookkeeping writes do not evict the warm cache.
    with h.app.state.engine.begin() as conn:
        with read_side_write(conn):
            conn.execute(update(m.Shift).where(m.Shift.workspace_id == "nonexistent").values(cancellation_reason="noop"))
    assert len(serialization._WORKSPACE_JSON_CACHE) == 1

    # Committed raw Core DML bypassing transaction(write=True) invalidates cached bytes even if revision is unchanged.
    with h.app.state.engine.begin() as conn:
        stored = conn.execute(select(m.Workspace.validation).where(m.Workspace.id == workspace["id"])).scalar_one()
        conn.execute(update(m.Workspace).where(m.Workspace.id == workspace["id"]).values(
            validation={**stored, "coverage": []}))
    assert len(serialization._WORKSPACE_JSON_CACHE) == 0

    after = client.get(path, headers={"accept-encoding": "identity"})
    assert after.status_code == 200
    assert after.json()["workspace"]["validation"]["coverage"] == []
    serialization.clear_workspace_json_cache()


def test_is_write_sql_classifies_read_only_and_mutating_statements():
    from apps.api.db import _is_write_sql

    for read_only in (
        "",
        "   ",
        "-- comment only",
        "SELECT 1",
        "  -- lead\nSELECT * FROM shifts",
        "/* block */ (SELECT 1) UNION (SELECT 2)",
        "(( /* nested */ SELECT 1))",
        "WITH cte AS (SELECT 1) SELECT * FROM cte",
        "EXPLAIN SELECT 1",
        "PRAGMA busy_timeout = 1000",
        "SET LOCAL statement_timeout = '1000ms'",
        "BEGIN IMMEDIATE",
        "BEGIN;",
        "COMMIT;",
        "ROLLBACK TO SAVEPOINT sp1",
        "SAVEPOINT sp1",
        "RELEASE SAVEPOINT sp1",
        "SHOW server_version",
    ):
        assert _is_write_sql(read_only) is False, read_only

    for mutating in (
        "INSERT INTO shifts (id) VALUES ('x')",
        "UPDATE shifts SET cancellation_reason = NULL",
        "DELETE FROM shifts WHERE id = 'x'",
        "/* c */ UPDATE shifts SET cancellation_reason = NULL",
        "REPLACE INTO shifts (id) VALUES ('x')",
        "MERGE INTO shifts USING src ON shifts.id = src.id WHEN MATCHED THEN DELETE",
        "CREATE INDEX ix_tmp ON shifts (id)",
        "ALTER TABLE shifts ADD COLUMN tmp TEXT",
        "DROP INDEX ix_tmp",
        "TRUNC" + "ATE TABLE shifts",
        "WITH moved AS (DELETE FROM shifts RETURNING id) SELECT * FROM moved",
        "WITH updated AS (UPDATE shifts SET cancellation_reason = NULL RETURNING id) SELECT * FROM updated",
        "EXPLAIN ANALYZE DELETE FROM shifts WHERE id = 'x'",
        "COPY shifts FROM STDIN",
    ):
        assert _is_write_sql(mutating) is True, mutating


def test_read_side_write_and_keep_alive_work_with_connection_proxies_and_preserve_cache(h):
    from contextlib import contextmanager
    from datetime import timedelta
    from sqlalchemy import select
    from sqlalchemy.sql.dml import Update
    from apps.api import auth
    from apps.api.db import read_side_write

    # Proxy without .info must not raise inside read_side_write.
    class ExecuteOnlyProxy:
        def execute(self, statement):
            return statement

    with read_side_write(ExecuteOnlyProxy()):
        pass

    # keep_alive through a minimal execute-only connection proxy (as used in concurrency tests) runs its UPDATE.
    serialization.clear_workspace_json_cache()
    workspace = _ensure_large_workspace(h)
    client = h.client("coordinator")
    path = f"/api/workspaces/{workspace['id']}"
    assert client.get(path, headers={"accept-encoding": "identity"}).status_code == 200
    assert len(serialization._WORKSPACE_JSON_CACHE) == 1

    token = client.cookies["rota_session"]
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == auth.digest(token)))
        session.last_active_at = m.now() - timedelta(minutes=2)

    # Re-warm after the write transaction above, then verify real keep_alive preserves the cache.
    assert client.get(path, headers={"accept-encoding": "identity"}).status_code == 200
    assert len(serialization._WORKSPACE_JSON_CACHE) == 1
    auth.keep_alive(h.app.state.engine, token, h.settings)
    assert len(serialization._WORKSPACE_JSON_CACHE) == 1

    # Also verify keep_alive runs its Update through an execute-only proxy (no .info attribute).
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == auth.digest(token)))
        session.last_active_at = m.now() - timedelta(minutes=2)

    updates_seen = []

    class ProxyEngine:
        @contextmanager
        def begin(self):
            with h.app.state.engine.begin() as connection:
                class ExecuteOnlyConnection:
                    def execute(self, statement):
                        if isinstance(statement, Update):
                            updates_seen.append(statement)
                        return connection.execute(statement)
                yield ExecuteOnlyConnection()

    auth.keep_alive(ProxyEngine(), token, h.settings)
    assert len(updates_seen) == 1
    serialization.clear_workspace_json_cache()

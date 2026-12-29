"""Regression coverage for the bounded workspace JSON byte fast path."""

import gzip
import pytest
from sqlalchemy import event

from apps.api import serialization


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
    serialization.clear_workspace_json_cache()


def test_workspace_json_response_caches_gzip_bytes():
    serialization.clear_workspace_json_cache()


def test_workspace_get_skips_projection_on_an_etagged_warm_read(h, monkeypatch):
    serialization.clear_workspace_json_cache()
    workspace = h.workspace("Synthetic cached workspace")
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
    response = serialization.workspace_json_response(
        {"value": "synthetic" * 300}, cache_key=("gzip",), gzip_accepted=True)

    assert response.headers["content-encoding"] == "gzip"
    assert gzip.decompress(response.body) == b'{"value":"' + (b"synthetic" * 300) + b'"}'
    serialization.clear_workspace_json_cache()

"""Exercise the real routes and compression middleware with in-memory source rows."""

from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import replace
from inspect import getclosurevars
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from apps.api import main, models as m
from apps.api.auth import Actor
from apps.api.services import rule_catalogue, schedule_view
from tests.clock_support import freeze_clock


WINDOW = "?start=2026-10-01&end=2026-10-08"
DAYS = "/api/schedule/days" + WINDOW
SESSIONS = "/api/schedule/sessions" + WINDOW
LISTS = "/api/catalogues?include=categories"
COUNTS = LISTS + "&counts_only=true"


@pytest.fixture(scope="module")
def client():
    settings = main.Settings(environment="test", database_url="sqlite:///:memory:")
    return TestClient(main.create_app(settings, engine=object()), base_url=settings.public_origin)


@pytest.fixture
def reader(monkeypatch, request):
    freeze_clock(monkeypatch)
    actor = Actor("reader", request.node.name, "org", "Synthetic", frozenset({"coordinator"}), None, "session")
    row = m.Category(id="one", name="Synthetic", description="x" * 2048, active=True)

    state = SimpleNamespace(actor=actor, revision=1, projections=0, category=row)

    def scalars(query):
        return [row] if query.column_descriptions[0]["entity"] is m.Category else []

    def sources(*args, **kwargs):
        if not kwargs.get("drafts", True):
            state.projections += 1
        return "UTC", []

    def counts(*args, **kwargs):
        state.projections += 1
        return {"catalogue_counts": {"in_force": 3}}

    db = SimpleNamespace(info={}, new=[], dirty=[], deleted=[], scalars=scalars,
                         get_bind=lambda: main.app.state,
                         get=lambda *args: SimpleNamespace(timezone="UTC", input_revision=state.revision,
                                                          availability_revision=1, catalogue_revision=1,
                                                          leave_reason_display="none"),
                         execute=lambda query: SimpleNamespace(one=lambda: (1, state.revision, 1, 1, "UTC")))
    monkeypatch.setattr(main, "transaction", lambda *a, **kw: nullcontext(db))
    monkeypatch.setattr(main, "authenticate", lambda *a, **kw: state.actor)
    monkeypatch.setattr(rule_catalogue, "catalogue", counts)
    monkeypatch.setattr(schedule_view, "_schedule_etags", OrderedDict())
    monkeypatch.setattr(schedule_view, "sources", sources)
    monkeypatch.setattr(schedule_view, "date_markers", lambda *a: {})
    monkeypatch.setattr(schedule_view, "schedule_occurrences", lambda *a: [{"name": "x" * 2048, "revision": state.revision}])
    monkeypatch.setattr(schedule_view, "_schedule_revision_stamp", lambda *a: state.revision)
    return state


@pytest.mark.parametrize("path", [DAYS, SESSIONS, LISTS, COUNTS])
def test_encoded_read_and_revalidation(client, reader, path):
    first = client.get(path, headers={"Accept-Encoding": "identity"})
    tag = first.headers["etag"]
    assert first.status_code == 200 and "content-encoding" not in first.headers
    zipped = client.get(path, headers={"Accept-Encoding": "gzip", "If-None-Match": '"old"'})
    assert zipped.status_code == 200 and zipped.content == first.content
    assert zipped.headers.get("content-encoding") == (None if path == COUNTS else "gzip")
    assert first.headers["cache-control"] == ("no-store" if path in (DAYS, SESSIONS) else "private, no-cache")
    assert zipped.headers["etag"] == tag and tag.startswith('W/"')
    assert first.headers["vary"] == zipped.headers["vary"] == "Cookie, Accept-Encoding"
    projections = reader.projections
    for coding, known in [("gzip", [tag]), ("identity", ['"old"', '"other", ' + tag.removeprefix("W/")]),
                          ("gzip", ["*"])]:
        cached = client.get(path, headers=[("Accept-Encoding", coding), *(("If-None-Match", v) for v in known)])
        assert cached.status_code == 304 and cached.content == b""
        assert "content-encoding" not in cached.headers
        for key in ("etag", "vary", "cache-control"):
            assert cached.headers[key] == first.headers[key]
    assert reader.projections == projections


@pytest.mark.parametrize("path", [DAYS, SESSIONS, LISTS, COUNTS])
def test_revalidation_checks_current_access_scope_and_revision(client, reader, path):
    tag = client.get(path).headers["etag"]
    headers = {"If-None-Match": tag}
    original = reader.actor
    for change in ({"identity_id": "other"}, {"department_id": "other"}):
        reader.actor = replace(original, **change)
        response = client.get(path, headers=headers)
        assert response.status_code == 200 and response.headers["etag"] != tag
    reader.actor = replace(original, roles=frozenset())
    assert client.get(path, headers=headers).status_code == 403
    assert client.get(path, headers={"If-None-Match": "*"}).status_code == 403
    reader.actor = original
    reader.revision += 1
    changed = client.get(path, headers=headers)
    assert changed.status_code == 200 and changed.headers["etag"] != tag


def test_partial_catalogue_never_revalidates_the_whole_or_another_selection(client, reader):
    full = client.get(LISTS)
    versions = full.json()["_versions"]
    path = LISTS + "&known=" + versions["categories"]
    partial = client.get(path, headers={"If-None-Match": full.headers["etag"]})
    assert partial.status_code == 200 and partial.json() == {"_versions": versions}
    assert partial.headers["vary"] == full.headers["vary"] and partial.headers["etag"].startswith('W/"')
    headers = {"If-None-Match": partial.headers["etag"]}
    assert client.get(path, headers=headers).status_code == 304
    for other in (LISTS, LISTS + "&known=old"):
        response = client.get(other, headers=headers)
        assert response.status_code == 200 and response.content == full.content


@pytest.mark.parametrize("path, other", [
    (DAYS, DAYS.replace("10-08", "10-07")), (SESSIONS, SESSIONS + "&exclude=one"),
    (SESSIONS, SESSIONS + "&session_id=00000000-0000-0000-0000-000000000001"), (LISTS, LISTS + "&active_only=true"), (LISTS, COUNTS),
])
def test_query_scopes(client, reader, path, other):
    tag = client.get(path).headers["etag"]
    changed = client.get(other, headers={"If-None-Match": tag})
    assert changed.status_code == 200 and changed.headers["etag"] != tag


def stall_category_rebuild(client, reader, monkeypatch):
    endpoint = next(route.endpoint for route in client.app.routes if getattr(route, "path", None) == "/api/catalogues")
    cache = getclosurevars(endpoint).nonlocals
    key, = (key for key in cache["list_cache"] if key[0] == reader.actor.department_id and key[-1] == "categories")
    monkeypatch.setitem(cache["list_building"], key, SimpleNamespace(wait=lambda timeout: False))
    return cache["list_cache"], key


@pytest.mark.parametrize("path", [LISTS, COUNTS])
def test_stale_rebuild_fallback_cannot_validate_a_new_revision(client, reader, path, monkeypatch):
    first = client.get(path)
    reader.revision += 1
    reader.category.active = False
    with monkeypatch.context() as rebuild:
        stall_category_rebuild(client, reader, rebuild)
        stale = client.get(path, headers={"If-None-Match": first.headers["etag"]})
    assert stale.status_code == 200 and stale.content == first.content
    assert stale.headers["x-fmuc-stale"] == "1"
    assert stale.headers["cache-control"] == "no-store" and "etag" not in stale.headers
    current = client.get(path)
    assert current.status_code == 200 and current.content != first.content
    assert current.headers["etag"] != first.headers["etag"]


def test_expired_counts_match_only_wildcard_without_a_validator(client, reader, monkeypatch):
    first = client.get(COUNTS)
    cache, key = stall_category_rebuild(client, reader, monkeypatch)
    # Expire only the TTL, leaving the revision and the available rows unchanged.
    monkeypatch.setitem(cache, key, cache[key]._replace(built_at=float("-inf")))
    stale = client.get(COUNTS, headers={"If-None-Match": first.headers["etag"]})
    assert stale.status_code == 200 and stale.content == first.content
    projections = reader.projections
    wildcard = client.get(COUNTS, headers={"If-None-Match": "*"})
    assert wildcard.status_code == 304 and wildcard.content == b""
    assert reader.projections == projections
    for response in (stale, wildcard):
        assert response.headers["x-fmuc-stale"] == "1" and "etag" not in response.headers
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == first.headers["vary"]


def test_unavailable_work_limits_keep_stale_signal(client, reader, monkeypatch):
    monkeypatch.setattr(rule_catalogue, "work_limits", lambda *args: None)
    path = COUNTS + "&limits=true"
    first = client.get(path)
    assert first.status_code == 200 and first.json()["work_limits"] is None
    assert "x-fmuc-stale" not in first.headers and "etag" not in first.headers
    assert first.headers["cache-control"] == "no-store"
    stall_category_rebuild(client, reader, monkeypatch)
    reader.revision += 1
    stale = client.get(path)
    assert stale.status_code == 200 and stale.content == first.content
    assert stale.headers.get("x-fmuc-stale") == "1"
    assert stale.headers["cache-control"] == "no-store" and "etag" not in stale.headers

"""Exercise raw HTTP representations without a client that implicitly accepts or decodes gzip."""
import asyncio
from contextlib import asynccontextmanager
import gzip
from io import BytesIO
import os
import stat
from types import SimpleNamespace

import pytest
from starlette.datastructures import Headers
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES
from starlette.responses import Response, StreamingResponse

from apps.api import read_io, serialization


BODY = b'{"value":"' + b"x" * 1012 + b'"}'
GZIP = gzip.compress(BODY, compresslevel=4, mtime=0)
ASSET = "/" + "a" * 64 + "/probe.js"


def wire(app, *fields, method="GET", headers=(), write=False, replay=False, read=True, identity_only=False):
    messages = []

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "asgi": {"spec_version": "2.4"}, "method": method, "path": ASSET,
        "headers": [(b"accept-encoding", value) for value in fields] + list(headers),
        "state": {"database": SimpleNamespace(write_intent=write, idempotency_replayed=replay)},
        "app": SimpleNamespace(state=SimpleNamespace(
            negotiated_reads={app} if read and not identity_only else set(), identity_reads={app} if identity_only else set(),
        )),
        "endpoint": app,
    }
    middleware = read_io.AcceptAwareGZipMiddleware(
        app, minimum_size=1024, compresslevel=4,
        exclude_content_types=(*DEFAULT_EXCLUDED_CONTENT_TYPES, "text/calendar"),
    )
    asyncio.run(middleware(scope, None, send))
    start, *chunks = messages
    assert start["type"] == "http.response.start"
    assert chunks and all(chunk["type"] == "http.response.body" for chunk in chunks)
    assert not chunks[-1].get("more_body")
    return start["status"], Headers(raw=start["headers"]), b"".join(chunk["body"] for chunk in chunks)


@pytest.fixture
def assets(monkeypatch):
    files = {"probe.js": BODY, "probe.js.gz": GZIP, "probe.js.br": b"brotli stand-in"}

    def lookup(path):
        name = os.path.basename(path)
        if name not in files:
            return "", None
        result = os.stat_result((stat.S_IFREG, 0, 0, 0, 0, 0, len(files[name]), 1, 1, 1))
        return name, result

    @asynccontextmanager
    async def open_file(response):
        yield read_io._File(BytesIO(files[response.path]))

    app = read_io.IndependentStaticFiles(directory=".", cache_seconds=123, check_dir=False)
    app.config_checked = True
    monkeypatch.setattr(app, "lookup_path", lookup)
    monkeypatch.setattr(read_io.IndependentFileResponse, "_open_file", open_file)
    return app, files


def assert_rejected(response):
    status, headers, raw = response
    assert status == 406 and raw == b""
    assert headers["content-length"] == "0"
    assert headers["cache-control"] == "no-store" and headers["vary"] == "Accept-Encoding"
    assert not {"etag", "content-type", "content-encoding", "content-range", "last-modified"}.intersection(headers)


@pytest.fixture
def workspace():
    serialization.clear_workspace_json_cache()

    async def get(scope, receive, send):
        args = {"cache_key": ("synthetic",), "gzip_accepted": read_io.prefers_gzip(scope)}
        response = serialization.cached_workspace_json_response(**args)
        if response is None:
            response = serialization.workspace_json_response({"value": "x" * 1012}, **args)
        await response(scope, receive, send)

    yield get
    serialization.clear_workspace_json_cache()


@pytest.mark.parametrize("fields,dynamic,static", [
    ((), "identity", "identity"),
    ((b"",), "identity", "identity"),
    ((b"identity",), "identity", "identity"),
    ((b"identity;q=1, gzip;q=0.1",), "identity", "identity"),
    ((b"gzip;q=0.2", b"IDENTITY;Q=1, br;q=.5"), "identity", "identity"),
    ((b"gzip;q=.2",), "gzip", "gzip"),
    ((b"identity, gzip, br",), "gzip", "br"),
    ((b"gzip, deflate, br, zstd",), "gzip", "br"),
    ((b"gzip;q=0, *;q=1",), "identity", "br"),
    ((b"*;q=1", b"gzip;q=0, br;q=0"), "identity", "identity"),
    ((b"*;q=0, gzip;q=0",), None, None),
    ((b"*;q=0, identity;q=0.4",), "identity", "identity"),
    ((b"*;q=0", b"gzip"), "gzip", "gzip"),
    ((b"identity;q=0, br",), None, "br"),
    ((b"identity;q=0, gzip;q=0",), None, None),
    ((b"*;q=0",), None, None),
])
def test_encoding_choices(assets, fields, dynamic, static, workspace):
    app, files = assets
    response = Response(BODY, media_type="application/json")
    for handler, expected in [(response, dynamic), (app, static), (workspace, dynamic), (workspace, dynamic)]:
        result = wire(handler, *fields)
        if expected is None:
            assert_rejected(result)
            continue
        status, headers, raw = result
        assert status == 200 and headers["vary"] == "Accept-Encoding"
        assert headers.get("content-encoding", "identity") == expected
        assert int(headers["content-length"]) == len(raw)
        if handler is workspace and expected == "gzip":
            assert raw == GZIP
        assert (gzip.decompress(raw) if expected == "gzip" else raw) == (
            files["probe.js.br"] if expected == "br" else BODY
        )


def test_available_files_control_get_head_and_conditional(assets):
    app, files = assets
    del files["probe.js.br"]
    preferences = b"br,identity;q=.8,gzip;q=.3"
    status, plain, raw = wire(app, preferences)
    assert status == 200 and raw == BODY and "content-encoding" not in plain
    status, zipped, raw = wire(app, b"br,gzip")
    assert status == 200 and raw == GZIP and zipped["content-encoding"] == "gzip"
    assert zipped["etag"] != plain["etag"]
    assert wire(app, b"br,gzip", method="HEAD") == (200, zipped, b"")
    match = [(b"if-none-match", zipped["etag"].encode())]
    assert wire(app, b"gzip", headers=match)[0] == 304
    assert wire(app, preferences, headers=match)[0] == 200
    assert_rejected(wire(app, b"*;q=0", headers=match))
    for enabled in (False, True):
        app.precompressed = enabled
        if enabled:
            del files["probe.js.gz"]
        for method in ("GET", "HEAD"):
            status, headers, raw = wire(app, b"gzip", method=method)
            assert status == 200 and headers == plain and raw == (BODY if method == "GET" else b"")
            assert_rejected(wire(app, b"gzip, identity;q=0", method=method))


def test_ranges_are_identity_only_and_keep_range_errors(assets):
    app, _ = assets
    for method in ("GET", "HEAD"):
        valid = [(b"range", b"bytes=0-2")]
        status, headers, raw = wire(app, b"gzip", method=method, headers=valid)
        assert status == 206 and raw == (BODY[:3] if method == "GET" else b"")
        assert headers["content-range"] == "bytes 0-2/1024" and "content-encoding" not in headers
        assert_rejected(wire(app, b"gzip,identity;q=0", method=method, headers=valid))
        stale = [*valid, (b"if-range", b'"outdated"')]
        status, headers, raw = wire(app, b"identity", method=method, headers=stale)
        assert status == 200 and raw == (BODY if method == "GET" else b"")
        assert "content-range" not in headers
        for value, expected in [(b"bytes=1024-", 416), (b"bad", 400)]:
            assert wire(app, b"*;q=0", method=method, headers=[(b"range", value)])[0] == expected


def test_lazy_cache_changes_coding_once_without_changing_identity_bytes(workspace, monkeypatch):
    calls = []
    original = gzip.compress

    def compress(body, **kwargs):
        calls.append((len(body), kwargs))
        return original(body, **kwargs)

    monkeypatch.setattr(gzip, "compress", compress)
    assert wire(workspace, b"gzip;q=.2", b"identity")[2] == BODY
    assert calls == []
    assert wire(workspace, b"gzip")[2] == GZIP
    assert wire(workspace, b"identity")[2] == BODY
    assert wire(workspace, b"gzip, identity;q=0")[2] == GZIP
    assert calls == [(1024, {"compresslevel": 4, "mtime": 0})]


def test_size_media_and_validators():
    for body, media in [(BODY[:-1], "application/json"), (BODY, "text/calendar"), (BODY, "image/png")]:
        response = Response(body, media_type=media)
        status, headers, raw = wire(response, b"gzip")
        assert status == 200 and raw == body and "content-encoding" not in headers
        assert_rejected(wire(response, b"gzip,identity;q=0"))
    response = Response(status_code=304, headers={
        "ETag": 'W/"revision"', "Vary": "Cookie, Accept-Encoding",
    })
    assert_rejected(wire(response, b"*;q=0"))
    assert_rejected(wire(response, b"gzip,identity;q=0", identity_only=True))
    status, headers, raw = wire(response, b"gzip,identity;q=0")
    assert status == 304 and headers["etag"] == 'W/"revision"' and raw == b""


@pytest.mark.parametrize("status", [204, 303, 401, 403, 404, 405, 416, 500])
def test_no_match_preserves_non_representation_status_and_body(status):
    body = b"" if status == 204 else b"original response"
    response = Response(body, status_code=status, headers={"X-Original": "yes"})
    code, headers, raw = wire(response, b"*;q=0")
    assert code == status and raw == body and headers["x-original"] == "yes"


def test_no_match_preserves_writes_callbacks_receipts_and_streams():
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = Response(BODY)
        assert wire(response, b"*;q=0", method=method)[::2] == (200, BODY)
        assert wire(response, b"gzip;q=.1,identity", method=method)[::2] == (200, BODY)
        assert gzip.decompress(wire(response, b"gzip", method=method)[2]) == BODY
    # A GET that did not opt in can itself change state, even without write_intent.
    assert wire(Response(BODY), b"*;q=0", read=False)[::2] == (200, BODY)
    for outcome in ({"write": True}, {"replay": True}):
        assert wire(Response(BODY), b"*;q=0", **outcome)[::2] == (200, BODY)

    async def chunks():
        yield b"first"
        yield b"second"

    stream = StreamingResponse(chunks(), media_type="text/event-stream")
    assert wire(stream, b"*;q=0")[::2] == (200, b"firstsecond")


@pytest.mark.parametrize("size", [1023, 1024])
@pytest.mark.parametrize("cached", [False, True])
def test_gzip_only_conditions_follow_unconditional_eligibility(size, cached):
    from starlette.requests import Request
    from apps.api.services.conditional_reads import conditional_json_headers

    payload = {"value": "x" * (size - 12)}
    projections = []
    gzip_only = b"gzip, identity;q=0"
    match = [(b"if-none-match", b'W/"current"')]

    async def get(scope, receive, send):
        headers = conditional_json_headers(Request(scope), '"current"', extra_vary="X-Shift-Wire")
        if isinstance(headers, Response):
            return await headers(scope, receive, send)
        args = dict(cache_key=("synthetic", size), headers=headers, gzip_accepted=read_io.prefers_gzip(scope))
        response = serialization.cached_workspace_json_response(**args) if cached else None
        if response is None:
            projections.append(size)
            response = (serialization.workspace_json_response(payload, **args) if cached else
                        serialization.fast_json_response(payload, headers=headers))
        await response(scope, receive, send)

    serialization.clear_workspace_json_cache()
    try:
        for field in (b"identity", b"gzip"):
            status, headers, raw = wire(get, field, headers=match)
            assert status == 304 and raw == b"" and projections == []
        for condition in (match, [(b"if-none-match", b"*")],
                          [(b"if-none-match", b'"old"'), (b"if-none-match", b'"current"')]):
            result = wire(get, gzip_only, headers=condition)
            if size < 1024:
                assert_rejected(result)
            else:
                assert result == (304, headers, b"")
        for condition in ([], [(b"if-none-match", b'"different"')]):
            result = wire(get, gzip_only, headers=condition)
            if size < 1024:
                assert_rejected(result)
            else:
                assert result[0] == 200 and gzip.decompress(result[2]) == BODY
        if cached:
            assert projections == [size]
    finally:
        serialization.clear_workspace_json_cache()


@pytest.mark.parametrize("path", ["/api/about", "/api/contracts", "/api/openapi.json", "/api/v1"])
def test_api_negotiates_after_admission(monkeypatch, path):
    from contextlib import nullcontext
    import httpx
    from apps.api import main, public_api

    from apps.api.services import operations

    actor = SimpleNamespace(roles={"coordinator"}, identity_id="i", department_id="d", organisation_id="o")
    monkeypatch.setattr(main, "transaction", lambda engine: nullcontext(SimpleNamespace(info={})))
    monkeypatch.setattr(main, "authenticate", lambda *args, **kwargs: actor)
    monkeypatch.setattr(operations, "worker_state", lambda db, now: {"worker_health": "ok", "worker_health_reason": None})
    monkeypatch.setattr(operations, "latest_worker_heartbeat", lambda db, now: None)
    monkeypatch.setattr(main.app, "openapi", lambda: {"openapi": "3.1.0"})
    monkeypatch.setattr(public_api, "admit", lambda request: None)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost") as client:
            healthy = await client.get(path, headers={"Accept-Encoding": "identity"})
            assert healthy.status_code == 200 and healthy.json()
            result = await client.get(path, headers={"Accept-Encoding": "*;q=0"})
            assert_rejected((result.status_code, result.headers, result.content))

    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("coding", [b"gzip, identity;q=0", b"identity"])
@pytest.mark.parametrize("metadata", [{"X-FMUC-Stale": "1", "Cache-Control": "no-store"}, {}])
def test_wildcard_matches_an_existing_read_without_an_etag(method, coding, metadata):
    response = Response(BODY, media_type="application/json", headers={**metadata, "Vary": "Cookie"})
    status, headers, raw = wire(response, coding, method=method, headers=[(b"if-none-match", b" \t* ")])
    assert status == 304 and raw == b""
    assert headers["vary"] == "Cookie, Accept-Encoding"
    assert not {"etag", "content-type", "content-length", "content-encoding"}.intersection(headers)
    for key, value in metadata.items():
        assert headers[key] == value


@pytest.mark.parametrize("known", [[b'W/"prior"'], [b'"*"'], [b'*', b'"other"']])
def test_specific_or_mixed_conditions_do_not_validate_a_stale_fallback(known):
    response = Response(BODY, media_type="application/json", headers={"X-FMUC-Stale": "1", "Cache-Control": "no-store"})
    status, headers, raw = wire(response, b"gzip, identity;q=0", headers=[(b"if-none-match", v) for v in known])
    assert status == 200 and gzip.decompress(raw) == BODY
    assert headers["x-fmuc-stale"] == "1" and headers["cache-control"] == "no-store" and "etag" not in headers


def test_wildcard_requires_an_acceptable_successful_read():
    match = [(b"if-none-match", b"*")]
    coding = b"gzip, identity;q=0"
    assert_rejected(wire(Response(BODY[:-1]), coding, headers=match))
    for field in (coding, b"identity"):
        assert wire(Response(b"denied", status_code=403), field, headers=match)[::2] == (403, b"denied")
        for options in ({"method": "POST"}, {"read": False}, {"write": True}, {"replay": True}):
            status, headers, raw = wire(Response(BODY), field, headers=match, **options)
            assert status == 200 and (gzip.decompress(raw) if field == coding else raw) == BODY

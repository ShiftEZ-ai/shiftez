"""The stateless agent protocol exercises the registered screen routes as a test grant."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from pydantic import TypeAdapter
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from apps.api import agent_transport as transport, models as m
from apps.api.agent_tools import compile_tool, tool_routes
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.errors import require
from apps.api.services.agent_tokens import AgentGrant
from packages.contracts import schemas as s
from packages.contracts.agent_access import AGENT_PATH, EMPLOYEE_READ
from packages.contracts.agent_tools import (
    INSTRUCTIONS, LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION, TOOLS,
)

from .clock_support import freeze_clock
from .governance_support import identity
from .test_agent_oauth import enable, set_agent_access, tokens_for
from .test_announcement_receipts import notice
from .test_open_swap_requests import offer as open_offer
from .test_requests_unified import leave
from .test_staff_swaps import offered, source_pair


TOKEN = "Bearer synthetic-test-grant"
START, END = "2026-10-04", "2026-10-05"
BEFORE_FIRST_DUTY = datetime(2026, 10, 3, tzinfo=timezone.utc)


def install_grant(h, role="staff", *, enabled=True, scopes=frozenset({EMPLOYEE_READ}), actor_change=None):
    screen = h.client(role)
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, screen.cookies["rota_session"], settings=h.settings)
    grant = AgentGrant("synthetic-grant", "synthetic-client", replace(actor, session_id=""), scopes)
    if actor_change is not None:
        grant = replace(grant, actor=actor_change(grant.actor))
    audit = []

    def resolve(request):
        require(request.headers.get("authorization") == TOKEN, "AUTH_REQUIRED", "Sign in to continue", 401)
        require(enabled, "AGENT_ACCESS_OFF", "Agent access is off for this department", 403)
        return grant

    def record(holder, evidence):
        audit.append((holder, evidence.tool, evidence.outcome, evidence.correlation_id, evidence))

    h.app.state.settings = replace(h.app.state.settings, agent_access_enabled=True)
    h.app.state.agent_backend = transport.AgentBackend(resolve, record)
    return grant, audit


def rpc(h, method, params=None, *, version=PROTOCOL_VERSION, request_id=1, headers=None, meta=None):
    params = dict(params or {})
    fields = {"Authorization": TOKEN, "Origin": h.settings.public_origin,
              "Accept": "application/json, text/event-stream"}
    if version is not None:
        fields["MCP-Protocol-Version"] = version
    if version == PROTOCOL_VERSION:
        fields["Mcp-Method"] = method
        if method == "tools/call":
            fields["Mcp-Name"] = params["name"]
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientInfo": {"name": "Synthetic client", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        for key, value in (meta or {}).items():
            if value is None:
                params["_meta"].pop("io.modelcontextprotocol/" + key)
            else:
                params["_meta"]["io.modelcontextprotocol/" + key] = value
    if headers:
        fields.update(headers)
    message = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        message["id"] = request_id
    return TestClient(h.app, base_url=h.settings.public_origin).post(AGENT_PATH, headers=fields, json=message)


def call(h, name, arguments=None, **options):
    return rpc(h, "tools/call", {"name": name, "arguments": arguments or {}}, **options)


def advertised(h, **options):
    """Output schemas exactly as tools/list advertises them to the grant holder."""
    return {tool["name"]: tool["outputSchema"] for tool in rpc(h, "tools/list", **options).json()["result"]["tools"]}


def conforms(schema, result):
    """Revision 2026-07-28 server/tools#output-schema: successful structured content conforms to the schema."""
    assert "isError" not in result
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(result["structuredContent"])
    return result["structuredContent"]


def failure(result):
    """A tool execution error carries the screen's error body as text only, never as structured content."""
    assert result["isError"] is True and "structuredContent" not in result
    return json.loads(result["content"][0]["text"])


def test_live_grant_uses_the_bound_route_and_records_call_metadata(h, tmp_path, monkeypatch):
    enable(h, tmp_path)
    access = tokens_for(h)["access_token"]
    response = call(h, "find_colleague", headers={"Authorization": f"Bearer {access}", "Origin": ""})
    assert response.status_code == 403
    client = TestClient(h.app, base_url=h.settings.public_origin)
    ticks = iter((1_000_000, 25_500_000))
    monkeypatch.setattr(transport, "monotonic_ns", lambda: next(ticks))
    response = client.post(AGENT_PATH, headers={
        "X-Correlation-Id": "1" * 24, "X-Trace-Id": "private@example.test",
        "traceparent": f"00-{'2' * 32}-{'3' * 16}-01",
        "Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": LEGACY_PROTOCOL_VERSION,
    }, json={"jsonrpc": "2.0", "id": "private@example.test", "method": "tools/call",
             "params": {"name": "find_colleague"}})
    assert response.status_code == 200
    assert response.json()["result"]["structuredContent"] == h.get("staff", "/api/directory")
    with transaction(h.app.state.engine) as db:
        audit = db.scalars(select(m.AgentCall)).one()
        grant = db.get(m.AgentGrant, audit.grant_id)
        assert (audit.organisation_id, audit.client_id) == (grant.organisation_id, grant.client_id)
        assert (audit.tool, audit.outcome, audit.correlation_id) == (
            "find_colleague", "OK", response.headers["x-correlation-id"])
        assert audit.correlation_id != "1" * 24
        assert (audit.transport_status, audit.downstream_status, audit.elapsed_ms, audit.error_code) == (
            200, 200, 24, None)
    row, = h.get("auditor", "/api/agent-calls")["calls"]
    assert (row["transport_status"], row["downstream_status"], row["elapsed_ms"], row["error_code"]) == (
        200, 200, 24, None)
    assert row["correlation_id"] == response.headers["x-correlation-id"]
    for private in (access, "private@example.test", "2" * 32):
        assert private not in json.dumps(row)


def test_live_error_diagnostics_use_server_classification_only(h, tmp_path, monkeypatch):
    enable(h, tmp_path)
    access = tokens_for(h)["access_token"]
    route = tool_routes(h.app.routes)["find_colleague"].route

    async def refuse(scope, receive, send):
        raise transport.Problem(503, "PRIVATE_CODE", "private@example.test", {"token": "private detail"})

    monkeypatch.setattr(route, "app", refuse)
    headers = {"Authorization": f"Bearer {access}"}
    refused = call(h, "find_colleague", headers=headers)
    assert failure(refused.json()["result"])["code"] == "PRIVATE_CODE"
    invalid = call(h, "find_colleague", {"code": "PRIVATE_ARGUMENT"}, headers=headers)
    assert invalid.json()["error"]["code"] == -32602
    expected = {
        refused.headers["x-correlation-id"]: (200, 503, "DOWNSTREAM_ERROR"),
        invalid.headers["x-correlation-id"]: (200, None, "INVALID_PARAMS"),
    }
    with transaction(h.app.state.engine) as db:
        assert {row.correlation_id: (row.transport_status, row.downstream_status, row.error_code)
                for row in db.scalars(select(m.AgentCall))} == expected
    rows = h.get("admin", "/api/agent-calls")["calls"]
    assert {row["correlation_id"]: (row["transport_status"], row["downstream_status"], row["error_code"])
            for row in rows} == expected
    assert all(row["outcome"] == row["error_code"] and row["elapsed_ms"] >= 0 for row in rows)
    for private in (access, "PRIVATE_CODE", "private@example.test", "private detail", "PRIVATE_ARGUMENT"):
        assert private not in json.dumps(rows)


def test_available_methods_and_both_stateless_protocol_revisions(h):
    grant, audit = install_grant(h)
    result = rpc(h, "server/discover").json()["result"]
    assert result["supportedVersions"] == [PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION]
    assert result["resultType"] == "complete"
    assert (result["cacheScope"], result["ttlMs"]) == ("private", 0)
    assert result["capabilities"] == {"tools": {}}
    assert result["instructions"] == INSTRUCTIONS
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"] == transport.SERVER_INFO
    initialize = rpc(h, "initialize", {"protocolVersion": LEGACY_PROTOCOL_VERSION}, version=None)
    assert initialize.json()["result"]["protocolVersion"] == LEGACY_PROTOCOL_VERSION
    assert "mcp-session-id" not in initialize.headers
    assert rpc(h, "notifications/initialized", version=LEGACY_PROTOCOL_VERSION, request_id=None).status_code == 202
    assert rpc(h, "ping", version=LEGACY_PROTOCOL_VERSION).json()["result"] == {}
    assert rpc(h, "ping").json()["result"] == {"resultType": "complete"}
    for version in (PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION):
        result = rpc(h, "tools/list", version=version).json()["result"]
        if version == PROTOCOL_VERSION:
            assert (result["cacheScope"], result["ttlMs"]) == ("private", 0)
        else:
            assert set(result) == {"tools"}
        listing = result["tools"]
        assert [tool["name"] for tool in listing] == [tool.name for tool in TOOLS]
        for item, spec in zip(listing, TOOLS):
            assert item["title"] == spec.title and item["description"] == spec.description
            assert item["annotations"] == {"readOnlyHint": True, "openWorldHint": False}
    unknown = rpc(h, "other")
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, -32601)
    legacy_unknown = rpc(h, "other", version=LEGACY_PROTOCOL_VERSION)
    assert (legacy_unknown.status_code, legacy_unknown.json()["error"]["code"]) == (200, -32601)
    assert call(h, "find_colleague", headers={"Mcp-Name": "=?base64?ZmluZF9jb2xsZWFndWU=?="}).status_code == 200
    assert audit[0][:3] == (grant, "find_colleague", "OK")
    client = TestClient(h.app, base_url=h.settings.public_origin)
    assert client.get(AGENT_PATH).status_code == 405
    assert client.delete(AGENT_PATH, headers={"Origin": h.settings.public_origin}).headers["allow"] == "POST"
    batch = client.post(AGENT_PATH, headers={"Authorization": TOKEN, "Origin": h.settings.public_origin,
                        "Accept": "application/json, text/event-stream"}, json=[])
    assert batch.json()["error"]["code"] == -32600


def test_protocol_refusals_precede_dispatch(h):
    _, audit = install_grant(h)
    for headers in ({"Mcp-Method": "ping"}, {"Mcp-Name": "my_schedule"}, {"Mcp-Name": "=?base64?!?="}):
        response = call(h, "find_colleague", headers=headers)
        assert (response.status_code, response.json()["error"]["code"]) == (400, -32020)
    response = rpc(h, "ping", version="2025-06-18")
    assert (response.status_code, response.json()["error"]["code"]) == (400, -32022)
    assert response.json()["error"]["data"]["supported"] == [PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION]
    for params in (None, {"_meta": {"io.modelcontextprotocol/protocolVersion": LEGACY_PROTOCOL_VERSION}}):
        response = rpc(h, "ping", params, version=None)
        assert (response.status_code, response.json()["error"]["code"]) == (400, -32020)
    assert call(h, "not_a_tool").json()["error"]["code"] == -32602
    assert audit == []
    for name, arguments in (("get_colleague", {"person_id": "invalid"}),
                            ("my_requests", {"person_id": h.seed["people"][1]}),
                            ("my_notifications", {"limit": "5"})):
        assert call(h, name, arguments).json()["error"]["code"] == -32602
    assert [row[1:3] for row in audit] == [(name, "INVALID_PARAMS") for name in
                                           ("get_colleague", "my_requests", "my_notifications")]


def test_request_metadata_follows_the_protocol_revision(h):
    """Revision 2026-07-28 basic/index#_meta: clientInfo is optional; missing or malformed required fields are
    malformed requests (-32602, 400 Bad Request); header and body disagreement is HeaderMismatch (-32020, 400)."""
    _, audit = install_grant(h)
    for method in ("server/discover", "ping", "tools/list"):
        response = rpc(h, method, meta={"clientInfo": None})
        assert response.status_code == 200 and response.json()["result"]["resultType"] == "complete"
    response = call(h, "find_colleague", meta={"clientInfo": None})
    assert response.json()["result"]["structuredContent"]["people"]
    assert [row[1:3] for row in audit] == [("find_colleague", "OK")]
    for meta in ({"clientCapabilities": None}, {"clientCapabilities": []}, {"clientInfo": "Synthetic client"},
                 {"clientInfo": {"name": "Synthetic client"}}, {"protocolVersion": None}):
        for response in (rpc(h, "ping", meta=meta), call(h, "find_colleague", meta=meta)):
            assert (response.status_code, response.json()["error"]["code"]) == (400, -32602), meta
    response = rpc(h, "ping", meta={"protocolVersion": LEGACY_PROTOCOL_VERSION})
    assert (response.status_code, response.json()["error"]["code"]) == (400, -32020)
    response = rpc(h, "ping", headers={"MCP-Protocol-Version": LEGACY_PROTOCOL_VERSION})
    assert (response.status_code, response.json()["error"]["code"]) == (400, -32020)
    assert len(audit) == 1


def test_unsupported_versions_list_the_supported_revisions(h):
    """Decision for issue 2423, from revision 2026-07-28 transports/streamable-http#protocol-version-header:
    a published revision the server does not support gets 400 with UnsupportedProtocolVersion (-32022), the
    requested version and both supported revisions. A missing version header is HeaderMismatch (-32020), except
    on the legacy initialize handshake, whose version is in its parameters."""
    install_grant(h)
    supported = [PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION]
    for version in ("2025-06-18", "2025-03-26", "2024-11-05"):
        response = rpc(h, "tools/list", version=version)
        assert response.status_code == 400
        assert response.json()["error"] == {"code": -32022, "message": "Unsupported protocol version",
                                            "data": {"requested": version, "supported": supported}}
        response = rpc(h, "initialize", {"protocolVersion": version}, version=None)
        assert response.status_code == 400
        assert response.json()["error"]["data"] == {"requested": version, "supported": supported}
    for method in ("tools/list", "ping", "notifications/initialized"):
        response = rpc(h, method, version=None, request_id=None if method.startswith("notifications/") else 1)
        assert response.status_code == 400
        assert response.json()["error"] == {"code": -32020, "message": "The MCP-Protocol-Version header is required"}
    legacy = rpc(h, "initialize", {"protocolVersion": LEGACY_PROTOCOL_VERSION}, version=None)
    assert legacy.status_code == 200 and legacy.json()["result"]["protocolVersion"] == LEGACY_PROTOCOL_VERSION


def test_modern_requests_need_named_parameters(h):
    _, audit = install_grant(h)
    client = TestClient(h.app, base_url=h.settings.public_origin)
    for params in ([], "ping", 1, None):
        for version, status in ((PROTOCOL_VERSION, 400), (LEGACY_PROTOCOL_VERSION, 200)):
            response = client.post(AGENT_PATH, headers={
                "Authorization": TOKEN, "Origin": h.settings.public_origin,
                "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": version, "Mcp-Method": "ping",
            }, json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": params})
            assert (response.status_code, response.json()["error"]["code"]) == (status, -32602), (params, version)
    assert audit == []


def test_disabled_department_returns_no_discovery_listing_or_tool_result(h, tmp_path):
    enable(h, tmp_path)
    access = tokens_for(h)["access_token"]
    headers = {"Authorization": "Bearer " + access}
    assert rpc(h, "tools/list", headers=headers).json()["result"]["tools"]

    set_agent_access(h, "admin", False)
    for response in (rpc(h, "server/discover", headers=headers),
                     rpc(h, "tools/list", headers=headers),
                     call(h, "find_colleague", headers=headers)):
        assert response.status_code == 403
        assert set(response.json()) == {"error"}
        assert response.json()["error"]["code"] == "AGENT_ACCESS_OFF"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.AgentCall.id)) is None


def test_off_or_unlinked_grant_and_scope_refusal(h):
    client = TestClient(h.app, base_url=h.settings.public_origin)
    assert client.get(AGENT_PATH).status_code == 404
    assert rpc(h, "server/discover").status_code == 404
    install_grant(h, enabled=False)
    for method in ("server/discover", "ping", "tools/list"):
        assert rpc(h, method).json()["error"]["code"] == "AGENT_ACCESS_OFF"
    install_grant(h, actor_change=lambda actor: replace(actor, person_id=None))
    challenge = rpc(h, "ping").headers["www-authenticate"]
    assert 'error="invalid_token"' in challenge
    assert f'scope="{EMPLOYEE_READ}"' in challenge
    _, audit = install_grant(h, scopes=frozenset())
    assert rpc(h, "tools/list").json()["result"]["tools"] == []
    denied = call(h, "find_colleague")
    assert denied.status_code == 403 and 'error="insufficient_scope"' in denied.headers["www-authenticate"]
    assert f'scope="{EMPLOYEE_READ}"' in denied.headers["www-authenticate"]
    evidence = audit[0][4]
    assert (evidence.transport_status, evidence.downstream_status, evidence.error_code) == (
        403, None, "INSUFFICIENT_SCOPE")


def test_tool_schema_file_matches_routes_and_rejects_missing_model(h, monkeypatch):
    compiled = tool_routes(h.app.routes)
    artifact = Path(__file__).resolve().parents[1] / "packages/contracts/agent-tools.json"
    assert json.loads(artifact.read_text(encoding="utf-8")) == [tool.declaration() for tool in compiled.values()]
    tool = compiled["my_schedule"]
    monkeypatch.setattr(tool.route, "response_model", None)
    with pytest.raises(ValueError, match="requires a route response model"):
        compile_tool(tool.spec, tool.route)


def test_live_tool_reads_and_their_audit_run_in_the_grant_holders_organisation(h, tmp_path):
    """Each dispatched read opens its own transaction, so it binds the organisation as session authentication does:
    PostgreSQL row security and fail-closed tenant reads see no context otherwise. The audit write binds it too."""
    enable(h, tmp_path)
    access = tokens_for(h)["access_token"]
    reads, audits = [], []

    def read(state):
        if state.session.info.get("workspace_actor") is not None:
            reads.append(state.session.info.get("rota_organisation_id"))

    def audit(session, *_):
        if any(isinstance(row, m.AgentCall) for row in session.new):
            audits.append(session.info.get("rota_organisation_id"))

    event.listen(Session, "do_orm_execute", read)
    event.listen(Session, "before_flush", audit)
    try:
        for name, arguments in (("find_colleague", {}), ("my_schedule", {"start": START, "end": END}),
                                ("my_requests", {}), ("announcements", {}), ("my_notifications", {}),
                                ("my_leave_balances", {})):
            before = len(reads)
            result = call(h, name, arguments, headers={"Authorization": f"Bearer {access}"}).json()["result"]
            assert "isError" not in result, (name, result)
            assert len(reads) > before, name
    finally:
        event.remove(Session, "do_orm_execute", read)
        event.remove(Session, "before_flush", audit)
    organisation_id = h.seed["organisation_id"]
    assert set(reads) == {organisation_id} and audits == [organisation_id] * 6
    with transaction(h.app.state.engine) as db:
        assert set(db.scalars(select(m.AgentCall.organisation_id))) == {organisation_id}


def test_internal_read_keeps_only_its_own_headers_and_correlation(h, monkeypatch):
    install_grant(h)
    route = tool_routes(h.app.routes)["find_colleague"].route
    handler = route.app
    seen = []

    async def observe(scope, receive, send):
        seen.append((scope["method"], scope["route"], scope["headers"], scope["state"]["correlation_id"]))
        await handler(scope, receive, send)

    monkeypatch.setattr(route, "app", observe)
    response = call(h, "find_colleague", headers={"Cookie": "rota_session=synthetic", "X-CSRF-Token": "synthetic",
                                                "If-None-Match": '"synthetic"'})
    host = response.request.url.netloc
    assert response.status_code == 200 and response.json()["result"]["structuredContent"]["people"]
    assert seen == [("GET", route, [(b"host", host)], response.headers["x-correlation-id"])]


def test_tool_read_timeout_matches_the_screen_and_is_audited(h, monkeypatch):
    _, audit = install_grant(h)
    route = tool_routes(h.app.routes)["find_colleague"].route

    async def time_out(scope, receive, send):
        raise PoolTimeout("Synthetic exhausted connection pool")

    monkeypatch.setattr(route, "app", time_out)
    screen = h.client("staff").get("/api/directory")
    assert screen.status_code == 503
    expected = screen.json()["error"]
    assert expected["code"] == s.DATABASE_READ_TIMEOUT
    response = call(h, "find_colleague")
    assert response.status_code == 200
    result = response.json()["result"]
    assert failure(result) == expected
    assert audit[0][4].transport_status == 200
    assert audit[0][4].downstream_status == 503
    assert audit[0][4].error_code == s.DATABASE_READ_TIMEOUT
    assert [row[1:4] for row in audit] == [
        ("find_colleague", s.DATABASE_READ_TIMEOUT, response.headers["x-correlation-id"])]


@pytest.mark.parametrize("role", [role for role in s.ROLE_NAMES if role not in (*s.SYSTEM_ROLES, s.INSTALLATION_ADMIN_ROLE)])
def test_each_tool_gets_the_same_screen_json_for_the_grant_holder(h, monkeypatch, role):
    freeze_clock(monkeypatch, BEFORE_FIRST_DUTY)
    publication, assignment, _, _ = source_pair(h)
    offered(h, publication, assignment)
    leave(h)
    notice(h, {"roles": ["staff"]})
    person, colleague, _ = h.seed["people"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, colleague).work_phone = "5550100"
        contact_type = db.scalar(select(m.ContactType).where(m.ContactType.department_id == h.seed["department_id"],
                                                             m.ContactType.legacy_field == "work_phone"))
        contact_type.visibility = {"mode": "roles", "roles": ["coordinator"]}
    viewer = "staff"
    if role != "staff":
        viewer = "agent_" + role
        identity(h, viewer, [role], person)
    grant, audit = install_grant(h, viewer)
    screen = h.client(viewer)
    dates = {"start": START, "end": END}
    personal = {"person_id": grant.actor.person_id}
    calendar = h.client("staff").get("/api/calendar", params={**dates, **personal}).json()
    session_id = next(event["shift_id"] for event in calendar["events"] if event["kind"] == "duty")
    compiled = tool_routes(h.app.routes)
    inputs = {
        "my_schedule": (dates, {**dates, **personal}),
        "get_duty": ({"date": START, "session_id": session_id}, {**dates, "session_id": session_id}),
        "find_colleague": ({}, {}),
        "get_colleague": ({"person_id": colleague}, {}),
        "my_requests": ({}, personal),
        "announcements": ({}, {}),
        "my_notifications": ({}, {}),
        "my_leave_balances": ({}, {}),
    }
    schemas = advertised(h)
    assert schemas.keys() == inputs.keys() == compiled.keys()
    outcomes = []
    for name, (arguments, query) in inputs.items():
        tool = compiled[name]
        expected = screen.get(tool.spec.path.format(person_id=colleague), params=query)
        assert expected.status_code in {200, 403, 404}, expected.text
        kwargs = {"headers": {"If-None-Match": expected.headers["etag"]}} if "etag" in expected.headers else {}
        got = call(h, name, arguments, **kwargs).json()["result"]
        if expected.status_code == 200:
            payload = expected.json()
            TypeAdapter(tool.route.response_model).validate_python(payload)
            if name == "find_colleague":
                entry = next(person for person in payload["people"] if person["id"] == colleague)
                assert ("work_phone" in entry) == (role in {"coordinator", "admin"})
            if tool.wraps_list:
                payload = {"items": payload}
            outcomes.append((name, "OK"))
            conforms(schemas[name], got)
        else:
            payload = expected.json()["error"]
            outcomes.append((name, payload["code"]))
            assert failure(got) == payload
            continue
        assert got["structuredContent"] == payload
        assert json.loads(got["content"][0]["text"]) == payload
    missing = uuid4()
    refused = screen.get(f"/api/people/{missing}/card").json()["error"]
    got = call(h, "get_colleague", {"person_id": str(missing)}).json()["result"]
    assert failure(got) == refused
    assert [row[1:3] for row in audit] == outcomes + [("get_colleague", refused["code"])]
    assert all(row[0] == grant and len(row[3]) == 24 for row in audit)


@pytest.mark.parametrize("role", ["staff", "coordinator", "approver", "programme_lead"])
def test_my_requests_returns_the_holders_requests_and_swaps(h, monkeypatch, role):
    freeze_clock(monkeypatch, BEFORE_FIRST_DUTY)
    publication, first, second, source = source_pair(h, third=True)
    outbound = offered(h, publication, first)
    # A second offer after ending the first records the person on the incoming side too.
    h.command("staff", "swap.withdraw", {"reason": "Synthetic offer replaced"}, outbound["id"], outbound["revision"])
    person, colleague, _ = h.seed["people"]
    inbound = h.command("staff_two", "swap.offer", {"publication_id": publication, "assignment_id": second,
        "recipient_person_id": person, "expires_at": (m.now() + timedelta(days=1)).isoformat(),
        "reason": "Synthetic incoming exchange"})["swap"]
    third = source["shifts"][2]["participants"][0]["id"]
    open_swap = open_offer(h, publication, third, "give", "staff_three")
    assert open_swap["id"] in {row["id"] for row in h.get("staff", "/api/requests/all")["items"]}
    own = leave(h)
    other = leave(h, "coordinator", colleague)
    viewer = "staff"
    if role != "staff":
        viewer = "agent_" + role
        identity(h, viewer, [role, "staff"] if role == "programme_lead" else [role], person)
    install_grant(h, viewer)
    expected = h.get(viewer, "/api/requests/all?person_id=" + person)
    got = conforms(advertised(h)["my_requests"], call(h, "my_requests").json()["result"])
    assert got == expected
    ids = {entry["id"] for entry in got["items"]}
    assert ids == {outbound["id"], inbound["id"], own["id"]}
    assert not {other["id"], open_swap["id"]} & ids


def test_agent_context_cannot_authorize_other_routes_or_commands(h):
    grant, _ = install_grant(h)

    async def with_grant(scope, receive, send):
        route = next(route for route in h.app.routes if route.path == scope["path"])
        scope[transport.GRANT_CONTEXT] = (grant, route)
        await h.app(scope, receive, send)

    cli = TestClient(with_grant, base_url=h.settings.public_origin)
    assert cli.get("/api/me").json()["error"]["code"] == "FORBIDDEN"
    commands = cli.post("/api/commands", headers={"Origin": h.settings.public_origin},
                        json={"kind": "workspace.create", "payload": {}})
    assert commands.status_code in {401, 403}


def test_a_grant_context_for_one_read_fails_on_another_read(h):
    grant, _ = install_grant(h)
    routes = tool_routes(h.app.routes)
    directory, calendar = routes["find_colleague"].route, routes["my_schedule"].route

    async def with_directory_grant(scope, receive, send):
        scope[transport.GRANT_CONTEXT] = (grant, directory)
        await h.app(scope, receive, send)

    cli = TestClient(with_directory_grant, base_url=h.settings.public_origin)
    assert cli.get("/api/directory").json()["people"]
    refused = cli.get(calendar.path, params={"start": START, "end": END, "person_id": grant.actor.person_id})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "FORBIDDEN")


@pytest.mark.parametrize("field", ["rate_agent_person_per_minute", "rate_agent_department_per_minute"])
def test_tool_limits_are_enforced_and_audited(h, monkeypatch, field):
    freeze_clock(monkeypatch)
    limits = dict.fromkeys(("rate_agent_person_per_minute", "rate_agent_department_per_minute"), 0)
    limits[field] = 1
    monkeypatch.setattr(h.app.state, "settings", replace(h.settings, **limits))
    _, audit = install_grant(h)
    assert call(h, "find_colleague").json()["result"]["structuredContent"]["people"]
    refused = call(h, "find_colleague").json()["result"]
    assert failure(refused)["code"] == "RATE_LIMITED"
    assert [row[2] for row in audit] == ["OK", "RATE_LIMITED"]


@pytest.mark.parametrize("method", ["server/discover", "ping", "tools/list", "unknown_tool"])
def test_discovery_listing_ping_and_unknown_tools_share_the_call_limit(h, monkeypatch, method):
    """Decision for issue 2423: every authenticated request locks its grant, so each counts toward the same
    identity and department limits. Only known tool call requests are audited."""
    freeze_clock(monkeypatch)
    monkeypatch.setattr(h.app.state, "settings", replace(h.settings, rate_agent_person_per_minute=2))
    _, audit = install_grant(h)
    send = (lambda: call(h, "not_a_tool")) if method == "unknown_tool" else (lambda: rpc(h, method))
    assert send().status_code == 200
    assert rpc(h, "notifications/initialized", request_id=None).status_code == 202
    refused = send()
    assert refused.status_code == 429 and refused.headers["retry-after"]
    assert refused.json() == {"error": {"code": "RATE_LIMITED", "message": "Too many agent requests for this person",
                                        "details": {"retry_after": int(refused.headers["retry-after"])}}}
    assert failure(call(h, "find_colleague").json()["result"])["code"] == "RATE_LIMITED"
    assert [row[1:3] for row in audit] == [("find_colleague", "RATE_LIMITED")]


def test_known_tool_notifications_count_once_and_never_run(h, monkeypatch):
    """A tools/call without an id is a notification: it is accepted with 202, charged once against the shared
    limits, never dispatched and never audited. A tool call request is charged once, in the audited call."""
    freeze_clock(monkeypatch)
    monkeypatch.setattr(h.app.state, "settings", replace(h.settings, rate_agent_person_per_minute=3))
    _, audit = install_grant(h)
    route = tool_routes(h.app.routes)["find_colleague"].route
    handler, dispatched = route.app, []

    async def observe(scope, receive, send):
        dispatched.append(scope["path"])
        await handler(scope, receive, send)

    monkeypatch.setattr(route, "app", observe)
    assert call(h, "find_colleague", request_id=None).status_code == 202
    assert (dispatched, audit) == ([], [])
    assert call(h, "find_colleague").json()["result"]["structuredContent"]["people"]
    assert [row[1:3] for row in audit] == [("find_colleague", "OK")] and dispatched == ["/api/directory"]
    assert call(h, "find_colleague", request_id=None).status_code == 202
    refused = call(h, "find_colleague", request_id=None)
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "RATE_LIMITED"
    assert failure(call(h, "find_colleague").json()["result"])["code"] == "RATE_LIMITED"
    assert [row[1:3] for row in audit] == [("find_colleague", "OK"), ("find_colleague", "RATE_LIMITED")]
    assert dispatched == ["/api/directory"]


def test_invalid_tool_arguments_still_count_toward_the_call_limit(h, monkeypatch):
    freeze_clock(monkeypatch)
    monkeypatch.setattr(h.app.state, "settings", replace(h.settings, rate_agent_person_per_minute=1))
    _, audit = install_grant(h)
    assert call(h, "get_colleague", {"person_id": "invalid"}).json()["error"]["code"] == -32602
    denied = call(h, "find_colleague").json()["result"]
    assert failure(denied)["code"] == "RATE_LIMITED"
    assert [row[2] for row in audit] == ["INVALID_PARAMS", "RATE_LIMITED"]
    assert [(row.transport_status, row.downstream_status, row.error_code) for *_, row in audit] == [
        (200, None, "INVALID_PARAMS"), (200, None, "RATE_LIMITED")]

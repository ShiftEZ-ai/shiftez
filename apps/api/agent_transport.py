"""Stateless JSON-only employee tools on the Streamable HTTP binding."""
import base64
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
import json
import re
from time import monotonic_ns
from urllib.parse import urlencode, urlsplit

from fastapi import Request
from fastapi.middleware.asyncexitstack import AsyncExitStackMiddleware
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.exceptions import ExceptionMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Match

from packages.contracts.agent_access import AGENT_PATH, EMPLOYEE_READ
from packages.contracts.agent_tools import INSTRUCTIONS, LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION, PROTOCOL_VERSIONS, TOOLS
from packages.contracts.schemas import AGENT_CALL_ERROR_CODES, BRANDING_DEFAULTS, DATABASE_WRITER_BUSY
from . import models as m
from .agent_tools import ToolRoute, tool_routes
from .db import bind_organisation, transaction
from .errors import Problem, problem_payload, require
from .rate_limit import enforce
from .services.agent_oauth import RESOURCE_METADATA
from .services.agent_tokens import AgentGrant, authenticate_request
from .version import __version__


META = "io.modelcontextprotocol/"
GRANT_CONTEXT = "rota.agent_read"
READ_PATHS = frozenset(tool.path for tool in TOOLS)
ACCEPTED = {"application/json", "text/event-stream"}
SERVER_INFO = {"name": BRANDING_DEFAULTS["app_name"], "version": __version__}


@dataclass
class CallAudit:
    tool: str
    correlation_id: str
    transport_status: int | None = None
    downstream_status: int | None = None
    elapsed_ms: int | None = None
    error_code: str | None = "INTERNAL_ERROR"

    @property
    def outcome(self):
        return self.error_code or "OK"


@dataclass(frozen=True)
class AgentBackend:
    """The live token and audit interfaces also accept synthetic grants in tests."""
    authenticate: Callable[[Request], AgentGrant]
    audit_call: Callable[[AgentGrant, CallAudit], None]


def read_actor(request, write):
    context = request.scope.get(GRANT_CONTEXT)
    if context is None:
        return None
    grant, route = context
    require(not write and request.method == "GET" and request.scope.get("route") is route
            and route.path in READ_PATHS and route.methods == {"GET"},
            "FORBIDDEN", "Agent grants are restricted to tool reads", 403)
    return grant.actor


def _reply(request_id, result, *, modern):
    if modern:
        result = {"resultType": "complete", **result}
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})


def _error(request_id, code, message, *, status=200, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": error}, status_code=status)


def _bearer_problem(origin, problem, *, scope=None):
    headers = {}
    if problem.status == 401 or scope is not None:
        value = f'Bearer resource_metadata="{origin}{RESOURCE_METADATA}{AGENT_PATH}"'
        if scope is not None:
            value += f', error="insufficient_scope", scope="{scope}"'
        else:
            value += f', scope="{EMPLOYEE_READ}"'
            if problem.code != "AUTH_REQUIRED":
                value += ', error="invalid_token"'
        headers["WWW-Authenticate"] = value
    if (problem.status == 429 or problem.code == DATABASE_WRITER_BUSY) and isinstance(problem.details, dict) and problem.details.get("retry_after"):
        headers["Retry-After"] = str(problem.details["retry_after"])
    return JSONResponse({"error": problem_payload(problem)}, status_code=problem.status, headers=headers)


def _media_types(header):
    for value in header.split(","):
        media, *parameters = value.split(";")
        if not any(part.strip().lower() in {"q=0", "q=0.", "q=0.0", "q=0.00", "q=0.000"} for part in parameters):
            yield media.strip().lower()


def _name_header(name):
    if name is None:
        return None
    if name.startswith("=?base64?") and name.endswith("?="):
        return base64.b64decode(name[9:-2], validate=True).decode("utf-8")
    if any(not 32 <= ord(character) <= 126 and character != "\t" for character in name):
        raise ValueError("Invalid header character")
    return name


def _implementation(value):
    return isinstance(value, dict) and isinstance(value.get("name"), str) and isinstance(value.get("version"), str)


def _reject_json_constant(value):
    raise ValueError(f"{value} is not JSON")


def _transport_error(request, request_id, method, params):
    header_version = request.headers.get("mcp-protocol-version")
    meta = params.get("_meta")
    body_version = meta.get(META + "protocolVersion") if isinstance(meta, dict) else None
    if header_version == PROTOCOL_VERSION or body_version == PROTOCOL_VERSION:
        # Revision 2026-07-28 basic/index#_meta: protocolVersion and clientCapabilities are required, clientInfo is
        # optional. A request missing a required field is malformed: -32602 with 400 Bad Request.
        if not (isinstance(body_version, str) and isinstance(meta.get(META + "clientCapabilities"), dict)
                and _implementation(meta.get(META + "clientInfo", {"name": "", "version": ""}))):
            return False, _error(request_id, -32602, "Request metadata is missing or malformed", status=400)
        try:
            valid_name = method != "tools/call" or (
                isinstance(params.get("name"), str) and _name_header(request.headers.get("mcp-name")) == params["name"]
            )
        except (ValueError, UnicodeError):
            valid_name = False
        if not (header_version == body_version == PROTOCOL_VERSION
                and request.headers.get("mcp-method") == method and valid_name
                and all(len(request.headers.getlist(key)) <= 1 for key in
                        ("mcp-protocol-version", "mcp-method", "mcp-name"))):
            return False, _error(request_id, -32020, "MCP headers do not match the request", status=400)
        return True, None
    # Revision 2026-07-28 transports/streamable-http#protocol-version-header: the header is required. Clients
    # before 2025-06-18 are not supported, so a missing header is HeaderMismatch. Only the legacy initialize
    # handshake carries its version in the body instead.
    if header_version is None and method != "initialize":
        return False, _error(request_id, -32020, "The MCP-Protocol-Version header is required", status=400)
    version = header_version if header_version is not None else params.get("protocolVersion")
    if version != LEGACY_PROTOCOL_VERSION:
        return False, _error(request_id, -32022, "Unsupported protocol version", status=400,
                             data={"requested": version, "supported": PROTOCOL_VERSIONS})
    return False, None


async def _dispatch(request, dispatcher, tool: ToolRoute, grant: AgentGrant, path, query, audit):
    origin = urlsplit(request.app.state.settings.public_origin)
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "GET", "scheme": origin.scheme,
        "path": path, "raw_path": path.encode("ascii"), "root_path": "",
        "query_string": urlencode(query).encode("ascii"),
        "headers": [(b"host", origin.netloc.encode("ascii"))],
        "app": request.app,
        "state": {"correlation_id": audit.correlation_id, "database": request.state.database},
        GRANT_CONTEXT: (grant, tool.route),
    }
    matched = next((route for route in request.app.routes if route.matches(scope)[0] == Match.FULL), None)
    require(matched is tool.route, "FORBIDDEN", "The tool has no matching read route", 403)
    chunks = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status = message["status"]
            if isinstance(status, int) and 100 <= status <= 599:
                audit.downstream_status = status
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await dispatcher(scope, receive, send)
    # Only the internal exception handler's classification is evidence. A response body can echo input.
    return scope["state"].get("error_code"), json.loads(b"".join(chunks))


def _tool_result(payload, *, failed=False):
    """Revision 2026-07-28 server/tools: structured content must conform to the output schema, so a refusal
    carries the screen's error body only as text and is marked as a tool execution error."""
    result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]}
    if failed:
        result["isError"] = True
    else:
        result["structuredContent"] = payload
    return result


def _limits(app, actor):
    engine, settings = app.state.engine, app.state.settings
    enforce(engine, "agent-call-person", (actor.identity_id,), settings.rate_agent_person_per_minute,
            60, "Too many agent requests for this person")
    enforce(engine, "agent-call-department", (actor.department_id,), settings.rate_agent_department_per_minute,
            60, "Too many agent requests for this department")


async def _invoke(request, dispatcher, tool, grant, request_id, params, modern, audit):
    await run_in_threadpool(_limits, request.app, grant.actor)
    if tool.spec.scope not in grant.scopes:
        problem = Problem(403, "INSUFFICIENT_SCOPE", "The grant does not include this tool's scope")
        return _bearer_problem(request.app.state.settings.public_origin, problem, scope=tool.spec.scope), problem.code
    try:
        arguments = tool.input.model_validate_json(json.dumps(params.get("arguments", {}), allow_nan=False), strict=True)
        path, query = tool.location(arguments, grant.actor.person_id)
    except (ValidationError, ValueError, OverflowError, RecursionError):
        return _error(request_id, -32602, "Arguments do not match the tool schema"), "INVALID_PARAMS"
    code, body = await _dispatch(request, dispatcher, tool, grant, path, query, audit)
    failed = audit.downstream_status != 200
    if failed:
        payload = body["error"]
        code = code if code in AGENT_CALL_ERROR_CODES else "DOWNSTREAM_ERROR"
    else:
        payload = {"items": body} if tool.wraps_list else body
        code = None
    return _reply(request_id, _tool_result(payload, failed=failed), modern=modern), code


async def _call(request, dispatcher, tools, backend, grant, request_id, params, modern):
    name = params.get("name")
    tool = tools.get(name) if isinstance(name, str) else None
    if tool is None:
        return _error(request_id, -32602, "Unknown tool")
    started = monotonic_ns()
    # guard generates this request ID. Neither the JSON-RPC id nor inbound trace headers are trusted.
    reference = request.state.correlation_id
    if not isinstance(reference, str) or not re.fullmatch("[0-9a-f]{24}", reference):
        reference = ""
    audit = CallAudit(tool.spec.name, reference)
    try:
        try:
            response, code = await _invoke(request, dispatcher, tool, grant, request_id, params, modern, audit)
        except Problem as problem:
            response = _reply(request_id, _tool_result(problem_payload(problem), failed=True), modern=modern)
            code = problem.code if problem.code in AGENT_CALL_ERROR_CODES else "TOOL_ERROR"
        audit.transport_status = response.status_code
        audit.error_code = code
        return response
    finally:
        # An exception handled outside the transport has no observed transport response here.
        audit.elapsed_ms = (monotonic_ns() - started) // 1_000_000
        await run_in_threadpool(backend.audit_call, grant, audit)


def register(app):
    # FastAPI requires a separate dependency exit stack for each dispatched request.
    dispatcher = ExceptionMiddleware(AsyncExitStackMiddleware(app.router), handlers=app.exception_handlers)

    def audit_call(grant, audit):
        with transaction(app.state.engine, write=True, serialize=False) as db:
            bind_organisation(db, grant.actor.organisation_id)
            db.add(m.AgentCall(
                organisation_id=grant.actor.organisation_id, grant_id=grant.id, client_id=grant.client_id,
                tool=audit.tool, outcome=audit.outcome, correlation_id=audit.correlation_id,
                transport_status=audit.transport_status, downstream_status=audit.downstream_status,
                elapsed_ms=audit.elapsed_ms, error_code=audit.error_code,
            ))

    app.state.agent_backend = AgentBackend(authenticate_request, audit_call)

    @cache
    def tools():
        return tool_routes(app.routes)

    async def endpoint(request: Request):
        if not app.state.settings.agent_access_enabled:
            return Response(status_code=404)
        backend = app.state.agent_backend
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        try:
            grant = await run_in_threadpool(backend.authenticate, request)
            require(bool(grant.actor.person_id), "INVALID_TOKEN", "The grant holder is no longer linked to a person", 401)
        except Problem as problem:
            return _bearer_problem(app.state.settings.public_origin, problem)
        request.state.identity_id = grant.actor.identity_id
        request.state.department_id = grant.actor.department_id
        if not ACCEPTED <= set(_media_types(",".join(request.headers.getlist("accept")))):
            return Response(status_code=406)
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return Response(status_code=415)
        try:
            value = json.loads((await request.body()).decode("utf-8"), parse_constant=_reject_json_constant)
        except (ValueError, UnicodeError, RecursionError):
            return _error(None, -32700, "Invalid JSON", status=400)
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0" or not isinstance(value.get("method"), str):
            return _error(None, -32600, "Expected one JSON-RPC request", status=400)
        method, request_id, params = value["method"], value.get("id"), value.get("params", {})
        if "id" in value and type(request_id) not in (str, int):
            return _error(None, -32600, "Invalid request ID", status=400)
        if not isinstance(params, dict):
            # A modern request always carries named parameters with its _meta, so their absence is malformed.
            modern_header = request.headers.get("mcp-protocol-version") == PROTOCOL_VERSION
            return _error(request_id, -32602, "Expected named parameters", status=400 if modern_header else 200)
        modern, error = _transport_error(request, request_id, method, params)
        if error is not None:
            return error
        name = params.get("name")
        if method != "tools/call" or "id" not in value or not (isinstance(name, str) and name in tools()):
            # Each request locks and updates its grant, so discovery, listing, ping, every notification and unknown
            # tools share the tool budget. Known tool call requests count once in _call, where the refusal is audited.
            try:
                await run_in_threadpool(_limits, request.app, grant.actor)
            except Problem as problem:
                return _bearer_problem(app.state.settings.public_origin, problem)
        if "id" not in value:
            return Response(status_code=202)
        if modern and method == "server/discover":
            result = {"supportedVersions": PROTOCOL_VERSIONS, "capabilities": {"tools": {}},
                      "_meta": {META + "serverInfo": SERVER_INFO}, "instructions": INSTRUCTIONS}
        elif not modern and method == "initialize":
            result = {"protocolVersion": LEGACY_PROTOCOL_VERSION, "capabilities": {"tools": {}},
                      "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [tool.declaration() for tool in tools().values() if tool.spec.scope in grant.scopes]}
        elif method == "tools/call":
            return await _call(request, dispatcher, tools(), backend, grant, request_id, params, modern)
        else:
            return _error(request_id, -32601, "Method not found", status=404 if modern else 200)
        if modern and method in {"server/discover", "tools/list"}:
            result.update(cacheScope="private", ttlMs=0)
        return _reply(request_id, result, modern=modern)

    app.add_api_route(AGENT_PATH, endpoint, methods=["POST", "GET", "DELETE"], include_in_schema=False)

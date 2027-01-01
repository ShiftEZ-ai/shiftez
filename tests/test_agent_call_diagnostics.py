"""In-memory tool execution with controlled time and no database or network."""
import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI, Request
from pydantic import ValidationError
import pytest
from starlette.responses import JSONResponse

from apps.api import agent_transport as transport
from apps.api.agent_tools import compile_tool
from apps.api.errors import Problem
from packages.contracts.agent_tools import TOOLS
from packages.contracts.schemas import AgentCallRow


@pytest.fixture
def invoke(monkeypatch):
    spec = next(item for item in TOOLS if item.name == "find_colleague")
    app = FastAPI()
    app.state.settings = SimpleNamespace(public_origin="https://example.test")
    app.add_api_route(spec.path, lambda: {}, methods=["GET"], response_model=dict)
    tool = compile_tool(spec, app.routes[-1])
    records = []
    backend = transport.AgentBackend(transport.authenticate_request, lambda grant, audit: records.append(audit))

    def call(*, status=200, handler_code=None, body=None, reference="a" * 24, scopes=(spec.scope,),
             arguments=None, refusal=None, crash=False):
        ticks = iter((3_000_000, 15_999_999))
        monkeypatch.setattr(transport, "monotonic_ns", lambda: next(ticks))

        def limits(app, actor):
            if refusal:
                raise refusal

        monkeypatch.setattr(transport, "_limits", limits)
        request = Request({"type": "http", "app": app, "state": {"correlation_id": reference, "database": None}})
        grant = SimpleNamespace(actor=SimpleNamespace(person_id="synthetic"), scopes=scopes)
        params = {"name": spec.name, "arguments": arguments or {}}

        async def dispatch(scope, receive, send):
            if crash:
                raise RuntimeError("synthetic private failure")
            if handler_code:
                scope["state"]["error_code"] = handler_code
            await JSONResponse(body or {"people": []}, status_code=status)(scope, receive, send)

        response = asyncio.run(transport._call(
            request, dispatch, {spec.name: tool}, backend, grant, "untrusted-rpc-id", params, True,
        ))
        return response, records[-1]

    return call, records


@pytest.mark.parametrize(("options", "http", "downstream", "code"), [
    ({}, 200, 200, None),
    ({"scopes": ()}, 403, None, "INSUFFICIENT_SCOPE"),
    ({"arguments": {"secret": "private argument"}}, 200, None, "INVALID_PARAMS"),
    ({"refusal": Problem(429, "RATE_LIMITED", "private message")}, 200, None, "RATE_LIMITED"),
    ({"refusal": Problem(503, "PRIVATE_CODE", "private message")}, 200, None, "TOOL_ERROR"),
    ({"status": 503, "handler_code": "DATABASE_READ_TIMEOUT", "body": {"error": {"code": "PRIVATE_CODE"}}},
     200, 503, "DATABASE_READ_TIMEOUT"),
])
def test_call_diagnostics(invoke, options, http, downstream, code):
    call, records = invoke
    response, audit = call(**options)
    assert len(records) == 1
    assert response.status_code == http
    assert audit == transport.CallAudit("find_colleague", "a" * 24, http, downstream, 12, code)
    assert audit.outcome == (code or "OK")


@pytest.mark.parametrize("handler_code", [None, "PRIVATE_CODE", "A" * 1024, "OK"])
def test_response_cannot_supply_a_code_or_correlation(invoke, handler_code):
    call, _ = invoke
    # Even a known code in a response is not proof that the handler classified this error.
    body = {"error": {"code": "FORBIDDEN", "message": "private@example.test", "details": ["private contact"]}}
    response, audit = call(status=403, handler_code=handler_code, body=body, reference="private@example.test")
    assert json.loads(json.loads(response.body)["result"]["content"][0]["text"]) == body["error"]
    assert audit == transport.CallAudit("find_colleague", "", 200, 403, 12, "DOWNSTREAM_ERROR")


def test_exception_preserves_only_observed_statuses(invoke):
    call, records = invoke
    with pytest.raises(RuntimeError, match="synthetic private failure"):
        call(crash=True)
    with pytest.raises(KeyError, match="error"):
        call(status=502, body={"unexpected": "private response"})
    assert records == [
        transport.CallAudit("find_colleague", "a" * 24, None, None, 12, "INTERNAL_ERROR"),
        transport.CallAudit("find_colleague", "a" * 24, None, 502, 12, "INTERNAL_ERROR"),
    ]


def test_contract_accepts_legacy_rows_and_rejects_invalid_diagnostics():
    legacy = dict(id="00000000-0000-0000-0000-000000000001", grant_id="00000000-0000-0000-0000-000000000002",
                  created_at="2026-10-01T00:00:00Z", client_id="synthetic", client_name="Synthetic",
                  client_host=None, identity_display_name=None, tool="my_schedule", outcome="OK", correlation_id="a" * 24)
    row = AgentCallRow.model_validate(legacy)
    assert (row.transport_status, row.downstream_status, row.elapsed_ms, row.error_code) == (None, None, None, None)
    for field, bad in (("transport_status", 99), ("downstream_status", 600), ("elapsed_ms", -1),
                       ("error_code", "PRIVATE_CODE")):
        with pytest.raises(ValidationError) as exc:
            AgentCallRow.model_validate({**legacy, field: bad})
        assert exc.value.errors()[0]["loc"] == (field,)

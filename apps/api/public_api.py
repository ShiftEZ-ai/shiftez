"""The deliberately small, versioned public HTTP contract.

The application has a much larger browser API.  This module is the allowlist for
clients that are deployed independently.  Adding a route to the browser API
does not make it public.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from pydantic import TypeAdapter

from packages.contracts import schemas as s

from .auth import authenticate
from .commands import execute
from .db import transaction
from .errors import Problem, require
from .rate_limit import enforce_with_metadata
from .settings import Settings
from .version import __version__

PREFIX = "/api/v1"
_HEALTH = f"{PREFIX}/health"
_BRANDING = f"{PREFIX}/branding"
_IMAGE = _BRANDING + "/images/{image_id}"
_OPENAPI = f"{PREFIX}/openapi.json"
_SCHEMAS = f"{PREFIX}/schemas.json"
_COMMANDS = f"{PREFIX}/commands"
_KEY_MIN, _KEY_MAX = 16, 128
PUBLIC_COMMAND_KINDS = frozenset({
    "request.create", "request.edit", "request.undo_edit",
    "swap.offer", "swap.accept", "swap.counteroffer", "swap.confirm", "swap.withdraw", "swap.undo",
    "notification.ack", "notification.ack_all", "notification.unack", "notification.acknowledge",
})


@dataclass(frozen=True)
class Quota:
    limit: int
    remaining: int
    reset: int
    scope: str


def _application_name(request: Request) -> str:
    # Caller-controlled X-Application must never select a deployment tier.
    value = getattr(request.state, "public_application", "default")
    return value if 1 <= len(value) <= 64 and value.isascii() else "default"


def _application_subject(actor=None) -> str:
    # Caller-controlled X-API-Key is ignored.  Authentication attaches the
    # verified identity or application grant to the request state instead.
    return "application:" + (actor.agent_grant_id or actor.identity_id) if actor else "deployment"


def _tiers(settings) -> dict[str, int]:
    """Parse the deployment-owned application tier map on every app construction.

    Keeping this as validated configuration avoids allowing a caller to select a
    quota by sending an arbitrary tier name.  The application name is only a key
    into this deployment map.
    """
    raw = getattr(settings, "public_api_application_tiers", '{"default": 120}')
    try:
        values = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("ROTA_PUBLIC_API_APPLICATION_TIERS must be a JSON object") from exc
    if not isinstance(values, dict) or not values:
        raise ValueError("ROTA_PUBLIC_API_APPLICATION_TIERS must be a non-empty JSON object")
    parsed = {}
    for name, limit in values.items():
        if not isinstance(name, str) or not name or len(name) > 64 or not name.isascii():
            raise ValueError("Public API application names must be short ASCII strings")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000_000:
            raise ValueError("Public API quota limits must be integers between 1 and 1000000")
        parsed[name] = limit
    if "default" not in parsed:
        raise ValueError("ROTA_PUBLIC_API_APPLICATION_TIERS must define default")
    return parsed


def _header_values(request: Request) -> list[Quota]:
    return list(getattr(request.state, "public_quotas", ()))


def quota_headers(request: Request) -> dict[str, str]:
    quotas = _header_values(request)
    if not quotas:
        return {}
    # Report the lowest remaining quota so clients never overestimate what they can send.
    return {
        "RateLimit-Limit": ", ".join(str(q.limit) for q in quotas),
        "RateLimit-Remaining": str(min(q.remaining for q in quotas)),
        "RateLimit-Reset": str(max(q.reset for q in quotas)),
        "RateLimit-Policy": ", ".join(f"{q.limit};w=60;scope={q.scope}" for q in quotas),
        "X-API-Version": "v1",
        "Link": f"<{_OPENAPI}>; rel=\"service-desc\"",
    }


def admit(request: Request, *, organisation_id: str | None = None, actor=None) -> None:
    """Count a public request by application and, when authenticated, tenant."""
    settings = request.app.state.settings
    tiers = _tiers(settings)
    application = _application_name(request)
    limit = tiers.get(application, tiers["default"])
    subjects = [("application", _application_subject(actor))]
    if organisation_id:
        subjects.append(("tenant", organisation_id))
    quotas = []
    for scope, subject in subjects:
        try:
            quota = enforce_with_metadata(request.app.state.engine, "public-api:" + scope, [subject], limit, 60,
                                          "Too many public API requests; try again shortly")
        except Problem as error:
            details = error.details if isinstance(error.details, dict) else {}
            request.state.public_quotas = tuple(quotas) + (Quota(limit, 0, int(details.get("retry_after", 1)), scope),)
            raise
        quotas.append(Quota(limit, quota["remaining"], quota["reset"], scope))
    request.state.public_quotas = tuple(quotas)


def bind_idempotency_key(request: Request, value: str | None) -> str | None:
    """Bind a caller key to the public method and route before the command bus sees it."""
    if value is None:
        return None
    material = f"{request.method}\n{request.scope.get('route').path if request.scope.get('route') else request.url.path}\n{value}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _public_schemas() -> dict[str, Any]:
    # Narrow the discovery copy only. The endpoint still rejects non-public kinds with a 404.
    command = s.Command.model_json_schema()
    command["properties"]["kind"]["enum"] = sorted(PUBLIC_COMMAND_KINDS)
    error = {
        "type": "object",
        "required": ["error", "correlation_id"],
        "properties": {
            "correlation_id": {"type": "string"},
            "error": {
                "type": "object",
                "required": ["code", "message"],
                "properties": {
                    "code": {"type": "string"},
                    "message": {"type": "string"},
                    "details": {"type": ["object", "array", "null"]},
                },
            },
        },
    }
    return {"Command": command, "Error": error}


def _responses(success: str, *errors: int) -> dict[str, Any]:
    responses = {"200": {"description": success}}
    for status in (*errors, 429):
        responses[str(status)] = {
            "description": HTTPStatus(status).phrase,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
        }
    return responses


def _paths() -> dict[str, Any]:
    image = _responses("Published branding image", 404, 422)
    image["200"]["content"] = {"image/png": {}}
    return {
        PREFIX: {"get": {"operationId": "publicApiInfo", "responses": _responses("API metadata")}},
        _HEALTH: {"get": {"operationId": "publicApiHealth", "responses": _responses("Service health")}},
        _BRANDING: {"get": {"operationId": "publicBranding", "responses": _responses("Public branding")}},
        _IMAGE: {"get": {
            "operationId": "publicBrandingImage",
            "parameters": [{"in": "path", "name": "image_id", "required": True, "schema": TypeAdapter(s.ID).json_schema()}],
            "responses": image,
        }},
        _COMMANDS: {"post": {
            "operationId": "publicCommand",
            "security": [{"session": []}],
            "parameters": [
                {"in": "header", "name": "Idempotency-Key", "required": True,
                 "schema": {"type": "string", "minLength": _KEY_MIN, "maxLength": _KEY_MAX, "pattern": "^[ -~]+$"}},
                {"in": "header", "name": "X-CSRF-Token", "required": True, "schema": {"type": "string"}},
                {"in": "header", "name": "Origin", "required": True, "schema": {"type": "string"},
                 "description": "Must match the configured public origin."},
            ],
            "requestBody": {"required": True, "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/Command"}},
            }},
            "responses": _responses("Committed or replayed command", 401, 403, 404, 409, 422, 428),
        }},
        _OPENAPI: {"get": {"operationId": "publicOpenApi", "responses": _responses("Public OpenAPI")}},
        _SCHEMAS: {"get": {"operationId": "publicSchemas", "responses": _responses("Public JSON Schema")}},
    }


def _json_schema() -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": _SCHEMAS,
        "title": "ShiftEZ Public API v1",
        "version": "v1",
        "routes": sorted(_paths()),
        "schemas": _public_schemas(),
    }


def _openapi(settings: Settings) -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "ShiftEZ Public API", "version": "v1", "description": "Stable, explicitly allowlisted public routes."},
        "paths": _paths(),
        "components": {"schemas": _public_schemas(), "securitySchemes": {
            "session": {"type": "apiKey", "in": "cookie", "name": settings.session_cookie_name},
        }},
    }


def register(app) -> None:
    """Register only the public allowlist.  All routes are omitted from the internal OpenAPI document."""
    engine, settings = app.state.engine, app.state.settings

    @app.middleware("http")
    async def public_contract_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path == PREFIX or request.url.path.startswith(PREFIX + "/"):
            response.headers.update(quota_headers(request))
        return response

    def info(request: Request):
        admit(request)
        return {"version": "v1", "status": "stable", "openapi": _OPENAPI, "schemas": _SCHEMAS}

    def health(request: Request):
        admit(request)
        return {"status": "ok", "version": __version__}

    def branding(request: Request):
        admit(request)
        from .services import branding as branding_service
        with transaction(engine) as db:
            value = branding_service.public(db)
            return {**value, **{key: url.replace("/api/branding/images/", f"{_BRANDING}/images/")
                                for key, url in value.items() if isinstance(url, str)}}

    def branding_image(image_id: s.ID, request: Request):
        admit(request)
        from .services import branding as branding_service
        with transaction(engine) as db:
            row = branding_service.published_image(db, image_id)
            return Response(row.content, media_type="image/png", headers={
                "ETag": '"' + row.sha256 + '"', "Cache-Control": "public, max-age=31536000, immutable"})

    def openapi(request: Request):
        admit(request)
        return JSONResponse(_openapi(settings))

    def schemas(request: Request):
        admit(request)
        return JSONResponse(_json_schema())

    def command_endpoint(command: s.Command, request: Request):
        request.state.database.write_intent = True
        require(command.kind in PUBLIC_COMMAND_KINDS, "PUBLIC_ROUTE_NOT_AVAILABLE",
                "This command is not part of the public API v1", 404)
        key = request.headers.get("idempotency-key")
        public_key = bind_idempotency_key(request, key)
        token = request.cookies.get(settings.session_cookie_name)
        csrf = request.headers.get("x-csrf-token")
        require(key is not None and _KEY_MIN <= len(key) <= _KEY_MAX and key.isascii() and key.isprintable(),
                "IDEMPOTENCY_KEY_REQUIRED", f"Every public write requires a {_KEY_MIN}–{_KEY_MAX} character Idempotency-Key", 428)
        # Authenticate before quota admission so the tenant counter cannot be
        # selected by a caller-controlled header.
        with transaction(engine) as db:
            actor = authenticate(db, token, csrf, write=True, settings=settings,
                                 expected_session_id=request.headers.get("x-session-id"))
        # Quota counters use a separate short transaction.  In particular, do
        # not hold the authentication read transaction while taking the counter
        # upsert lock on SQLite or PostgreSQL.
        admit(request, organisation_id=actor.organisation_id, actor=actor)
        result = execute(engine, settings, token, csrf, public_key, command, request.state.correlation_id)
        response = JSONResponse(result)
        response.headers["Idempotency-Replayed"] = "true" if request.state.database.idempotency_replayed else "false"
        return response

    route_options = {"include_in_schema": False, "tags": ["public-v1"]}
    app.add_api_route(PREFIX, info, methods=["GET"], **route_options)
    app.add_api_route(_HEALTH, health, methods=["GET"], **route_options)
    app.add_api_route(_BRANDING, branding, methods=["GET"], response_model=s.BrandingPublic, **route_options)
    app.add_api_route(_IMAGE, branding_image, methods=["GET"], **route_options)
    app.add_api_route(_OPENAPI, openapi, methods=["GET"], **route_options)
    app.add_api_route(_SCHEMAS, schemas, methods=["GET"], **route_options)
    app.add_api_route(_COMMANDS, command_endpoint, methods=["POST"], **route_options)

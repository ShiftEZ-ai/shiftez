"""The deliberately small, versioned public HTTP contract.

The application has a much larger browser API.  This module is the allowlist for
clients that are deployed independently.  Adding a route to the browser API
does not make it public.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select

from packages.contracts import schemas as s

from . import models as m
from .auth import authenticate
from .commands import authorize_receipt, execute, idempotency_hash_input, snapshot_hash
from .db import transaction
from .errors import Problem, require
from .rate_limit import enforce_with_metadata
from .version import __version__

PREFIX = "/api/v1"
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


def _application_subject(request: Request, actor=None) -> str:
    # Caller-controlled X-API-Key is ignored.  Authentication attaches the
    # verified identity or application grant to the request state instead.
    actor = actor or getattr(request.state, "public_actor", None)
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
    # RFC 9458 permits comma-separated quota policies.  Remaining is the
    # strictest value so a client never overestimates what it can send.
    return {
        "RateLimit-Limit": ", ".join(str(q.limit) for q in quotas),
        "RateLimit-Remaining": str(min(q.remaining for q in quotas)),
        "RateLimit-Reset": str(max(q.reset for q in quotas)),
        "RateLimit-Policy": ", ".join(f"{q.limit};w=60;scope={q.scope}" for q in quotas),
        "X-API-Version": "v1",
        "Link": f"<{PREFIX}/openapi.json>; rel=\"service-desc\"",
    }


def admit(request: Request, *, organisation_id: str | None = None, actor=None) -> None:
    """Count a public request by application and, when authenticated, tenant."""
    settings = request.app.state.settings
    tiers = _tiers(settings)
    application = _application_name(request)
    limit = tiers.get(application, tiers["default"])
    subjects = [("application", _application_subject(request, actor))]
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


def _cookie_name(settings) -> str:
    return "__Host-rota" if settings.environment == "production" else "rota_session"


def _json_schema() -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "/api/v1/schemas.json",
        "title": "ShiftEZ Public API v1",
        "version": "v1",
        "routes": sorted(_openapi()["paths"]),
        "schemas": {
            "Command": s.Command.model_json_schema(),
            "Error": {"type": "object", "required": ["code", "message"],
                      "properties": {"code": {"type": "string"}, "message": {"type": "string"}}},
        },
    }


def _openapi() -> dict[str, Any]:
    command_schema = s.Command.model_json_schema()
    return {
        "openapi": "3.1.0",
        "info": {"title": "ShiftEZ Public API", "version": "v1", "description": "Stable, explicitly allowlisted public routes."},
        "paths": {
            "/api/v1": {"get": {"operationId": "publicApiInfo", "responses": {"200": {"description": "API metadata"}}}},
            "/api/v1/health": {"get": {"operationId": "publicApiHealth", "responses": {"200": {"description": "Service health"}}}},
            "/api/v1/branding": {"get": {"operationId": "publicBranding", "responses": {"200": {"description": "Public branding"}}}},
            "/api/v1/branding/images/{image_id}": {"get": {"operationId": "publicBrandingImage", "responses": {"200": {"description": "Published branding image"}}}},
            "/api/v1/commands": {"post": {"operationId": "publicCommand", "security": [{"session": []}],
                "parameters": [
                    {"in": "header", "name": "Idempotency-Key", "required": True, "schema": {"type": "string", "minLength": 16, "maxLength": 128}},
                    {"in": "header", "name": "X-CSRF-Token", "required": True, "schema": {"type": "string"}},
                ],
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Command"}}}},
                "responses": {"200": {"description": "Committed or replayed command"}, "409": {"description": "Idempotency conflict"}}}},
            "/api/v1/openapi.json": {"get": {"operationId": "publicOpenApi", "responses": {"200": {"description": "Public OpenAPI"}}}},
            "/api/v1/schemas.json": {"get": {"operationId": "publicSchemas", "responses": {"200": {"description": "Public JSON Schema"}}}},
        },
        "components": {"schemas": {"Command": command_schema}, "securitySchemes": {
            "session": {"type": "apiKey", "in": "cookie", "name": "__Host-rota"},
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
        return {"version": "v1", "status": "stable", "openapi": f"{PREFIX}/openapi.json", "schemas": f"{PREFIX}/schemas.json"}

    def health(request: Request):
        admit(request)
        return {"status": "ok", "version": __version__}

    def branding(request: Request):
        admit(request)
        from .services import branding as branding_service
        with transaction(engine) as db:
            value = branding_service.public(db)
            return {**value, **{key: url.replace("/api/branding/images/", f"{PREFIX}/branding/images/")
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
        return JSONResponse(_openapi())

    def schemas(request: Request):
        admit(request)
        return JSONResponse(_json_schema())

    def command_endpoint(command: s.Command, request: Request):
        request.state.database.write_intent = True
        require(command.kind in PUBLIC_COMMAND_KINDS, "PUBLIC_ROUTE_NOT_AVAILABLE",
                "This command is not part of the public API v1", 404)
        key = request.headers.get("idempotency-key")
        public_key = bind_idempotency_key(request, key)
        token = request.cookies.get(_cookie_name(settings))
        csrf = request.headers.get("x-csrf-token")
        require(key is not None and 16 <= len(key) <= 128 and key.isascii() and key.isprintable(),
                "IDEMPOTENCY_KEY_REQUIRED", "Every public write requires a 16–128 character Idempotency-Key", 428)
        replayed = False
        # Authenticate before quota admission so the tenant counter cannot be
        # selected by a caller-controlled header.
        with transaction(engine) as db:
            actor = authenticate(db, token, csrf, write=True, settings=settings,
                                 expected_session_id=request.headers.get("x-session-id"))
            organisation_id, identity_id, department_id = actor.organisation_id, actor.identity_id, actor.department_id
        request.state.public_actor = actor
        # Quota counters use a separate short transaction.  In particular, do
        # not hold the authentication read transaction while taking the counter
        # upsert lock on SQLite or PostgreSQL.
        admit(request, organisation_id=organisation_id, actor=actor)
        with transaction(engine) as db:
            existing = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.actor_id == identity_id,
                m.CommandReceipt.department_id == department_id, m.CommandReceipt.key == public_key))
            if existing:
                # Re-authenticate in this transaction so the receipt check is
                # made against the current tenant and role binding.
                current_actor = authenticate(db, token, csrf, write=True, settings=settings,
                                             expected_session_id=request.headers.get("x-session-id"))
                require((current_actor.identity_id, current_actor.department_id) == (identity_id, department_id),
                        "AUTH_CONTEXT_CHANGED", "The signed-in context changed; retry the operation", 409)
                require(existing.payload_hash == snapshot_hash(idempotency_hash_input(command)),
                        "IDEMPOTENCY_CONFLICT", "This operation key was already used with different content or scope", 409)
                authorize_receipt(db, current_actor, existing)
                replayed = True
        result = execute(engine, settings, token, csrf, public_key, command, request.state.correlation_id)
        response = JSONResponse(result)
        response.headers["Idempotency-Replayed"] = "true" if replayed else "false"
        return response

    route_options = {"include_in_schema": False, "tags": ["public-v1"]}
    app.add_api_route(PREFIX, info, methods=["GET"], **route_options)
    app.add_api_route(PREFIX + "/health", health, methods=["GET"], **route_options)
    app.add_api_route(PREFIX + "/branding", branding, methods=["GET"], response_model=s.BrandingPublic, **route_options)
    app.add_api_route(PREFIX + "/branding/images/{image_id}", branding_image, methods=["GET"], **route_options)
    app.add_api_route(PREFIX + "/openapi.json", openapi, methods=["GET"], **route_options)
    app.add_api_route(PREFIX + "/schemas.json", schemas, methods=["GET"], **route_options)
    app.add_api_route(PREFIX + "/commands", command_endpoint, methods=["POST"], **route_options)

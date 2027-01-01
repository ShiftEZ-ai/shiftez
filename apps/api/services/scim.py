"""Organisation SCIM 2.0 directory. A credential only permits managed-account reads."""
import json
import math
import re
import secrets
from uuid import UUID

from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select, true

from apps.api import models as m
from apps.api.auth import digest
from apps.api.db import bind_organisation, transaction
from apps.api.errors import require
from apps.api.rate_limit import hit
from packages.contracts import schemas as s
from .audit_log import record_event
from .organisation_settings import member_identities, require_editor


USERS = "/scim/v2/Users"
MAX_PAGE = 100
_ID = TypeAdapter(s.ID)
_BEARER = re.compile(r"(?i:Bearer) +(scim_([a-f0-9]{32})\.[A-Za-z0-9_-]{43})")
_EQUAL = re.compile(r'(userName|id) +eq +("(?:[^"\\]|\\.)*")', re.I | re.ASCII)


class ScimResponse(JSONResponse):
    media_type = "application/scim+json"


def _error(status, detail, kind=None):
    body = {"schemas": [s.SCIM_MESSAGE + "Error"], "status": str(status), "detail": detail}
    if kind:
        body["scimType"] = kind
    return ScimResponse(body, status_code=status, headers={"WWW-Authenticate": "Bearer"} if status == 401 else None)


def _unauthorized():
    return _error(401, "A valid SCIM credential is required.")


def _active(organisation_id):
    return select(m.ScimCredential).where(m.ScimCredential.organisation_id == organisation_id,
                                          m.ScimCredential.token_hash.is_not(None))


def status(db, actor):
    require_editor(db, actor)
    return {"credential_id": db.scalar(_active(actor.organisation_id).with_only_columns(m.ScimCredential.id))}


def change(db, actor, value, correlation_id):
    require_editor(db, actor)
    org = actor.organisation_id
    # Serialize first issues without blocking the FK key-share lock needed by concurrent read evidence.
    db.execute(select(m.Organisation.id).where(m.Organisation.id == org).with_for_update(key_share=True)).one()
    current = db.scalar(_active(org).with_for_update())
    require((current.id if current else None) == value.credential_id, "STALE_CREDENTIAL",
            "The SCIM credential changed. Reload its status before continuing.", 409)
    if current:
        current.token_hash = None
        db.flush()
    token, replacement = None, None
    if value.action != "revoke":
        token = f"scim_{UUID(org).hex}.{secrets.token_urlsafe(32)}"
        replacement = m.ScimCredential(organisation_id=org, token_hash=digest(token))
        db.add(replacement)
        db.flush()
    action = "create" if value.action == "issue" else value.action
    record_event(db, actor, f"scim_credential.{action}", target_id=(replacement or current).id,
                 reason="Manage read-only SCIM access", correlation_id=correlation_id,
                 detail={"previous_id": current.id} if action == "rotate" else None)
    return {"credential_id": replacement.id if replacement else None, "token": token}


def _bearer(headers):
    values = headers.getlist("authorization")
    match = _BEARER.fullmatch(values[0]) if len(values) == 1 else None
    if match:
        # The prefix routes to one RLS context. Only the digest of the entire token authorizes it.
        return str(UUID(hex=match[2])), digest(match[1])
    return None


def _users(credential):
    # The member predicate also excludes sign-ins linked to another organisation.
    # Federated subjects and email addresses are never used as usernames.
    return select(m.Account.id, m.Account.username, m.Identity.display_name,
                  (m.Identity.disabled.is_(False) & m.Account.accepted_at.is_not(None)).label("active")
                  ).join(m.Identity, m.Identity.id == m.Account.identity_id).where(member_identities(credential))


def _resource(row, origin):
    return s.ScimUser(schemas=[s.SCIM_USER_SCHEMA], id=row.id, userName=row.username,
                      displayName=row.display_name, active=row.active,
                      meta=s.ScimUserMeta(resourceType="User", location=f"{origin}{USERS}/{row.id}"))


def _page(params):
    if len(params) != len(params.multi_items()) or params.keys() - {"startIndex", "count", "filter"}:
        raise ValueError
    start, count = params.get("startIndex", "1"), params.get("count", str(MAX_PAGE))
    if not all(re.fullmatch(r"-?[0-9]{1,10}", number) for number in (start, count)):
        raise ValueError
    if int(start) > 2**31 - 1:
        raise ValueError
    return max(1, int(start)), max(0, min(int(count), MAX_PAGE))


def _filter(expression):
    match = _EQUAL.fullmatch(expression.strip()) if len(expression) <= 512 else None
    if not match:
        raise ValueError
    value = json.loads(match[2])
    if not value.isprintable():
        raise ValueError
    if match[1].lower() == "username":
        return m.Account.username_normalized == value.casefold()
    return m.Account.id == value


def _list(db, query, params, origin):
    try:
        start, count = _page(params)
    except ValueError:
        return _error(400, "Use startIndex, count and filter once each.", "invalidValue"), None
    if "filter" in params:
        try:
            query = query.where(_filter(params["filter"]))
        except ValueError:
            return _error(400, "Use userName or id with eq and a quoted string.", "invalidFilter"), None

    # A single snapshot for the count and the page, even when the page is empty.
    users = query.cte()
    total = select(func.count().label("total")).select_from(users).subquery()
    page = select(users).order_by(users.c.id).offset(start - 1).limit(count).subquery()
    rows = db.execute(select(total, page).outerjoin_from(total, page, true()).order_by(page.c.id)).all()
    resources = [_resource(row, origin) for row in rows if row.id is not None]
    return s.ScimUserList(schemas=[s.SCIM_LIST_SCHEMA], totalResults=rows[0].total,
                          startIndex=start, itemsPerPage=len(resources), Resources=resources), len(resources)


def _get(db, query, params, origin, object_id):
    if params:
        return _error(400, "The User resource accepts no query parameters.", "invalidValue"), None
    try:
        _ID.validate_python(object_id)
    except ValidationError:
        row = None
    else:
        row = db.execute(query.where(m.Account.id == object_id)).one_or_none()
    if row is None:
        return _error(404, "User not found."), 0
    return _resource(row, origin), 1


def read(engine, request, origin, object_id=None):
    credentials = _bearer(request.headers)
    if credentials is None:
        return _unauthorized()
    org, token_hash = credentials
    with transaction(engine, write=True, serialize=False) as db:
        bind_organisation(db, org)
        # Hold a shared lock until the access evidence commits. Rotation and revocation take an exclusive lock.
        credential = db.scalar(_active(org).join(m.Organisation).where(
            m.ScimCredential.token_hash == token_hash, m.Organisation.paused_at.is_(None)
        ).with_for_update(read=True, of=m.ScimCredential))
        if credential is None:
            return _unauthorized()
        limit = request.app.state.settings.rate_exports_per_minute
        if limit > 0:
            now = m.now()
            hits, end = hit(db.connection(), "scim-users", credential.id, 60, now)
            if hits > limit:
                response = _error(429, "Too many directory reads. Retry after the current minute.")
                response.headers["Retry-After"] = str(max(1, math.ceil((end - now).total_seconds())))
                return response
        args = db, _users(credential), request.query_params, origin
        response, count = _get(*args, object_id) if object_id else _list(*args)
        db.add(m.ScimEvent(organisation_id=org, credential_id=credential.id,
                           action="get" if object_id else "list", target_id=object_id if count else None,
                           result_count=count, correlation_id=request.state.correlation_id))
        return response

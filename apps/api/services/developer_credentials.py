"""Self-service, tenant-scoped developer applications and one-way credentials."""
import secrets
from datetime import timedelta

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import digest, require_role
from apps.api.errors import require

from .audit_log import record_event

SCOPES = ("schedule.read", "people.read", "requests.read", "schedule.write")
KINDS = ("api_key", "service_token", "oauth_client")
MAX_GRACE = timedelta(hours=24)


def _scopes(scopes):
    require(isinstance(scopes, list) and scopes and len(scopes) <= 20 and all(isinstance(v, str) for v in scopes),
            "INVALID_SCOPES", "Scopes must be a non-empty list", 422)
    values = tuple(dict.fromkeys(scopes))
    require(set(values) <= set(SCOPES), "INVALID_SCOPES", "One or more scopes are not supported", 422)
    return list(values)


def _application(db, actor, application_id, *, lock=False):
    query = select(m.DeveloperApplication).where(
        m.DeveloperApplication.id == application_id,
        m.DeveloperApplication.organisation_id == actor.organisation_id,
        m.DeveloperApplication.department_id == actor.department_id,
    )
    if lock:
        query = query.with_for_update()
    row = db.scalar(query)
    require(row is not None, "NOT_FOUND", "Developer application not found", 404)
    return row


def _public(row):
    return {"id": row.id, "name": row.name, "kind": row.kind, "scopes": row.scopes,
            "redirect_uris": row.redirect_uris, "client_id": row.client_id,
            "revoked_at": row.revoked_at, "created_at": row.created_at, "revision": row.revision}


def list_applications(db, actor):
    require_role(actor, "admin")
    rows = db.scalars(select(m.DeveloperApplication).where(
        m.DeveloperApplication.organisation_id == actor.organisation_id,
        m.DeveloperApplication.department_id == actor.department_id).order_by(m.DeveloperApplication.created_at.desc())).all()
    return {"applications": [_public(row) for row in rows]}


def create_application(db, actor, payload):
    require_role(actor, "admin")
    kind = payload.get("kind")
    require(kind in KINDS, "INVALID_KIND", "Unsupported developer application kind", 422)
    name = payload.get("name")
    require(isinstance(name, str) and 1 <= len(name.strip()) <= 160, "INVALID_NAME", "Choose an application name", 422)
    scopes = _scopes(payload.get("scopes"))
    redirects = payload.get("redirect_uris", [])
    require(kind != "oauth_client" or isinstance(redirects, list) and redirects and all(isinstance(v, str) and 1 <= len(v) <= 2048 for v in redirects),
            "INVALID_REDIRECT_URIS", "OAuth clients require redirect URIs", 422)
    row = m.DeveloperApplication(organisation_id=actor.organisation_id, department_id=actor.department_id,
        name=name.strip(), kind=kind, scopes=scopes, redirect_uris=redirects,
        client_id=("dev_" + secrets.token_urlsafe(24)) if kind == "oauth_client" else None)
    db.add(row)
    db.flush()
    record_event(db, actor, "developer.application.create", reason="Developer application created", target_id=row.id,
                 target_label=row.name, detail={"kind": kind, "scopes": scopes})
    return _public(row)


def issue(db, actor, application_id, *, expires_at=None, grace_hours=0):
    require_role(actor, "admin")
    require(expires_at is None or expires_at > m.now(), "INVALID_EXPIRY",
            "Credential expiry must be in the future", 422)
    app = _application(db, actor, application_id, lock=True)
    require(app.kind in {"api_key", "service_token"}, "INVALID_KIND", "Only API keys and service tokens have secrets", 422)
    require(app.revoked_at is None, "APPLICATION_REVOKED", "Developer application is revoked", 409)
    previous = db.scalars(select(m.DeveloperCredentialVersion).where(
        m.DeveloperCredentialVersion.organisation_id == actor.organisation_id,
        m.DeveloperCredentialVersion.application_id == app.id,
        m.DeveloperCredentialVersion.revoked_at.is_(None))).all()
    now = m.now()
    if grace_hours:
        bounded = min(max(int(grace_hours), 0), int(MAX_GRACE.total_seconds() // 3600))
        for row in previous:
            # A later rotation never extends an older version beyond its first bounded grace window.
            if row.grace_until is None:
                row.grace_until = now + timedelta(hours=bounded)
    # The tenant id is an opaque routing hint, allowing PostgreSQL RLS to bind
    # the request before the one-way secret hash is looked up. It is not an
    # authority claim and is checked against the application row below.
    random_part = secrets.token_urlsafe(32)
    raw = f"dev1.{actor.organisation_id}.{random_part}"
    row = m.DeveloperCredentialVersion(organisation_id=actor.organisation_id, application_id=app.id,
        secret_hash=digest(raw), secret_prefix=random_part[:10], expires_at=expires_at, issued_by=actor.identity_id)
    db.add(row)
    db.flush()
    record_event(db, actor, "developer.credential.issue", reason="Developer credential issued", target_id=app.id,
                 target_label=app.name, detail={"prefix": row.secret_prefix, "expires_at": expires_at.isoformat() if expires_at else None,
                                                "rotated": bool(previous)})
    return {"application": _public(app), "credential_id": row.id, "secret": raw, "prefix": row.secret_prefix,
            "expires_at": row.expires_at, "revealed_once": True}


def revoke(db, actor, application_id):
    require_role(actor, "admin")
    app = _application(db, actor, application_id, lock=True)
    require(app.revoked_at is None, "ALREADY_REVOKED", "Developer application is already revoked", 409)
    app.revoked_at = m.now()
    record_event(db, actor, "developer.application.revoke", reason="Developer application revoked", target_id=app.id,
                 target_label=app.name)
    return _public(app)


def authenticate(db, raw, *, organisation_id=None):
    """Resolve a service token without ever returning its plaintext or crossing tenants."""
    if not isinstance(raw, str) or len(raw) < 20:
        return None
    now = m.now()
    row = db.execute(select(m.DeveloperCredentialVersion, m.DeveloperApplication).join(
        m.DeveloperApplication, (m.DeveloperApplication.id == m.DeveloperCredentialVersion.application_id) &
        (m.DeveloperApplication.organisation_id == m.DeveloperCredentialVersion.organisation_id)).where(
            m.DeveloperCredentialVersion.secret_hash == digest(raw),
            m.DeveloperApplication.kind.in_(("api_key", "service_token")),
            *( [m.DeveloperCredentialVersion.organisation_id == organisation_id]
               if organisation_id is not None else []),
            m.DeveloperCredentialVersion.revoked_at.is_(None), m.DeveloperApplication.revoked_at.is_(None),
            (m.DeveloperCredentialVersion.expires_at.is_(None) | (m.DeveloperCredentialVersion.expires_at > now)),
            (m.DeveloperCredentialVersion.grace_until.is_(None) | (m.DeveloperCredentialVersion.grace_until > now)))).first()
    if row is None:
        return None
    credential, app = row
    credential.last_used_at = now
    return app, credential


def list_credentials(db, actor, application_id):
    require_role(actor, "admin")
    app = _application(db, actor, application_id)
    rows = db.scalars(select(m.DeveloperCredentialVersion).where(
        m.DeveloperCredentialVersion.organisation_id == actor.organisation_id,
        m.DeveloperCredentialVersion.application_id == app.id).order_by(m.DeveloperCredentialVersion.created_at.desc())).all()
    return {"credentials": [{"id": row.id, "prefix": row.secret_prefix, "expires_at": row.expires_at,
                              "grace_until": row.grace_until, "revoked_at": row.revoked_at,
                              "last_used_at": row.last_used_at, "created_at": row.created_at,
                              "revision": row.revision} for row in rows]}


def revoke_credential(db, actor, application_id, credential_id):
    require_role(actor, "admin")
    _application(db, actor, application_id, lock=True)
    row = db.scalar(select(m.DeveloperCredentialVersion).where(
        m.DeveloperCredentialVersion.id == credential_id,
        m.DeveloperCredentialVersion.organisation_id == actor.organisation_id,
        m.DeveloperCredentialVersion.application_id == application_id).with_for_update())
    require(row is not None, "NOT_FOUND", "Credential version not found", 404)
    require(row.revoked_at is None, "ALREADY_REVOKED", "Credential version is already revoked", 409)
    row.revoked_at = m.now()
    record_event(db, actor, "developer.credential.revoke", reason="Developer credential revoked", target_id=application_id,
                 detail={"prefix": row.secret_prefix})
    return {"id": row.id, "revoked": True}

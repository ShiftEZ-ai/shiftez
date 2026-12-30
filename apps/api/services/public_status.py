"""Public service status, platform-owned notices, and privacy-preserving intake."""
import re
from datetime import UTC

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.domain.time import aware

from .audit_log import record_event
from .common import expected

_STATUS_RANK = {"operational": 0, "unknown": 1, "degraded": 2, "outage": 3}
_EMAIL = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_SECRET = re.compile(r"\b(?:bearer|token|secret|password|api[-_ ]?key)\s*[:=]\s*[^\s,;]+", re.IGNORECASE)


def _redact_message(value: str) -> str:
    """Keep a useful short report while removing common direct identifiers and credentials."""
    value = _SECRET.sub("[redacted]", value)
    value = _EMAIL.sub("[redacted]", value)
    value = _IPV4.sub("[redacted]", value)
    value = _UUID.sub("[redacted]", value)
    return " ".join(value.split())


def _operator(actor):
    require_role(actor, "operator")
    require(actor.agent_grant_id is None, "FORBIDDEN", "This action requires a signed-in operator", 403)


def _notice(row, *, entry=False):
    result = {
        "id": row.id,
        "kind": row.kind,
        "title": row.title if entry else _redact_message(row.title),
        "summary": row.summary if entry else _redact_message(row.summary),
        "state": row.state,
        "starts_at": json_value(row.starts_at),
        "ends_at": json_value(row.ends_at) if row.ends_at else None,
        "updated_at": json_value(row.updated_at),
    }
    if entry:
        result.update(revision=row.revision, created_at=json_value(row.created_at))
    return result


def _component_state(db, settings):
    components = [{"name": "api", "status": "operational"},
                  {"name": "database", "status": "operational" if db is not None else "unknown"}]
    heartbeat = db.scalar(select(func.max(m.WorkerHeartbeat.last_seen_at))) if db is not None else None
    if heartbeat is None:
        worker = "unknown"
    else:
        last_seen = aware(heartbeat).astimezone(UTC)
        age = (m.now() - last_seen).total_seconds()
        worker = "operational" if age <= settings.worker_heartbeat_max_age_seconds else "outage"
    components.append({"name": "worker", "status": worker})
    return components


def public_projection(db, settings, *, observed_at=None):
    observed_at = observed_at or m.now()
    components = _component_state(db, settings)
    status = max((item["status"] for item in components), key=_STATUS_RANK.get)
    notices = []
    if db is not None:
        rows = db.scalars(select(m.StatusNotice).where(
            (m.StatusNotice.ends_at.is_(None)) | (m.StatusNotice.ends_at > observed_at)
        ).order_by(m.StatusNotice.starts_at.desc(), m.StatusNotice.updated_at.desc()).limit(50))
        notices = [_notice(row) for row in rows]
    return {"status": status, "observed_at": json_value(observed_at), "components": components, "notices": notices}


def list_notices(db, actor):
    _operator(actor)
    rows = db.scalars(select(m.StatusNotice).order_by(m.StatusNotice.starts_at.desc(), m.StatusNotice.updated_at.desc()).limit(200))
    return {"notices": [_notice(row, entry=True) for row in rows]}


def create_notice(db, actor, value: s.StatusNoticeCreate, correlation_id):
    _operator(actor)
    row = m.StatusNotice(**value.model_dump(), updated_by=actor.identity_id)
    db.add(row)
    db.flush()
    record_event(db, actor, "status_notice.create", target_id=row.id, target_label=row.title,
                 correlation_id=correlation_id, reason="Public status notice created",
                 changes={"kind": (None, row.kind), "state": (None, row.state)})
    return _notice(row, entry=True)


def update_notice(db, actor, notice_id, value: s.StatusNoticeUpdate, correlation_id):
    _operator(actor)
    row = db.get(m.StatusNotice, notice_id)
    require(row is not None, "NOT_FOUND", "Status notice not found", 404)
    expected(row, value.expected_revision)
    previous = {key: getattr(row, key) for key in ("kind", "title", "summary", "state", "starts_at", "ends_at")}
    for key, item in value.model_dump(exclude={"expected_revision"}).items():
        setattr(row, key, item)
    row.revision += 1
    row.updated_by, row.updated_at = actor.identity_id, m.now()
    db.flush()
    record_event(db, actor, "status_notice.update", target_id=row.id, target_label=row.title,
                 correlation_id=correlation_id, reason="Public status notice updated",
                 changes={"state": (previous["state"], row.state), "kind": (previous["kind"], row.kind)})
    return _notice(row, entry=True)


def create_intake(db, value: s.StatusIntakeCreate):
    row = m.StatusIntake(kind=value.kind, message=_redact_message(value.message))
    db.add(row)
    db.flush()
    return {"id": row.id, "received_at": json_value(row.created_at)}


def list_intakes(db, actor):
    _operator(actor)
    rows = db.scalars(select(m.StatusIntake).order_by(m.StatusIntake.created_at.desc()).limit(200))
    return {"intakes": [{"id": row.id, "kind": row.kind, "message": row.message,
                          "received_at": json_value(row.created_at)} for row in rows]}

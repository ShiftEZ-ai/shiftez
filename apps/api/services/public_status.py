"""Public service health, approved notices and structured, anonymous reports."""
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.errors import require
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.domain.time import aware

from .audit_log import record_event
from .common import expected
from .operations import worker_heartbeat_cutoff
from .platform_organisations import PERMISSION


def _operator(actor):
    require_permission(actor, PERMISSION)
    require(actor.agent_grant_id is None and actor.support_grant_id is None,
            "FORBIDDEN", "This action requires an operator session", 403)


def _notice(row, *, entry=False):
    fields = s.StatusNoticeEntry.model_fields if entry else s.PublicStatusNotice.model_fields
    return {key: json_value(getattr(row, key)) for key in fields}


def public_projection(db):
    now = m.now()
    worker, notices = "unknown", []
    if db is not None:
        heartbeat = db.scalar(select(func.max(m.WorkerHeartbeat.last_seen_at)))
        if heartbeat is not None:
            worker = "operational" if aware(heartbeat) >= worker_heartbeat_cutoff(db, now) else "outage"
        notice = m.StatusNotice
        # A full page of scheduled or closed notices must not hide ongoing work.
        active = notice.state.not_in(("scheduled", "resolved", "completed"))
        rows = db.scalars(select(notice).where(
            notice.approved.is_(True), (notice.ends_at.is_(None) | (notice.ends_at > now)),
            (notice.starts_at <= now) | (notice.state == "scheduled"),
        ).order_by(active.desc(), notice.starts_at.desc(), notice.id.desc()).limit(50))
        notices = [_notice(row) for row in rows]
    return {"status": "outage" if db is None else worker, "observed_at": now, "notices": notices,
            "components": [{"name": "api", "status": "operational"},
                           {"name": "database", "status": "outage" if db is None else "operational"},
                           {"name": "worker", "status": worker}]}


def list_notices(db, actor, limit, offset):
    _operator(actor)
    notice = m.StatusNotice
    rows = db.scalars(select(notice).order_by(notice.starts_at.desc(), notice.id.desc()).limit(limit).offset(offset))
    return {"notices": [_notice(row, entry=True) for row in rows]}


def save_notice(db, actor, value, correlation_id, notice_id=None):
    _operator(actor)
    fields = value.model_dump(exclude={"expected_revision"})
    if notice_id is None:
        action = "status_notice.create"
        row = m.StatusNotice()
        db.add(row)
    else:
        action = "status_notice.update"
        row = db.get(m.StatusNotice, notice_id, with_for_update=True)
        require(row is not None, "NOT_FOUND", "Status notice not found", 404)
        expected(row, value.expected_revision)
        row.revision += 1
    changes = {key: (getattr(row, key), item) for key, item in fields.items()}
    for key, item in fields.items():
        setattr(row, key, item)
    row.updated_by, row.updated_at = actor.identity_id, m.now()
    db.flush()
    record_event(db, actor, action, target_id=row.id, correlation_id=correlation_id,
                 reason="Service status notice", changes=changes)
    return _notice(row, entry=True)


def create_intake(db, value: s.StatusIntakeCreate):
    row = m.StatusIntake(**value.model_dump())
    db.add(row)
    db.flush()
    return {"id": row.id, "received_at": json_value(row.created_at)}


def list_intakes(db, actor, limit, offset):
    _operator(actor)
    intake = m.StatusIntake
    rows = db.scalars(select(intake).order_by(intake.created_at.desc(), intake.id.desc()).limit(limit).offset(offset))
    return {"intakes": [{"id": row.id, "kind": row.kind, "area": row.area, "symptom": row.symptom,
                          "received_at": json_value(row.created_at)} for row in rows]}

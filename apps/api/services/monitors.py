"""Authenticated external monitor evidence and bounded host status observations."""
from collections import deque
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import stat
from types import SimpleNamespace

from sqlalchemy import select
from apps.api import models as m
from apps.api.auth import ORGANISATION_PAUSED, ORGANISATION_PAUSED_MESSAGE, digest, require_permission
from apps.api.errors import Problem, require
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.contracts.audit import MONITOR_INCIDENT_ACTION
from scripts.system_command import maintenance_identity
from .audit_log import record_event


def integration(db, actor):
    require_permission(actor, "integrations.monitor")
    row = db.get(m.MonitorIntegration, actor.department_id)
    return {"configured": bool(row and row.token_hash)}


def change_token(db, actor, data, correlation_id):
    integration(db, actor)
    token = secrets.token_urlsafe(32) if data.rotate else None
    row = db.get(m.MonitorIntegration, actor.department_id)
    if row is None:
        row = m.MonitorIntegration(department_id=actor.department_id)
        db.add(row)
    row.token_hash = digest(token) if token else None
    record_event(db, actor, "monitor.token_changed", target_type="monitor_integration",
                 target_id=actor.department_id, correlation_id=correlation_id,
                 reason="Monitor token rotated" if token else "Monitor token disabled",
                 detail={"configured": bool(token)})
    return {"configured": bool(token), "token": token}


def authenticate(db, authorization):
    require(bool(authorization), "MONITOR_TOKEN_REQUIRED", "A monitor token is required", 401)
    scheme, _, token = authorization.partition(" ")
    candidate = digest(token)
    row = db.execute(
        select(m.MonitorIntegration.token_hash, m.MonitorIntegration.department_id,
               m.Department.organisation_id, m.Organisation.paused_at)
        .select_from(m.MonitorIntegration).join(m.Department).join(m.Organisation)
        .where(m.MonitorIntegration.token_hash == candidate)
    ).one_or_none()
    # Compare fixed-size digests even for unknown tokens.
    matches = secrets.compare_digest(candidate, row.token_hash if row else "0" * 64)
    require(scheme.lower() == "bearer" and bool(token) and matches and row is not None,
            "MONITOR_TOKEN_INVALID", "The monitor token is invalid", 403)
    require(row.paused_at is None, ORGANISATION_PAUSED, ORGANISATION_PAUSED_MESSAGE, 403)
    return row.department_id, row.organisation_id


def parse_payload(raw):
    def invalid_constant(_):
        raise ValueError("Non-finite JSON number")
    try:
        payload = json.loads(raw, parse_constant=invalid_constant)
        require(isinstance(payload, dict), "MONITOR_EVENT_INVALID", "A JSON monitor event is required")
        if "monitor_status" in payload and not ("source" in payload and "state" in payload):
            require(payload.get("monitor_status") in ("online", "offline")
                    and isinstance(payload.get("monitor_id"), str) and 1 <= len(payload["monitor_id"]) <= 160
                    and type(payload.get("timestamp")) is int and payload["timestamp"] >= 0,
                    "MONITOR_EVENT_INVALID", "Invalid HetrixTools uptime event")
            source, state, event_id = "hetrixtools", {"online": "up", "offline": "down"}[payload["monitor_status"]], None
        else:
            event = s.MonitorEvent.model_validate(payload)
            source, state, event_id = event.source, event.state, event.event_id
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        require(len(canonical.encode("utf-8")) <= s.MONITOR_LIMITS["body_bytes"],
                "BODY_TOO_LARGE", "Request body exceeds the supported size", 413)
    except (ValueError, RecursionError, UnicodeError):
        raise Problem(422, "MONITOR_EVENT_INVALID", "Invalid JSON monitor event") from None
    key = json.dumps([source, event_id], separators=(",", ":")) if event_id else canonical
    return payload, source, state, hashlib.sha256(key.encode()).hexdigest()


def receive(db, department_id, organisation_id, parsed):
    payload, source, state, key = parsed
    row = db.scalar(select(m.MonitorIncident).where(m.MonitorIncident.department_id == department_id,
                                                  m.MonitorIncident.event_key == key))
    if row is not None:
        require(row.raw_payload == payload, "MONITOR_EVENT_CONFLICT", "This event ID already has different evidence", 409)
        return {"accepted": True, "duplicate": True}
    # The credential belongs to the department, not to the person who last rotated it.
    identity = maintenance_identity(db, m, select)
    require(identity.disabled and identity.person_id is None and identity.password_hash is None,
            "MONITOR_ACTOR_UNAVAILABLE", "Monitor incident recording is unavailable", 503)
    actor = SimpleNamespace(identity_id=identity.id, department_id=department_id, organisation_id=organisation_id)
    incident = m.MonitorIncident(id=m.uid(), department_id=department_id, source=source, state=state,
                                 raw_payload=payload, event_key=key)
    db.add(incident)
    record_event(db, actor, MONITOR_INCIDENT_ACTION, target_id=incident.id, reason="External monitor incident received")
    return {"accepted": True, "duplicate": False}


def incidents(db, actor, offset):
    require_permission(actor, "system.operations")
    rows = db.execute(
        select(
            m.MonitorIncident.id,
            m.MonitorIncident.source,
            m.MonitorIncident.state,
            m.MonitorIncident.received_at,
        )
        .where(m.MonitorIncident.department_id == actor.department_id)
        .order_by(m.MonitorIncident.received_at.desc(), m.MonitorIncident.seq.desc())
        .offset(offset)
        .limit(s.MONITOR_LIMITS["page_size"] + 1)
    ).all()
    return {"incidents": [{"id": row.id, "source": row.source, "state": row.state,
                           "received_at": json_value(row.received_at)}
                          for row in rows[:s.MONITOR_LIMITS["page_size"]]],
            "next_offset": offset + s.MONITOR_LIMITS["page_size"] if len(rows) > s.MONITOR_LIMITS["page_size"] else None}


def _status_records(*states: str) -> dict[bytes, str]:
    # Only complete records qualify. Never decode or forward host-controlled text.
    return {(state + ending).encode("ascii"): state for state in states for ending in ("\n", "\r\n")}


_HEALTH_RECORDS = _status_records("ready", "unavailable", "draining")
_ALERT_RECORDS = _status_records("up", "down", "firing", "resolved")


def status_files(actor, directory, lines):
    require_permission(actor, "system.operations")

    def read(name, tail=False):
        descriptor = None
        try:
            path = Path(directory) / name
            if path.is_symlink():
                raise OSError("Not a status file")
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Not a status file")
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = None
                start = max(0, info.st_size - s.MONITOR_LIMITS["status_bytes"]) if tail else 0
                stream.seek(start)
                raw = stream.read(s.MONITOR_LIMITS["status_bytes"])
                if not tail and len(raw) != info.st_size:
                    return b""  # A truncated health file could start with an otherwise valid state.
                if start:
                    raw = raw.partition(b"\n")[2]  # Do not present a partial oldest line as a complete alert.
                return raw
        except FileNotFoundError:
            return None
        except OSError:
            raise Problem(503, "STATUS_UNAVAILABLE", "Host status files could not be read") from None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    health, alerts = read("health.txt"), read("alerts.log", tail=True)
    recent = deque(BytesIO(alerts or b""), maxlen=lines)
    return {"health": None if health is None else _HEALTH_RECORDS.get(health, "unknown"),
            "alerts": [_ALERT_RECORDS.get(record, "unknown") for record in recent]}

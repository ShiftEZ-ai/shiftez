"""Authenticated external monitor evidence and bounded host status observations."""
from collections import deque
from datetime import datetime
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import stat
from sqlalchemy import select
from apps.api import models as m
from apps.api.auth import ORGANISATION_PAUSED, ORGANISATION_PAUSED_MESSAGE, digest, require_permission
from apps.api.errors import Problem, require
from apps.api.serialization import json_value
from packages.contracts import schemas as s


SERVICE_ALERTS = frozenset({
    "ShiftEZReadinessUnknown", "ShiftEZApiUnavailable", "ShiftEZServiceUnavailable",
    "ShiftEZApiTelemetryMissing", "ShiftEZApiErrors", "ShiftEZApiSlow",
    "ShiftEZPoolSaturated", "ShiftEZTrafficSkew", "ShiftEZWorkerTelemetryMissing",
    "ShiftEZDeliveryFailures", "ShiftEZDeliveryRetries",
    "ShiftEZProviderTelemetryMissing", "ShiftEZSmtpFailures", "ShiftEZMicrosoftFailures",
    "ShiftEZWebPushFailures", "ShiftEZDeadLetterTelemetryMissing",
    "ShiftEZJobDeadLetters", "ShiftEZOutboxDeadLetters",
    "ShiftEZWorkerHeartbeatStale", "ShiftEZQueueLag", "ShiftEZWorkerRetries",
})


def _service_alert(envelope):
    """One Alertmanager v4 notification per group. Discard all untrusted evidence."""
    alerts = envelope.get("alerts")
    if (envelope.get("version") != "4" or type(envelope.get("truncatedAlerts")) is not int
            or envelope["truncatedAlerts"] != 0 or not isinstance(alerts, list) or len(alerts) != 1
            or not isinstance(alerts[0], dict)):
        raise ValueError("Expected a single complete notification")
    alert = alerts[0]
    labels = alert.get("labels")
    status = alert.get("status")
    started = alert.get("startsAt")
    if (not isinstance(labels, dict) or labels.get("service") != "shiftez"
            or not isinstance(labels.get("alertname"), str) or labels["alertname"] not in SERVICE_ALERTS
            or status not in ("firing", "resolved") or status != envelope.get("status")
            or not isinstance(started, str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})", started)):
        raise ValueError("Invalid service notification")
    # Rule labels are constant per environment. End time and annotations change on resend.
    instant = datetime.fromisoformat(started)
    state = "down" if status == "firing" else "up"
    event_id = hashlib.sha256(f"{instant.timestamp()}:{state}".encode()).hexdigest()
    return {"source": "slo:" + labels["alertname"], "state": state, "event_id": event_id}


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
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                       action="monitor.token_changed", target_id=actor.department_id, reason=data.reason,
                       detail={"configured": bool(token)}, correlation_id=correlation_id))
    return {"configured": bool(token), "token": token}


def authenticate(db, authorization):
    require(bool(authorization), "MONITOR_TOKEN_REQUIRED", "A monitor token is required", 401)
    scheme, _, token = authorization.partition(" ")
    candidate = digest(token)
    row = db.scalar(select(m.MonitorIntegration).where(m.MonitorIntegration.token_hash == candidate))
    # Compare fixed-size digests even for unknown tokens.
    matches = secrets.compare_digest(candidate, row.token_hash if row else "0" * 64)
    require(scheme.lower() == "bearer" and bool(token) and matches and row is not None,
            "MONITOR_TOKEN_INVALID", "The monitor token is invalid", 403)
    paused = db.scalar(select(m.Organisation.paused_at).join(
        m.Department, m.Department.organisation_id == m.Organisation.id).where(m.Department.id == row.department_id))
    require(paused is None, ORGANISATION_PAUSED, ORGANISATION_PAUSED_MESSAGE, 403)
    return row.department_id


def parse_payload(raw):
    def invalid_constant(_):
        raise ValueError("Non-finite JSON number")
    try:
        payload = json.loads(raw, parse_constant=invalid_constant)
        require(isinstance(payload, dict), "MONITOR_EVENT_INVALID", "A JSON monitor event is required")
        # A provider may report truncatedAlerts alone as ordinary monitor evidence.
        if (("truncatedAlerts" in payload and payload.keys() & {"alerts", "groupKey", "version"})
                or ("groupKey" in payload and "version" in payload)
                or ("alerts" in payload and payload.get("version") == "4")):
            payload = _service_alert(payload)
            source, state, event_id = payload["source"], payload["state"], payload["event_id"]
        elif "monitor_status" in payload and not ("source" in payload and "state" in payload):
            require(payload.get("monitor_status") in ("online", "offline")
                    and isinstance(payload.get("monitor_id"), str) and 1 <= len(payload["monitor_id"]) <= 160
                    and type(payload.get("timestamp")) is int and payload["timestamp"] >= 0,
                    "MONITOR_EVENT_INVALID", "Invalid HetrixTools uptime event")
            source, state, event_id = "hetrixtools", {"online": "up", "offline": "down"}[payload["monitor_status"]], None
        else:
            event = s.MonitorEvent.model_validate(payload)
            require(not event.source.startswith("slo:"), "MONITOR_EVENT_INVALID", "Reserved service alert source")
            source, state, event_id = event.source, event.state, event.event_id
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        require(len(canonical.encode("utf-8")) <= s.MONITOR_LIMITS["body_bytes"],
                "BODY_TOO_LARGE", "Request body exceeds the supported size", 413)
    except (ValueError, RecursionError, UnicodeError):
        raise Problem(422, "MONITOR_EVENT_INVALID", "Invalid JSON monitor event") from None
    key = json.dumps([source, event_id], separators=(",", ":")) if event_id else canonical
    return payload, source, state, hashlib.sha256(key.encode()).hexdigest()


def receive(db, department_id, parsed):
    payload, source, state, key = parsed
    row = db.scalar(select(m.MonitorIncident).where(m.MonitorIncident.department_id == department_id,
                                                  m.MonitorIncident.event_key == key))
    if row is not None:
        require(row.raw_payload == payload, "MONITOR_EVENT_CONFLICT", "This event ID already has different evidence", 409)
        return {"accepted": True, "duplicate": True}
    db.add(m.MonitorIncident(department_id=department_id, source=source, state=state, raw_payload=payload, event_key=key))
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

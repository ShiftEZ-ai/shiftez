"""One set of bulk limits, with deployment defaults and audited department overrides."""
from packages.contracts import schemas as s
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import record
from .common import expected, history

FIELDS = ("bulk_max_items", "bulk_direct_max", "bulk_staged_days", "rate_bulk_preview_per_minute")
ALL_FIELDS = FIELDS + ("bulk_resolve_max", "bulk_page_size", "bulk_chunk_size", "bulk_async_threshold")


def invalidate_limits(db, department_id=None):
    cache = db.info.get("bulk_settings_limits")
    if cache is None:
        return
    if department_id is None:
        cache.clear()
    else:
        cache.pop(department_id, None)


def limits(db, actor, settings):
    cache = db.info.setdefault("bulk_settings_limits", {})
    department_id = actor.department_id
    if department_id in cache:
        return cache[department_id].copy()
    department = db.get(m.Department, department_id)
    effective = s.BulkSettings.model_validate({**{key: getattr(settings, key) for key in ALL_FIELDS},
                                               **(department.bulk_settings or {})}).model_dump()
    cache[department_id] = effective
    return effective.copy()


def guardrails(effective):
    return {**s.BULK_LIMITS,
        "resolve_candidates": effective["bulk_resolve_max"],
        "resolve_candidates_ceiling": s.BULK_RESOLVE_MAX,
        "request_decisions_max": effective["bulk_max_items"]}


def update(db, actor, command, settings):
    require_role(actor, "admin")
    require(command.target_id == actor.department_id, "NOT_FOUND", "Department not found", 404)
    value = s.BulkSettingsInput.model_validate(command.payload)
    department = db.get(m.Department, actor.department_id)
    expected(department, command.expected_revision)
    previous = limits(db, actor, settings)
    changed = {**previous, **value.model_dump(exclude={"reason"}, exclude_unset=True)}
    changed = s.BulkSettings.model_validate(changed).model_dump()
    if changed != previous:
        department.bulk_settings = changed
        invalidate_limits(db, department.id)
        department.revision += 1
        history(db, actor, "department_bulk_settings", department, value.reason)
    return {"department": record(department), "settings": {key: changed[key] for key in value.model_fields_set if key != "reason"}, "previous": previous,
            "undo": {"kind": "department.bulk_settings", "target_id": department.id,
                     "expected_revision": department.revision, "payload": {**previous, "reason": value.reason}}}

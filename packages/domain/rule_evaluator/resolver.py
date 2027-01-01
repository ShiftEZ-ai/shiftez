"""Canonical population, tags, tiers, and effective-date resolution."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

from ..conditions import effective_severity
from ..time import local_midnight
from .models import RuleEvaluationSnapshot, thaw


def valid_dates(item: Mapping[str, Any], a: datetime, b: datetime, zone: str) -> bool:
    """Whether an effective-dated record covers the full interval [a, b) in `zone`."""
    if 'active' in item and not item['active']:
        return False
    starts_on = item.get('starts_on')
    if starts_on and not (local_midnight(starts_on, zone) <= a):
        return False
    ends_on = item.get('ends_on')
    return not ends_on or b <= local_midnight(ends_on, zone)


def within_dates(item: Mapping[str, Any], a: datetime, b: datetime, zone: str) -> bool:
    """Whether an effective-dated record overlaps the interval [a, b) in `zone`."""
    if 'active' in item and not item['active']:
        return False
    starts_on = item.get('starts_on')
    if starts_on and not (local_midnight(starts_on, zone) < b):
        return False
    ends_on = item.get('ends_on')
    return not ends_on or a < local_midnight(ends_on, zone)


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def effective_day_for_ui(query_day: Any, line_starts_on: Any = None) -> date:
    """UI reach is evaluated from the later of the query and line start dates."""
    query = _as_date(query_day)
    start = _as_date(line_starts_on)
    if query is None and start is None:
        raise ValueError("query_day or line_starts_on is required")
    return max(item for item in (query, start) if item is not None)


def _rule_parts(rule: Any) -> tuple[dict[str, Any], dict[str, Any], str | None, str | None]:
    if rule is None:
        return {}, {}, None, None
    policy = rule if isinstance(rule, Mapping) else {}
    definition = policy.get("definition") if isinstance(policy.get("definition"), Mapping) else policy
    body = definition.get("rule") if isinstance(definition.get("rule"), Mapping) else definition
    scope = definition.get("scope") if isinstance(definition.get("scope"), Mapping) else body.get("scope") or {}
    kind = body.get("kind") or policy.get("kind")
    starts = policy.get("starts_on") or body.get("starts_on")
    return dict(body), dict(scope), kind, starts


def _people(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = data.get("people") or {}
    if isinstance(raw, Mapping):
        return {str(pid): dict(row or {}) for pid, row in raw.items()}
    return {str(row.get("id") or row.get("person_id")): dict(row)
            for row in raw if row.get("id") or row.get("person_id")}


def _tags(data: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, set[str]]]:
    raw = data.get("tags") or {}
    rows = raw.items() if isinstance(raw, Mapping) else ((None, row) for row in raw)
    ids: dict[str, str] = {}
    members: dict[str, set[str]] = {}
    for key, row in rows:
        if not isinstance(row, Mapping):
            continue
        tag_id = str(row.get("id") or row.get("tag_id") or key or row.get("name") or "")
        if not tag_id:
            continue
        ids[tag_id] = tag_id
        ids[tag_id.casefold()] = tag_id
        for alias in (row.get("name"), row.get("slug")):
            if alias:
                ids[str(alias)] = tag_id
                ids[str(alias).casefold()] = tag_id
        found = row.get("members") or {}
        people = found.get("people") if isinstance(found, Mapping) else found
        members[tag_id] = {str(pid) for pid in people or ()}
    return ids, members


def _tag_id(tag_ids: Mapping[str, str], value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return tag_ids.get(text) or tag_ids.get(text.casefold())


def _values(value: Any) -> tuple[Any, ...]:
    return tuple(value) if isinstance(value, (list, tuple, set, frozenset)) else (value,)


def _normalise_tags(tag_ids: Mapping[str, str], values: Iterable[Any]) -> set[str]:
    return {resolved for value in values if (resolved := _tag_id(tag_ids, value)) is not None}


def canonical_person_tags(data: Mapping[str, Any], person_id: str) -> frozenset[str]:
    """Resolve person tag IDs, names, and slugs to the snapshot's canonical IDs."""
    people = _people(data)
    row = people.get(str(person_id), {})
    tag_ids, members = _tags(data)
    result = {tag_id for tag_id, people_ids in members.items() if str(person_id) in people_ids}
    values = [*(row.get("tag_ids") or ()), *(row.get("tags") or ())]
    for value in values:
        if isinstance(value, Mapping):
            value = value.get("id") or value.get("tag_id") or value.get("name") or value.get("slug")
        if (resolved := _tag_id(tag_ids, value)) is not None:
            result.add(resolved)
        elif not tag_ids and value is not None:
            result.add(str(value).casefold())
    return frozenset(result)


def _active(row: Mapping[str, Any], day: date | None) -> bool:
    if row.get("active") is False or row.get("revoked") or row.get("withdrawn"):
        return False
    if day is None:
        return True
    starts, ends = _as_date(row.get("starts_on")), _as_date(row.get("ends_on"))
    return not ((starts and day < starts) or (ends and day >= ends))


def _rows(data: Mapping[str, Any], name: str, person_id: str) -> list[Mapping[str, Any]]:
    raw = data.get(name) or ()
    rows = raw.values() if isinstance(raw, Mapping) else raw
    return [row for row in rows if isinstance(row, Mapping) and str(row.get("person_id")) == str(person_id)]


def _membership_categories(data: Mapping[str, Any], pid: str, day: date | None) -> set[str]:
    result = set()
    person = _people(data).get(pid, {})
    result.update(str(item) for item in (person.get("category_ids") or ()))
    if person.get("category_id"):
        result.add(str(person["category_id"]))
    categories = data.get("categories") or {}
    for row in _rows(data, "memberships", pid):
        category = categories.get(row.get("category_id"), {}) if isinstance(categories, Mapping) else {}
        if row.get("category_id") and _active(row, day) and _active(category, day):
            result.add(str(row["category_id"]))
    return result


def _dated_ids(data: Mapping[str, Any], person_id: str, name: str, key: str, day: date | None,
               definitions: str | None = None) -> set[str]:
    result = set()
    lookup = data.get(definitions) or {} if definitions else {}
    for row in _rows(data, name, person_id):
        value = row.get(key)
        definition = lookup.get(value, {}) if isinstance(lookup, Mapping) else {}
        if value and _active(row, day) and _active(definition, day):
            result.add(str(value))
    return result


def _person_values(data: Mapping[str, Any], pid: str, field: str, day: date | None) -> set[str]:
    field = _person_field(field)
    if field in {"active", "is_active"}:
        return {str(_people(data).get(pid, {}).get("active", True)).lower()}
    if field == "person_ids":
        return {pid}
    if field == "roles":
        bindings = data.get("generation_role_bindings") or {}
        rows = bindings.get(pid, ()) if isinstance(bindings, Mapping) else ()
        return {str(row["role"]) for row in rows if isinstance(row, Mapping) and row.get("role") and _active(row, day)}
    if field == "category_ids":
        return _membership_categories(data, pid, day)
    if field == "capability_ids":
        return _dated_ids(data, pid, "grants", "capability_id", day, "capabilities")
    if field == "programme_ids":
        return _dated_ids(data, pid, "programme_memberships", "programme_id", day, "programmes")
    if field == "rotation_type_ids":
        result = set()
        rotation_types = data.get("rotation_types") or {}
        cohorts = data.get("cohorts") or {}
        programmes = data.get("programmes") or {}
        for row in _rows(data, "rotations", pid):
            rid = row.get("rotation_type_id")
            cohort = cohorts.get(row.get("cohort_id"), {}) if isinstance(cohorts, Mapping) else {}
            programme = programmes.get(cohort.get("programme_id"), {}) if isinstance(programmes, Mapping) else {}
            definition = rotation_types.get(rid, {}) if isinstance(rotation_types, Mapping) else {}
            if rid and _active(row, day) and _active(definition, day) and _active(cohort, day) and _active(programme, day):
                result.add(str(rid))
        return result
    if field == "cohort_ids":
        cohorts = data.get("cohorts") or {}
        return {str(row["cohort_id"]) for row in _rows(data, "rotations", pid)
                if row.get("cohort_id") and _active(row, day)
                and _active(cohorts.get(row["cohort_id"], {}), day)}
    if field == "eligible_service_ids":
        result = set()
        for row in _rows(data, "eligibilities", pid):
            if _active(row, day):
                result.update(str(value) for value in row.get("scope_service_ids") or () if value is not None)
                if row.get("service_id") is not None:
                    result.add(str(row["service_id"]))
        return result
    if field == "tags":
        return set(canonical_person_tags(data, pid))
    raise ValueError(f"Unsupported person condition field: {field}")


_PERSON_FIELDS = frozenset({
    "roles", "person_id", "person_ids", "category_id", "category_ids", "capability_id", "capability_ids",
    "programme_id", "programme_ids", "rotation_type_id", "rotation_type_ids", "cohort_id", "cohort_ids",
    "eligible_service_id", "eligible_service_ids", "tag", "tag_id", "tag_ids", "tags", "active", "is_active",
})
_PERSON_FIELD_ALIASES = {
    "person_id": "person_ids", "category_id": "category_ids", "capability_id": "capability_ids",
    "programme_id": "programme_ids", "rotation_type_id": "rotation_type_ids", "cohort_id": "cohort_ids",
    "eligible_service_id": "eligible_service_ids", "tag": "tags", "tag_id": "tags", "tag_ids": "tags",
}


def _person_field(field: str) -> str:
    return _PERSON_FIELD_ALIASES.get(field, field)


def _condition_match(data: Mapping[str, Any], pid: str, node: Any, day: date | None) -> bool:
    if not node:
        return True
    if isinstance(node, list):
        return all(_condition_match(data, pid, child, day) for child in node)
    if not isinstance(node, Mapping):
        return False
    children = node.get("conditions")
    if children is not None:
        checks = [_condition_match(data, pid, child, day) for child in children]
        return any(checks) if node.get("match") == "any" else all(checks)
    field = node.get("field")
    if field not in _PERSON_FIELDS:
        raise ValueError(f"Unsupported person condition field: {field}")
    values = node.get("values")
    if values is None:
        value = node.get("value")
        values = value.get("value") if isinstance(value, Mapping) and value.get("kind") == "absolute" else value
    wanted = {str(value) for value in _values(values) if value is not None}
    canonical_field = _person_field(field)
    actual = _person_values(data, pid, field, day)
    if canonical_field == "tags":
        tag_ids, _ = _tags(data)
        wanted = _normalise_tags(tag_ids, wanted) if tag_ids else {value.casefold() for value in wanted}
    elif canonical_field in {"active", "is_active"}:
        wanted = {value.casefold() for value in wanted}
    op = node.get("op", "any")
    if op == "empty":
        return not actual
    if op == "not_empty":
        return bool(actual)
    if op in {"none", "is_not", "not_any"}:
        return not actual.intersection(wanted)
    if op == "all":
        return wanted <= actual
    return bool(actual.intersection(wanted))


def _scope_matches(data: Mapping[str, Any], pid: str, scope: Mapping[str, Any], day: date | None) -> bool:
    for field in ("person_ids", "roles", "category_ids", "capability_ids", "programme_ids", "rotation_type_ids",
                  "cohort_ids", "eligible_service_ids"):
        values = scope.get(field)
        if values is None:
            singular = field[:-1] if field.endswith("s") else field
            values = scope.get(singular)
        if values:
            if not _condition_match(data, pid, {"field": field, "values": values}, day):
                return False
    if scope.get("person_id") and not _condition_match(data, pid, {"field": "person_id", "value": scope["person_id"]}, day):
        return False
    if scope.get("tags") and not _condition_match(data, pid, {"field": "tags", "values": scope["tags"]}, day):
        return False
    conditions = scope.get("conditions")
    return _condition_match(data, pid, conditions, day)


def resolve_population(snapshot: RuleEvaluationSnapshot, rule: Any = None, *, day: Any = None) -> frozenset[str]:
    data = snapshot.domain_data()
    _, scope, _, _ = _rule_parts(rule)
    chosen_day = _as_date(day)
    result = set()
    for pid, person in _people(data).items():
        inactive_from = _as_date(person.get("inactive_from"))
        if person.get("active") is False or (chosen_day and inactive_from and chosen_day >= inactive_from):
            continue
        if _scope_matches(data, pid, scope, chosen_day):
            result.add(pid)
    return frozenset(result)


def resolve_priority_tiers(snapshot: RuleEvaluationSnapshot, rule: Any = None, *, candidates: Iterable[str] = ()) -> tuple[frozenset[str], ...]:
    data = snapshot.domain_data()
    body, _, _, _ = _rule_parts(rule)
    order = body.get("selection_order")
    if order is None:
        settings = body.get("settings") or {}
        for value in settings.values():
            if isinstance(value, Mapping) and value.get("selection_order"):
                order = value["selection_order"]
                break
    if not order:
        return ()
    remaining = set(candidates)
    tiers = []
    for tier in order:
        group = {pid for pid in remaining if _condition_match(data, pid, tier, None)}
        tiers.append(frozenset(group))
        remaining -= group
    return tuple(tiers)


def rule_effective_severity(rule: Any) -> str | None:
    body, _, kind, _ = _rule_parts(rule)
    severity = (rule.get("definition") or {}).get("severity") if isinstance(rule, Mapping) else None
    severity = severity or body.get("severity")
    return effective_severity(kind, severity)


def window_bounds(snapshot: RuleEvaluationSnapshot, *, day: Any = None, exact: bool = False) -> tuple[datetime, datetime]:
    raw = thaw(snapshot.target_window)
    if isinstance(raw, Mapping):
        start, end = raw.get("start"), raw.get("end")
    elif isinstance(raw, (list, tuple)) and len(raw) >= 2:
        start, end = raw[:2]
    else:
        start = end = raw
    start_day, end_day = _as_date(start), _as_date(end)
    if not exact and day is not None:
        start_day = _as_date(day)
        end_day = start_day + timedelta(days=1)
    if start_day is None:
        raise ValueError("target_window must contain a start date")
    end_day = end_day or start_day + timedelta(days=1)
    return datetime.combine(start_day, datetime.min.time()), datetime.combine(end_day, datetime.min.time())


__all__ = ["canonical_person_tags", "effective_day_for_ui", "resolve_population", "resolve_priority_tiers",
           "rule_effective_severity", "valid_dates", "window_bounds", "within_dates"]

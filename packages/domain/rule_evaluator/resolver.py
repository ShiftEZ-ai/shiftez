"""Canonical population, tags, tiers, and effective-date resolution."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS

from .models import RuleEvaluationSnapshot, StaffingFunnelResult, thaw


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
    return {str(row.get("id") or row.get("person_id")): dict(row) for row in raw if row.get("id") or row.get("person_id")}


def _tags(data: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, set[str]]]:
    raw = data.get("tags") or {}
    rows = raw.values() if isinstance(raw, Mapping) else raw
    ids: dict[str, str] = {}
    members: dict[str, set[str]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        tag_id = str(row.get("id") or row.get("tag_id") or row.get("name") or "")
        if not tag_id:
            continue
        ids[tag_id] = tag_id
        if row.get("name"):
            ids[str(row["name"])] = tag_id
        found = row.get("members") or {}
        people = found.get("people") if isinstance(found, Mapping) else found
        members[tag_id] = {str(pid) for pid in people or ()}
    return ids, members


def canonical_person_tags(data: Mapping[str, Any], person_id: str) -> frozenset[str]:
    """Resolve UUID and hydrated display-name tag representations to tag IDs."""
    people = _people(data)
    row = people.get(str(person_id), {})
    tag_ids, members = _tags(data)
    result = {tag_id for tag_id, people_ids in members.items() if str(person_id) in people_ids}
    values = [*(row.get("tag_ids") or ()), *(row.get("tags") or ())]
    for value in values:
        if isinstance(value, Mapping):
            value = value.get("id") or value.get("tag_id") or value.get("name")
        if value is not None and str(value) in tag_ids:
            result.add(tag_ids[str(value)])
    return frozenset(result)


def _membership_categories(data: Mapping[str, Any], pid: str, day: date | None) -> set[str]:
    result = set()
    people = _people(data).get(pid, {})
    result.update(str(item) for item in (people.get("category_ids") or ()))
    if people.get("category_id"):
        result.add(str(people["category_id"]))
    for row in data.get("memberships") or ():
        if str(row.get("person_id")) != pid:
            continue
        start, end = _as_date(row.get("starts_on")), _as_date(row.get("ends_on"))
        if day is not None and ((start and day < start) or (end and day >= end)):
            continue
        if row.get("category_id"):
            result.add(str(row["category_id"]))
    return result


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
    values = node.get("values")
    if values is None:
        value = node.get("value")
        values = value.get("value") if isinstance(value, Mapping) and value.get("kind") == "absolute" else value
    values = values if isinstance(values, (list, tuple, set, frozenset)) else [values]
    wanted = {str(value) for value in values if value is not None}
    if field in {"person_id", "person_ids"}:
        actual = {pid}
    elif field in {"category_id", "category_ids"}:
        actual = _membership_categories(data, pid, day)
    elif field in {"tag", "tags", "tag_id", "tag_ids"}:
        actual = set(canonical_person_tags(data, pid))
        tag_ids, _ = _tags(data)
        wanted = {tag_ids.get(item, item) for item in wanted}
    elif field in {"active", "is_active"}:
        actual = {str(_people(data).get(pid, {}).get("active", True)).lower()}
    else:
        return True
    op = node.get("op", "any")
    if op in {"none", "is_not", "not_any"}:
        return not actual.intersection(wanted)
    if op == "all":
        return wanted <= actual
    return bool(actual.intersection(wanted))


def _scope_matches(data: Mapping[str, Any], pid: str, scope: Mapping[str, Any], day: date | None) -> bool:
    direct = {"person_id": "person_ids", "category_id": "category_ids"}
    for key, many in direct.items():
        values = scope.get(many) or ((scope.get(key),) if scope.get(key) else ())
        if key == "person_id" or many == "person_ids":
            if values and pid not in {str(value) for value in values}:
                return False
        elif values and not _membership_categories(data, pid, day).intersection(map(str, values)):
            return False
    if scope.get("tags") and not canonical_person_tags(data, pid).intersection({str(value) for value in scope["tags"]}):
        return False
    conditions = scope.get("conditions")
    return _condition_match(data, pid, conditions, day)


def resolve_population(snapshot: RuleEvaluationSnapshot, rule: Any = None, *, day: Any = None) -> frozenset[str]:
    data = snapshot.domain_data()
    _, scope, _, _ = _rule_parts(rule)
    chosen_day = _as_date(day)
    result = set()
    for pid, person in _people(data).items():
        inactive = person.get("active") is False
        inactive_from = _as_date(person.get("inactive_from"))
        if inactive or (chosen_day and inactive_from and chosen_day >= inactive_from):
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
    return "mandatory" if kind in ALWAYS_MANDATORY_KINDS else severity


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
           "rule_effective_severity", "window_bounds"]

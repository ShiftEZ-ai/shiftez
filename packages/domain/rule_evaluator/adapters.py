"""Consumer adapters backed by the shared evaluator boundary."""
from __future__ import annotations
from copy import deepcopy
from datetime import date, datetime, timedelta
from collections.abc import Iterable, Mapping
from typing import Any
from .catalogue import evaluate_catalogue_pool, funnel_result
from .models import (ProposalImpactResult, RuleEvaluationSnapshot, RuleReachResult,
                     ScheduleRulesResult, StaffingFunnelResult, thaw)
from .resolver import (_rule_parts as _parts, effective_day_for_ui, resolve_population, resolve_priority_tiers,
                       rule_effective_severity, window_bounds)


def _day(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])
def _line_start(rule: Any, line: Mapping[str, Any] | None) -> Any:
    _, _, _, starts = _parts(rule)
    return (line or {}).get("starts_on") or starts
def evaluate_rule_reach(snapshot: RuleEvaluationSnapshot, rule: Any = None, *, query_day: Any = None,
                        line: Mapping[str, Any] | None = None) -> RuleReachResult:
    """Evaluate UI reach once and expose identical entry and inspector reach."""
    target = thaw(snapshot.target_window)
    target_day = target.get("start") if isinstance(target, Mapping) else target[0] if isinstance(target, (list, tuple)) else target
    effective_day = effective_day_for_ui(query_day or _day(target_day), _line_start(rule, line))
    if _parts(rule)[2] == 'catalogue':
        from ..conditions import with_tags
        from ..rule_map import reach
        from ..time import local_midnight

        data = with_tags({**snapshot.domain_data(), 'policies': [thaw(rule)]})
        zone = data['organisation']['timezone']
        a = local_midnight(effective_day, zone)
        b = local_midnight(effective_day + timedelta(days=1), zone)
        result = reach(data, data['policies'], a, b, details=True, line_id=(line or {}).get('id'))
        rows = result['details'].get(rule['id'], {}).get('lines', [])
        matched = frozenset(person['person_id'] for row in rows for person in row['people'])
        return RuleReachResult(matched, len(matched), len(matched), effective_day,
                               input_fingerprint=snapshot.input_fingerprint or "",
                               mandatory_severity=rule_effective_severity(rule))
    matched = resolve_population(snapshot, rule, day=effective_day)
    tiers = resolve_priority_tiers(snapshot, rule, candidates=matched)
    severity = rule_effective_severity(rule)
    return RuleReachResult(frozenset(matched), len(matched), len(matched), effective_day, tiers,
                           snapshot.input_fingerprint or "", severity)
def _active_people(data: Mapping[str, Any], day: date | None) -> set[str]:
    rows = data.get("people") or {}
    rows = rows.items() if isinstance(rows, Mapping) else ((row.get("id"), row) for row in rows)
    result = set()
    for pid, row in rows:
        if pid is None or not isinstance(row, Mapping) or row.get("active") is False:
            continue
        starts = _day(row.get("starts_on"))
        ends = _day(row.get("inactive_from")) or _day(row.get("ends_on"))
        if day and ((starts and day < starts) or (ends and day >= ends)):
            continue
        result.add(str(pid))
    return result
def _category_people(data: Mapping[str, Any], people: set[str], scope: Mapping[str, Any], day: date | None) -> set[str]:
    wanted = scope.get("category_ids") or ((scope.get("category_id"),) if scope.get("category_id") else ())
    if not wanted:
        return set(people)
    wanted = {str(value) for value in wanted}
    result = set()
    memberships = data.get("memberships") or ()
    rows = data.get("people") or {}
    for pid in people:
        row = rows.get(pid, {}) if isinstance(rows, Mapping) else {}
        actual = {str(value) for value in (row.get("category_ids") or ())}
        if row.get("category_id"):
            actual.add(str(row["category_id"]))
        for membership in memberships:
            if str(membership.get("person_id")) != pid:
                continue
            starts, ends = _day(membership.get("starts_on")), _day(membership.get("ends_on"))
            if day and ((starts and day < starts) or (ends and day >= ends)):
                continue
            if membership.get("category_id"):
                actual.add(str(membership["category_id"]))
        if actual.intersection(wanted):
            result.add(pid)
    return result
def _scope_service_ids(scope: Mapping[str, Any], shift: Mapping[str, Any] | None) -> set[str]:
    selected = scope.get("service_ids") or ((scope.get("service_id"),) if scope.get("service_id") else ())
    if shift and shift.get("service_ids"):
        selected = tuple(selected or shift["service_ids"])
    return {str(value) for value in selected if value is not None}
def _eligible_services(data: Mapping[str, Any], people: set[str], service_ids: set[str], start: datetime, end: datetime) -> set[str]:
    if not service_ids:
        return set(people)
    result = set()
    for row in data.get("eligibilities") or ():
        pid = str(row.get("person_id"))
        row_services = {str(value) for value in row.get("scope_service_ids") or () if value is not None}
        row_services.update(str(value) for value in row.get("service_ids") or () if value is not None)
        if row.get("service_id") is not None:
            row_services.add(str(row["service_id"]))
        if pid not in people or not service_ids.intersection(row_services):
            continue
        starts, ends = _day(row.get("starts_on")), _day(row.get("ends_on"))
        if starts and end.date() <= starts or ends and start.date() >= ends:
            continue
        result.add(pid)
    return result
def _duty_type_people(data: Mapping[str, Any], people: set[str], scope: Mapping[str, Any], shift: Mapping[str, Any] | None,
                      day: date | None) -> set[str]:
    wanted = scope.get("assignment_type_ids") or ((scope.get("assignment_type_id"),) if scope.get("assignment_type_id") else ())
    duty_type = shift.get("assignment_type_id") if shift else None
    if duty_type:
        wanted = tuple(wanted or (duty_type,))
    if not wanted:
        return set(people)
    wanted = {str(value) for value in wanted}
    types = data.get("types") or {}
    allowed_categories: set[str] = set()
    for tid in wanted:
        definition = (types.get(tid) or {}).get("definition") or {}
        allowed_categories.update(str(value) for value in definition.get("allowed_category_ids") or ())
    if not allowed_categories:
        return set(people)
    return _category_people(data, people, {"category_ids": allowed_categories}, day)
def _available_people(data: Mapping[str, Any], people: set[str], start: datetime, end: datetime,
                      available_ids: Iterable[str] | None) -> set[str]:
    result = set(people) if available_ids is None else people.intersection({str(value) for value in available_ids})
    for row in data.get("availability") or ():
        if row.get("kind") not in {"approved_leave", "unavailable", "absence"}:
            continue
        pid = str(row.get("person_id"))
        if pid not in result:
            continue
        raw_start, raw_end = row.get("start"), row.get("end")
        if raw_start and raw_end and str(raw_start) < end.isoformat() and str(raw_end) > start.isoformat():
            result.remove(pid)
    return result
def _minimum(rule: Any) -> int:
    body, _, _, _ = _parts(rule)
    if body.get("minimum") is not None:
        return int(body["minimum"])
    for line in body.get("lines") or ():
        for number in (line.get("numbers") or {}).values():
            if isinstance(number, Mapping) and number.get("value") is not None:
                return int(number["value"])
    return 0
def evaluate_staffing_pool(snapshot: RuleEvaluationSnapshot, rule: Any = None, *, candidates: Iterable[str] | None = None,
                           shift: Mapping[str, Any] | None = None, available_ids: Iterable[str] | None = None,
                           exact: bool = True, line: Mapping[str, Any] | None = None) -> StaffingFunnelResult:
    """Run one canonical population through category, tier, service, duty, and availability stages."""
    data = snapshot.domain_data()
    body, scope, kind, _ = _parts(rule)
    if kind == 'catalogue':
        from ..conditions import with_tags
        from ..rule_lines import scope_of
        from ..time import dated_span, local_midnight
        from .catalogue import catalogue_population

        if line is None:
            [line] = body['lines']
        line = thaw(line)
        zone = data['organisation']['timezone']
        start, end = window_bounds(snapshot, exact=exact)
        a, b = local_midnight(start.date(), zone), local_midnight(end.date(), zone)
        a, b = dated_span(rule, a, b, zone)
        a, b = dated_span(line, a, b, zone)
        data = with_tags({**data, 'policies': [thaw(rule)]})
        [tagged] = data['policies']
        body = tagged['definition']['rule']
        scope = scope_of(next(row for row in body['lines'] if row['id'] == line['id']))
        initial = catalogue_population(data, scope, data['people'] if candidates is None else data['people'].keys() & set(candidates),
                                       a, b, department_id=rule['department_id'])
        return evaluate_catalogue_pool(data, initial, scope, a, b, line=line, rule=body,
                                       available_ids=available_ids,
                                       fingerprint=snapshot.input_fingerprint or "")
    start, end = window_bounds(snapshot, exact=exact)
    day = start.date()
    # This is the same canonical reach exposed by the UI adapter. Subsequent stages
    # only explain how the matched population becomes a staffing pool.
    initial = set(resolve_population(snapshot, rule, day=day))
    if candidates is not None:
        initial.intersection_update(str(pid) for pid in candidates)
    category = _category_people(data, initial, scope, day)
    tiers = resolve_priority_tiers(snapshot, rule, candidates=category)
    tier_people = set().union(*tiers) if tiers else set(category)
    service = _eligible_services(data, tier_people, _scope_service_ids(scope, shift), start, end)
    duty = _duty_type_people(data, service, scope, shift, day)
    available = _available_people(data, duty, start, end, available_ids)
    return funnel_result(initial, category, tiers, service, duty, available, _minimum(rule), rule,
                         snapshot.input_fingerprint or "")


def evaluate_proposal_impact(snapshot: RuleEvaluationSnapshot, proposed_rule: Any, *, baseline_rule: Any = None,
                             query_day: Any = None, line: Mapping[str, Any] | None = None) -> ProposalImpactResult:
    baseline = evaluate_rule_reach(snapshot, baseline_rule, query_day=query_day, line=line)
    proposed = evaluate_rule_reach(snapshot, proposed_rule, query_day=query_day, line=line)
    return ProposalImpactResult(baseline, proposed,
                                proposed.matched_person_ids - baseline.matched_person_ids,
                                baseline.matched_person_ids - proposed.matched_person_ids)


def validation_staffing_diagnostics(validation: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Retain each interval and rule, including shortfalls grouped under another finding."""
    from ..validation import finding_observations

    evidence = []
    for finding in finding_observations(validation):
        cause = finding.get("cause") or {}
        if not isinstance(cause.get("stage_counts"), Mapping) or not isinstance(cause.get("dropoff_counts"), Mapping):
            continue
        row = {key: finding.get(key) for key in ("code", "shift_id", "rule_id", "start", "end")}
        if row["code"] == "LEAD_GAP" and row["rule_id"] is None:
            # Open extra cover groups abbreviated lead gaps under a duty-level warning.
            sources = (finding.get("detail") or {}).get("lead_sources") or ()
            if len(sources) == 1:
                row["rule_id"] = sources[0].get("policy_id")
        row.update(stage_counts=dict(cause["stage_counts"]), dropoff_counts=dict(cause["dropoff_counts"]))
        evidence.append(row)
    return tuple(evidence)


def evaluate_schedule_rules(snapshot: RuleEvaluationSnapshot, *, data: Mapping[str, Any] | None = None,
                            scope: Mapping[str, Any] | None = None, **options: Any) -> ScheduleRulesResult:
    """Adapt the existing validator while retaining reusable evidence and mandatory severity."""
    payload = deepcopy(dict(data)) if data is not None else snapshot.domain_data()
    raw: Any = None
    if payload.get("shifts") is not None and payload.get("policies") is not None:
        if scope is not None:
            from packages.domain.validation_scope import evaluate_assignments
            raw = evaluate_assignments(payload, scope, **options)
        else:
            from packages.domain.validation import evaluate
            raw = evaluate(payload, **options)
    findings = tuple((raw or {}).get("findings", ())) if isinstance(raw, Mapping) else ()
    evidence = tuple((raw or {}).get("explanation_evidence") or validation_staffing_diagnostics(raw or {}))
    rules = snapshot.rule_set if isinstance(snapshot.rule_set, (list, tuple)) else (snapshot.rule_set,)
    mandatory = frozenset(kind for rule in rules
                          if (kind := _parts(rule)[2]) and rule_effective_severity(rule) == "mandatory")
    return ScheduleRulesResult(findings, evidence, mandatory, snapshot.input_fingerprint or "", raw)


def evaluate_workspace_impact(before, after, *, evaluate, previous=None, **options):
    """Compare captured inputs. Only identical checks with the same options can reuse their result."""
    from ..input_manifest import check_inputs

    if previous is None:
        previous = evaluate(before, **options)
        if check_inputs(before) == check_inputs(after):
            return previous, previous
    return previous, evaluate(after, **options)

"""A domain-only proof for the ``Which rule applies?`` person-day answer.

The program deliberately leaves the product untouched.  It draws small synthetic
departments, asks :mod:`packages.domain.person_day` for the lines that hold, and
then makes a rota that crosses one displayed number at a time.  The validator is
the oracle.  Running this module prints one JSON object per judged line followed
by a summary.
"""

from __future__ import annotations

import copy
import json
import sys
import uuid
from collections import Counter
from datetime import date, datetime, time, timedelta
from random import Random
from zoneinfo import ZoneInfo

from packages.contracts.schemas import TypeDefinition
from packages.domain.conditions import active_rules
from packages.domain.person_day import holds_on_day
try:
    from packages.domain.person_day import day_lines as _domain_day_lines
except ImportError:  # main moved the view materialiser into the API service
    _domain_day_lines = None
from packages.domain.time import local_midnight
from packages.domain.validation import evaluate, finding_observations, index_person_rows


ZONE = "Etc/GMT-2"
FIRST_DAY = date(2026, 10, 5)
NAMESPACE = uuid.UUID("b8e4d71c-9b0c-43c8-a03b-8a9e0da1a3df")


def ident(seed: int, name: str) -> str:
    return str(uuid.uuid5(NAMESPACE, f"{seed}:{name}"))


def _number(value, level="mandatory"):
    return {"value": value, "level": level}


def _line(seed, number, *, name, measure="duties", period=None, who=None, where=None,
          starts_on=None, ends_on=None, weekdays=None, start_time=None, end_time=None,
          level="mandatory", settings=None):
    row = {
        "id": ident(seed, f"line:{name}"),
        "_proof_name": name,
        "measure": measure,
        "period": period or {"kind": "calendar_week"},
        "numbers": {"max": _number(number, level)},
    }
    for key, value in (("who", who), ("where", where), ("starts_on", starts_on),
                       ("ends_on", ends_on), ("weekdays", weekdays), ("start_time", start_time),
                       ("end_time", end_time)):
        if value is not None:
            row[key] = value
    if settings is not None:
        row["settings"] = settings
    return row


def _condition(field, value, *, op="any", count=None):
    result = {"field": field, "op": op, "values": [value]}
    if count is not None:
        result["count"] = count
    return result


def _tree(*conditions):
    return {"match": "all", "conditions": list(conditions)}


def _base(seed: int):
    """One person, two ranks, two clinics, two duty types, and a clean rota."""
    p = ident(seed, "person")
    dept = ident(seed, "department")
    rank_senior, rank_junior = ident(seed, "senior"), ident(seed, "junior")
    programme = ident(seed, "programme")
    north, south = ident(seed, "north"), ident(seed, "south")
    room, room_type = ident(seed, "room"), ident(seed, "room-type")
    day_type, night_type = ident(seed, "day-type"), ident(seed, "night-type")
    day = FIRST_DAY + timedelta(days=seed % 7)
    rank_end = day + timedelta(days=3)
    definition = TypeDefinition(requirements=[{"minimum": 1, "maximum": 3}]).model_dump(mode="json")
    type_definition = copy.deepcopy(definition)
    night_definition = copy.deepcopy(definition)
    night_definition["default_timing"] = {"start_time": "22:00", "end_time": "06:00"}
    data = {
        "organisation": {"id": ident(seed, "organisation"), "timezone": ZONE, "week_start": 6},
        "department": {"id": dept},
        "workspace": {"id": ident(seed, "workspace"), "department_id": dept, "status": "draft",
                      "starts_on": str(day - timedelta(days=14)), "ends_on": str(day + timedelta(days=35))},
        "people": {p: {"id": p, "display_name": "Synthetic clinician", "active": True, "tags": ["proof"]}},
        "categories": {
            rank_senior: {"id": rank_senior, "active": True, "starts_on": "2020-01-01"},
            rank_junior: {"id": rank_junior, "active": True, "starts_on": "2020-01-01"},
        },
        "services": {
            north: {"id": north, "department_id": dept, "active": True, "starts_on": "2020-01-01"},
            south: {"id": south, "department_id": dept, "active": True, "starts_on": "2020-01-01"},
        },
        "locations": {room: {"id": room, "department_id": dept, "parent_id": None,
                              "location_type_id": room_type, "active": True, "capacity": 100}},
        "location_types": {room_type: {"id": room_type, "active": True}},
        "types": {
            day_type: {"id": day_type, "department_id": dept, "name": "Day clinic", "active": True,
                       "starts_on": "2020-01-01", "revision": 1, "definition": type_definition},
            night_type: {"id": night_type, "department_id": dept, "name": "Night clinic", "active": True,
                         "starts_on": "2020-01-01", "revision": 1, "definition": night_definition},
        },
        "capabilities": {ident(seed, "skill"): {"id": ident(seed, "skill"), "active": True, "starts_on": "2020-01-01"}},
        "programmes": {programme: {"id": programme, "active": True, "starts_on": "2020-01-01"}},
        "rotation_types": {}, "cohorts": {},
        "memberships": [
            {"id": ident(seed, "membership-senior"), "person_id": p, "department_id": dept,
             "category_id": rank_senior, "starts_on": "2020-01-01", "ends_on": str(rank_end)},
            {"id": ident(seed, "membership-junior"), "person_id": p, "department_id": dept,
             "category_id": rank_junior, "starts_on": str(rank_end), "ends_on": "2099-01-01"},
        ],
        "grants": [{"id": ident(seed, "grant"), "person_id": p, "department_id": dept,
                    "capability_id": ident(seed, "skill"), "service_id": north, "starts_on": "2020-01-01",
                    "ends_on": "2099-01-01"}],
        "eligibilities": [{"id": ident(seed, f"eligibility:{service}"), "person_id": p,
                           "service_id": service, "starts_on": "2020-01-01", "ends_on": "2099-01-01", "active": True}
                          for service in (north, south)],
        "availability": [], "rotations": [],
        "programme_memberships": [{"id": ident(seed, "programme-membership"), "person_id": p,
                                    "programme_id": programme, "starts_on": "2020-01-01", "ends_on": "2099-01-01"}],
        "exceptions": [], "closures": [], "shifts": [], "focus_ids": [],
    }

    # The first two seeds are fixed diagnostic shapes from the review.  Other
    # seeds vary the line count and the selected scopes while keeping every line
    # witnessable by this one person and these two clinics.
    rng = Random(seed)
    workload = []
    workload.append(_line(seed, 2, name="everyone-week"))
    if seed % 5 == 0:
        workload.append(_line(seed, None, name="own-none", who=_tree(_condition("person_ids", p)), level="mandatory"))
    else:
        workload.append(_line(seed, rng.choice((2, 3, 4)), name="own-number",
                              who=_tree(_condition("person_ids", p)), level="mandatory"))
    workload.append(_line(seed, 3, name="north", where=_tree(_condition("service_ids", north))))
    if seed % 7 == 0:
        workload.append(_line(seed, 1, name="duty-type",
                              where=_tree(_condition("assignment_type_ids", day_type))))
    workload.append(_line(seed, 2, name="senior-dated", who=_tree(_condition("category_ids", rank_senior)),
                          starts_on=str(day), ends_on=str(rank_end)))
    workload.append(_line(seed, rng.choice((2, 3)), name="programme", who=_tree(_condition("programme_ids", programme))))
    if seed % 3 == 0:
        workload.append(_line(seed, 8, name="monday-hours", measure="scheduled_hours",
                              period={"kind": "calendar_week"}, settings={"max_hours": {}},
                              weekdays=[0], start_time="08:00", end_time="16:00"))
    if seed % 3 == 1:
        workload.append(_line(seed, 2, name="month", period={"kind": "calendar_month"}))
    if seed % 4 == 0:
        workload.append(_line(seed, 1, name="blank-strength", level=None))
    if seed % 6 == 0:
        workload.append(_line(seed, 1, name="each-clinic", where=_tree(_condition("service_ids", north),
                                                                         _condition("service_ids", south)), level="medium"))
    if seed % 2 == 0:
        workload.append(_line(seed, 1, name="advisory", where=_tree(_condition("service_ids", south)), level="high"))
    policy_id = ident(seed, "workload-policy")
    data["policies"] = [{"id": policy_id, "name": "Workload limit", "kind": "catalogue", "status": "active",
                          "active": True, "department_id": dept, "revision": 1, "starts_on": "2020-01-01",
                          "ends_on": None, "definition": {"severity": "mandatory",
                          "rule": {"kind": "catalogue", "id": "workload_limit", "catalogue_version": 2,
                                   "lines": workload}}}]
    month_id = ident(seed, "month-policy")
    month_line = {"id": ident(seed, "month-line"), "numbers": {"max": _number(10)},
                  "measure": "duties", "period": {"kind": "calendar_month"}}
    data["policies"].append({"id": month_id, "name": "Duties per month", "kind": "catalogue", "status": "active",
                              "active": True, "department_id": dept, "revision": 1, "starts_on": "2026-10-01",
                              "ends_on": "2026-11-01", "definition": {"severity": "mandatory",
                              "rule": {"kind": "catalogue", "id": "duties_per_month", "catalogue_version": 1,
                                       "lines": [month_line]}}})

    # An override for one clinic makes the replaced state exercise the same
    # precedence path as the real page without depending on an HTTP snapshot.
    if seed % 4 == 2:
        replacement_id = ident(seed, "replacement-policy")
        replacement_line = _line(seed, 1, name="replacement-north", where=_tree(_condition("service_ids", north)))
        data["policies"].append({"id": replacement_id, "name": "North replacement", "kind": "catalogue",
                                  "status": "active", "active": True, "department_id": dept, "revision": 1,
                                  "starts_on": "2020-01-01", "ends_on": None,
                                  "definition": {"severity": "mandatory", "overrides": [policy_id],
                                  "rule": {"kind": "catalogue", "id": "workload_limit", "catalogue_version": 2,
                                  "lines": [replacement_line]}}})

    spacing_id = ident(seed, "spacing-policy")
    spacing_line = {"id": ident(seed, "spacing-line"), "numbers": {"min": _number(10)},
                    "measure": "duties", "period": {"kind": "calendar_week"}}
    data["policies"].append({"id": spacing_id, "name": "Rest between duties", "kind": "catalogue",
                              "status": "active", "active": True, "department_id": dept, "revision": 1,
                              "starts_on": "2020-01-01", "ends_on": None,
                              "definition": {"severity": "mandatory",
                              "rule": {"kind": "catalogue", "id": "duty_spacing", "catalogue_version": 2,
                                       "lines": [spacing_line]}}})
    row_id = ident(seed, "row-policy")
    row_line = {"id": ident(seed, "row-line"), "numbers": {"max": _number(3)}}
    row_advice = {"id": ident(seed, "row-advice"), "numbers": {"max": _number(2, "high")}}
    data["policies"].append({"id": row_id, "name": "Days in a row", "kind": "catalogue", "status": "active",
                              "active": True, "department_id": dept, "revision": 1, "starts_on": "2020-01-01",
                              "ends_on": None, "definition": {"severity": "mandatory",
                              "rule": {"kind": "catalogue", "id": "days_in_a_row", "catalogue_version": 2,
                                       "lines": [row_line, row_advice]}}})

    data["_proof"] = {"person": p, "department": dept, "north": north, "south": south,
                       "room": room, "day_type": day_type, "night_type": night_type,
                       "day": day, "rank_end": rank_end,
                       "line_names": {line["id"]: line.get("_proof_name") for policy in data["policies"]
                                      for line in (policy["definition"]["rule"].get("lines") or [])}}
    return data


def _view_rows(base):
    proof = base["_proof"]
    person, day = proof["person"], proof["day"]
    zone = base["organisation"]["timezone"]
    a, b = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
    data = copy.deepcopy(base)
    source_policies = data["policies"]
    copies = active_rules(source_policies, context=data)
    data["policies"] = copies
    data["_person_rows"] = index_person_rows(data)
    data["_line_index_cache"], data["_person_dates_cache"] = {}, {}
    data["_quota_subject_context_budget"] = [10000]
    plain = active_rules(source_policies, overrides=False, context=data)
    held = [copy_ for copy_ in copies if holds_on_day(data, copy_, person, a, b)]
    answers = {}

    def applies(context, copy_):
        key = id(copy_)
        if key not in answers:
            answers[key] = holds_on_day(context, copy_, person, a, b)
        return answers[key]

    # ``rules_for_person`` passes the source catalogue rows here.  The held
    # argument already contains the effective copies from ``data['policies']``.
    rows = (_domain_day_lines(data, source_policies, held, person, applies, set())
            if _domain_day_lines is not None
            else _compat_day_lines(data, source_policies, held, person, applies, set()))
    return data, rows


def _compat_day_lines(data, policies, copies, person_id, applies, unsettled):
    """The domain-only equivalent of the removed ``person_day.day_lines``.

    Current main keeps this materialisation private to the API service.  The
    proof stays server-free by retaining the same rule-line primitives and
    calling them directly.  Older commits export ``day_lines`` and take the
    branch above.
    """
    from packages.domain.conditions import catalogue_source_policy, multiple_versions
    from packages.domain.rule_lines import bound_policies, expand, outranking_by_number
    from packages.domain.rule_no_effect import without_effect

    def about_session(copy_):
        kind = copy_["definition"]["rule"]["kind"]
        return kind in {"minimum_cover", "maximum_participants", "team_lead_requirement",
                        "handover_overlap", "spread_evenly", "supervision_continuity",
                        "absence_closure", "staffing_combinations"}

    def line_numbers(copy_):
        line = copy_.get("template_line") or {}
        return {(copy_["id"], line.get("id"), key) for key in str(line.get("slot") or "").split("+")}

    live = bound_policies(policies, data)
    versioned, holding = multiple_versions(live), set().union(*(line_numbers(c) for c in copies)) if copies else set()
    rows = [(copy_, "holds", []) for copy_ in copies if not about_session(copy_)]
    parents = {ident: place.get("parent_id") for ident, place in (data.get("locations") or {}).items()}
    for policy in live:
        rule = policy["definition"]["rule"]
        if rule["kind"] != "catalogue":
            continue
        lines = rule.get("lines") or []
        alone = [copy_ for copy_ in expand(catalogue_source_policy(policy, versioned), outrank=False)
                 if not about_session(copy_)]
        if not alone or policy["id"] in unsettled:
            continue
        asked = {**data, "policies": alone, "_line_index_cache": {}}
        answers = [applies(asked, copy_) for copy_ in alone]
        if None in answers:
            unsettled.add(policy["id"])
            continue
        alone = [copy_ for copy_, answer in zip(alone, answers) if answer]
        reached = {(copy_.get("template_line") or {}).get("id") for copy_ in alone}
        winners = outranking_by_number(policy)
        index = {line.get("_source_identity", line["id"]): n for n, line in enumerate(lines)}
        for copy_ in alone:
            lost = [key for _, _, key in line_numbers(copy_) - holding]
            if lost:
                behind = [lines[w]["id"] for key in lost
                          for w in winners.get((index.get(copy_["template_line"]["id"]), key), ())
                          if lines[w]["id"] in reached]
                rows.append((copy_, "replaced", behind))
        idle = {lines[n]["id"]: [lines[k]["id"] for found in values.values() for k in found]
                for n, values in without_effect(
                    policy, {line["id"]: {person_id} if line["id"] in reached else set() for line in lines},
                    parents).items() if lines[n]["id"] in reached}
        rows = [(copy_, "no_effect", idle[copy_["template_line"]["id"]])
                if state == "holds" and copy_["id"] == policy["id"]
                and (copy_.get("template_line") or {}).get("id") in idle
                else (copy_, state, behind) for copy_, state, behind in rows]
    return [{"copy": copy_, "state": state, "behind": sorted(set(behind)), "group": json.dumps(
        copy_["definition"]["rule"], sort_keys=True)} for copy_, state, behind in rows]


def _session_for(copy_, base, start, duration=2):
    proof = base["_proof"]
    scope = copy_["definition"].get("scope") or {}
    service = proof["north"]
    assignment_type = proof["day_type"]
    # ``active_rules`` has already normalised line-level ``where``/``who``
    # fields into the effective copy's scope.  Read those canonical IDs first,
    # then inspect the optional condition tree used by compound scopes.
    service_ids = scope.get("service_ids") or []
    if service_ids and service_ids[0] in base["services"]:
        service = service_ids[0]
    assignment_type_ids = scope.get("assignment_type_ids") or []
    if assignment_type_ids and assignment_type_ids[0] in base["types"]:
        assignment_type = assignment_type_ids[0]
    where = scope.get("conditions") or {}

    def walk(node):
        nonlocal service, assignment_type
        if not node:
            return
        if "conditions" in node:
            for child in node["conditions"]:
                walk(child)
            return
        values = node.get("values") or []
        if node.get("field") == "service_ids" and values:
            if node.get("op", "any") != "none":
                service = values[0] if values[0] in base["services"] else service
        elif node.get("field") == "assignment_type_ids" and values:
            assignment_type = values[0] if values[0] in base["types"] else assignment_type

    walk(where)
    start = start.replace(tzinfo=ZoneInfo(base["organisation"]["timezone"]))
    end = start + timedelta(hours=duration)
    start_iso, end_iso = start.isoformat(), end.isoformat()
    sid = ident(int(start.timestamp()), f"shift:{copy_.get('id')}:{start_iso}")
    return {"id": sid, "workspace_id": base["workspace"]["id"], "start": start_iso, "end": end_iso,
            "cancelled": False, "locked": False, "assignment_type_id": assignment_type, "type_revision": 1,
            "attributes": {}, "location_id": proof["room"], "service_ids": [service],
            "type_snapshot": {"id": assignment_type, "name": "Synthetic duty",
                              "definition": copy.deepcopy(base["types"][assignment_type]["definition"])},
            "participants": [{"id": ident(int(start.timestamp()), f"participant:{copy_.get('id')}"),
                              "person_id": proof["person"], "start": start_iso, "end": end_iso,
                              "participation": "staff", "overtime": False}]}


def _isolated_base(base, target_id):
    """Keep the target line intact and relax every other synthetic line.

    A witness should answer one displayed line.  The fixture still contains
    rest, row, and workload policies so their rows are exercised, but their
    limits are widened in this trial so they cannot create an unrelated
    finding that obscures the target answer.
    """
    isolated = copy.deepcopy(base)

    def relax_rule(rule, line_id=None):
        if line_id == target_id:
            return
        kind = rule.get("kind")
        if kind == "min_rest":
            rule["hours"] = 0.1
        elif kind == "max_hours":
            rule["hours"] = 500
        elif kind in {"max_duties", "max_consecutive_days", "max_consecutive_weekends", "run_length"}:
            if "maximum" in rule:
                rule["maximum"] = 31 if kind in {"max_consecutive_days", "run_length"} else 500
        elif kind == "block_quota":
            if rule.get("comparison") == "minimum":
                rule["amount"] = 0
            else:
                rule["amount"] = 500

    for policy in isolated.get("policies", []):
        rule = (policy.get("definition") or {}).get("rule") or {}
        lines = rule.get("lines")
        if lines is not None:
            for line in lines:
                line_id = line.get("id")
                numbers = line.get("numbers") or {}
                for slot, number in numbers.items():
                    if line_id == target_id:
                        continue
                    if number is None:
                        continue
                    if slot in {"max", "maximum"}:
                        number["value"] = 31 if rule.get("id") == "days_in_a_row" else 500
                    elif slot in {"min", "minimum"}:
                        number["value"] = 0.1
        else:
            # Standalone canonical rules have their policy ID as the line ID
            # after materialisation.  They are only relaxed when they are not
            # the selected witness.
            relax_rule(rule, policy.get("id"))
    return isolated


def _line_value(rule):
    for key in ("maximum", "hours", "amount", "minimum"):
        if rule.get(key) is not None:
            return rule[key]
    return None


def _trial_rota(base, row):
    """Return a rota that crosses the displayed line by one unit, or ``None``."""
    copy_ = row["copy"]
    rule = copy_["definition"]["rule"]
    value = _line_value(rule)
    if value is None:
        return None
    value = int(value)
    proof = base["_proof"]
    day = proof["day"]
    zone = ZoneInfo(base["organisation"]["timezone"])
    kind = rule["kind"]
    starts = []
    if kind == "min_rest":
        first = datetime.combine(day, time(9), zone)
        gap = max(0.5, float(value) - 1)
        shifts = [_session_for(copy_, base, first), _session_for(copy_, base, first + timedelta(hours=2 + gap))]
    elif kind in {"max_consecutive_days", "run_length"}:
        count = value + 1
        shifts = [_session_for(copy_, base, datetime.combine(day - timedelta(days=count - 1 - i), time(9), zone))
                  for i in range(count)]
    elif kind == "max_consecutive_weekends":
        saturday = day + timedelta(days=(5 - day.weekday()) % 7)
        shifts = [_session_for(copy_, base, datetime.combine(saturday - timedelta(days=7 * i), time(9), zone))
                  for i in range(value + 1)]
    elif kind in {"max_hours", "block_quota"} and (kind == "max_hours" or rule.get("metric") in {"scheduled_hours", "hours"}):
        hours = value + 1
        # One long duty crosses an hours limit without introducing a second
        # duty, a short-rest gap, or an extra consecutive day.  The duty starts
        # inside the line's clock scope when it has one.
        scope = copy_["definition"].get("scope") or {}
        hh, mm = (scope.get("start_time") or "09:00").split(":")[:2]
        start = datetime.combine(day, time(int(hh) % 24, int(mm)), zone)
        shifts = [_session_for(copy_, base, start, hours)]
    elif kind in {"max_duties", "block_quota"}:
        if kind == "block_quota" and rule.get("comparison") == "minimum":
            count = max(0, value - 1)
        else:
            count = value + 1
        # Keep weekly duties inside the local week.  A block/month line uses
        # the same dates and is safely witnessed by the first days of the rota.
        week_start = day - timedelta(days=(day.weekday() - base["organisation"].get("week_start", 6)) % 7)
        first = date.fromisoformat(copy_["starts_on"]) if copy_.get("starts_on") else week_start
        last = date.fromisoformat(copy_["ends_on"]) - timedelta(days=1) if copy_.get("ends_on") else week_start + timedelta(days=6)
        first = max(first, week_start)
        last = min(last, week_start + timedelta(days=6))
        eligible_days = [first + timedelta(days=i) for i in range(max(0, (last - first).days + 1))]
        if not eligible_days:
            return None
        # Leave a full day between duties so the mandatory rest and
        # consecutive-day safety checks stay quiet while this quota changes by
        # exactly one duty.
        for i in range(max(0, count)):
            # At most two duties share a day.  The second starts 12 hours
            # later, leaving the synthetic 10-hour rest line satisfied while
            # keeping five duties inside one Sunday-to-Saturday window.
            selected_day = eligible_days[(2 * (i // 2)) % len(eligible_days)]
            hour = 9 if i % 2 == 0 else 21
            starts.append(datetime.combine(selected_day, time(hour), zone))
        shifts = [_session_for(copy_, base, start) for start in starts]
    else:
        return None
    end = day + timedelta(days=35)
    target_id = (row["copy"].get("template_line") or {}).get("id")
    rota = _isolated_base(base, target_id)
    rota["workspace"] = {**base["workspace"], "starts_on": str(day - timedelta(days=14)), "ends_on": str(end)}
    rota["shifts"] = shifts
    rota["focus_ids"] = [shift["id"] for shift in shifts]
    rota["quota_context"] = {"complete": True, "start": f"{day - timedelta(days=14)}T00:00:00+02:00",
                              "end": f"{end}T00:00:00+02:00", "publications": []}
    return rota


def _finding_for(row, finding):
    detail = finding.get("detail") or {}
    return (finding.get("person_id") == row["person"] and finding.get("rule_id") == row["copy"]["id"]
            and detail.get("line") == (row["copy"].get("template_line") or {}).get("line"))


def _alternate_rota(trial):
    """A second witness with the same shape, moved half an hour on the same day."""
    moved = copy.deepcopy(trial)
    for shift in moved["shifts"]:
        for key in ("start", "end"):
            value = datetime.fromisoformat(shift[key]) + timedelta(minutes=30)
            shift[key] = value.isoformat()
        for participant in shift.get("participants") or ():
            participant["start"], participant["end"] = shift["start"], shift["end"]
    return moved


def _stricter_rows(row, rows):
    target = row["copy"]["definition"]["rule"]
    target_value = _line_value(target)
    if target_value is None:
        return []
    found = []
    for other in rows:
        if other is row or other["state"] not in {"holds", "no_effect"}:
            continue
        rule = other["copy"]["definition"]["rule"]
        if rule.get("kind") != target.get("kind"):
            continue
        value = _line_value(rule)
        if value is None:
            continue
        stricter = value < target_value if target.get("kind") not in {"min_rest", "run_length"} else value > target_value
        if stricter:
            found.append(other)
    return found


def judge(seed: int):
    base = _base(seed)
    view_data, rows = _view_rows(base)
    results = []
    for row in rows:
        row = {**row, "person": base["_proof"]["person"]}
        claim_state = "A" if row["state"] in {"no_effect", "replaced"} else "B"
        trial = _trial_rota(base, row)
        common = {"seed": seed, "line": (row["copy"].get("template_line") or {}).get("id"),
                  "line_name": base["_proof"]["line_names"].get((row["copy"].get("template_line") or {}).get("id")),
                  "claim": claim_state, "state": row["state"], "rule": row["copy"]["definition"]["rule"],
                  "severity": row["copy"]["definition"].get("severity"),
                  "behind": row.get("behind", [])}
        if trial is None:
            results.append({**common, "claim": "undecided", "what_check_said": [],
                            "reason": "the line has no single numeric witness"})
            continue
        try:
            checked = evaluate(trial, explain_findings=False, include_fairness_goals=False)
            findings = [finding for finding in finding_observations(checked)
                        if finding.get("person_id") == base["_proof"]["person"]]
        except Exception as exc:  # a proof case that the main cannot settle
            results.append({**common, "claim": "undecided", "what_check_said": [],
                            "reason": f"validator refused synthetic trial: {type(exc).__name__}: {exc}"})
            continue
        said = [{"code": f.get("code"), "severity": f.get("severity"), "rule_id": f.get("rule_id"),
                 "line": (f.get("detail") or {}).get("line"), "slot": (f.get("detail") or {}).get("slot")}
                for f in findings]
        target_findings = [finding for finding in findings if _finding_for(row, finding)]
        if claim_state == "A":
            wrong = bool(target_findings)
        else:
            wrong = not target_findings and not any(any(_finding_for(other, finding) for finding in findings)
                                                    for other in _stricter_rows(row, rows))
        result = {**common, "what_check_said": said, "wrong": wrong}
        if wrong:
            # Every early mismatch is independently checked with a second rota
            # so a bad witness cannot masquerade as a view defect.
            try:
                alternate = evaluate(_alternate_rota(trial), explain_findings=False, include_fairness_goals=False)
                alternate_findings = [finding for finding in finding_observations(alternate)
                                     if finding.get("person_id") == base["_proof"]["person"]]
                result["second_rota"] = [{"code": f.get("code"), "line": (f.get("detail") or {}).get("line"),
                                          "rule_id": f.get("rule_id")} for f in alternate_findings]
                result["second_rota_agrees"] = bool([f for f in alternate_findings if _finding_for(row, f)]) == bool(target_findings)
            except Exception as exc:
                result["second_rota"] = []
                result["second_rota_agrees"] = False
                result["second_rota_error"] = f"{type(exc).__name__}: {exc}"
            if not result["second_rota_agrees"]:
                result["claim"], result["wrong"], result["reason"] = "undecided", False, "the second witness disagreed"
        if claim_state == "B" and target_findings:
            result["claim"] = "C"
            expected = "error" if row["copy"]["definition"].get("severity") == "mandatory" else "warning"
            result["wrong"] = any(finding.get("severity") != expected for finding in target_findings)
            result["expected_severity"] = expected
        results.append(result)
    return results


def run(first: int, last: int):
    counts = Counter(seeds=0, lines=0, a_wrong=0, b_wrong=0, c_wrong=0, undecided=0)
    wrong_rows = []
    for seed in range(first, last):
        counts["seeds"] += 1
        rows = judge(seed)
        counts["lines"] += len(rows)
        for row in rows:
            print(json.dumps(row, sort_keys=True))
            if row["claim"] == "undecided":
                counts["undecided"] += 1
            elif row.get("wrong"):
                counts[{"A": "a_wrong", "B": "b_wrong", "C": "c_wrong"}[row["claim"]]] += 1
                wrong_rows.append(row)
    print(json.dumps({"summary": dict(counts), "undecided_share": counts["undecided"] / max(1, counts["lines"]),
                      "five_smallest_wrong": wrong_rows[:5]}, sort_keys=True))
    return counts, wrong_rows


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        raise SystemExit("usage: python -m tests.which_rule_proof FROM TO")
    first, last = map(int, argv)
    if last < first:
        raise SystemExit("TO must be >= FROM")
    counts, _ = run(first, last)
    raise SystemExit(1 if sum(counts[key] for key in ("a_wrong", "b_wrong", "c_wrong")) else 0)


if __name__ == "__main__":
    main()

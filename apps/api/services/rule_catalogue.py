"""The rule catalogue: rules in force moved into catalogue rules, with the proof."""
from .workspace_access import shared_clause, shared_scope
from packages.domain.conditions import effective_severity, is_universal_scope, scope_applies, scope_has_duty_witness
import json
import copy
import hashlib
from bisect import bisect_left
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from datetime import date, timedelta
from threading import Event, RLock
from types import SimpleNamespace as Line
from typing import NamedTuple
from uuid import UUID
from weakref import ref
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, literal, select, tuple_
from sqlalchemy.orm import defer, load_only
from sqlalchemy.sql.elements import BindParameter
from sqlalchemy.sql.visitors import replacement_traverse

from packages.contracts import schemas as s
from packages.domain import rule_catalogue_migration as migration
from packages.domain.rule_serialization import stored_definition
from packages.domain.input_manifest import digest
from apps.api import models as m
from apps.api.auth import can_read_rules, require_catalogue_read, require_permission, require_role
from apps.api.errors import Problem, require
from apps.api.serialization import record
from .policies import create_policy, grouping_proof, policies_with_status
from .catalogue_version import catalogue_state, older_form_refusal
from apps.api.settings import Settings
from . import independence, rule_numbers


_catalogue_cache = OrderedDict()
_catalogue_building = {}
_catalogue_cache_lock = RLock()
_baseline_catalogue_cache = OrderedDict()

MIGRATED = "Rule catalogue: rules as lines"


def _cache_database(db):
    """Key process-local data by engine without keeping disposed engines alive."""
    return ref(db.get_bind().engine) if db is not None else None


class RulesCapture(NamedTuple):
    workspace_id: str
    baseline_id: str
    captured_at: str | None
    policies: list[dict]
    inputs: dict


def migration_inputs(db, actor, *, rota_only=True, proposal=None, activating=(), unreadable=None):
    """The department's active and proposed rules, the rules that must stay as they are (`rota_only`: a rule of one rota
    too), and the first weekday. `proposal`: read them as if it were not there; `activating`: as if these were approved.
    `unreadable`: a list that takes the rules whose stored settings do not read, instead of failing on them."""
    department = db.get(m.Department, actor.department_id)
    week_start = db.get(m.Organisation, department.organisation_id).week_start
    rows = [{**record(p), **({"status": "active"} if p.id in activating else {})}
            for p in policies_with_status(db, actor, "active", "proposed") if proposal is None or p.id != proposal.id]
    if unreadable is not None:
        from packages.domain.rule_family import readable
        unreadable += [row for row in rows if not readable(row)]
        damaged = {row["id"] for row in unreadable}
        rows = [row for row in rows if row["id"] not in damaged]
    from .scoring_defaults import seeded_rows
    rows = seeded_rows(db, rows)
    exceptions = set(db.scalars(select(m.PolicyException.policy_id).where(
        m.PolicyException.department_id == actor.department_id,
        m.PolicyException.status.in_(['proposed', 'approved']),
        m.PolicyException.ends_on > independence.today(db, actor.department_id))))
    # A rota's stored check can be megabytes; only its own rule changes are read here.
    rotas = db.execute(select(m.Workspace.rule_adjustments, m.Workspace.target_overrides).where(
        shared_clause(), m.Workspace.department_id == actor.department_id, m.Workspace.archived_at.is_(None))).all()
    adjusted = {r["policy_id"] for w in rotas for r in w.rule_adjustments or []}
    targets = {r["policy_id"] for w in rotas for r in w.target_overrides or []}
    return rows, migration.held_reasons(rows, exceptions, adjusted, targets, rota_only=rota_only), week_start


def migration_plan(db, actor):
    """What moving the rules in force into the catalogue proposes, and what stays as it is (a preview)."""
    require_role(actor, "coordinator", "admin", "approver", "auditor")
    rows, held, week_start = migration_inputs(db, actor)
    proposals, report = migration.plan(rows, held, week_start, actor.department_id)
    active = sum(p["status"] == "active" and p["kind"] != "catalogue" for p in rows)
    return {"proposals": [{**x, "lines": len(x["payload"]["definition"]["rule"]["lines"])} for x in proposals], "report": report,
            "active": active, "moving": sum(len(x["rule_ids"]) for x in proposals), "kept": len(report)}


def migration_proof(db, actor, plan, model=True, solve=False):
    """The grouping proof over every rota being planned (findings, quota rows, scheduler inputs and, with `model`, the
    CP-SAT model); with `solve`, a deterministic CP-SAT solve and greedy generation give the same assignments. The
    migration must keep the findings, quota, score and model identical."""
    groups = [{"rule_ids": x["rule_ids"] + ([x["replaces_id"]] if x["replaces_id"] else []), "payload": x["payload"]} for x in plan["proposals"]]
    proof = grouping_proof(db, actor, groups, model=model, score_may_move=False)
    if solve and groups:
        _solve_proof(db, actor, groups, proof)
    return proof


def _solve_proof(db, actor, groups, proof):
    import copy
    from packages.domain import cp_sat, generation
    from apps.api.snapshots import domain_snapshot
    made = [{**g["payload"], "id": f"00000000-0000-4000-8000-{n:012d}", "status": "active", "active": True, "revision": 1,
             "kind": g["payload"]["definition"]["rule"]["kind"], "department_id": actor.department_id} for n, g in enumerate(groups)]
    old = {i for g in groups for i in g["rule_ids"]}
    retire = [{**record(p), "status": "retired", "active": False} for p in db.scalars(select(m.Policy).where(m.Policy.id.in_(list(old) or [""])))]
    for r in proof["rotas"]:
        w = db.get(m.Workspace, r["workspace_id"])
        before = domain_snapshot(db, w, mandatory_rules=False)
        after = domain_snapshot(db, w, policy_overrides=retire + made, mandatory_rules=False)
        solve = lambda d, **o: cp_sat.generate(copy.deepcopy(d), 10, 1, deterministic=True, **o)  # noqa: E731
        solved = [solve(d) for d in (before, after)]
        r["cp_sat_status"] = solved[0].get("status")
        r["cp_sat_equal"] = _result(solved[0]) == _result(solved[1])
        if r["cp_sat_status"] not in SCHEDULED:
            # No schedule to compare: compare the run that fills what can be filled (open places allowed) instead.
            solved = [solve(d, diagnostic_proposal=True) for d in (before, after)]
            r["fill_status"] = solved[0].get("status")
            r["cp_sat_equal"] = r["cp_sat_equal"] and _result(solved[0]) == _result(solved[1])
        r["cp_sat_assignments"] = len(_result(solved[0])[1])
        greedy = [generation.generate(copy.deepcopy(d), 90, deterministic=True) for d in (before, after)]
        r["greedy_status"], r["greedy_assignments"] = greedy[0].get("status"), len(_result(greedy[0])[1])
        r["greedy_equal"] = _greedy_same(greedy)
        r["greedy_not_applied"] = greedy[0].get('not_applied')
        # The rota scheduled again from empty (what is not locked): a whole schedule decided under each set of rules.
        empty = [_emptied(d) for d in (before, after)]
        refilled = [solve(d, diagnostic_proposal=True) for d in empty]
        r["refill_status"], r["refill_assignments"] = refilled[0].get("status"), len(_result(refilled[0])[1])
        r["refill_equal"] = _result(refilled[0]) == _result(refilled[1])
        greedy = [generation.generate(copy.deepcopy(d), 90, deterministic=True) for d in empty]
        r["refill_greedy_status"], r["refill_greedy_assignments"] = greedy[0].get("status"), len(_result(greedy[0])[1])
        r["refill_greedy_equal"] = _greedy_same(greedy)
        r["refill_greedy_not_applied"] = greedy[0].get('not_applied')
    proof["identical"] = proof["identical"] and all(r[k] is not False for r in proof["rotas"]
                                                    for k in ("cp_sat_equal", "greedy_equal", "refill_equal", "refill_greedy_equal"))


def _emptied(data):
    import copy
    out = copy.deepcopy(data)
    for s in out["shifts"]:
        if not s.get("locked"):
            s["participants"] = []
    return out


def _greedy_same(runs):
    """Greedy generation stops at a wall-clock limit: a run cut short decides by time, so it is not compared (None)."""
    if any(x.get("status") == "unknown_time_limit" for x in runs):
        return None
    return _result(runs[0]) == _result(runs[1])


SCHEDULED = {"candidate_feasible", "candidate_with_gaps"}


def _result(run):
    """A scheduling run as what it decides: its status and every (session, person) it adds or removes."""
    def people(items):
        return sorted((x["shift_id"], (x.get("participant") or x).get("person_id"), str((x.get("participant") or x).get("start"))) for x in items or [])
    return run.get("status"), people(run.get("additions")) + [("removed", *p) for p in people(run.get("removals"))]


# These native entries have independent lines. They never translate a legacy entry or take over its identity.
NATIVE_LINE_ENTRIES = frozenset({'spread_evenly', 'allocation_order', 'absence_closure'})


def _mixed_registry(legacy, native, rows, native_ids):
    # An active or pending legacy entry retains its own editor and approval diff.
    occupied = {rule['id'] for row in rows if row['status'] in ('active', 'proposed')
                and (rule := row['definition']['rule'])['kind'] == 'catalogue'
                and rule.get('catalogue_version', 1) == 1}
    # If the last native rule retired mid-review, keep the pending proposal visible for withdrawal.
    waiting = {rule['id'] for row in rows if row['status'] == 'proposed'
               and (rule := row['definition']['rule']).get('catalogue_version') == 2}
    entries = {entry['id']: entry for entry in legacy}
    entries.update((entry['id'], entry) for entry in native
                   if entry['id'] not in occupied and (entry['id'] in native_ids and entry['id'] in entries
                       or entry['id'] in NATIVE_LINE_ENTRIES and (native_ids or entry['id'] in waiting)))
    return entries.values()


def catalogue_version(db, actor, catalogue_id, status):
    """Read the current lifecycle state, including earlier transitions in this batch."""
    return next((p for p in policies_with_status(db, actor, status)
                 if p.kind == "catalogue" and p.definition["rule"]["id"] == catalogue_id), None)


def waiting_proposal(db, actor, catalogue_id):
    """A proposed version of this catalogue rule waiting for approval (at most one)."""
    return catalogue_version(db, actor, catalogue_id, "proposed")


def migrate_to_catalogue(db, actor, command):
    """Propose the catalogue rules the migration plan makes (all, or the chosen entries). Nothing applies until an
    independent approver activates each one; activating retires the rules it takes over, retiring it brings them back."""
    if command.payload.get("version") == 2:
        from . import rule_catalogue_v2
        return rule_catalogue_v2.propose(db, actor, command)
    require_role(actor, "coordinator", "admin")
    value = s.RuleMigrationInput.model_validate(command.payload)
    rows, held, week_start = migration_inputs(db, actor)
    proposals, report = migration.plan(rows, held, week_start, actor.department_id)
    chosen = [x for x in proposals if not value.catalogue_ids or x["catalogue_id"] in value.catalogue_ids]
    require(not set(value.catalogue_ids) - {x["catalogue_id"] for x in proposals}, "GROUP_CHANGED",
            "These rules no longer move into the catalogue the same way; preview again", 409)
    waiting = any(p["kind"] == "catalogue" and p["status"] == "proposed" for p in rows)
    require(chosen, "PROPOSAL_WAITING" if waiting else "NOTHING_TO_MOVE",
            "Catalogue rules are already waiting for approval; approve or decline them first" if waiting
            else "Nothing more moves into the catalogue now", 409, {"report": report})
    created = []
    for x in chosen:
        require(waiting_proposal(db, actor, x["catalogue_id"]) is None, "PROPOSAL_WAITING",
                f"A change to {x['payload']['name']} is already waiting for approval", 409)
        payload = {**x["payload"], "source": f"{MIGRATED} ({len(x['rule_ids'])}): {value.reason}"[:500]}
        created.append(create_policy(db, actor, type("Command", (), {"payload": payload}), catalogue=True)["record"])
    moved = sum(len(x["rule_ids"]) for x in chosen)
    return {"records": created, "report": report,
            "message": f"{len(created)} catalogue rule{'s' if len(created) != 1 else ''} proposed in place of {moved} rules. "
                       "The rules keep applying until an approver activates each one; retiring it brings them back."}


# The catalogue page and its proposals ------------------------------------------------

def _rows(db, actor, data, *, with_versions=True):
    from .scoring_defaults import seeded_rows
    from .policies import pending_transition_approvals, policy_versions, reads_retired_policies
    # Retired versions connect converted source bindings to their current replacement. Without a binding or fact
    # source reference no reader uses them, and a long edit history would otherwise dominate this read.
    query = select(m.Policy).where(m.Policy.department_id == actor.department_id,
        *([] if can_read_rules(actor) else [m.Policy.status != 'proposed']),
        *([] if reads_retired_policies(data) else [m.Policy.status != 'retired']))
    stored_policies = list(db.scalars(query))
    stored_by_id = {policy.id: policy for policy in stored_policies}
    rows = [record(p) for p in stored_policies]
    rows = seeded_rows(db, rows)
    for row in rows:
        rule = row["definition"]["rule"]
        if rule.get("id") == "overtime_offers" and rule['kind'] == 'catalogue' and row['status'] in ('active', 'proposed'):
            effective = s.CatalogueRule.model_validate(rule, context={"historical": True})
            row["definition"] = {**row["definition"], "rule": {**rule, "lines": [
                {**line, "settings": value.model_dump(mode="json")["settings"]}
                for line, value in zip(rule["lines"], effective.lines)]}}
    if not with_versions:
        return rows
    current = {row['id']: row for row in policy_versions(db, actor, [row for row in rows if row['status'] in ('active', 'proposed')])}
    pending = pending_transition_approvals(
        db, actor, [stored_by_id[row['id']] for row in rows if row['status'] == 'active' and row['id'] in current])
    for row in rows:
        if row['status'] == 'active' and row['id'] in current:
            current[row['id']] = {**current[row['id']], 'pending_approval': pending.get(row['id'])}
    return [{**current.get(row['id'], row), 'safety': s.safety_rule(row['definition'])} for row in rows]


def _in_force_inputs(db, actor, day, *, for_reach=True):
    """Build the one evaluator context used by both catalogue projections and counts.

    ``_in_force`` first binds scheduling facts, then expands tag-backed selectors before
    applying local-day bounds.  The count path uses that exact minimal context; the full
    catalogue adds people data only after the shared in-force result for reach/attention.
    """
    if for_reach:
        from .policies import people_data
        return people_data(db, actor, day)
    department, organisation = db.execute(select(m.Department, m.Organisation).join(
        m.Organisation, m.Organisation.id == m.Department.organisation_id).where(
            m.Department.id == actor.department_id)).one()
    from apps.api.snapshots import scheduling_inputs, tag_data
    from packages.domain.time import local_midnight
    data = {'organisation': {'timezone': organisation.timezone, 'week_start': organisation.week_start},
            'tags': tag_data(db, [department.id]),
            **scheduling_inputs(db, [department.id])}
    zone = organisation.timezone
    return data, local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)


def in_force_dependency_stamp(day, timezone, input_revision, versions):
    """The count projection's exact invalidation inputs, from the catalogue versions map.

    The shared input builder consumes policy rows, scheduling-input families and tags;
    those source families advance the organisation input revision.  The policy, tag and
    tag-member fragments are the direct rows represented in the catalogue versions map.
    Workspaces and acknowledgements are deliberately absent because the in-force path
    never reads them.
    """
    return ('rules-in-force-v3', str(day), timezone, input_revision,
            tuple((kind, versions.get(kind)) for kind in ('policies', 'tags', 'tag_members')))


def _in_force(data, rows, a, b):
    """The department policies whose checker copies are in force on this read's day."""
    from packages.domain.conditions import active_rules, with_tags
    from packages.domain.rule_lines import bound_policies, read_quality_for
    from packages.domain.validation import within_dates
    from apps.api.snapshots import DomainSnapshot
    read_quality = read_quality_for(data)
    data = DomainSnapshot(data, read_quality=read_quality)
    policies = bound_policies([row for row in rows if not row['definition'].get('workspace_id')], data,
                              read_quality=read_quality)
    data['policies'] = policies
    data['_catalogue_v2_materialized'] = True
    data = with_tags(data)
    ids = {row['id'] for row in active_rules(data) if within_dates(row, a, b, data['organisation']['timezone'])}
    return data, [{**row, 'safety': s.safety_rule(row['definition'])} for row in policies if row['id'] in ids]


def work_limits(db, actor, day):
    """Who has a mandatory rest or hours limit from this day on; None where it could not be counted. The people are read
    only when the rules alone leave it open."""
    from packages.domain.conditions import active_rules
    from packages.domain.work_limits import ALWAYS, WorkLimits, attempted
    from .policies import people_data
    with shared_scope(db, actor):
        data, a, b = _in_force_inputs(db, actor, day, for_reach=False)
        data, _ = _in_force(data, _rows(db, actor, data, with_versions=False), a, b)
        exceptions = [record(row) for row in db.scalars(select(m.PolicyException).where(
            m.PolicyException.department_id == actor.department_id, m.PolicyException.status == 'approved', m.PolicyException.ends_on > day))]
        limits = attempted(lambda: WorkLimits({**data, 'policies': active_rules(data), 'exceptions': exceptions}, actor.department_id, day))
        if limits is None or not limits.needs_people:
            return limits and limits.result()
        people = people_data(db, actor, day, last=ALWAYS)[0]
        return attempted(lambda: limits.read(people))


def _reach_scope_needs_duty_witness(scope):
    """Whether a scope can change with a synthetic duty context.

    Ordinary people/rank/programme/tag and clinic/location selectors are
    person-side reach. Capability and dated duty predicates need the existing
    coherent witness check because a person may hold a capability only at one
    clinic or on part of the window.
    """
    if scope.get('capability_ids'):
        return True
    pending = [scope.get('conditions')]
    while pending:
        node = pending.pop()
        if not node:
            continue
        if 'conditions' in node:
            pending.extend(node.get('conditions') or ())
            continue
        if node.get('field') in {'capability_ids', 'date', 'date_set_ids'}:
            return True
    return False


def _reach(data, rows, a, b, *, include_held=True, strength_copies=None, only=None):
    """Per catalogue line, on [a, b) clipped to that line's own dates: (the people it would hold for alone, the people
    it holds for once more specific lines take theirs). Each distinct people side is asked once per span between the
    date boundaries of the lines sharing it, so overlapping dated lines share answers; a line naming people asks only
    them. Reach holds at some moment, so the union over spans is the answer over the line's whole dates. `only`: the
    rules asked about, by id; the others still decide what a line gives way to."""
    import json
    from bisect import bisect_left
    from packages.domain.quotas import MAX_SUBJECT_CONTEXTS
    from packages.domain.rule_lines import _earlier, _later, bound_policies, expand, scope_of
    from packages.domain.rule_map import person_side_scope, scope_and_sources
    from packages.domain.time import dated_span
    from packages.domain.validation import index_person_rows, named_people
    rows = bound_policies(rows, {**data, '_catalogue_v2_materialized': True})
    context_budget = [MAX_SUBJECT_CONTEXTS]
    data = {**data, 'policies': rows, '_person_rows': index_person_rows(data), '_person_dates_cache': {},
            '_line_index_cache': {}, '_quota_subject_context_budget': context_budget}
    zone, asked, would, held = data["organisation"]["timezone"], {}, {}, {}
    questions, steps, cuts, lines_seen, people_asked, sides = [], [], {}, set(), {}, {}

    def ask(scope, dated):
        """Record one question; every side's date boundaries are known before any is answered."""
        lo, hi = dated_span(dated, a, b, zone)
        # ``scope_of`` is the canonical who/where representation.  The cache
        # belongs to this read only: a later rules change must recompute from
        # its new stamp, never reuse a process-wide answer.
        key = (json.dumps(scope, sort_keys=True, default=str, separators=(",", ":")), dated['department_id'])
        if dated.get('active', True) and lo < hi:
            cuts.setdefault(key, set()).update((lo, hi))
            questions.append((key, scope, dated['department_id'], lo, hi))
        else:
            questions.append(None)
        return len(questions) - 1

    def side(key, scope):
        """What stays the same on every span: whom the scope can match, whether a duty must bear it out, whether it is for all."""
        if key not in sides:
            named = named_people(scope)
            witness = any(_reach_scope_needs_duty_witness(item) for item in scope_and_sources(data, scope, rows))
            sides[key] = set(data["people"]) if named is None else named & set(data["people"]), witness, not witness and is_universal_scope(scope)
        return sides[key]

    def segment(key, scope, department_id, lo, hi):
        if (key, lo, hi) not in asked:
            candidates, witness, everyone = side(key, scope)
            if everyone:
                asked[key, lo, hi] = candidates
            elif witness:
                asked[key, lo, hi] = {pid for pid in candidates
                                      if scope_has_duty_witness(data, scope, pid, lo, hi, department_id, budget=context_budget)}
            else:
                if key not in people_asked:
                    who = person_side_scope(scope)
                    who_key = json.dumps(who, sort_keys=True, default=str, separators=(",", ":"))
                    people_asked[key] = people_asked.setdefault(who_key, (who, {}))
                who, answers = people_asked[key]
                if (lo, hi) not in answers:
                    answers[lo, hi] = {pid for pid in candidates if scope_applies(data, who, pid, None, lo, hi)}
                asked[key, lo, hi] = answers[lo, hi]
        return asked[key, lo, hi]

    def people(question):
        if question is None:
            return set()
        key, scope, department_id, lo, hi = question
        bounds = cuts[key]
        found = set()
        for n in range(bisect_left(bounds, lo), bisect_left(bounds, hi)):
            found |= segment(key, scope, department_id, bounds[n], bounds[n + 1])
        return found

    staffing_kinds = {'team_lead_requirement', 'minimum_cover', 'handover_overlap'}
    asked_ids = only and {line['id'] for row in rows if row['id'] in only for line in row['definition']['rule'].get('lines') or []}
    for row in rows:
        if only is not None and row['id'] not in only and not any(
                line['id'] in asked_ids for line in row['definition']['rule'].get('lines') or []):
            continue
        copies = expand(row, outrank=False)
        if strength_copies is not None and row['id'] in strength_copies:
            strength_copies[row['id']] = _strength_copies(row, copies)
        for c in copies:
            line = c["template_line"]["id"]
            lines_seen.add(line)
            copy_rule = c["definition"]["rule"]
            staffing = copy_rule if copy_rule.get("kind") in staffing_kinds else None
            steps.append(('would', line, ask(c["definition"]["scope"], c), staffing))
        lines = row["definition"]["rule"].get("lines") or []
        for line in lines:  # a line of explicit Nones writes no copy: who it names, on its dates
            if line["id"] not in lines_seen:
                lines_seen.add(line["id"])
                steps.append(('would_none', line["id"], ask(scope_of(line), {
                    "starts_on": _later(row.get("starts_on"), line.get("starts_on")),
                    "ends_on": _earlier(row.get("ends_on"), line.get("ends_on")),
                    "department_id": row['department_id']}), None))
        if not include_held:
            continue
        # One person can keep the default in one clinic and a more specific line in another. Ask the canonical
        # winning copies, including split numbers, rather than subtracting whole people across duty contexts.
        numeric = set()
        for copy in expand(row):
            line = copy['template_line']['id']
            numeric.add(line)
            copy_rule = copy["definition"]["rule"]
            staffing = copy_rule if copy_rule.get("kind") in staffing_kinds else None
            steps.append(('held', line, ask(copy['definition']['scope'], copy), staffing))
        for line in lines:
            if line['id'] not in numeric:
                steps.append(('held_none', line['id'], None, None))  # authored None-only lines still have reach
    cuts = {key: sorted(bounds) for key, bounds in cuts.items()}
    # Reach is a person-side projection, but staffing lines also have factual
    # duty-side admission boundaries.  Apply the same pool boundary used by
    # lead validation and the solver before returning preview answers.
    from packages.domain.leadership import catalogue_staffing_pool
    staffing_would, staffing_held = {}, {}
    for step, line, n, staffing_rule in steps:
        if step == 'would':
            matched = people(questions[n])
            if staffing_rule is not None:
                question = questions[n]
                if matched and question is not None:
                    _, copy_scope, _, lo, hi = question
                    matched = catalogue_staffing_pool(data, matched, copy_scope, lo, hi, rule=staffing_rule)
                staffing_would[line] = staffing_would.get(line, set()) | matched
            would[line] = would.get(line, set()) | matched
        elif step == 'would_none':
            would[line] = people(questions[n])
        elif step == 'held':
            matched = people(questions[n])
            if staffing_rule is not None:
                question = questions[n]
                if matched and question is not None:
                    _, copy_scope, _, lo, hi = question
                    matched = catalogue_staffing_pool(data, matched, copy_scope, lo, hi, rule=staffing_rule)
                staffing_held[line] = staffing_held.get(line, set()) | matched
            held.setdefault(line, set()).update(matched)
        else:
            held[line] = would.get(line, set())
    for line_id, bounded in staffing_would.items():
        would[line_id] = bounded
    for line_id, bounded in staffing_held.items():
        held[line_id] = bounded
    return would, held


def _project_strengths(db, actor, data, by_policy, a, b, *, people_bounds=None, include_changes=False):
    """Resolve each copy on the read day or its effective start (and future change dates when requested)."""
    from packages.domain.conditions import INHERITED_LEVEL, has_session_lines, selector_dependencies
    from packages.domain.quotas import MAX_SUBJECT_CONTEXTS
    from packages.domain.rule_lines import _earlier, _later
    from packages.domain.time import local_midnight
    from packages.domain.validation import index_person_rows
    from .people import period_records
    from .policies import people_data

    zone = data['organisation']['timezone']
    first = a.astimezone(ZoneInfo(zone)).date()
    people_first, people_last = (bound.astimezone(ZoneInfo(zone)).date() for bound in (people_bounds or (a, b)))
    fact_first, fact_last = people_first, people_last
    reload_people = False
    dated = {}
    slot_cuts = {policy_id: {} for policy_id in by_policy} if include_changes else None
    for policy_id, copies in by_policy.items():
        dated[policy_id] = on_days = []
        for copy in copies:
            definition = copy['definition']
            rule = definition['rule']
            quota = rule['kind'] == 'block_quota'
            start = _later(copy.get('starts_on'), rule.get('starts_on') if quota else None)
            end = _earlier(copy.get('ends_on'), rule.get('ends_on') if quota else None)
            if not copy.get('active', True) or (start and end and str(start) >= str(end)):
                continue
            day = first
            if start and (str(first) < str(start) or end and str(end) <= str(first)):
                day = date.fromisoformat(str(start))
            on_days.append((copy, day))
            if not has_session_lines(definition['scope'].get('conditions'), {INHERITED_LEVEL}):
                continue
            reload_people = reload_people or not people_first <= day < people_last
            fact_first, fact_last = min(fact_first, day), max(fact_last, day + timedelta(days=1))
            if quota and rule.get('ends_on'):
                q_start, q_end = date.fromisoformat(rule['starts_on']), date.fromisoformat(rule['ends_on'])
                if (q_end - q_start).days <= s.BLOCK_QUOTA_MAX_DAYS:
                    fact_first, fact_last = min(fact_first, q_start), max(fact_last, q_end)
            if include_changes and (end is None or str(end) > str(first)):
                _, inherited_pairs = selector_dependencies(copies, definition['scope'].get('conditions'))
                sources_map = copy.get('_catalogue_sources') or {}
                line_id = copy['template_line']['id']
                for source_ref, num_key in inherited_pairs:
                    inherit_info = (sources_map.get(source_ref) or {}).get('inherit', {}).get(num_key)
                    if not inherit_info:
                        continue
                    for ref_key in inherit_info.get('sources') or ():
                        broader_src = sources_map.get(ref_key) or {}
                        for bound_field in ('starts_on', 'ends_on'):
                            raw_bound = broader_src.get(bound_field)
                            if not raw_bound:
                                continue
                            cut = date.fromisoformat(str(raw_bound))
                            if cut > day and (end is None or str(cut) < str(end)):
                                slot_cuts[policy_id].setdefault((line_id, num_key), set()).add(cut)
                                reload_people = reload_people or not people_first <= cut < people_last
                                fact_first, fact_last = min(fact_first, cut), max(fact_last, cut + timedelta(days=1))
    if reload_people:
        data = people_data(db, actor, fact_first, last=fact_last)[0]
    elif (fact_first, fact_last) != (people_first, people_last):
        data = {**data, **period_records(db, actor.department_id, fact_first, fact_last)}
    wider_people = reload_people or (people_last - people_first).days > 1
    data = {**data, '_person_rows': index_person_rows(data), '_person_dates_cache': {}, '_condition_contexts': {}}
    fact_bounds = local_midnight(fact_first, zone), local_midnight(fact_last, zone)
    budget = [MAX_SUBJECT_CONTEXTS]
    if not include_changes:
        return {policy_id: _applied_strengths(data, copies, budget, fact_bounds=fact_bounds, wider_people=wider_people)
                for policy_id, copies in dated.items()}
    applied, changes = {}, {}
    for policy_id, copies in dated.items():
        cuts = {slot: sorted(days) for slot, days in slot_cuts[policy_id].items()}
        applied[policy_id], changes[policy_id] = _applied_strengths(
            data, copies, budget, fact_bounds=fact_bounds, wider_people=wider_people, future_cuts=cuts)
    return applied, changes


def _strength_projection(db, actor, data, by_policy, a, b, *, people_bounds=None):
    """Resolve each copy on the read day or its effective start, with one shared context budget."""
    return _project_strengths(db, actor, data, by_policy, a, b, people_bounds=people_bounds, include_changes=False)


def _strength_projection_with_changes(db, actor, data, by_policy, a, b, *, people_bounds=None):
    """Resolve each copy on the read day (or its effective start) and any future dates where inherited strength changes."""
    return _project_strengths(db, actor, data, by_policy, a, b, people_bounds=people_bounds, include_changes=True)


def _applied_strengths(data, dated, budget, *, fact_bounds, wider_people, future_cuts=None):
    """Levels of each source slot where its line matches, before any other line replaces its number."""
    from packages.domain.conditions import (ScopeContextLimit, SubjectContextBudgetExhausted, choice_scopes, has_session_lines,
                                            selector_sources)
    from packages.domain.rule_lines import LEVELS
    from packages.domain.time import local_midnight
    from packages.domain.validation import named_people, person_active_for_interval, person_rows, valid_dates

    zone = data['organisation']['timezone']
    slots = {}
    for row, day in dated:
        definition, template = row['definition'], row['template_line']
        level = 'mandatory' if definition['severity'] == 'mandatory' else definition['strength']
        for key in template['slot'].split('+'):
            slots.setdefault((template['id'], key), {}).setdefault(level, []).append((row, day))

    # Selector sources in the expanded copies are indexed once for this policy.
    copies = [row for row, _ in dated]
    cache = {}
    context = {**data, 'policies': copies, '_line_index_cache': cache, '_quota_subject_context_budget': budget}

    def witnessed(row, day):
        scope = row['definition']['scope']
        sources = selector_sources(copies, scope.get('conditions'), cache)
        if not sources:
            return True
        a, b = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
        named = named_people(scope)
        candidates = context['people'] if named is None else named & context['people'].keys()
        if not candidates:
            return False
        rule = row['definition']['rule']
        if rule['kind'] == 'block_quota' and (not rule.get('ends_on')
                or local_midnight(date.fromisoformat(rule['starts_on']), zone) < fact_bounds[0]
                or local_midnight(date.fromisoformat(rule['ends_on']), zone) > fact_bounds[1]):
            raise ScopeContextLimit('This strength needs a complete quota fact window')
        scopes = [scope, *(source['definition']['scope'] for source in sources)]
        if any(has_session_lines(item.get('conditions'), {'usual_assignee_ids', 'roles'}) for item in scopes):
            raise ScopeContextLimit('This strength needs duty or role facts outside the catalogue')
        use_duty = any(_reach_scope_needs_duty_witness(item) for item in scopes)
        choices = choice_scopes(context, scope)
        for person in candidates:
            if budget[0] <= 0:
                raise SubjectContextBudgetExhausted('The catalogue strength context budget is exhausted')
            budget[0] -= 1
            if wider_people and (not person_active_for_interval(context, person, a, b) or not any(
                    m['department_id'] == row['department_id'] and valid_dates(m, a, b, zone)
                    for m in person_rows(context, 'memberships', person))):
                continue
            if use_duty:
                if any(scope_has_duty_witness(context, one, person, a, b, row['department_id'], budget=budget) for one in choices):
                    return True
            elif scope_applies(context, scope, person, None, a, b):
                return True
        return False

    result = {}
    changes = {}
    for (line_id, key), choices in slots.items():
        candidates = [level for level in LEVELS if level in choices]
        try:
            levels = [level for level in candidates if any(witnessed(*item) for item in choices[level])]
        except SubjectContextBudgetExhausted:
            levels = candidates
        except ScopeContextLimit:
            levels = None
        initial = candidates if levels == [] else levels
        result.setdefault(line_id, {})[key] = initial
        cuts = future_cuts.get((line_id, key)) if future_cuts else None
        if not cuts:
            continue
        previous = initial
        transitions = []
        for cut in cuts:
            try:
                at_cut = [level for level in candidates if any(witnessed(row, cut) for row, _ in choices[level])]
            except SubjectContextBudgetExhausted:
                at_cut = candidates
            except ScopeContextLimit:
                at_cut = None
            resolved = candidates if at_cut == [] else at_cut
            if resolved != previous:
                transitions.append({'from': cut.isoformat(), 'levels': resolved})
                previous = resolved
        if transitions:
            changes.setdefault(line_id, {})[key] = transitions
    return (result, changes) if future_cuts is not None else result


def _tagged(data, rows):
    """Catalogue rows as every check reads them: the tags their lines name read as their members (a #tag who is a
    group, never a person)."""
    from packages.domain.conditions import with_tags
    preview = {k: v for k, v in data.items() if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}
    return with_tags({**preview, "policies": rows})["policies"]


def _display_copies(data, rows):
    """Expand the editable catalogue lines, preserving their source bindings and line IDs."""
    return {row['id']: _strength_copies(row) for row in _tagged(data, rows)}


def _strength_copies(row, copies=None):
    """The copies whose strengths a page shows. "No limit" writes none, though its strength decides whom it frees: one that
    takes its strength from above stands in with a number, which nothing here reads. Where a rule takes no such number the
    page shows that line as before."""
    from packages.domain.rule_lines import expand
    definition = row['definition']
    lines = definition['rule'].get('lines') or []

    def shown(key, number):
        unset = key != 'apply' and number.get('value') is None and number.get('level', 'mandatory') is None
        return {**number, 'value': 1} if unset else number
    filled = [{**line, 'numbers': {key: shown(key, number) for key, number in (line.get('numbers') or {}).items()}} for line in lines]
    if filled != lines:
        try:
            stood_in = expand({**row, 'definition': {**definition, 'rule': {**definition['rule'], 'lines': filled}}}, outrank=False)
        except ValueError:
            pass
        else:  # the strength is read as that of "No limit", at each duty, not as the one of a number in its window
            own = {line['id']: line.get('numbers') or {} for line in lines}
            sources = {key: {**source, 'numbers': own.get(source['id'], source['numbers'])}
                       for found in stood_in[:1] for key, source in found['_catalogue_sources'].items()}
            return [{**found, '_catalogue_sources': sources} for found in stood_in]
    return expand(row, outrank=False) if copies is None else copies


def _both(row, would, *, same=None, include_safety=False):
    """[(k, n, people)]: lines that both apply to people today."""
    from packages.domain.rule_lines import both_apply
    lines = row["definition"]["rule"].get("lines") or []
    pairs = both_apply(row, same=same, include_safety=include_safety)
    found = ((k, n, len(would.get(lines[k]["id"], set()) & would.get(lines[n]["id"], set()))) for k, n in pairs)
    return [x for x in found if x[2]]


def _joined_spans(spans):
    out = []
    for x, y in sorted(spans):
        if out and x <= out[-1][1]:
            if y > out[-1][1]:
                out[-1] = (out[-1][0], y)
        elif x < y:
            out.append((x, y))
    return tuple(out)


def _meet_spans(xs, ys):
    out, i, j = [], 0, 0
    while i < len(xs) and j < len(ys):
        lo = xs[i][0] if xs[i][0] >= ys[j][0] else ys[j][0]
        hi = xs[i][1] if xs[i][1] <= ys[j][1] else ys[j][1]
        if lo < hi:
            out.append((lo, hi))
        if xs[i][1] <= ys[j][1]:
            i += 1
        else:
            j += 1
    return tuple(out)


def _first_meet(xs, ys):
    """Earliest instant where two sorted disjoint span tuples overlap, or None."""
    i = j = 0
    while i < len(xs) and j < len(ys):
        lo = xs[i][0] if xs[i][0] >= ys[j][0] else ys[j][0]
        hi = xs[i][1] if xs[i][1] <= ys[j][1] else ys[j][1]
        if lo < hi:
            return lo
        if xs[i][1] <= ys[j][1]:
            i += 1
        else:
            j += 1
    return None


def _both_in_time(db, actor, row, today, near, *, same=None):
    """[(k, n, people, first_day)]: equal-tier pairs that hold for the same person at the same moment.

    Evaluates each candidate pair over its overlapping dates (or from today across all planned changes when
    open-ended), intersecting each person's matched spans so someone who switches groups is never counted, and
    returns the earliest day on which any person is under both lines.
    """
    from packages.domain.conditions import ScopeContextLimit, change_points, scope_has_duty_witness, scope_segments
    from packages.domain.quotas import MAX_SUBJECT_CONTEXTS
    from packages.domain.rule_lines import _earlier, _later, both_apply, bound_policies, expand, when
    from packages.domain.rule_map import scope_and_sources
    from packages.domain.time import local_midnight
    from packages.domain.validation import index_person_rows, named_people, person_active_end, person_rows

    pairs = both_apply(row, same=same)
    if not pairs:
        return []
    rule = row['definition']['rule']
    lines = rule.get('lines') or []
    line_spans = [when(rule, line) for line in lines]
    policy_end = row.get('ends_on')

    def as_date(value):
        return None if value is None else value if isinstance(value, date) else date.fromisoformat(str(value))

    pair_windows = {}
    for k, n in pairs:
        s1, e1 = line_spans[k]
        s2, e2 = line_spans[n]
        raw_start = as_date(_later(s1, s2))
        raw_end = as_date(_earlier(_earlier(e1, e2), policy_end))
        if raw_end is not None and raw_end <= today:
            win_start = raw_start if raw_start is not None else raw_end - timedelta(days=1)
            win_end = raw_end
        else:
            win_start = max(today, raw_start) if raw_start is not None else today
            win_end = raw_end
        if win_end is None or win_start < win_end:
            pair_windows[(k, n)] = (win_start, win_end)
    if not pair_windows:
        return []

    need_first = min(ws for ws, _ in pair_windows.values())
    has_open = any(we is None for _, we in pair_windows.values())
    need_last = None if has_open else max(we for _, we in pair_windows.values())
    zone = near['data']['organisation']['timezone']
    near_last = near['b'].astimezone(ZoneInfo(zone)).date()
    if not has_open and near['first'] <= need_first and need_last <= near_last:
        data = near['data']
    elif has_open:
        data, _, _, _ = _people_from_now_on(db, actor, min(near['first'], need_first), near)
    else:
        from .policies import people_period
        data, _, _ = people_period(db, actor, need_first, need_last)
    data = {k: v for k, v in data.items() if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}

    rows = bound_policies([row], {**data, '_catalogue_v2_materialized': True})
    [bound_row] = rows
    budget = [MAX_SUBJECT_CONTEXTS]
    view = {**data, 'policies': rows, '_person_rows': index_person_rows(data), '_person_dates_cache': {},
            '_line_index_cache': {}, '_quota_subject_context_budget': budget}
    zone = view['organisation']['timezone']
    tz = ZoneInfo(zone)
    department_id = bound_row['department_id']
    all_people = set(view['people'])

    open_hi = None
    if has_open:
        a_min = local_midnight(need_first, zone)
        far = local_midnight(date(9999, 1, 1), zone)
        latest = max(local_midnight(ws, zone) for ws, we in pair_windows.values() if we is None)
        for pid in all_people:
            pts = change_points(view, pid, a_min, far)
            if pts[-1] > latest:
                latest = pts[-1]
            person = view['people'][pid]
            if not person.get('active', True) and person.get('inactive_from'):
                cut = local_midnight(person['inactive_from'], zone)
                if a_min < cut < far and cut > latest:
                    latest = cut
        open_hi = local_midnight(latest.astimezone(tz).date() + timedelta(days=1), zone)

    involved = {idx for pair in pair_windows for idx in pair}
    copies_by_line = {}
    for c in expand(bound_row, outrank=False):
        idx = c['template_line']['line']
        if idx not in involved or not c.get('active', True):
            continue
        scope = c['definition']['scope']
        key = json.dumps(scope, sort_keys=True, default=str, separators=(',', ':'))
        copies_by_line.setdefault(idx, {})[key] = scope

    field_indexes = {}

    def people_with(field, values):
        if field not in field_indexes:
            index = {}
            if field == 'category_ids':
                for r in view.get('memberships') or ():
                    if r.get('category_id'):
                        index.setdefault(r['category_id'], set()).add(r['person_id'])
            elif field == 'programme_ids':
                for r in view.get('programme_memberships') or ():
                    if r.get('programme_id'):
                        index.setdefault(r['programme_id'], set()).add(r['person_id'])
            elif field == 'rotation_type_ids':
                for r in view.get('rotations') or ():
                    if r.get('rotation_type_id'):
                        index.setdefault(r['rotation_type_id'], set()).add(r['person_id'])
            elif field == 'cohort_ids':
                for r in view.get('rotations') or ():
                    if r.get('cohort_id'):
                        index.setdefault(r['cohort_id'], set()).add(r['person_id'])
            elif field == 'eligible_service_ids':
                for r in view.get('eligibilities') or ():
                    if r.get('service_id'):
                        index.setdefault(r['service_id'], set()).add(r['person_id'])
            elif field == 'tags':
                for pid, person in view['people'].items():
                    for tag in person.get('tags') or ():
                        index.setdefault(str(tag).lower(), set()).add(pid)
            field_indexes[field] = index
        index = field_indexes[field]
        matched = set()
        for value in values:
            key = str(value).lower() if field == 'tags' else value
            matched |= index.get(key, set())
        return matched

    indexable_fields = frozenset({'category_ids', 'programme_ids', 'rotation_type_ids', 'cohort_ids', 'eligible_service_ids', 'tags'})
    scope_meta = {}

    def meta_of(key, scope):
        if key not in scope_meta:
            named = named_people(scope)
            cand = all_people if named is None else named & all_people
            witness = any(_reach_scope_needs_duty_witness(item) for item in scope_and_sources(view, scope, rows))
            universal = not witness and is_universal_scope(scope)
            if not witness and not universal:
                for flat_field, target_field in (('category_ids', 'category_ids'), ('category_id', 'category_ids'),
                                                 ('programme_id', 'programme_ids'), ('rotation_type_id', 'rotation_type_ids')):
                    val = scope.get(flat_field)
                    if val:
                        vals = val if isinstance(val, (list, tuple, set)) else (val,)
                        cand = cand & people_with(target_field, vals)
                tree = scope.get('conditions')
                if tree and (tree.get('match') or 'all') == 'all':
                    for cond in tree.get('conditions') or ():
                        if 'conditions' in cond:
                            continue
                        field = cond.get('field')
                        op = cond.get('op') or 'any'
                        if field not in indexable_fields or op not in ('any', 'is'):
                            continue
                        if cond.get('values'):
                            vals = cond['values']
                        elif cond.get('value') is not None and not isinstance(cond['value'], dict):
                            vals = (cond['value'],)
                        else:
                            continue
                        if any(isinstance(v, dict) or str(v).startswith(('tag:', '#', '@')) for v in vals):
                            continue
                        cand = cand & people_with(field, vals)
            scope_meta[key] = (cand, witness, universal)
        return scope_meta[key]

    belongs_cache = {}

    def belongs(pid, lo, hi):
        cache_key = (pid, lo, hi)
        if cache_key not in belongs_cache:
            end = person_active_end(view['people'][pid], hi, zone)
            if end is None or end <= lo:
                belongs_cache[cache_key] = ()
            else:
                out = []
                for r in person_rows(view, 'memberships', pid):
                    if r.get('active', True) and r['department_id'] == department_id:
                        s_pt = max(lo, local_midnight(str(r['starts_on']), zone))
                        e_pt = min(end, local_midnight(str(r['ends_on']), zone)) if r.get('ends_on') else end
                        if s_pt < e_pt:
                            out.append((s_pt, e_pt))
                belongs_cache[cache_key] = _joined_spans(out)
        return belongs_cache[cache_key]

    interval_cache = {}

    def scope_matched(key, scope, pid, lo, hi):
        cache_key = (key, pid, lo, hi)
        if cache_key not in interval_cache:
            cand, witness, universal = meta_of(key, scope)
            if pid not in cand:
                interval_cache[cache_key] = ()
            elif universal:
                interval_cache[cache_key] = ((lo, hi),)
            else:
                spans = list(scope_segments(view, scope, pid, None, lo, hi))
                if witness:
                    pts = sorted({lo, hi, *(pt for span in spans for pt in span[:2]), *change_points(view, pid, lo, hi)})
                    interval_cache[cache_key] = _joined_spans(
                        [(x, y) for x, y in zip(pts, pts[1:])
                         if scope_has_duty_witness(view, scope, pid, x, y, department_id, budget=budget)]
                    )
                else:
                    interval_cache[cache_key] = _joined_spans([(x, y) for x, y, matched in spans if matched])
        return interval_cache[cache_key]

    def line_matched(idx, pid, lo, hi):
        scopes = copies_by_line.get(idx)
        if not scopes:
            return ()
        if len(scopes) == 1:
            [(key, scope)] = scopes.items()
            return scope_matched(key, scope, pid, lo, hi)
        found = []
        for key, scope in scopes.items():
            found.extend(scope_matched(key, scope, pid, lo, hi))
        return _joined_spans(found)

    line_cands = {
        idx: set().union(*(meta_of(key, scope)[0] for key, scope in scopes.items())) if scopes else set()
        for idx, scopes in copies_by_line.items()
    }

    result = []
    for k, n in pairs:
        window = pair_windows.get((k, n))
        if window is None:
            continue
        win_start, win_end = window
        lo = local_midnight(win_start, zone)
        hi = open_hi if win_end is None else local_midnight(win_end, zone)
        if lo >= hi:
            continue
        candidates = line_cands.get(k, set()) & line_cands.get(n, set())
        if not candidates:
            continue
        clashing = 0
        earliest = None
        try:
            for pid in candidates:
                active = belongs(pid, lo, hi)
                if not active:
                    continue
                first_spans = _meet_spans(line_matched(k, pid, lo, hi), active)
                if not first_spans:
                    continue
                second_spans = line_matched(n, pid, lo, hi)
                if not second_spans:
                    continue
                hit = _first_meet(first_spans, second_spans)
                if hit is not None:
                    clashing += 1
                    if earliest is None or hit < earliest:
                        earliest = hit
        except ScopeContextLimit:
            shared = near['would'].get(lines[k]['id'], set()) & near['would'].get(lines[n]['id'], set())
            if shared:
                result.append((k, n, len(shared), win_start))
            continue
        if clashing:
            result.append((k, n, clashing, earliest.astimezone(tz).date()))
    return result


def explained_conflicts(data, *, starts_on=None, ends_on=None, rule_ids=None):
    """Project the existing catalogue overlap/reach proof into Why conflicts.

    The overlap pairs and person reach come from the same helpers as the Rules
    catalogue.  Session reach is a bounded read over the already acquired
    session projection, so the client never infers it from line ids.
    """
    from datetime import date
    import uuid
    from packages.domain.conditions import people_by_duty
    from packages.domain.rule_conflicts import cannot_be_met, session_meets
    from packages.domain.rule_lines import catalogue_display_policies, scope_of
    from packages.domain.time import local_midnight
    from packages.domain.validation import named_people, within_dates

    data = {**data, 'policies': catalogue_display_policies(data.get('policies') or [], data)}
    workspace = data.get('workspace') or {}
    zone = data['organisation']['timezone']
    first = starts_on or date.fromisoformat(str(workspace['starts_on']))
    last = ends_on or date.fromisoformat(str(workspace['ends_on']))
    a, b = local_midnight(first, zone), local_midnight(last, zone)
    rows = [row for row in data.get('policies') or ()
            if (rule_ids is None or row['id'] in rule_ids)
            and (not workspace.get('department_id') or row.get('department_id') == workspace['department_id'])
            and row.get('status') == 'active' and row.get('active', True)
            and row.get('definition', {}).get('rule', {}).get('kind') == 'catalogue'
            and row.get('definition', {}).get('rule', {}).get('lines')]
    if not rows:
        return []
    tagged = _tagged(data, rows)
    would, _ = _reach(data, tagged, a, b, include_held=False)
    focus = set(data.get('focus_ids') or ())
    shifts = [shift for shift in data.get('shifts') or () if (not focus or shift['id'] in focus)
              and not shift.get('cancelled') and within_dates(shift, a, b, zone)]
    data = {**data, '_person_dates_cache': {}, '_scope_interval_cache': {}}  # This read's own, shared by its lines.
    everyone = set(data.get('people') or ())
    conflicts = []
    for row in sorted(tagged, key=lambda item: item['id']):
        lines = row['definition']['rule'].get('lines') or []
        reached = {}  # line position: the people it applies to, per counted session
        for left, right, _ in _both(row, would, include_safety=True):
            for n in (left, right):
                if n not in reached:
                    scope = scope_of(lines[n])
                    named = named_people(scope)  # a line that names people is asked of nobody else
                    read = people_by_duty(data, scope, everyone if named is None else everyone & named, a, b)
                    reached[n] = [read(shift) for shift in shifts]
            first_line, second_line = lines[left], lines[right]
            line_ids = [first_line['id'], second_line['id']]
            line_refs = [left + 1, right + 1]
            sessions = sum(not one.isdisjoint(other) for one, other in zip(reached[left], reached[right]))
            conflict_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                         'fmuc:why-conflict:' + ':'.join([row['id'], *line_ids])))
            conflicts.append({
                'conflict_id': conflict_id,
                'sentence': f"{row.get('name') or 'This rule'} has overlapping lines that apply together.",
                'line_ids': line_ids,
                'rule_ids': [row['id'], row['id']],
                'line_refs': line_refs,
                'reach': {'sessions_count': sessions},
            })
        for found in cannot_be_met(row, data, first):
            mins = [m['line'] for m in found['needs']] if 'needs' in found else [found['line']]
            maxs = [other['line'] for other in found['others']]
            at = [*mins, *maxs]
            line_ids = [lines[n]['id'] for n in at]
            conflicts.append({
                'conflict_id': str(uuid.uuid5(uuid.NAMESPACE_URL, 'cannot-be-met:' + ':'.join([row['id'], *line_ids]))),
                'kind': 'cannot_be_met',
                'sentence': f"{row.get('name') or 'This rule'}: {found['message'][0].lower()}{found['message'][1:]}.",
                'line_ids': line_ids, 'rule_ids': [row['id'], row['id']], 'line_refs': [n + 1 for n in at],
                'reach': {'sessions_count': sum(any(session_meets(row, (*mins, n), data, shift) for n in maxs) for shift in shifts)},
            })
    return conflicts


def _question_group_key(label):
    from packages.contracts.rule_catalogue import QUESTION_GROUPS
    return next((key for key, value in QUESTION_GROUPS.items() if value == label), label)


def _question_groups():
    from packages.contracts.rule_catalogue import QUESTION_GROUPS, QUESTION_GROUP_ORDER
    return [{'key': next(key for key, value in QUESTION_GROUPS.items() if value == label),
             'letter': label[:1], 'label': label[2:].strip(), 'order': order}
            for order, label in enumerate(QUESTION_GROUP_ORDER)]


def _people_table(data, explained, actor, lo, hi, *, captured=False):
    """Build the D-group table from the same server-authored explainer cells; missing children inherit."""
    from packages.domain.validation import exception_for

    workload = [row for row in explained
                if not row.get('unexplained')
                and _question_group_key(row['question_group']) in {'workload_person', 'workload_group'}]
    if not workload:
        return None
    originals = {p['id']: p for p in data.get('policies') or ()}
    memberships = [row for row in data.get('memberships') or ()
                   if row.get('department_id') == data.get('workspace', {}).get('department_id')]
    rank_ids = sorted(ident for ident, row in data.get('categories', {}).items()
                      if row.get('department_id') == data.get('workspace', {}).get('department_id'))
    people = sorted(data.get('people') or {}, key=lambda pid: (data['people'][pid].get('display_name', '').casefold(), pid))
    by_person = {}
    for membership in memberships:
        by_person.setdefault(membership['person_id'], []).append(membership)

    def actions(rule_id, line_id, safety, *, exception=False):
        if captured:
            return []
        can_adjust = bool(actor and (actor.permits('coordinator') or actor.permits('admin')))
        result = [{'action': 'open_rule', 'label': 'Open rule', 'enabled': True, 'line_id': line_id}]
        if safety:
            result.append({'action': 'rota_stricter', 'label': 'Adjust stricter for this rota',
                           'enabled': can_adjust, 'disabled_reason': None if can_adjust else 'Requires coordinator access',
                           'line_id': line_id})
        else:
            result.extend([
                {'action': 'rota_adjust', 'label': 'Adjust for this rota', 'enabled': can_adjust,
                 'disabled_reason': None if can_adjust else 'Requires coordinator access', 'line_id': line_id},
                {'action': 'propose_default', 'label': 'Make department default', 'enabled': can_adjust,
                 'disabled_reason': None if can_adjust else 'Requires coordinator access', 'line_id': line_id},
            ])
        return result

    def line_scope(line):
        from packages.domain.rule_lines import scope_of
        return scope_of(line)

    sentence_by_line = {}
    safety_by_rule = {rule['rule_id']: bool(rule.get('safety')) for rule in workload}
    for rule in workload:
        for sentence in rule.get('sentences') or ():
            for line_id in sentence.get('source_line_ids') or ():
                sentence_by_line[(rule['rule_id'], line_id)] = sentence

    def column_for(rule, sentence, line):
        from packages.domain.rule_lines import measure
        scope = line_scope(line)
        measured = measure((originals.get(rule['rule_id']) or {}).get('definition', {}).get('rule', {}), line, block=True)
        quota = measured.get('block_quota') or measured.get('max_duties') or measured.get('max_hours') or {}
        overtime = quota.get('overtime')
        where = sentence.get('where') or 'All clinics and duties'
        qualified = bool(sentence.get('qualified'))
        signature = json.dumps([where, overtime, quota.get('window_alignment'), quota.get('window_days'),
                                scope.get('assignment_type_ids') or scope.get('assignment_type_id')],
                               sort_keys=True, default=str)
        key = f"{rule['rule_id']}:{hashlib.sha256(signature.encode()).hexdigest()[:12]}"
        if not qualified:
            return rule['rule_id'], rule.get('title') or rule['summary_sentence'] or rule['question_group']
        parts = []
        if where != 'All clinics and duties':
            parts.append(where)
        if overtime == 'only':
            parts.append('overtime')
        elif overtime == 'exclude':
            parts.append('non-overtime')
        label = ' '.join(parts) or rule.get('title') or rule['question_group']
        if quota.get('window_alignment') == 'calendar_month':
            label += ' per month'
        elif quota.get('window_alignment') == 'calendar_week':
            label += ' per week'
        return key, label

    columns = []
    column_values = {}
    from packages.domain.rule_lines import specificity_rank
    for rule in workload:
        policy = originals.get(rule['rule_id']) or {}
        lines = policy.get('definition', {}).get('rule', {}).get('lines') or []
        for line in lines:
            sentence = sentence_by_line.get((rule['rule_id'], line['id']))
            if sentence is None:
                continue
            key, label = column_for(rule, sentence, line)
            column = column_values.setdefault(key, {'label': label, 'rule_ids': [], 'values': {}})
            if rule['rule_id'] not in column['rule_ids']:
                column['rule_ids'].append(rule['rule_id'])
            scope = line_scope(line)
            # Keep catalogue display precedence identical to the resolver.  The
            # canonical specificity rank includes every supported audience predicate
            # and strict same-tier logical subsets (e.g. Rank ∧ Rotation > Rank).
            specificity = (specificity_rank(line), line.get('id', ''))
            column['values'][line['id']] = (specificity, sentence, line, rule['rule_id'])
            if key not in columns:
                columns.append(key)

    scope_answers = {}

    def cell_for(key, person_id=None, rank_id=None):
        column = column_values[key]
        if not captured and person_id and data['exceptions']:
            exception = next((matched for rule_id in column['rule_ids'] if rule_id in originals
                              and (matched := exception_for(data, originals[rule_id], person_id, lo, hi))), None)
            if exception:
                rule_id = exception['policy_id']
                return {'display': 'Approved exception', 'cell': 'Approved exception', 'short': None,
                        'qualified': True, 'rule_id': rule_id, 'line_id': None,
                        'exception_id': exception['id'], 'kind': 'exception',
                        'actions': actions(rule_id, None, safety_by_rule.get(rule_id, False), exception=True)}
        candidates = []
        # Candidate eligibility must use the same complete scope resolver as the
        # checker.  Looking only at the two flattened selectors makes a line for
        # a programme, rotation, cohort, capability, tag or other person fact
        # look like an everyone line when it has no person/category field.
        def applies(scope, pid, rid, line_id):
            cache_key = (line_id, pid, rid)
            if cache_key in scope_answers:
                return scope_answers[cache_key]
            if pid is None:
                # A rank/everyone cell is shared.  It is eligible only when the
                # complete resolver says the line applies to every person in
                # that row, so no person-dependent predicate can leak into it.
                people_to_check = [candidate for candidate in people
                                   if rid is None or any(membership.get('category_id') == rid
                                                         for membership in by_person.get(candidate, ()))]
                if not people_to_check:
                    scope_answers[cache_key] = False
                    return False
            else:
                people_to_check = [pid]
            for candidate_person in people_to_check:
                # A person-only scope can be answered without a duty.  Where
                # predicates additionally need a duty witness, ask every duty
                # in the displayed day so the full resolver decides.
                if not (scope_applies(data, scope, candidate_person, None, lo, hi)
                        or any(scope_applies(data, scope, candidate_person, shift, lo, hi)
                               for shift in data.get('shifts') or ())):
                    scope_answers[cache_key] = False
                    return False
            scope_answers[cache_key] = True
            return True

        for specificity, sentence, line, rule_id in column['values'].values():
            scope = line_scope(line)
            if applies(scope, person_id, rank_id, (rule_id, line['id'])):
                candidates.append((specificity, sentence, line, rule_id))
        if not candidates:
            return None
        _, sentence, line, rule_id = max(candidates, key=lambda item: (item[0], item[2].get('id', '')))
        cell = sentence.get('cell') or sentence.get('number') or sentence.get('text')
        short = sentence.get('short')
        exception = None
        if captured and person_id and data['exceptions']:
            exception = exception_for(data, originals[rule_id], person_id, lo, hi)
        if exception:
            # Approval on the selected day does not establish coverage of a workload counting window.
            last_day = date.fromisoformat(exception['ends_on']) - timedelta(days=1)
            approval = f"Approved exception {exception['starts_on']} through {last_day}"
            cell = f'{cell} · {approval}'
            short = f'{short} · {approval}' if short else None
        return {'display': cell, 'cell': cell, 'short': short,
                'qualified': bool(sentence.get('qualified')), 'rule_id': rule_id, 'line_id': line['id'],
                'exception_id': exception['id'] if exception else None, 'kind': 'line',
                'actions': actions(rule_id, line['id'], safety_by_rule.get(rule_id, False))}

    everyone_id = 'everyone'
    full = {everyone_id: {key: cell_for(key) for key in columns}}
    rows = [{'kind': 'everyone', 'id': everyone_id, 'display': 'Everyone', 'rank_id': None, 'parent': None,
             'cells': {key: value for key, value in full[everyone_id].items() if value}}]
    used = set(key for key, value in full[everyone_id].items() if value)
    for rank_id in rank_ids:
        rank = data['categories'][rank_id]
        values = {key: cell_for(key, rank_id=rank_id) for key in columns}
        parent = full[everyone_id]
        cells = {key: value for key, value in values.items() if value and value != parent.get(key)}
        full[rank_id] = values
        used.update(key for key, value in values.items() if value)
        rows.append({'kind': 'rank', 'id': rank_id, 'display': rank.get('name') or rank.get('short_code') or rank_id,
                     'rank_id': rank_id, 'parent': everyone_id, 'cells': cells})
        for person_id in sorted((pid for pid in people if any(membership.get('category_id') == rank_id
                                                               for membership in by_person.get(pid, ()))),
                                key=lambda pid: (data['people'][pid].get('display_name', '').casefold(), pid)):
            person_values = {key: cell_for(key, person_id=person_id, rank_id=rank_id) for key in columns}
            person_parent = full[rank_id]
            person_cells = {key: value for key, value in person_values.items()
                            if value and value != person_parent.get(key)}
            if not person_cells:
                continue
            used.update(key for key, value in person_values.items() if value)
            full[person_id] = person_values
            person = data['people'][person_id]
            rows.append({'kind': 'person', 'id': person_id, 'display': person.get('display_name') or person_id,
                         'rank_id': rank_id, 'parent': rank_id, 'cells': person_cells})
    columns_out = [{'key': key, 'label': column_values[key]['label'], 'rule_ids': column_values[key]['rule_ids']}
                   for key in columns if key in used]
    return {'columns': columns_out, 'rows': rows}


def department_rules_explained(db, actor, day, *, workspace_id=None, baseline_id=None, rule_ids=None):
    """Common department-wide Why projection; no rota status is fabricated."""
    from datetime import timedelta
    from packages.domain.rule_explainer import explain_rules, rule_set_fingerprint
    from packages.domain.validation import index_person_rows
    from packages.domain.time import local_midnight
    from apps.api.snapshots import shift_records
    from .policies import people_period
    from .scoring_defaults import seeded_rows
    from apps.api.serialization import record

    capture = rules_source(db, actor, workspace_id, baseline_id=baseline_id) if workspace_id is not None else None
    data, _, _ = people_period(db, actor, day, day + timedelta(days=1))
    if capture is None:
        policies = seeded_rows(db, [record(row) for row in db.scalars(select(m.Policy).where(
            m.Policy.department_id == actor.department_id, m.Policy.status == 'active'))])
        policies = [row for row in policies if row.get('active', True)
                    and not row.get('definition', {}).get('workspace_id')]
        exceptions = [record(row) for row in db.scalars(select(m.PolicyException).where(
            m.PolicyException.department_id == actor.department_id, m.PolicyException.status == 'approved'))]
    else:
        policies = capture.policies
        data.update(capture.inputs)
        exceptions = capture.inputs['exceptions']
    department = db.get(m.Department, actor.department_id)
    org = db.get(m.Organisation, department.organisation_id)
    lo, hi = local_midnight(day, org.timezone), local_midnight(day + timedelta(days=1), org.timezone)
    shifts = shift_records(db, db.scalars(select(m.Shift).join(m.Workspace, m.Workspace.id == m.Shift.workspace_id).where(
        m.Workspace.department_id == actor.department_id, m.Workspace.archived_at.is_(None),
        m.Shift.start < hi, m.Shift.end > lo).order_by(m.Shift.start, m.Shift.id)))
    data = {**data, 'policies': policies, 'exceptions': exceptions,
            'shifts': shifts, 'focus_ids': [row['id'] for row in shifts],
            'workspace': {'id': None, 'department_id': actor.department_id,
                          'starts_on': day.isoformat(), 'ends_on': (day + timedelta(days=1)).isoformat(),
                          'status': None}, 'department': record(department)}
    from packages.domain.conditions import with_tags
    source = ({'kind': 'snapshot', 'workspace_id': capture.workspace_id, 'baseline_id': capture.baseline_id}
              if capture is not None else {'kind': 'live'})
    with _captured_projection() if capture is not None else nullcontext():
        data = with_tags(data, explain=True)
        data['_person_rows'] = index_person_rows(data)
        explained = explain_rules(data, rota=False)['rules']
        people_table = None
        selected = None
        if rule_ids is None:
            people_table = _people_table(data, explained, actor, lo, hi, captured=capture is not None)
        else:
            requested = set(rule_ids)
            explained = [rule for rule in explained if rule['rule_id'] in requested]
            selected = {rule['rule_id'] for rule in explained}
        conflicts = explained_conflicts(data, starts_on=day, ends_on=day + timedelta(days=1), rule_ids=selected)
        revisions = {policy['id']: policy['revision'] for policy in data['policies']}
        rules = [{'rule_id': rule['rule_id'], 'revision': revisions[rule['rule_id']],
                  'catalogue_id': rule.get('catalogue_id'), 'question_group': _question_group_key(rule['question_group']),
                  'safety': rule['safety'], 'level': rule['level'],
                  'summary_sentence': rule['summary_sentence'] or (rule['sentences'][0]['text'] if rule['sentences'] else ''),
                  'summary_short': rule.get('summary_short') or rule['summary_sentence'] or (rule['sentences'][0]['text'] if rule['sentences'] else ''),
                  'unexplained': bool(rule.get('unexplained')),
                  'line_ids': rule.get('line_ids') or []} for rule in explained]
        fingerprint, person_exception_count, exception_ids = rule_set_fingerprint(source, day, rules, data=data)
        require(all(len(ids) <= s.DEPARTMENT_EXPLAINED_EXCEPTION_ID_LIMIT for ids in exception_ids.values()),
                'RULE_EXCEPTION_LIMIT', 'A rule has too many approved person exceptions to show for this date.', 409)
        for rule in rules:
            rule['person_exception_ids'] = exception_ids.get(rule['rule_id'], [])
    return {'at': day, 'status': None, 'groups': _question_groups(), 'rules': rules,
            'conflicts': conflicts, 'people_table': people_table, 'fingerprint': fingerprint,
            'person_exception_count': person_exception_count}


def _people_from_now_on(db, actor, first, near):
    """`people_period` from this day without an end, and whether nothing in it is new beside `near`: the same read from the same
    day up to an earlier end. Only dated records can be new then, so the rest is not read twice."""
    from packages.domain.time import local_midnight
    from .people import period_records
    from .policies import people_period
    far = date(9999, 1, 1)
    if near is not None and near['first'] == first:
        records = period_records(db, actor.department_id, first, far)
        known = {row['person_id'] for row in near['data']['memberships']}
        if all(row['person_id'] in known for row in records['memberships']):  # whoever joins later is not in `near`
            return ({**near['data'], **records}, near['a'], local_midnight(far, near['data']['organisation']['timezone']),
                    all(rows == near['data'][name] for name, rows in records.items()))
    return *people_period(db, actor, first, far), False


def _meeting(rows):
    """meets(n, start, end): whether any of `rows` [(first, last, line)] but line n itself has dates that meet these."""
    rows = sorted(rows)
    firsts, latest, best = [first for first, _, _ in rows], [], []
    for _, last, k in rows:  # the two that end last of those begun so far: one of them is not line n
        best = sorted([*best, (last, k)], reverse=True)[:2]
        latest.append(best)

    def meets(n, start, end):
        begun = bisect_left(firsts, end)
        return begun > 0 and any(k != n and last > start for last, k in latest[begun - 1])
    return meets


def _maybe_covered(row, near, winners, today):
    """The lines that `without_effect` could say are covered: all but those the check's own answers rule out, so that the usual rule, a
    line for everyone and one for each person with a number of their own, needs no second read of the people. Ruled out are a line that
    takes a number from a broader one, and one that reaches somebody no other line on its days could ever match."""
    from packages.domain.rule_lines import when
    from packages.domain.time import local_midnight
    from packages.domain.validation import named_people
    rule = row['definition']['rule']
    lines, wins = rule['lines'], {w for found in winners.values() for w in found}
    left = [n for n in range(len(lines)) if n not in wins]
    if not left:
        return left
    # As text, which orders dates as they are; a line without one is open on that side.
    spans = [(str(start or ''), str(end or '9999-12-31')) for start, end in (when(rule, line) for line in lines)]
    starts, ends = {start for start, _ in spans if start}, {end for _, end in spans if end != '9999-12-31'}
    # Who is reached in the days already read is reached on every day too, while those days lie within them (`_on_every_day`).
    last = near['a'] + timedelta(days=1)
    if ends:
        last = max(last, local_midnight(date.fromisoformat(max(ends)), near['data']['organisation']['timezone']))
    if str(near['first']) != min([str(today), *starts]) or near['b'] > last:
        return left
    anybody, by_person = [], {}
    for k, line in enumerate(lines):
        named = named_people({'conditions': line.get('who')})
        for rows in [anybody] if named is None else [by_person.setdefault(person, []) for person in named]:
            rows.append((*spans[k], k))
    anybody, by_person = _meeting(anybody), {person: _meeting(rows) for person, rows in by_person.items()}

    def possible(n):
        return anybody(n, *spans[n]) or all(person in by_person and by_person[person](n, *spans[n]) for person in near['would'].get(lines[n]['id'], ()))
    return [n for n in left if possible(n)]


def _on_every_day(db, actor, row, today, near=None):
    """For the hint that a line is covered, and for nothing else: (the people each line reaches on some day from today, or from
    its own first day before that, those whose groups stay the same all that time), with every change that is planned today. The
    other checks read a day or the dates of the lines: a rank that ends next month is not in that.
    `near`: what the check read and answered for this same row, {data, first, a, b, would}: not asked again where it is the same."""
    from packages.domain.conditions import ScopeContextLimit
    from packages.domain.rule_lines import when
    from packages.domain.rule_no_effect import last_change, settled
    from packages.domain.time import local_midnight
    rule = row['definition']['rule']
    spans = [when(rule, line) for line in rule['lines']]
    first = min([today, *(date.fromisoformat(str(start)) for start, _ in spans if start)])
    data, a, far, same = _people_from_now_on(db, actor, first, near)
    data = {k: v for k, v in data.items() if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}
    ends, zone = [date.fromisoformat(str(end)) for _, end in spans if end], data['organisation']['timezone']
    b = max(last_change(data, a, far), *(local_midnight(day, zone) for day in (today, first, *ends))) + timedelta(days=1)
    if len(ends) == len(spans):  # after the last of them nothing holds
        b = min(b, max(local_midnight(max(ends), zone), a + timedelta(days=1)))
    try:
        would = near['would'] if same and b == near['b'] else _reach(data, [row], a, b, include_held=False)[0]
        return would, settled(data, a, b)
    except ScopeContextLimit:
        return {}, set()  # who they reach cannot be told, so nothing is said to be covered


def _winning(row, would, by_number=None, *, today=None):
    """{line index: {winning line index: the people it takes a number from today}}, without a pair in which the narrower
    line's strength lets it win at another moment only."""
    from packages.domain.rule_lines import winning_today
    lines, out = row["definition"]["rule"].get("lines") or [], {}
    for (n, _), winners in (winning_today(row, would, by_number) if today is None else today).items():
        for w, people in winners.items():
            if people or not would.get(lines[n]["id"], set()) & would.get(lines[w]["id"], set()):
                out.setdefault(n, {}).setdefault(w, set()).update(people)
    return {n: dict(sorted(winners.items())) for n, winners in sorted(out.items())}


def _line_overlaps(row, would, *, outranked=None, both=None, shadowed=None):
    """Per line id: the lines it overlaps with — [{line_id: the other line, people: who both would hold for today,
    winner: the line that applies to them, or None when both apply (equal tiers)}]. A line that gives way lists the
    lines that win; a winning line lists the lines it outranks. The one reading of overlaps: counts derive from it."""
    lines, out = row["definition"]["rule"].get("lines") or [], {}
    for n, wins in (_winning(row, would) if outranked is None else outranked).items():
        loser = lines[n]["id"]
        info = (shadowed or {}).get(n)
        holds_again = info['holds_again_from'] if info and not info['permanent'] and info['holds_again_from'] else None
        extra = {'holds_again_from': holds_again} if holds_again else {}
        for w, taken in wins.items():
            winner, people = lines[w]["id"], len(taken)
            out.setdefault(loser, []).append({"line_id": winner, "people": people, "winner": winner, **extra})
            out.setdefault(winner, []).append({"line_id": loser, "people": people, "winner": winner, **extra})
    for k, n, people in (_both(row, would) if both is None else both):
        out.setdefault(lines[k]["id"], []).append({"line_id": lines[n]["id"], "people": people, "winner": None})
        out.setdefault(lines[n]["id"], []).append({"line_id": lines[k]["id"], "people": people, "winner": None})
    return out


def _line_replaces(row, would, *, by_number=None, today=None):
    """Per winning line: the broader lines and numeric slots replaced in the resolver's precedence partition."""
    from packages.domain.rule_lines import winning_today
    lines, replaced = row['definition']['rule'].get('lines') or [], {}
    for (n, key), winners in (winning_today(row, would, by_number) if today is None else today).items():
        for w, people in winners.items():
            if people:
                replaced.setdefault(lines[w]['id'], {}).setdefault(lines[n]['id'], []).append(key)
    return {winner: [{'replaced_line_id': loser, 'numbers': sorted(keys)} for loser, keys in broader.items()]
            for winner, broader in replaced.items()}


def _gives_way(line_overlaps):
    """How many lines give way to a more specific one."""
    return sum(any(o["winner"] not in (line, None) for o in items) for line, items in line_overlaps.items())


def with_blocks(catalogue_id, settings, lines, start, catalogue_version=1, block_start=None, *, block_starts=None):
    """New undated repeating quotas follow line validity; explicit finite counting bodies retain their dates. `block_start`:
    where a line counted over one block begins, when that is not `start`."""
    from datetime import date, timedelta
    from packages.contracts.rule_catalogue import catalogue_entry
    from packages.domain.rule_lines import BLOCK_YEAR, _settings, undated_quota
    rule, out = {"id": catalogue_id, "settings": settings or {}, "catalogue_version": catalogue_version}, []
    for n, line in enumerate(lines or []):
        try:
            own_block_start = block_starts[n] if block_starts is not None else block_start
            if catalogue_version == 2 and line.get("measure") is not None:
                # A typed Workload line (measure × period) is read as the settings it stands for, as validation reads it.
                line = s.RuleLine.model_validate(line).model_dump(mode="json", exclude_unset=True)
            block = _settings(rule, line).get('block_quota', {})
            if block.get('repeat') and not (line.get('starts_on') or block.get('starts_on')):
                line = {**line, 'starts_on': str(start), 'ends_on': line.get('ends_on')}
            if undated_quota(rule, line):
                first = line.get("starts_on") or str(start)
                defaults = catalogue_entry(catalogue_id, catalogue_version)['default_settings'].get('block_quota', {})
                block = {**defaults, **_settings(rule, line).get('block_quota', {})}
                alignment = block.get('window_alignment', 'rolling')
                repeating = alignment in ('fixed', 'calendar_week', 'calendar_month') or bool(block.get('window_days'))
                if repeating and 'repeat' not in block:
                    own = {**defaults, **(line.get('settings') or {}).get('block_quota', {}), 'repeat': True}
                    line = {**line, 'starts_on': first, 'ends_on': line.get('ends_on'),
                            'settings': {**(line.get('settings') or {}), 'block_quota': own}}
                elif not repeating:
                    first = line.get("starts_on") or str(own_block_start or start)
                    line = {**line, "starts_on": first, "ends_on": line.get("ends_on") or (date.fromisoformat(str(first)) + timedelta(days=BLOCK_YEAR)).isoformat()}
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
        out.append(line)
    return out


def _diff(old, new):
    """Lines added, removed and changed between two versions of a catalogue rule (by line id)."""
    before = {line["id"]: line for line in (old or {}).get("lines") or []}
    after = {line["id"]: line for line in new.get("lines") or []}
    return {"added": [i for i in after if i not in before], "removed": [i for i in before if i not in after],
            "changed": [i for i in after if i in before and after[i] != before[i]],
            "on": None if old is None or old.get("on", True) == new.get("on", True) else new.get("on", True),
            "settings": None if old is None or old.get("settings") == new.get("settings") else new.get("settings")}


def _proposal_line(line, previous):
    """Validate defaults without rewriting the stored representation of unchanged fields."""
    after = line.model_dump(mode="json")
    if previous is None:
        return after
    if 'apply_max_deficit' not in line.model_fields_set and 'apply_max_deficit' in previous:
        after['apply_max_deficit'] = previous['apply_max_deficit']
    before = s.RuleLine.model_validate(previous).model_dump(mode="json")
    return {key: previous[key] if key in previous and value == before.get(key) else value
            for key, value in after.items() if key in previous or value != before.get(key)}


def keep_overtime_pins(line, previous, *, supplied):
    """Preserve server-derived limit identities on an existing line."""
    stored = (previous or {}).get('overtime_pins') or {}
    require(not supplied or line.overtime_pins == stored,
            'SOURCE_BINDING_IMMUTABLE', 'Only a reviewed catalogue conversion may change overtime limit bindings', 409)
    if stored:
        line.overtime_pins = dict(stored)


def _kept_safety_numbers(entry, rule, lines, previous):
    """Carry forward an unchanged legacy number at the mandatory level it already applies at."""
    from packages.contracts.rule_catalogue import slot_for_number

    if not previous:
        return lines
    out = []
    for line in lines:
        try:
            old = previous.get(line.get('id'), {})
            numbers = line.get('numbers') or {}
            kept = {}
            for key, number in numbers.items():
                if number == (old.get('numbers') or {}).get(key) and number.get('level') not in (None, 'mandatory'):
                    slot = slot_for_number(entry, key, rule, line, numbers)
                    if _safety_reason(slot):
                        kept[key] = {**number, 'level': 'mandatory'}
        except (AttributeError, KeyError, TypeError, ValueError):
            # The check endpoint accepts raw input. Let its normal validation report malformed lines.
            kept = {}
        out.append({**line, 'numbers': {**numbers, **kept}} if kept else line)
    return out


def _catalogue_definitions(rows, department_id=None, owners=None):
    """Active department catalogue rules by catalogue id; `owners` collects each rule's policy id when given."""
    definitions = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('status') != 'active':
            continue
        if department_id is not None and row.get('department_id') != department_id:
            continue
        definition = row.get('definition')
        rule = definition.get('rule') if isinstance(definition, dict) else None
        if (isinstance(rule, dict) and rule.get('kind') == 'catalogue' and isinstance(rule.get('id'), str)
                and not definition.get('workspace_id')):
            definitions[rule['id']] = rule
            if owners is not None:
                owners[row.get('id')] = rule['id']
    return definitions


def _draft_definitions(captured, workspace, department_id):
    """A draft's catalogue rules: its capture's, then its rule item entries (issue 195), as its checks read them."""
    from .workspace_inputs import VALUE_ACTIONS
    definitions, owners = captured
    if not workspace.input_entries:
        return definitions
    definitions = dict(definitions)
    for entry in workspace.input_entries:
        family, _, ident = entry['item'].partition('.')
        if family != 'policies' or entry.get('action') not in VALUE_ACTIONS:
            continue
        definitions.pop(owners.get(ident), None)
        if not entry.get('absent'):
            definitions.update(_catalogue_definitions([entry['value']['policy']], department_id))
    return definitions


def _captured_rules_problem():
    return Problem(409, 'RULES_SNAPSHOT_UNAVAILABLE', 'This draft baseline does not contain readable rules')


@contextmanager
def _captured_projection():
    """Translate malformed stored inputs at the captured read boundary."""
    try:
        yield
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
        raise _captured_rules_problem() from error


def _captured_payload(baseline):
    from apps.api.workspace_baselines import verify
    try:
        return verify(baseline)
    except Problem as error:
        if error.code != 'BASELINE_INVALID':
            raise
        raise _captured_rules_problem() from error


def rules_source(db, actor, workspace_id, *, baseline_id=None) -> RulesCapture:
    """Read only the department rules and their retained dependencies from a visible draft."""
    from apps.api.workspace_baselines import latest
    from packages.domain.rule_lines import fact_policy, seeded_policies
    from .common import scoped

    require(actor.permits(*s.PERMISSIONS['planning.read']), 'NOT_FOUND', 'Record not found', 404)
    workspace = scoped(db, m.Workspace, workspace_id, actor)
    require(workspace.status == 'draft' and workspace.archived_at is None, 'NOT_FOUND', 'Record not found', 404)
    baseline = latest(db, workspace.id)
    if baseline is None or 'rules' not in (baseline.included_sources or ()):
        raise _captured_rules_problem()
    if baseline_id is not None and baseline.id != baseline_id:
        raise Problem(409, 'RULES_SNAPSHOT_UNAVAILABLE', 'The draft rules capture changed. Retry to read the current capture')
    payload = _captured_payload(baseline)
    if workspace.input_entries:
        # The draft's own rules: its capture with its store entries (issue 195), as its checks read them.
        from .workspace_inputs import apply_input_entries
        apply_input_entries(payload, workspace.input_entries, workspace.department_id)

    def records(key, default=None):
        rows = payload.get(key, default)
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise _captured_rules_problem()
        return rows

    policies = []
    for row in records('policies'):
        definition = row.get('definition')
        rule = definition.get('rule') if isinstance(definition, dict) else None
        if not isinstance(row.get('department_id'), str):
            raise _captured_rules_problem()
        if row['department_id'] != actor.department_id:
            continue
        if not (all(isinstance(row.get(key), str) for key in ('id', 'name', 'kind'))
                and type(row.get('revision')) is int and row['revision'] >= 1
                and row.get('status') in ('active', 'proposed', 'retired')
                and isinstance(rule, dict) and isinstance(rule.get('kind'), str)):
            raise _captured_rules_problem()
        if row['status'] in ('active', 'retired') and not definition.get('workspace_id'):
            policies.append(row)

    inputs = {key: [row for row in records(key, []) if row.get('department_id') == actor.department_id]
              for key in ('exceptions', 'scheduling_facts', 'type_lead_ownership')}
    policy_ids = {policy['id'] for policy in policies}
    with _captured_projection():
        seeds = [row for row in records('policy_seed_lines', [])
                 if row.get('department_id') == actor.department_id and row.get('policy_id') in policy_ids]
        approved = []
        for exception in inputs['exceptions']:
            if exception.get('status') != 'approved':
                continue
            if str(UUID(exception['policy_id'])) != exception['policy_id']:
                raise _captured_rules_problem()
            if exception['policy_id'] not in policy_ids:
                continue
            first, last = (date.fromisoformat(exception[key]) for key in ('starts_on', 'ends_on'))
            if (not all(str(UUID(exception[key])) == exception[key] for key in ('id', 'person_id'))
                    or type(exception.get('revision')) is not int or exception['revision'] < 1
                    or type(exception['policy_revision']) is not int or exception['policy_revision'] < 1
                    or first.isoformat() != exception['starts_on'] or last.isoformat() != exception['ends_on']
                    or first >= last):
                raise _captured_rules_problem()
            approved.append(exception)
        inputs['exceptions'] = approved
        fact_ids = {row['id'] for row in inputs['scheduling_facts']}
        target_ids = {'policy': policy_ids, 'fact': fact_ids}
        bindings = []
        for binding in records('source_bindings', []):
            source = binding['source']
            if source['department_id'] != actor.department_id or source['definition'].get('workspace_id'):
                continue
            if (source['id'] != binding['source_policy_id'] or source['id'] not in policy_ids
                    or type(binding['source_order']) is not int
                    or not isinstance(binding['destinations'], list)
                    or any(link['id'] not in target_ids[link['kind']] for link in binding['destinations'])):
                raise _captured_rules_problem()
            bindings.append(binding)
        inputs['source_bindings'] = bindings
        policies = seeded_policies(policies, seeds)
        for policy in [*policies, *(fact_policy(row) for row in inputs['scheduling_facts'])]:
            definition = stored_definition(policy['definition'])
            # Use the stored-rule schema's date parsing for captured ISO strings.
            s.PolicyDefinition.model_validate(definition, context={'historical': True})
    inputs['policy_seed_lines'] = []
    captured_at = (baseline.provenance or {}).get('captured_at')
    if captured_at is None and baseline.created_at is not None:
        captured_at = baseline.created_at.isoformat()
    return RulesCapture(workspace.id, baseline.id, captured_at, policies, inputs)


def source_stamp(db, actor):
    """What the page tag adds for _source_options(): a draft can capture its settings without a new revision."""
    from .schedule import own_rota
    baseline = m.WorkspaceBaseline
    return tuple(db.execute(select(func.count(baseline.id), func.max(baseline.created_at)).join(
        m.Workspace, m.Workspace.id == baseline.workspace_id).where(
            m.Workspace.department_id == actor.department_id, m.Workspace.status == 'draft',
            m.Workspace.archived_at.is_(None), own_rota())).one())


def _source_options(db, actor, live):
    """List the live rules source and readable draft baselines for this department."""
    options = [{'workspace_id': None, 'label': 'Live', 'captured_at': None, 'changed': 0}]
    if not actor.permits(*s.PERMISSIONS['planning.read']):
        return options
    from .schedule import own_rota
    workspaces = db.scalars(select(m.Workspace).where(
        m.Workspace.department_id == actor.department_id,
        m.Workspace.status == 'draft', m.Workspace.archived_at.is_(None), own_rota()).order_by(
            m.Workspace.name, m.Workspace.id).options(load_only(m.Workspace.name, m.Workspace.input_entries))).all()
    if not workspaces:
        return options

    workspace_ids = [workspace.id for workspace in workspaces]
    database = _cache_database(db)
    with _catalogue_cache_lock:
        cached_keys = tuple(key for scope, key in _baseline_catalogue_cache if scope == database)
    baseline = m.WorkspaceBaseline
    latest = select(
        baseline.id,
        func.row_number().over(
            partition_by=baseline.workspace_id,
            order_by=(baseline.workspace_revision.desc(), baseline.created_at.desc(), baseline.id.desc()),
        ).label('position'),
    ).where(baseline.workspace_id.in_(workspace_ids)).subquery()
    known = tuple_(baseline.id, baseline.payload_hash).in_(cached_keys) if cached_keys else None
    miss = ~known if known is not None else literal(True)
    miss_order = case((miss, 0), else_=1)
    ranked = select(
        baseline.id.label('id'),
        baseline.workspace_id.label('workspace_id'),
        baseline.schema_version.label('schema_version'),
        baseline.payload_hash.label('payload_hash'),
        baseline.provenance.label('provenance'),
        baseline.created_at.label('created_at'),
        baseline.included_sources.label('included_sources'),
        # verify() reads the scope and department of a schema 2 row.
        baseline.department_id.label('department_id'),
        baseline.scope_mode.label('scope_mode'),
        baseline.requested_sources.label('requested_sources'),
        baseline.omitted_sources.label('omitted_sources'),
        m.Workspace.name.label('workspace_name'),
        miss.label('cache_miss'),
        func.row_number().over(order_by=(miss_order, m.Workspace.name, m.Workspace.id)).label('miss_position'),
    ).join(latest, latest.c.id == baseline.id).join(
        m.Workspace, m.Workspace.id == baseline.workspace_id).where(latest.c.position == 1).subquery()
    rows = db.execute(select(
        ranked,
        # Keep the read bounded: only the first three cache misses need payload verification this request.
        case((ranked.c.cache_miss & (ranked.c.miss_position <= 3), baseline.canonical_payload),
             else_=None).label('canonical_payload'),
    ).join(baseline, baseline.id == ranked.c.id).order_by(
        ranked.c.workspace_name, ranked.c.workspace_id)).mappings().all()
    workspaces_by_id = {workspace.id: workspace for workspace in workspaces}
    for row in rows:
        included_sources = row['included_sources'] or []
        if 'rules' not in included_sources:
            continue
        key = (database, (row['id'], row['payload_hash']))
        with _catalogue_cache_lock:
            snapshot = _baseline_catalogue_cache.get(key)
            if snapshot is not None:
                _baseline_catalogue_cache.move_to_end(key)
        if snapshot is None and row['canonical_payload'] is not None:
            baseline_row = Line(
                id=row['id'], workspace_id=row['workspace_id'], schema_version=row['schema_version'],
                payload_hash=row['payload_hash'], provenance=row['provenance'], created_at=row['created_at'],
                included_sources=included_sources, canonical_payload=row['canonical_payload'],
                department_id=row['department_id'], scope_mode=row['scope_mode'],
                requested_sources=row['requested_sources'], omitted_sources=row['omitted_sources'],
            )
            try:
                payload = _captured_payload(baseline_row)
            except Problem as error:
                if error.code != 'RULES_SNAPSHOT_UNAVAILABLE':
                    raise
            else:
                source_rows = payload.get('policies')
                if isinstance(source_rows, (list, dict)):
                    # Cached per immutable baseline; each read applies the draft's current entries below.
                    owners = {}
                    snapshot = (_catalogue_definitions(
                        source_rows.values() if isinstance(source_rows, dict) else source_rows, actor.department_id,
                        owners), owners)
                    with _catalogue_cache_lock:
                        _baseline_catalogue_cache[key] = snapshot
                        _baseline_catalogue_cache.move_to_end(key)
                        while len(_baseline_catalogue_cache) > Settings().catalogue_cache_entries:
                            _baseline_catalogue_cache.popitem(last=False)
        workspace = workspaces_by_id[row['workspace_id']]
        captured_at = (row['provenance'] or {}).get('captured_at')
        if captured_at is None and row['created_at'] is not None:
            captured_at = row['created_at'].isoformat()
        definitions = None if snapshot is None else _draft_definitions(snapshot, workspace, actor.department_id)
        changed = None if definitions is None else (
            sum(definitions.get(rule_id) != definition for rule_id, definition in live.items())
            + sum(rule_id not in live for rule_id in definitions)
        )
        options.append({'workspace_id': workspace.id, 'label': workspace.name,
                        'captured_at': captured_at, 'changed': changed})
    return options


def _catalogue_uncached(db, actor, version=1, include_hidden=False, day=None, *, catalogue_id=None, people=None,
                        in_force_only=False, shared_body=False, capture: RulesCapture | None = None):
    """Every catalogue entry with its active editable rule and the version waiting for approval (with what it changes),
    each line's reach today and how many lines a more specific one outranks. With `catalogue_id`, that entry alone, and
    the inputs and rules in force it was read from: what the page says of the whole department is not worked out."""
    from packages.contracts.rule_catalogue import (FAMILIES, RULE_CATALOGUE, RULE_CATALOGUE_V2, CATALOGUE_MAPPING,
                                                 catalogue_counts, workload_fields)
    from packages.domain.rule_lines import attention, inherited, outranking_by_number, shadowed_lines, tier, line_validity
    from . import independence
    require_catalogue_read(actor, None if in_force_only else 'policies')
    day = day or independence.today(db, actor.department_id)
    people = people or _in_force_inputs(db, actor, day, for_reach=not in_force_only)
    data, a, b = people
    rows = _rows(db, actor, data, with_versions=not in_force_only) if capture is None else capture.policies
    if capture is not None:
        data.update(capture.inputs)
    data, in_force = _in_force(data, rows, a, b)
    if in_force_only:
        return {'catalogue_counts': {'in_force': len(in_force)}}
    active = [p for p in rows if p['status'] == 'active' and p['definition']['rule']['kind'] == 'catalogue'
              and not p['definition'].get('workspace_id')]
    registry = RULE_CATALOGUE_V2 if version == 2 else RULE_CATALOGUE
    if version == 1 and capture is None and catalogue_id is None:
        department, native, _ = catalogue_state(db, actor.department_id, rows)
        if department == 1:
            registry = _mixed_registry(RULE_CATALOGUE, RULE_CATALOGUE_V2, rows, native)
    entry_ids = {entry['id'] for entry in registry}
    by_entry, not_on_catalogue, projected = {}, [], []
    # Lossless legacy line projection is display-only; failed conversion never hides a binding policy.
    for policy in in_force:
        rule = policy['definition']['rule']
        try:
            entry_id, lines = ((rule['id'], rule.get('lines') or []) if rule['kind'] == 'catalogue'
                               else migration.lines_of(policy))
            display = policy if rule['kind'] == 'catalogue' else {**policy, 'definition': {
                **policy['definition'], 'rule': {'kind': 'catalogue', 'id': entry_id, 'lines': lines}}}
            projected.append(display)
            line_count = len(lines)
            if version == 2 and entry_id not in entry_ids:
                entry_id = CATALOGUE_MAPPING.get(entry_id)
        except (migration.Kept, ValueError, KeyError):
            entry_id, lines = None, policy['definition'].get('per_person') or []
            line_count = len(lines) + int(not policy['definition'].get('listed_only'))
        summary = {'id': policy['id'], 'name': policy['name'], 'kind': policy['kind'],
                   'lines': line_count,
                   'reach': 0, 'starts_on': policy.get('starts_on'), 'ends_on': policy.get('ends_on'),
                   'safety': s.safety_rule(policy['definition'])}
        if entry_id in entry_ids:
            by_entry.setdefault(entry_id, []).append(summary)
        else:
            not_on_catalogue.append(summary)
    authors = dict(db.execute(select(m.Identity.id, m.Identity.display_name).where(
        m.Identity.id.in_({p['created_by'] for p in rows if p['status'] == 'proposed' and p.get('created_by')}))).all())
    tagged = {p["id"]: p for p in _tagged(data, [*active, *projected])}
    strength_copies = ({p['id']: [] for p in active if p['definition']['rule']['id'] in entry_ids
                        and (catalogue_id is None or p['definition']['rule']['id'] == catalogue_id)}
                       if capture is None else None)
    shown = {p['id'] for p in active if p['definition']['rule']['id'] == catalogue_id} if catalogue_id is not None else None
    would, reach = _reach(data, list(tagged.values()), a, b, strength_copies=strength_copies, only=shown)
    waiting_by_entry = {}
    for row in rows:
        if row['status'] == 'proposed':
            waiting_by_entry.setdefault(row['definition']['rule'].get('id'), row)
    waiting_checks = {}
    for entry in registry:
        if catalogue_id is not None and entry['id'] != catalogue_id:
            continue
        waiting = waiting_by_entry.get(entry['id'])
        if waiting:
            # Show approvers the same check as the proposer, before expanding the waiting version's strengths.
            waiting_checks[entry['id']] = _check(db, actor, entry, {
                **waiting['definition']['rule'],
                'balance_between_people': waiting['definition'].get('balance_between_people', True)}, people,
                policy_ends_on=waiting.get('ends_on'), stored=True)
    if strength_copies is not None:
        strength_copies.update(_display_copies(data, [
            waiting_by_entry[key] for key, found in waiting_checks.items()
            if not found['issues'] and not found['duplicates']]))
    if strength_copies is not None:
        strengths, strength_changes_by_policy = _strength_projection_with_changes(db, actor, data, strength_copies, a, b)
    else:
        strengths, strength_changes_by_policy = None, {}
    entries = []
    saved_meta = {}
    for entry in registry:
        if catalogue_id is not None and entry['id'] != catalogue_id:
            continue
        rule = next((p for p in active if p["definition"]["rule"]["id"] == entry["id"]), None)
        waiting = waiting_by_entry.get(entry['id'])
        by_number = outranking_by_number(tagged[rule['id']]) if rule else {}
        shadowed = shadowed_lines(tagged[rule['id']], would, day, by_number=by_number) if rule else {}
        overlaps = (_line_overlaps(tagged[rule["id"]], would, outranked=_winning(tagged[rule['id']], would, by_number), shadowed=shadowed)
                    if rule else {})
        lines = rule["definition"]["rule"]["lines"] if rule else []
        line_holds_again = {lines[n]['id']: info['holds_again_from'] for n, info in shadowed.items() if not info['permanent']} if rule else {}
        found = waiting_checks.get(entry['id'])
        diff = waiting and _diff(rule and rule["definition"]["rule"], waiting["definition"]["rule"])
        if waiting and rule and rule['definition'].get('balance_between_people', True) != waiting['definition'].get('balance_between_people', True):
            diff['balance_between_people'] = waiting['definition'].get('balance_between_people', True)
        validity = {line['id']: line_validity(rule, line, day) for line in lines} if rule else {}
        inh = inherited(tagged[rule["id"]], would) if rule else {}
        if rule:
            saved_meta[entry['id']] = (rule, tagged[rule['id']], by_number, inh)
        entries.append({**entry, "rule": rule,
                        **({'applied_strengths': strengths.get(rule['id'], {}) if rule else {}}
                           if strengths is not None else {}),
                        'also_in_force': [row for row in by_entry.get(entry['id'], []) if not rule or row['id'] != rule['id']],
                        "proposed": waiting and {**waiting, "diff": diff,
                                                                         'created_by_name': authors.get(waiting.get('created_by')),
                                                                         "check": {
                                                                             **{k: found[k] for k in ("duplicates", "overlaps", "warnings", "issues", "counting_attention", "block_years")},
                                                                             **({'applied_strengths': strengths.get(waiting['id'], {})}
                                                                                if strengths is not None else {}),
                                                                             **({'strength_changes': strength_changes_by_policy[waiting['id']]}
                                                                                if strength_changes_by_policy.get(waiting['id']) else {})},
                                                                         "line_specificity": found.get('line_specificity', {}),
                                                                         'relations': found.get('relations', {}),
                                                                         'inherited': found['inherited'],
                                                                         'line_replaces': found['line_replaces'],
                                                                         'line_holds_again': found.get('line_holds_again', {})},
                        "line_specificity": {line['id']: tier(line) for line in tagged[rule['id']]['definition']['rule']['lines']} if rule else {},
                        "line_validity": validity,
                        "reach": {line["id"]: len(reach.get(line["id"], ())) for line in lines},
                        # The rule's reach: each person once, however many of its lines hold for them.
                        "people": len(set().union(*(reach.get(line["id"], ()) for line in lines))),
                        "line_overlaps": overlaps, "overlaps": _gives_way(overlaps),
                        'line_replaces': _line_replaces(tagged[rule['id']], would, by_number=by_number) if rule else {},
                        'line_holds_again': line_holds_again,
                        # Blank inherits: the numbers each line takes from a broader line (shown, never hidden).
                        "inherited": inh,
                        "warnings": []})
        if entry['id'] == 'fair_share':
            from packages.domain.rule_lines import read_quality_for
            entries[-1]['findings'] = read_quality_for(data).get('_fair_share_goal_findings', [])
        if entry['id'] == 'team_leads' and capture is None:
            from .leadership import conversion_plan
            conversion = conversion_plan(db, actor, day)['legacy_lead_conversion'] if rule is None and waiting is None else None
            entries[-1]['legacy_leads'] = len(conversion['sources']) if conversion else 0
    primary_ids = {entry['rule']['id'] for entry in entries if entry['rule']}
    supplements = [row for key, group in by_entry.items() if catalogue_id in (None, key)
                   for row in group if row['id'] not in primary_ids] + (not_on_catalogue if catalogue_id is None else [])
    if supplements:
        from packages.domain.rule_map import reach as policy_reach
        reached = policy_reach(data, in_force, a, b)
        for row in supplements:
            row['reach'] = reached.get(row['id'], 0)
    stored = {line["id"]: line for p in [*active, *projected]
              for line in (p["definition"]["rule"].get("lines") if isinstance(p["definition"]["rule"].get("lines"), list) else ())
              if isinstance(line, dict) and "id" in line}
    visible_raw = {}
    if version == 2:
        for entry in entries:
            if entry["rule"]:
                rule = entry["rule"]["definition"]["rule"]
                visible = [line for line in rule["lines"] if include_hidden or not line.get("ends_on") or line["ends_on"] > str(day)]
                visible_raw[entry["id"]] = visible
                entry["hidden_lines"] = len(rule["lines"]) - len(visible)
                entry["rule"] = {**entry["rule"], "definition": {**entry["rule"]["definition"], "rule": {
                    **rule, "lines": [{**line, **workload_fields(rule, line)} for line in visible]}}}
            # A proposal's lines read as the editor's do: the measure and period its settings stand for.
            if entry["proposed"]:
                rule = entry["proposed"]["definition"]["rule"]
                entry["proposed"] = {**entry["proposed"], "definition": {**entry["proposed"]["definition"], "rule": {
                    **rule, "lines": [{**line, **workload_fields(rule, line)} for line in rule.get("lines") or []]}}}
        if not include_hidden:
            entries = [entry for entry in entries if entry['also_in_force'] or entry["proposed"] or entry["rule"] and
                       entry["rule"]["definition"]["rule"].get('on', True) and entry["rule"]["definition"]["rule"]["lines"]]
    if capture is None:
        clean_data = {k: v for k, v in data.items() if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}
        active_rows = [r for r in rows if r['status'] == 'active' and r.get('active', True) and not r['definition'].get('workspace_id')]
        period_cache = {}
        for entry in entries:
            if entry['id'] in saved_meta:
                raw_policy, tagged_policy, by_number, inh = saved_meta[entry['id']]
                raw_lines = visible_raw.get(entry['id'], raw_policy['definition']['rule']['lines'])
                entry['warnings'] = _saved_rule_warnings(
                    db, actor, entry, raw_policy, tagged_policy, raw_lines, day,
                    data, clean_data, a, b, would, by_number, inh, active_rows, period_cache)
    for entry in entries:
        entry['numbers'] = _display_safety_slots(entry['numbers'])
        for key in ('rule', 'proposed'):
            if entry[key]:
                entry[key] = _display_safety_levels(entry[key], captured=capture is not None)
    if catalogue_id is not None:
        return {'entries': entries, 'inputs': data, 'in_force': in_force, 'strength_changes': strength_changes_by_policy}
    live_definitions = _catalogue_definitions(rows) if capture is None else {}
    source_options = None if shared_body or capture is not None else _source_options(db, actor, live_definitions)
    findings, planned = draft_findings(db, actor) if capture is None else ([], None)
    issues = attention(list(tagged.values()), would, day, findings, planned=planned, data=data)
    if capture is None:
        issues = _acknowledged(db, actor, issues, stored)
    safety = {row['id']: s.safety_rule(row['definition']) for row in [*rows, *in_force]}
    for issue in issues:
        issue['safety'] = safety.get(issue['rule_id'], False)
    pending = [issue for issue in issues if not issue.get('acknowledged')]
    source = {}
    if capture is not None:
        # Stored rows retain ended and folded lines. Effective rows also include independently approved facts.
        other_rules = {row['id']: row for row in in_force}
        other_rules.update({row['id']: row for row in capture.policies if row['status'] == 'active'})
        source = {'source': {'kind': 'snapshot', 'workspace_id': capture.workspace_id,
                             'baseline_id': capture.baseline_id, 'captured_at': capture.captured_at},
                  'captured_other_rules': [_captured_rule_details(row) for ident, row in other_rules.items()
                                           if ident not in primary_ids]}
    return {"catalogue_version": version, "catalogue_counts": {**catalogue_counts(), 'in_force': len(in_force),
                'lines': sum(row['lines'] for group in by_entry.values() for row in group)
                         + sum(row['lines'] for row in not_on_catalogue)},
            "authorable_entries": [{**entry, 'numbers': _display_safety_slots(entry['numbers'])}
                                   for entry in RULE_CATALOGUE_V2],
            "families": [{"id": f, "name": n} for f, n in FAMILIES], "entries": entries,
            'not_on_catalogue': not_on_catalogue, "day": str(day),
            "attention": issues, "attention_counts": attention_counts(pending),
            "rule_notices": _rule_notices(db, actor, day, capture),
            **(source if capture is not None else
               {'_live_definitions': live_definitions} if shared_body else {'source_options': source_options})}


def _captured_rule_details(row):
    definition = row['definition']
    kind = definition['rule']['kind']
    details = {key: row.get(key) for key in ('id', 'name', 'starts_on', 'ends_on')}
    if kind == 'catalogue':
        from packages.contracts.rule_catalogue import workload_fields
        definition = _display_safety_levels(row, captured=True)['definition']
        rule = definition['rule']
        definition = {**definition, 'rule': {**rule, 'lines': [
            {**line, **workload_fields(rule, line)} for line in rule['lines']]}}
    else:
        stored = definition.get('severity', 'mandatory')
        level = effective_severity(kind, stored)
        details['effective_severity'] = level
        if level != stored:
            details['severity_reason'] = s.SAFETY_MANDATORY_REASON
    return {**details, 'definition': stored_definition(definition)}


def _safety_reason(slot):
    return (s.SAFETY_MANDATORY_REASON
            if effective_severity(slot['kind'], None, advisory_slot=slot['advisory']) == 'mandatory' else None)


def _display_safety_slots(numbers):
    return {key: [{**slot, 'mandatory_reason': reason} if (reason := _safety_reason(slot)) else slot
                  for slot in slots] for key, slots in numbers.items()}


def _display_safety_levels(policy, *, captured=False):
    from packages.contracts.rule_catalogue import catalogue_entry, slot_for_number
    from packages.domain.rule_lines import has_value

    definition = policy['definition']
    rule = definition['rule']
    entry = catalogue_entry(rule['id'], rule.get('catalogue_version', 1))
    lines = []
    for line in rule.get('lines') or []:
        numbers = line.get('numbers') or {}
        if captured:
            default_level = s.LineNumber.model_fields['level'].default
            numbers = {key: {'level': default_level, **number} for key, number in numbers.items()}
            line = {**line, 'numbers': numbers}
        reasons = {}
        for key, number in numbers.items():
            if number.get('level') == 'mandatory' or not has_value(line, key):
                continue
            slot = slot_for_number(entry, key, rule, line, numbers)
            if reason := _safety_reason(slot):
                reasons[key] = reason
        lines.append({**line, 'mandatory_reasons': reasons} if reasons else line)
    return {**policy, 'definition': {**definition, 'rule': {**rule, 'lines': lines}}}


def _catalogue_stamp(db, actor):
    """Inputs that invalidate the read projection across all API processes."""
    department, organisation = db.execute(select(m.Department, m.Organisation).join(
        m.Organisation, m.Organisation.id == m.Department.organisation_id).where(
            m.Department.id == actor.department_id)).one()
    # Sums catch a lower-revision row changing when another row already has the
    # maximum revision, without materialising every rota or policy into the key.
    workspaces = db.execute(select(
        func.count(m.Workspace.id), func.coalesce(func.sum(m.Workspace.revision), 0),
        func.coalesce(func.sum(m.Workspace.content_revision), 0),
        func.max(m.Workspace.revision), func.max(m.Workspace.content_revision),
        func.max(m.Workspace.created_at)).where(
            m.Workspace.department_id == actor.department_id,
            m.Workspace.archived_at.is_(None))).one()
    policies = db.execute(select(func.count(m.Policy.id),
        func.coalesce(func.sum(m.Policy.revision), 0), func.max(m.Policy.revision), func.max(m.Policy.created_at)).where(
            m.Policy.department_id == actor.department_id)).one()
    acknowledgements = db.execute(select(func.count(m.RuleAcknowledgement.id),
        func.coalesce(func.sum(m.RuleAcknowledgement.revision), 0),
        func.max(m.RuleAcknowledgement.revision), func.max(m.RuleAcknowledgement.created_at)).where(
            m.RuleAcknowledgement.department_id == actor.department_id)).one()
    facts = db.execute(select(func.count(m.SchedulingFact.id), func.coalesce(func.sum(m.SchedulingFact.revision), 0),
        func.max(m.SchedulingFact.created_at)).where(m.SchedulingFact.department_id == actor.department_id)).one()
    approvals = db.execute(select(
        func.count(m.DefinitionHistory.id),
        func.coalesce(func.sum(m.DefinitionHistory.object_revision), 0),
        func.max(m.DefinitionHistory.object_revision),
        func.max(m.DefinitionHistory.created_at)).where(
            m.DefinitionHistory.department_id == actor.department_id,
            m.DefinitionHistory.kind == "policy_transition_approval")).one()
    # SQLAlchemy returns aggregate rows as Row objects; convert the workspace
    # row to primitives before using the stamp in the canonical digest.
    # The issue number instead of a next one: other branches count on. Who takes a number is told anew (#4577, #4628).
    return ('rules-in-force-v16-4585-4587-4647-4772-4887-5474-4628-5891', department.revision, department.catalogue_revision, organisation.revision,
            organisation.input_revision, organisation.availability_revision, tuple(workspaces), tuple(policies),
            tuple(acknowledgements), tuple(facts), tuple(approvals))


def catalogue_stamp(db, actor):
    """Read the bounded invalidation stamp without constructing the catalogue body."""
    require_catalogue_read(actor, 'policies')
    return _catalogue_stamp(db, actor)


def catalogue_etag(actor, version, include_hidden, day, stamp):
    """Stable validator for the revision-keyed catalogue projection."""
    value = ["rules-catalogue", actor.department_id, actor.identity_id, actor.person_id,
             sorted(actor.roles), can_read_rules(actor), version, include_hidden, str(day), stamp]
    return '"' + hashlib.sha256(json.dumps(value, default=str, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32] + '"'


def _catalogue_overlay(db, actor, body):
    """Only the source picker is personal; approval grants/actions are not catalogue fields."""
    if '_live_definitions' not in body:  # Count-only projections have no source picker.
        return body
    return {**{key: value for key, value in body.items() if key != '_live_definitions'},
            'source_options': _source_options(db, actor, body['_live_definitions'])}


def catalogue(db, actor, version=1, include_hidden=False, day=None, *, _stamp=None,
              build_wait_seconds=None, in_force_only=False, workspace_id=None):
    """Return the catalogue from a revision-keyed disposable projection when possible.

    Every input is covered by the stamp, which is read from the database on each request and therefore remains safe
    across API processes.
    """
    require_catalogue_read(actor, None if in_force_only else 'policies')
    if workspace_id is not None:
        capture = rules_source(db, actor, workspace_id)
        with _captured_projection():
            return _catalogue_uncached(db, actor, version, include_hidden, day, capture=capture)
    if db is not None and (db.connection().info.get('rota_write') or db.new or db.dirty):
        return _catalogue_uncached(db, actor, version, include_hidden, day, in_force_only=in_force_only)
    build_wait_seconds = (Settings().catalogue_build_wait_seconds
                          if build_wait_seconds is None else build_wait_seconds)
    day = day or independence.today(db, actor.department_id)
    # The public ETag includes this reader's private draft revisions. The shared body does not.
    with shared_scope(db, actor):
        # The counts dependency stamp has no workspace or reader terms, so it is already shared-scope.
        stamp = (_catalogue_stamp(db, actor) if db is not None and actor.permits('coordinator') and not in_force_only
                 else _stamp if _stamp is not None else _catalogue_stamp(db, actor))
    from .read_projections import cached_department, department_audience
    # None stands where a single entry was once named: stored projections keep their key.
    audience_values = ('catalogue-shared-v1', version, include_hidden, str(day), None, in_force_only)
    audience = department_audience(db, actor, audience_values, shared_body=True)
    key = (_cache_database(db), actor.department_id, version, include_hidden, str(day), None, in_force_only,
           stamp, audience)
    with _catalogue_cache_lock:
        cached = _catalogue_cache.get(key)
        if cached is not None:
            _catalogue_cache.move_to_end(key)
            value = copy.deepcopy(cached)
        else:
            building = _catalogue_building.get(key)
            if building is None:
                building = Event()
                _catalogue_building[key] = building
                owner = True
            else:
                owner = False
    if cached is not None:
        return _catalogue_overlay(db, actor, value)
    if not owner:
        # A catalogue build is display-only.  Do not occupy a request worker for
        # an unbounded proof/reach calculation, and never serve an old rules
        # projection as current safety evidence.  The caller retries after this
        # bounded response; writes still validate the current revision.
        retry_after = max(1, int(build_wait_seconds))
        if not building.wait(build_wait_seconds):
            raise Problem(503, "RULE_CATALOGUE_BUSY",
                          "The rule catalogue is still updating; try again",
                          {"retry_after": retry_after})
        with _catalogue_cache_lock:
            cached = _catalogue_cache.get(key)
            if cached is not None:
                _catalogue_cache.move_to_end(key)
                value = copy.deepcopy(cached)
        if cached is not None:
            return _catalogue_overlay(db, actor, value)
        raise Problem(503, "RULE_CATALOGUE_BUSY",
                      "The rule catalogue could not be refreshed; try again",
                      {"retry_after": retry_after})
    try:
        def build():
            with shared_scope(db, actor):
                return _catalogue_uncached(db, actor, version, include_hidden, day, in_force_only=in_force_only,
                                           shared_body=True)

        # Durable hits and cold builds use the same existing single-flight guard.
        # This also leaves a bounded fallback for departments without a workspace FK anchor.
        with shared_scope(db, actor):
            value = (cached_department(db, actor, 'rule_catalogue', digest(stamp), build,
                                      audience_values=audience_values, audience=audience)
                     if db is not None else build())
        with _catalogue_cache_lock:
            _catalogue_cache[key] = value
            _catalogue_cache.move_to_end(key)
            while len(_catalogue_cache) > Settings().catalogue_cache_entries:
                _catalogue_cache.popitem(last=False)
        return _catalogue_overlay(db, actor, copy.deepcopy(value))
    finally:
        if owner:
            with _catalogue_cache_lock:
                _catalogue_building.pop(key, None)
                building.set()


def _rule_notices(db, actor, day, capture=None, ended=False):
    """Rule lines that do not do what they say. Apart from `attention`, because nobody can acknowledge them away."""
    if capture is not None:
        from packages.domain.duty_relative_dates import notices, within
        policies, facts = ([row for row in rows if row['status'] == 'active']
                           for rows in (capture.policies, capture.inputs['scheduling_facts']))
        numberless = rule_numbers.described(policies, facts)
        return rule_numbers.one_each([notice for row in [*policies, *facts] for notice in notices(row) if within(notice, day)]
                                     + rule_numbers.true_on(numberless, day))
    from .duty_relative import department_notices
    return department_notices(db, actor.department_id, day, waiting=can_read_rules(actor), ended=ended)


def attention_counts(issues):
    return {'rules': len({issue['rule_id'] for issue in issues}),
            'lines': len({(issue['rule_id'], line) for issue in issues for line in issue['line_ids']})}


def detail(db, actor, catalogue_id, version=1, day=None, policy_id=None, line_id=None,
           workspace_id=None, starts_on=None, ends_on=None):
    """A deep link's saved entry, editor check and reached line in one department-scoped read."""
    from packages.contracts.rule_catalogue import catalogue_entry
    from .policies import people_data, policy_reach
    require_catalogue_read(actor, 'policies')
    require(catalogue_entry(catalogue_id, version) is not None, 'NOT_FOUND', 'Not a rule in the catalogue', 404)
    day = day or independence.today(db, actor.department_id)
    people = people_data(db, actor, day)
    found = _catalogue_uncached(db, actor, version, True, day, catalogue_id=catalogue_id, people=people)
    [entry], data, policies, strength_changes_by_policy = found['entries'], found['inputs'], found['in_force'], found['strength_changes']
    _, a, b = people
    in_force_ids = {policy['id'] for policy in policies}
    choices = [policy for policy in (entry['rule'], entry['proposed']) if policy is not None]
    if policy_id in {row['id'] for row in entry['also_in_force']}:
        choices += [policy for policy in policies if policy['id'] == policy_id]
    selected = next((policy for policy in choices if policy_id is None or policy['id'] == policy_id), None)
    require(policy_id is None or selected is not None, 'NOT_FOUND', 'Rule not found', 404)
    require(line_id is None or selected is not None and any(line['id'] == line_id for line in selected['definition']['rule'].get('lines') or []),
            'NOT_FOUND', 'Rule line not found', 404)
    # A deep link to a future line is an inspection of that line's first active
    # day. Re-read the catalogue and people snapshot at that effective day so
    # the entry reach, embedded check, and detail reach all use one day.
    if selected is not None and line_id is not None:
        selected_line = next(line for line in selected['definition']['rule'].get('lines') or [] if line['id'] == line_id)
        line_starts_on = selected_line.get('starts_on')
        effective_day = max(day, date.fromisoformat(str(line_starts_on))) if line_starts_on else day
        if effective_day != day:
            day = effective_day
            people = people_data(db, actor, day)
            found = _catalogue_uncached(db, actor, version, True, day, catalogue_id=catalogue_id, people=people)
            [entry], data, policies, strength_changes_by_policy = found['entries'], found['inputs'], found['in_force'], found['strength_changes']
            _, a, b = people
            in_force_ids = {policy['id'] for policy in policies}
            choices = [policy for policy in (entry['rule'], entry['proposed']) if policy is not None]
            if policy_id in {row['id'] for row in entry['also_in_force']}:
                choices += [policy for policy in policies if policy['id'] == policy_id]
            selected = next((policy for policy in choices if policy_id is None or policy['id'] == policy_id), None)
    found = None
    if selected is not None and selected['definition']['rule']['kind'] == 'catalogue' and actor.permits('coordinator', 'approver'):
        rule = selected['definition']['rule']
        lines = [{k: v for k, v in line.items() if k != 'mandatory_reasons'} for line in rule.get('lines') or []]
        found = _check(db, actor, entry, {**rule, 'lines': lines,
            'balance_between_people': selected['definition'].get('balance_between_people', True)}, people=people,
            policy_ends_on=selected.get('ends_on'), stored=True, check_day=day)
        if selected is entry['rule']:
            found['applied_strengths'] = entry['applied_strengths']
            found['strength_changes'] = strength_changes_by_policy.get(selected['id'], {})
        elif selected is entry['proposed']:
            found['applied_strengths'] = selected['check']['applied_strengths']
            found['strength_changes'] = selected['check'].get('strength_changes', {})
        else:
            copies = _display_copies(data, [selected])
            detail_strengths, detail_changes = _strength_projection_with_changes(db, actor, data, copies, a, b)
            found['applied_strengths'] = detail_strengths[selected['id']]
            found['strength_changes'] = detail_changes.get(selected['id'], {})
        _say_leavers(db, actor, found, catalogue_version(db, actor, catalogue_id, 'active'),
                     selected['definition'], selected.get('ends_on'))
    reached = policy_reach(db, actor, day, workspace_id, starts_on, ends_on, True, selected['id'], line_id,
                          people=people if starts_on is None else None) if selected is not None and (
                              workspace_id is not None or selected['id'] in in_force_ids or selected['status'] == 'proposed') else None
    if reached is not None and selected['id'] not in reached['reach']:
        reached = None
    shown = {row['id'] for row in (entry['rule'], entry['proposed'], *entry['also_in_force']) if row}
    return {'entry': entry, 'check': found, 'reach': reached, 'day': str(day),
            'rule_notices': [notice for notice in _rule_notices(db, actor, day, ended=True) if notice['rule_id'] in shown]}


def _history_keys():
    """Literalize only fixed key expressions so SQLite can match the migrated expression index."""
    rule = m.Policy.definition["rule"]
    return tuple(replacement_traverse(key, {}, lambda part: part.render_literal_execute()
        if isinstance(part, BindParameter) else None) for key in (
            rule["id"].as_string(), func.coalesce(rule["catalogue_version"].as_integer(), 1)))


def entry_history(db, actor, catalogue_id, version=1, page=1, limit=50):
    """Page canonical catalogue versions in SQL, retaining the existing provenance/read-only projection."""
    from packages.contracts.rule_catalogue import catalogue_entry
    from .policies import policy_versions
    from .scoring_defaults import seeded_rows
    require_permission(actor, 'rules.read')
    require(catalogue_entry(catalogue_id, version) is not None, "NOT_FOUND", "Not a rule in the catalogue", 404)
    P = m.Policy
    entry_key, version_key = _history_keys()
    rows = list(db.scalars(select(P).where(P.department_id == actor.department_id, P.kind == "catalogue",
        entry_key == catalogue_id, version_key == version)
        .order_by(P.created_at.desc(), P.seq.desc()).offset((page - 1) * limit).limit(limit + 1)))
    return {"policies": policy_versions(db, actor, seeded_rows(db, [record(row) for row in rows[:limit]])),
            "page": page, "limit": limit, "has_more": len(rows) > limit}


def _acknowledged(db, actor, issues, stored):
    """Each issue with its fingerprint and, when someone in the department acknowledged it as it stands, who, when and
    their note (the same for everyone who opens Rules). A changed issue has a new fingerprint: its acknowledgement
    no longer matches, so it needs attention again."""
    from packages.domain.rule_lines import fingerprint
    for x in issues:
        x["fingerprint"] = fingerprint(x, stored)
    rows = _acknowledgements(db, actor, [x["fingerprint"] for x in issues])
    names = dict(db.execute(select(m.Identity.id, m.Identity.display_name).where(
        m.Identity.id.in_({a.acknowledged_by for a in rows.values()} or {""}))).all())
    for x in issues:
        a = rows.get(x["fingerprint"])
        x["acknowledged"] = a and {"by": names.get(a.acknowledged_by, ""), "by_id": a.acknowledged_by, "at": a.created_at.isoformat(), "note": a.note}
    return issues


def _acknowledgements(db, actor, fingerprints):
    return {a.fingerprint: a for a in db.scalars(select(m.RuleAcknowledgement).where(
        m.RuleAcknowledgement.department_id == actor.department_id, m.RuleAcknowledgement.fingerprint.in_(list(fingerprints) or [""])))}


def _acknowledge(db, actor, fingerprints, note):
    """Acknowledge these fingerprints for the department; one already acknowledged keeps who and when. How many are new."""
    have = _acknowledgements(db, actor, fingerprints)
    new = [f for f in dict.fromkeys(fingerprints) if f not in have]
    from .common import history
    for f in new:
        row = m.RuleAcknowledgement(department_id=actor.department_id, fingerprint=f, acknowledged_by=actor.identity_id, note=note)
        db.add(row)
        history(db, actor, "rule_acknowledgement", row, note or "Acknowledged")
    return len(new)


def acknowledge(db, actor, command, on):
    """rule.acknowledge: issues of Rules › Needs attention as they stand now (refused when one changed since the page
    was read: 409) are acknowledged for everyone. rule.unacknowledge takes acknowledgements back (its Undo, and the
    Acknowledged view). Both are audited by the command bus."""
    require_role(actor, "coordinator", "admin")
    value = s.RuleAcknowledgementInput.model_validate(command.payload)
    if not on:  # who acknowledged it and when stay in definition_history
        from .common import history
        rows = _acknowledgements(db, actor, value.fingerprints)
        for a in rows.values():
            a.revision += 1
            history(db, actor, "rule_acknowledgement", a, "Taken back")
            db.delete(a)
        return {"unacknowledged": len(rows)}
    current = {x["fingerprint"] for x in catalogue(db, actor)["attention"]}  # shortcut: the whole page, rare command
    changed = [f for f in value.fingerprints if f not in current]
    require(not changed, "ISSUE_CHANGED", "This issue changed or is gone since the page was read; reload and look again", 409, changed)
    return {"acknowledged": _acknowledge(db, actor, value.fingerprints, value.note)}


def draft_findings(db, actor):
    """(every finding of the last check of each rota being planned: not discarded, not published, not over yet; with its rota,
    id and name; the day after the last one of them)."""
    from . import independence
    from .schedule import planned_rotas
    today = independence.today(db, actor.department_id)
    rotas = db.execute(select(m.Workspace.id, m.Workspace.name, m.Workspace.ends_on, m.Workspace.validation['findings'].label('findings'))
                       .where(*planned_rotas(actor.department_id, today)).order_by(m.Workspace.starts_on)).all()
    return ([{**f, "workspace_id": w.id, "workspace": w.name} for w in rotas for f in w.findings or [] if f.get("rule_id")],
            max((w.ends_on for w in rotas), default=None))


def _numbers_text(line):
    return ", ".join(f"{k} {n['value']:g}" if n.get("value") is not None else k for k, n in (line.get("numbers") or {}).items()) or "no number"


# An empty list or table is said in plain words, never as the validator's text ("List should have at least 1 item").
_EMPTY_WORDS = {'weekdays': 'Choose at least one day', 'numbers': 'Give the line a number',
                'conditions': 'Add a condition or remove the empty group'}


def _check_issue(error):
    """One validation error of a checked rule, as an issue the line editor shows."""
    message = error['msg'].removeprefix('Value error, ')
    if error['type'] == 'too_short':
        message = next((_EMPTY_WORDS[x] for x in reversed(error['loc']) if x in _EMPTY_WORDS), 'Choose at least one value')
    if error['type'] == 'invalid_number_range':
        return {'field': 'definition.rule.' + '.'.join(map(str, error['loc']))[len('rule.catalogue.'):], 'message': message}
    return {'field': '.'.join(map(str, error['loc'])), 'code': 'INVALID_RULE_DEFINITION', 'message': message}


def day_words(day):
    day = date.fromisoformat(str(day))
    return f'{day.day} {day:%b %Y}'


def already_ended(given, line, today):
    """The refusal of a line whose start is so long ago that the end the app gives it has passed: it would never count."""
    if given.get('ends_on') or not line.get('ends_on') or line['ends_on'] > str(today):
        return None
    return s.LIMIT_ALREADY_ENDED.format(day=day_words(date.fromisoformat(line['ends_on']) - timedelta(days=1)))


def _by_id(lines):
    """The first line of each id."""
    found = {}
    for line in lines or []:
        found.setdefault(line['id'], line)
    return found


def _block_start(current, rule, line, today, *, stored=None):
    """(where a limit counted over one block begins when it has no first day of its own, whether it is newly written). A new
    one begins today, or with a rule that begins later; one that names the first day of its block, on that day; one with
    only an end that has passed, which is history, with its rule. A stored one that waits for its dates, sent as it was,
    begins with its rule. `stored`: the current rule's lines by id, when the caller asks for many lines."""
    from packages.domain.rule_lines import _settings, undated_quota
    old = current.definition['rule'] if current else {}
    was = (_by_id(old.get('lines')) if stored is None else stored).get(line.get('id'))
    if was is not None and all(was.get(key) == line.get(key) for key in ('starts_on', 'ends_on')) and undated_quota(old, was):
        return current.starts_on, False
    block = {**_settings(rule, line).get('block_quota', {}), **(line.get('period') or {})}
    end = line.get('ends_on') or block.get('ends_on')
    if block.get('starts_on'):
        return block['starts_on'], not end
    if end and str(end) <= str(today):
        return current.starts_on if current else today, False
    return max(today, current.starts_on) if current else today, True


def _dated_lines(current, catalogue_id, settings, given, version, today, start):
    """(the lines with the dates the app gives those without, the refusals of new ones that would already be over). The check
    and the proposal both ask here, so the dates the check names are the dates that are saved. `start`: where a line begins
    that is no limit counted over one block (`_block_start`)."""
    given = list(given)
    rule = {'id': catalogue_id, 'settings': settings or {}, 'catalogue_version': version}
    starts, is_new, ended = [], [], []
    stored = _by_id(current.definition['rule'].get('lines')) if current else {}
    for n, line in enumerate(given):
        try:
            first, new = _block_start(current, rule, line, today, stored=stored)
        except (KeyError, TypeError, ValueError, AttributeError):
            first, new = None, False  # one that cannot be read is for the validation to name
        starts.append(first)
        is_new.append(new)
    out = with_blocks(catalogue_id, settings, given, start, version, block_starts=starts)
    for n, (line, dated, new) in enumerate(zip(given, out, is_new)):
        if new and (refusal := already_ended(line, dated, today)):
            ended.append({'field': f'definition.rule.lines.{n}', 'code': 'LIMIT_ALREADY_ENDED', 'message': refusal})
    return out, ended


def _compact_reach(details):
    """Reach details as the line editor reads them (RuleCompactReach): the rows of one line together, and people, clinics
    and places grouped by the filters that matched them. Only what an unsaved line cannot know is left out: its counts."""
    lines = {}
    for row in details['lines']:
        sides = lines.setdefault(row['line_id'], {'people': {}, 'clinics': {}, 'places': {}})
        for side, key in (('people', 'person_id'), ('clinics', 'service_id'), ('places', 'location_id')):
            for item in row[side]:
                paths, count = sides[side].get(item[key], ((), item.get('count')))
                # Counted for each when any counting bucket of the line counts it so.
                sides[side][item[key]] = (item['matched_paths'] if not paths else {*paths, *item['matched_paths']},
                                          'each' if 'each' in (count, item.get('count')) else count)
    ids = sorted({ident for sides in lines.values() for found in sides.values() for ident in found})
    position = {ident: n for n, ident in enumerate(ids)}

    def grouped(found):
        groups = {}
        for ident, (paths, count) in sorted(found.items()):
            groups.setdefault((tuple(sorted(paths)), count), []).append(position[ident])
        return [{'matched_paths': list(paths), 'count': count, 'at': at} for (paths, count), at in groups.items()]
    return {'ids': ids, 'lines': [{'line_id': line_id, **{side: grouped(found) for side, found in sides.items()}}
                                  for line_id, sides in lines.items()]}


def _say_leavers(db, actor, found, current, definition, ends_on):
    """Who leaves or joins a mandatory line against the version in force: the same words in every answer to a person.
    The lines are the checked ones; an answer that names an issue may have none, so that is asked first."""
    from .rule_leavers import of_proposal
    if not found['issues'] and not found['duplicates']:
        checked = {**definition, 'rule': {**definition['rule'], 'lines': found['lines']}}
        found['leavers'] = of_proposal(db, actor, checked, [current] if current else [], ends_on)


def check(db, actor, catalogue_id, body, *, display_strengths=False, reach_preview=True, include_leavers=True):
    """What a catalogue rule with these lines would do, before anything is saved: duplicates (the same line twice on
    overlapping dates and days), overlaps (a more specific line outranking another, for how many people today, and what
    changes), warnings (a narrower safety line weaker than a broader one: the broader still binds; lines of equal tier
    that both apply to people today) and issues (each line through the old schemas and the solver). Pure.
    `reach_preview`: False leaves out whom each line reaches, for a caller that reads only the findings; what cannot be worked
    out is still refused."""
    from packages.contracts.rule_catalogue import catalogue_entry
    require_role(actor, "admin", "coordinator", "approver")
    entry = catalogue_entry(catalogue_id, body.get("catalogue_version", 1))
    require(entry is not None, "NOT_FOUND", "Not a rule in the catalogue", 404)
    context = s.RuleCatalogueCheckContext.model_validate(
        {'day': body.get('day'), 'reply': body.get('reply', 'full')}) if display_strengths else None
    preview = None
    if catalogue_id == 'team_leads' and body.get('legacy_effective_on'):
        from .leadership import conversion_plan
        preview = conversion_plan(db, actor, s.LegacyLeadCheckInput.model_validate(
            {'legacy_effective_on': body['legacy_effective_on']}).legacy_effective_on)
        body = {**body, 'lines': preview['lines']}
    incremental = body.get('reply') == 'incremental'
    # Incremental editor replies still run the complete checker. The only
    # focused work is the heavy reach detail projection, which is independent
    # per line. A client base is accepted only when it names the same ordered
    # line ids and differs in exactly the requested line ids. Anything else
    # fails closed to a normal compact reply.
    incremental_base = body.get('incremental_base') if incremental else None
    given_lines = body.get('lines') if isinstance(body.get('lines'), list) else []
    # The check route accepts a raw JSON object. Reject malformed line arrays
    # before any helper assumes a mapping and would otherwise raise HTTP 500.
    if not isinstance(body.get('lines'), list) or not all(isinstance(line, dict) for line in given_lines):
        raise Problem(422, 'INVALID_RULE_LINES', 'Each rule line must be an object')
    base_lines = incremental_base.get('lines') if isinstance(incremental_base, dict) else None
    changed_ids = incremental_base.get('changed_line_ids') if isinstance(incremental_base, dict) else None
    valid_incremental = (isinstance(base_lines, list) and isinstance(changed_ids, list) and changed_ids
                         and all(isinstance(x, str) for x in changed_ids)
                         and all(isinstance(x, dict) for x in base_lines)
                         and len(base_lines) == len(given_lines)
                         and [x.get('id') for x in base_lines] == [x.get('id') for x in given_lines]
                         and len({x.get('id') for x in base_lines}) == len(base_lines)
                         and len({x.get('id') for x in given_lines}) == len(given_lines)
                         and len(changed_ids) == 1
                         and changed_ids[0] in [x.get('id') for x in given_lines]
                         and all(x.get('id') for x in base_lines)
                         and sum(a != b for a, b in zip(base_lines, given_lines)) == 1
                         and given_lines[[x.get('id') for x in given_lines].index(changed_ids[0])] !=
                         base_lines[[x.get('id') for x in base_lines].index(changed_ids[0])])
    if incremental and not valid_incremental:
        incremental = False
    want_reach = reach_preview and (preview is not None or bool(body.get('reach_preview', True)))
    # A focused reach projection is allowed only with the server-issued base
    # metadata. Missing or stale metadata must receive the complete compact
    # reach response, while reach_preview=false still omits reach entirely.
    # Incremental requests compute the complete compact reach projection first.
    # Revision and fingerprint validation happens after that computation, before
    # the response is projected into changed and cleared rows.
    reach_line_id = (body.get('reach_line_id')
                     if want_reach and isinstance(body.get('reach_line_id'), str) and body.get('reach_line_id') else None)
    result = _check(db, actor, entry, body, reach_preview=want_reach, reach_refusals=not want_reach,
                    strength_context=context, reach_line_id=reach_line_id,
                    check_day=context.day if context is not None else None)
    if context is not None and context.reply in ('compact', 'incremental') and 'reach_details' in result:
        result['reach_details'] = _compact_reach(result['reach_details'])
    if preview is not None:
        return {**result, **preview}
    # The leaver answer is part of the safety check, not the optional reach projection. Keep it in compact
    # answers as well so bulk callers and proposal gates say the same thing as the full editor check.
    current = catalogue_version(db, actor, catalogue_id, 'active')
    if include_leavers:
        _say_leavers(db, actor, result, current, {**(current.definition if current else {}), 'rule': {
            'kind': 'catalogue', 'id': catalogue_id, 'catalogue_version': body.get('catalogue_version', 1), 'on': body.get('on', True),
            'settings': body.get('settings') or {}}}, current and current.ends_on)
    from apps.api.errors import incompatible_supervision
    result['issues'] = [*result['issues'], *(
        {'field': f'lines.{n}.settings', 'code': 'SUPERVISION_READ_ONLY',
         'message': f'Line {n + 1}: weekly rounds and individual spread settings are read-only in this version, '
                    'so this rule cannot be changed here. Keep the existing rule as it is'}
        for n, line in enumerate(body.get('lines') or []) if incompatible_supervision(line))]
    current = catalogue_version(db, actor, catalogue_id, 'active')
    if body.get('include_affected_drafts') and not result['issues'] and not result['duplicates']:
        from .rule_effects import affected_workspaces
        candidate = m.Policy(id=m.uid(), department_id=actor.department_id, kind='catalogue', status='proposed', active=True,
            starts_on=current.starts_on if current else independence.today(db, actor.department_id),
            ends_on=current.ends_on if current else None, definition={
                **(current.definition if current else {}),
                'balance_between_people': body.get('balance_between_people', True),
                'merged_ids': [current.id] if current else [],
                'rule': {'kind': 'catalogue', 'id': catalogue_id, 'catalogue_version': body.get('catalogue_version', 1),
                         'on': body.get('on', True), 'settings': body.get('settings') or {}, 'lines': result['lines']}})
        result['affected_drafts'] = [{'workspace_id': w.id, 'name': w.name, 'revision': w.revision,
            'starts_on': str(w.starts_on), 'ends_on': str(w.ends_on)} for w in affected_workspaces(
                db, actor, [candidate], options=(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))]
    if context is not None and context.reply in ('compact', 'incremental'):
        department = db.get(m.Department, actor.department_id)
        organisation = db.get(m.Organisation, department.organisation_id) if department else None
        revision = {
            'department_revision': department.revision if department else None,
            'catalogue_revision': department.catalogue_revision if department else None,
            'organisation_revision': organisation.revision if organisation else None,
            'input_revision': organisation.input_revision if organisation else None,
            'availability_revision': organisation.availability_revision if organisation else None,
            'policy_id': current.id if current else None,
            'policy_revision': current.revision if current else None,
        }
        inputs = {'catalogue_version': body.get('catalogue_version', 1), 'day': body.get('day'),
                  'on': body.get('on', True), 'settings': body.get('settings') or {},
                  'balance_between_people': body.get('balance_between_people', True),
                  'legacy_effective_on': body.get('legacy_effective_on'),
                  'reach_preview': bool(want_reach)}
        fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()
        result['check_revision'] = revision
        result['check_fingerprint'] = fingerprint
        result['check_inputs'] = inputs
    if body.get('reply') == 'incremental':
        # Evaluate the complete rule first. Only this final projection is
        # incremental, so global findings and cross-line cascades cannot be
        # lost when a focused line is edited.
        base_revision = incremental_base.get('check_revision') if isinstance(incremental_base, dict) else None
        base_fingerprint = incremental_base.get('check_fingerprint') if isinstance(incremental_base, dict) else None
        applied = bool(valid_incremental and base_revision == revision and base_fingerprint == fingerprint)
        if applied:
            base = incremental_base or {}
            patch = {'maps': {}, 'lines': {'changed': [], 'cleared': []}}
            fresh_lines = {line.get('id'): line for line in result.get('lines', [])
                           if isinstance(line, dict) and line.get('id')}
            old_lines = {line.get('id'): line for line in base.get('checked_lines', base.get('lines', []))
                         if isinstance(line, dict) and line.get('id')}
            patch['lines'] = {'changed': [line for ident, line in fresh_lines.items()
                                         if old_lines.get(ident) != line],
                              'cleared': sorted(set(old_lines) - set(fresh_lines))}
            result['lines'] = patch['lines']['changed']
            for key in ('reach', 'reach_details', 'applied_strengths', 'strength_changes', 'inherited',
                        'relations', 'line_replaces', 'line_holds_again', 'dated', 'line_specificity'):
                if key == 'reach_details':
                    if key not in result:
                        continue
                    old_rows = {row.get('line_id'): row for row in (base.get(key) or {}).get('lines', [])
                                if isinstance(row, dict) and row.get('line_id')}
                    fresh_rows = {row.get('line_id'): row for row in (result.get(key) or {}).get('lines', [])
                                  if isinstance(row, dict) and row.get('line_id')}
                    detail_patch = {'changed': [row for ident, row in fresh_rows.items()
                                                if old_rows.get(ident) != row],
                                    'cleared': sorted(set(old_rows) - set(fresh_rows)),
                                    'ids': (result.get(key) or {}).get('ids', [])}
                    patch['maps'][key] = detail_patch
                    result[key] = {'ids': detail_patch['ids'], 'lines': detail_patch['changed']}
                    continue
                old_map = base.get(key) if isinstance(base.get(key), dict) else {}
                fresh_map = result.get(key) if isinstance(result.get(key), dict) else {}
                changed = {ident: value for ident, value in fresh_map.items()
                           if old_map.get(ident) != value}
                patch['maps'][key] = {'changed': changed,
                                      'cleared': sorted(set(old_map) - set(fresh_map))}
                result[key] = changed
            result['incremental_patch'] = patch
        result['incremental'] = {'applied': applied,
                                 'changed_line_ids': changed_ids if applied else [],
                                 'reason': None if applied else 'base_mismatch'}
    return result


COMPANION_NO_SUPERVISED_DUTY = ('Adds no cover yet: none of the duty types this line covers has supervision set up. '
                                'Set up supervision on a duty type it covers')
COMPANION_NO_QUALIFIED_SUPERVISOR = ('Adds no cover yet: nobody who triggers this line can supervise on the duty types '
                                     'it covers. Give a trigger person the supervising skill, or change who triggers cover')


def _companion_affected_sessions(data, rule, scope, a, b, *, limit=100):
    """Concrete, bounded session evidence for a companion line before approval."""
    from packages.domain.conditions import cover_trigger_ids, scope_matches_throughout
    from packages.domain.validation import session_scope
    from packages.domain.role_equivalence import role_equivalence_applies
    from packages.domain.time import aware
    from packages.domain.recurrence import inactive
    sessions = []
    for shift in data.get('shifts') or ():
        if inactive(shift):
            continue
        start, end = aware(shift['start']), aware(shift['end'])
        if start >= end or end <= a or b <= start:
            continue
        lo, hi = max(start, a), min(end, b)
        if not scope_matches_throughout(
                data, session_scope(scope), None, shift, lo, hi):
            continue
        people = [p.get('person_id') for p in shift.get('participants') or ()
                  if p.get('person_id')]
        triggers = sorted(cover_trigger_ids(data, rule, shift, people))
        if not triggers:
            continue
        equivalence = any(
            role_equivalence_applies(data, pid, shift, target['target_rank_id'], lo, hi,
                                     parent_policy=policy)
            for pid in triggers
            for policy in data.get('policies') or ()
            for target in ((policy.get('definition') or {}).get(
                'role_equivalence_policies') or ())
            if target.get('target_rank_id')
        )
        sessions.append({
            'session_id': shift['id'], 'start': start.isoformat(),
            'end': end.isoformat(),
            'service_ids': list(shift.get('service_ids') or ()),
            'duty_type_id': shift.get('assignment_type_id'),
            'trigger_person_ids': triggers,
            'companion_role': 'supervisor', 'equivalence_applies': equivalence,
        })
        if len(sessions) >= limit:
            break
    return sessions


def _companion_supervision_warnings(db, actor, data, row, lines, a, b):
    """Per-supervisor Companion cover lines that would add no cover: they never block a proposal, so supervision
    or skills can follow the rule (issue 2197). The validator and schedulers stay as they are. As on a duty, anyone
    in the department may trigger cover (a line's who picks the companions it counts), on that line's own dates."""
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo
    from apps.api.snapshots import generation_role_bindings, UNPUBLISHED_ROTA_STATES
    from packages.domain.conditions import companion_supervision_preview, has_session_lines
    from packages.domain.rule_lines import expand
    from packages.domain.time import dated_span
    zone = data['organisation']['timezone']
    position = {line['id']: n for n, line in enumerate(lines)}
    found, seen = [], set()
    for copy in expand(row, outrank=False):
        rule, line_id = copy['definition']['rule'], copy['template_line'].get('id')
        if rule.get('kind') != 'minimum_cover' or rule.get('companion_count') != 'supervisor' or line_id in seen:
            continue
        seen.add(line_id)
        # The line's own dates, clipped to the checked period, as the reach preview reads them.
        lo, hi = dated_span(copy, a, b, zone)
        if not copy.get('active', True) or lo >= hi:
            continue
        inputs = data
        if has_session_lines(rule.get('when_conditions'), {'roles'}):
            local = ZoneInfo(zone)
            period = SimpleNamespace(department_id=actor.department_id, starts_on=lo.astimezone(local).date(),
                                     ends_on=hi.astimezone(local).date())
            inputs = {**data, 'staffing_role_bindings': generation_role_bindings(db, period)}
        # The draft line is the authority during an unsaved check. Keep active
        # policy rows beside it so scoped equivalence is evaluated with its owner.
        draft_policy = {**row, 'status': 'active', 'active': True}
        preview_data = {**inputs, 'policies': [
            *[policy for policy in inputs.get('policies') or () if policy.get('id') != row.get('id')],
            draft_policy]}
        if not data.get('shifts'):
            from apps.api.snapshots import shift_records
            preview_rows = db.scalars(
                select(m.Shift).join(
                    m.Workspace, m.Workspace.id == m.Shift.workspace_id).where(
                    shared_clause(),
                    m.Workspace.department_id == actor.department_id,
                    m.Workspace.archived_at.is_(None),
                    m.Workspace.status.in_(UNPUBLISHED_ROTA_STATES),
                    m.Shift.cancelled.is_(False),
                    m.Shift.auto_closed.is_(False),
                    m.Shift.start < hi, m.Shift.end > lo).order_by(
                        m.Shift.start, m.Shift.id).limit(101))
            preview_data = {**preview_data, 'shifts': shift_records(db, preview_rows)}
        affected_sessions = _companion_affected_sessions(
            preview_data, rule, copy['definition']['scope'], lo, hi)
        supervised, qualified = companion_supervision_preview(
            preview_data, rule, copy['definition']['scope'], actor.department_id,
            data['people'], lo, hi, equivalence_policy=draft_policy)
        for kind, message, applies in (('companion_no_supervised_duty', COMPANION_NO_SUPERVISED_DUTY, not supervised),
                                       ('companion_no_qualified_supervisor', COMPANION_NO_QUALIFIED_SUPERVISOR, not qualified)):
            if applies:
                found.append({'kind': kind, 'line': position[line_id],
                              'line_id': line_id, 'message': message,
                              'affected_sessions': affected_sessions})
        if affected_sessions and not any(item['line_id'] == line_id for item in found):
            found.append({'kind': 'companion_affected_sessions', 'line': position[line_id],
                          'line_id': line_id,
                          'message': 'Affected sessions shown before approval',
                          'affected_sessions': affected_sessions})
    return found


def _fixed_places(tree, locations):
    """The places (with everything inside them) a line's Where limits it to; None: any place."""
    from packages.domain.fairness import places_within
    if not tree:
        return None
    limits = [_fixed_places(c, locations) if 'conditions' in c else
              set(places_within(locations, c['values'])) if c['field'] == 'location_ids' and c.get('op', 'any') in ('any', 'is') else None
              for c in tree.get('conditions') or ()]
    if tree.get('match', 'all') != 'all':
        return None if not limits or None in limits else set().union(*limits)
    limits = [places for places in limits if places is not None]
    return set.intersection(*limits) if limits else None


def _split_order_warnings(db, actor, data, row, lines, would, a, b, *, active_rows=None):
    """Mandatory placement-order lines whose positions are never compared with others that rank the same people.

    Positions are compared only inside one rule and one order scope (fill_priority.mandatory_order_groups). A department
    has one rule that can hold a mandatory order, so a split is either two order scopes inside it or another active rule
    that also ranks places. Nothing is merged: the author decides."""
    from packages.contracts.rule_catalogue import catalogue_entry
    from packages.domain.fill_priority import allocation_order_rules
    from packages.domain.rule_lines import _overlap, expand

    def order_lines(policy):
        return [c for c in allocation_order_rules(expand(policy, outrank=False)) if c.get('active', True)]

    def scope_of(copy):
        return copy['definition']['rule'].get('order_scope', 'location')

    def places(copy):
        return None if scope_of(copy) == 'department' else _fixed_places(where[copy['template_line']['id']], data['locations'])

    def shared(ours, theirs, reached):
        """People both lines rank at places and dates they have in common."""
        here, there = places(ours), places(theirs)
        if (here is not None and there is not None and not here & there
                or not _overlap((ours.get('starts_on'), ours.get('ends_on')), (theirs.get('starts_on'), theirs.get('ends_on')))):
            return set()
        return would.get(ours['template_line']['id'], set()) & reached.get(theirs['template_line']['id'], set())

    mine = [c for c in order_lines(row) if c['definition']['severity'] == 'mandatory']
    if not mine:
        return []
    position = {line['id']: n for n, line in enumerate(lines)}
    where = {line['id']: line.get('where') for line in lines}
    found = []

    def warn(ours, people, message, **other):
        line_id = ours['template_line']['id']
        found.append({'kind': 'split_order', 'line': position[line_id], 'line_id': line_id, 'people': len(people),
                      'message': message.format(people=f"{len(people)} of the same {'person' if len(people) == 1 else 'people'}"),
                      **other})

    for ours in mine:
        for theirs in mine:
            if scope_of(ours) != scope_of(theirs) and (people := shared(ours, theirs, would)):
                other_id = theirs['template_line']['id']
                warn(ours, people, 'Another mandatory line ranks {people} with a different order scope. Positions are only '
                     'compared within one order scope, so neither order is checked against the other. Give both lines the '
                     'same order scope to rank their places together', other=position[other_id], other_id=other_id)
    others = (active_rows if active_rows is not None
              else [record(policy) for policy in policies_with_status(db, actor, 'active')
                    if policy.active and not policy.definition.get('workspace_id')])
    for other in others:
        rule = other['definition']['rule']
        if rule['kind'] == 'catalogue':
            entry = catalogue_entry(rule['id'], rule.get('catalogue_version', 1))
            if rule['id'] == row['definition']['rule']['id'] or 'session_priority' not in (entry or {}).get('numbers', {}):
                continue
        elif rule['kind'] == 'allocation_preference' and rule.get('session_priority'):
            try:
                entry_id, own = migration.lines_of(other)
            except (migration.Kept, ValueError, KeyError):
                continue  # Rules that cannot be read as lines are listed apart on the Rules page.
            other = {**other, 'definition': {**other['definition'], 'rule': {'kind': 'catalogue', 'id': entry_id, 'lines': own}}}
        else:
            continue
        [other] = _tagged(data, [other])
        theirs = order_lines(other)
        where.update({line['id']: line.get('where') for line in other['definition']['rule']['lines'] if line['id'] not in where})
        reached = _reach(data, [other], a, b, include_held=False)[0] if theirs else {}
        for ours in mine:
            if people := set().union(*(shared(ours, copy, reached) for copy in theirs)):
                warn(ours, people, 'Another rule, “' + other['name'].replace('{', '{{').replace('}', '}}') + '”, also ranks places '
                     'for {people}. Positions are only compared within one rule, so this mandatory order is not checked '
                     'against it. To rank these places together, put the lines in one rule',
                     other_rule_id=other['id'], other_rule_name=other['name'])
    return found


def _check_window(rule, today):
    """[first, last) dates covering all lines of `rule`, matching POST /check."""
    from packages.domain.rule_lines import when
    spans = [when(rule, line) for line in rule.get('lines') or ()]
    bounds = [bound for span in spans for bound in span if bound]
    firsts = [start for start, _ in spans if start]
    lasts = [end for _, end in spans if end]
    today_str = today.isoformat()
    first = min(bounds) if bounds else today_str
    last = max(lasts) if lasts else (date.fromisoformat(str(first)) + timedelta(days=1)).isoformat()
    if first >= last and bounds:
        first, last = min(bounds), max(bounds)
    if any(start is None and (end is None or str(end) > today_str) for start, end in spans) and str(first) > today_str:
        first = today_str
    if any(end is not None and str(end) == str(first) and (start is None or str(start) < str(first)) for start, end in spans):
        first = (date.fromisoformat(str(first)) - timedelta(days=1)).isoformat()
    if firsts and str(max(firsts)) >= str(last):
        last = (date.fromisoformat(str(max(firsts))) + timedelta(days=1)).isoformat()
    if str(last) <= str(first):
        if firsts:
            last = (date.fromisoformat(str(first)) + timedelta(days=1)).isoformat()
        else:
            first = (date.fromisoformat(str(last)) - timedelta(days=1)).isoformat()
    return date.fromisoformat(str(first)), date.fromisoformat(str(last))


def _collect_warnings(db, actor, entry, untagged_rule, row, once, data, near, would, a, b, today,
                      compared, copies, by_number, both, inherited_now, *, replaced=(), stored=False,
                      ends_on=None, previous_ids=None, strengths=None, active_rows=None):
    """All check warnings for a catalogue rule: shared between POST /check and saved-rule catalogue reads."""
    from packages.domain.rule_conflicts import cannot_be_met
    from packages.domain.rule_lines import _quota_block, contradictions, ending_facts, weaker_lines
    from packages.domain.rule_no_effect import covered_words, without_effect
    from packages.domain.quotas import session_unit_bound_warning
    catalogue_id = entry['id']
    rule = row['definition']['rule']
    lines = untagged_rule['lines']
    warnings = []
    warnings.extend(_pool_shortfall_warnings(entry, rule, lines, would, data=data, a=a, b=b))
    for n, line in enumerate(lines):
        block = _quota_block(rule, line)
        numbers = line.get('numbers') or {}
        minimum = (numbers.get('min') or {}).get('value')
        maximum = (numbers.get('max') or {}).get('value')
        detail = session_unit_bound_warning(data, block, minimum, maximum)
        if detail is not None:
            quantum = detail['quantum']
            warnings.append({
                'kind': 'unsatisfiable_quota_bound',
                'line': n,
                'line_id': line['id'],
                'minimum': minimum,
                'maximum': maximum,
                'quantum': quantum,
                'message': (f"Line {n + 1} requires between {minimum:g} and {maximum:g} session units, "
                            f"but configured duty types advance in increments of {quantum:g}; choose a realizable bound."),
            })
    if catalogue_id == 'companion_cover':
        warnings.extend(_companion_supervision_warnings(db, actor, data, row, lines, a, b))
    if catalogue_id == 'allocation_order':
        warnings.extend(_split_order_warnings(db, actor, data, row, lines, would, a, b, active_rows=active_rows))
    # Staffing lines no session can meet together: a warning, never a refusal. Once for each line that needs people.
    for x in cannot_be_met(once, data, today, numbers=[n + 1 for n in compared]):
        ids = [lines[n]['id'] for n in compared]
        warnings.append({'kind': 'impossible', 'line': compared[x['line']], 'line_id': ids[x['line']], 'other_id': ids[x['others'][0]['line']],
                         **({'needs': [{'line': compared[m['line']], 'line_id': ids[m['line']], 'number': m['number'], 'need': m['need']}
                                       for m in x['needs']]} if 'needs' in x else {}),
                         'others': [{'line_id': ids[o['line']], 'limit': o['limit']} for o in x['others']],
                         'message': x['message'], **{k: x[k] for k in ('number', 'need', 'first_day')},
                         'choices': [{'kind': c['kind'], 'lines': [{'line_id': ids[l['line']], **{k: l[k] for k in ('number', 'from', 'to')}}
                                                                   for l in c['lines']]} for c in x['choices']]})
    # A blank number taken from a broader line that contradicts the line's own (as Needs attention reads it).
    for at, bad, got in (contradictions(once, would) if inherited_now else []):
        n = compared[at]
        source = next(i for i, x in enumerate(lines) if x['id'] == got[bad[0]]['from'])
        warnings.append({'kind': 'inherits', 'line': n, 'line_id': lines[n]['id'], 'other': source, 'other_id': lines[source]['id'],
                         'numbers': bad, 'inherited': {k: got[k]['value'] for k in bad},
                         'message': f'Line {n + 1} inherits ' + ' and '.join(f"{k} {got[k]['value']:g}" for k in bad)
                                    + f' from line {source + 1}, which contradicts its own numbers; choose ' + ' and '.join(
                                        {'max': 'No limit', 'min': 'No minimum'}.get(k, f'No {k}') for k in bad)})
    # A person may type an end that has passed, as history. A new mandatory limit with one says so before it is proposed.
    if previous_ids is not None:
        strengths = strengths or {}
        warnings.extend({'kind': 'already_ended', 'line': n, 'line_id': line['id'], 'message': f"Already ended on {day_words(ending_facts(line, today)['last_day'])}"}
                        for n, line in enumerate(lines) if line['id'] not in previous_ids and line.get('ends_on') and line['ends_on'] <= str(today)
                        and any((number['level'] or 'mandatory' in (strengths.get(line['id'], {}).get(key) or ['mandatory']) and 'mandatory') == 'mandatory'
                                and (number['value'] is not None or key == 'apply') for key, number in line['numbers'].items()))
    warnings.extend(rule_numbers.check_warnings(db, actor, untagged_rule, today, replaced, stored=stored, ends_on=ends_on))
    for k, n, count, first_day in both:
        when_text = 'today' if first_day == today else f'from {day_words(first_day)}'
        warnings.append({'kind': 'both', 'line': n, 'line_id': lines[n]['id'], 'other': k, 'other_id': lines[k]['id'], 'people': count,
                         **({'from': first_day.isoformat()} if first_day != today else {}),
                         'message': f"Lines {k + 1} and {n + 1} both apply to {count} {'person' if count == 1 else 'people'} {when_text}: "
                                    'neither is more specific, so each of their numbers holds'})
    for n, k, weaker in weaker_lines(row, would):
        warnings.append({'kind': 'weaker', 'line': n, 'line_id': lines[n]['id'], 'broader': k, 'other': k, 'other_id': lines[k]['id'],
                         'message': f"Line {n + 1} is narrower but weaker than line {k + 1} ({', '.join(weaker)}): "
                                    f'safety lines all apply, so line {k + 1} still binds'})
    # A line that a must of the same rule always comes before, such as an exception that never helps.
    said = {(w['line'], w['other']) for w in warnings if w['kind'] == 'weaker'} | {pair for k, n, _, _ in both for pair in ((k, n), (n, k))}
    maybe = _maybe_covered(once, near, by_number, today)
    for at, found in (without_effect(once, lambda: _on_every_day(db, actor, once, today, near if once is row else None),
                                     {ident: place.get('parent_id') for ident, place in (data.get('locations') or {}).items()},
                                     only=set(maybe)) if maybe else {}).items():
        n, first_map = compared[at], {key: [compared[k] for k in ks] for key, ks in found.items()}
        behind = sorted({k for ks in first_map.values() for k in ks})
        if not any((n, k) in said for k in behind):
            warnings.append({'kind': 'no_effect', 'line': n, 'line_id': lines[n]['id'], 'other': behind[0], 'other_id': lines[behind[0]]['id'],
                             'behind': [lines[k]['id'] for k in behind], 'numbers': sorted(first_map),
                             'message': covered_words(lines, first_map) + ', as planned today'})
    return [w for w in warnings if w.get('line') not in copies and w.get('other') not in copies]


def _saved_rule_warnings(db, actor, entry, raw_policy, tagged_policy, visible_lines, day,
                         data, clean_data, a, b, would, by_number, inherited_now, active_rows, period_cache):
    """Saved rule check warnings for GET /api/rules/catalogue, reusing catalogue inputs on the common undated window."""
    from packages.domain.rule_lines import duplicates as same_lines, inherited, outranking_by_number
    raw_rule = raw_policy['definition']['rule']
    all_lines = raw_rule.get('lines') or []
    same_lines_list = len(visible_lines) == len(all_lines)
    if same_lines_list:
        untagged_rule = raw_rule
        rule_row = {**tagged_policy, 'starts_on': '2000-01-01', 'ends_on': None}
        use_by_number = by_number
        use_inherited = inherited_now
    else:
        visible_ids = {line['id'] for line in visible_lines}
        untagged_rule = {**raw_rule, 'lines': visible_lines}
        tagged_lines = [line for line in tagged_policy['definition']['rule']['lines'] if line['id'] in visible_ids]
        rule_row = {**tagged_policy, 'starts_on': '2000-01-01', 'ends_on': None,
                    'definition': {**tagged_policy['definition'], 'rule': {
                        **tagged_policy['definition']['rule'], 'lines': tagged_lines}}}
        use_by_number = None
        use_inherited = None
    first, last = _check_window(untagged_rule, day)
    if first == day and last == day + timedelta(days=1):
        rule_people, rule_data, rule_a, rule_b, rule_would = data, clean_data, a, b, would
    else:
        key = (first, last)
        if key not in period_cache:
            from .policies import people_period
            p_inputs, p_a, p_b = people_period(db, actor, first, last)
            p_clean = {k: v for k, v in p_inputs.items() if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}
            period_cache[key] = (p_inputs, p_clean, p_a, p_b)
        rule_people, rule_data, rule_a, rule_b = period_cache[key]
        raw_visible_row = {**raw_policy, 'starts_on': '2000-01-01', 'ends_on': None,
                           'definition': {**raw_policy['definition'], 'rule': untagged_rule}}
        [rule_row] = _tagged(rule_data, [raw_visible_row])
        rule_would, _ = _reach(rule_data, [rule_row], rule_a, rule_b, include_held=False)
        use_by_number = None
        use_inherited = None
    duplicate_pairs = same_lines(untagged_rule)
    copies = {n for _, n in duplicate_pairs}
    compared = [n for n in range(len(visible_lines)) if n not in copies]
    tagged_lines = rule_row['definition']['rule']['lines']
    once = rule_row if not copies else {**rule_row, 'definition': {**rule_row['definition'], 'rule': {
        **rule_row['definition']['rule'], 'lines': [tagged_lines[n] for n in compared]}}}
    near = {'data': rule_people, 'first': first, 'a': rule_a, 'b': rule_b, 'would': rule_would}
    effective_by_number = use_by_number if use_by_number is not None and not copies else outranking_by_number(once)
    effective_inherited = use_inherited if use_inherited is not None and not copies else inherited(once, rule_would)
    both = _both_in_time(db, actor, once, day, near, same=[] if rule_row['definition']['rule'] == untagged_rule else None)
    both = [(compared[k], compared[n], count, first_day) for k, n, count, first_day in both]
    return _collect_warnings(
        db, actor, entry, untagged_rule, rule_row, once, rule_data, near, rule_would, rule_a, rule_b, day,
        compared, copies, effective_by_number, both, effective_inherited,
        replaced=[raw_policy['id']], stored=False, ends_on=raw_policy.get('ends_on'), active_rows=active_rows)


def _pool_shortfall_warnings(entry, rule, lines, would, *, active_only=None,
                             data=None, a=None, b=None):
    from packages.contracts.rule_catalogue import slot_for_number, staffing_pool_message
    from packages.domain.conditions import with_tags

    # Period projections can carry the tag table while their person rows still
    # lack the materialized membership facts used by staffing-pool selectors.
    # ``with_tags`` mutates its input, so isolate this warning-only view from
    # the shared catalogue snapshot before materializing it.
    pool_data = with_tags(copy.deepcopy(data)) if data is not None else None
    found = []
    for n, line in enumerate(lines):
        if active_only is not None and not active_only(line):
            continue
        minimum = line['numbers'].get('min') or {}
        if minimum.get('value') is None or minimum.get('level') == 'off':
            continue
        slot = slot_for_number(entry, 'min', rule, line, line['numbers'])
        if slot['kind'] not in {'minimum_cover', 'team_lead_requirement', 'handover_overlap'}:
            continue
        # Union over the line's effective dates is a cheap, conservative upper bound.
        pool_people = set(would.get(line['id'], ()))
        if pool_data is not None and a is not None and b is not None:
            from packages.domain.leadership import catalogue_staffing_pool
            from packages.domain.rule_lines import scope_of
            from packages.domain.time import dated_span
            zone = pool_data['organisation']['timezone']
            lo, hi = dated_span(line, a, b, zone)
            pool_people = catalogue_staffing_pool(
                pool_data, pool_people, scope_of(line), lo, hi, rule=rule, line=line)
        pool = len(pool_people)
        required = 2 if slot['kind'] == 'handover_overlap' else minimum['value']
        if required > pool:
            found.append({'kind': 'pool_shortfall', 'line': n, 'line_id': line['id'],
                          'required': required, 'eligible_people': pool,
                          'message': staffing_pool_message(entry['name'], required, pool)})
    return found


def _check(db, actor, entry, body, people=None, reach_preview=False, *, reach_refusals=False, policy_ends_on=None,
           stored=False, strength_context=None, reach_line_id=None, relations_only=False, check_day=None):
    """`relations_only`: just how each line relates to the broader ones, for a reader of nothing else (`review`)."""
    from pydantic import ValidationError
    from packages.domain.rule_lines import counting_attention, inherited, ends_after_block_year, outranking_by_number, shadowed_lines, tier, winning_today
    from packages.domain.solver_rules import definition_issues
    from . import independence
    catalogue_id = entry["id"]
    from packages.domain.rule_lines import default_line_strengths, line_relations, uncounted_elsewhere
    # A detail/check request may explicitly inspect a future catalogue day. Keep
    # the check's effective day aligned with the catalogue and reach projections,
    # instead of silently evaluating the line against the server's calendar day.
    today = check_day or independence.today(db, actor.department_id)
    strength_day = (strength_context.day or today) if strength_context is not None else None
    # Only new omitted levels acquire defaults; sparse historical lines keep their stored meaning.
    current = catalogue_version(db, actor, catalogue_id, 'active')
    previous = {line['id']: line for line in current.definition['rule'].get('lines') or []} if current else {}
    previous_ids = previous.keys()
    given = _kept_safety_numbers(entry, body, body.get("lines") or [], previous)
    lines, ended = _dated_lines(current, catalogue_id, body.get("settings"), given, entry.get("catalogue_version", 1), today, today)
    dated = {line["id"]: [line["starts_on"], line["ends_on"]] for line, was in zip(lines, given) if isinstance(line, dict) and isinstance(was, dict)
             and (line.get("starts_on"), line.get("ends_on")) != (was.get("starts_on"), was.get("ends_on"))}
    try:
        value = s.PolicyDefinition.model_validate({'balance_between_people': body.get('balance_between_people', True),
                                                 "rule": {"kind": "catalogue", "id": catalogue_id, "catalogue_version": entry.get("catalogue_version", 1), "on": body.get("on", True),
                                                            "settings": body.get("settings") or {}, "lines": lines}},
                                                 context={'authoring': not stored, 'stored_quota': stored})
    except ValidationError as error:
        if not stored and any(e['type'] == s.BALANCE_SHARE_OFFERED_METRIC for e in error.errors()):
            raise
        return {"duplicates": [], "overlaps": [], "line_overlaps": {}, "line_replaces": {}, "line_holds_again": {}, "warnings": [], "counting_attention": [], "dated": dated, "block_years": [], "inherited": {},
                "issues": [_check_issue(e) for e in error.errors(include_input=False, include_url=False)]}
    definition = value.model_dump(mode="json")
    lines = definition["rule"]["lines"]
    counting = counting_attention({'definition': definition, 'ends_on': policy_ends_on})
    from packages.domain.rule_lines import duplicates as same_lines
    issues = ended + definition_issues(value, stored_quota=stored)
    if not stored:
        from packages.contracts.rule_catalogue import UNCOUNTED_ELSEWHERE, counting_change
        issues += [{'field': f'definition.rule.lines.{n}.numbers.max', 'code': 'COUNTING_MODE_CHANGE',
                    'message': f'Line {n + 1}: {issue}'} for n, line in enumerate(lines) if line['id'] in previous
                   and (issue := counting_change(current.definition['rule'], previous[line['id']], definition['rule'], line))]
    if not stored and not issues:
        # A pair already in force is listed for review instead (rule_lines.attention), so other lines can still be edited.
        saved = current.definition['rule'].get('lines') or [] if current else []
        kept = {(saved[n]['id'], saved[k]['id']) for n, k in uncounted_elsewhere(record(current))} if saved else set()
        issues += [{'field': f'definition.rule.lines.{n}.numbers.max', 'code': 'COUNTING_MODE_CHANGE',
                    'message': f'Line {n + 1}: {UNCOUNTED_ELSEWHERE.format(line=k + 1)}'}
                   for n, k in uncounted_elsewhere({'id': current.id if current else '00000000-0000-4000-9000-000000000000',
                                                    'definition': definition})
                   if (lines[n]['id'], lines[k]['id']) not in kept]
    duplicate_pairs = same_lines(definition['rule']) if not issues else []
    duplicates = [{"lines": [k, n], "line_ids": [lines[k]["id"], lines[n]["id"]],
                   "message": f"Lines {k + 1} and {n + 1} are the same line (what they count, who, where, days and dates overlap)"}
                  for k, n in duplicate_pairs]
    overlaps, warnings, line_overlaps, inherited_now, line_replaces, line_holds_again = [], [], {}, {}, {}, {}
    details = {'lines': []}
    strengths, strength_changes, relations = {}, {}, {}
    held = {}
    if not issues:
        row = {"id": "00000000-0000-4000-9000-000000000000", "name": entry["name"], "kind": "catalogue", "status": "active", "active": True,
               "revision": 1, "department_id": actor.department_id, "starts_on": "2000-01-01", "ends_on": None, "definition": definition}
        first, last = _check_window(definition['rule'], today)
        from .policies import people_period
        people_inputs, a, b = people_period(db, actor, first, last)
        # An isolated unsaved-rule check does not resolve unrelated personal goal references.
        data = {k: v for k, v in people_inputs.items() if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}
        from packages.domain.conditions import check_definition_count_budget
        try:
            check_definition_count_budget(data, definition)
        except ValueError as error:
            return {"duplicates": [], "overlaps": [], "line_overlaps": {}, "line_replaces": {}, "line_holds_again": {}, "warnings": [], "counting_attention": counting, "dated": dated, "block_years": [], "inherited": {},
                    "issues": [{"field": "rule.lines", "code": "INVALID_RULE_DEFINITION", "message": str(error)}]}
        [row] = _tagged(data, [row])  # a #tag who is a group, as every check reads it
        reach_day = strength_day or today
        same_reach_day = first == reach_day and last == reach_day + timedelta(days=1)
        would, held = _reach(data, [row], a, b, include_held=same_reach_day)
        defaults_changed = False
        settings_available = definition['rule']['settings'] or any(line['settings'] for line in lines)
        levels = {number['level'] for line in lines for number in line['numbers'].values()}
        omitted_levels = any(
            'level' not in number
            for line in given if isinstance(line, dict) and line.get('id') not in previous_ids
            for number in (line.get('numbers') or {}).values() if isinstance(number, dict)
        )
        if settings_available or len(levels) > 1 or omitted_levels:
            authored = default_line_strengths(row['definition']['rule'], given, previous_ids, would, today=today)
            for line, original, defaulted in zip(lines, given, authored):
                if line['id'] not in previous_ids:
                    settings = defaulted.get('settings')
                    if not original.get('settings') and settings and line['settings'] != settings:
                        line['settings'] = settings
                        defaults_changed = True
                    for key, number in line['numbers'].items():
                        orig_num = original['numbers'][key]
                        if orig_num.get('level') is None and 'level' in defaulted['numbers'][key]:
                            level = defaulted['numbers'][key]['level']
                            if number['level'] != level:
                                number['level'] = level
                                defaults_changed = True
        if defaults_changed:
            # Inherited settings can change the counting body and expose duplicates or invalid combinations.
            try:
                value = s.PolicyDefinition.model_validate(definition, context={'authoring': not stored, 'stored_quota': stored})
            except ValidationError as error:
                if not stored and any(e['type'] == s.BALANCE_SHARE_OFFERED_METRIC for e in error.errors()):
                    raise
                issues = [_check_issue(e) for e in error.errors(include_input=False, include_url=False)]
            else:
                definition = value.model_dump(mode='json')
                lines = definition['rule']['lines']
                issues = definition_issues(value, stored_quota=stored)
                try:
                    check_definition_count_budget(data, definition)
                except ValueError as error:
                    issues.append({'field': 'rule.lines', 'code': 'INVALID_RULE_DEFINITION', 'message': str(error)})
            counting = counting_attention({'definition': definition, 'ends_on': policy_ends_on})
            duplicate_pairs = same_lines(definition['rule']) if not issues else []
            duplicates = [{'lines': [k, n], 'line_ids': [lines[k]['id'], lines[n]['id']],
                           'message': f'Lines {k + 1} and {n + 1} are the same line (what they count, who, where, days and dates overlap)'}
                          for k, n in duplicate_pairs]
            if issues:
                return {'duplicates': duplicates, 'overlaps': [], 'line_overlaps': {}, 'line_replaces': {}, 'line_holds_again': {}, 'warnings': [],
                        'counting_attention': counting, 'dated': dated, 'block_years': [], 'inherited': {}, 'issues': issues,
                        'lines': lines, 'relations': {}, 'line_specificity': {}}
            row = {**row, 'definition': definition}
            [row] = _tagged(data, [row])
        if reach_preview or reach_refusals:
            from packages.domain.rule_map import reach
            details = reach(data, [row], a, b, details=True, line_id=reach_line_id,
                            refusals=reach_refusals)['details'].get(row['id'], {'lines': []})
        rule, tagged = row["definition"]["rule"], row["definition"]["rule"]["lines"]
        if defaults_changed:
            would, held = _reach(data, [row], a, b, include_held=same_reach_day)
        if strength_day is not None:
            from packages.domain.time import local_midnight
            zone = data['organisation']['timezone']
            start, end = local_midnight(strength_day, zone), local_midnight(strength_day + timedelta(days=1), zone)
            draft = {**row, 'definition': definition, 'starts_on': current.starts_on if current else today,
                     'ends_on': current.ends_on if current else None}
            copies = _display_copies(people_inputs, [draft])
            projected_strengths, projected_changes = _strength_projection_with_changes(
                db, actor, people_inputs, copies, start, end, people_bounds=(a, b))
            strengths = projected_strengths[draft['id']]
            strength_changes = projected_changes.get(draft['id'], {})
        if catalogue_id == 'handover_overlap':
            from packages.domain.handover import pool_issues
            issues.extend(pool_issues(lines, data.get('tags', {})))
        # A line that is there twice is compared once: its copy says nothing new, and it silences no other line. The copy is the
        # one that is not in force yet, wherever it stands; of two alike, the later one.
        original = {}
        for k, n in duplicate_pairs:
            copy_of, stays = (k, n) if lines[k]['id'] not in previous_ids and lines[n]['id'] in previous_ids else (n, k)
            original[copy_of] = stays

        def compared_as(n):
            while n in original:
                n = original[n]
            return n
        copies, compared = set(original), [n for n in range(len(lines)) if n not in original]
        once = row if not copies else {**row, 'definition': {**row['definition'], 'rule': {**rule, 'lines': [tagged[n] for n in compared]}}}
        # That a line is there twice is said of both; not how each stands besides.
        twice = {lines[n]['id'] for pair in duplicate_pairs for n in pair}
        by_number = outranking_by_number(once)
        shadowed = shadowed_lines(once, would, today, by_number=by_number)
        line_holds_again = {lines[compared[at]]['id']: info['holds_again_from']
                            for at, info in shadowed.items() if not info['permanent']}
        relations = {line: {**said, 'line_no': compared[said['line_no'] - 1] + 1,
                            **({'holds_again_from': holds_again}
                               if said.get('overrides') and (holds_again := line_holds_again.get(said['line_id'])) else {})}
                     for line, said in line_relations(once, would, _include_subsumption=True).items() if line not in twice} if not issues else {}
        if relations_only:
            return {'relations': relations}
        if not same_reach_day and not issues:
            # Reach counts are for `reach_day` (matching GET /api/rules/catalogue), not the wider multi-day check
            # window that covers future-starting or ended lines for warnings and overlap analysis.
            from packages.domain.rule_lines import when
            from packages.domain.time import local_midnight
            reach_day_str = reach_day.isoformat()
            if any((s_start is None or str(s_start) <= reach_day_str) and (s_end is None or str(s_end) > reach_day_str)
                   for s_start, s_end in (when(definition['rule'], line) for line in lines)):
                if first <= reach_day < last:
                    zone = data['organisation']['timezone']
                    today_a = local_midnight(reach_day, zone)
                    today_b = local_midnight(reach_day + timedelta(days=1), zone)
                    _, held = _reach(data, [row], today_a, today_b, include_held=True)
                else:
                    today_inputs, today_a, today_b = people_period(db, actor, reach_day, reach_day + timedelta(days=1))
                    today_data = {k: v for k, v in today_inputs.items()
                                  if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}
                    [today_row] = _tagged(today_data, [{**row, 'definition': definition}])
                    _, held = _reach(today_data, [today_row], today_a, today_b, include_held=True)
            else:
                held = {}
        # Read without the copies: one may be a must where its original is advice, and would lend that to a narrower line.
        near = {'data': people_inputs, 'first': first, 'a': a, 'b': b, 'would': would}
        taken = winning_today(once, would, by_number)
        winning = _winning(once, would, today=taken)
        both = _both_in_time(db, actor, once, today, near, same=[] if rule == definition['rule'] else None)
        line_overlaps = _line_overlaps(once, would, outranked=winning, both=[(k, n, count) for k, n, count, _ in both], shadowed=shadowed)
        line_replaces = _line_replaces(once, would, today=taken)
        replaced = {}
        for at, k in by_number:
            replaced.setdefault(compared[at], set()).add(k)
        outranked = {compared[at]: {compared[w]: people for w, people in wins.items()} for at, wins in winning.items()}
        both = [(compared[k], compared[n], count, first_day) for k, n, count, first_day in both]
        inherited_now = inherited(once, would)
        if copies:  # a copy takes from the lines that stay, as its original does
            stays = {lines[n]['id']: lines[compared_as(n)]['id'] for n in copies}
            for ident, took in inherited(row, would).items():
                if ident in stays:
                    inherited_now[ident] = {key: {**number, 'from': stays.get(number['from'], number['from'])} for key, number in took.items()}
        for n, wins in outranked.items():
            loser = lines[n]
            # Who has at least one of its numbers replaced, and which (a blank number of the winner stays this line's).
            gone = set().union(*wins.values())
            numbers = sorted(replaced[n])
            holds_again = line_holds_again.get(loser['id'])
            overlaps.append({"line": n, "line_id": loser["id"], "winners": list(wins), "winner_ids": [lines[w]["id"] for w in wins], "people": len(gone),
                             "numbers": numbers, "sessions": None,  # shortcut: sessions per overlap when the overlap popover asks for them
                             **({'holds_again_from': holds_again} if holds_again else {}),
                             "message": f"Line {n + 1} ({_numbers_text(loser)}) gives way to " + ", ".join(
                                 f"line {w + 1} ({_numbers_text(lines[w])})" for w in wins) + f" on its {', '.join(numbers)}"
                                 f" for {len(gone)} {'person' if len(gone) == 1 else 'people'} today"
                                 + (f"; holds again from {day_words(holds_again)}" if holds_again else "")})
        warnings = _collect_warnings(
            db, actor, entry, definition['rule'], row, once, data, near, would, a, b, today,
            compared, copies, by_number, both, inherited_now,
            replaced=[current.id] if current else [], stored=stored,
            ends_on=policy_ends_on if stored else current.ends_on if current else None,
            previous_ids=previous_ids, strengths=strengths)
    return {"duplicates": duplicates, "overlaps": overlaps, "line_overlaps": line_overlaps, "line_replaces": line_replaces, "line_holds_again": line_holds_again, "warnings": warnings, "counting_attention": counting, "issues": issues, "dated": dated,
            # The lines that end when the app ends one nobody gave an end (the approver is told).
            "block_years": [line["id"] for line in lines if ends_after_block_year(definition["rule"], line)],
            'relations': relations,
            'lines': lines,
            "reach": {line['id']: len(held.get(line['id'], ())) for line in lines} if not issues else {},
            "inherited": inherited_now, **({'reach_details': details} if reach_preview else {}),
            **({'applied_strengths': strengths, 'strength_changes': strength_changes} if strength_day is not None else {}),
            "line_specificity": {line['id']: tier(line) for line in tagged} if not issues else {}}


def propose(db, actor, command):
    """A new version of a catalogue rule (or its first), waiting for an independent approver; activating it retires the
    version before, retiring it brings that back. Refused: a second waiting proposal (409), a stale version (409), the
    same line twice (422). Ordered overrides need no acknowledgement."""
    from packages.contracts.rule_catalogue import catalogue_entry
    from packages.domain.rule_lines import expand
    from . import independence
    from .common import history, omitted_update_fields, scoped
    from .policies import condition_reference_rows, condition_references, policy_references
    from .scoring_defaults import seeded_rows, seed_line_ids
    require_role(actor, "coordinator", "admin")
    value = s.RuleProposalInput.model_validate(command.payload)
    if value.catalogue_id == 'team_leads':
        db.scalar(select(m.Department).where(m.Department.id == actor.department_id).with_for_update(key_share=True))
    current = catalogue_version(db, actor, value.catalogue_id, "active")
    current_definition = seeded_rows(db, [record(current)])[0]['definition'] if current else {}
    current_rule = current_definition.get('rule', {})
    inherited = omitted_update_fields(value, {
        **current_rule, 'balance_between_people': current_definition.get('balance_between_people', True),
    }) if current else {}
    version = inherited.get('catalogue_version', value.catalogue_version)
    state = (catalogue_state(db, actor.department_id) if value.catalogue_id != 'team_leads'
             and (version == 2 or current_rule.get('catalogue_version') == 2) else None)
    if state and version == 2 and current and current_rule.get('catalogue_version', 1) != 2:
        # One rule per entry: the older rule holds this one, switched off or ended as well. Every other older rule would
        # refuse it next, except for a line entry beside a native rule.
        alone = state.native and value.catalogue_id in NATIVE_LINE_ENTRIES
        raise Problem(409, 'DEPARTMENT_CONVERSION_REQUIRED',
                      older_form_refusal(db, actor, [record(current)] if alone else state.older,
                                         allow_move=not (state.native and command.payload.get('consolidates'))))
    if value.catalogue_id in NATIVE_LINE_ENTRIES:
        require(not current or current_rule.get('catalogue_version', 1) == version,
                'DEPARTMENT_CONVERSION_REQUIRED', 'Keep the current rule version or use reviewed department conversion', 409)
    if state:
        if value.catalogue_id in state.native:
            require(version == 2, 'DEPARTMENT_CONVERSION_REQUIRED',
                    'Keep the current rule version or use reviewed department conversion', 409)
        elif version == 2 and state.version == 1 and not (state.native and value.catalogue_id in NATIVE_LINE_ENTRIES):
            # A stored v2 default can coexist with legacy rules. Keep the legacy entry for callers omitting the version.
            if 'catalogue_version' not in inherited or catalogue_entry(value.catalogue_id, value.catalogue_version) is None:
                raise Problem(409, 'DEPARTMENT_CONVERSION_REQUIRED', older_form_refusal(
                    db, actor, state.older, allow_move=not (state.native and command.payload.get('consolidates'))))
            inherited.pop('catalogue_version')
    if inherited:
        value = s.RuleProposalInput.model_validate({**inherited, **command.payload})
    lines_given = 'lines' in command.payload
    require(waiting_proposal(db, actor, value.catalogue_id) is None, "PROPOSAL_WAITING",
            "A change to this rule is already waiting for approval; approve or decline it first", 409)
    from .leadership import proposal_conversion
    conversion = proposal_conversion(db, actor, value, current)
    converted = db.scalar(select(m.CatalogueConversion.id).where(m.CatalogueConversion.department_id == actor.department_id,
        m.CatalogueConversion.status == 'active'))
    require(not converted or value.catalogue_version == 2, 'USE_CATALOGUE_V2', 'Historical catalogue entries are read-only in a converted department', 409)
    require(((current.id, current.revision) if current else (None, None))
            == (value.expected_policy_id, value.expected_revision), "STALE_REVISION",
            "This rule changed since you opened it; reload and try again", 409)
    superseded = []
    if value.consolidates:
        from .rule_family import consolidation
        superseded, suggested = consolidation(db, actor, value, suggest=not lines_given)
        if not lines_given:
            value = s.RuleProposalInput.model_validate({**inherited, **command.payload, 'lines': suggested})
    merged_ids = [*([current.id] if current else []), *(row['id'] for row in superseded)]
    seeds = seed_line_ids(db, [current.id] if current else [])
    baseline = value.expected_line_ids if value.expected_line_ids is not None else [line.id for line in value.lines]
    require(seeds <= set(baseline), 'STALE_REVISION',
            'This rule changed since you opened it; reload and try again', 409)
    require(s.QUOTA_PRORATION_WRITES or not s.has_quota_policy(current_rule),
            'QUOTA_READ_ONLY', s.QUOTA_PRORATION_READ_ONLY)
    previous = {line["id"]: line for line in (current_rule.get("lines") or [])}
    stored = {ident: line.get("source_bindings") or {} for ident, line in previous.items()}
    require(all((line.model_dump(mode="json").get("source_bindings") or {}) == stored.get(line.id, {}) for line in value.lines),
            "SOURCE_BINDING_IMMUTABLE", "Only a reviewed department conversion may create or change source bindings", 409)
    require(all(not stored.get(line.id) or set(line.numbers) <= set(stored[line.id]) for line in value.lines),
            'SOURCE_NUMBER_IMMUTABLE', 'Add a new obligation on its own line; a converted source keeps its numeric slots', 409)
    defaults = {ident: line.get('source_default') for ident, line in previous.items()}
    require(all(line.model_dump(mode='json').get('source_default') == defaults.get(line.id) for line in value.lines),
            'SOURCE_BINDING_IMMUTABLE', 'Preserved source defaults cannot be changed through the line editor', 409)
    for line in value.lines:
        keep_overtime_pins(line, previous.get(line.id), supplied='overtime_pins' in line.model_fields_set)
    authored = [_proposal_line(line, previous.get(line.id)) for line in value.lines]
    for authored_line, parsed in zip(authored, value.lines):
        if parsed.id not in previous:
            for key, number in parsed.numbers.items():
                if 'level' not in number.model_fields_set:
                    authored_line['numbers'][key].pop('level', None)
    edited = {line.id: line for line in value.lines}
    require(all(not default or ident in edited for ident, default in defaults.items()),
            'SOURCE_BINDING_IMMUTABLE', 'Keep the line carrying an approved source default', 409)
    # A quota line without a block gets one, a year at most, shown on the line, not hidden in the rule.
    start = (current.starts_on if current else date.fromisoformat(conversion['effective_on']) if conversion
             else min([independence.today(db, actor.department_id), *(date.fromisoformat(str(row['starts_on'])) for row in superseded)]))
    if conversion or superseded and not lines_given:  # rules that already apply move into this one: their limits begin where they began
        dated, ended = with_blocks(value.catalogue_id, value.settings, authored, start, value.catalogue_version), []
    else:
        dated, ended = _dated_lines(current, value.catalogue_id, value.settings, authored, value.catalogue_version,
                                    independence.today(db, actor.department_id), start)
    require(not ended, 'LIMIT_ALREADY_ENDED', ended[0]['message'] if ended else '', 422, ended)
    body = {"on": value.on, "settings": value.settings, "catalogue_version": value.catalogue_version, "lines": dated}
    entry = catalogue_entry(value.catalogue_id, value.catalogue_version)
    if entry is not None:
        body['lines'] = _kept_safety_numbers(entry, body, body['lines'], previous)
    if value.catalogue_id == "overtime_offers":
        prior = {line.id: line.settings["allocation_overtime"]["volunteer_required"] for line in
                 s.CatalogueRule.model_validate(current.definition["rule"], context={"historical": True}).lines} if current else {}
        default = value.settings.get("allocation_overtime", {}).get("volunteer_required")
        for line in body["lines"]:
            settings = line.get("settings") or {}
            line["settings"] = {**settings, "allocation_overtime": {**settings.get("allocation_overtime", {})}}
            line["settings"]["allocation_overtime"].setdefault(
                "volunteer_required", default if default is not None else prior.get(
                    line["id"], True))
    balance = value.balance_between_people
    # The writer is held here, and nobody reads the reach details (the editor's preview) from this reply or its receipt.
    # What the preview refuses is still refused.
    found = check(db, actor, value.catalogue_id, {**body, 'balance_between_people': balance},
                  reach_preview=False, include_leavers=False)
    for line, checked_line in zip(body['lines'], found.get('lines', [])):
        if line['id'] not in previous:
            line['numbers'] = checked_line['numbers']
            line['settings'] = checked_line['settings']
    from apps.api.errors import require_compatible_overtime_lines, require_compatible_supervision
    require_compatible_supervision((current_definition, command.payload, body))
    require(not found["issues"], "SOLVER_RULE_INCOMPATIBLE", "Adjust the highlighted lines before proposing", 422, found["issues"])
    require_compatible_overtime_lines((current_definition, command.payload, body))
    validated = s.PolicyDefinition.model_validate({"legacy_lead_conversion": conversion, "rule": {"kind": "catalogue", "id": value.catalogue_id, **body},
                                                    'balance_between_people': balance,
                                                    "merged_ids": merged_ids,
                                                    "seeded_line_ids": sorted(seed_line_ids(db, merged_ids)),
                                                    "exception_allowed": bool(current and current.definition.get("exception_allowed")
                                                                              and not s.safety_rule(current.definition))},
                                                   context={'authoring': True})
    definition = validated.model_dump(mode="json", exclude={"rule": {"lines"}})
    definition["rule"]["lines"] = [
        _proposal_line(line, was) for line, was in zip(validated.rule.lines, body["lines"])]
    _, reference_rows = condition_reference_rows(db, actor, Line(conditions=[s.Conditions.model_validate(line[side])
        for line in definition['rule']['lines'] for side in ('who', 'where') if line.get(side)]))
    for line in definition["rule"]["lines"]:  # everything a line names belongs to this department
        # None-only lines still replace broader numbers, so their scopes need the same reference admission checks.
        for side in ('who', 'where'):
            if line.get(side):
                condition_references(db, actor, s.Conditions.model_validate(line[side]), reference_rows=reference_rows)
        for c in expand({"id": "", "definition": {**definition, "rule": {**definition["rule"], "on": True, "lines": [line]}}}):
            policy_references(db, actor, s.PolicyDefinition.model_validate(
                {**c["definition"], "merged_ids": []}, context={'resolved_catalogue_line': True,
                    'advisory_catalogue_slot': c.get('_advisory_catalogue_slot', False)}), reference_rows=reference_rows)
        if line.get("calendar_entry_id"):
            scoped(db, m.ProgrammeCalendarEntry, line["calendar_entry_id"], actor)
    row = m.Policy(department_id=actor.department_id, kind="catalogue", status="proposed", created_by=actor.identity_id,
                   name=entry["name"], owner=current.owner if current else "Department", source=value.reason,
                   starts_on=start, ends_on=current.ends_on if current else None, active=True,
                   definition=stored_definition(definition))
    rule_numbers.require_number(db, actor, row, merged_ids)  # its own reason comes before a weaker safety number
    if superseded:
        from .rule_family import require_safety_kept
        require_safety_kept(db, actor, current, superseded, row)
    require(not found["duplicates"], "DUPLICATE_LINES", "Two lines are the same line; remove one or change its dates or days", 422, found["duplicates"])
    db.add(row)
    db.flush()
    from .rule_family import captured, proposed_family, remaining
    family = proposed_family(db, actor, row)
    history(db, actor, "policy", row, value.reason, snapshot_extra={"consolidation": captured(family, row)} if superseded else None)
    return {"record": record(row), **({"check": found} if value.reply == 'full' else {}), "family_conflicts": [family.view(other) for other in remaining(family, row)],
            "message": "Proposed; it applies once another authorised person approves it (retiring it later brings back the version before)."}

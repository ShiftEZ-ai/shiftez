"""Workload limits on the same reserved windows used by validation."""
from bisect import bisect_left, bisect_right
from .solver_provenance import policy_name
from collections import defaultdict
from functools import cache
from datetime import timedelta
from fractions import Fraction

from ortools.sat.python import cp_model

from .assignment_override import has_override_reason, limit_excuse
from .cp_sat import kept, kept_last, last_worked, runs, session_reach

from .conditions import (
    COUNTED,
    EvaluationSnapshot,
    INHERITED_LEVEL,
    OUTRANKED,
    _change_points,
    _interval_invariant_meta,
    both_readings,
    counting_views,
    has_session_lines,
    is_universal_scope,
    read_for,
    safety_scope_inputs,
    scope_applies,
    scope_tree,
    setup_excludes,
    without_level,
)
from .draft_assignment_rules import LIMIT_CODES
from .time import aware, local_midnight, overlaps, week_start_of, zone_info
from .validation import (
    ancestor_ids,
    consecutive_day_count,
    counted_scope,
    counting_policy,
    cross_department_workload_policy,
    deciding,
    deciding_in,
    every_day_all_day,
    exception_for,
    its_work,
    named_people,
    outrank_window,
    own_end,
    pair_scope,
    person_free,
    policy_applies,
    session_matches,
    type_department,
    week_parts,
    workload_focal_entries,
    workload_gap_blockers,
    workload_matches,
    workload_weekend_groups,
    workload_windows,
)
from .weekends import presence_weekends

_ONE_US = timedelta(microseconds=1)
_ONE_DAY = timedelta(days=1)
_WORKLOAD_KINDS = frozenset(
    {
        "max_hours",
        "max_duties",
        "max_consecutive_days",
        "travel_buffer",
        "max_consecutive_weekends",
    }
)
_ALL_WEEKDAYS = list(range(7))
_DEFAULT_POLICY_APPLIES = policy_applies
_DEFAULT_WORKLOAD_MATCHES = workload_matches
_DEFAULT_SESSION_REACH = session_reach


def _sum_expr(terms):
    """Flat LinearExpr.sum matching builtin sum(terms) when any term is symbolic."""
    if not terms:
        return 0
    if len(terms) == 1:
        return terms[0]
    for term in terms:
        if not isinstance(term, int):
            return cp_model.LinearExpr.sum(terms)
    return sum(terms)


def _setup_for_mask(full_setup, setup_mask):
    if setup_mask == 2:
        return full_setup[1]
    if setup_mask == 1:
        return full_setup[0]
    if setup_mask == 4:
        return full_setup[2]
    if setup_mask == 7:
        return full_setup
    if setup_mask == 3:
        return (full_setup[0], full_setup[1])
    if setup_mask == 5:
        return (full_setup[0], full_setup[2])
    return (full_setup[1], full_setup[2])


def _prepare_interval_matcher(
    data, scope, is_snapshot, has_override_target, has_outrank_window
):
    """Return (scope_data, s_points, setup_mask) for interval-bucketed scopes."""
    if not is_snapshot or has_outrank_window or has_override_target:
        return None
    scope_data = (
        data if not data.has_current_safety else safety_scope_inputs(data, scope)
    )
    if type(scope_data) is not EvaluationSnapshot:
        return None
    meta_hit = scope_data.interval_meta.get(id(scope))
    if meta_hit is not None and meta_hit[0] is scope:
        mode, s_points, setup_mask = meta_hit[1]
    else:
        mode, s_points, setup_mask = _interval_invariant_meta(scope_data, scope)
    if mode != "interval":
        return None
    return scope_data, s_points, setup_mask


def _slot_interval_key(shift, lo, hi, full_setup, s_points, setup_mask):
    """Return (setup, idx_s) matching _snapshot_scope_answer, or None on fallback."""
    if (
        not (lo < hi)
        or shift.get("_date_projection")
        or shift.get("_quota_subject_context")
        or COUNTED in shift
    ):
        return None
    if s_points:
        idx_s = bisect_right(s_points, lo)
        if idx_s != bisect_left(s_points, hi):
            return None
    else:
        idx_s = 0
    return (None if setup_mask == 0 else _setup_for_mask(full_setup, setup_mask)), idx_s


def consecutive_windows(days, reasoned, maximum):
    """Stretches of consecutive days that can break the limit, each with at most `maximum` + 1 days outside `reasoned`.

    A stretch runs on over adjacent reasoned days, because it then implies every shorter one with the same other days.
    Without reasoned days these are the plain sliding windows of `maximum` + 1 days."""
    if not reasoned:
        # Fast path when no reasoned days: plain sliding windows of maximum + 1 days.
        width = maximum + 1
        n = len(days)
        i = 0
        while i < n:
            j = i + 1
            while j < n and days[j] - days[j - 1] == _ONE_DAY:
                j += 1
            if j - i >= width:
                for start in range(i, j - width + 1):
                    yield days[start : start + width]
            i = j
        return
    for i, first in enumerate(days):
        if first - _ONE_DAY in reasoned:
            continue
        stretch, counted = [], 0
        for day in days[i:]:
            if stretch and day - stretch[-1] != _ONE_DAY:
                break
            if day not in reasoned:
                if counted > maximum:
                    break
                if len(stretch) > maximum:
                    yield list(stretch)
                counted += 1
            stretch.append(day)
        if len(stretch) > maximum:
            yield stretch


def windows_ending_on(days, decisive, reasoned, context, maximum):
    """The same stretches where only the last day has this limit's number: they end on a day of `decisive`. Behind days
    all worked in another rota they run on, because a duty of this rota before them still makes that run longer."""
    index = {day: i for i, day in enumerate(days)}
    for last in sorted(day for day in decisive if day in index and not isinstance(reasoned.get(day), int)):
        stretch, counted = [], 0
        for day in reversed(days[:index[last] + 1]):
            if stretch and stretch[0] - day != timedelta(days=1):
                break
            if day not in reasoned:
                if counted > maximum and not all(context[d] for d in stretch):
                    break
                counted += 1
            stretch.insert(0, day)
            if len(stretch) > maximum:
                yield list(stretch)


def add_workload_limits(model, data, by_person, pairings, penalise, *, allowance=None):
    """`penalise(expression, policy, worst, bound)` puts an advisory breach on the common scale."""
    check = data.get("_check_budget", lambda: None)
    original_penalise = penalise
    zone = data["organisation"]["timezone"]
    tz = zone_info(zone)
    week_start = week_start_of(data)
    focus = set(data["focus_ids"])
    is_snapshot = type(data) is EvaluationSnapshot
    has_override_target = "_override_target_scope" in data

    IntVar = cp_model.IntVar
    # Compact var state strictly local to this call (var.index -> int):
    #   0: boolean [0, 1] (free)
    #   1: fixed one (min == max == 1)
    #   2: fixed zero (min == max == 0)
    #   3: boolean with min == 1 (unreachable since min==1 & bool => max==1)
    #   4: non-boolean with min == 1 (not fixed one)
    #   5: non-boolean with min != 1 (not fixed zero)
    var_meta = {}
    var_meta_get = var_meta.get

    def classify_var(value):
        dom = value.domain
        dmin, dmax = dom.min(), dom.max()
        if dmin == 1 and dmax == 1:
            state = 1
        elif dmin == 0 and dmax == 0:
            state = 2
        elif value.is_boolean:
            state = 3 if dmin == 1 else 0
        else:
            state = 4 if dmin == 1 else 5
        var_meta[value.index] = state
        return state

    def fixed(row):
        """Work this run cannot remove, in any session."""
        value = row[4]
        if isinstance(value, IntVar):
            state = var_meta_get(value.index)
            if state is None:
                state = classify_var(value)
            return state == 1
        dom = getattr(value, "domain", None)
        return dom is not None and dom.min() == dom.max() == 1

    def _kept(literals):
        """Work that stays whatever the run decides already makes one of these true."""
        for x in literals:
            if isinstance(x, IntVar):
                state = var_meta_get(x.index)
                if state is None:
                    state = classify_var(x)
                if state == 1:
                    return True
            elif isinstance(x, int):
                if x == 1:
                    return True
            elif kept((x,)):
                return True
        return False

    def kept_bound(maximum, context, active):
        """A breach fixed work already makes is report-only: new work may join it but not add to it. Validation
        reports a breach only where the rule is on, so where new work would switch it on the limit itself holds."""
        return (
            max(maximum, context) if all(_kept([flag]) for flag in active) else maximum
        )

    @cache
    def windows_of(a, b, window, days):
        return tuple(
            sorted(
                workload_windows(
                    a, b, {"window": window, "window_days": days}, zone, week_start
                )
            )
        )

    span_days_cache = {}
    start_date_cache = {}
    start_weekday_cache = {}

    def span_days(a, b):
        key = (a, b)
        res = span_days_cache.get(key)
        if res is None:
            day = a.astimezone(tz).date()
            last = (b - _ONE_US).astimezone(tz).date()
            if day == last:
                res = (day,)
            elif day > last:
                res = ()
            else:
                out = []
                while day <= last:
                    out.append(day)
                    day += _ONE_DAY
                res = tuple(out)
            span_days_cache[key] = res
        return res

    def start_date(a):
        res = start_date_cache.get(a)
        if res is None:
            res = a.astimezone(tz).date()
            start_date_cache[a] = res
        return res

    def start_weekday(a):
        res = start_weekday_cache.get(a)
        if res is None:
            res = start_date(a).weekday()
            start_weekday_cache[a] = res
        return res

    pairs_by_trainee = defaultdict(list)
    for (sid, pid, supervisor), pair in sorted(pairings.items()):
        pairs_by_trainee[sid, pid].append((supervisor, pair))

    flags = {}
    flags_get = flags.get
    reaches = session_reach(data)

    def either(xs):
        """A literal that is true exactly when any of xs is; one per distinct set of duties."""
        for x in xs:
            if isinstance(x, int):
                xs = [model.new_constant(v) if isinstance(v, int) else v for v in xs]
                break
        filtered = []
        all_bool = True
        any_min_1 = False
        indices = []
        for x in xs:
            if isinstance(x, IntVar):
                idx = x.index
                state = var_meta_get(idx)
                if state is None:
                    state = classify_var(x)
                if state == 0:
                    filtered.append(x)
                    if all_bool:
                        indices.append(idx)
                elif state == 1:
                    return model.new_constant(1)
                elif state == 2:
                    continue
                elif state == 3:
                    filtered.append(x)
                    if all_bool:
                        any_min_1 = True
                        indices.append(idx)
                else:
                    filtered.append(x)
                    all_bool = False
            else:
                dom = x.domain
                dmin, dmax = dom.min(), dom.max()
                if dmin == 1 and dmax == 1:
                    return model.new_constant(1)
                if dmin == 0 and dmax == 0:
                    continue
                filtered.append(x)
                all_bool = False
        if not filtered:
            return model.new_constant(0)
        if all_bool:
            if any_min_1:
                return model.new_constant(1)
            key = frozenset(indices)
            if len(key) == 1:
                return filtered[0]
            existing = flags_get(key)
            if existing is not None:
                return existing
        else:
            key = None
        flag = model.new_bool_var("work_present")
        var_meta[flag.index] = 0
        if key is not None:
            # Preserve the cached literal without expanding Boolean max into integer rows.
            model.add_bool_or(filtered).only_enforce_if(flag)
            model.add_bool_and([x.Not() for x in filtered]).only_enforce_if(flag.Not())
            flags[key] = flag
        else:
            model.add_max_equality(flag, filtered or [0])
        return flag

    def soft_excess(expression, maximum, active, bound, name):
        excess = model.new_int_var(0, bound, name)
        raw = model.new_int_var(0, bound, name + "_ungated") if active else excess
        model.add_max_equality(raw, [0, expression - maximum])
        if active:
            model.add(excess == raw).only_enforce_if(active)
            for flag in active:
                model.add(excess == 0).only_enforce_if(flag.Not())
        return excess

    def const_val(expr):
        if isinstance(expr, int):
            return expr
        if hasattr(expr, 'domain') and expr.domain.min() == expr.domain.max():
            return expr.domain.min()
        return None

    def excused_only_groups(rows, group_of, is_excused):
        """Groups (days or weeks) that can hold only excused work, as in the check: each maps to an expression
        equal to 1 iff at least one excused row is chosen and zero unexcused rows are chosen."""
        exc_vars, unexc_vars = defaultdict(list), defaultdict(list)
        fixed_exc, fixed_unexc = set(), set()
        for row in rows:
            group = group_of(start_date(row[2]))
            if is_excused(row):
                exc_vars[group].append(row[4])
                if fixed(row):
                    fixed_exc.add(group)
            else:
                unexc_vars[group].append(row[4])
                if fixed(row):
                    fixed_unexc.add(group)
        only_excused = {}
        for group in sorted(exc_vars.keys() - fixed_unexc):
            has_exc = 1 if group in fixed_exc else either(exc_vars[group])
            has_unexc = either(unexc_vars[group]) if group in unexc_vars else 0
            exc_c, unexc_c = const_val(has_exc), const_val(has_unexc)
            if exc_c == 0 or unexc_c == 1:
                continue
            if exc_c == 1 and unexc_c == 0:
                only_excused[group] = 1
            elif exc_c == 1:
                only_excused[group] = 1 - has_unexc
            elif unexc_c == 0:
                only_excused[group] = has_exc
            else:
                flag = model.new_bool_var('only_excused')
                model.add_bool_and([has_exc, has_unexc.Not()]).only_enforce_if(flag)
                model.add_bool_or([has_exc.Not(), has_unexc]).only_enforce_if(flag.Not())
                only_excused[group] = flag
        return only_excused, fixed_exc - fixed_unexc

    # Pre-scan by_person, external commitments, and exceptions once (read-only).
    sorted_people = sorted(by_person.items())
    slot_key_to_id = {}
    slot_records = []  # slot_id -> (shift, a, b, sid, in_focus, dept, full_setup)
    slot_people = []  # slot_id -> set[pid]
    slots_by_service = defaultdict(list)
    slots_by_type = defaultdict(list)
    has_any_date_projection = False
    has_any_counted = False

    person_slot_ids = {}
    person_session_ids = {}
    person_sorted = {}
    person_has_focus = {}
    person_all_in_focus = {}
    person_has_fixed_cache = {}
    person_has_fixed_reason = {}
    people_with_stays = set()
    person_has_overtime = {}
    person_bounds = {}
    shift_dept_cache = {}

    for pid, entries in sorted_people:
        sids_for_person = []
        sess_ids_for_person = []
        is_sorted = True
        prev_time = None
        has_foc = False
        all_foc = True
        has_fr = False
        has_ot = False
        min_a = None
        max_b = None
        for row in entries:
            shift, participant, a, b, x = row
            sh_id_obj = id(shift)
            skey = (sh_id_obj, a, b)
            slot_id = slot_key_to_id.get(skey)
            if slot_id is None:
                slot_id = len(slot_records)
                slot_key_to_id[skey] = slot_id
                sid = shift["id"]
                in_foc = sid in focus
                dept = shift_dept_cache.get(sh_id_obj)
                if dept is None and sh_id_obj not in shift_dept_cache:
                    dept = type_department(data, shift)
                    shift_dept_cache[sh_id_obj] = dept
                at_id = shift.get("assignment_type_id")
                svcs = tuple(shift.get("service_ids") or ())
                full_setup = (at_id, svcs, shift.get("location_id"))
                slot_records.append((shift, a, b, sid, in_foc, dept, full_setup))
                slot_people.append({pid})
                for svc in dict.fromkeys(svcs):
                    slots_by_service[svc].append(slot_id)
                if at_id is not None:
                    slots_by_type[at_id].append(slot_id)
                if shift.get("_date_projection"):
                    has_any_date_projection = True
                if COUNTED in shift:
                    has_any_counted = True
            else:
                slot_people[slot_id].add(pid)
                rec = slot_records[slot_id]
                sid, in_foc = rec[3], rec[4]
            sids_for_person.append(slot_id)
            sess_ids_for_person.append(sid)
            if in_foc:
                has_foc = True
            else:
                all_foc = False
            cur_time = (a, b)
            if prev_time is not None and cur_time < prev_time:
                is_sorted = False
            prev_time = cur_time
            if min_a is None or a < min_a:
                min_a = a
            if max_b is None or b > max_b:
                max_b = b
            if participant.get("overtime"):
                has_ot = True
            if participant.get("_stays_as_booked"):
                people_with_stays.add(pid)
            # Inspect variable domain only if override_reason applies.
            if (
                not has_fr
                and "override_reason" in participant
                and has_override_reason(participant)
                and fixed(row)
            ):
                has_fr = True
        person_slot_ids[pid] = sids_for_person
        person_session_ids[pid] = sess_ids_for_person
        person_sorted[pid] = is_sorted
        person_has_focus[pid] = has_foc
        person_all_in_focus[pid] = all_foc
        person_has_fixed_reason[pid] = has_fr
        person_has_overtime[pid] = has_ot
        person_bounds[pid] = (min_a, max_b)

    def get_person_has_fixed(pid, entries):
        res = person_has_fixed_cache.get(pid)
        if res is None:
            res = person_has_fixed_reason[pid] or any(fixed(row) for row in entries)
            person_has_fixed_cache[pid] = res
        return res

    n_slots = len(slot_records)
    all_slots_valid_span = all(rec[1] < rec[2] for rec in slot_records)

    external_by_person = defaultdict(list)
    for r in data.get("availability", ()):
        if r.get("kind") == "external_commitment":
            external_by_person[r["person_id"]].append(
                (r, aware(r["start"]), aware(r["end"]))
            )

    exc_policy_person = set()
    approved_exc_keys = set()
    for e in data.get("exceptions", ()):
        exc_policy_person.add((e["policy_id"], e["person_id"]))
        if e.get("status") == "approved":
            approved_exc_keys.add(
                (e["policy_id"], e["policy_revision"], e["person_id"])
            )

    local_p_points = {}  # (id(scope_data), pid) -> (pts, single_idx_or_None)

    def person_points(scope_data, pid):
        key = (id(scope_data), pid)
        entry = local_p_points.get(key)
        if entry is not None:
            return entry
        pts = scope_data.person_change_points.get(pid)
        if pts is None:
            dates_cache = scope_data.get("_person_dates_cache")
            if dates_cache is not None:
                pts = dates_cache.get(("points", pid))
            if pts is None:
                pts = _change_points(scope_data, pid)
        if not pts:
            single_idx = 0
        else:
            min_a, max_b = person_bounds[pid]
            if min_a is not None and max_b is not None:
                idx_lo = bisect_right(pts, min_a)
                single_idx = idx_lo if idx_lo == bisect_left(pts, max_b) else None
            else:
                single_idx = None
        entry = (pts, single_idx)
        local_p_points[key] = entry
        return entry

    def candidate_slots_for_scope(sc):
        if has_any_date_projection:
            return range(n_slots)
        sids = sc.get("service_ids") or (
            [sc["service_id"]] if sc.get("service_id") else None
        )
        tid = sc.get("assignment_type_id")
        if sids:
            if len(sids) == 1:
                by_svc = slots_by_service.get(sids[0], ())
            else:
                seen = set()
                by_svc = []
                for svc in sids:
                    for s_id in slots_by_service.get(svc, ()):
                        if s_id not in seen:
                            seen.add(s_id)
                            by_svc.append(s_id)
            if tid:
                tset = set(slots_by_type.get(tid, ()))
                return [s_id for s_id in by_svc if s_id in tset]
            return by_svc
        if tid:
            return slots_by_type.get(tid, ())
        return range(n_slots)

    def eval_interval_slot(
        sc, pid, eff_shift, lo, hi, slot_ikey, p_pts, p_single_idx, bucket_ans
    ):
        if slot_ikey is not None:
            if p_single_idx is not None:
                idx_p = p_single_idx
            else:
                idx_p = bisect_right(p_pts, lo)
                if idx_p != bisect_left(p_pts, hi):
                    return scope_applies(data, sc, pid, eff_shift, lo, hi)
            bkey = (slot_ikey, idx_p)
            ans = bucket_ans.get(bkey)
            if ans is None:
                ans = bucket_ans[bkey] = scope_applies(data, sc, pid, eff_shift, lo, hi)
            return ans
        return scope_applies(data, sc, pid, eff_shift, lo, hi)

    def build_slot_filter(
        policy,
        sc,
        starts_dt,
        ends_dt,
        filter_rule,
        p_outrank_whole,
        *,
        mode,
        p_dept=None,
        cross_dept=False,
        collect_people=False,
    ):
        """Return (all_slots, fixed_mask, cand_map, interval_info, uniform, people)."""
        cands = candidate_slots_for_scope(sc)
        is_pf = person_free(sc)
        cand_people = set() if collect_people else None
        if is_pf:
            fixed_mask = [False] * n_slots
            matched_count = 0
            for s_id in cands:
                shift, a, b, _, in_foc, dept, _ = slot_records[s_id]
                if mode == "focal":
                    if (
                        not (in_foc or (cross_dept and dept == p_dept))
                        or dept is None
                        or dept != p_dept
                    ):
                        continue
                elif mode == "travel_named":
                    if (
                        shift.get("assignment_type_id") is None
                        or dept is None
                        or dept != p_dept
                    ):
                        continue
                if starts_dt is not None and not (starts_dt < b):
                    continue
                if ends_dt is not None and not (a < ends_dt):
                    continue
                if (
                    mode == "match"
                    and not shift.get("_date_projection")
                    and not session_matches(data, sc, shift)
                ):
                    continue
                lo = starts_dt if (starts_dt is not None and starts_dt > a) else a
                hi = ends_dt if (ends_dt is not None and ends_dt < b) else b
                if mode == "match" and not (lo < hi):
                    continue
                if p_outrank_whole and isinstance(filter_rule, dict):
                    ow = outrank_window(data, filter_rule, lo, hi)
                    eff_shift = (
                        {**shift, "_outrank_window": ow} if ow is not None else shift
                    )
                else:
                    eff_shift = shift
                sample_pid = next(iter(slot_people[s_id]))
                if scope_applies(data, sc, sample_pid, eff_shift, lo, hi):
                    fixed_mask[s_id] = True
                    matched_count += 1
                    if cand_people is not None:
                        cand_people.update(slot_people[s_id])
            return matched_count == n_slots, fixed_mask, None, None, False, cand_people

        interval_info = _prepare_interval_matcher(
            data, sc, is_snapshot, has_override_target, p_outrank_whole
        )
        cand_map = {}
        # When interval-bucketed, skip redundant per-slot reaches/setup_excludes/
        # session_matches unless scope narrows by location; bucketed scope_applies
        # collapses all identical-setup slots to 1 call per person.
        use_pre_filter = interval_info is None or bool(sc.get("location_id"))
        first_ikey = None
        uniform_ikey = interval_info is not None
        for s_id in cands:
            shift, a, b, _, in_foc, dept, full_setup = slot_records[s_id]
            if mode == "focal":
                if (
                    not (in_foc or (cross_dept and dept == p_dept))
                    or dept is None
                    or dept != p_dept
                ):
                    continue
            if starts_dt is not None and not (starts_dt < b):
                continue
            if ends_dt is not None and not (a < ends_dt):
                continue
            if use_pre_filter:
                if mode == "focal":
                    if setup_excludes(data, policy, shift) or not reaches(
                        policy, shift, a, b
                    ):
                        continue
                elif not shift.get("_date_projection") and not session_matches(
                    data, sc, shift
                ):
                    continue
            lo = starts_dt if (starts_dt is not None and starts_dt > a) else a
            hi = ends_dt if (ends_dt is not None and ends_dt < b) else b
            if mode == "match" and not (lo < hi):
                continue
            if p_outrank_whole and isinstance(filter_rule, dict):
                ow = outrank_window(data, filter_rule, lo, hi)
                eff_shift = (
                    {**shift, "_outrank_window": ow} if ow is not None else shift
                )
            else:
                eff_shift = shift
            if interval_info is not None:
                slot_ikey = _slot_interval_key(
                    eff_shift, lo, hi, full_setup, interval_info[1], interval_info[2]
                )
                if slot_ikey is None:
                    uniform_ikey = False
                elif uniform_ikey:
                    if first_ikey is None:
                        first_ikey = slot_ikey
                    elif slot_ikey != first_ikey:
                        uniform_ikey = False
            else:
                slot_ikey = None
            cand_map[s_id] = (eff_shift, lo, hi, slot_ikey)
            if cand_people is not None:
                cand_people.update(slot_people[s_id])
        return (
            False,
            None,
            cand_map,
            interval_info,
            (uniform_ikey and first_ikey is not None),
            cand_people,
        )

    def select_entries(
        entries, sids, pid, sc, slot_filter, include_ot, p_has_ot, *, copy_list=False
    ):
        all_slots, fixed_mask, cand_map, interval_info, uniform_ikey, _ = slot_filter
        if all_slots:
            if include_ot or not p_has_ot:
                return list(entries) if copy_list else entries
            return [row for row in entries if not row[1].get("overtime")]
        if fixed_mask is not None:
            if include_ot or not p_has_ot:
                return [
                    row
                    for row, s_id in zip(entries, sids, strict=True)
                    if fixed_mask[s_id]
                ]
            return [
                row
                for row, s_id in zip(entries, sids, strict=True)
                if fixed_mask[s_id] and not row[1].get("overtime")
            ]
        if not cand_map:
            return []
        if interval_info is not None:
            p_pts, p_single = person_points(interval_info[0], pid)
            if uniform_ikey and p_single is not None:
                # Every candidate slot shares one interval bucket for this person.
                first_cand = None
                for row, s_id in zip(entries, sids, strict=True):
                    cand = cand_map.get(s_id)
                    if cand is not None and (include_ot or not row[1].get("overtime")):
                        first_cand = cand
                        break
                if first_cand is None or not scope_applies(
                    data, sc, pid, first_cand[0], first_cand[1], first_cand[2]
                ):
                    return []
                if include_ot or not p_has_ot:
                    return [
                        row
                        for row, s_id in zip(entries, sids, strict=True)
                        if s_id in cand_map
                    ]
                return [
                    row
                    for row, s_id in zip(entries, sids, strict=True)
                    if s_id in cand_map and not row[1].get("overtime")
                ]
            bucket_ans = {}
            out = []
            for row, s_id in zip(entries, sids, strict=True):
                cand = cand_map.get(s_id)
                if cand is not None and (include_ot or not row[1].get("overtime")):
                    eff_shift, lo, hi, slot_ikey = cand
                    if eval_interval_slot(
                        sc,
                        pid,
                        eff_shift,
                        lo,
                        hi,
                        slot_ikey,
                        p_pts,
                        p_single,
                        bucket_ans,
                    ):
                        out.append(row)
            return out
        out = []
        for row, s_id in zip(entries, sids, strict=True):
            cand = cand_map.get(s_id)
            if cand is not None and (include_ot or not row[1].get("overtime")):
                eff_shift, lo, hi, _ = cand
                if scope_applies(data, sc, pid, eff_shift, lo, hi):
                    out.append(row)
        return out

    hooks_unpatched = (
        policy_applies is _DEFAULT_POLICY_APPLIES
        and workload_matches is _DEFAULT_WORKLOAD_MATCHES
        and session_reach is _DEFAULT_SESSION_REACH
    )
    typed_slot_count = sum(
        1 for rec in slot_records if rec[0].get("assignment_type_id") is not None
    )

    for policy, takes in [
        (read, raw_takes)
        for raw_policy, raw_takes in map(
            read_for, counting_views(data, data["policies"])
        )
        for read in both_readings([raw_policy])
    ]:
        check()
        policy_scope = policy["definition"]["scope"]
        rule, scope = policy["definition"]["rule"], counted_scope(policy)
        kind = rule["kind"]
        if kind not in _WORKLOAD_KINDS:
            continue
        severity = policy["definition"]["severity"]
        is_mandatory = severity == "mandatory"
        include_overtime = rule.get("include_overtime", True)
        travel = kind == "travel_buffer"
        named = named_people(policy_scope)
        excuse = limit_excuse(
            data, policy, LIMIT_CODES[kind], data.get("_kept_overlap_pairs", ())
        )
        exc_allowed = bool(policy["definition"].get("exception_allowed"))
        policy_id = policy["id"]
        policy_rev = policy.get("revision")
        has_counted_scope = "_counted_scope" in policy
        policy_tree = scope_tree(policy_scope)
        tree = policy_tree if scope is policy_scope else scope_tree(scope)
        needs_week_parts = (
            kind == "max_hours"
            and rule["window"] == "week"
            and has_session_lines(policy_tree, {OUTRANKED, INHERITED_LEVEL})
        )
        unknown_external = bool(
            rule.get("overtime_only")
            or rule.get("group_by") == "supervisor"
            or scope.get("service_id")
            or scope.get("service_ids")
            or scope.get("location_id")
            or scope.get("assignment_type_id")
            or scope.get("weekdays", _ALL_WEEKDAYS) != _ALL_WEEKDAYS
            or scope.get("start_time", "00:00") != "00:00"
            or scope.get("end_time", "24:00") != "24:00"
            or not include_overtime
            or has_session_lines(tree)
        )

        # Per-policy shift-level precomputation (avoids O(policies x people x shifts)).
        use_slot_index = (
            hooks_unpatched
            and not needs_week_parts
            and not has_any_counted
            and not has_counted_scope
        )
        focal_filter = None
        wm_filter = None
        wm_scope = None
        candidate_pids = None
        travel_named_mask = None
        travel_all_typed_named = False
        weekend_all_day = False
        weekend_slot_cache = None

        if use_slot_index:
            p_active = policy["status"] == "active" and policy.get("active", True)
            p_dept = policy["department_id"]
            p_starts = (
                local_midnight(policy["starts_on"], zone)
                if policy.get("starts_on")
                else None
            )
            p_ends = (
                local_midnight(policy["ends_on"], zone)
                if policy.get("ends_on")
                else None
            )
            p_outrank_whole = bool(policy.get("_outrank_whole_window"))
            cross_dept = cross_department_workload_policy(data, policy)

            if p_active:
                focal_filter = build_slot_filter(
                    policy,
                    scope,
                    p_starts,
                    p_ends,
                    rule,
                    p_outrank_whole,
                    mode="focal",
                    p_dept=p_dept,
                    cross_dept=cross_dept,
                    collect_people=not travel,
                )
            else:
                focal_filter = (
                    False,
                    [False] * n_slots,
                    None,
                    None,
                    False,
                    set() if not travel else None,
                )
            if not travel:
                candidate_pids = focal_filter[5]

            if not travel and (candidate_pids is None or candidate_pids):
                wm_scope = without_level(scope) if is_mandatory else scope
                wm_counted = counting_policy(policy)
                wm_active = wm_counted.get("active", True)
                wm_starts = (
                    local_midnight(wm_counted["starts_on"], zone)
                    if wm_counted.get("starts_on")
                    else None
                )
                wm_ends = (
                    local_midnight(wm_counted["ends_on"], zone)
                    if wm_counted.get("ends_on")
                    else None
                )
                if not wm_active:
                    wm_filter = (False, [False] * n_slots, None, None, False, None)
                elif is_universal_scope(wm_scope):
                    if wm_starts is None and wm_ends is None and all_slots_valid_span:
                        wm_filter = (True, None, None, None, False, None)
                    else:
                        mask = [False] * n_slots
                        matched = 0
                        for s_id, (_, a, b, *_) in enumerate(slot_records):
                            if (wm_starts is None or wm_starts < b) and (
                                wm_ends is None or a < wm_ends
                            ):
                                lo = (
                                    wm_starts
                                    if (wm_starts is not None and wm_starts > a)
                                    else a
                                )
                                hi = (
                                    wm_ends
                                    if (wm_ends is not None and wm_ends < b)
                                    else b
                                )
                                if lo < hi:
                                    mask[s_id] = True
                                    matched += 1
                        wm_filter = (matched == n_slots, mask, None, None, False, None)
                else:
                    wm_filter = build_slot_filter(
                        policy,
                        wm_scope,
                        wm_starts,
                        wm_ends,
                        wm_counted.get("definition", {}).get("rule"),
                        p_outrank_whole,
                        mode="match",
                    )

            if travel and person_free(scope):
                if p_active:
                    t_filter = build_slot_filter(
                        policy,
                        scope,
                        p_starts,
                        p_ends,
                        rule,
                        p_outrank_whole,
                        mode="travel_named",
                        p_dept=p_dept,
                    )
                    travel_named_mask = t_filter[1]
                    travel_all_typed_named = sum(travel_named_mask) == typed_slot_count
                else:
                    travel_named_mask = [False] * n_slots

        if travel:
            travel_places = safety_scope_inputs(data, rule)
            travel_from_id = rule["from_location_id"]
            travel_to_id = rule["to_location_id"]
            travel_min_gap = timedelta(minutes=rule["minutes"])
            travel_from_cache = {}
            travel_to_cache = {}

            def is_from_loc(
                loc,
                _cache=travel_from_cache,
                _from_id=travel_from_id,
                _places=travel_places,
            ):
                res = _cache.get(loc)
                if res is None:
                    res = _from_id in ancestor_ids(_places, loc)
                    _cache[loc] = res
                return res

            def is_to_loc(
                loc,
                _cache=travel_to_cache,
                _to_id=travel_to_id,
                _places=travel_places,
            ):
                res = _cache.get(loc)
                if res is None:
                    res = _to_id in ancestor_ids(_places, loc)
                    _cache[loc] = res
                return res

        if kind == "max_consecutive_weekends":
            weekend_all_day = every_day_all_day(scope)
            if weekend_all_day:
                weekend_slot_cache = {}

        def excused(row, _excuse=excuse):
            """A kept booking with a reason is left out of this limit's count."""
            as_booked = row[1].get("_stays_as_booked") or fixed(row)
            return _excuse(row[0]["id"], row[1], kept=as_booked)

        def reasoned_groups(rows, group_of):
            """Days (or weeks) whose kept work all has a stored reason, as in the check: each maps to the literal that
            new work starts there too. New work has no reason, so such a day counts against the limit again."""
            reasoned, counted, added = set(), set(), defaultdict(list)
            for row in rows:
                group = group_of(start_date(row[2]))
                if not fixed(row):
                    added[group].append(row[4])
                else:
                    (reasoned if excused(row) else counted).add(group)
            return {
                group: either(added[group]) if group in added else 0
                for group in sorted(reasoned - counted)
            }

        focal_all_slots = focal_filter[0] if focal_filter is not None else False
        wm_all_slots = wm_filter[0] if wm_filter is not None else False

        for pid, entries in sorted_people:
            check()
            if (named is not None and pid not in named) or not takes(pid):
                continue  # the rule names other people (policy_applies would say no to every duty)
            if candidate_pids is not None and pid not in candidate_pids:
                continue

            def penalise(expression, policy, worst=1, bound=1, *, _pid=pid):
                original_penalise(
                    expression, {**policy, "_score_person": _pid}, worst, bound
                )

            p_has_ot = person_has_overtime[pid]
            p_has_stay = pid in people_with_stays
            p_has_reason = person_has_fixed_reason[pid] or p_has_stay
            p_all_in_focus = person_all_in_focus[pid]
            p_has_approved_exc = (
                exc_allowed and (policy_id, policy_rev, pid) in approved_exc_keys
            )
            p_has_any_exc = exc_allowed and (policy_id, pid) in exc_policy_person

            decide = None
            if use_slot_index:
                sids = person_slot_ids[pid]
                focal = select_entries(
                    entries, sids, pid, scope, focal_filter, include_overtime, p_has_ot
                )
                # Travel binds a pair, and the duty it names can stand in the rota
                # before or after (`pair_scope`).
                if not focal and not (travel and person_has_focus[pid]):
                    continue
                if travel:
                    selected = (
                        list(entries)
                        if (include_overtime or not p_has_ot)
                        else [row for row in entries if not row[1].get("overtime")]
                    )
                else:
                    selected = select_entries(
                        entries,
                        sids,
                        pid,
                        wm_scope,
                        wm_filter,
                        include_overtime,
                        p_has_ot,
                        copy_list=True,
                    )
                is_selected_sorted = person_sorted[pid]
            else:
                person_entries = (
                    week_parts(data, policy, entries) if needs_week_parts else entries
                )
                if has_counted_scope:
                    decide = deciding(data, policy, pid, person_entries, 1)
                    if (
                        decide
                        and kind in {"max_hours", "max_duties"}
                        and {
                            (id(row[0]), id(row[1]), *row[2:4])
                            for row in person_entries
                        }
                        <= {(id(row[0]), id(row[1]), *row[2:4]) for row in decide}
                    ):
                        decide = None  # nothing here is another limit's: this one holds whatever is worked
                if decide is not None:
                    focal = [
                        row
                        for row in person_entries
                        if row[0]["id"] in focus
                        and decide
                        and workload_matches(data, policy, pid, row[0], row[2], row[3])
                        and (include_overtime or not row[1].get("overtime"))
                    ]
                else:
                    focal = [
                        row
                        for row in workload_focal_entries(
                            data,
                            policy,
                            pid,
                            person_entries,
                            focus,
                            matcher=policy_applies,
                            reaches=reaches,
                        )
                        if include_overtime or not row[1].get("overtime")
                    ]
                # Travel binds a pair, and the duty it names can stand in the rota
                # before or after (`pair_scope`).
                if not focal and not (
                    travel and any(row[0]["id"] in focus for row in person_entries)
                ):
                    continue
                selected = [
                    row
                    for row in person_entries
                    if (
                        travel
                        or workload_matches(data, policy, pid, row[0], row[2], row[3])
                    )
                    and (include_overtime or not row[1].get("overtime"))
                ]
                is_selected_sorted = False

            # Every mandatory row here cites the same rule, person and sessions.
            focal_name = cache(
                lambda _p=policy, _pid=pid, _f=focal, _e=entries: policy_name(
                    _p,
                    data=data,
                    person_ids=[_pid],
                    session_ids=(
                        person_session_ids[_pid]
                        if _f is _e
                        else [row[0]["id"] for row in _f]
                    ),
                )
            )

            added_external = False
            ext_rows = external_by_person.get(pid)
            if ext_rows:
                for r, a, b in ext_rows:
                    if not workload_matches(data, policy, pid, None, a, b):
                        continue
                    if unknown_external:
                        if not focal:
                            # Unknown external work applies to duties named here.
                            continue
                        near = [
                            x
                            for _, _, c, d, x in focal
                            if a < d + timedelta(days=31) and c - timedelta(days=31) < b
                        ]
                        if is_mandatory:
                            model.add(_sum_expr(near) == 0).with_name(focal_name())
                        else:
                            for x in near:
                                penalise(x, policy)
                        continue
                    selected.append(
                        (
                            {"id": "external:" + r["id"], "location_id": None},
                            {"overtime": False},
                            a,
                            b,
                            model.new_constant(1),
                        )
                    )
                    added_external = True
                    p_all_in_focus = False
                    is_selected_sorted = False

            if travel:
                if travel_all_typed_named:

                    def names(row):
                        return row[0].get("assignment_type_id") is not None
                elif travel_named_mask is not None:
                    # Key by (shift_obj_id, start, end) so runs() tuples match.
                    slot_named = {
                        (id(row[0]), row[2], row[3]): travel_named_mask[s_id]
                        for row, s_id in zip(entries, person_slot_ids[pid], strict=True)
                    }

                    def names(row, _slot_named=slot_named):
                        res = _slot_named.get((id(row[0]), row[2], row[3]))
                        return False if res is None else res
                else:
                    names = pair_scope(data, policy, pid)
                # Focus duties at identical times and place are one run (cp_sat.runs).
                if not is_selected_sorted:
                    selected.sort(key=lambda row: (row[2], row[3]))
                if travel_all_typed_named and p_all_in_focus and all_slots_valid_span and not p_has_stay:
                    ordered = runs(
                        selected,
                        lambda row: (
                            row[2],
                            row[3],
                            row[0]["location_id"],
                            row[0].get("assignment_type_id") is not None,
                        ),
                    )
                else:
                    ordered = runs(
                        selected,
                        lambda row, _names=names, _stay=p_has_stay, _excused=excused: (
                            (row[2], row[3], row[0]["location_id"], _names(row), _stay and _excused(row))
                            if row[0]["id"] in focus and row[2] < row[3]
                            else None
                        ),
                    )
                ordered_starts = [row[2] for row in ordered]
                has_null_loc = any(not row[0]["location_id"] for row in ordered)
                for i, (s, _, a, b, x) in enumerate(ordered):
                    s_loc = s["location_id"]
                    if s_loc and not has_null_loc and not is_from_loc(s_loc):
                        continue
                    s_in_focus = p_all_in_focus or s["id"] in focus
                    s_from = is_from_loc(s_loc) if s_loc else False
                    j_limit = bisect_left(ordered_starts, b + travel_min_gap, i + 1)
                    if j_limit <= i + 1:
                        continue
                    blockers = None
                    for j in range(i + 1, j_limit):
                        t, _, c, d, y = ordered[j]
                        if not s_in_focus and t["id"] not in focus:
                            continue
                        if c < b:
                            continue  # overlapping work is exclusive already
                        t_loc = t["location_id"]
                        known = s_loc and t_loc
                        if known and not (s_from and is_to_loc(t_loc)):
                            continue
                        if p_has_approved_exc and exception_for(
                            data, policy, pid, min(b, c), max(b, c)
                        ):
                            continue
                        if (
                            known
                            and p_has_reason
                            and (excused(ordered[i]) or excused(ordered[j]))
                        ):
                            continue
                        if not (names(ordered[i]) or names(ordered[j])):
                            continue
                        if blockers is None:
                            blockers = workload_gap_blockers(ordered, i, limit=j_limit)
                        blk_terms = [choice for k, choice in blockers if k < j]
                        expression = x + y - _sum_expr(blk_terms)
                        if is_mandatory:
                            # The two duties of the pair, as for rest: the named one need not be of this rota.
                            model.add(expression <= 1).with_name(
                                policy_name(
                                    policy,
                                    data=data,
                                    person_ids=[pid],
                                    session_ids=[s["id"], t["id"]],
                                    start=a,
                                    end=d,
                                )
                            )
                        else:
                            violation = soft_excess(
                                expression, 1, [], 1, "travel_preference"
                            )
                            penalise(violation, policy)
                continue
            p_has_fixed = is_mandatory and (
                added_external or get_person_has_fixed(pid, entries)
            )

            all_selected_focal = (
                not added_external
                and len(focal) == len(selected)
                and (
                    (focal_all_slots and wm_all_slots)
                    or all(
                        a_row is b_row
                        for a_row, b_row in zip(focal, selected, strict=True)
                    )
                )
            )

            if kind == "max_consecutive_weekends":
                weekends, focused, overtime = (
                    defaultdict(list),
                    defaultdict(list),
                    defaultdict(list),
                )
                context_weekends = defaultdict(bool)
                focal_ids = None if all_selected_focal else {id(row) for row in focal}
                if weekend_all_day:
                    weekend_groups = defaultdict(list)
                    for row in selected:
                        a, b = row[2], row[3]
                        if a < b:
                            wkey = (a, b)
                            w_firsts = weekend_slot_cache.get(wkey)
                            if w_firsts is None:
                                w_firsts = tuple(
                                    presence_weekends(((a, b),), zone, rule)
                                )
                                weekend_slot_cache[wkey] = w_firsts
                            for first in w_firsts:
                                weekend_groups[first].append(row)
                else:
                    weekend_groups = workload_weekend_groups(
                        data, policy, pid, selected
                    )
                for first, rows in weekend_groups.items():
                    wk_list = weekends[first]
                    for row in rows:
                        x = row[4]
                        wk_list.append(x)
                        if all_selected_focal or id(row) in focal_ids:
                            focused[first].append(x)
                        if row[1].get("overtime"):
                            overtime[first].append(x)
                        if p_has_fixed and fixed(row):
                            context_weekends[first] = True
                sorted_weekends = sorted(weekends)
                worked = {day: either(weekends[day]) for day in sorted_weekends}
                any_focal = either([row[4] for row in focal])
                ends = (
                    None
                    if decide is None
                    else workload_weekend_groups(data, policy, pid, decide)
                )
                w_max = rule["maximum"]
                w_days = rule["weekend_days"]
                w_ot_only = rule["overtime_only"]
                for last in sorted_weekends:
                    if ends is not None and last not in ends:
                        continue
                    window = [last - timedelta(weeks=i) for i in range(w_max, -1, -1)]
                    if not all(day in worked for day in window):
                        continue
                    span = None
                    if p_has_approved_exc:
                        span = (
                            local_midnight(window[0], zone),
                            local_midnight(last + timedelta(days=w_days), zone),
                        )
                        if exception_for(data, policy, pid, *span):
                            continue
                    enabled = [
                        any_focal,
                        either([x for day in window for x in focused[day]]),
                    ]
                    if ends is not None:
                        enabled.append(either([row[4] for row in ends[last]]))
                    if w_ot_only:
                        enabled.append(
                            either([x for day in window for x in overtime[day]])
                        )
                    expression = _sum_expr([worked[day] for day in window])
                    if is_mandatory:
                        context_count = (
                            sum(context_weekends.get(day, False) for day in window)
                            if p_has_fixed
                            else 0
                        )
                        bound = (
                            kept_bound(w_max, context_count, enabled)
                            if p_has_fixed
                            else w_max
                        )
                        # A week excuses the window only while all its chosen work is excused.
                        if p_has_reason:
                            if span is None:
                                span = (
                                    local_midnight(window[0], zone),
                                    local_midnight(last + timedelta(days=w_days), zone),
                                )
                            span_rows = [
                                row
                                for row in selected
                                if overlaps(*span, row[2], row[3])
                            ]
                            only_excused, fixed_excused_weeks = excused_only_groups(
                                span_rows,
                                lambda day: day - timedelta(days=day.weekday()),
                                excused,
                            )
                            if only_excused:
                                if fixed_excused_weeks:
                                    bound = w_max
                                elif bound > w_max and p_has_stay:
                                    # Weeks in only_excused without fixed_excused_weeks come from
                                    # removable _stays_as_booked excused bookings; if any such week
                                    # had no unexcused original booking in span, the saved draft
                                    # already excused this window and must keep the real limit.
                                    unexc_orig_weeks = set()
                                    seen_shifts = set()
                                    for row in span_rows:
                                        if fixed(row):
                                            continue
                                        shift = row[0]
                                        sh_id = id(shift)
                                        if sh_id in seen_shifts:
                                            continue
                                        seen_shifts.add(sh_id)
                                        for orig_p in shift.get("participants", ()):
                                            if (
                                                orig_p.get("person_id") == pid
                                                and (
                                                    include_overtime
                                                    or not orig_p.get("overtime")
                                                )
                                                and not excuse(
                                                    shift["id"], orig_p, kept=True
                                                )
                                            ):
                                                orig_start = (
                                                    orig_p.get("start")
                                                    or shift["start"]
                                                )
                                                orig_end = (
                                                    orig_p.get("end") or shift["end"]
                                                )
                                                orig_a = (
                                                    row[2]
                                                    if orig_start == row[1].get("start")
                                                    else aware(orig_start)
                                                )
                                                orig_b = (
                                                    row[3]
                                                    if orig_end == row[1].get("end")
                                                    else aware(orig_end)
                                                )
                                                if overlaps(*span, orig_a, orig_b):
                                                    orig_day = start_date(orig_a)
                                                    unexc_orig_weeks.add(
                                                        orig_day
                                                        - timedelta(
                                                            days=orig_day.weekday()
                                                        )
                                                    )
                                    if any(
                                        wk not in unexc_orig_weeks
                                        for wk in only_excused
                                    ):
                                        bound = w_max
                                expression = expression - _sum_expr(list(only_excused.values()))
                        model.add(expression <= bound).with_name(
                            focal_name()
                        ).only_enforce_if(enabled)
                    else:
                        violation = soft_excess(
                            expression, w_max, enabled, 1, "weekend_preference"
                        )
                        penalise(violation, policy)
                continue
            if kind == "max_consecutive_days":
                has_removable_excused = p_has_stay and any(
                    row[1].get("_stays_as_booked") and excused(row) for row in selected
                )
                ended = (
                    reasoned_groups(selected, lambda day: day)
                    if p_has_reason and not has_removable_excused else {}
                )
                groups = defaultdict(list)
                for row in selected:
                    for day in span_days(row[2], row[3]):
                        groups[day].append(row)
                day_terms = {
                    day: [row[4] for row in rows] for day, rows in groups.items()
                }
                if all_selected_focal:
                    focal_terms = day_terms
                else:
                    focus_groups = defaultdict(list)
                    for row in focal:
                        for day in span_days(row[2], row[3]):
                            focus_groups[day].append(row)
                    focal_terms = {
                        day: [row[4] for row in focus_groups.get(day, ())]
                        for day in groups
                    }
                if decide is None:
                    decisive = None
                else:
                    decisive_map = defaultdict(list)
                    for row in decide:
                        for day in span_days(row[2], row[3]):
                            decisive_map[day].append(row[4])
                    decisive = dict(decisive_map)
                days = sorted(day_terms)
                worked = {day: either(day_terms[day]) for day in days}
                extension = rule.get("overtime_extension_days", 0)
                ordinary = (
                    {
                        day: either(
                            [row[4] for row in rows if not row[1].get("overtime")]
                        )
                        for day, rows in groups.items()
                    }
                    if extension
                    else {}
                )
                has_exceptions = p_has_any_exc
                if is_mandatory and not has_exceptions and not extension and not has_removable_excused:
                    # A run longer than the maximum that touches rota work always contains maximum+1
                    # consecutive worked days with rota work among them, and vice versa: one sliding
                    # window per day instead of run-length counters. Days with only reasoned work are always worked and
                    # do not count, so a window runs on over them until new work ends their excuse.
                    k = rule["maximum"]
                    focal_ids = (
                        None if all_selected_focal else {id(row) for row in focal}
                    )
                    if p_has_fixed:
                        context_days = {
                            day: any(fixed(row) for row in rows)
                            for day, rows in groups.items()
                        }
                    elif decisive is not None:
                        context_days = {day: False for day in groups}
                    else:
                        context_days = None
                    # Validation reports a run from its first day, so kept work earlier
                    # in it counts too. When p_has_fixed is False, context_count is always
                    # 0 <= k, so kept_runs cannot raise bound in the sliding-window path.
                    kept_runs = None
                    if p_has_fixed:
                        kept_runs = {}
                        for day in days:
                            kept_runs[day] = _kept(day_terms[day]) and (
                                _kept(focal_terms[day])
                                or kept_runs.get(day - _ONE_DAY, False)
                            )
                    if not ended and all_selected_focal and decisive is None:
                        for window in consecutive_windows(days, ended, k):
                            expression = _sum_expr([worked[day] for day in window])
                            if isinstance(expression, int):
                                continue
                            if (
                                kept_runs is not None
                                and kept_runs[window[-1]]
                                and context_days is not None
                            ):
                                bound = max(
                                    k,
                                    sum(context_days.get(day, False) for day in window),
                                )
                            else:
                                bound = k
                            model.add(expression <= bound).with_name(focal_name())
                    else:
                        windows = (
                            consecutive_windows(days, ended, k)
                            if decisive is None
                            else windows_ending_on(days, decisive, ended, context_days, k)
                        )
                        for window in windows:
                            focal_here = [x for day in window for x in focal_terms[day]]
                            if not focal_here:
                                continue
                            counting = [day for day in window if day not in ended]
                            excused_count = len(window) - len(counting)
                            context_count = (
                                sum(context_days.get(day, False) for day in counting)
                                if p_has_fixed
                                else 0
                            )
                            # One counting day off breaks the run: the weight leaves
                            # room for every ended excuse.
                            c_sum = _sum_expr([worked[day] for day in counting])
                            e_sum = (
                                _sum_expr(
                                    [ended[day] for day in window if day in ended]
                                )
                                if excused_count
                                else 0
                            )
                            expression = (
                                ((1 + excused_count) * c_sum + e_sum)
                                if excused_count
                                else c_sum
                            )
                            if isinstance(expression, int):
                                # Only reasoned days, and no new work can start on them.
                                continue
                            gates = (
                                []
                                if (
                                    all_selected_focal
                                    or all(
                                        id(row) in focal_ids
                                        for day in window
                                        for row in groups[day]
                                    )
                                )
                                else [either(focal_here)]
                            )
                            breaks = bool(kept_runs is not None and kept_runs[window[-1]])
                            if decisive is not None:  # only the last day has this limit's number
                                breaks = breaks and _kept(decisive[window[-1]])
                                gates += [either(decisive[window[-1]])] + (
                                    [ended[window[-1]]] if window[-1] in ended else []
                                )
                            bound = max(
                                k, len(counting) - 1, context_count if breaks else 0
                            )
                            constraint = model.add(
                                expression <= bound + excused_count * len(counting)
                            ).with_name(focal_name())
                            if gates:
                                constraint.only_enforce_if(gates)
                    continue
                kept_runs = None
                if p_has_fixed:
                    # Validation reports a run from its first day, so rota work kept earlier in it counts too.
                    kept_runs = {}
                    for day in days:
                        kept_runs[day] = _kept(day_terms[day]) and (
                            _kept(focal_terms[day])
                            or kept_runs.get(day - _ONE_DAY, False)
                        )
                if has_removable_excused:
                    only_excused, fixed_excused_days = excused_only_groups(selected, lambda day: day, excused)
                else:
                    only_excused = {day: 1 - expr for day, expr in ended.items()}
                    fixed_excused_days = set(ended)
                previous_run, previous_focus, previous_ordinary, previous_excused = (
                    0,
                    0,
                    0,
                    0,
                )
                stays = {}  # day: (days, ordinary days, excused days) of the run up to it that kept work alone makes
                for i, day in enumerate(days):
                    if not i or day - days[i - 1] != _ONE_DAY:
                        (
                            previous_run,
                            previous_focus,
                            previous_ordinary,
                            previous_excused,
                        ) = 0, 0, 0, 0
                    if kept_runs is not None and _kept(day_terms[day]):
                        run, plain, reasoned = stays.get(day - _ONE_DAY, (0, 0, 0))
                        stays[day] = (
                            run + 1,
                            plain
                            + _kept(
                                [
                                    row[4]
                                    for row in groups[day]
                                    if not row[1].get("overtime")
                                ]
                            ),
                            reasoned + (day in fixed_excused_days),
                        )
                    length = model.new_int_var(0, len(days), "consecutive_days")
                    model.add(length == previous_run + 1).only_enforce_if(worked[day])
                    model.add(length == 0).only_enforce_if(worked[day].Not())
                    counted = length
                    if extension:
                        ordinary_length = model.new_int_var(
                            0, len(days), "ordinary_consecutive_days"
                        )
                        model.add(
                            ordinary_length == previous_ordinary + ordinary[day]
                        ).only_enforce_if(worked[day])
                        model.add(ordinary_length == 0).only_enforce_if(
                            worked[day].Not()
                        )

                        n_days = len(days)

                        def maximum_of(*expressions, _limit=n_days):
                            maximum = model.new_int_var(
                                0, _limit, "counted_consecutive_days"
                            )
                            model.add_max_equality(maximum, expressions)
                            return maximum

                        counted = consecutive_day_count(
                            rule, length, ordinary_length, max_of=maximum_of
                        )
                        previous_ordinary = ordinary_length
                    unexcused = counted
                    if only_excused:
                        excused_length = model.new_int_var(
                            0, len(days), "excused_consecutive_days"
                        )
                        model.add(
                            excused_length
                            == previous_excused
                            + only_excused.get(day, 0)
                        ).only_enforce_if(worked[day])
                        model.add(excused_length == 0).only_enforce_if(
                            worked[day].Not()
                        )
                        unexcused = counted - excused_length
                        previous_excused = excused_length
                    # A run that kept work alone makes too long stays as it is: report-only, but never a day longer and
                    # never with more ordinary days. Every other run has the limit itself.
                    limit, kept_length = rule["maximum"], None
                    if (
                        is_mandatory
                        and kept_runs is not None
                        and kept_runs[day]
                        and (decisive is None or _kept(decisive.get(day, [])))
                    ):
                        run, plain, reasoned = stays[day]
                        made = consecutive_day_count(rule, run, plain) - reasoned
                        if made > limit:
                            limit, kept_length = made, run
                    current_focus = either([previous_focus] + focal_terms[day])
                    focused_run = model.new_bool_var("focused_run")
                    model.add_min_equality(focused_run, [worked[day], current_focus])
                    here = focused_run
                    if decisive is not None:  # this limit gives the number on this day
                        here = model.new_bool_var("decided_run")
                        model.add_min_equality(
                            here, [focused_run, either(decisive.get(day, []))]
                        )
                    # Without exceptions one counter suffices. Exceptions are
                    # tied to the actual run start, not arbitrary sliding windows.
                    if has_exceptions:
                        for n in range(rule["maximum"] + 1, i + 2):
                            first = day - timedelta(days=n - 1)
                            if first not in worked or (
                                p_has_approved_exc
                                and exception_for(
                                    data,
                                    policy,
                                    pid,
                                    local_midnight(first, zone),
                                    local_midnight(day + _ONE_DAY, zone),
                                )
                            ):
                                continue
                            exact = model.new_bool_var("run_length")
                            model.add(length == n).only_enforce_if(exact)
                            model.add(length != n).only_enforce_if(exact.Not())
                            if is_mandatory:
                                model.add(
                                    unexcused
                                    <= (
                                        limit
                                        if n == kept_length
                                        else rule["maximum"]
                                    )
                                ).with_name(focal_name()).only_enforce_if([exact, here])
                                if extension and n == kept_length:
                                    model.add(ordinary_length <= plain).with_name(
                                        focal_name()
                                    ).only_enforce_if([exact, here])
                            elif extension:
                                excess = soft_excess(
                                    counted,
                                    rule["maximum"],
                                    [exact, here],
                                    len(days),
                                    "consecutive_preference",
                                )
                                penalise(
                                    excess,
                                    policy,
                                    min(3, max(1, len(days) - rule["maximum"])),
                                    len(days),
                                )
                            else:
                                violation = model.new_bool_var("consecutive_preference")
                                model.add_min_equality(violation, [exact, here])
                                penalise(
                                    (n - rule["maximum"]) * violation,
                                    policy,
                                    min(3, max(1, len(days) - rule["maximum"])),
                                    len(days),
                                )
                    elif is_mandatory:
                        model.add(unexcused <= limit).with_name(
                            focal_name()
                        ).only_enforce_if(here)
                        if kept_length is not None:
                            model.add(length <= kept_length).with_name(
                                focal_name()
                            ).only_enforce_if(here)
                            if extension:
                                model.add(ordinary_length <= plain).with_name(
                                    focal_name()
                                ).only_enforce_if(here)
                    else:
                        excess = soft_excess(
                            counted,
                            rule["maximum"],
                            [here],
                            len(days),
                            "consecutive_preference",
                        )
                        # Excess days along a run; three days over is the worst plausible value.
                        penalise(
                            excess,
                            policy,
                            min(3, max(1, len(days) - rule["maximum"])),
                            len(days),
                        )
                    previous_run, previous_focus = length, focused_run
                continue

            w_kind = rule["window"]
            w_days = rule.get("window_days")
            windows = defaultdict(list)
            for _, _, a, b, x in selected:
                for interval in windows_of(a, b, w_kind, w_days):
                    windows[interval].append(x)
            # Rows sorted by start, so each window looks only at nearby rows (not every row per window).
            if not is_selected_sorted:
                selected.sort(key=lambda row: (row[2], row[3]))
            starts = [row[2] for row in selected]
            is_max_hours = kind == "max_hours"
            group_by = rule.get("group_by", "all")
            is_rolling = w_kind == "rolling"
            longest = (
                max((row[3] - row[2] for row in selected), default=timedelta(0))
                if (is_max_hours or is_rolling or decide is not None)
                else timedelta(0)
            )
            focal_ids = None if all_selected_focal else {id(row) for row in focal}
            # A mandatory rolling total needs neither switches nor end-anchored windows while every row it counts is
            # rota work the rule applies to. Of the chosen work in an exceeded window [a, a + W), take the duty running
            # at a, or else the first to start after a. That duty's own window [start, start + W) counts at least as
            # much: every later start for duties; for hours, sliding there adds a covered instant for each one it can
            # lose, as chosen duties never overlap. The duty is counted, so the rule applies to it and its window is on.
            # This needs one bound everywhere: an exception, or work already fixed near by (which may raise a bound
            # here or in keep_no_worse), keeps the full form. So does advice, which is charged for every window, and a limit
            # that counts more than its own work (`decide`): in a later window another number can be the one that holds.
            movable = (
                decide is None
                and is_rolling
                and is_mandatory
                and allowance is None
                and group_by == "all"
                and not p_has_any_exc
            )
            own_starts = set(starts) if movable else None
            settled = (
                [
                    (row[2], row[3])
                    for row in selected
                    if (
                        var_meta_get(row[4].index)
                        if isinstance(row[4], IntVar)
                        else None
                    )
                    in (1, 3, 4)
                    or (not isinstance(row[4], IntVar) and row[4].domain.min() > 0)
                    or (
                        isinstance(row[4], IntVar)
                        and row[4].index not in var_meta
                        and classify_var(row[4]) in (1, 3, 4)
                    )
                ]
                if (movable and (added_external or get_person_has_fixed(pid, entries)))
                else ()
            )
            max_hours_limit = (
                int(Fraction(str(rule["hours"])) * 3_600_000_000 + Fraction(18, 5))
                if is_max_hours
                else None
            )
            for (a, b), origins in sorted(windows.items()):
                if decide is None:
                    decided = holding = None
                    last, ends = [], [[], []]
                    if is_max_hours:
                        nearby = [
                            row
                            for row in selected[
                                bisect_left(starts, a - longest) : bisect_left(starts, b)
                            ]
                            if a < row[3]
                        ]
                        window_rows = nearby
                    elif all_slots_valid_span and not added_external:
                        # Hours count every duty touching the window. Calendar duty limits
                        # count duties by their start.
                        window_rows = selected[
                            bisect_left(starts, a) : bisect_left(starts, b)
                        ]
                    else:
                        window_rows = [
                            row
                            for row in selected[
                                bisect_left(starts, a) : bisect_left(starts, b)
                            ]
                            if a < row[3]
                        ]
                else:
                    nearby = [
                        row
                        for row in selected[
                            bisect_left(starts, a - longest) : bisect_left(starts, b)
                        ]
                        if a < row[3]
                    ]
                    own = deciding_in(rule, decide, a, b)
                    decided = holding = [row[4] for row in own]
                    last, ends = [], [[], []]
                    if (
                        own == []
                        and "_beside" in policy
                        and (through := deciding_in(rule, decide.through, a, b))
                    ):
                        nearby, holding = its_work(decide, nearby, (), ()), [
                            row[4] for row in through
                        ]
                    elif own and decide.others is not None:
                        # a number has the whole period only where the last work there is its own
                        others = deciding_in(rule, decide.others, a, b)
                        nearby = its_work(
                            decide, nearby, own, others if "_others" in policy else ()
                        )
                        ends = [
                            [(row[4], own_end(rule, row, b)) for row in rows]
                            for rows in (own, others)
                        ]
                        if "_others" in policy:
                            holding = last_worked(model, *ends)
                        elif not any(
                            end > min(end for _, end in ends[0]) for _, end in ends[1]
                        ):
                            continue  # its last work is always the last one: the limit for all of the work says it already
                        elif not is_mandatory:
                            last = last_worked(
                                model, *ends
                            )  # an advice over in all of the work is not over a second time in its own
                    # Hours count every duty touching the window. Calendar duty limits count duties by their start.
                    window_rows = (
                        nearby
                        if is_max_hours
                        else [row for row in nearby if a <= row[2]]
                    )
                if all_selected_focal:
                    if not window_rows or holding == []:
                        continue
                    focal_here = None
                else:
                    focal_here = [row[4] for row in window_rows if id(row) in focal_ids]
                    if not focal_here or holding == []:
                        continue
                if p_has_approved_exc and exception_for(data, policy, pid, a, b):
                    continue
                plain = (
                    movable
                    and (
                        all_selected_focal
                        or all(id(row) in focal_ids for row in window_rows)
                    )
                    and (
                        not settled
                        or not any(
                            c < b + (b - a) and a - longest < d for c, d in settled
                        )
                    )
                )
                if plain and a not in own_starts:
                    continue  # only a duty's end makes this window: the windows from duty starts imply it
                gate = []

                def enabled(
                    origins=origins,
                    focal_here=focal_here,
                    window_rows=window_rows,
                    decided=holding,
                    last=last,
                    _gate=gate,
                ):
                    """Window is on: some duty touching it and some focal duty."""
                    if not _gate:
                        fh = (
                            [row[4] for row in window_rows]
                            if focal_here is None
                            else focal_here
                        )
                        _gate.extend(
                            [
                                either(origins),
                                either(fh),
                                *([] if decided is None else [either(decided)]),
                                *([either(last).Not()] if last else []),
                            ]
                        )
                    return _gate
                groups = defaultdict(list)
                focused_groups = defaultdict(list)
                context_totals = defaultdict(int)
                if not is_max_hours and group_by == "supervisor":
                    kept_group_terms = defaultdict(list)
                    new_group_terms = defaultdict(list)
                    kept_group_focal = defaultdict(bool)
                if is_max_hours:
                    matching = (
                        [row for row in nearby if not excused(row)]
                        if p_has_reason
                        else nearby
                    )
                    counted_rows = matching
                    boundaries = sorted(
                        {a, b}
                        | {max(a, c) for _, _, c, d, _ in matching}
                        | {min(b, d) for _, _, c, d, _ in matching}
                    )
                    for lo, hi in zip(boundaries, boundaries[1:], strict=False):
                        covering = [
                            row for row in matching if row[2] <= lo and hi <= row[3]
                        ]
                        # Work covering one stretch of time overlaps, so at most one of it is chosen (unless two
                        # rows are fixed work outside the focus): the sum is the "any" literal, without a new one.
                        if (
                            p_all_in_focus
                            or sum(row[0]["id"] not in focus for row in covering) <= 1
                        ):
                            present = _sum_expr([row[4] for row in covering])
                        else:
                            present = either([row[4] for row in covering])
                        minutes = (hi - lo) // _ONE_US
                        groups[None].append(minutes * present)
                        if p_has_fixed and any(fixed(row) for row in covering):
                            context_totals[None] += minutes
                    # Integer microseconds preserve timestamps; canonical comparison allows 1e-9 hours.
                    maximum = max_hours_limit
                    ceiling = (b - a) // _ONE_US
                elif group_by == "all" and not p_has_reason:
                    maximum, ceiling = rule["maximum"], len(selected)
                    counted_rows = window_rows
                    groups[None] = [row[4] for row in window_rows]
                    if p_has_fixed:
                        fc_count = sum(1 for row in window_rows if fixed(row))
                        if fc_count:
                            context_totals[None] = fc_count
                else:
                    maximum, ceiling = rule["maximum"], len(selected)
                    counted_rows = []
                    for row in window_rows:
                        shift, participant, c, d, x = row
                        left_out = excused(row) if p_has_reason else False
                        if not left_out:
                            counted_rows.append(row)
                        if group_by == "supervisor":
                            pairs = pairs_by_trainee[shift["id"], pid]
                            if not pairs and participant.get("supervisor_person_id"):
                                pairs = [(participant["supervisor_person_id"], x)]
                            is_fixed = fixed(row)
                            recorded_sup = (
                                participant.get("supervisor_person_id")
                                if is_fixed
                                else None
                            )
                            is_focal_row = all_selected_focal or id(row) in focal_ids
                            if left_out:
                                # Not counted, but it still puts the limit in force for its supervisor.
                                if is_focal_row:
                                    if participant.get("_stays_as_booked"):
                                        if participant.get("supervisor_person_id"):
                                            focused_groups[participant["supervisor_person_id"]].append(x)
                                    else:
                                        for supervisor, pair in pairs:
                                            focused_groups[supervisor].append(pair)
                                    if recorded_sup:
                                        kept_group_focal[recorded_sup] = True
                                continue
                            if not pairs:
                                if is_mandatory:
                                    if not (
                                        is_fixed
                                        and all(_kept([flag]) for flag in enabled())
                                    ):
                                        model.add(x == 0).with_name(
                                            focal_name()
                                        ).only_enforce_if(enabled())
                                else:
                                    penalise(
                                        soft_excess(
                                            x, 0, enabled(), 1, "supervisor_preference"
                                        ),
                                        policy,
                                    )
                            if pairs:
                                missing = model.new_bool_var(
                                    "supervisor_attribution_missing"
                                )
                                model.add_max_equality(
                                    missing,
                                    [0, x - _sum_expr([pair for _, pair in pairs])],
                                )
                                if is_mandatory:
                                    model.add(missing == 0).with_name(
                                        focal_name()
                                    ).only_enforce_if(enabled())
                                else:
                                    penalise(
                                        soft_excess(
                                            missing,
                                            0,
                                            enabled(),
                                            1,
                                            "supervisor_preference",
                                        ),
                                        policy,
                                    )
                            for supervisor, pair in pairs:
                                if pair is x:
                                    counted = x
                                elif is_fixed:
                                    counted = pair
                                else:
                                    counted = model.new_bool_var("supervised_work")
                                    model.add_min_equality(counted, [pair, x])
                                groups[supervisor].append(counted)
                                if is_focal_row:
                                    focused_groups[supervisor].append(counted)
                                if is_fixed and supervisor == recorded_sup:
                                    kept_group_terms[supervisor].append(counted)
                                    if is_focal_row:
                                        kept_group_focal[supervisor] = True
                                else:
                                    new_group_terms[supervisor].append(counted)
                        else:
                            key = start_weekday(c) if group_by == "weekday" else None
                            if not left_out:
                                groups[key].append(x)
                                if p_has_fixed and fixed(row):
                                    context_totals[key] += 1
                            if all_selected_focal or id(row) in focal_ids:
                                focused_groups[key].append(x)
                # Calendar windows contain every duty that touches them, so when all counted work is in the
                # rota being scheduled the window is necessarily active: a plain (stronger) linear constraint.
                implied = plain or (
                    decide is None
                    and not is_rolling
                    and group_by != "supervisor"
                    and (
                        all_selected_focal
                        or all(id(row) in focal_ids for row in counted_rows)
                    )
                )
                for key, terms in sorted(groups.items()):
                    active = () if implied else enabled()
                    if (
                        not implied
                        and not is_max_hours
                        and group_by in {"supervisor", "weekday"}
                    ):
                        active = enabled() + [either(focused_groups[key])]
                    expr = _sum_expr(terms)
                    if is_mandatory:
                        # Kept work that is over the number as it stands is no reason to refuse the rest, whatever comes after it.
                        stands = bool(
                            active and holding is not decided and kept_last(*ends)
                        )
                        if not is_max_hours and group_by == "supervisor":
                            kept_terms = kept_group_terms[key]
                            new_terms = new_group_terms[key]
                            enabled_flags = (
                                [
                                    *(
                                        flag
                                        for n, flag in enumerate(enabled())
                                        if n != 2 or not stands
                                    ),
                                    *([either(decided)] if stands else []),
                                ]
                                if stands
                                else enabled()
                            )
                            if (
                                all(_kept([flag]) for flag in enabled_flags)
                                and kept_group_focal[key]
                                and len(kept_terms) > maximum
                            ):
                                if not new_terms:
                                    continue  # only kept links exist in this window; nothing new can worsen it
                                bound = maximum + (
                                    allowance(ceiling) if allowance is not None else 0
                                )
                                model.add(expr <= bound).with_name(
                                    focal_name()
                                ).only_enforce_if(
                                    [*active, either(new_terms)]
                                )
                                continue
                        if p_has_fixed or stands:
                            bound = kept_bound(
                                maximum,
                                context_totals.get(key, 0),
                                [
                                    *(
                                        flag
                                        for n, flag in enumerate(active)
                                        if n != 2 or not stands
                                    ),
                                    *([either(decided)] if stands else []),
                                ],
                            )
                        else:
                            bound = maximum
                        if allowance is not None:
                            bound += allowance(ceiling)
                        constraint = model.add(expr <= bound).with_name(focal_name())
                        if active:
                            constraint.only_enforce_if(active)
                    else:
                        excess = soft_excess(
                            expr, maximum, active, ceiling, "workload_preference"
                        )
                        # Over the limit by the limit itself (at least one duty or one hour) is fully broken.
                        penalise(
                            excess,
                            policy,
                            max(maximum, 3_600_000_000 if is_max_hours else 1),
                            ceiling,
                        )

"""Workload limits on the same reserved windows used by validation."""
from bisect import bisect_left
from .solver_provenance import policy_name
from collections import defaultdict
from functools import cache
from datetime import timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo

from ortools.sat.python import cp_model

from .cp_sat import runs

from .conditions import counting_views, has_session_lines, scope_tree
from .time import aware, local_midnight
from .validation import (ancestor_ids, exception_for, named_people, person_free, policy_applies,
                         scope_intervals, workload_matches, workload_windows, person_rows, workload_gap_blockers,
                         workload_weekend_groups, consecutive_day_count)
from .weekends import presence_weekends


def _linear_sum(terms):
    if not terms:
        return 0
    if len(terms) == 1:
        return terms[0]
    return cp_model.LinearExpr.sum(terms)


def _weighted_sum(vars_list, coeffs_list):
    if not vars_list:
        return 0
    return cp_model.LinearExpr.weighted_sum(vars_list, coeffs_list)


def add_workload_limits(model, data, by_person, pairings, penalise, *, allowance=None):
    """`penalise(expression, policy, worst, bound)` puts an advisory breach on the common scale."""
    check = data.get('_check_budget', lambda: None)
    original_penalise = penalise
    zone, focus = data['organisation']['timezone'], set(data['focus_ids'])
    tz = ZoneInfo(zone)
    editable = set(data.get('_generation_editable', focus))
    has_non_editable = any(row[0]['id'] not in editable for entries in by_person.values() for row in entries)
    has_non_focus = any(row[0]['id'] not in focus for entries in by_person.values() for row in entries)
    exception_pairs = {(e['policy_id'], e['person_id']) for e in data['exceptions']}
    ancestor_cache = {}
    score_domains = getattr(model, '_score_domains', None)
    if score_domains is None:
        score_domains = model._score_domains = {}
    one_day = timedelta(days=1)
    one_us = timedelta(microseconds=1)

    @cache
    def slot_days(a, b):
        day = a.astimezone(tz).date()
        last = (b - one_us).astimezone(tz).date()
        if day == last:
            return (day,)
        out = []
        while day <= last:
            out.append(day)
            day += one_day
        return tuple(out)

    def fast_day_groups(rows):
        days = defaultdict(list)
        for row in rows:
            for day in slot_days(row[2], row[3]):
                days[day].append(row)
        return days

    def fixed_context(row):
        """A non-editable assignment that is already present in the draft."""
        if not has_non_editable:
            return False
        value = row[4]
        return (row[0]['id'] not in editable and
                hasattr(value, 'domain') and value.domain.min() == value.domain.max() == 1)

    @cache
    def windows_of(a, b, window, days):
        return tuple(sorted(workload_windows(a, b, {'window': window, 'window_days': days}, zone, data['organisation']['week_start'])))
    pairs_by_trainee = defaultdict(list)
    for (sid, pid, supervisor), pair in sorted(pairings.items()):
        pairs_by_trainee[sid, pid].append((supervisor, pair))

    flags = {}
    int_var = cp_model.IntVar

    def _var_bounds(x):
        idx = x.index
        pair = score_domains.get(idx)
        if pair is None:
            dom = x.domain
            pair = score_domains[idx] = (dom.min(), dom.max())
        return pair

    def either(xs):
        """A literal that is true exactly when any of xs is; one per distinct set of duties."""
        live = []
        all_bool = True
        for x in xs:
            if type(x) is int:
                if x == 1:
                    return model.new_constant(1)
                if x == 0:
                    continue
                x = model.new_constant(x)
                score_domains[x.index] = (x.domain.min(), x.domain.max())
                live.append(x)
                all_bool = False
                continue
            if isinstance(x, int_var):
                lo, hi = _var_bounds(x)
                if lo == 1 and hi == 1:
                    return model.new_constant(1)
                if lo == 0 and hi == 0:
                    continue
                live.append(x)
                if all_bool and not ((lo == 0 and hi == 1) or x.is_boolean):
                    all_bool = False
            else:
                dom = x.domain
                lo, hi = dom.min(), dom.max()
                if lo == 1 and hi == 1:
                    return model.new_constant(1)
                if lo == 0 and hi == 0:
                    continue
                live.append(x)
                all_bool = False
        if not live:
            return model.new_constant(0)
        if all_bool:
            if len(live) == 1:
                return live[0]
            key = frozenset(x.index for x in live)
            if len(key) == 1:
                return live[0]
            hit = flags.get(key)
            if hit is not None:
                return hit
        else:
            key = None
        flag = model.new_bool_var('work_present')
        score_domains[flag.index] = (0, 1)
        if key is not None:
            # Preserve the cached literal without expanding Boolean max into integer rows.
            model.add_bool_or(live).only_enforce_if(flag)
            model.add_bool_and([x.Not() for x in live]).only_enforce_if(flag.Not())
            flags[key] = flag
        else:
            model.add_max_equality(flag, live or [0])
        return flag

    def soft_excess(expression, maximum, active, bound, name):
        excess = model.new_int_var(0, bound, name)
        raw = model.new_int_var(0, bound, name + '_ungated') if active else excess
        model.add_max_equality(raw, [0, expression - maximum])
        if active:
            model.add(excess == raw).only_enforce_if(active)
            for flag in active:
                model.add(excess == 0).only_enforce_if(flag.Not())
        return excess

    for policy in counting_views(data, data['policies']):
        check()
        rule, scope = policy['definition']['rule'], policy['definition']['scope']
        if rule['kind'] not in {'max_hours', 'max_duties', 'max_consecutive_days', 'travel_buffer', 'max_consecutive_weekends'}:
            continue
        named = named_people(scope)
        include_ot = rule.get('include_overtime', True)
        pf_applies = {} if person_free(scope) else None
        pf_matches = {} if pf_applies is not None else None
        pf_weekends = {} if (pf_applies is not None and rule['kind'] == 'max_consecutive_weekends') else None
        max_hours_limit = (int(Fraction(str(rule['hours'])) * 3_600_000_000 + Fraction(18, 5))
                           if rule['kind'] == 'max_hours' else None)
        for pid, entries in sorted(by_person.items()):
            check()
            def penalise(expression, policy, worst=1, bound=1):
                original_penalise(expression, {**policy, '_score_person': pid}, worst, bound)
            if named is not None and pid not in named:
                continue  # the rule names other people (policy_applies would say no to every duty)
            if pf_applies is not None:
                focal = []
                focal_sids = []
                for row in entries:
                    sid = row[0]['id']
                    if sid not in focus:
                        continue
                    if not include_ot and row[1]['overtime']:
                        continue
                    key = (sid, row[2], row[3])
                    hit = pf_applies.get(key)
                    if hit is None:
                        hit = pf_applies[key] = policy_applies(data, policy, pid, row[0], row[2], row[3])
                    if hit:
                        focal.append(row)
                        focal_sids.append(sid)
            else:
                applies = {}  # regular and overtime forms of a duty share one answer
                for row in entries:
                    key = row[0]['id'], row[2], row[3]
                    if row[0]['id'] in focus and key not in applies:
                        applies[key] = policy_applies(data, policy, pid, row[0], row[2], row[3])
                focal = [row for row in entries if row[0]['id'] in focus and applies[row[0]['id'], row[2], row[3]]
                    and (include_ot or not row[1]['overtime'])]
                focal_sids = [row[0]['id'] for row in focal]
            if not focal:
                continue
            # Every mandatory row here cites the same rule, person and sessions: name it once, on first use.
            focal_name = cache(lambda sids=tuple(focal_sids): policy_name(policy, data=data, person_ids=[pid],
                                                                          session_ids=sids))
            if pf_matches is not None:
                selected = []
                for row in entries:
                    if not include_ot and row[1]['overtime']:
                        continue
                    key = (row[0]['id'], row[2], row[3])
                    hit = pf_matches.get(key)
                    if hit is None:
                        hit = pf_matches[key] = workload_matches(data, policy, pid, row[0], row[2], row[3])
                    if hit:
                        selected.append(row)
            else:
                selected = [row for row in entries if workload_matches(data, policy, pid, row[0], row[2], row[3])
                    and (include_ot or not row[1]['overtime'])]
            for r in person_rows(data, 'availability', pid):
                if r['person_id'] != pid or r['kind'] != 'external_commitment':
                    continue
                a, b = aware(r['start']), aware(r['end'])
                if not workload_matches(data, policy, pid, None, a, b):
                    continue
                unknown = (rule.get('overtime_only') or rule.get('group_by') == 'supervisor' or scope.get('service_id') or scope.get('service_ids')
                    or scope.get('location_id') or scope.get('assignment_type_id')
                    or scope.get('weekdays', list(range(7))) != list(range(7))
                    or scope.get('start_time', '00:00') != '00:00' or scope.get('end_time', '24:00') != '24:00'
                    or not rule.get('include_overtime', True) or has_session_lines(scope_tree(scope)))
                if unknown:
                    near = [x for _, _, c, d, x in focal if a < d + timedelta(days=31) and c - timedelta(days=31) < b]
                    if policy['definition']['severity'] == 'mandatory':
                        model.add(_linear_sum(near) == 0).with_name(focal_name())
                    else:
                        for x in near:
                            penalise(x, policy)
                    continue
                selected.append(({'id': 'external:' + r['id'], 'location_id': None}, {'overtime': False}, a, b, model.new_constant(1)))
            if rule['kind'] == 'travel_buffer':
                # Focus duties at identical times and place are one run (see cp_sat.runs): one pair per pair of slots.
                applying = {(row[0]['id'], row[2], row[3], row[1]['overtime']) for row in focal}
                ordered = runs(sorted(selected, key=lambda row: (row[2], row[3])), lambda row: (
                    row[2], row[3], row[0]['location_id'], (row[0]['id'], row[2], row[3], row[1]['overtime']) in applying)
                    if row[0]['id'] in focus and row[2] < row[3] else None)
                enabled = None
                for i, (s, sp, a, b, x) in enumerate(ordered):
                    blockers = None
                    for j in range(i + 1, len(ordered)):
                        t, tp, c, d, y = ordered[j]
                        if c - b >= timedelta(minutes=rule['minutes']):
                            break
                        if s['id'] not in focus and t['id'] not in focus:
                            continue
                        if c < b:
                            continue  # overlapping work is exclusive already
                        known = s['location_id'] and t['location_id']
                        if known:
                            s_anc = ancestor_cache.get(s['location_id'])
                            if s_anc is None:
                                s_anc = ancestor_cache[s['location_id']] = ancestor_ids(data, s['location_id'])
                            t_anc = ancestor_cache.get(t['location_id'])
                            if t_anc is None:
                                t_anc = ancestor_cache[t['location_id']] = ancestor_ids(data, t['location_id'])
                            if not (rule['from_location_id'] in s_anc and rule['to_location_id'] in t_anc):
                                continue
                        if exception_for(data, policy, pid, min(b, c), max(b, c)):
                            continue
                        if blockers is None:
                            blockers = workload_gap_blockers(ordered, i)
                        block_choices = [choice for k, choice in blockers if k < j]
                        expression = x + y - _linear_sum(block_choices) if block_choices else x + y
                        # The rule is on while any duty it applies to is chosen: when one of this pair is such a
                        # duty, the pair itself switches it on, so no condition is needed.
                        if ((s['id'], a, b, sp['overtime']) in applying or (t['id'], c, d, tp['overtime']) in applying):
                            active = []
                        else:
                            if enabled is None:
                                enabled = either([x for _, _, _, _, x in focal])
                            active = [enabled]
                        if policy['definition']['severity'] == 'mandatory':
                            model.add(expression <= 1).with_name(focal_name()).only_enforce_if(active)
                        else:
                            violation = soft_excess(expression, 1, active, 1, 'travel_preference')
                            penalise(violation, policy)
                continue
            if rule['kind'] == 'max_consecutive_weekends':
                weekends, focused, overtime = defaultdict(list), defaultdict(list), defaultdict(list)
                context_weekends, context_overtime = defaultdict(bool), defaultdict(bool)
                focal_ids = {id(row) for row in focal}
                if pf_weekends is not None:
                    wk_groups = defaultdict(list)
                    for row in selected:
                        wk_key = (row[2], row[3])
                        firsts = pf_weekends.get(wk_key)
                        if firsts is None:
                            firsts = pf_weekends[wk_key] = tuple(presence_weekends(
                                scope_intervals(data, scope, pid, row[2], row[3]), zone, rule))
                        for first in firsts:
                            wk_groups[first].append(row)
                else:
                    wk_groups = workload_weekend_groups(data, policy, pid, selected)
                for first, rows in wk_groups.items():
                    for row in rows:
                        x = row[4]
                        weekends[first].append(x)
                        if id(row) in focal_ids:
                            focused[first].append(x)
                        if row[1]['overtime']:
                            overtime[first].append(x)
                        if fixed_context(row):
                            context_weekends[first] = True
                            if row[1]['overtime']:
                                context_overtime[first] = True
                worked = {day: either(weekends[day]) for day in sorted(weekends)}
                any_focal = either([x for _, _, _, _, x in focal])
                for last in sorted(weekends):
                    window = [last - timedelta(weeks=i) for i in range(rule['maximum'], -1, -1)]
                    if not all(day in worked for day in window) or exception_for(data, policy, pid,
                        local_midnight(window[0], zone), local_midnight(last + timedelta(days=rule['weekend_days']), zone)):
                        continue
                    enabled = [any_focal, either([x for day in window for x in focused[day]])]
                    if rule['overtime_only']:
                        enabled.append(either([x for day in window for x in overtime[day]]))
                    expression = _linear_sum([worked[day] for day in window])
                    if policy['definition']['severity'] == 'mandatory':
                        context_count = sum((context_overtime if rule['overtime_only'] else context_weekends).get(day, False)
                                            for day in window)
                        # A fixed context breach is report-only.  A new duty may
                        # not add another worked weekend to that same window.
                        bound = max(rule['maximum'], context_count)
                        model.add(expression <= bound).with_name(focal_name()).only_enforce_if(enabled)
                    else:
                        violation = soft_excess(expression, rule['maximum'], enabled, 1, 'weekend_preference')
                        penalise(violation, policy)
                continue
            if rule['kind'] == 'max_consecutive_days':
                groups, focus_groups = fast_day_groups(selected), fast_day_groups(focal)
                day_terms = {day: [row[4] for row in rows] for day, rows in groups.items()}
                focal_terms = {day: [row[4] for row in focus_groups.get(day, [])] for day in groups}
                days = sorted(day_terms)
                worked = {day: either(day_terms[day]) for day in days}
                extension = rule.get('overtime_extension_days', 0)
                ordinary = {day: either([row[4] for row in rows if not row[1]['overtime']])
                            for day, rows in groups.items()} if extension else {}
                has_exceptions = bool(policy['definition'].get('exception_allowed')) and (policy['id'], pid) in exception_pairs
                context_days = ({day: any(fixed_context(row) for row in rows)
                                 for day, rows in groups.items()} if has_non_editable else {})
                if policy['definition']['severity'] == 'mandatory' and not has_exceptions and not extension:
                    # A run longer than the maximum that touches rota work always contains maximum+1
                    # consecutive worked days with rota work among them, and vice versa: one sliding
                    # window per day instead of run-length counters.
                    k = rule['maximum']
                    focal_index = {x.index for xs in focal_terms.values() for x in xs}
                    day_all_focal = {day: all(x.index in focal_index for x in xs) for day, xs in day_terms.items()}
                    for i in range(len(days) - k):
                        window = days[i:i + k + 1]
                        if window[-1] - window[0] != timedelta(days=k):
                            continue
                        focal_here = [x for day in window for x in focal_terms[day]]
                        if not focal_here:
                            continue
                        context_count = sum(context_days.get(day, False) for day in window) if context_days else 0
                        constraint = model.add(_linear_sum([worked[day] for day in window]) <= max(k, context_count)).with_name(focal_name())
                        if not all(day_all_focal[day] for day in window):
                            constraint.only_enforce_if(either(focal_here))
                    continue
                previous_run, previous_focus, previous_ordinary = 0, 0, 0
                for i, day in enumerate(days):
                    if not i or day - days[i - 1] != timedelta(days=1):
                        previous_run, previous_focus, previous_ordinary = 0, 0, 0
                    length = model.new_int_var(0, len(days), 'consecutive_days')
                    model.add(length == previous_run + 1).only_enforce_if(worked[day])
                    model.add(length == 0).only_enforce_if(worked[day].Not())
                    counted = length
                    if extension:
                        ordinary_length = model.new_int_var(0, len(days), 'ordinary_consecutive_days')
                        model.add(ordinary_length == previous_ordinary + ordinary[day]).only_enforce_if(worked[day])
                        model.add(ordinary_length == 0).only_enforce_if(worked[day].Not())

                        def maximum_of(*expressions):
                            maximum = model.new_int_var(0, len(days), 'counted_consecutive_days')
                            model.add_max_equality(maximum, expressions)
                            return maximum

                        counted = consecutive_day_count(rule, length, ordinary_length, max_of=maximum_of)
                        previous_ordinary = ordinary_length
                    current_focus = either([previous_focus] + focal_terms[day])
                    focused_run = model.new_bool_var('focused_run')
                    model.add_min_equality(focused_run, [worked[day], current_focus])
                    # Without exceptions one counter suffices. Exceptions are
                    # tied to the actual run start, not arbitrary sliding windows.
                    if has_exceptions:
                        for n in range(rule['maximum'] + 1, i + 2):
                            first = day - timedelta(days=n - 1)
                            if first not in worked or exception_for(data, policy, pid,
                                    local_midnight(first, zone), local_midnight(day + timedelta(days=1), zone)):
                                continue
                            exact = model.new_bool_var('run_length')
                            model.add(length == n).only_enforce_if(exact)
                            model.add(length != n).only_enforce_if(exact.Not())
                            if policy['definition']['severity'] == 'mandatory':
                                model.add(counted <= rule['maximum']).with_name(focal_name()).only_enforce_if([exact, focused_run])
                            elif extension:
                                excess = soft_excess(counted, rule['maximum'], [exact, focused_run], len(days), 'consecutive_preference')
                                penalise(excess, policy, min(3, max(1, len(days) - rule['maximum'])), len(days))
                            else:
                                violation = model.new_bool_var('consecutive_preference')
                                model.add_min_equality(violation, [exact, focused_run])
                                penalise((n - rule['maximum']) * violation, policy,
                                    min(3, max(1, len(days) - rule['maximum'])), len(days))
                    elif policy['definition']['severity'] == 'mandatory':
                        model.add(counted <= rule['maximum']).with_name(focal_name()).only_enforce_if(focused_run)
                    else:
                        excess = soft_excess(counted, rule['maximum'], [focused_run], len(days), 'consecutive_preference')
                        # Excess days along a run; three days over is the worst plausible value.
                        penalise(excess, policy, min(3, max(1, len(days) - rule['maximum'])), len(days))
                    previous_run, previous_focus = length, focused_run
                continue
            windows = defaultdict(list)
            win_kind, win_days = rule['window'], rule.get('window_days')
            for _, _, a, b, x in selected:
                for interval in windows_of(a, b, win_kind, win_days):
                    windows[interval].append(x)
            # Rows sorted by start, so each window looks only at nearby rows (not every row per window).
            selected.sort(key=lambda row: (row[2], row[3]))
            starts = [row[2] for row in selected]
            longest = max((row[3] - row[2] for row in selected), default=timedelta(0))
            focal_ids = {id(row) for row in focal}
            selected_is_focal = len(selected) == len(focal) and all(id(row) in focal_ids for row in selected)
            has_policy_exceptions = bool(policy['definition'].get('exception_allowed')) and (policy['id'], pid) in exception_pairs
            for (a, b), origins in sorted(windows.items()):
                nearby = [row for row in selected[bisect_left(starts, a - longest):bisect_left(starts, b)] if a < row[3]]
                focal_here = [row[4] for row in nearby] if selected_is_focal else [row[4] for row in nearby if id(row) in focal_ids]
                if not focal_here or (has_policy_exceptions and exception_for(data, policy, pid, a, b)):
                    continue
                gate = []

                def enabled(origins=origins, focal_here=focal_here):
                    """The window is on: some duty touching it and some duty the rule applies to (made when needed)."""
                    if not gate:
                        gate.extend([either(origins), either(focal_here)])
                    return gate
                groups = defaultdict(list)
                focused_groups = defaultdict(list)
                context_totals = defaultdict(int)
                if rule['kind'] == 'max_hours':
                    matching = nearby
                    counted_rows = matching
                    if (not has_non_focus or sum(row[0]['id'] not in focus for row in matching) <= 1) and (
                            not has_non_editable or not any(fixed_context(row) for row in matching)):
                        hour_vars, hour_coeffs = [], []
                        for row in matching:
                            c = row[2] if row[2] >= a else a
                            d = row[3] if row[3] <= b else b
                            if c < d:
                                hour_vars.append(row[4])
                                hour_coeffs.append((d - c) // one_us)
                    else:
                        add_at, rem_at = defaultdict(list), defaultdict(list)
                        boundary_set = {a, b}
                        for idx, row in enumerate(matching):
                            c, d = max(a, row[2]), min(b, row[3])
                            if c < d:
                                add_at[c].append((idx, row))
                                rem_at[d].append(idx)
                                boundary_set.add(c)
                                boundary_set.add(d)
                        boundaries = sorted(boundary_set)
                        active_rows = {}
                        hour_vars, hour_coeffs = [], []
                        for lo, hi in zip(boundaries, boundaries[1:]):
                            for idx in rem_at.get(lo, ()):
                                active_rows.pop(idx, None)
                            for idx, row in add_at.get(lo, ()):
                                active_rows[idx] = row
                            if not active_rows:
                                continue
                            covering = list(active_rows.values())
                            minutes = (hi - lo) // one_us
                            # Work covering one stretch of time overlaps, so at most one of it is chosen (unless two
                            # rows are fixed work outside the focus): the sum is the "any" literal, without a new one.
                            if sum(row[0]['id'] not in focus for row in covering) <= 1:
                                for row in covering:
                                    hour_vars.append(row[4])
                                    hour_coeffs.append(minutes)
                            else:
                                hour_vars.append(either([row[4] for row in covering]))
                                hour_coeffs.append(minutes)
                            if has_non_editable and any(fixed_context(row) for row in covering):
                                context_totals[None] += minutes
                    groups[None] = (hour_vars, hour_coeffs)
                    # Integer microseconds preserve timestamps; canonical comparison allows 1e-9 hours.
                    maximum = max_hours_limit
                    ceiling = (b - a) // one_us
                else:
                    maximum, ceiling = rule['maximum'], len(selected)
                    counted_rows = selected[bisect_left(starts, a):bisect_left(starts, b)]
                    for row in counted_rows:
                        shift, participant, c, d, x = row
                        group = rule.get('group_by', 'all')
                        if group == 'supervisor':
                            pairs = pairs_by_trainee[shift['id'], pid]
                            if not pairs and participant.get('supervisor_person_id'):
                                pairs = [(participant['supervisor_person_id'], x)]
                            if not pairs:
                                if policy['definition']['severity'] == 'mandatory':
                                    model.add(x == 0).with_name(focal_name()).only_enforce_if(enabled())
                                else:
                                    penalise(soft_excess(x, 0, enabled(), 1, 'supervisor_preference'), policy)
                            if pairs:
                                missing = model.new_bool_var('supervisor_attribution_missing')
                                model.add_max_equality(missing, [0, x - _linear_sum([pair for _, pair in pairs])])
                                if policy['definition']['severity'] == 'mandatory':
                                    model.add(missing == 0).with_name(focal_name()).only_enforce_if(enabled())
                                else:
                                    penalise(soft_excess(missing, 0, enabled(), 1, 'supervisor_preference'), policy)
                            for supervisor, pair in pairs:
                                counted = model.new_bool_var('supervised_work')
                                model.add_min_equality(counted, [pair, x])
                                groups[supervisor].append(counted)
                                if id(row) in focal_ids:
                                    focused_groups[supervisor].append(counted)
                        else:
                            key = c.astimezone(tz).weekday() if group == 'weekday' else None
                            groups[key].append(x)
                            if fixed_context((shift, participant, c, d, x)):
                                context_totals[key] += 1
                            if id(row) in focal_ids:
                                focused_groups[key].append(x)
                # Calendar windows contain every duty that touches them, so when all counted work is in the
                # rota being scheduled the window is necessarily active: a plain (stronger) linear constraint.
                implied = (win_kind != 'rolling' and rule.get('group_by', 'all') != 'supervisor'
                           and (selected_is_focal or all(id(row) in focal_ids for row in counted_rows)))
                for key, terms in sorted(groups.items()):
                    active = [] if implied else enabled()
                    if not implied and rule['kind'] == 'max_duties' and rule.get('group_by') in {'supervisor', 'weekday'}:
                        active = enabled() + [either(focused_groups[key])]
                    expr = _weighted_sum(terms[0], terms[1]) if rule['kind'] == 'max_hours' else _linear_sum(terms)
                    if policy['definition']['severity'] == 'mandatory':
                        bound = max(maximum, context_totals.get(key, 0)) if rule['kind'] in {'max_hours', 'max_duties'} else maximum
                        if allowance is not None:
                            bound += allowance(ceiling)
                        model.add(expr <= bound).with_name(focal_name()).only_enforce_if(active)
                    else:
                        excess = soft_excess(expr, maximum, active, ceiling, 'workload_preference')
                        # Over the limit by the limit itself (at least one duty or one hour) is fully broken.
                        penalise(excess, policy, max(maximum, 3_600_000_000 if rule['kind'] == 'max_hours' else 1), ceiling)

"""Workload limits on the same reserved windows used by validation."""
from bisect import bisect_left
from .solver_provenance import policy_name
from collections import defaultdict
from functools import cache
from datetime import timedelta
from fractions import Fraction
from math import gcd
from zoneinfo import ZoneInfo

from ortools.sat.python import cp_model

from .assignment_override import limit_excuse
from .cp_sat import kept, kept_last, last_worked, runs, session_reach

from .conditions import both_readings, counting_views, has_session_lines, read_for, safety_scope_inputs, scope_tree
from .draft_assignment_rules import LIMIT_CODES
from .time import aware, local_midnight, overlaps, week_start_of
from .validation import (ancestor_ids, exception_for, named_people, pair_scope, policy_applies, week_parts,
                         counted_scope, deciding, deciding_in, its_work, own_end, workload_matches, workload_windows,
                         workload_focal_entries,
                         person_rows, workload_gap_blockers,
                         workload_day_groups, workload_weekend_groups, consecutive_day_count)


def consecutive_windows(days, reasoned, maximum):
    """Stretches of consecutive days that can break the limit, each with at most `maximum` + 1 days outside `reasoned`.

    A stretch runs on over adjacent reasoned days, because it then implies every shorter one with the same other days.
    Without reasoned days these are the plain sliding windows of `maximum` + 1 days."""
    for i, first in enumerate(days):
        if first - timedelta(days=1) in reasoned:
            continue
        stretch, counted = [], 0
        for day in days[i:]:
            if stretch and day - stretch[-1] != timedelta(days=1):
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
    check = data.get('_check_budget', lambda: None)
    original_penalise = penalise
    zone, focus = data['organisation']['timezone'], set(data['focus_ids'])
    week_start = week_start_of(data)
    editable = set(data.get('_generation_editable', focus))

    def fixed(row):
        """Work this run cannot remove, in any session."""
        value = row[4]
        return hasattr(value, 'domain') and value.domain.min() == value.domain.max() == 1

    def fixed_context(row):
        """A non-editable assignment that is already present in the draft."""
        return row[0]['id'] not in editable and fixed(row)

    def kept_bound(maximum, context, active):
        """A breach fixed work already makes is report-only: new work may join it but not add to it. Validation
        reports a breach only where the rule is on, so where new work would switch it on the limit itself holds."""
        return max(maximum, context) if all(kept([flag]) for flag in active) else maximum

    @cache
    def windows_of(a, b, window, days):
        rule = {'window': window, 'window_days': days}
        return workload_windows(a, b, rule, zone, week_start)
    pairs_by_trainee = defaultdict(list)
    for (sid, pid, supervisor), pair in sorted(pairings.items()):
        pairs_by_trainee[sid, pid].append((supervisor, pair))

    flags = {}
    reaches = session_reach(data)

    def either(xs):
        """A literal that is true exactly when any of xs is; one per distinct set of duties."""
        xs = [model.new_constant(x) if isinstance(x, int) else x for x in xs]
        # Keep fixed work explicit for keep_no_worse's bound propagation.
        if any(x.domain.min() == x.domain.max() == 1 for x in xs):
            return model.new_constant(1)
        xs = [x for x in xs if x.domain.min() != 0 or x.domain.max() != 0]
        if not xs:
            return model.new_constant(0)
        if all(isinstance(x, cp_model.IntVar) and x.is_boolean for x in xs):
            if any(x.domain.min() == 1 for x in xs):
                return model.new_constant(1)
            key = frozenset(x.index for x in xs)
            if len(key) == 1:
                return xs[0]
            if key in flags:
                return flags[key]
        else:
            key = None
        flag = model.new_bool_var('work_present')
        if key is not None:
            # Preserve the cached literal without expanding Boolean max into integer rows.
            model.add_bool_or(xs).only_enforce_if(flag)
            model.add_bool_and([x.Not() for x in xs]).only_enforce_if(flag.Not())
            flags[key] = flag
        else:
            model.add_max_equality(flag, xs or [0])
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

    for policy, takes in [(read, raw_takes) for raw_policy, raw_takes in map(read_for, counting_views(data, data['policies'])) for read in both_readings([raw_policy])]:
        check()
        rule, scope = policy['definition']['rule'], counted_scope(policy)
        if rule['kind'] not in {'max_hours', 'max_duties', 'max_consecutive_days', 'travel_buffer', 'max_consecutive_weekends'}:
            continue
        named = named_people(policy['definition']['scope'])
        excuse = limit_excuse(data, policy, LIMIT_CODES[rule['kind']], data.get('_kept_overlap_pairs', ()))

        def excused(row):
            """As in the check: a kept booking with a reason is left out of this limit's count."""
            return excuse(row[0]['id'], row[1], kept=fixed(row))

        def reasoned_groups(rows, group_of):
            """Days (or weeks) whose kept work all has a stored reason, as in the check: each maps to the literal that
            new work starts there too. New work has no reason, so such a day counts against the limit again."""
            reasoned, counted, added = set(), set(), defaultdict(list)
            for row in rows:
                group = group_of(row[2].astimezone(ZoneInfo(zone)).date())
                if not fixed(row):
                    added[group].append(row[4])
                else:
                    (reasoned if excused(row) else counted).add(group)
            return {group: either(added[group]) if group in added else 0 for group in sorted(reasoned - counted)}

        for pid, entries in sorted(by_person.items()):
            check()
            def penalise(expression, policy, worst=1, bound=1):
                original_penalise(expression, {**policy, '_score_person': pid}, worst, bound)
            if named is not None and pid not in named or not takes(pid):
                continue  # the rule names other people (policy_applies would say no to every duty)
            entries = week_parts(data, policy, entries)
            decide = deciding(data, policy, pid, entries, 1)
            if decide and rule['kind'] in {'max_hours', 'max_duties'} and {(id(row[0]), id(row[1]), *row[2:4]) for row in entries} <= {
                    (id(row[0]), id(row[1]), *row[2:4]) for row in decide}:
                decide = None  # nothing here is another limit's: this one holds whatever is worked
            focal = [row for row in workload_focal_entries(data, policy, pid, entries, focus,
                                                           matcher=policy_applies, reaches=reaches)
                     if rule.get('include_overtime', True) or not row[1]['overtime']]
            if decide is not None:
                focal = [row for row in entries if row[0]['id'] in focus and decide
                         and workload_matches(data, policy, pid, row[0], row[2], row[3])
                         and (rule.get('include_overtime', True) or not row[1]['overtime'])]
            travel = rule['kind'] == 'travel_buffer'
            # Travel binds a pair, and the duty it names can stand in the rota before or after (`pair_scope`).
            if not focal and not (travel and any(row[0]['id'] in focus for row in entries)):
                continue
            # Every mandatory row here cites the same rule, person and sessions: name it once, on first use.
            focal_name = cache(lambda: policy_name(policy, data=data, person_ids=[pid],
                                                   session_ids=[row[0]['id'] for row in focal]))
            selected = [row for row in entries if (travel or workload_matches(data, policy, pid, row[0], row[2], row[3]))
                and (rule.get('include_overtime', True) or not row[1]['overtime'])]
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
                    if not focal:
                        continue  # The unknown kind of external work matters for the duties the limit names here.
                    near = [x for _, _, c, d, x in focal if a < d + timedelta(days=31) and c - timedelta(days=31) < b]
                    if policy['definition']['severity'] == 'mandatory':
                        model.add(sum(near) == 0).with_name(focal_name())
                    else:
                        for x in near:
                            penalise(x, policy)
                    continue
                selected.append(({'id': 'external:' + r['id'], 'location_id': None}, {'overtime': False}, a, b, model.new_constant(1)))
            if travel:
                names = pair_scope(data, policy, pid)
                places = safety_scope_inputs(data, rule)
                # Focus duties at identical times and place are one run (see cp_sat.runs): one pair per pair of slots.
                ordered = runs(sorted(selected, key=lambda row: (row[2], row[3])), lambda row: (
                    row[2], row[3], row[0]['location_id'], names(row))
                    if row[0]['id'] in focus and row[2] < row[3] else None)
                for i, (s, _, a, b, x) in enumerate(ordered):
                    blockers = None
                    for j in range(i + 1, len(ordered)):
                        t, _, c, d, y = ordered[j]
                        if c - b >= timedelta(minutes=rule['minutes']):
                            break
                        if s['id'] not in focus and t['id'] not in focus:
                            continue
                        if c < b:
                            continue  # overlapping work is exclusive already
                        known = s['location_id'] and t['location_id']
                        if known and not (rule['from_location_id'] in ancestor_ids(places, s['location_id'])
                                          and rule['to_location_id'] in ancestor_ids(places, t['location_id'])):
                            continue
                        if exception_for(data, policy, pid, min(b, c), max(b, c)):
                            continue
                        if known and (excused(ordered[i]) or excused(ordered[j])):
                            continue
                        if not (names(ordered[i]) or names(ordered[j])):
                            continue
                        if blockers is None:
                            blockers = workload_gap_blockers(ordered, i)
                        expression = x + y - sum(choice for k, choice in blockers if k < j)
                        if policy['definition']['severity'] == 'mandatory':
                            # The two duties of the pair, as for rest: the named one need not be of this rota.
                            model.add(expression <= 1).with_name(policy_name(
                                policy, data=data, person_ids=[pid], session_ids=[s['id'], t['id']], start=a, end=d))
                        else:
                            violation = soft_excess(expression, 1, [], 1, 'travel_preference')
                            penalise(violation, policy)
                continue
            if rule['kind'] == 'max_consecutive_weekends':
                weekends, focused, overtime = defaultdict(list), defaultdict(list), defaultdict(list)
                context_weekends, context_overtime = defaultdict(bool), defaultdict(bool)
                focal_ids = {id(row) for row in focal}
                for first, rows in workload_weekend_groups(data, policy, pid, selected).items():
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
                ends = None if decide is None else workload_weekend_groups(data, policy, pid, decide)
                for last in sorted(weekends):
                    if ends is not None and last not in ends:
                        continue
                    window = [last - timedelta(weeks=i) for i in range(rule['maximum'], -1, -1)]
                    span = local_midnight(window[0], zone), local_midnight(last + timedelta(days=rule['weekend_days']), zone)
                    if not all(day in worked for day in window) or exception_for(data, policy, pid, *span):
                        continue
                    enabled = [any_focal, either([x for day in window for x in focused[day]])]
                    if ends is not None:
                        enabled.append(either([row[4] for row in ends[last]]))
                    if rule['overtime_only']:
                        enabled.append(either([x for day in window for x in overtime[day]]))
                    expression = sum(worked[day] for day in window)
                    if policy['definition']['severity'] == 'mandatory':
                        context_count = sum((context_overtime if rule['overtime_only'] else context_weekends).get(day, False)
                                            for day in window)
                        bound = kept_bound(rule['maximum'], context_count, enabled)
                        # The check excuses this window while one of its weeks holds only work with a reason: it breaks
                        # the limit only if every weekend is worked and new work starts in every such week.
                        ended = reasoned_groups([row for row in selected if overlaps(*span, row[2], row[3])],
                                                lambda day: day - timedelta(days=day.weekday()))
                        if ended:
                            expression, bound = expression + sum(ended.values()), rule['maximum'] + len(ended)
                        model.add(expression <= bound).with_name(focal_name()).only_enforce_if(enabled)
                    else:
                        violation = soft_excess(expression, rule['maximum'], enabled, 1, 'weekend_preference')
                        penalise(violation, policy)
                continue
            if rule['kind'] == 'max_consecutive_days':
                ended = reasoned_groups(selected, lambda day: day)
                groups, focus_groups = workload_day_groups(selected, zone), workload_day_groups(focal, zone)
                day_terms = {day: [row[4] for row in rows] for day, rows in groups.items()}
                focal_terms = {day: [row[4] for row in focus_groups.get(day, [])] for day in groups}
                decisive = None if decide is None else {day: [row[4] for row in rows] for day, rows in workload_day_groups(decide, zone).items()}
                days = sorted(day_terms)
                worked = {day: either(day_terms[day]) for day in days}
                extension = rule.get('overtime_extension_days', 0)
                ordinary = {day: either([row[4] for row in rows if not row[1]['overtime']])
                            for day, rows in groups.items()} if extension else {}
                has_exceptions = policy['definition'].get('exception_allowed') and any(
                    e['policy_id'] == policy['id'] and e['person_id'] == pid for e in data['exceptions'])
                context_days = {day: any(fixed_context(row) for row in rows)
                                for day, rows in groups.items()}
                # Validation reports a run from its first day, so rota work kept earlier in it counts too.
                kept_runs = {}
                for day in days:
                    kept_runs[day] = kept(day_terms[day]) and (
                        kept(focal_terms[day]) or kept_runs.get(day - timedelta(days=1), False))
                if policy['definition']['severity'] == 'mandatory' and not has_exceptions and not extension:
                    # A run longer than the maximum that touches rota work always contains maximum+1
                    # consecutive worked days with rota work among them, and vice versa: one sliding
                    # window per day instead of run-length counters. Days with only reasoned work are always worked and
                    # do not count, so a window runs on over them until new work ends their excuse.
                    k = rule['maximum']
                    focal_ids = {id(row) for row in focal}  # by row: all fixed work shares one constant literal
                    windows = consecutive_windows(days, ended, k) if decisive is None else windows_ending_on(days, decisive, ended, context_days, k)
                    for window in windows:
                        focal_here = [x for day in window for x in focal_terms[day]]
                        if not focal_here:
                            continue
                        counting = [day for day in window if day not in ended]
                        excused_count = len(window) - len(counting)
                        context_count = sum(context_days.get(day, False) for day in counting)
                        # One counting day off breaks the run: the weight then leaves room for every ended excuse.
                        expression = ((1 + excused_count) * sum(worked[day] for day in counting)
                                      + sum(ended[day] for day in window if day in ended))
                        if isinstance(expression, int):
                            continue  # only reasoned days, and no new work can start on them
                        gates = [] if all(id(row) in focal_ids for day in window for row in groups[day]) else [either(focal_here)]
                        breaks = kept_runs[window[-1]]
                        if decisive is not None:  # only the last day has this limit's number
                            breaks = breaks and kept(decisive[window[-1]])
                            gates += [either(decisive[window[-1]])] + ([ended[window[-1]]] if window[-1] in ended else [])
                        bound = max(k, len(counting) - 1, context_count if breaks else 0)
                        constraint = model.add(expression <= bound + excused_count * len(counting)).with_name(focal_name())
                        if gates:
                            constraint.only_enforce_if(gates)
                    continue
                previous_run, previous_focus, previous_ordinary, previous_excused = 0, 0, 0, 0
                stays = {}  # day: (days, ordinary days, excused days) of the run up to it that kept work alone makes
                for i, day in enumerate(days):
                    if not i or day - days[i - 1] != timedelta(days=1):
                        previous_run, previous_focus, previous_ordinary, previous_excused = 0, 0, 0, 0
                    if kept(day_terms[day]):
                        run, plain, reasoned = stays.get(day - timedelta(days=1), (0, 0, 0))
                        stays[day] = (run + 1, plain + kept([row[4] for row in groups[day] if not row[1]['overtime']]),
                                      reasoned + (day in ended))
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
                    unexcused = counted
                    if ended:
                        excused_length = model.new_int_var(0, len(days), 'excused_consecutive_days')
                        model.add(excused_length == previous_excused + (1 - ended[day] if day in ended else 0)
                                  ).only_enforce_if(worked[day])
                        model.add(excused_length == 0).only_enforce_if(worked[day].Not())
                        unexcused = counted - excused_length
                        previous_excused = excused_length
                    # A run that kept work alone makes too long stays as it is: report-only, but never a day longer and
                    # never with more ordinary days. Every other run has the limit itself.
                    limit, kept_length = rule['maximum'], None
                    if policy['definition']['severity'] == 'mandatory' and kept_runs[day] and (decisive is None or kept(decisive.get(day, []))):
                        run, plain, reasoned = stays[day]
                        made = consecutive_day_count(rule, run, plain) - reasoned
                        if made > limit:
                            limit, kept_length = made, run
                    current_focus = either([previous_focus] + focal_terms[day])
                    focused_run = model.new_bool_var('focused_run')
                    model.add_min_equality(focused_run, [worked[day], current_focus])
                    here = focused_run
                    if decisive is not None:  # this limit gives the number on this day
                        here = model.new_bool_var('decided_run')
                        model.add_min_equality(here, [focused_run, either(decisive.get(day, []))])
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
                                model.add(unexcused <= (limit if n == kept_length else rule['maximum'])
                                          ).with_name(focal_name()).only_enforce_if([exact, here])
                                if extension and n == kept_length:
                                    model.add(ordinary_length <= plain).with_name(focal_name()).only_enforce_if([exact, here])
                            elif extension:
                                excess = soft_excess(counted, rule['maximum'], [exact, here], len(days), 'consecutive_preference')
                                penalise(excess, policy, min(3, max(1, len(days) - rule['maximum'])), len(days))
                            else:
                                violation = model.new_bool_var('consecutive_preference')
                                model.add_min_equality(violation, [exact, here])
                                penalise((n - rule['maximum']) * violation, policy,
                                    min(3, max(1, len(days) - rule['maximum'])), len(days))
                    elif policy['definition']['severity'] == 'mandatory':
                        model.add(unexcused <= limit).with_name(focal_name()).only_enforce_if(here)
                        if kept_length is not None:
                            model.add(length <= kept_length).with_name(focal_name()).only_enforce_if(here)
                            model.add(ordinary_length <= plain).with_name(focal_name()).only_enforce_if(here)
                    else:
                        excess = soft_excess(counted, rule['maximum'], [here], len(days), 'consecutive_preference')
                        # Excess days along a run; three days over is the worst plausible value.
                        penalise(excess, policy, min(3, max(1, len(days) - rule['maximum'])), len(days))
                    previous_run, previous_focus = length, focused_run
                continue
            windows = defaultdict(list)
            for _, _, a, b, x in selected:
                for interval in sorted(windows_of(a, b, rule['window'], rule.get('window_days'))):
                    windows[interval].append(x)
            # Rows sorted by start, so each window looks only at nearby rows (not every row per window).
            selected.sort(key=lambda row: (row[2], row[3]))
            starts = [row[2] for row in selected]
            longest = max((row[3] - row[2] for row in selected), default=timedelta(0))
            focal_ids = {id(row) for row in focal}
            # A mandatory rolling total needs neither switches nor end-anchored windows while every row it counts is
            # rota work the rule applies to. Of the chosen work in an exceeded window [a, a + W), take the duty running
            # at a, or else the first to start after a. That duty's own window [start, start + W) counts at least as
            # much: every later start for duties; for hours, sliding there adds a covered instant for each one it can
            # lose, as chosen duties never overlap. The duty is counted, so the rule applies to it and its window is on.
            # This needs one bound everywhere: an exception, or work already fixed near by (which may raise a bound
            # here or in keep_no_worse), keeps the full form. So does advice, which is charged for every window, and a limit
            # that counts more than its own work (`decide`): in a later window another number can be the one that holds.
            movable = (decide is None and rule['window'] == 'rolling' and policy['definition']['severity'] == 'mandatory'
                       and allowance is None and rule.get('group_by', 'all') == 'all'
                       and not (policy['definition'].get('exception_allowed') and any(
                           e['policy_id'] == policy['id'] and e['person_id'] == pid for e in data['exceptions'])))
            own_starts = set(starts)
            settled = [(row[2], row[3]) for row in selected if row[4].domain.min() > 0] if movable else []
            for (a, b), origins in sorted(windows.items()):
                nearby = [row for row in selected[bisect_left(starts, a - longest):bisect_left(starts, b)] if a < row[3]]
                own = None if decide is None else deciding_in(rule, decide, a, b)
                decided = holding = None if own is None else [row[4] for row in own]
                last, ends = [], [[], []]
                if own == [] and '_beside' in policy and (through := deciding_in(rule, decide.through, a, b)):
                    nearby, holding = its_work(decide, nearby, (), ()), [row[4] for row in through]
                elif own and decide.others is not None:  # a number has the whole period only where the last work there is its own
                    others = deciding_in(rule, decide.others, a, b)
                    nearby = its_work(decide, nearby, own, others if '_others' in policy else ())
                    ends = [[(row[4], own_end(rule, row, b)) for row in rows] for rows in (own, others)]
                    if '_others' in policy:
                        holding = last_worked(model, *ends)
                    elif not any(end > min(end for _, end in ends[0]) for _, end in ends[1]):
                        continue  # its last work is always the last one: the limit for all of the work says it already
                    elif policy['definition']['severity'] != 'mandatory':
                        last = last_worked(model, *ends)  # an advice over in all of the work is not over a second time in its own
                # Hours count every duty touching the window. Calendar duty limits count duties by their start.
                window_rows = nearby if rule['kind'] == 'max_hours' else [row for row in nearby if a <= row[2]]
                focal_here = [row[4] for row in window_rows if id(row) in focal_ids]
                if not focal_here or holding == [] or exception_for(data, policy, pid, a, b):
                    continue
                plain = (movable and all(id(row) in focal_ids for row in window_rows)
                         and not any(c < b + (b - a) and a - longest < d for c, d in settled))
                if plain and a not in own_starts:
                    continue  # only a duty's end makes this window: the windows from duty starts imply it
                gate = []

                def enabled(origins=origins, focal_here=focal_here, decided=holding, last=last, gate=gate):
                    """The window is on: some duty touching it and some duty the rule applies to (made when needed)."""
                    if not gate:
                        gate.extend([either(origins), either(focal_here), *([] if decided is None else [either(decided)]),
                                     *([either(last).Not()] if last else [])])
                    return gate
                groups = defaultdict(list)
                focused_groups = defaultdict(list)
                context_totals = defaultdict(int)
                hour_slices = []
                hour_unit = 1
                if rule['kind'] == 'max_hours':
                    matching = [row for row in nearby if not excused(row)]
                    counted_rows = matching
                    boundaries = sorted({a, b} | {max(a, c) for _, _, c, d, _ in matching}
                                        | {min(b, d) for _, _, c, d, _ in matching})
                    for lo, hi in zip(boundaries, boundaries[1:]):
                        covering = [row for row in matching if row[2] <= lo and hi <= row[3]]
                        # Work covering one stretch of time overlaps, so at most one of it is chosen (unless two
                        # rows are fixed work outside the focus): the sum is the "any" literal, without a new one.
                        if not covering:
                            groups[None].append(0)
                            continue
                        if sum(row[0]['id'] not in focus for row in covering) <= 1:
                            present = sum(row[4] for row in covering)
                        else:
                            present = either([row[4] for row in covering])
                        duration_us = (hi - lo) // timedelta(microseconds=1)
                        hour_slices.append((duration_us, present))
                        groups[None].append(duration_us * present)
                        if any(fixed_context(row) for row in covering):
                            context_totals[None] += duration_us
                    if hour_slices:
                        hour_unit = (
                            gcd(*(duration_us for duration_us, _ in hour_slices)) or 1
                        )
                    # Integer microseconds preserve timestamps; canonical comparison allows 1e-9 hours.
                    maximum = int(Fraction(str(rule['hours'])) * 3_600_000_000 + Fraction(18, 5))
                    ceiling = (b - a) // timedelta(microseconds=1)
                else:
                    maximum, ceiling = rule['maximum'], len(selected)
                    counted_rows = []
                    for row in window_rows:
                        shift, participant, c, d, x = row
                        left_out = excused(row)
                        if not left_out:
                            counted_rows.append(row)
                        group = rule.get('group_by', 'all')
                        if group == 'supervisor':
                            pairs = pairs_by_trainee[shift['id'], pid]
                            if not pairs and participant.get('supervisor_person_id'):
                                pairs = [(participant['supervisor_person_id'], x)]
                            if left_out:
                                # Not counted, but it still puts the limit in force for its supervisor.
                                if id(row) in focal_ids:
                                    for supervisor, pair in pairs:
                                        focused_groups[supervisor].append(pair)
                                continue
                            if not pairs:
                                if policy['definition']['severity'] == 'mandatory':
                                    model.add(x == 0).with_name(focal_name()).only_enforce_if(enabled())
                                else:
                                    penalise(soft_excess(x, 0, enabled(), 1, 'supervisor_preference'), policy)
                            if pairs:
                                missing = model.new_bool_var('supervisor_attribution_missing')
                                model.add_max_equality(missing, [0, x - sum(pair for _, pair in pairs)])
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
                            key = c.astimezone(ZoneInfo(zone)).weekday() if group == 'weekday' else None
                            if not left_out:
                                groups[key].append(x)
                                if fixed_context(row):
                                    context_totals[key] += 1
                            if id(row) in focal_ids:
                                focused_groups[key].append(x)
                # Calendar windows contain every duty that touches them, so when all counted work is in the
                # rota being scheduled the window is necessarily active: a plain (stronger) linear constraint.
                implied = plain or (decide is None and rule['window'] != 'rolling' and rule.get('group_by', 'all') != 'supervisor'
                                    and all(id(row) in focal_ids for row in counted_rows))
                for key, terms in sorted(groups.items()):
                    active = [] if implied else enabled()
                    if not implied and rule['kind'] == 'max_duties' and rule.get('group_by') in {'supervisor', 'weekday'}:
                        active = enabled() + [either(focused_groups[key])]
                    if policy['definition']['severity'] == 'mandatory':
                        # Kept work that is over the number as it stands is no reason to
                        # refuse the rest, whatever comes after it.
                        stands = active and holding is not decided and kept_last(*ends)
                        bound_gates = [
                            *(
                                flag
                                for n, flag in enumerate(active)
                                if n != 2 or not stands
                            ),
                            *([either(decided)] if stands else []),
                        ]
                        bound = kept_bound(
                            maximum, context_totals.get(key, 0), bound_gates
                        )
                        extra = allowance(ceiling) if allowance is not None else 0
                        if (
                            rule['kind'] == 'max_hours'
                            and hour_unit > 1
                            and isinstance(extra, int)
                        ):
                            # Every LHS term is a multiple of `hour_unit`, so for
                            # integer `present` and integer RHS `B`,
                            # `hour_unit * S <= B` iff `S <= B // hour_unit`.
                            scaled_terms = [
                                (duration_us // hour_unit) * present
                                for duration_us, present in hour_slices
                            ]
                            model.add(
                                sum(scaled_terms) <= (bound + extra) // hour_unit
                            ).with_name(focal_name()).only_enforce_if(active)
                        else:
                            if not isinstance(extra, int) or extra:
                                bound = bound + extra
                            model.add(
                                sum(terms) <= bound
                            ).with_name(focal_name()).only_enforce_if(active)
                    else:
                        if rule['kind'] == 'max_hours' and hour_unit > 1:
                            # `sum(d * present) > maximum` iff
                            # `sum((d // hour_unit) * present) > maximum // hour_unit`.
                            scaled_terms = [
                                (duration_us // hour_unit) * present
                                for duration_us, present in hour_slices
                            ]
                            scaled_max = maximum // hour_unit
                            scaled_ceiling = max(1, ceiling // hour_unit)
                            excess = soft_excess(
                                sum(scaled_terms),
                                scaled_max,
                                active,
                                scaled_ceiling,
                                'workload_preference',
                            )
                            worst = max(
                                scaled_max, max(1, 3_600_000_000 // hour_unit)
                            )
                            penalise(excess, policy, worst, scaled_ceiling)
                        else:
                            excess = soft_excess(
                                sum(terms),
                                maximum,
                                active,
                                ceiling,
                                'workload_preference',
                            )
                            # Over the limit by the limit itself (at least one duty or
                            # one hour) is fully broken.
                            worst = max(
                                maximum,
                                3_600_000_000 if rule['kind'] == 'max_hours' else 1,
                            )
                            penalise(excess, policy, worst, ceiling)

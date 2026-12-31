"""Shape rules and staff wishes as soft costs (mirrors packages/domain/patterns.py, the validator's side).

Per person and day, a "worked" literal is built only for the days a rule or wish looks at, and shared between rules
with the same duties. Department breaches made only of constants cost nothing to try (the validator still reports
them). Each breach costs 1000 x strength; a wish costs 1000 x medium strength x its weight (points share of the budget
x declined-wish catch-up), spread over its days, or once on any breach for a personal pattern, including fixed work.
Encodings: forbidden gap patterns for shortest runs and days off, sliding windows for longest runs, paired
inequalities for weekends, succession and together/apart.
"""
from collections import defaultdict
from datetime import timedelta
from fractions import Fraction
from math import floor

from .patterns import (SHAPE_KINDS, day_of, duty_alternation_context, effective_gap_focus, gap_touches_focus,
                       shape_focus_days, slot_turns, week_index, weekend_of, wish_days, wish_shape)
from .allocation_score import rotation_leeway
from .validation import counting_policy, pair_matches, policy_applies
from .cp_sat_score import ScoreModel
from .time import week_start_of

ONE = timedelta(days=1)


def add_patterns(model, data, by_person, strengths, *, check=None, shape_breaches=None, wish_breaches=None,
                 leads=None, alternation_losses=None):
    """Returns (raw cost/expression groups, their worst total), scaled together by the caller."""
    zone = data['organisation']['timezone']
    check = check or data.get('_check_budget')
    terms, worst = [], [0]
    fixed = {}
    flags = {}
    score = ScoreModel(model)
    # Direct pattern callers predate rota snapshots and omit focus_ids; without a focal list every duty is focal.
    focus_ids = set(data['focus_ids']) if 'focus_ids' in data else None
    if shape_breaches is not None:
        from .score import rule_copy_key
        focus_days = shape_focus_days(data, focus_ids)

    def constant(x):
        if isinstance(x, int):
            return x == 1
        if x.index not in fixed:
            fixed[x.index] = list(model.proto.variables[x.index].domain) == [1, 1]
        return fixed[x.index]

    def any_of(xs):
        """1 when some duty cannot be changed, 0 with none, else one shared literal per set of duties."""
        if not xs:
            return 0
        if any(constant(x) for x in xs):
            return 1
        key = frozenset(x.index for x in xs)
        if len(key) == 1:
            return xs[0]
        if key not in flags:
            flags[key] = model.new_bool_var('worked')
            model.add_max_equality(flags[key], xs)
            score.record(flags[key], 'max', xs)
        return flags[key]

    def literal_key(x):
        return ('constant', x) if isinstance(x, int) else ('variable', x.index)

    def gated_any(xs, active):
        """Return any(xs) only when active, with one output literal for the conjunction."""
        if not xs:
            return 0
        if active is None:
            return score.any(xs)
        if isinstance(active, int):
            return score.any(xs) if active else 0
        # One conjunction of the gate with the OR of all rows: a sum would flag two broken rows while the gate is off.
        return score.positive(active + score.any(xs) - 1)

    def breach(cost, *rows, include_fixed=False, person=None, span=None, active=None):
        """One 0/1 breach from rows (plus, minus, k): sum(plus) - sum(minus) - k."""
        if shape_breaches is not None or include_fixed and wish_breaches is not None:
            if shape_breaches is not None and span is not None and not any(span[0] <= day <= span[1] for day in focus_days):
                return
            broken = []
            for index, (plus, minus, k) in enumerate(rows):
                if check and index % 64 == 0:
                    check()
                if k == len(plus) - 1 and all(0 <= lo <= hi <= 1
                        for lo, hi in (score.bounds(t) for t in (*plus, *minus))):
                    broken.append(score.minimum([*plus, *(1 - t for t in minus)], 1))
                else:
                    broken.append(score.positive(sum(plus) - sum(minus) - k))
            flag = gated_any(broken, active)
            if shape_breaches is not None:
                shape_breaches.setdefault((rule_copy_key(policy), person), []).append(flag)
                terms.append(cost * flag)
            else:
                wish_breaches[wish['id']] = flag
                terms.append((cost, [flag]))
            worst[0] += cost
            return
        if include_fixed and any(all(isinstance(t, int) for t in (*plus, *minus))
                                and sum(plus) - sum(minus) > k for plus, minus, k in rows):
            terms.append((cost, [1]))
            worst[0] += cost
            return
        live = []
        for index, (plus, minus, k) in enumerate(rows):
            if check and index % 64 == 0:
                check()
            top = sum(1 if not isinstance(t, int) else t for t in plus) - sum(t for t in minus if isinstance(t, int)) - k
            if top > 0 and any(not isinstance(t, int) for t in (*plus, *minus)):
                live.append((plus, minus, k))
        if not live:
            return
        v = model.new_bool_var('soft_breach')
        for index, (plus, minus, k) in enumerate(live):
            if check and index % 64 == 0:
                check()
            model.add(v >= sum(plus) - sum(minus) - k)
        terms.append((cost, [v]))
        worst[0] += cost

    def shape(rule, by_day, by_type, cost, *, combine=False, person=None, focal=None, gap_focus=(), directional_rows=None,
              policy=None):
        if not by_day:
            return
        rows = []
        focal_day = ({day: any_of(xs) for day, xs in focal.items()}
                     if focal is not None else None)

        def emit(*instance, span):
            if check:
                check()
            if combine:
                rows.extend(instance)
            else:
                active = None
                if focal_day is not None and not gap_touches_focus(*span, gap_focus):
                    active = any_of([flag for day, flag in focal_day.items()
                                     if span[0] <= day <= span[1]])
                breach(cost, *instance, person=person, span=span, active=active)

        W = lambda d: any_of(by_day.get(d, []))  # noqa: E731

        def T(types, d):
            return any_of([x for t in types for x in by_type[t].get(d, [])])
        days = sorted(by_day)
        kind = rule['kind']
        if kind == 'run_length':
            m, top = rule.get('minimum'), rule.get('maximum')
            for d in days:
                for g in range(1, min(m or 1, (days[-1] - days[0]).days + 2)):  # a run of exactly g < m days starting on d
                    emit(([W(d + i * ONE) for i in range(g)], [W(d - ONE), W(d + g * ONE)], g - 1),
                         span=(d, d + (g - 1) * ONE))
                if top and top < len(days):
                    emit(([W(d + i * ONE) for i in range(top + 1)], [], top), span=(d, d + top * ONE))
        elif kind == 'days_off_run':
            # Longer gaps share cumulative work counts rather than rebuilding every interior sum.
            # A one-day gap is already one literal and needs no extra model variables.
            prefix, fixed_prefix = [0], [0]
            if rule['minimum'] > 2:
                for i in range((days[-1] - days[0]).days + 1):
                    if check and i % 64 == 0:
                        check()
                    previous, worked = prefix[-1], W(days[0] + i * ONE)
                    # Keep fixed work explicit so immutable department breaches remain uncharged.
                    fixed_prefix.append(fixed_prefix[-1] + (worked if isinstance(worked, int) else 0))
                    if isinstance(worked, int):
                        prefix.append(previous)
                    else:
                        total = model.new_int_var(0, i + 1, 'worked_prefix')
                        model.add(total == previous + worked)
                        score.record(total, 'linear', [previous + worked])
                        prefix.append(total)
            for d in days:
                if check:
                    check()
                first = (d - days[0]).days
                for g in range(1, min(rule['minimum'], (days[-1] - d).days)):  # worked, g days off, worked
                    if g == 1:
                        interior = [W(d + ONE)]
                    else:
                        before, after = prefix[first + 1], prefix[first + g + 1]
                        interior = [fixed_prefix[first + g + 1] - fixed_prefix[first + 1],
                                    0 if before is after else after - before]
                    emit(([W(d), W(d + (g + 1) * ONE)], interior, 1), span=(d, d + (g + 1) * ONE))
        elif kind == 'weekday_rotation':
            for d in days:
                if d + 7 * ONE in by_day:
                    emit(([W(d), W(d + 7 * ONE)], [], 1), span=(d, d + 7 * ONE))
        elif kind == 'weekend_shape':
            for first in sorted({weekend_of(d, rule) for d in days} - {None}):
                span = [first + i * ONE for i in range(rule['weekend_days'])]
                pairs = [(a, b) for a in span for b in span if a != b]
                if rule['shape'] == 'max_consecutive':
                    top = rule['maximum']
                    if top < len(days):
                        emit(([any_of([x for i in range(rule['weekend_days'])
                                        for x in by_day.get(first + (7 * k + i) * ONE, [])])
                               for k in range(top + 1)], [], top),
                             span=(first, first + (7 * top + rule['weekend_days'] - 1) * ONE))
                elif rule['shape'] == 'complete':
                    emit(*[([W(a)], [W(b)], 0) for a, b in pairs], span=(span[0], span[-1]))
                else:
                    emit(*[([T([t], a), W(b)], [T([t], b)], 1) for a, b in pairs for t in sorted(by_type)],
                         span=(span[0], span[-1]))
        elif kind == 'shift_succession':
            mode, first = rule['mode'], rule['from_type_ids']
            if directional_rows is not None:
                if mode == 'forward':
                    order = rule['type_order']
                    for day in sorted({row[0] for row in directional_rows}):
                        emit(*[([T([order[i]], day), T([order[j]], day + ONE)], [], 1)
                               for i in range(len(order)) for j in range(i)], span=(day, day + ONE))
                elif mode == 'avoid':
                    for day, source, source_participant, source_start, source_end, source_x in directional_rows:
                        if source['assignment_type_id'] not in rule['from_type_ids']:
                            continue
                        for target_day, target, target_participant, target_start, target_end, target_x in directional_rows:
                            if (target['assignment_type_id'] in rule['to_type_ids']
                                    and 1 <= (target_day - day).days <= rule['within_days']
                                    and pair_matches(data, policy, person,
                                                     (source, source_participant, source_start, source_end),
                                                     (target, target_participant, target_start, target_end))):
                                emit(([source_x, target_x], [], 1), span=(day, target_day))
                elif mode == 'rest_after_series':
                    n, rest_days = rule['series_length'], rule['rest_days']
                    by_date = defaultdict(list)
                    for row in directional_rows:
                        by_date[row[0]].append(row)
                    for day in sorted(by_date):
                        if not all(by_date.get(day - i * ONE) for i in range(n)):
                            continue
                        source = next((row for row in by_date[day]
                                       if row[1]['assignment_type_id'] in rule['from_type_ids']), None)
                        if source is None or any(row[1]['assignment_type_id'] in rule['from_type_ids']
                                                for row in by_date.get(day + ONE, ())):
                            continue
                        for offset in range(1, rest_days + 1):
                            for target in by_date.get(day + offset * ONE, ()):
                                if pair_matches(data, policy, person, source[1:], target[1:]):
                                    continuations = [row[5] for row in by_date.get(day + ONE, ())]
                                    emit(([row[5] for i in range(n) for row in by_date[day - i * ONE]
                                           if row[1]['assignment_type_id'] in rule['from_type_ids']] + [target[5]],
                                          continuations, n),
                                         span=(day - (n - 1) * ONE, day + rest_days * ONE))
                                    break
                            else:
                                continue
                            break
                return
            for d in days:
                if mode == 'forward':
                    order = rule['type_order']
                    emit(*[([T([order[i]], d), T([order[j]], d + ONE)], [], 1)
                           for i in range(len(order)) for j in range(i)], span=(d, d + ONE))
                elif mode == 'avoid':
                    emit(*[([T(first, d), T(rule['to_type_ids'], d + k * ONE)], [], 1)
                           for k in range(1, rule['within_days'] + 1)], span=(d, d + rule['within_days'] * ONE))
                else:
                    n = rule['series_length']
                    emit(*[([T(first, d - i * ONE) for i in range(n)] + [W(d + k * ONE)], [T(first, d + ONE)], n)
                           for k in range(1, rule['rest_days'] + 1)],
                         span=(d - (n - 1) * ONE, d + rule['rest_days'] * ONE))
        if combine:
            breach(cost, *rows, include_fixed=True)

    by_shift_person_entries = None
    by_shift_person = {}

    def shift_person_var(sid, pid):
        nonlocal by_shift_person_entries
        if by_shift_person_entries is None:
            by_shift_person_entries = defaultdict(list)
            for pid_key, entries in by_person.items():
                for s, _, _, _, x in entries:
                    by_shift_person_entries[s['id'], pid_key].append(x)
        key = (sid, pid)
        if key not in by_shift_person:
            xs = by_shift_person_entries.get(key)
            by_shift_person[key] = score.any(xs) if xs else 0
        return by_shift_person[key]

    def record_turn_breach(policy, cost, pid, flag):
        """A broken turn costs the same whichever turn rule found it."""
        if isinstance(flag, int) and not flag:
            return False
        if shape_breaches is not None:
            shape_breaches.setdefault((rule_copy_key(policy), pid), []).append(flag)
            terms.append(cost * flag)
        else:
            terms.append((cost, [flag]))
        worst[0] += cost
        return True

    def add_slot_fairness(policy, cost):
        """The same turns, weeks and lowest count as `patterns.slot_breaches`, on choices instead of bookings."""
        rule = policy['definition']['rule']
        days, people, prior = slot_turns(data, policy)
        if not days or not people:
            return

        def works(pid, sessions):
            return score.any([shift_person_var(s['id'], pid) for s in sessions])

        taken = {pid: [works(pid, sessions.get(pid, ())) for _, sessions, _ in days] for pid in people}
        inside = {pid: [works(pid, sessions.get(pid, ())) for _, _, sessions in days] for pid in people}
        bound = len(days) + max(prior.values(), default=0)
        totals = {pid: score.var(prior.get(pid, 0) + sum(taken[pid])) for pid in people}
        lowest = score.minimum(list(totals.values()), bound)
        weeks, week_start = defaultdict(list), week_start_of(data)
        for index, (day, _, _) in enumerate(days):
            weeks[week_index(day, week_start)].append(index)
        for pid in people:
            if check:
                check()
            flags = []
            if rule.get('avoid_consecutive_weeks', True):
                for week in sorted(weeks):
                    if week + 1 in weeks:
                        here, later = weeks[week], weeks[week + 1]
                        flags.append(score.minimum([score.any([taken[pid][i] for i in here]),
                                                    score.any([taken[pid][i] for i in later]),
                                                    score.any([inside[pid][i] for i in (*here, *later)])], 1))
            ahead = score.positive(score.var(totals[pid] - lowest - floor(rule.get('tolerance_units', 1))))
            flags.append(score.minimum([score.any(inside[pid]), ahead], 1))
            for flag in flags:
                record_turn_breach(policy, cost, pid, flag)

    def add_duty_alternation(policy, cost):
        rule = policy['definition']['rule']
        ctx = duty_alternation_context(data, policy)
        units = ctx['units']
        if not units:
            return
        unit_kind = ctx['unit']
        lead_only = ctx['lead_only']
        seq_start = ctx['sequence_starts_on']
        strict_zero_tol = (rule.get('tolerance_units') in (None, 0)
                           and Fraction(str(rule.get('tolerance_percent', 0))) == 0)
        prior_turns = ctx['prior_turns']
        bound = len(units) + max(prior_turns.values(), default=0)
        turns = defaultdict(int, prior_turns)
        prev_worked = {}

        def var_for(shift, pid):
            sid = shift['id']
            if lead_only:
                if leads is not None:
                    return leads.get((sid, pid), 0)
                return int(any(p['person_id'] == pid and p.get('team_lead') for p in shift.get('participants', ())))
            return shift_person_var(sid, pid)

        def record_breach(pid, flag, *, weight_mult=10):
            if record_turn_breach(policy, cost, pid, flag) and alternation_losses is not None:
                alternation_losses.append(weight_mult * flag)

        for unit_idx, (day, unit_shifts) in enumerate(units):
            if check:
                check()
            in_focus = focus_ids is None or any(s['id'] in focus_ids for s in unit_shifts)
            worked_today_terms = defaultdict(list)
            earlier_today_terms = defaultdict(list)
            for shift_idx, shift in enumerate(unit_shifts):
                sid = shift['id']
                pool = ctx['eligible'].get(sid, [])
                active = ctx['active_tier'].get(sid, [])
                active_set = set(active)
                if in_focus and active and len(active) < len(pool):
                    unassigned_higher = score.any([1 - var_for(shift, p) for p in active])
                    for pid in pool:
                        if pid not in active_set:
                            flag = score.minimum([var_for(shift, pid), unassigned_higher], 1)
                            record_breach(pid, flag, weight_mult=20)
                if in_focus and unit_kind == 'day' and shift_idx > 0 and active:
                    earlier_flags = {p: score.any(earlier_today_terms.get(p, ())) for p in active}
                    displaced = score.any([score.minimum([earlier_flags[p], 1 - var_for(shift, p)], 1) for p in active])
                    for pid in active:
                        flag = score.minimum([var_for(shift, pid), 1 - earlier_flags[pid], displaced], 1)
                        record_breach(pid, flag, weight_mult=10)
                for pid in pool:
                    v = var_for(shift, pid)
                    if not (isinstance(v, int) and v == 0):
                        worked_today_terms[pid].append(v)
                        earlier_today_terms[pid].append(v)

            worked_today = {pid: score.any(xs) for pid, xs in worked_today_terms.items()}
            unit_tier = []
            seen_tier = set()
            for shift in unit_shifts:
                for pid in ctx['active_tier'].get(shift['id'], []):
                    if pid not in seen_tier:
                        seen_tier.add(pid)
                        unit_tier.append(pid)
            if in_focus and len(unit_tier) >= 2:
                min_turns = score.minimum([turns[pid] for pid in unit_tier], bound)
                leeway = rotation_leeway(rule, min_turns, bound, score)
                for pos, pid in enumerate(unit_tier):
                    w = worked_today.get(pid, 0)
                    if isinstance(w, int) and not w:
                        continue
                    excess = score.maximum([0, score.var(turns[pid] - min_turns - leeway)], bound)
                    turn_breach = score.minimum([w, score.positive(excess)], 1)
                    if strict_zero_tol and unit_idx > 0:
                        prev_w = prev_worked.get(pid, 0)
                        rested_others = [
                            score.minimum([
                                1 - score.positive(score.var(turns[other] - min_turns)),
                                1 - prev_worked.get(other, 0),
                                1 - worked_today.get(other, 0),
                            ], 1)
                            for other in unit_tier if other != pid
                        ]
                        repeat_breach = score.minimum([w, prev_w, score.any(rested_others)], 1)
                        breach_flag = score.any([turn_breach, repeat_breach])
                    else:
                        breach_flag = turn_breach
                    record_breach(pid, breach_flag, weight_mult=10)
                    # Deterministic cadence anchor tie-break on the first unit of the whole sequence when sequence_starts_on is set.
                    if alternation_losses is not None and seq_start is not None and unit_idx == 0 and not prior_turns and pos > 0:
                        alternation_losses.append(pos * w)
            for pid, w in worked_today.items():
                if not (isinstance(w, int) and not w):
                    turns[pid] = score.var(turns[pid] + w)
            prev_worked = worked_today

    for policy in data['policies']:
        if check:
            check()
        rule = policy['definition']['rule']
        if rule['kind'] not in SHAPE_KINDS or policy['definition']['severity'] != 'advisory':
            continue
        cost = 1000 * strengths[policy['definition'].get('strength', 'medium')]
        if rule['kind'] == 'duty_alternation':
            add_duty_alternation(policy, cost)
            continue
        if rule['kind'] == 'slot_fairness':
            add_slot_fairness(policy, cost)
            continue
        gap_focus = (effective_gap_focus(policy, focus_days)
                     if shape_breaches is not None and rule['kind'] == 'days_off_run' else ())
        people = sorted(rule['person_ids'] if rule['kind'] == 'together_apart' else by_person)
        rows = {}  # person -> [(day, shift, x)]
        for pid in people:
            if check:
                check()
            counted = counting_policy(policy)
            mine = [(day_of(a, zone), s, x) for s, _, a, b, x in by_person.get(pid, [])
                    if policy_applies(data, counted, pid, s, a, b)]
            if mine:
                rows[pid] = mine
        if rule['kind'] == 'together_apart':
            level = rule.get('level', 'day')
            keys = defaultdict(lambda: defaultdict(list))
            for pid, mine in sorted(rows.items()):
                for d, s, x in mine:
                    keys[d if level == 'day' else s['id']][pid].append(x)
            for key in sorted(keys):
                who = keys[key]
                worked = {pid: any_of(who.get(pid, [])) for pid in rule['person_ids']}
                pairs = [(p, q) for p in rule['person_ids'] for q in rule['person_ids'] if p != q]
                if shape_breaches is not None:
                    day = key if level == 'day' else next(d for d, s, _ in rows[next(iter(who))] if s['id'] == key)
                    for pid in sorted(who):
                        others = [q for q in rule['person_ids'] if q != pid]
                        if rule['mode'] == 'apart':
                            breach(cost, *[([worked[pid], worked[q]], [], 1) for q in others], person=pid, span=(day, day))
                        else:
                            breach(cost, *[([worked[pid]], [worked[q]], 0) for q in others], person=pid, span=(day, day))
                    continue
                if rule['mode'] == 'apart':
                    breach(cost, *[([worked[p], worked[q]], [], 1) for p, q in pairs if p < q])
                else:
                    breach(cost, *[([worked[p]], [worked[q]], 0) for p, q in pairs])
            continue
        for pid, mine in sorted(rows.items()):
            by_day, by_type = defaultdict(list), defaultdict(lambda: defaultdict(list))
            focal = defaultdict(list)
            for s, _, a, b, x in by_person.get(pid, []):
                if (focus_ids is None or s['id'] in focus_ids) and policy_applies(data, policy, pid, s, a, b):
                    focal[day_of(a, zone)].append(x)
            for d, s, x in mine:
                by_day[d].append(x)
                by_type[s['assignment_type_id']][d].append(x)
            # A pattern breach already contains work, so a fully focal counted set needs no extra gate.
            all_focal = (set(focal) == set(by_day)
                         and all({literal_key(x) for x in focal[day]} == {literal_key(x) for x in xs}
                                 for day, xs in by_day.items()))
            directional_rows = None
            if rule['kind'] == 'shift_succession' and ('from_where' in rule or 'to_where' in rule):
                directional_rows = [(day_of(a, zone), s, p, a, b, x) for s, p, a, b, x in by_person.get(pid, [])]
            shape(rule, by_day, by_type, cost, person=pid, focal=None if all_focal else focal, gap_focus=gap_focus,
                  directional_rows=directional_rows, policy=policy)

    # Staff wishes: any duty counts, whatever the rules' scopes.
    if shape_breaches is not None:
        return terms, worst[0]
    medium = strengths['medium']
    wish_duties = {}
    for wish in data.get('wishes') or []:
        if check:
            check()
        days = wish_days(wish, data)
        if not days or not wish.get('weight'):
            continue
        pid = wish['person_id']
        if pid not in wish_duties:
            by_day, by_type = defaultdict(list), defaultdict(lambda: defaultdict(list))
            for s, _, a, _, x in by_person.get(pid, []):
                d = day_of(a, zone)
                by_day[d].append(x)
                by_type[s['assignment_type_id']][d].append(x)
            wish_duties[pid] = by_day, by_type
        by_day, by_type = wish_duties[pid]
        typed = by_type.get(wish.get('assignment_type_id'), {})
        rule = wish_shape(wish)
        if rule is not None:
            if wish_breaches is not None:
                wish_breaches[wish['id']] = 0
            shape(rule, {d: by_day[d] for d in days if by_day.get(d)}, {},
                  1000 * medium * wish['weight'], combine=True)
            continue
        cost = 1000 * medium * wish['weight'] / len(days)
        for d in days:
            w, t = any_of(by_day.get(d, [])), any_of(typed.get(d, []))
            if wish['kind'] == 'prefer_shift_type':
                breach(cost, ([w], [t], 0))
                continue
            x = {'prefer_off': w, 'prefer_on': w, 'avoid_shift_type': t}[wish['kind']]
            if isinstance(x, int):
                continue  # nothing the solver can change on this day
            terms.append((cost, [1 - x if wish['kind'] == 'prefer_on' else x]))
            worst[0] += cost
    return terms, worst[0]

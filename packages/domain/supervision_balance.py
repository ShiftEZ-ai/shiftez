"""Balance which supervisor each placed trainee is named with, once the scored rota is decided.

These stages never choose who works. Attendance is fixed first, so they cannot drop or swap a trainee the schedule
score wanted. The one exception moves a trainee between duties that each have a single supervisor: there is nobody to
re-pair on such a duty, the score may not get worse and every trainee keeps exactly their number of duties.

Order: a first trainee for each supervisor before anyone's second, the level within each session, then each
supervisor's share per supervisable session over the week and over the rota. Low-strength supervisor preferences yield
only to the first of these; stronger preferences, attachments, rules and fair shares never do.
"""
from collections import defaultdict
from fractions import Fraction
from math import ceil, floor, lcm

from ortools.sat.python import cp_model

FIRST_STAGE, SCORE_STAGE = 'supervision_first_trainee', 'supervision_pairing_score'
SESSION_STAGE = 'supervision_spread_tiebreak'
WEEK_STAGE, ROTA_STAGE = 'weekly_supervision_spread_tiebreak', 'rota_supervision_spread_tiebreak'
STAGES = (FIRST_STAGE, SCORE_STAGE, SESSION_STAGE, WEEK_STAGE, ROTA_STAGE)
# Shares compare exactly while the session counts have a small common multiple; beyond it they round to a millionth.
MAXIMUM_RATE_SCALE = 10**6


def rate_scale(counts):
    scale = lcm(*counts) if counts else 1
    return scale if scale <= MAXIMUM_RATE_SCALE else MAXIMUM_RATE_SCALE


def rate_spread(loads, counts, scale):
    """The gap between the highest and lowest trainees per supervisable session, in 1/scale."""
    if len(counts) < 2:
        return 0
    return (max(-(-scale * loads.get(pid, 0) // count) for pid, count in counts.items())
            - min(scale * loads.get(pid, 0) // count for pid, count in counts.items()))


def least_rate_spread(total, counts, scale):
    """A lower bound on `rate_spread` for any whole-number split of `total` trainees between these supervisors.

    The lowest share is at most the mean and the highest at least the mean, so only shares around it matter; every
    supervisor can round the mean up within one more trainee per session.
    """
    if len(counts) < 2 or not total:
        return 0
    sizes = sorted(set(counts.values()))
    mean = Fraction(total, sum(counts.values()))
    lows = sorted({Fraction(k, size) for size in sizes for k in range(floor(mean * size) + 1)}, reverse=True)
    highs = sorted({Fraction(k, size) for size in sizes for k in range(ceil(mean * size), floor((mean + 1) * size) + 1)})
    best = None
    for low in lows:
        if best is not None and mean - low >= best:
            break
        if sum(ceil(low * count) for count in counts.values()) > total:
            continue
        for high in highs:
            if best is not None and high - low >= best:
                break
            if sum(floor(high * count) for count in counts.values()) >= total:
                best = high - low
                break
    return floor(best * scale) if best else 0


def level_counted(sessions, week_counts, rota_counts, week_loads, rota_loads):
    """Share each counted session's trainees as evenly as its limits allow, giving a spare one to the lowest share.

    Always adding to the least loaded supervisor with room gives the smallest possible gap within the session.
    `week_loads` and `rota_loads` already hold the named loads of the other sessions and are updated.
    """
    placed = {}
    for session in sessions:
        loads, week = dict(session['kept']), session['week']
        for pid, load in loads.items():
            week_loads[week][pid] += load
            rota_loads[pid] += load
        for _ in range(session['total'] - sum(loads.values())):
            pid = min((pid for pid, cap in session['caps'].items() if loads[pid] < cap), key=lambda pid: (
                loads[pid], Fraction(week_loads[week][pid], week_counts[week][pid]),
                Fraction(rota_loads[pid], rota_counts[pid]), pid))
            loads[pid] += 1
            week_loads[week][pid] += 1
            rota_loads[pid] += 1
        placed[session['id']] = loads
    return placed


class _Program:
    """A model with a complete hint: every variable added here states its value in the schedule in hand."""
    def __init__(self, model, solution):
        self.model, self.solution = model, list(solution)

    def var(self, low, high, value, name):
        variable = self.model.new_int_var(low, high, name)
        self.solution.append(value)
        return variable

    def value(self, expression):
        if isinstance(expression, int):
            return expression
        flat = cp_model.FlatIntExpr(expression)
        return int(flat.offset) + sum(coefficient * self.solution[variable.index]
                                      for variable, coefficient in zip(flat.vars, flat.coeffs))

    def domain(self, index, low, high):
        domain = self.model.proto.variables[index].domain
        domain.clear()
        domain.extend([low, high])

    def hint(self):
        self.model.clear_hints()
        hint = self.model.proto.solution_hint
        hint.vars.extend(range(len(self.solution)))
        hint.values.extend(self.solution)


def _preference_floors(program, data, shifts, links):
    """Keep every trainee's stronger supervisor preferences and attachments as well met as they are now."""
    from .generation import allocation_policy_matches, has_supervisor_preference, preferred_supervisors
    from .time import aware
    from .validation import attached_to
    preferences = [p for p in data['policies'] if p['definition']['rule']['kind'] == 'allocation_preference'
                   and has_supervisor_preference(p['definition']['rule'])
                   and p['definition'].get('strength', 'medium') != 'low']
    floors = []
    for (sid, trainee), pairs in links.items():
        shift = shifts[sid]
        for policy in preferences:
            rule = policy['definition']['rule']
            if allocation_policy_matches(data, policy, shift, trainee):
                chosen = preferred_supervisors(data, rule, shift, trainee, set(pairs))
                # Less than zero asks to avoid these supervisors.
                sign = 1 if rule.get('priority', 0) >= 0 else -1
                floors.append(sign * sum(pair for pid, pair in pairs.items() if pid in chosen))
        if data.get('mentorships'):
            attached = attached_to(data, trainee, shift, aware(shift['start']), aware(shift['end']))
            floors.append(sum(pair for pid, pair in pairs.items() if pid in attached))
    return [(expression, program.value(expression)) for expression in floors if not isinstance(expression, int)]


def balance_supervision(data, sessions, attending, counted, pairings, choices, *, model, solution, released, release_flags,
                        protected, solve):
    """Run the stages; return ({session: {supervisor: load}} for counted sessions, the solution, stage rows).

    sessions: {session: {'week', 'eligible': {supervisor: trainees they may take}}}, in time order
    attending: {session: people on duty}; counted: {session: (trainees, capacities, rule)}
    released: the schedule score's objectives, most important first, with the switches that hold their best values
    protected: every other expression, kept no worse throughout
    solve(model, stage): (is optimal, solution), or None when no time is left
    """
    shifts = {shift['id']: shift for shift in data['shifts'] if shift['id'] in sessions}
    week_counts, rota_counts = defaultdict(lambda: defaultdict(int)), defaultdict(int)
    week_loads, rota_loads = defaultdict(lambda: defaultdict(int)), defaultdict(int)
    named, tallied, links = {}, [], {}
    pairs_of = defaultdict(dict)
    for (sid, trainee, pid), pair in pairings.items():
        pairs_of[sid, trainee][pid] = pair
    for sid, session in sessions.items():
        on_duty = attending[sid]
        present = sorted(pid for pid, trainees in session['eligible'].items() if pid in on_duty and trainees)
        # A session counts towards a supervisor's share whether or not they have a colleague to share it with.
        for pid in present:
            week_counts[session['week']][pid] += 1
            rota_counts[pid] += 1
        if sid in counted:
            trainees, caps, _ = counted[sid]
            placed = [pid for pid in trainees if pid in on_duty]
            room = {pid: caps[pid] for pid in present}
            kept = dict.fromkeys(present, 0)
            booked = {p['person_id']: p.get('supervisor_person_id') for p in shifts[sid]['participants']}
            for pid in placed:
                current = booked.get(pid)
                if current in room and kept[current] < room[current]:
                    kept[current] += 1
            tallied.append({'id': sid, 'week': session['week'], 'caps': room, 'kept': kept, 'total': len(placed)})
        else:
            named[sid] = (present, sorted({pid for trainees in session['eligible'].values() for pid in trainees}))

    program = _Program(model.clone() if named else cp_model.CpModel(), solution if named else [])
    variables = len(solution)
    # Explicit pairs, by session and supervisor.
    loads, groups, movable = defaultdict(dict), [], defaultdict(list)
    single = {sid for sid, (present, _) in named.items() if len(present) == 1}
    if named:
        for index in release_flags:
            program.domain(index, 0, 0)
            program.solution[index] = 0
        for expression in protected:
            if not isinstance(expression, int):
                program.model.add(expression <= program.value(expression))
        for index in sorted({choice.index for choice in choices.values() if not isinstance(choice, int)}):
            program.domain(index, solution[index], solution[index])
    for sid, (present, trainees) in named.items():
        on_duty, by_supervisor, paired = attending[sid], defaultdict(list), 0
        for trainee in trainees:
            pairs = pairs_of[sid, trainee]
            for pid in present:
                if pid in pairs:
                    by_supervisor[pid].append(pairs[pid])
            total = sum(pairs.values())
            has = program.value(total)
            if sid in single and (sid, trainee) in choices and not isinstance(choices[sid, trainee], int):
                movable[trainee].append((sid, choices[sid, trainee], total))
            elif pairs:
                program.model.add(total == has)
            if trainee in on_duty and pairs:
                links[sid, trainee] = pairs
                paired += has
        for pid in present:
            load = sum(by_supervisor[pid])
            if len(present) > 1 and not isinstance(load, int):
                # One whole-number load per supervisor lets the search compare shares, not each trainee's pairs.
                total, load = load, program.var(0, len(by_supervisor[pid]), program.value(load), 'supervision_load')
                program.model.add(load == total)
            loads[sid][pid] = load
        week = sessions[sid]['week']
        for pid, load in loads[sid].items():
            week_loads[week][pid] += program.value(load)
            rota_loads[pid] += program.value(load)
        peers = [pid for pid in present if set(sessions[sid]['eligible'][pid]) & on_duty]
        if len(peers) > 1 and paired > 1:
            groups.append(({pid: loads[sid][pid] for pid in peers}, paired))
    # Exact totals: an unproven score could still gain from an extra duty, which is not this step's to add.
    for places in movable.values():
        for terms in ([choice for _, choice, _ in places], [total for _, _, total in places]):
            program.model.add(sum(terms) == program.value(sum(terms)))

    counted_loads = level_counted(tallied, week_counts, rota_counts, week_loads, rota_loads)
    rows = []

    def run(name, expression, least=0, *, extra=0):
        """Improve one stage and keep its result; `extra` is the fixed part measured outside the model."""
        value = program.value(expression)
        row = {'name': name, 'value': value + extra, 'proven_optimal': value <= least,
               'stopped_without_improvement': False}
        if value > least:
            program.model.minimize(expression)
            program.hint()
            found = solve(program.model, name)
            row['search_status'] = 'NOT_RUN' if found is None else 'UNKNOWN'
            if found is not None and found[1] is not None:
                program.solution = list(found[1])
                value = program.value(expression)
                proven = found[0] or value <= least
                row.update(value=value + extra, proven_optimal=proven,
                           search_status='OPTIMAL' if proven else 'FEASIBLE')
        rows.append(row)
        if not isinstance(expression, int):
            program.model.add(expression <= value)
        return row

    # Without explicit pairs the model holds only this module's own loads, so there is no score to keep.
    scores = [expression for expression in released if named and not isinstance(expression, int)]
    if groups:
        missing = 0
        for peers, paired in groups:
            missing += min(len(peers), paired)
            for load in peers.values():
                covered = program.var(0, 1, int(program.value(load) > 0), 'supervisor_has_trainee')
                program.model.add(covered <= load)
                missing -= covered
        before = program.value(missing)
        floors = _preference_floors(program, data, shifts, links) if before else []
        holding = program.var(1, 1, 1, 'hold_stronger_preferences')
        for expression, value in floors:
            program.model.add(expression >= value).only_enforce_if(holding)
        row = run(FIRST_STAGE, missing)
        if row['value'] < before:
            for expression in scores:
                run(SCORE_STAGE, expression)
            # Two linked score objectives are one stage to read: the last row carries the whole result.
            merged = rows[-len(scores):] if scores else []
            if len(merged) > 1:
                rows[-len(merged):] = [{**merged[-1], 'proven_optimal': all(r['proven_optimal'] for r in merged)}]
            scores = []
        program.domain(holding.index, 0, 1)
    for expression in scores:
        program.model.add(expression <= program.value(expression))

    # Counted sessions already have their smallest possible gap; the later stages may only move a spare trainee.
    counted_gap = sum(max(loads_.values()) - min(loads_.values()) for row in tallied
                      if len(row['caps']) > 1 and row['total'] > 1 for loads_ in [counted_loads[row['id']]])
    if groups or any(len(row['caps']) > 1 and row['total'] > 1 for row in tallied):
        gap, least = 0, 0
        for peers, paired in groups:
            values = [program.value(load) for load in peers.values()]
            highest = program.var(0, paired, max(values), 'supervision_session_highest')
            lowest = program.var(0, paired, min(values), 'supervision_session_lowest')
            for load in peers.values():
                program.model.add(highest >= load)
                program.model.add(lowest <= load)
            gap += highest - lowest
            least += int(paired % len(peers) > 0)
        run(SESSION_STAGE, gap, least, extra=counted_gap)

    # From here on, a trainee on a single-supervisor duty may also move to another one that scores the same.
    for places in movable.values():
        for _, choice, _ in places:
            bounds = list(model.proto.variables[choice.index].domain)
            if len(places) > 1:
                program.domain(choice.index, bounds[0], bounds[-1])
    for row in tallied:
        levels = counted_loads[row['id']]
        lowest, highest = min(levels.values(), default=0), max(levels.values(), default=0)
        for pid, load in levels.items():
            low, high = max(row['kept'][pid], min(lowest, row['caps'][pid])), min(highest, row['caps'][pid])
            loads[row['id']][pid] = load if low == high else program.var(low, high, load, 'counted_supervision_load')
        if any(not isinstance(load, int) for load in loads[row['id']].values()):
            program.model.add(sum(loads[row['id']].values()) == row['total'])

    scale = rate_scale({count for counts in week_counts.values() for count in counts.values()}
                       | set(rota_counts.values()))
    shares = defaultdict(lambda: defaultdict(list))
    for sid, by_supervisor in loads.items():
        for pid, load in by_supervisor.items():
            shares[sessions[sid]['week']][pid].append(load)

    def share_gap(terms, counts):
        expressions = {pid: sum(terms[pid]) for pid in counts}
        values = {pid: program.value(expression) for pid, expression in expressions.items()}
        if len(counts) < 2:
            return 0, 0
        if all(isinstance(expression, int) for expression in expressions.values()):
            current = rate_spread(values, counts, scale)
            return current, current
        # A trainee may change week when duties tie, so only a fixed set of duties has a known total.
        least = (0 if any(len(places) > 1 for places in movable.values())
                 else least_rate_spread(sum(values.values()), counts, scale))
        limit = scale * sum(rota_loads.values())
        highest = program.var(0, limit, max(-(-scale * values[pid] // count) for pid, count in counts.items()),
                              'supervision_share_highest')
        lowest = program.var(0, limit, min(scale * values[pid] // count for pid, count in counts.items()),
                             'supervision_share_lowest')
        for pid, count in counts.items():
            program.model.add(count * highest >= scale * expressions[pid])
            program.model.add(count * lowest <= scale * expressions[pid])
        program.model.add(highest - lowest >= least)
        return highest - lowest, least

    if any(len(counts) > 1 for counts in week_counts.values()):
        gaps = [share_gap(shares[week], counts) for week, counts in sorted(week_counts.items())]
        run(WEEK_STAGE, sum(gap for gap, _ in gaps), sum(least for _, least in gaps))
    if len(week_counts) > 1 and len(rota_counts) > 1:
        combined = defaultdict(list)
        for by_supervisor in shares.values():
            for pid, terms in by_supervisor.items():
                combined[pid].extend(terms)
        run(ROTA_STAGE, *share_gap(combined, rota_counts))
    result = {row['id']: {pid: program.value(load) for pid, load in loads[row['id']].items()} for row in tallied}
    return result, program.solution[:variables] if named else None, rows

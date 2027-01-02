"""Ranked fair turns: a strict candidate order over Fair share counts (issue 3851).

A ranked line names ordered tiers of eligible people. Every counted place is filled
from the first tier that can legally take it, rota-wide, before any balancing. Then,
tier by tier, the place goes to whoever has the fewest turns, counting the line's
history. Turns are supervised links with each named partner, or duties counted once
per selected service group. The scheduler, the checks and the proof all read the
placements and vectors defined here, so they cannot disagree about the order.

Each turn period [S, E) is its own comparison. A person's count there is their turns
in [S, E) plus their history [S - lookback, S): published work before the rota (from
the ledger, which must cover that interval exactly once or the count is unknown), this
rota's own earlier turns as proposed or saved, and published work in the current period
before a midweek rota start, each counted once. Nothing at or after E is read.
"""
from collections import defaultdict
from datetime import timedelta

from packages.contracts.schemas import RANKED_TURN_METRICS, RANKED_TURNS
from .conditions import conditions_match, scope_matches_throughout
from .fairness import goal_applies, goal_groups, goal_identity, goal_period, local_day, rota_dates, turn_history
from .recurrence import active_absence_closure_policies, counts_in_workload_targets
from .time import aware

LINKS, DUTIES = 'named_supervisor', 'service_group'
# The priorities below the order, first run as they would without it. They settle how many people each duty has and
# with which supervisor (`held_places`); those counts are held and these stages released before the order runs.
VOLUME_PREFIX = 'turn_volume:'
# Right after the order: a supervisor who stays keeps their own number of trainees wherever the order allows it.
KEPT_LINKS = 'turn_links'
# The least part of the search time set aside for the order while its places are settled (`order_reserve`).
ORDER_TIME_SHARE = 0.1


def order_reserve(remaining, stages, solve_time):
    """Search time the stages that settle the places leave for the order; they share the rest as without the rule.

    The order has many stages, each about as quick as the quickest search so far, and must be proven: without it the
    run has no result. Twice that estimate is set aside, at least a tenth and at most half of the time left.
    """
    return min(max(ORDER_TIME_SHARE * remaining, 2 * stages * solve_time), remaining / 2)


def requires_ranked_solver(snapshot):
    """Whether a ranked line is in effect for this rota: only the whole-rota scheduler and proof may decide it.

    The same selection as the report and the checks (this department, the rota's dates), so an expired or future
    line never asks for a report nobody makes, and dispatch, report and acceptance cannot disagree.
    """
    from .conditions import active_rules
    from .fairness import ranked_turns
    return any(policy['definition']['rule']['kind'] == 'balance_goal' and ranked_turns(policy)
               for policy in active_rules(snapshot)) and bool(ranked_goals(snapshot))


def asks_for_ranked_turns(policy):
    """Whether a rule in effect, as stored or expanded, asks for ranked turns: itself, or in the settings of a catalogue
    rule or of one of its lines, which are not goals of their own until they are expanded.

    Only a question: a rule that is switched off or replaced has no goals, and damaged settings ask for nothing. Whoever
    expands or checks the rules says what is wrong with them."""
    if policy.get('status', 'active') != 'active' or not policy.get('active', True):
        return False
    definition = policy.get('definition')
    rule = definition.get('rule') if isinstance(definition, dict) else None
    if not isinstance(rule, dict):
        return False
    if rule.get('kind') != 'catalogue':
        return rule.get('aim') == RANKED_TURNS
    lines = rule.get('lines')
    for holder in (rule, *(lines if isinstance(lines, (list, tuple)) else ())):
        settings = holder.get('settings') if isinstance(holder, dict) else None
        if settings and isinstance(settings, dict):
            goal = settings.get('balance_goal')
            if isinstance(goal, dict) and goal.get('aim') == RANKED_TURNS:
                return True
    return False


def ranked_goals(data):
    """Each ranked line, split into its calendar turn periods exactly as the weighted readers split theirs."""
    policies = data['policies']
    cached = data.get('_has_ranked_turns')
    if cached is not None and cached[0] is policies:
        if not cached[1]:
            return []
    elif not any(map(asks_for_ranked_turns, policies)):
        return []  # every check asks: a rota with no ranked line pays one pass over its lines
    return [policy for group in goal_groups(data, ranked=True) for policy in group]


def unit(policy):
    return RANKED_TURN_METRICS[policy['definition']['rule']['metric']]


def tier_of(data, policy, person_id, shift, a, b):
    """The first tier whose eligibility holds throughout [a, b), read at duty time; None is outside every tier."""
    for index, tier in enumerate(policy['definition']['rule']['tiers'], 1):
        if scope_matches_throughout(data, {'conditions': tier}, person_id, shift, a, b):
            return index
    return None


def tier_count(policies):
    return max((len(p['definition']['rule']['tiers']) for p in policies), default=0)


def counted(data, policy, person_id, shift, a, b):
    """Whether a placement counts as a turn: the same period, Who, Where and clinic filter as Fair share."""
    zone = data['organisation']['timezone']
    start, end = goal_period(data, policy, person_id)
    first, last = rota_dates(data)
    return (max(first, start) <= local_day(a, zone) < min(last, end)
            and goal_applies(data, policy, person_id, shift, a, b))


def partner_counts(data, policy, partner, shift):
    """A supervised link counts only for a partner who matches the line's partners at the duty's time."""
    rule = policy['definition']['rule']
    return conditions_match(data, rule['partners'], partner, None, aware(shift['start']), aware(shift['end']))


def pool_key(policy, partner=None):
    """One comparison: a line's turn period, and for supervised links one named partner."""
    return goal_identity(policy), partner


def windows(data, policy):
    """A turn period's dates: its own [S, E), its history, and where each part is read from.

    external: history published before the rota; elapsed: this period's published work before
    a later rota start; inside: this rota's own turns in the history. Each is [start, end) or None.
    """
    first, _ = rota_dates(data)
    start, end = policy['_period_override']
    history = turn_history(policy['definition']['rule'], start)
    return {'period': (start, end), 'history': history,
            'external': (history[0], min(start, first)) if history and history[0] < first else None,
            'elapsed': (start, first) if start < first else None,
            'inside': (max(history[0], first), start) if history and start > first else None}


def probe(policy, window):
    """The same line read over another interval; the history ledger and the counts both key on it."""
    return {**policy, '_period_override': window}


def history_probes(data, policies):
    """Every published interval a ranked line reads: elapsed work (the period itself) and earlier history."""
    found = {}
    for policy in policies:
        parts = windows(data, policy)
        for name in ('external', 'elapsed'):
            if parts[name]:
                found.setdefault(goal_identity(probe(policy, parts[name])), probe(policy, parts[name]))
    return list(found.values())


def ledger_coverage(spans, window):
    """Whether in-force publications [start, end) cover `window` once: complete, missing or ambiguous."""
    cursor, end = window
    for start, stop in sorted(span for span in spans if span[0] < end and window[0] < span[1]):
        if start > cursor:
            return 'missing'
        if start < cursor and cursor > window[0]:
            return 'ambiguous'  # two publications claim the same days
        cursor = max(cursor, stop)
    return 'complete' if cursor >= end else 'missing'


def ledger_turns(data, policy, window, person_id, partner=None):
    """Published turns in `window` (before the rota); None unless the ledger covers it exactly once."""
    if window is None:
        return 0
    history = (data.get('fairness_history') or {}).get(goal_identity(probe(policy, window)))
    if history is None or history.get('coverage') != 'complete':
        return None  # missing or overlapping publications: never read as zero
    if unit(policy) == LINKS:
        return int((history.get('pairs', {}).get(person_id) or {}).get(partner, 0))
    return int((history.get('people', {}).get(person_id) or {}).get('value', 0))


def outside_turns(data, policy, person_id, partner=None):
    """(history before the rota, this period's work before the rota): published counts, None when unknown."""
    parts = windows(data, policy)
    return (ledger_turns(data, policy, parts['external'], person_id, partner),
            ledger_turns(data, policy, parts['elapsed'], person_id, partner))


def history_placements(data, policy, shifts):
    """(pool, shift id, person id) for this rota's own turns inside a turn period's history."""
    inside = windows(data, policy)['inside']
    if inside is None:
        return
    for pool, sid, pid, _ in placements(data, probe(policy, inside), shifts):
        yield pool_key(policy, pool[1]), sid, pid


def placements(data, policy, shifts):
    """(pool, shift id, person id, tier) once per counted duty, from the rota as saved or proposed."""
    focus = set(data['focus_ids'])
    seen = set()
    closures = active_absence_closure_policies(data)
    for shift in shifts:
        # A closed session is a turn exactly where the closure rule counts it as work, as in the published history.
        if shift['id'] not in focus or not counts_in_workload_targets(data, shift, policies=closures):
            continue
        for participant in shift['participants']:
            pid = participant.get('person_id')
            a, b = aware(participant['start']), aware(participant['end'])
            if not pid or not counted(data, policy, pid, shift, a, b):
                continue
            partner = None
            if unit(policy) == LINKS:
                partner = participant.get('supervisor_person_id')
                if not partner or not partner_counts(data, policy, partner, shift):
                    continue
            key = pool_key(policy, partner), shift['id'], pid
            if key not in seen:
                seen.add(key)
                yield key[0], shift['id'], pid, tier_of(data, policy, pid, shift, a, b)


def tier_losses(rows, tiers):
    """Placements below each tier, best first: minimising these in order fills the first tiers first.

    Each count only falls when a lower placement moves up or is not needed, so it never adds work.
    """
    return [sum(1 for _, _, _, tier in rows if tier is None or tier > k) for k in range(1, tiers + 1)]


def total(row):
    """Everything counted for one person in one turn period; an unknown part counts as zero only for search."""
    return (row['prior'] or 0) + (row['earlier'] or 0) + row['turns']


def turn_levels(totals):
    """Least served first: for each level, how many eligible people have at least that many turns.

    `totals` maps (tier, pool, person) to its counts. Raising the lowest level before the next
    is the lexicographic maximin order, so nobody repeats while an eligible person could be served.
    """
    levels, highest = {}, {}
    for (tier, _, _), row in totals.items():
        turns = total(row)
        if turns <= 0:
            continue
        # Insert newly reached levels in first-seen order, even when tiers interleave.
        previous = highest.get(tier, 0)
        if turns > previous:
            for level in range(previous + 1, turns + 1):
                levels[tier, level] = 0
            highest[tier] = turns
        levels[tier, turns] += 1

    # Convert exact totals to counts at or above each level, once per tier.
    for tier, maximum in highest.items():
        served = 0
        for level in range(maximum, 0, -1):
            served += levels[tier, level]
            levels[tier, level] = served
    return levels


def stage_values(tiers, levels):
    """The minimised value of each scheduler stage, by the stage's name."""
    return {**{f'ranked_tier:{k}': loss for k, loss in enumerate(tiers, 1)},
            **{f'ranked_turns:{tier}:{level}': -count for (tier, level), count in levels.items()}}


def stage_order(name):
    """Every tier count first, then each tier's levels from the lowest."""
    parts = [int(part) for part in name.split(':')[1:]]
    return (0, *parts) if name.startswith('ranked_tier:') else (1, *parts)


def compare(a, b):
    """-1 when stage values `a` are strictly better than `b`, 1 when worse, 0 when equivalent.

    A stage absent from one side has no credited place there, so it reads as zero.
    """
    for name in sorted(a.keys() | b.keys(), key=stage_order):
        x, y = a.get(name, 0), b.get(name, 0)
        if x != y:
            return -1 if x < y else 1
    return 0


def observed(data, policies, shifts, eligible):
    """The objective vector of a saved or proposed rota.

    `eligible` maps (tier, pool) to everyone who could legally take one of its places, so people
    with zero turns still count at the lowest level.
    """
    rows = [row for policy in policies for row in placements(data, policy, shifts)]
    by_identity = {goal_identity(policy): policy for policy in policies}
    turns, inside = defaultdict(int), defaultdict(int)
    for pool, _, pid, _ in rows:
        turns[pool, pid] += 1
    for policy in policies:
        for pool, _, pid in history_placements(data, policy, shifts):
            inside[pool, pid] += 1
    totals = {}
    for tier, pool, pid in comparison_tiers(eligible):
        external, earlier = outside_turns(data, by_identity[pool[0]], pid, pool[1])
        totals[tier, pool, pid] = {'prior': None if external is None else external + inside[pool, pid],
                                   'earlier': earlier, 'turns': turns[pool, pid]}
    return {'tiers': tier_losses(rows, tier_count(policies)), 'levels': turn_levels(totals), 'placements': rows,
            'totals': totals}


def comparison_tiers(eligible):
    """(tier, pool, person) once per person and pool: the best tier among their counted opportunities.

    A person whose rank changes inside a turn period can be in two tiers for different duties. They
    are compared once, in the best of them, with all their turns; each place keeps its own tier.
    """
    best = {}
    for (tier, pool), people in eligible.items():
        for pid in people:
            best[pool, pid] = min(tier, best.get((pool, pid), tier))
    return sorted(((tier, pool, pid) for (pool, pid), tier in best.items()), key=repr)


def unknown_history(totals):
    """Whether any eligible person's earlier turns are unknown: the order then cannot be proved."""
    return any(row['prior'] is None or row['earlier'] is None for row in totals.values())


def _unary(model, terms, name):
    """Credits c1 >= c2 >= ... whose sum is the number of chosen terms: ck is "at least k chosen"."""
    credits = [model.new_bool_var(name) for _ in terms]
    for previous, following in zip(credits, credits[1:]):
        model.add(previous >= following)
    model.add(sum(credits) == sum(terms))
    return credits


def compile_ranked(data, shifts, editable, policies, choices, pairings, participants, check):
    """Scheduler stages for ranked fair turns, and the places they may fill.

    Returns (stages, constants, places, eligible, people). Stages are (name, terms) to minimise in order: every
    tier count rota-wide first, then each tier's levels from the lowest. A level's own terms need new variables:
    until `level_terms` adds them, its stage lists the places that can reach it and the model stays exactly the
    model without a ranked line. Constants are the values of levels no placement can change. Places map each
    (pool, duty) to the terms filling its counted places, for `held_places`. Eligible maps (tier, pool) to the
    people with a counted opportunity there, including those with zero turns; people lists (tier, turns nothing
    can change, places) for `level_terms`. A person's level counts their published history and elapsed work as
    constants, and this rota's own turns inside the history as the same choices that fill those earlier places.
    """
    if not policies:
        return [], {}, {}, {}, []
    focus = set(data['focus_ids'])
    by_shift, links_by_person = defaultdict(list), defaultdict(list)
    for key, choice in choices.items():
        by_shift[key[0]].append((key, choice))
    for (sid, tid, supervisor), pair in pairings.items():
        links_by_person[sid, tid].append((supervisor, pair))

    def terms_for(policy):
        """(pool, shift id, person id, tier, variable or 1) for every place this line can count."""
        links = unit(policy) == LINKS
        # Kept work: locked duties, and the closed sessions (never in `shifts`) a closure rule still counts.
        yield from ((pool, sid, pid, tier, 1) for pool, sid, pid, tier in placements(
            data, policy, [shift for shift in data['shifts'] if shift['id'] not in shifts or shift['id'] not in editable]))
        for sid, shift in shifts.items():
            if sid not in focus or sid not in editable:
                continue
            for key, choice in by_shift[sid]:
                check()
                person = participants[key]
                a, b = aware(person['start']), aware(person['end'])
                if not counted(data, policy, key[1], shift, a, b):
                    continue
                tier = tier_of(data, policy, key[1], shift, a, b)
                if not links:
                    yield pool_key(policy), sid, key[1], tier, choice
                    continue
                for supervisor, pair in links_by_person[key]:
                    if partner_counts(data, policy, supervisor, shift):
                        yield pool_key(policy, supervisor), sid, key[1], tier, pair

    terms, earlier = [], defaultdict(list)  # earlier: this rota's own turns inside each period's history
    for policy in policies:
        terms.extend(terms_for(policy))
        inside = windows(data, policy)['inside']
        if inside is not None:
            for pool, _, pid, _, term in terms_for(probe(policy, inside)):
                earlier[pool_key(policy, pool[1]), pid].append(term)
    places = defaultdict(list)
    for pool, sid, _, _, term in terms:
        if not isinstance(term, int):
            places[pool, sid].append(term)
    stages = [(f'ranked_tier:{k}', [term for _, _, _, tier, term in terms if tier is None or tier > k])
              for k in range(1, tier_count(policies) + 1)]
    constants = {name: sum(terms) for name, terms in stages if all(isinstance(term, int) for term in terms)}
    stages = [(name, terms) for name, terms in stages if name not in constants]
    by_identity = {goal_identity(policy): policy for policy in policies}
    person_terms, person_tiers = defaultdict(list), defaultdict(set)
    for pool, _, pid, tier, term in terms:
        person_terms[pool, pid].append(term)
        if tier is not None:
            person_tiers[pool, pid].add(tier)
    people = []
    eligible = defaultdict(set)
    for (pool, pid), chosen in sorted(person_terms.items(), key=lambda item: repr(item[0])):
        check()
        if not person_tiers[pool, pid]:
            continue
        chosen = [*chosen, *earlier.get((pool, pid), ())]
        published = sum(count or 0 for count in outside_turns(data, by_identity[pool[0]], pid, pool[1]))
        base = published + sum(t for t in chosen if isinstance(t, int))
        variable = [t for t in chosen if not isinstance(t, int)]
        tier = min(person_tiers[pool, pid])  # compared once, in their best tier (comparison_tiers)
        eligible[tier, pool].add(pid)
        people.append((tier, base, variable))  # published, fixed and earlier fixed turns are constant
    fixed, reach = defaultdict(int), defaultdict(list)
    for tier, base, variable in people:
        for level in range(1, base + 1):
            fixed[tier, level] += 1
        for level in range(base + 1, base + len(variable) + 1):
            reach[tier, level].extend(variable)
    for tier, level in sorted(fixed.keys() | reach.keys()):
        name = f'ranked_turns:{tier}:{level}'
        if reach[tier, level]:
            stages.append((name, reach[tier, level]))
        else:
            constants[name] = -fixed[tier, level]
    return stages, constants, dict(places), {key: sorted(pids) for key, pids in eligible.items()}, people


def level_terms(model, people):
    """Add each person's turn credits to the model: ({level stage: terms}, [(places, their credits)]).

    Negated: more eligible people reaching the lower level first is better.
    """
    levels, added = defaultdict(list), []
    for tier, base, variable in people:
        for level in range(1, base + 1):
            levels[tier, level].append(-1)
        if variable:
            credits = _unary(model, variable, 'ranked_turn')
            added.append((variable, credits))
            for n, credit in enumerate(credits, 1):
                levels[tier, base + n].append(-credit)
    return {f'ranked_turns:{tier}:{level}': terms for (tier, level), terms in levels.items()}, added


def add_links(model, sid, pid, supervisors, choices, pairings, restrict=None):
    """One trainee's possible links on a duty: {supervisor: variable}, each only with a supervisor who is there.

    The scheduler and the proof both name links here, whenever each of them adds a duty's links to its model.
    """
    links = {}
    for supervisor in supervisors:
        pair = pairings[sid, pid, supervisor] = links[supervisor] = model.new_bool_var(f'pair:{sid}:{pid}:{supervisor}')
        if restrict is not None:
            restrict(supervisor, pair)
        model.add(pair <= choices[sid, supervisor])
    return links


def total_links(model, links, choice, required):
    """At most one supervisor for a trainee who is there; exactly one where every trainee needs a named supervisor."""
    return model.add(sum(links) == choice if required else sum(links) <= choice)


def replaceable(data, shifts, policies, participants):
    """Whether a service group line counts this supervisor on this duty, in a tier or outside every tier.

    The order may then give the supervisor's place to someone else, who takes over the trainees.
    """
    lines = [policy for policy in policies if unit(policy) == DUTIES]
    known = {}

    def check(sid, supervisor):
        if (sid, supervisor) not in known:
            seat = participants.get((sid, supervisor))
            known[sid, supervisor] = seat is not None and any(
                counted(data, policy, supervisor, shifts[sid], aware(seat['start']), aware(seat['end'])) for policy in lines)
        return known[sid, supervisor]
    return check


def held_places(data, shifts, policies, places, choices, pairings, participants, editable):
    """The sums the order keeps as they are, so it changes only who fills a place: every duty's number of people and,
    where it is supervised, of trainees; its counted places in each pool; and its links with each supervisor.

    A service group line may give a supervisor's own place to someone else. The supervisors it counts on a duty
    therefore hold their links, and their places in a named supervisor line, together.
    """
    from .validation import trainee_intervals
    together = replaceable(data, shifts, policies, participants)
    held = defaultdict(list)
    for (sid, pid), choice in choices.items():
        if sid in editable:
            held['people', sid, bool(trainee_intervals(data, shifts[sid], participants[sid, pid]))].append(choice)
    for ((identity, partner), sid), terms in places.items():
        held['places', sid, identity, None if partner and together(sid, partner) else partner].extend(terms)
    for (sid, _, supervisor), pair in pairings.items():
        if sid in editable:
            held['links', sid, None if together(sid, supervisor) else supervisor].append(pair)
    return list(held.values())


def unnamed_links(recorded, choices, pairings, incumbent):
    """Kept links the settled rota has although its model names nobody: where links are optional the search may leave
    them out, and the person kept as recorded still carries theirs. The order must count what the rota shows."""
    named = {key[:2] for key, pair in pairings.items() if incumbent[pair.index]}
    return {(sid, pid, supervisor) for sid, pid, supervisor in recorded
            if (sid, pid) not in named and (sid, pid, supervisor) in pairings and incumbent[choices[sid, supervisor].index]}


def start_order(model, data, shifts, editable, choices, pairings, participants, by_shift, counted_shifts, incumbent,
                check, *, later_links, recorded=()):
    """Hold the settled places and add the order to the model, only now: until here the search ran on exactly the
    model of the rota without a ranked line, so not even a tie between equal rotas falls differently because of it.

    `incumbent` is that rota's solution. `later_links` are links only the order reads: the rota without it names them
    after its search (`counted_shifts`) or not at all, so they start as it would name them. `recorded` are the saved
    links of work a fill-gaps run keeps. The order leaves one alone only while the settled rota still has it: someone
    kept without a supervisor, or whose supervisor that rota changed, has no saved link to keep.
    Returns (terms by stage of the order, [(new variable, its value in the settled rota)]).
    """
    from .cp_sat import named_loads

    policies = ranked_goals(data)  # read again: a restored run's stored lines keep no derived turn periods
    added, added_values, settled = [], {}, []
    value = lambda variable: added_values[variable.index] if variable.index in added_values else incumbent[variable.index]

    def note(variable, chosen):
        added.append((variable, int(chosen)))
        added_values[variable.index] = int(chosen)

    kept = [pairings[key] for key in recorded if key in pairings and value(pairings[key])]
    for sid, links in later_links.items():
        check()
        present = {pid for pid in by_shift[sid] if value(choices[sid, pid])}
        duty = counted_shifts.pop(sid, None)
        names = named_loads(shifts[sid], present, duty) if duty else links['names']
        for pid, supervisors in links['eligible'].items():
            pairs = add_links(model, sid, pid, supervisors, choices, pairings)
            for supervisor, pair in pairs.items():
                note(pair, {pid, supervisor} <= present and names.get(pid) == supervisor)
                if value(pair):
                    settled.append((sid, pid, supervisor))
            saved = pairs.get(links['kept'].get(pid))
            if pid in links['fixed']:
                kept.extend(pairs.values())
            elif saved is not None and value(saved):
                kept.append(saved)
            total_links(model, pairs.values(), choices[sid, pid], bool(duty))
        for trainees, caps in ([duty[:2]] if duty else links['caps']):
            for supervisor, cap in sorted(caps.items()):
                taught = [pairings[sid, pid, supervisor] for pid in trainees if (sid, pid, supervisor) in pairings]
                if taught:
                    model.add(sum(taught) <= cap)
    stages, _, places, _, people = compile_ranked(data, shifts, editable, policies, choices, pairings, participants, check)
    for terms in [*held_places(data, shifts, policies, places, choices, pairings, participants, editable),
                  *([pair] for pair in kept)]:
        model.add(sum(terms) == sum(value(term) for term in terms))
    levels, credited = level_terms(model, people)
    for terms, credits in credited:
        taken = sum(value(term) for term in terms)
        for n, credit in enumerate(credits, 1):
            note(credit, n <= taken)
    terms = {name: levels.get(name, terms) for name, terms in stages}
    # Supervisors held together can take over trainees from each other, but only for the order: whoever stays keeps
    # their own number first, and then the trainees they had where nothing else in the model reads those links.
    together, taught, moved = replaceable(data, shifts, policies, participants), defaultdict(list), []
    for (sid, _, supervisor), pair in pairings.items():
        if sid in editable and together(sid, supervisor):
            taught[sid, supervisor].append(pair)
    for (sid, supervisor), pairs in taught.items():
        if value(choices[sid, supervisor]):
            own, change = sum(value(pair) for pair in pairs), model.new_int_var(0, len(pairs), 'moved_links')
            model.add(change >= sum(pairs) - own)
            model.add(change >= own * choices[sid, supervisor] - sum(pairs))
            note(change, 0)
            moved.append((1 + len(settled)) * change)
    for sid, pid, supervisor in settled:
        change = model.new_bool_var('changed_link')
        model.add(change >= choices[sid, pid] + choices[sid, supervisor] - 1 - pairings[sid, pid, supervisor])
        note(change, 0)
        moved.append(change)
    return {**terms, KEPT_LINKS: moved}, added


def _prove(snapshot, check, deadline):
    """Ask the whole scheduling model for a lexicographically better ranked order.

    The observed roster (attendance, named links, lead and overtime flags) fixes every earlier priority (cover,
    minima, weekly rounds, first places, requested work), each dormant shortfall it has, and each duty's places and
    links (`held_places`). Who takes them, and as what (lead, overtime), may change wherever the model allows.
    Returns (decision, reason, eligible, values). `eligible` is None when the model could not be prepared, so nobody
    can say whether any place counts; any solver status other than OPTIMAL leaves the order unverified, verbatim.
    """
    from ortools.sat.python import cp_model
    from packages.contracts.schemas import GenerationOptions
    from .cp_sat import _prepare
    from .solver_control import SolverControl

    options = GenerationOptions.model_validate({**(snapshot.get('generation_options') or {}), 'mode': 'rebalance'})
    control = SolverControl(check_budget=check)
    control.deadline = deadline
    control.check()
    prepared = _prepare(snapshot, options.diagnostic_seconds, 1, control, options, False, False,
                        _for_reconciliation=True, _ranked_check=True)
    if 'status' in prepared:
        return 'unverified', prepared['status'], None, {}
    model, tiers = prepared['model'], prepared['objective_tiers']
    eligible = prepared['ranked_eligible']
    seen = observed(snapshot, ranked_goals(snapshot), snapshot['shifts'], eligible)
    if unknown_history(seen['totals']):
        return 'unverified', 'unknown_history', eligible, {}
    # held_places preserves whole-duty headcounts, including people with no ranked
    # turn. A missing seat would shrink the baseline before those counts are held.
    booked = {(s['id'], p['person_id']): p for s in snapshot['shifts'] for p in s['participants']}
    editable = prepared['editable']
    if any(key[0] in editable and key not in prepared['choices'] for key in booked):
        return 'unverified', 'changed_links', eligible, {}
    for (_, partner), sid, pid, _ in seen['placements']:
        if sid in editable and partner is not None and (sid, pid, partner) not in prepared['pairings']:
            return 'unverified', 'changed_links', eligible, {}
    constants = dict(prepared['ranked_constants'])
    ranked = [n for n, (name, _) in enumerate(tiers) if name.startswith('ranked_')]
    if not ranked:
        # No choice can change the order: it is what the roster shows, with no solver call to report.
        same = compare(stage_values(seen['tiers'], seen['levels']), constants) == 0
        decision, reason = ('proven', 'no_choices') if same else ('unverified', 'changed_links')
        return decision, reason, eligible, constants
    # Later priorities (protected duties, lead turns, the weighted score) cannot change the strict order.
    # The scheduler releases the two source stages of weekly requests once each week's work is held, as here.
    tiers = [(name, terms) for name, terms in tiers[:ranked[-1] + 1]
             if name not in ('requested_cover_at_source', 'requested_work_at_source')]
    first = next(n for n, (name, _) in enumerate(tiers) if name.startswith('ranked_'))
    control.reserve_seconds = 0
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    # The observed roster, attributes included, on a copy only: the comparison keeps lead and overtime free, so a
    # better order may give the lead or the extra place to someone else exactly as the scheduler could.
    baseline = model.clone()
    for field, variables in (('team_lead', prepared['lead_vars']), ('overtime', prepared['overtime_choices'])):
        for key, flag in variables.items():
            control.check()
            baseline.add(flag == int(bool(booked.get(key, {}).get(field))))
    for key, choice in prepared['choices'].items():
        control.check()
        baseline.add(choice == int(key in booked))
    for (sid, tid, supervisor), pair in prepared['pairings'].items():
        control.check()
        baseline.add(pair == int(booked.get((sid, tid), {}).get('supervisor_person_id') == supervisor))
    # Dormant shortfalls (a mandatory minimum's deviation) and cover gaps: the roster's least, then each held
    # separately, so a better order can never buy itself with a new or deeper shortfall. The same deficits the
    # scheduler holds before its first ranked stage (cp_sat._search request_start).
    domains = sorted(set(prepared['diagnostic_domains']).union(prepared['coverage_deficits']))
    if domains:
        baseline.minimize(sum(baseline.get_int_var_from_proto_index(i) for i in domains))
        status = control.solve(solver, baseline, 'diagnostics')
        if status != cp_model.OPTIMAL:
            return 'unverified', solver.status_name(status), eligible, {}
        for index in domains:
            control.check()
            least = solver.value(model.get_int_var_from_proto_index(index))
            model.add(model.get_int_var_from_proto_index(index) <= least)
            baseline.add(baseline.get_int_var_from_proto_index(index) <= least)
    # With the roster pinned, each priority's least value is the roster's own value.
    held = []
    for name, terms in tiers:
        control.check()
        objective = cp_model.LinearExpr.sum(terms)
        baseline.minimize(objective)
        status = control.solve(solver, baseline, 'diagnostics')
        if status != cp_model.OPTIMAL:
            return 'unverified', solver.status_name(status), eligible, {}
        value = round(solver.objective_value)
        baseline.add(objective <= value)
        held.append((name, objective, value))
    volumes = [(terms, sum(solver.value(term) for term in terms))
               for terms in [*prepared['ranked_holds'], *prepared['round_pools'].values()]]
    values = {**constants, **{name: value for name, _, value in held if name.startswith('ranked_')}}
    for name, objective, value in held[:first]:
        model.add(objective <= value)
    for terms, volume in volumes:
        model.add(sum(terms) == volume)
    previous, better = None, []
    for name, objective, value in held[first:]:
        control.check()
        improve = model.new_bool_var('better_ranked')
        model.add(objective < value).only_enforce_if(improve)
        equal = model.new_bool_var('same_ranked')
        model.add(objective == value).only_enforce_if(equal)
        if previous is not None:
            model.add(improve <= previous)
            model.add(equal <= previous)
        better.append(improve)
        previous = equal
    model.add_at_most_one(better)
    model.maximize(sum(better))
    status = control.solve(solver, model, 'diagnostics')
    if status != cp_model.OPTIMAL:
        return 'unverified', solver.status_name(status), eligible, values
    return ('avoidable' if solver.objective_value else 'proven'), 'OPTIMAL', eligible, values


def resolved(data, policy):
    """The local dates review shows: the turn period and its history, both inclusive."""
    parts = windows(data, policy)
    dates = lambda window: window and {'starts_on': window[0].isoformat(),
                                       'ends_on': (window[1] - timedelta(days=1)).isoformat()}
    return {'period': dates(parts['period']), 'history': dates(parts['history'])}


def _rank_at(data, person_id, instant):
    """The rank (category) in force when this person's own part of the duty starts (the interval their tier is read
    over), from the dated department memberships."""
    zone, department = data['organisation']['timezone'], data['workspace']['department_id']
    day = local_day(instant, zone).isoformat()
    return next((r['category_id'] for r in data.get('memberships', ())
                 if r['person_id'] == person_id and r['department_id'] == department
                 and str(r['starts_on']) <= day < str(r.get('ends_on') or '9999-12-31')), None)


def ranked_report(data, shifts, policies, raw_policies, add, check, *, proof=None):
    """The strict order's review evidence: every eligible person, zero turns included, and its proof.

    A fresh solver vector proves only the roster it describes. Any other roster (an edit, a reload,
    an Apply of a selection) is proved against the whole scheduling model, or stays unverified.
    """
    if not policies:
        return None
    from time import monotonic
    from packages.contracts.schemas import GenerationOptions
    from .conditions import DRAFT_PROOF_AUTHORITY_KEYS
    from .solver_control import TimeLimit

    if proof is not None:
        eligible, values = proof['eligible'], proof['values']
        seen = observed(data, policies, shifts, eligible)
        same = compare(stage_values(seen['tiers'], seen['levels']), values) == 0
        decision, reason = ('proven', 'OPTIMAL') if same else ('unverified', 'changed_links')
    else:
        from .generation import keep_assignment
        from .weekly_rounds import launch_proof_snapshot, launch_scope
        options = GenerationOptions.model_validate(data.get('generation_options') or {})
        snapshot = {k: v for k, v in data.items()
                    if not k.startswith('_') or k in DRAFT_PROOF_AUTHORITY_KEYS}
        snapshot['policies'] = (list(data['_overtime_originals'].values()) if '_overtime_originals' in data
                                else raw_policies)
        # A chosen selection is proved within what its launch could change, its kept assignments fixed.
        launch, current, protected = launch_scope(data)
        if '_round_launch' in data:
            # Someone the launch keeps on a duty stays there when the run only names their supervisor: that change
            # is written as a removal and an addition of the same person, and it frees nobody's place.
            stays = {(s['id'], p['person_id']) for s in current['shifts'] for p in s['participants']
                     if keep_assignment(launch, s, p)}
            protected = protected | {p['id'] for s in data['shifts'] for p in s['participants']
                                     if (s['id'], p.get('person_id')) in stays}
        snapshot = launch_proof_snapshot(data, snapshot, launch, protected)
        try:
            decision, reason, eligible, values = _prove(
                snapshot, check, data.get('_round_deadline', monotonic() + options.diagnostic_seconds))
        except TimeLimit:
            decision, reason, eligible, values = 'unverified', 'UNKNOWN', None, {}
        seen = observed(data, policies, shifts, eligible or {})
    # An empty pool clears only a complete proof. A missing booking can itself
    # remove the last opportunity from the model.
    if decision == 'proven' and eligible is not None and not seen['placements'] and not any(eligible.values()):
        decision, reason = 'not_applicable', 'no_counted_places'
    elif unknown_history(seen['totals']):
        # A missing or overlapping history never reads as zero, so neither a fresh vector nor a check proves it.
        decision, reason = 'unverified', 'unknown_history'
    fewest = defaultdict(lambda: None)
    for (tier, pool, _), row in seen['totals'].items():
        fewest[tier, pool] = total(row) if fewest[tier, pool] is None else min(fewest[tier, pool], total(row))
    starts = {}  # each person's first part of each duty
    for shift in shifts:
        for participant in shift['participants']:
            if participant.get('person_id'):
                starts.setdefault((shift['id'], participant['person_id']), aware(participant['start']))
    compared = {(pool, pid): tier for tier, pool, pid in seen['totals']}
    links = defaultdict(list)
    for pool, sid, pid, tier in seen['placements']:
        # One entry per actual place, with the tier and rank in force at that duty. A fallback or repeat says
        # what happened; whether a better order exists is the proof's rota-wide answer, never a per-place cause.
        mine = compared.get((pool, pid))
        count = total(seen['totals'][mine, pool, pid]) if mine is not None else None
        reason_code = ('fallback' if tier is None or tier > 1
                       else 'repeat' if count is not None and fewest[mine, pool] is not None
                       and count - 1 > fewest[mine, pool] else None)
        links[pool, pid].append({'shift_id': sid, 'tier': tier, 'reason': reason_code,
                                 'rank_category_id': _rank_at(data, pid, starts[sid, pid]) if (sid, pid) in starts else None})
    rows = []
    for (tier, pool, pid), row in seen['totals'].items():
        check()
        placed = links.get((pool, pid), [])
        ranks = {link['rank_category_id'] for link in placed}
        rows.append({'pool': {'goal_id': pool[0], 'supervisor_person_id': pool[1]}, 'person_id': pid, 'tier': tier,
                     'rank_category_id': next(iter(ranks)) if len(ranks) == 1 else None,
                     'prior': row['prior'], 'earlier': row['earlier'], 'turns': row['turns'], 'links': placed})
    # Placed people outside every tier (no row of their own) still show their places.
    for (pool, pid), placed in sorted(links.items(), key=repr):
        if (pool, pid) not in compared:
            rows.append({'pool': {'goal_id': pool[0], 'supervisor_person_id': pool[1]}, 'person_id': pid, 'tier': None,
                         'rank_category_id': None, 'prior': None, 'earlier': None, 'turns': len(placed), 'links': placed})
    if decision in ('avoidable', 'unverified'):
        add('RANKED_FAIR_TURNS', 'A better ranked fair turn order exists' if decision == 'avoidable'
            else 'Turn order could not be verified', None, rule=policies[0],
            extra={'decision': decision, 'reason': reason})
    by_identity = {goal_identity(policy): policy for policy in policies}
    return {'decision': decision, 'reason': reason,
            'pools': [{'goal_id': identity, 'rule_id': policy['id'], 'revision': policy.get('revision'),
                       'line_id': (policy.get('template_line') or {}).get('id'), 'unit': unit(policy),
                       'tiers': len(policy['definition']['rule']['tiers']),
                       'service_ids': list(policy['definition']['rule'].get('service_ids') or []), **resolved(data, policy)}
                      for identity, policy in sorted(by_identity.items())],
            'rows': rows, 'values': values}

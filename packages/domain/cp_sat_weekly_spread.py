"""Exact calendar-week bands for comparable supervisors."""

from collections import defaultdict

from ortools.sat.python import cp_model

from .solver_provenance import policy_name
from .supervision_levelling import spread_gap


def _literal_key(literal):
    return literal if isinstance(literal, int) else (literal.index,)


def _opportunity_parts(opportunity):
    member, holders = opportunity[:2]
    return member, holders, opportunity[2] if len(opportunity) > 2 else None


def _signatures(model, opportunities, check):
    columns = {}
    supervisors = set()
    for opportunity in opportunities:
        member, holders, _ = _opportunity_parts(opportunity)
        check()
        if not holders:
            continue
        key = frozenset((pid, profile, _literal_key(present)) for pid, (profile, present) in holders.items())
        columns.setdefault(key, (holders, {}))[1][_literal_key(member)] = member
        supervisors.update(holders)

    packed = {pid: [] for pid in sorted(supervisors)}
    fixed = defaultdict(list)
    terms = defaultdict(list)
    peer_sets = set()
    width = 1

    def flush():
        if width == 1:
            return
        for pid, signature in packed.items():
            value = sum(terms.get(pid, ()))
            if not isinstance(value, int):
                key = model.new_int_var(0, width - 1, 'weekly_spread_key')
                model.add(key == value)
                value = key
            signature.append(value)
        terms.clear()

    for position, (holders, members) in enumerate(columns.values()):
        check()
        profiles = defaultdict(list)
        for pid, (profile, _) in holders.items():
            profiles[profile].append(pid)
        peer_sets.update(frozenset(peers) for peers in profiles.values() if len(peers) > 1)
        if 1 in members and all(isinstance(present, int) for _, present in holders.values()):
            for pid, (profile, present) in holders.items():
                if present:
                    fixed[pid].append((position, profile))
            continue
        if 1 in members:
            active = 1
        elif len(members) == 1:
            active = next(iter(members.values()))
        else:
            active = model.new_bool_var('weekly_spread_trainee_present')
            model.add_max_equality(active, list(members.values()))
        codes = {profile: digit for digit, profile in enumerate(sorted(profiles), 1)}
        radix = len(profiles) + 1
        # CP-SAT also limits the sum of domain magnitudes across the whole model.
        if width * radix > 1 << 24:
            flush()
            width = 1
        for pid, (profile, present) in sorted(holders.items()):
            if isinstance(active, int):
                both = present
            elif isinstance(present, int):
                both = active * present
            else:
                both = model.new_bool_var('weekly_spread_both_present')
                model.add_min_equality(both, [active, present])
            terms[pid].append(width * codes[profile] * both)
        width *= radix
    flush()

    fixed_groups = {(): 0}
    fixed_group = {pid: fixed_groups.setdefault(tuple(fixed[pid]), len(fixed_groups)) for pid in packed}
    return packed, fixed_group, peer_sets


def _pairs(supervisors, peer_sets):
    # Union eligible peers per supervisor before enumerating pairs.
    indices = {pid: i for i, pid in enumerate(supervisors)}
    masks = [0] * len(supervisors)
    for peers in peer_sets:
        peer_indices = [indices[pid] for pid in peers]
        mask = sum(1 << i for i in peer_indices)
        for i in peer_indices:
            masks[i] |= mask
    for i, left in enumerate(supervisors):
        remaining = masks[i] >> (i + 1)
        while remaining:
            bit = remaining & -remaining
            yield left, supervisors[i + bit.bit_length()]
            remaining ^= bit


def _load(model, terms):
    total = sum(terms)
    if isinstance(total, int):
        return total, total
    def upper_bound(term):
        if isinstance(term, int):
            return term
        flat = cp_model.FlatIntExpr(term)
        bound = int(flat.offset)
        for variable, coefficient in zip(flat.vars, flat.coeffs, strict=True):
            bound += int(coefficient) * (variable.domain.max() if coefficient >= 0 else variable.domain.min())
        return bound

    maximum = sum(upper_bound(term) for term in terms)
    load = model.new_int_var(0, maximum, 'weekly_spread_load')
    model.add(load == total)
    return load, maximum


def add_weekly_spread(model, data, policy, sessions, opportunities, loads, start, end, check, *, allowance=None,
                      advisory=False):
    """Equal active opportunity signatures require the configured weekly load gap.

    When ``advisory=True``, compile soft breach indicator variables matching
    ``validation.weekly_spread_findings`` instead of adding hard constraints,
    and return a single breach boolean variable (or ``None`` if no breach is possible).
    """
    gap = spread_gap(policy)
    sessions = sorted(sessions)
    totals = {}
    breaches = []

    def load(pid):
        if pid not in totals:
            totals[pid] = _load(model, loads.get(pid, {}).values())
        return totals[pid]

    # Round-robin is a hard global band over the eligible supervisors in the
    # selected week or rota.  Keep this before signature packing because unlike
    # ordinary levelled spread it must not split different trainee profiles into
    # independent buckets.
    if policy['definition']['rule'].get('mode') == 'round_robin':
        supervisors = sorted({pid for opportunity in opportunities
                              for pid in _opportunity_parts(opportunity)[1]})
        members_by_key = {}
        for index, opportunity in enumerate(opportunities):
            member, _, occurrence = _opportunity_parts(opportunity)
            members_by_key.setdefault(occurrence if occurrence is not None else index, member)  # noqa: E501
        members_total = sum(members_by_key.values())
        if not supervisors:
            if advisory:
                return 1 if isinstance(members_total, int) and members_total else None
            model.add(members_total == 0).with_name(policy_name(
                policy, data=data, person_ids=(), session_ids=sessions, start=start, end=end))  # noqa: E501
            return None
        if supervisors:
            paired_total = sum(load(pid)[0] for pid in supervisors)
            if advisory:
                if isinstance(members_total, int) and isinstance(paired_total, int):
                    if members_total != paired_total:
                        breaches.append(1)
                else:
                    missing = model.new_bool_var('advisory_round_robin_unpaired')
                    model.add(paired_total < members_total).only_enforce_if(missing)
                    model.add(paired_total >= members_total).only_enforce_if(missing.Not())  # noqa: E501
                    breaches.append(missing)
            else:
                model.add(paired_total == members_total).with_name(policy_name(
                    policy, data=data, person_ids=supervisors, session_ids=sessions, start=start, end=end))  # noqa: E501
            active = {}
            for pid in supervisors:
                attendance = [holders[pid][1] for opportunity in opportunities
                              for holders in (_opportunity_parts(opportunity)[1],) if pid in holders]  # noqa: E501
                active[pid] = model.new_bool_var('round_robin_supervisor_active')
                if attendance and all(isinstance(value, int) for value in attendance):
                    model.add(active[pid] == int(any(attendance)))
                elif attendance:
                    model.add_max_equality(active[pid], attendance)
                else:
                    model.add(active[pid] == 0)
            for index, left in enumerate(supervisors):
                for right in supervisors[index + 1:]:
                    lhs, rhs = load(left)[0], load(right)[0]
                    if advisory:
                        breach = model.new_bool_var('advisory_round_robin_imbalance')
                        guards = [active[left], active[right]]
                        model.add(lhs - rhs > 1).only_enforce_if([*guards, breach])
                        model.add(rhs - lhs > 1).only_enforce_if([*guards, breach])
                        model.add(lhs - rhs <= 1).only_enforce_if([*guards, breach.Not()])  # noqa: E501
                        model.add(rhs - lhs <= 1).only_enforce_if([*guards, breach.Not()])  # noqa: E501
                        model.add(breach == 0).only_enforce_if(active[left].Not())
                        model.add(breach == 0).only_enforce_if(active[right].Not())
                        breaches.append(breach)
                    else:
                        name = policy_name(policy, data=data, person_ids=[left, right], session_ids=sessions,  # noqa: E501
                                           start=start, end=end)
                        model.add(lhs - rhs <= 1).only_enforce_if([active[left], active[right]]).with_name(name)  # noqa: E501
                        model.add(rhs - lhs <= 1).only_enforce_if([active[left], active[right]]).with_name(name)  # noqa: E501
            if advisory:
                if any(isinstance(b, int) and b == 1 for b in breaches):
                    return 1
                if not breaches:
                    return None
                if len(breaches) == 1:
                    return breaches[0]
                combined = model.new_bool_var('advisory_round_robin_breach')
                model.add_max_equality(combined, breaches)
                return combined
            return None

    packed, fixed_group, peer_sets = _signatures(model, opportunities, check)

    if all(isinstance(key, int) for signature in packed.values() for key in signature):
        groups = defaultdict(list)
        for pid, signature in packed.items():
            if fixed_group[pid] or any(signature):
                groups[fixed_group[pid], tuple(signature)].append(pid)
        for peers in groups.values():
            if len(peers) < 2:
                continue
            check()
            terms = [load(pid) for pid in peers]
            maximum = max(upper for _, upper in terms)
            if maximum <= gap:
                continue
            if advisory:
                exprs = [total for total, _ in terms]
                max_load = model.new_int_var(0, maximum, 'advisory_weekly_spread_max')
                min_load = model.new_int_var(0, maximum, 'advisory_weekly_spread_min')
                model.add_max_equality(max_load, exprs)
                model.add_min_equality(min_load, exprs)
                breach = model.new_bool_var('advisory_weekly_spread_breach')
                model.add(max_load - min_load > gap).only_enforce_if(breach)
                model.add(max_load - min_load <= gap).only_enforce_if(breach.Not())
                breaches.append(breach)
                continue
            floor = model.new_int_var(0, maximum, 'weekly_spread_floor')
            name = policy_name(policy, data=data, person_ids=peers, session_ids=sessions, start=start, end=end)
            for total, _ in terms:
                if allowance is not None:
                    model.add(total >= floor)
                    model.add(total - floor <= gap + allowance(maximum)).with_name(name)
                else:
                    model.add_linear_constraint(total - floor, 0, gap).with_name(name)
        if not advisory:
            return None
        if not breaches:
            return None
        if len(breaches) == 1:
            return breaches[0]
        combined = model.new_bool_var('advisory_weekly_spread_bucket_breach')
        model.add_max_equality(combined, breaches)
        return combined

    # ponytail: about S²/2 equalities per policy-week bucket; fine to S ≈ 300; sort signatures if a bucket exceeds it.
    for left, right in _pairs(list(packed), peer_sets):
        check()
        if fixed_group[left] != fixed_group[right]:
            continue
        keys = list(zip(packed[left], packed[right]))
        if any(isinstance(a, int) and isinstance(b, int) and a != b for a, b in keys):
            continue
        lhs, lhs_max = load(left)
        rhs, rhs_max = load(right)
        difference = lhs - rhs
        if max(lhs_max, rhs_max) <= gap or isinstance(difference, int) and abs(difference) <= gap:
            continue
        equalities = []
        for a, b in keys:
            if a is b or isinstance(a, int) and isinstance(b, int):
                continue
            equal = model.new_bool_var('weekly_spread_key_equal')
            model.add(a == b).only_enforce_if(equal)
            model.add(a != b).only_enforce_if(equal.Not())
            equalities.append(equal)
        if advisory:
            if isinstance(difference, int):
                over = 1  # Already known abs(difference) > gap.
            else:
                over_pos = model.new_bool_var('advisory_weekly_over_pos')
                model.add(difference > gap).only_enforce_if(over_pos)
                model.add(difference <= gap).only_enforce_if(over_pos.Not())
                over_neg = model.new_bool_var('advisory_weekly_over_neg')
                model.add(-difference > gap).only_enforce_if(over_neg)
                model.add(-difference <= gap).only_enforce_if(over_neg.Not())
                over = model.new_bool_var('advisory_weekly_over')
                model.add_max_equality(over, [over_pos, over_neg])
            terms = [*equalities, *([] if isinstance(over, int) else [over])]
            if not terms:
                breaches.append(1)
            elif len(terms) == 1:
                breaches.append(terms[0])
            else:
                pair_breach = model.new_bool_var('advisory_weekly_pair_breach')
                model.add_min_equality(pair_breach, terms)
                breaches.append(pair_breach)
            continue
        if allowance is not None:
            model.add(difference <= gap + allowance(lhs_max)).only_enforce_if(equalities)
            model.add(-difference <= gap + allowance(rhs_max)).only_enforce_if(equalities)
            continue
        if isinstance(difference, int):
            band = model.add_bool_or([equal.Not() for equal in equalities])
        else:
            band = model.add_linear_constraint(difference, -gap, gap)
            band.only_enforce_if(equalities)
        band.with_name(policy_name(
            policy, data=data, person_ids=[left, right], session_ids=sessions, start=start, end=end))
    if not advisory or not breaches:
        return None
    if any(isinstance(b, int) and b == 1 for b in breaches):
        return 1
    if len(breaches) == 1:
        return breaches[0]
    combined = model.new_bool_var('advisory_weekly_spread_bucket_breach')
    model.add_max_equality(combined, breaches)
    return combined

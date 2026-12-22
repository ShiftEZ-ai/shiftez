"""Small generated rotas for ranked fair turns (issue 3851): what a case holds, and an oracle that never asks the solver.

One or two duties, up to four supervisors with their own limits and up to four trainees. A case varies whether links are
required, where the supervisors stand in the rule (in a tier, counted without a tier, outside it), fixed and saved work,
the run mode, the shortlist, weekly pools and the order of the ids, which decides every tie.
"""
from collections import Counter, defaultdict
from copy import deepcopy
from itertools import combinations, product
from datetime import date, timedelta
from random import Random
from uuid import UUID, uuid4

from packages.contracts.schemas import PolicyDefinition
from packages.domain.cp_sat import generate
from packages.domain.generation import assignment_fixed
from packages.domain.validation import evaluate
from tests.golden_checks import place
from tests.scheduler_departments import apply
from tests.test_ranked_turns_solver import away, every_partner, named, ranked_rule, three_duties

NEWER = 100_000  # seeds from here on also draw the rules that arrived with #4022


def renamed(value, names):
    if isinstance(value, dict):
        return {names.get(k, k): renamed(v, names) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(renamed(v, names) for v in value) if type(value) in (list, tuple) else value
    return names.get(value, value) if isinstance(value, str) else value


def limit(data, person, maximum):
    row = ranked_rule(data, 'x', [['x']])  # the stored record's shape; its rule is replaced
    return {**row, 'name': 'Synthetic supervisor limit', 'definition': {
        'severity': 'mandatory', 'strength': 'high', 'scope': {'person_id': person}, 'exception_allowed': False, 'rule': {
            'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': maximum, 'trainee_category_ids': []}}}


def case(seed, supervision):
    """The rota, its other rules, its ranked lines and what the case is, for one seed. The same seed gives the same ids."""
    from unittest.mock import patch
    ids = Random(f'ids:{seed}')
    with patch('tests.test_ranked_turns_solver.uuid4', same := lambda: UUID(int=ids.getrandbits(128), version=4)), \
            patch(f'{__name__}.uuid4', same):
        return _case(Random(seed), supervision, seed >= NEWER)


def quotas_read(data):
    """Load what a quota reads: this rota's dates with nothing published around it, and only the people of the case."""
    dates = {key: f"{str(data['workspace'][name])[:10]}T00:00:00+02:00" for key, name in (('start', 'starts_on'), ('end', 'ends_on'))}
    data['quota_context'] = {**dates, 'complete': True, 'publications': []}
    data['memberships'] = [row for row in data['memberships'] if row['person_id'] in data['people']]


def rules_4022(data, others, pick, supervisors, pool, closing):
    """Closed sessions that may count as work, a mandatory share cap, and a quota that leaves out fixed staff."""
    found, first = {}, data['shifts'][0]
    day = date.fromisoformat(first['start'][:10])

    def rule(definition, scope=None, severity='mandatory'):
        others.append({**ranked_rule(data, 'x', [['x']]), 'name': 'Synthetic ' + definition['kind'], 'definition':
                       PolicyDefinition.model_validate({'severity': severity, 'scope': scope or {}, 'rule': definition})
                       .model_dump(mode='json')})
    if pick.random() < .6:
        seat, taught = pick.choice(supervisors), pick.sample(pool, pick.randint(1, 2))
        data['shifts'].append(closing)
        data['focus_ids'].append(closing['id'])
        place(data, closing['id'], [{'person_id': seat, 'participation': 'supervisor', 'fixed': False},
                                    *({'person_id': pid, 'fixed': False, 'supervisor_person_id': seat} for pid in taught)])
        data['shifts'][-1].update(closed=True, cancelled=pick.random() < .5)
        counts = pick.random() < .75
        rule({'kind': 'absence_closure', 'exclude_from_workload_targets': not counts})
        found['closed'] = 'counts' if counts else 'does not count'
    if pick.random() < .6:
        who = pick.sample([*supervisors, *pool], pick.choice([1, 1, 2]))
        found['share cap'] = share = pick.choice([.34, .5, .5, .67])
        rule({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'distribution': 'share', 'period': 'rota',
              'share_bound': 'maximum', 'target_share': share, 'within': {'match': 'all', 'conditions': [
                  {'field': 'date', 'op': 'is', 'value': str(day)}]}}, {'conditions': named(who)})
    if pick.random() < .4:
        fixed = pick.sample(supervisors, max(1, len(supervisors) - pick.choice([0, 1])))
        first['series_snapshot'] = {'name': 'Synthetic fixed clinic', 'definition': {
            'usual_assignees_fixed': True, 'default_person_ids': fixed}}
        found['quota without fixed staff'] = pick.choice(['maximum', 'maximum', 'minimum'])
        quotas_read(data)
        rule({'kind': 'block_quota', 'metric': 'duties', 'comparison': found['quota without fixed staff'], 'amount': 1,
              'starts_on': str(day), 'ends_on': str(day + timedelta(days=6)), 'exclude_fixed_schedule': True})
    return found


def _case(pick, supervision, with_4022=False):
    data, x, pool = three_duties(supervision, pick.choice([3, 3, 4]))
    count, closing = pick.choice([1, 1, 2]), data['shifts'][2]
    data['shifts'] = data['shifts'][:count]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    supervisors = [x]
    for _ in range(pick.choice([0, 1, 1, 2, 2, 3])):
        pid = str(uuid4())
        supervisors.append(pid)
        data['people'][pid] = {**deepcopy(data['people'][x]), 'id': pid}
        for table in ('memberships', 'eligibilities', 'grants'):
            data[table].extend([{**r, 'id': str(uuid4()), 'person_id': pid} for r in data[table] if r['person_id'] == x])
    seated = pick.randint(1, min(2, len(supervisors)))
    trainees = pick.randint(1, len(pool) - 1)
    required = pick.random() < .5
    cap = pick.choice([1, 2, 3, 4])
    cap = max(cap, -(-trainees // seated))
    wanted = seated + trainees
    for definition in [data['types'][data['shifts'][0]['assignment_type_id']]['definition'],
                       *(s['type_snapshot']['definition'] for s in data['shifts'])]:
        definition['requirements'][0].update(minimum=wanted, maximum=wanted + pick.choice([0, 0, 1]))
        definition['supervision'].update(trainees_per_supervisor=cap, require_pairing=required)
    for duty in data['shifts']:
        # Who is saved: supervisors fixed or free, trainees fixed, free with a link, or free without one.
        there = pick.sample(supervisors, seated if pick.random() < .8 else pick.randint(0, seated))
        rows = [{'person_id': pid, 'participation': 'supervisor', 'fixed': pick.random() < .25} for pid in there]
        if there and pick.random() < .75:
            load = Counter()
            for pid in pick.sample(pool, pick.randint(1, trainees)):
                room = [s for s in there if load[s] < cap]
                link = pick.choice(room) if room and (required or pick.random() < .75) else None
                load[link] += 1
                rows.append({'person_id': pid, 'fixed': pick.random() < .15, **({'supervisor_person_id': link} if link else {})})
        place(data, duty['id'], rows)
    if pick.random() < .3:
        duty, person = pick.choice(data['shifts']), pick.choice([*pool, *supervisors])
        if person not in {p['person_id'] for p in duty['participants']}:
            day = duty['start'][:10]
            away(data, person, day, day[:8] + '%02d' % (int(day[8:]) + 1))
    others = []
    if pick.random() < .4:  # unequal limits
        others.extend(limit(data, pid, pick.randint(1, cap)) for pid in pick.sample(supervisors, pick.randint(1, len(supervisors))))
    extra = pick.choice(['none', 'none', 'spread', 'weekly', 'weekly'])
    if extra == 'spread':
        row = ranked_rule(data, 'x', [['x']])
        others.append({**row, 'name': 'Synthetic spread', 'definition': {
            'severity': 'advisory', 'strength': 'high', 'scope': {}, 'rule': {
                'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session', 'mode': 'levelled', 'maximum_gap': 1}}})
    elif extra == 'weekly':
        row = deepcopy(next(p for p in supervision[0]['policies'] if p['name'] == 'Allocation order'))
        [line] = row['definition']['rule']['lines']
        row['definition']['rule']['lines'] = [
            {**deepcopy(line), 'id': str(uuid4()), 'who': named(pick.sample(pool, pick.randint(1, len(pool)))),
             'numbers': {'session_priority': {'value': 20, 'level': 'mandatory'}},
             'settings': {'allocation_preference': {'strict_weekly_group': group}}}
            for group in range(1, pick.choice([2, 3, 4]))]
        others.append(row)
    mode, width = pick.choice(['rebalance', 'rebalance', 'rebalance', 'fill_gaps']), pick.choice([0, 0, 1])
    data['generation_options'] = {**data['generation_options'], 'mode': mode, 'shortlist_width': width}
    lines = pick.choice(['group', 'group', 'named', 'both'])
    ranked, counted, partners = [], set(), []

    def tiers(people):
        people = pick.sample(people, len(people))
        cuts = sorted(pick.sample(range(1, len(people)), min(len(people) - 1, pick.choice([0, 1, 1, 2]))))
        found = [people[a:b] for a, b in zip([0, *cuts], [*cuts, len(people)])]
        return found[:-1] if len(found) > 1 and pick.random() < .35 else found  # the last ones count without a tier
    if lines != 'named':
        scope = pick.choice([None, supervisors, pick.sample(supervisors, pick.randint(1, len(supervisors))),
                             [*supervisors, *pick.sample(pool, 1)], pool])
        counted = {*supervisors, *pool} if scope is None else set(scope)
        inside = sorted(counted)
        [service] = data['shifts'][0]['service_ids']
        row = ranked_rule(data, x, tiers(pick.sample(inside, pick.randint(1, len(inside)))), metric='duties',
                          service_ids=[service], pairing='present', partners=None)
        row['definition']['scope'] = {} if scope is None else {'conditions': named(inside)}
        ranked.append(row)
    if lines != 'group':
        partners = pick.sample(supervisors, pick.randint(1, len(supervisors)))
        ranked.append(every_partner(data, partners, tiers(pool)))
    newer = rules_4022(data, others, Random(f'4022:{pick.random()}'), supervisors, pool, closing) if with_4022 else {}
    people = [*supervisors, *pool]
    order = pick.choice(['ascending', 'descending', 'mixed'])
    fresh = sorted(str(uuid4()) for _ in people)
    names = dict(zip(people, fresh if order == 'ascending' else fresh[::-1] if order == 'descending'
                     else pick.sample(fresh, len(fresh))))
    data.pop('_person_rows', None)
    data, others, ranked = renamed(data, names), renamed(others, names), renamed(ranked, names)
    # People come out of the store in id order, so the names above really turn every tie round.
    data['people'] = dict(sorted(data['people'].items()))
    return data, others, ranked, {
        'supervisors': [names[p] for p in supervisors], 'pool': [names[p] for p in pool], 'required': required, 'cap': cap,
        'mode': mode, 'shortlist': width, 'extra': extra, 'limits': sum('limit' in p['name'] for p in others),
        'lines': lines, 'order': order, **newer, 'counted': {names[p] for p in counted}, 'partners': {names[p] for p in partners}}


def kinds(about):
    """What a case covers, for the counts a run reports."""
    counted = [pid in about['counted'] for pid in about['supervisors']]
    return [f"{len(about['supervisors'])} supervisors", 'pairing required' if about['required'] else 'pairing optional',
            'mode ' + about['mode'], 'shortlist' if about['shortlist'] else 'no shortlist', 'rules ' + about['lines'],
            'ids ' + about['order'], 'other rules ' + about['extra'],
            *(['unequal limits'] if about['limits'] else []),
            *(f'{key}: {about[key]}' for key in ('closed', 'share cap', 'quota without fixed staff') if key in about),
            *(['supervisors counted by a group'] if any(counted) else []),
            *(['supervisors outside the group'] if about['lines'] != 'named' and not all(counted) else [])]


def outcome_of(value):
    """A result without its clock readings."""
    if isinstance(value, dict):
        return {k: outcome_of(v) for k, v in value.items() if 'seconds' not in str(k)}
    return [outcome_of(v) for v in value] if isinstance(value, (list, tuple)) else value


def solved(data, policies):
    data = {**deepcopy(data), 'policies': deepcopy(policies)}
    return data, generate(data, 10, deterministic=True)


def links_of(shift):
    return {p['person_id']: p.get('supervisor_person_id') for p in shift['participants']}


def settled_links(data, others, about, plain):
    """Each duty's links as the run without the rule leaves them. Where nothing but a ranked line reads optional links
    that run clears the free ones; the places the order fills are then the saved links of those who stay."""
    reads = about['required'] or about['limits'] or about['extra'] in ('spread', 'weekly')
    found = {}
    for before, after in zip(data['shifts'], plain['shifts']):
        links, saved = links_of(after), links_of(before)
        if not reads and about['partners']:
            links = {pid: saved.get(pid) if saved.get(pid) in links else None for pid in links}
        found[after['id']] = links
    return found


def sums(links, about):
    """What a ranked rule may not change on one duty. Supervisors a service group line counts are taken together."""
    group = lambda sup: 'counted' if sup in about['counted'] else sup
    trainees = set(about['pool'])
    return (len(links), len(trainees & set(links)), Counter(group(s) for s in links.values() if s),
            Counter(group(s) for s in links.values() if s in about['partners']),
            sum(pid in about['counted'] for pid in links) if about['counted'] else 0)


def order_value(ranked, duties):
    """The strict order of a rota, best smallest: places below each tier, then turns from the lowest level up."""
    rows = []
    for number, policy in enumerate(ranked):
        rule = policy['definition']['rule']
        tier = {pid: n for n, row in reversed(list(enumerate(rule['tiers'], 1))) for pid in row['conditions'][0]['values']}
        scope = policy['definition']['scope'].get('conditions')
        inside = set(scope['conditions'][0]['values']) if scope else None
        partners = set(rule['partners']['conditions'][0]['values']) if rule.get('partners') else None
        for links in duties:
            for pid, supervisor in links.items():
                if partners is not None and supervisor not in partners or inside is not None and pid not in inside:
                    continue
                rows.append(((number, supervisor if partners is not None else None), pid, tier.get(pid)))
    depth = max(len(p['definition']['rule']['tiers']) for p in ranked)
    turns = defaultdict(int)
    for pool, pid, tier in rows:
        if tier is not None:
            turns[tier, pool, pid] += 1
    return (*(sum(tier is None or tier > k for _, _, tier in rows) for k in range(1, depth + 1)),
            *(-sum(tier == k and n >= level for (tier, _, _), n in turns.items())
              for k in range(1, depth + 1) for level in range(1, len(duties) + 1)))


def rosters(duty, about, want, kept, whole):
    """Every roster of one duty with the held sums: who is there and who supervises whom, before any other rule."""
    supervisors, pool = about['supervisors'], about['pool']
    people, trainees = want[0], want[1]
    held = {pid: link for pid, link in links_of(duty).items()
            if whole or next(assignment_fixed(duty, p) for p in duty['participants'] if p['person_id'] == pid)}
    for there in combinations(supervisors, people - trainees):
        for taught in combinations(pool, trainees):
            if not set(held) <= {*there, *taught}:
                continue
            for chosen in product([None, *there], repeat=trainees):
                links = {**dict.fromkeys(there), **dict(zip(taught, chosen))}
                if sums(links, about) == want and all(links[pid] == link for pid, link in kept.items() if pid in links):
                    yield links


def better_order(data, others, ranked, about, settled, draft, *, most=60):
    """A legal roster with a strictly better order, found by trying them all; None when there is none.

    Legal is what the checks say without the ranked rule. Returns (roster or None, rosters tried); raises
    OverflowError when the case is too large to try them all.
    """
    whole = about['mode'] == 'fill_gaps'
    options, live = [], [s for s in data['shifts'] if not s.get('closed')]
    # A closed session is a turn only where the closure rule counts it; nobody can change it.
    closed = [links_of(s) for s in data['shifts'] if s.get('closed') and about['closed'] == 'counts']
    for duty in live:
        links = settled[duty['id']]
        kept = {p['person_id']: links.get(p['person_id']) for p in duty['participants'] if whole or assignment_fixed(duty, p)}
        options.append(list(rosters(duty, about, sums(links, about), kept, whole)))
    if len(options) > 1 and len(options[0]) * len(options[1]) > 20000:
        raise OverflowError
    mine = order_value(ranked, [*(links_of(s) for s in draft['shifts'] if not s.get('closed')), *closed])
    better = sorted(((value, n) for n, rows in enumerate(product(*options))
                     if (value := order_value(ranked, [*rows, *closed])) < mine))
    if len(better) > most:
        raise OverflowError
    rows = list(product(*options))
    trial = {**deepcopy(data), 'policies': others}
    for _, n in better:
        for duty, links in zip(live, rows[n]):
            saved = {p['person_id']: p for p in duty['participants']}
            place(trial, duty['id'], [
                {'person_id': pid, 'fixed': bool(pid in saved and saved[pid]['fixed']),
                 'participation': 'supervisor' if pid in about['supervisors'] else 'trainee',
                 **({'supervisor_person_id': link} if link else {})} for pid, link in links.items()])
        if evaluate(trial, _skip_rounds=True)['valid']:
            return rows[n], len(better)
    return None, len(better)


def checked(data, draft, *, run, saved):
    """The check of an applied result; a fill-gaps result is judged within what its run could change, as Apply does."""
    if saved['generation_options']['mode'] != 'fill_gaps':
        return evaluate(draft)
    removed = {r['assignment_id'] for r in run['removals']}
    return evaluate({**draft, '_round_launch': (saved, saved, removed)})


def compare(seed, supervision, *, main=None):
    """Run one case with and without its ranked lines and assert all three promises; returns (what it was, outcome).

    `main` is the result of the same case without its ranked lines on another checkout; it then is what the ranked run
    is compared with, and this checkout must give exactly that result without them.
    """
    data, others, ranked, about = case(seed, supervision)
    plain, before = solved(data, others)
    if main is not None:
        keys = 'status', 'additions', 'removals', 'objectives', 'model_size'
        assert [outcome_of(before.get(k)) for k in keys] == [outcome_of(main.get(k)) for k in keys], (seed, 'not as on main')
        before = main
    ruled, after = solved(data, [*others, *ranked])
    label = seed, {k: v for k, v in about.items() if k not in ('supervisors', 'pool', 'counted', 'partners')}
    if before['status'] != 'candidate_feasible':
        assert after['status'] == before['status'], (label, before['status'], after['status'])
        return about, ['no rota']
    assert after['status'] == 'candidate_feasible', (label, after['status'], after.get('message'))
    alone, draft = apply(plain, before), apply(ruled, after)
    # (a) the same numbers on every duty and with every supervisor.
    settled = settled_links(data, others, about, alone)
    for duty in draft['shifts']:
        assert sums(links_of(duty), about) == sums(settled[duty['id']], about), (label, 'numbers')
    # (b) the check agrees with the run.
    report, check = after['validation'].get('ranked_turns'), checked(ruled, draft, run=after, saved=ruled)
    again = check.get('ranked_turns')
    assert check['valid'], (label, [f['code'] for f in check['findings'] if f['severity'] == 'error'],
                            report and report['decision'], again and again['decision'])
    assert (report and report['decision']) == (again and again['decision']), (label, report, again)
    assert report is None or report['decision'] in ('proven', 'not_applicable'), (label, report['decision'], report['reason'])
    outcome = ['equal', 'changed who' if [links_of(s) for s in alone['shifts']] != [links_of(s) for s in draft['shifts']]
               else 'same rota']
    # (c) no legal roster has a better order. Weekly rounds are an earlier priority the oracle does not know.
    if about['extra'] != 'weekly':
        try:
            found, tried = better_order(data, others, ranked, about, settled, draft)
        except OverflowError:
            return about, [*outcome, 'too large to try all']
        assert found is None, (label, 'better order', found, [links_of(s) for s in draft['shifts']])
        outcome.append('tried all')
        if tried:
            outcome.append('better orders all illegal')
    return about, outcome


def order_models(data, policies):
    """The model the scheduler searches the order on and the one the check proves it on, for the same applied result.

    Returns (search model, proof model, result), or None when no choice could change the order.
    """
    from unittest.mock import patch
    from packages.domain import ranked_turns
    from packages.domain.solver_control import SolverControl
    start, solve, seen = ranked_turns.start_order, SolverControl.solve, {}

    def searching(model, *args, **kwargs):
        found = start(model, *args, **kwargs)
        seen['search'] = model.clone()
        return found

    def proving(control, solver, model, tier):
        if any(v.name == 'better_ranked' for v in model.proto.variables):
            seen['proof'] = model.clone()
        return solve(control, solver, model, tier)
    with patch.object(ranked_turns, 'start_order', searching):
        ruled, result = solved(data, policies)
    if result['status'] != 'candidate_feasible' or 'search' not in seen:
        return None
    with patch.object(SolverControl, 'solve', proving):
        checked(ruled, apply(ruled, result), run=result, saved=ruled)
    return (seen['search'], seen['proof'], result) if 'proof' in seen else None


def assert_same_rosters(search, proof, pick, label, *, weekly=False, rounds=8):
    """Both models allow the same people and links: the best of many random preferences is the same in each.

    With weekly rounds the proof may allow less, never more: it also keeps the seats people outside the rounds have in
    the roster it is given, exactly as a new run from that roster would.
    """
    from ortools.sat.python import cp_model
    named_in = [{v.name: n for n, v in enumerate(m.proto.variables)
                 if v.name.startswith('pair:') or v.name.count(':') == 1 and len(v.name) == 73} for m in (search, proof)]
    shared = sorted(named_in[0].keys() & named_in[1].keys())

    def best(model, names, weights, sign=1):
        model.clear_objective()
        model.maximize(sum(sign * w * model.get_int_var_from_proto_index(names[name]) for name, w in weights.items()))
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.max_deterministic_time = 5
        assert solver.solve(model) == cp_model.OPTIMAL, label
        return round(solver.objective_value)
    for model, mine, others in ((search, *named_in), (proof, *named_in[::-1])):
        for name in sorted(mine.keys() - others.keys()):  # decided already in the other model: it must be decided here
            assert best(model, mine, {name: 1}) == -best(model, mine, {name: 1}, -1), (label, 'free in one only', name)
    for _ in range(rounds if shared else 0):
        weights = {name: pick.randint(-9, 9) for name in shared}
        found = [best(model, names, weights) for model, names in zip((search, proof), named_in)]
        assert found[0] == found[1] or weekly and found[0] > found[1], (label, 'search', found[0], 'proof', found[1])

"""Every legal roster of a small rota, tried one by one: is there a better turn order than the one a run delivered?

It shares nothing with the scheduler or its proof about what the order may change. It reads three rosters (the saved one,
the one a run without the ranked rule gives, and the delivered one), counts people and links itself, and asks the
validator without the ranked rule whether a roster is legal. The promises it holds a roster to are the written ones:

- fixed people stay as they are, and so do the usual people already there where usual people are fixed; filling gaps, everyone saved stays, and so does a saved supervisor that the run without
  the rule left alone. Someone saved without a supervisor has no supervisor to keep;
- every duty keeps its number of people, of trainees and of counted places, and every supervisor keeps their number of
  trainees; supervisors a service group line counts share one number, because it may give their place to each other;
- a weekly group keeps its number of places in the week, and weekly rounds come first: no fewer supervisors get a first
  (then a second, ...) trainee of a group, and no fewer different trainees or links of a group take part.
"""
from collections import Counter
from copy import deepcopy
from itertools import combinations, product
from uuid import uuid4

from packages.domain.validation import evaluate


class TooMany(Exception):
    """More rosters than a test can try."""


def links_of(shift):
    return {p['person_id']: p.get('supervisor_person_id') for p in shift['participants']}


def numbers(links, about):
    """What one duty keeps."""
    together = lambda supervisor: 'counted' if supervisor in about['counted'] else supervisor
    taught = [supervisor for supervisor in links.values() if supervisor]
    return (len(links), sum(pid in about['pool'] for pid in links), Counter(map(together, taught)),
            Counter(together(s) for s in taught if s in about['partners']), sum(pid in about['counted'] for pid in links))


def weekly_groups(policies):
    return [set(line['who']['conditions'][0]['values']) for p in policies if p['name'] == 'Allocation order'
            for line in p['definition']['rule']['lines']]


def weekly_numbers(duties, groups):
    return [sum(pid in group for links in duties for pid in links) for group in groups]


def weekly_rounds(duties, groups):
    """What weekly rounds reach in the order they aim for it, best largest."""
    links = [[(pid, supervisor) for duty in duties for pid, supervisor in duty.items() if supervisor and pid in group]
             for group in groups]
    loads = [Counter(supervisor for _, supervisor in rows) for rows in links]
    return (*(sum(n >= turn for load in loads for n in load.values()) for turn in range(1, 9)),
            sum(len({pid for pid, _ in rows}) for rows in links), sum(len(set(rows)) for rows in links))


def must_stay(duty, settled, filling):
    """{person: the supervisor they must keep, or ... when only their place is theirs}."""
    stays, series = {}, (duty.get('series_snapshot') or {}).get('definition', {})
    usual = series.get('default_person_ids', ()) if series.get('usual_assignees_fixed') else ()
    for seat in duty['participants']:
        pid, saved = seat['person_id'], seat.get('supervisor_person_id')
        if seat.get('fixed') or pid in usual:
            stays[pid] = saved
        elif filling:
            stays[pid] = saved if saved and settled.get(pid) == saved else ...
    return stays


def rosters(duty, settled, about, filling):
    want, stays = numbers(settled, about), must_stay(duty, settled, filling)
    people, trainees = want[:2]
    for there in combinations(about['supervisors'], people - trainees):
        for taught in combinations(about['pool'], trainees):
            if not stays.keys() <= {*there, *taught}:
                continue
            for chosen in product([None, *there], repeat=trainees):
                links = {**dict.fromkeys(there), **dict(zip(taught, chosen))}
                if (all(links[pid] == link for pid, link in stays.items() if link is not ...)
                        and numbers(links, about) == want):
                    yield links


def seated(duty, links, about):
    """The duty with these people: a saved seat that did not change is the saved record itself."""
    saved, seats = {p['person_id']: p for p in duty['participants']}, []
    for pid, link in links.items():
        before = saved.get(pid)
        if before is not None and before.get('supervisor_person_id') == link:
            seats.append(before)
            continue
        kind = 'supervisor' if pid in about['supervisors'] else 'trainee'
        seats.append({**(before or {}), 'id': str(uuid4()), 'person_id': pid, 'start': duty['start'], 'end': duty['end'],
                      'participation': kind, 'fixed': bool(before and before.get('fixed')), 'supervisor_person_id': link})
    return {**duty, 'participants': seats}


def legal(saved, policies, duties, filling):
    """Whether the checks accept this roster without the ranked rule, weekly rounds included."""
    kept = {p['id'] for duty in duties for p in duty['participants']}
    trial = {**deepcopy(saved), 'policies': deepcopy(policies), 'shifts': deepcopy(duties)}
    if filling:
        launch = {**saved, 'policies': policies}
        removed = {p['id'] for s in saved['shifts'] for p in s['participants']} - kept
        trial['_round_launch'] = (launch, launch, removed)
    return evaluate(trial)['valid']


def better_roster(saved, policies, about, settled, delivered, value, *, most=60, limit=20_000):
    """(a legal roster with a better `value` than the delivered one or None, how many better ones were tried).

    `settled`: {duty id: its links in the rota without the ranked rule}. `value(duties' links)` is the order, best smallest.
    """
    filling = about['mode'] == 'fill_gaps'
    live = [s for s in saved['shifts'] if not s.get('closed')]
    options = [list(rosters(duty, settled[duty['id']], about, filling)) for duty in live]
    size = 1
    for rows in options:
        size *= len(rows)
    if size > limit:
        raise TooMany
    after = {s['id']: links_of(s) for s in delivered['shifts']}
    mine = [after[duty['id']] for duty in live]
    # The delivered rota must be one of the rosters tried, or the search below would look in the wrong place.
    assert all(links in rows for links, rows in zip(mine, options)), ('delivered outside the promises', mine)
    groups = weekly_groups(policies)
    rounds = weekly_rounds(mine, groups)
    assert rounds >= weekly_rounds([settled[duty['id']] for duty in live], groups), ('weekly rounds got worse', mine)
    want, best = weekly_numbers([settled[duty['id']] for duty in live], groups), value(mine)
    better = sorted(((score, n) for n, rows in enumerate(product(*options))
                     if (score := value(rows)) < best and weekly_numbers(rows, groups) == want
                     and weekly_rounds(rows, groups) >= rounds), key=lambda row: row[0])
    rows = list(product(*options)) if better else []
    for tried, (_, n) in enumerate(better, 1):
        if tried > most:
            raise TooMany
        seats = {duty['id']: seated(duty, links, about) for duty, links in zip(live, rows[n])}
        if legal(saved, policies, [seats.get(s['id'], s) for s in saved['shifts']], filling):
            return rows[n], tried
    return None, len(better)

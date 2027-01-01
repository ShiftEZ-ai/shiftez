"""The one place that puts a rule's ranks into words.

Ranks are a department's own: their names say nothing about grade, plural or neighbours. A range comes only from the
stored order (``sort_order``). That order is a list position and nothing records which end is senior, so a range names
both of its ends and never says "and above".
"""
from collections import Counter

_SHORTEST_RANGE = 3  # Two neighbours are as short by name.


def rank_text(row):
    """Use the short rank name in prose while retaining the catalogue's id in the contract."""
    name = row.get('name') or row.get('short_code') or ''
    if ' · ' in name:
        family, code = name.rsplit(' · ', 1)
        return f'{family} {code}'
    return name


def _labels(categories):
    """Each named rank's words; ranks with one name add their short codes when every one of them has its own."""
    labels = {ident: text for ident, row in categories.items() if (text := rank_text(row).strip())}
    same = {}
    for ident, text in labels.items():
        same.setdefault(text.casefold(), []).append(ident)
    for idents in same.values():
        codes = {(categories[ident].get('short_code') or '').casefold() for ident in idents}
        if len(idents) > 1 and len(codes) == len(idents) and '' not in codes:
            labels.update((ident, f"{labels[ident]} {categories[ident]['short_code']}") for ident in idents)
    return labels


def _range_words(run, labels):
    """Name both ends; "Resident R1 to R4" when only a numbered last word differs and is not itself a rank."""
    first, last = labels[run[0]], labels[run[-1]]
    family, _, end = last.rpartition(' ')
    if (family and all(labels[ident].rpartition(' ')[0] == family
                       and any(char.isdigit() for char in labels[ident].rpartition(' ')[2]) for ident in run)
            and end.casefold() not in {label.casefold() for label in labels.values()}):
        return f'{first} to {end}'
    return f'{first} to {last}'


def rank_parts(categories, ids, *, ranges=True):
    """Return ``(named, counted)``: rank names or exact ranges, then ranks that no name can identify.

    ``categories`` is the department's whole rank catalogue, retired ranks included, so that a gap is seen. ``ranges``
    folds three or more neighbours in the stored order. A rank whose order is shared is never folded, and nothing is
    when any order is missing. Every id is told in exactly one part.
    """
    ids = list(dict.fromkeys(ids))
    labels = _labels(categories)
    shared = Counter(label.casefold() for label in labels.values())
    known = [ident for ident in ids if ident in labels]
    clear = [ident for ident in known if shared[labels[ident].casefold()] == 1]
    orders = {ident: row.get('sort_order') for ident, row in categories.items()}
    ordered = ranges and all(order is not None for order in orders.values())
    if ordered:
        clear.sort(key=orders.get)
        place = {ident: index for index, ident in enumerate(sorted(orders, key=orders.get))}
        tied = Counter(orders.values())
    runs = []
    for ident in clear:
        if (ordered and runs and place[ident] == place[runs[-1][-1]] + 1
                and tied[orders[ident]] == tied[orders[runs[-1][-1]]] == 1):
            runs[-1].append(ident)
        else:
            runs.append([ident])
    named = []
    for run in runs:
        named.extend([_range_words(run, labels)] if len(run) >= _SHORTEST_RANGE else (labels[ident] for ident in run))
    counted = []
    names = {}
    for ident in known:
        if shared[key := labels[ident].casefold()] > 1:
            names.setdefault(key, []).append(labels[ident])
    for key, same in names.items():
        total = shared[key]
        counted.append(f'{total if len(same) == total else f"{len(same)} of {total}"} ranks named {same[0]}')
    if missing := len(ids) - len(known):
        counted.append('an unavailable rank' if missing == 1 else f'{missing} unavailable ranks')
    return named, counted

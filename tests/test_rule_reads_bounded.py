"""Rule reads do work once per distinct answer and say exactly what the longer way round says."""
import random

import pytest

from packages.domain import rule_lines as R
from .test_rule_check_segmentation import who
from .test_rule_lines_scale import L, made, random_line


# How lines relate -----------------------------------------------------------------------------------------------------

def pairwise_relations(policy, would=None):
    """Every line against every broader one, each with everything it could say."""
    rule = policy['definition']['rule']
    lines, entry, out = rule['lines'], R._entry(rule), {}
    tiers, spans, takes_over = [R.tier(line) for line in lines], R._spans(rule, lines, policy), R._strength_takes_over(policy, R._entry(rule))
    where = [(R._canonical_tree(line.get('where')), sorted(line.get('weekdays') or range(7)), line.get('start_time', '00:00'),
              line.get('end_time', '24:00')) for line in lines]
    for n, line in enumerate(lines):
        candidates, strictest = [], {}
        for k, other in enumerate(lines):
            shared = set(line['numbers']) & set(other['numbers'])
            if (tiers[k] >= tiers[n] or not R._meets(spans[k], spans[n]) or not shared
                    or would is not None and not would.get(line['id'], set()) & would.get(other['id'], set())):
                continue
            settings = all(R._group(rule, line, key, list(line['numbers'])) == R._group(rule, other, key, list(other['numbers'])) for key in shared)
            safety = any(R._slot(entry, key, rule, line, list(line['numbers']))['kind'] in R.NEVER_OVERRIDDEN for key in shared)
            reason = ('safety' if safety else 'where_differs' if where[n] != where[k] else 'settings_differ' if not settings else
                      'strength_differs' if not all(takes_over(key, k, n) for key in shared) else None)
            effective = {}
            for key in shared:
                values = [x['numbers'][key]['value'] for x in (line, other) if x['numbers'][key]['value'] is not None]
                own = line['numbers'][key]['value']
                effective[key] = own if own is not None else values[0] if values else None
                if reason is not None:
                    strictest.setdefault(key, []).extend(values)
            candidates.append(((reason is None, where[n] == where[k], settings, tiers[k], -k), k, reason, effective, shared))
        if not candidates:
            continue
        (_, same_where, *_), k, reason, effective, shared = max(candidates, key=lambda found: found[0])
        if reason is not None:
            effective.update({key: (min if key == 'max' else max)(values) for key, values in strictest.items() if values})
        out[line['id']] = {
            'line_id': lines[k]['id'], 'line_no': k + 1, 'overrides': reason is None, 'reason': reason, 'both_apply': reason is not None,
            'fix': {'strength_differs': 'match_strength', 'settings_differ': 'match_settings' if same_where else None}.get(reason),
            'default_settings': R._settings(rule, lines[k]), 'effective_numbers': effective,
            'default_severity': {key: lines[k]['numbers'][key].get('level', 'mandatory') for key in shared}}
    return out


@pytest.mark.parametrize('seed', range(200))
def test_relations_say_what_every_pair_says(seed):
    r = random.Random(seed)
    entry = r.choice(['duties_per_month', 'duties_per_week', 'rest_between_duties'])
    policy = made(entry, [random_line(r, i, entry) for i in range(r.randint(2, 14))])
    lines = policy['definition']['rule']['lines']
    would = {line['id']: set(r.sample('abcdef', r.randint(0, 4))) for line in lines}
    for reached in (None, would):
        whole = pairwise_relations(policy, reached)
        assert R.line_relations(policy, reached) == whole
        asked = {line['id'] for line in lines if r.random() < .5}
        assert R.line_relations(policy, reached, only=asked) == {line: found for line, found in whole.items() if line in asked}


def test_equal_tiers_are_never_paired_for_who_wins(monkeypatch):
    people = [{'conditions': [{'field': 'person_ids', 'values': [L(1000 + n)]}]} for n in range(200)]
    policy = made('duties_per_week', [{'id': L(n), 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}, **({'who': people[n]} if n else {})}
                                      for n in range(200)])
    pairs = []
    sweep = R._pairs
    monkeypatch.setattr(R, '_pairs', lambda *args: pairs.extend(found := sweep(*args)) or found)
    assert R.outranking_by_number(policy) == {(0, 'max'): list(range(1, 200))}
    assert len(pairs) == 199  # one broad line against each narrow one, not the 19,900 pairs of the rule

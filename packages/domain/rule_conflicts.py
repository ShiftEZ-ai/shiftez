"""Staffing lines no session can meet together: "at least 3" beside "at most 2", or disjoint minimums that together exceed
a maximum ("rank A at least 2 and rank B at least 2 need 4; at most 3").

A warning for the people who write rules: checks, precedence and schedules never read it. These lines never replace one
another, so all their numbers hold. Said once for each line or disjoint group that needs people, with every line that
allows fewer, and only when the lines themselves prove it: everyone the minimums count is counted by the maximum, any
grouped minimums share nobody, all of them meet on the same sessions, and all apply at the same moment of a real day.
What cannot be decided (pooled or conditional counts, ordered groups, count each, or groups that may overlap) is left unsaid.
"""
import json
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .conditions import absolute_values, conditions_match, effective_severity

DAY_FIELDS = frozenset({'date', 'date_set_ids'})
# Person fields of which a person holds at most one value on any day (plain named people only; never tags).
SINGLE_WHO_FIELDS = frozenset({'category_ids', 'person_ids'})
# How far ahead a day on which all lines apply is looked for: past every yearly date. Without dates in Where, one week.
HORIZON_DAYS = 731
NAMED_LINES = 6  # of one number in a sentence; the data names them all
MAXIMUM_OF = {'minimum_cover': 'maximum_participants', 'team_lead_requirement': 'team_lead_requirement'}
CLIQUE_SEARCH_BUDGET = 256
MAX_MULTI_PASSES = 64


def _choice(line):
    """(field, any/none/all, values) of a line that lists choices; None: another comparison."""
    values, op = absolute_values(line), {'is': 'any', 'is_not': 'none'}.get(line.get('op', 'any'), line.get('op', 'any'))
    if op not in ('any', 'none', 'all') or not values or line['field'] in DAY_FIELDS or line.get('count') == 'each':
        return None
    values = values if isinstance(values, list) else [values]
    return line['field'], op, frozenset(str(v).lower() if line['field'] == 'tags' else v for v in values)


def _parts(tree):
    """(the conditions that select a session, its day conditions), both required; None: they cannot be separated."""
    if not tree or not tree.get('conditions'):
        return [], []
    if tree.get('match', 'all') != 'all' and len(tree['conditions']) > 1:
        return None if _names_day(tree) else ([tree], [])
    days = [c for c in tree['conditions'] if c.get('field') in DAY_FIELDS]
    rest = [c for c in tree['conditions'] if c.get('field') not in DAY_FIELDS]
    return None if any(_names_day(c) for c in rest) else (rest, days)


def _names_day(tree):
    return tree.get('field') in DAY_FIELDS or any(_names_day(c) for c in tree.get('conditions') or ())


def _counts_each(tree):
    return bool(tree) and (tree.get('count') == 'each' or any(_counts_each(c) for c in tree.get('conditions') or ()))


def _minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:])


def _hours(line, day):
    """Minutes of this local day in the line's days and hours; a window past midnight belongs to the day it starts."""
    start, end = _minutes(line.get('start_time') or '00:00'), _minutes(line.get('end_time') or '24:00')
    weekdays = line.get('weekdays') or range(7)
    spans = [(start, end if start < end else 1440)] if day.weekday() in weekdays else []
    if start >= end and (day - timedelta(days=1)).weekday() in weekdays:
        spans.append((0, end))
    return spans


def _day(value):
    return date.fromisoformat(str(value)) if value else None


class _Rule:
    """One rule's lines with what each comparison needs, read once."""

    def __init__(self, policy, data, today):
        from .rule_lines import _entry, _settings, _slot, when
        # Its own top level: the evaluator keeps its caches there, and the caller's snapshot is only read.
        self.data, self.today, self.rule = {**data}, today, policy['definition']['rule']
        self.lines, self.memo, self.trees, self.proven = self.rule.get('lines') or [], {}, {}, {}
        self.tag_ids = frozenset(self.data.get('tag_ids') or ())
        self.who_group = [bool(line.get('_who_group')) for line in self.lines]
        self.disjoint_cache, self.day_memo = {}, {}
        entry = _entry(self.rule)
        self.slots = [{key: _slot(entry, key, self.rule, line, list(line['numbers'])) for key in line.get('numbers') or {}
                       if key in entry['numbers']} for line in self.lines]
        self.settings = [_settings(self.rule, line) for line in self.lines]
        self.parts = [_parts(line.get('where')) for line in self.lines]
        self.who = [self.one(line.get('who')) for line in self.lines]
        self.where = [parts and self.one({'match': 'all', 'conditions': parts[0]}) for parts in self.parts]
        rows = [when(self.rule, line) for line in self.lines]
        self.starts = [max(filter(None, (_day(start), _day(policy.get('starts_on')))), default=None) for start, _ in rows]
        self.ends = [min(filter(None, (_day(end), _day(policy.get('ends_on')))), default=None) for _, end in rows]
        self.time_sig = [json.dumps([self.parts[n] and self.parts[n][1], sorted(line.get('weekdays') or ()),
                                     line.get('start_time'), line.get('end_time'), self.starts[n], self.ends[n]],
                                    sort_keys=True, default=str) for n, line in enumerate(self.lines)]
        # Lines alike in all but their numbers: whether two lines meet is answered once for all of them.
        self.alike, self.met = [json.dumps([id(self.who[n]), self.parts[n] and id(self.where[n]), self.time_sig[n]],
                                           sort_keys=True, default=str) for n in range(len(self.lines))], {}

    def above(self, place):
        found, places = set(), self.data.get('locations') or {}
        while place and place not in found:
            found.add(place)
            place = (places.get(place) or {}).get('parent_id')
        return found

    def one(self, tree):
        """The same object for the same conditions, so in a rule of many lines each two are compared once. None: everything."""
        if not tree or not tree.get('conditions', True):
            return None
        if 'conditions' not in tree:
            return self.trees.setdefault(json.dumps(tree, sort_keys=True, default=str), tree)
        either, children = tree.get('match', 'all') == 'any', [self.one(child) for child in tree['conditions']]
        if either and None in children or not any(children):
            return None
        children = [child for child in children if child]
        return self.trees.setdefault((either, *map(id, children)), {'match': 'any' if either else 'all', 'conditions': children})

    def implies(self, left, right):
        """Whether whatever matches `left` surely matches `right` (False: not proven). Both come from `one`."""
        if left is right or right is None:
            return True
        if left is None:
            return False
        key = id(left), id(right)
        if key not in self.proven:
            self.proven[key] = self._implies(left, right)
        return self.proven[key]

    def _implies(self, left, right):
        if 'conditions' in right and right.get('match', 'all') == 'all':
            return all(self.implies(left, child) for child in right['conditions'])
        if 'conditions' in left and left.get('match', 'all') == 'any':
            return all(self.implies(child, right) for child in left['conditions'])
        if 'conditions' in right:
            return any(self.implies(left, child) for child in right['conditions']) or (
                'conditions' in left and any(self.implies(child, right) for child in left['conditions']))
        if 'conditions' in left:
            return any(self.implies(child, right) for child in left['conditions'])
        a, b = _choice(left), _choice(right)
        if a is None or b is None or a[0] != b[0]:
            return False
        (field, op, values), (_, other_op, others) = a, b
        if op == 'any' and other_op == 'any':
            return values <= others or field == 'location_ids' and all(self.above(place) & others for place in values)
        if op == 'any' and other_op == 'none':
            return field == 'assignment_type_ids' and not values & others  # a session has one duty type
        if op == 'any':
            return len(values) == 1 and others == values
        if op == 'none':
            return other_op == 'none' and others <= values
        return bool(values & others) if other_op == 'any' else other_op == 'all' and others <= values

    def disjoint_who(self, a, b):
        """Whether no person can match both line `a`'s who and line `b`'s who on the same day (False: not proven)."""
        left, right = self.who[a], self.who[b]
        if left is None or right is None or left is right:
            return False
        return self._disjoint(left, right, not (self.who_group[a] or self.who_group[b]))

    def _disjoint(self, left, right, allow_people):
        if left is None or right is None or left is right:
            return False
        x, y = (id(left), id(right)) if id(left) < id(right) else (id(right), id(left))
        key = x, y, allow_people
        if key not in self.disjoint_cache:
            self.disjoint_cache[key] = self._prove_disjoint(left, right, allow_people)
        return self.disjoint_cache[key]

    def _prove_disjoint(self, left, right, allow_people):
        if 'conditions' in left and left.get('match', 'all') == 'any':
            return all(self._disjoint(child, right, allow_people) for child in left['conditions'])
        if 'conditions' in right and right.get('match', 'all') == 'any':
            return all(self._disjoint(left, child, allow_people) for child in right['conditions'])
        if 'conditions' in left:
            return any(self._disjoint(child, right, allow_people) for child in left['conditions'])
        if 'conditions' in right:
            return any(self._disjoint(left, child, allow_people) for child in right['conditions'])
        a, b = _choice(left), _choice(right)
        if a is None or b is None or a[0] != b[0]:
            return False
        (field, op, values), (_, other_op, others) = a, b
        if op == 'any' and other_op == 'none':
            return values <= others
        if op == 'none' and other_op == 'any':
            return others <= values
        if op == 'all' and other_op == 'none' or op == 'none' and other_op == 'all':
            return bool(values & others)
        if field not in SINGLE_WHO_FIELDS:
            return False
        if field == 'person_ids' and (not allow_people or values & self.tag_ids or others & self.tag_ids):
            return False
        if op == 'any' and other_op == 'any':
            return values.isdisjoint(others)
        if op == 'all' and len(values) == 1 and (other_op == 'any' or other_op == 'all' and len(others) == 1):
            return values.isdisjoint(others)
        if other_op == 'all' and len(others) == 1 and op == 'any':
            return values.isdisjoint(others)
        return False

    def on_day(self, n, day):
        """Whether a duty dated this day meets the line's day conditions, by the evaluator every check uses; None: not known."""
        lines = self.parts[n][1]
        if not lines:
            return True
        sets = self.data.get('date_sets') or {}
        if any(line['field'] == 'date_set_ids' and not {*(absolute_values(line) or ())} <= sets.keys() for line in lines):
            return None  # the days of a set are not known here
        key = n, day
        if key not in self.memo:
            try:
                noon = datetime.combine(day, time(12), ZoneInfo(self.data['organisation']['timezone']))
                duty = {'id': '', 'start': noon.isoformat(), 'end': (noon + timedelta(hours=1)).isoformat(), 'service_ids': [],
                        'location_id': None, 'assignment_type_id': None, 'participants': []}
                self.memo[key] = conditions_match(self.data, {'match': 'all', 'conditions': lines}, None, duty, None, None)
            except (KeyError, TypeError, ValueError, OverflowError):
                self.memo[key] = None
        return self.memo[key]

    def bound(self, n, key):
        """A plain head count of one session: (kind, people), or None. A minimum or maximum must hold; a target is wished for."""
        slot, number = self.slots[n].get(key), (self.lines[n].get('numbers') or {}).get(key) or {}
        if slot is None or slot['kind'] not in {*MAXIMUM_OF, *MAXIMUM_OF.values()} or number.get('value') is None:
            return None
        if key != 'target' and effective_severity(slot['kind'], number.get('level'), advisory_slot=slot['advisory']) != 'mandatory' or (
                _counts_each(self.lines[n].get('who')) or _counts_each(self.lines[n].get('where'))):
            return None
        own = self.settings[n].get(slot['kind']) or {}
        if own.get('aggregation', 'assignment') != 'assignment' or own.get('count_scope', 'duty') != 'duty' or any(
                own.get(name) for name in ('when_person_ids', 'when_conditions', 'credit_conditions', 'selection_order')):
            return None
        return slot['kind'], number['value'] + (own.get('overflow_maximum') or 0 if key == 'max' else 0)

    def chosen(self, *at):
        """{field: [(any/none/all, values)]} of the plain choices these lines make of a session, all of them required."""
        out = {}
        for line in (line for n in at for line in self.parts[n][0]):
            if 'conditions' not in line and (choice := _choice(line)):
                out.setdefault(choice[0], []).append(choice[1:])
        return out

    def somewhere(self, *at):
        """False when these lines together ask for two duty types or two separate places at once: no session is there to staff."""
        chosen = self.chosen(*at)
        meets = lambda held, field: all(bool(held & values) == (op != 'none') for op, values in chosen[field])
        types, places = chosen.get('assignment_type_ids', ()), self.data.get('locations') or {}
        return (not types or any(meets({kind}, 'assignment_type_ids') for kind in [*set().union(*(v for _, v in types)), None])) and (
            not any(op == 'any' for op, _ in chosen.get('location_ids', ())) or not places
            or any(meets(self.above(place), 'location_ids') for place in places))

    def day_together(self, *at, unknown=False):
        """The first day from today on which a duty can be under all of these lines at the same moment; None: not proven.
        `unknown`: what a day counts as when a line's own days are not known here."""
        begins = max(filter(None, (*(self.starts[x] for x in at), self.today)))
        ahead = HORIZON_DAYS if any(self.parts[x][1] for x in at) else 8  # a week, and the night into it
        until = min(filter(None, (*(self.ends[x] for x in at), begins + timedelta(days=ahead))))
        for offset in range((until - begins).days):
            day = begins + timedelta(days=offset)
            spans = _hours(self.lines[at[0]], day)
            for x in at[1:]:
                if not spans:
                    break
                spans = [(max(a, c), min(b, d)) for a, b in spans for c, d in _hours(self.lines[x], day) if max(a, c) < min(b, d)]
            if spans and all(unknown if (held := self.on_day(x, day)) is None else held for x in at):
                return day
        return None

    def days_meet(self, *at, unknown=False):
        """Cached `day_together` keyed by distinct time signatures."""
        sigs = frozenset(self.time_sig[x] for x in at)
        key = unknown, sigs
        if key not in self.day_memo:
            seen, reps = set(), []
            for x in at:
                sig = self.time_sig[x]
                if sig not in seen:
                    seen.add(sig)
                    reps.append(x)
            self.day_memo[key] = self.day_together(*(reps if len(reps) >= 2 else (reps[0], reps[0])), unknown=unknown)
        return self.day_memo[key]

    def once(self, ask, k, n):
        key = ask.__name__, self.alike[k], self.alike[n]
        if key not in self.met:
            self.met[key] = ask(k, n)
        return self.met[key]

    def meet(self, k, n):
        """The first day on which a session of one line is a session of the other and everyone line k counts is counted by
        line n; None: not proven."""
        if None in (self.parts[k], self.parts[n]) or not self.implies(self.who[k], self.who[n]) or not (
                self.implies(self.where[k], self.where[n]) or self.implies(self.where[n], self.where[k])):
            return None
        return self.day_together(k, n) if self.somewhere(k) and self.somewhere(n) else None

    def may_meet(self, k, n):
        """Not proven to meet, yet a session could be under both lines (a clinic beside a duty type). Sessions of two
        clinics at once are not looked for."""
        if not self.implies(self.who[k], self.who[n]):
            return False
        if None in (self.parts[k], self.parts[n]):
            return True
        clinics = [values for op, values in self.chosen(k, n).get('service_ids', ()) if op == 'any']
        return (not clinics or bool(frozenset.intersection(*clinics))) and self.somewhere(k, n) and (
            self.day_together(k, n, unknown=True) is not None)

    def can_meet(self, k, n):
        """Whether line k may meet line n, reusing an already-proven `meet` answer without re-checking days."""
        if self.met.get(('meet', self.alike[k], self.alike[n])) is not None:
            return True
        return self.once(self.may_meet, k, n)

    def may_meet_group(self, *at):
        """Whether a session could fall under all of these lines at the same moment (sessions of two clinics are not looked for)."""
        if any(self.parts[x] is None for x in at):
            return True
        clinics = [values for op, values in self.chosen(*at).get('service_ids', ()) if op == 'any']
        return (not clinics or bool(frozenset.intersection(*clinics))) and self.somewhere(*at) and (
            self.days_meet(*at, unknown=True) is not None)


def _best_clique(rule, pool, rep_n, *, forced=None, must_hit=None, threshold=0):
    """Maximum-weight pairwise-disjoint, jointly-simultaneous subset of `pool` (`[(k, key, need), ...]`) with `rep_n`."""
    size = len(pool)
    compat = [set() for _ in range(size)]
    for i in range(size):
        ki = pool[i][0]
        for j in range(i + 1, size):
            kj = pool[j][0]
            if rule.disjoint_who(ki, kj) and rule.days_meet(ki, kj, rep_n) is not None:
                compat[i].add(j)
                compat[j].add(i)
    rep_sig = rule.time_sig[rep_n]

    def fits_time(idx, chosen_lines, active_sigs):
        sig = rule.time_sig[pool[idx][0]]
        return sig in active_sigs or rule.days_meet(*chosen_lines, pool[idx][0], rep_n) is not None

    best = [0, ()]
    steps = [0]

    def search(chosen, chosen_lines, chosen_sum, active_sigs, candidates, hit_anchor):
        # Singleton peeling: any candidate compatible with every other remaining candidate and not restricting time
        # is guaranteed to belong to the optimal extension of `chosen`.
        while candidates:
            rem_sigs = {rule.time_sig[pool[u][0]] for u in candidates}
            peeled = None
            for idx, v in enumerate(candidates):
                if all(u in compat[v] for u in candidates if u != v):
                    sig = rule.time_sig[pool[v][0]]
                    if sig in active_sigs or (len(rem_sigs) == 1 and fits_time(v, chosen_lines, active_sigs)):
                        peeled = idx
                        break
            if peeled is None:
                break
            v = candidates[peeled]
            chosen = [*chosen, v]
            chosen_lines = [*chosen_lines, pool[v][0]]
            chosen_sum += pool[v][2]
            active_sigs = active_sigs | {rule.time_sig[pool[v][0]]}
            if must_hit is not None and v in must_hit:
                hit_anchor = True
            candidates = candidates[:peeled] + candidates[peeled + 1:]

        if len(chosen) >= 2 and chosen_sum > best[0] and (must_hit is None or hit_anchor):
            best[0], best[1] = chosen_sum, tuple(chosen)
        if not candidates or chosen_sum + sum(pool[u][2] for u in candidates) <= max(best[0], threshold):
            return
        if must_hit is not None and not hit_anchor and not any(u in must_hit for u in candidates):
            return
        if steps[0] >= CLIQUE_SEARCH_BUDGET:
            return
        steps[0] += 1
        v, rest = candidates[0], candidates[1:]
        if fits_time(v, chosen_lines, active_sigs):
            next_cands = [u for u in rest if u in compat[v]]
            search([*chosen, v], [*chosen_lines, pool[v][0]], chosen_sum + pool[v][2],
                   active_sigs | {rule.time_sig[pool[v][0]]}, next_cands,
                   hit_anchor or (must_hit is not None and v in must_hit))
        search(chosen, chosen_lines, chosen_sum, active_sigs, rest, hit_anchor)

    order = sorted(range(size), key=lambda i: (-pool[i][2], pool[i][0]))
    if forced is None:
        search([], [], 0, {rep_sig}, order, False)
    else:
        cands = [i for i in order if i != forced and i in compat[forced]]
        search([forced], [pool[forced][0]], pool[forced][2], {rep_sig, rule.time_sig[pool[forced][0]]},
               cands, must_hit is not None and forced in must_hit)
    return [pool[i] for i in best[1]] if best[0] > threshold else None


def _multi_groups(rule, on, limits):
    """Find groups of 2+ pairwise-disjoint minimums/targets that together exceed a maximum on the same sessions/days.
    Returns {((k, key, need), ...): [(limit, n, day), ...]}."""
    min_entries, all_entries = [], []
    has_target = False
    for k in on:
        if rule.who[k] is None or rule.parts[k] is None:
            continue
        min_b, tgt_b = rule.bound(k, 'min'), rule.bound(k, 'target')
        if min_b and min_b[1] > 0:
            min_entries.append((k, 'min', min_b[0], min_b[1]))
        if tgt_b and tgt_b[1] > 0 and (min_b is None or tgt_b[1] > min_b[1]):
            all_entries.append((k, 'target', tgt_b[0], tgt_b[1]))
            has_target = True
        elif min_b and min_b[1] > 0:
            all_entries.append((k, 'min', min_b[0], min_b[1]))
    # Fast skip: if fewer than 2 distinct `who` conditions exist, no two lines can be disjoint.
    if len({id(rule.who[k]) for k, *_ in all_entries}) < 2:
        return {}

    # Group maximums by (max_kind, alike) so identical maximum scopes share clique search.
    buckets = {}
    for limit, n, max_kind in limits:
        buckets.setdefault((max_kind, rule.alike[n]), []).append((limit, n))

    found_mandatory = {}
    found_all = {}

    def run_pass(entries, target_only, dest):
        for (max_kind, _), bucket_limits in buckets.items():
            min_limit, rep_n = bucket_limits[0]
            cands = [(k, key, need) for k, key, kind, need in entries
                     if MAXIMUM_OF.get(kind) == max_kind and rule.once(rule.meet, k, rep_n) is not None]
            if len(cands) < 2 or len({id(rule.who[k]) for k, _, _ in cands}) < 2:
                continue
            rep_where = rule.where[rep_n]
            anchors = [(rep_where, False)]
            seen_where = {id(rep_where)}
            for k, _, _ in cands:
                wk = rule.where[k]
                if id(wk) not in seen_where and not rule.implies(rep_where, wk):
                    seen_where.add(id(wk))
                    anchors.append((wk, True))
            cliques = []
            seen_cliques = set()
            for anchor_where, strict in anchors:
                raw = [c for c in cands if rule.implies(anchor_where, rule.where[c[0]])]
                if len(raw) < 2:
                    continue
                # Deduplicate identical (who, time_sig[, is_anchor]) keeping the strongest need.
                by_key = {}
                for item in raw:
                    k, key, need = item
                    dedup = (id(rule.who[k]), rule.time_sig[k], rule.where[k] is anchor_where) if strict else (id(rule.who[k]), rule.time_sig[k])
                    prev = by_key.get(dedup)
                    if prev is None or (need, key == 'min', -k) > (prev[2], prev[1] == 'min', -prev[0]):
                        by_key[dedup] = item
                pool = sorted(by_key.values(), key=lambda x: x[0])
                if len(pool) < 2 or len({id(rule.who[k]) for k, _, _ in pool}) < 2:
                    continue
                must_hit = {i for i, (k, _, _) in enumerate(pool) if rule.where[k] is anchor_where} if strict else None
                if strict and not must_hit:
                    continue
                covered = set()
                best = _best_clique(rule, pool, rep_n, must_hit=must_hit, threshold=min_limit)
                if not best:
                    continue
                sig = tuple(sorted(best, key=lambda x: x[0]))
                if sig not in seen_cliques:
                    seen_cliques.add(sig)
                    cliques.append(sig)
                covered.update(x[0] for x in best)
                passes = 0
                for idx in sorted(range(len(pool)), key=lambda i: (-pool[i][2], pool[i][0])):
                    if pool[idx][0] in covered:
                        continue
                    if passes >= MAX_MULTI_PASSES:
                        break
                    passes += 1
                    alt = _best_clique(rule, pool, rep_n, forced=idx, must_hit=must_hit, threshold=min_limit)
                    if alt:
                        sig = tuple(sorted(alt, key=lambda x: x[0]))
                        if sig not in seen_cliques:
                            seen_cliques.add(sig)
                            cliques.append(sig)
                        covered.update(x[0] for x in alt)
            for sig in cliques:
                if target_only and not any(key == 'target' for _, key, _ in sig):
                    continue
                total = sum(need for _, _, need in sig)
                mins_set = {k for k, _, _ in sig}
                day = rule.days_meet(*mins_set, rep_n)
                if day is None:
                    continue
                for limit, n in bucket_limits:
                    if limit < total and n not in mins_set:
                        dest.setdefault(sig, []).append((limit, n, day))

    run_pass(min_entries, False, found_mandatory)
    if has_target:
        run_pass(all_entries, True, found_all)
        # Drop target-pass hits for a maximum if those lines' mandatory minimums already exceed it.
        mandatory_by_max = {}
        for sig, hits in found_mandatory.items():
            line_set = frozenset(k for k, _, _ in sig)
            for _, n, _ in hits:
                mandatory_by_max.setdefault(n, []).append(line_set)
        for sig, hits in found_all.items():
            line_set = frozenset(k for k, _, _ in sig)
            kept = [h for h in hits if not any(m <= line_set for m in mandatory_by_max.get(h[1], ()))]
            if kept:
                found_mandatory[sig] = kept
    return found_mandatory


def _exceeds_cap(rule, pool, u, cap, must_hit=None):
    """Whether any pairwise-disjoint, jointly may-meet subset of `pool` (`[(m, need), ...]`) exceeds `cap` with `u`
    (and intersects `must_hit` when given). Fail-closed if the search budget is exhausted."""
    if not pool or (must_hit is not None and not must_hit):
        return False
    for i, (_, need) in enumerate(pool):
        if need > cap and (must_hit is None or i in must_hit):
            return True
    by_who = {}
    for m, need in pool:
        w = id(rule.who[m])
        if need > by_who.get(w, 0):
            by_who[w] = need
    if len(by_who) < 2 or sum(by_who.values()) <= cap:
        return False
    kept_idx = [i for i, (m, _) in enumerate(pool) if rule.who[m] is not None]
    if len(kept_idx) < 2:
        return False
    if must_hit is not None:
        must_hit = {new_i for new_i, old_i in enumerate(kept_idx) if old_i in must_hit}
        if not must_hit:
            return False
    sub = [pool[i] for i in kept_idx]
    if must_hit is not None:
        viable = set()
        for h in must_hit:
            mh, nh = sub[h]
            rem_who = {}
            for j, (mj, nj) in enumerate(sub):
                if j != h and rule.disjoint_who(mh, mj):
                    wj = id(rule.who[mj])
                    if nj > rem_who.get(wj, 0):
                        rem_who[wj] = nj
            if nh + sum(rem_who.values()) > cap:
                viable.add(h)
        if not viable:
            return False
        # Keep only viable anchors and lines disjoint from at least one viable anchor.
        keep = [i for i, (m, _) in enumerate(sub)
                if i in viable or any(rule.disjoint_who(sub[h][0], m) for h in viable)]
        if len(keep) < 2:
            return False
        must_hit = {new_i for new_i, old_i in enumerate(keep) if old_i in viable}
        sub = [sub[i] for i in keep]

    size = len(sub)
    compat = [set() for _ in range(size)]
    for i in range(size):
        mi = sub[i][0]
        for j in range(i + 1, size):
            mj = sub[j][0]
            if rule.disjoint_who(mi, mj) and rule.may_meet_group(mi, mj, u):
                compat[i].add(j)
                compat[j].add(i)

    def scope_sig(m):
        return None if rule.parts[m] is None else (id(rule.where[m]), rule.time_sig[m])

    u_sig = scope_sig(u)
    sub_sigs = [scope_sig(m) for m, _ in sub]
    sub_whos = [id(rule.who[m]) for m, _ in sub]

    def fits_scope(idx, chosen_lines, active_sigs):
        if not chosen_lines:
            return True
        sig = sub_sigs[idx]
        if sig is None or sig in active_sigs:
            return True
        return rule.may_meet_group(*chosen_lines, sub[idx][0], u)

    def upper_bound(candidates):
        best_by_who = {}
        for idx in candidates:
            w, need = sub_whos[idx], sub[idx][1]
            if need > best_by_who.get(w, 0):
                best_by_who[w] = need
        return sum(best_by_who.values())

    found = [False]
    aborted = [False]
    steps = [0]

    def search(chosen_lines, chosen_sum, active_sigs, candidates, hit_anchor):
        if found[0] or aborted[0]:
            return
        while candidates:
            rem_sigs = {sub_sigs[v] for v in candidates}
            peeled = None
            for pos, v in enumerate(candidates):
                sig = sub_sigs[v]
                if sig is not None and all(w in compat[v] for w in candidates if w != v):
                    if sig in active_sigs or (len(rem_sigs) == 1 and fits_scope(v, chosen_lines, active_sigs)):
                        peeled = pos
                        break
            if peeled is None:
                break
            v = candidates[peeled]
            chosen_lines = [*chosen_lines, sub[v][0]]
            chosen_sum += sub[v][1]
            active_sigs = active_sigs | {sub_sigs[v]}
            if must_hit is not None and v in must_hit:
                hit_anchor = True
            candidates = candidates[:peeled] + candidates[peeled + 1:]

        if len(chosen_lines) >= 2 and chosen_sum > cap and (must_hit is None or hit_anchor):
            found[0] = True
            return
        if not candidates or chosen_sum + upper_bound(candidates) <= cap:
            return
        if must_hit is not None and not hit_anchor and not any(v in must_hit for v in candidates):
            return
        if steps[0] >= CLIQUE_SEARCH_BUDGET:
            aborted[0] = True
            return
        steps[0] += 1
        v, rest = candidates[0], candidates[1:]
        if fits_scope(v, chosen_lines, active_sigs):
            next_cands = [w for w in rest if w in compat[v]]
            next_sigs = active_sigs if sub_sigs[v] is None else (active_sigs | {sub_sigs[v]})
            search([*chosen_lines, sub[v][0]], chosen_sum + sub[v][1], next_sigs,
                   next_cands, hit_anchor or (must_hit is not None and v in must_hit))
            if found[0] or aborted[0]:
                return
        search(chosen_lines, chosen_sum, active_sigs, rest, hit_anchor)

    order = sorted(range(size), key=lambda i: (0 if (must_hit is not None and i in must_hit) else 1, -sub[i][1], sub[i][0]))
    init_sigs = set() if u_sig is None else {u_sig}
    search([], 0, init_sigs, order, False)
    return found[0] or aborted[0]


def _choices(rule, items, others, limits, kept, line_needs, max_buckets, cands_for_bucket):
    """The numbers that settle it: raise every maximum in the way, or lower one line that needs people. Each is offered
    only when nothing in the rule is left that may stand in the way of any involved line (neither pairwise nor via any
    disjoint minimum group on any maximum). Never "no maximum" or "no minimum": these lines all apply, so a number left
    out of one would hide the conflict and change nothing. A line cannot ask for nobody, so it is not lowered to 0 (nor
    a target below its line's own minimum)."""
    named, lowest = {n for _, n in others}, others[0][0]
    mins = {k for k, _, _ in items}
    total = sum(need for _, _, need in items)
    max_kind = MAXIMUM_OF[rule.slots[items[0][0]][items[0][1]]['kind']]
    base_limits = {u: limit for limit, u, kind in limits if kind == max_kind}
    base_needs = {k: max(min_v, tgt_v) for k, (mk, min_v, tgt_v) in line_needs.items() if mk == max_kind}

    def choice_is_safe(eff_limits, eff_needs, lowered_key=None):
        # Fast path: reject if any already-proven conflict touching `mins | named` still exceeds its effective maximum.
        for other_items, other_hits in kept:
            other_mins = {m for m, _, _ in other_items}
            touches_mins = bool(other_mins & mins)
            if not touches_mins and not any(u in named for _, u, _ in other_hits):
                continue
            other_total = sum(
                lowered_key[2] if (lowered_key and m == lowered_key[0] and m_key == lowered_key[1]) else m_need
                for m, m_key, m_need in other_items
            )
            for _, u, _ in other_hits:
                if (touches_mins or u in named) and u in eff_limits and other_total > eff_limits[u]:
                    return False

        # Full check across every maximum bucket: neither `named` maximums nor any other maximum meeting `mins` may remain
        # exceeded by any single line or pairwise-disjoint group under `may_meet`.
        for (kind, alike_u), bucket in max_buckets.items():
            if kind != max_kind:
                continue
            in_named = [u for _, u in bucket if u in named]
            not_named = [u for _, u in bucket if u not in named]
            cands = cands_for_bucket(max_kind, alike_u, bucket[0][1])
            if not cands:
                continue

            def check_group(group, must_hit_lines):
                if not group:
                    return True
                if must_hit_lines is not None and not any(m in must_hit_lines for m in cands):
                    return True
                reps = group[:2] if group[0] in line_needs else group[:1]
                for u in reps:
                    cap = eff_limits[u]
                    by_alike = {}
                    for m in cands:
                        if m == u:
                            continue
                        need = eff_needs.get(m, 0)
                        if need <= 0:
                            continue
                        is_anchor = must_hit_lines is not None and m in must_hit_lines
                        key = (rule.alike[m], is_anchor)
                        prev = by_alike.get(key)
                        if prev is None or need > prev[1]:
                            by_alike[key] = (m, need)
                    pool = list(by_alike.values())
                    must_hit = ({i for i, (m, _) in enumerate(pool) if m in must_hit_lines}
                                if must_hit_lines is not None else None)
                    if _exceeds_cap(rule, pool, u, cap, must_hit=must_hit):
                        return False
                return True

            if not check_group(in_named, None):
                return False
            if not check_group(not_named, mins):
                return False
        return True

    def changed(at, number, by):
        numbers = rule.lines[at]['numbers']
        was = numbers[number]['value']
        return {'line': at, 'number': number, 'from': was, 'to': was + by, 'numbers': {**numbers, number: {**numbers[number], 'value': was + by}}}

    out = []
    raised_limits = {**base_limits, **{n: total for _, n in others}}
    if choice_is_safe(raised_limits, base_needs):
        out.append({'kind': 'raise', 'lines': [changed(n, 'max', total - limit) for n, limit in sorted((n, limit) for limit, n in others)]})
    excess = total - lowest
    for k, key, need in items:
        to = need - excess
        _, min_v, tgt_v = line_needs[k]
        floor = max(1, min_v) if key == 'target' else 1
        if to < floor:
            continue
        new_k_need = max(to, tgt_v) if key == 'min' else max(min_v, to)
        lowered_needs = {**base_needs, k: new_k_need}
        if choice_is_safe(base_limits, lowered_needs, lowered_key=(k, key, to)):
            out.append({'kind': 'lower', 'lines': [changed(k, key, -excess)]})
    return out


def _needs(items, numbers):
    """"line 1 at least 3" or "line 1 at least 2 and line 2 at least 2 need 4"."""
    if len(items) == 1:
        k, key, value = items[0]
        return f"line {numbers[k]} {'at least' if key == 'min' else 'prefers'} {value:g}"
    parts = [f"line {numbers[k]} {'at least' if key == 'min' else 'prefers'} {value:g}" for k, key, value in items[:NAMED_LINES]]
    if len(items) > NAMED_LINES:
        parts.append(f'{len(items) - NAMED_LINES} more')
    total = sum(value for _, _, value in items)
    return f"{', '.join(parts[:-1])} and {parts[-1]} need {total:g}"


def _at_most(others, numbers):
    """"lines 12, 40 at most 2, line 41 at most 3": each number once, with its lines."""
    by = {}
    for limit, n in others:
        by.setdefault(limit, []).append(numbers[n])
    return ', '.join(f"line{'s' if len(at) > 1 else ''} {', '.join(map(str, at[:NAMED_LINES]))}"
                     + (f' and {len(at) - NAMED_LINES} more' if len(at) > NAMED_LINES else '') + f' at most {limit:g}'
                     for limit, at in by.items())


def cannot_be_met(policy, data, today, numbers=None):
    """[{line, number, need, [needs], others: [{line, limit}], first_day, later, message, choices}] in line order: each
    line or disjoint group that needs people (its `number`: min or target) once, with every line that allows fewer, the
    strictest first. A choice carries all the lines it changes: [{line, number, from, to, numbers}]. `later`: a line has
    yet to begin, so it is so only from `first_day` on, and the message says that day. `numbers`: how the message numbers
    the lines (None: 1, 2, 3 …). Reads only: `data` holds the time zone, places, date sets and tags."""
    from .rule_lines import _entry
    rule, places = policy['definition']['rule'], data.get('locations') or {}
    kinds = {slot['kind'] for slots in (_entry(rule) or {'numbers': {}})['numbers'].values() for slot in slots}
    if not rule.get('on', True) or not kinds & {*MAXIMUM_OF.values()}:
        return []
    text = json.dumps(rule, sort_keys=True, default=str)
    tags = data.get('tags') or {}
    known = {'organisation': data.get('organisation') or {}, 'locations': {ident: {'parent_id': place.get('parent_id')} for ident, place in places.items()},
             'date_sets': data.get('date_sets') if 'date_set_ids' in text else None,
             'tag_ids': sorted(ident for ident in tags if ident in text) if 'person_ids' in text and tags else None}
    starts = _day(policy.get('starts_on'))  # one that is past is the same as none
    return json.loads(_answer(text, json.dumps([policy.get('department_id'), starts if starts and starts > today else None, policy.get('ends_on'), today, known, numbers],
                                               sort_keys=True, default=str)))


@lru_cache(maxsize=64)
def _answer(text, rest):
    """The answer to everything it depends on: the check, Needs attention and the explained view of one rule share it."""
    _, starts, ends, today, data, numbers = json.loads(rest)  # the department owns the answer (tenancy.py)
    rule, out = _Rule({'definition': {'rule': json.loads(text)}, 'starts_on': starts, 'ends_on': ends}, data, _day(today)), []
    numbers = numbers or [n + 1 for n in range(len(rule.lines))]
    on = [n for n in range(len(rule.lines)) if rule.ends[n] is None or rule.ends[n] > rule.today]
    limits = sorted((most[1], n, most[0]) for n in on if (most := rule.bound(n, 'max')))
    if not limits:
        return json.dumps(out)

    # Per-line positive min/target needs and maximum buckets for choice-soundness verification.
    line_needs = {}
    needs_by_kind_alike = {}
    for k in on:
        min_b, tgt_b = rule.bound(k, 'min'), rule.bound(k, 'target')
        min_v = min_b[1] if min_b and min_b[1] > 0 else 0
        tgt_v = tgt_b[1] if tgt_b and tgt_b[1] > 0 else 0
        if min_v or tgt_v:
            mk = MAXIMUM_OF[(min_b or tgt_b)[0]]
            line_needs[k] = (mk, min_v, tgt_v)
            needs_by_kind_alike.setdefault(mk, {}).setdefault(rule.alike[k], []).append(k)

    max_buckets = {}
    for limit, u, kind in limits:
        max_buckets.setdefault((kind, rule.alike[u]), []).append((limit, u))

    bucket_cands_cache = {}

    def cands_for_bucket(mk, alike_u, rep_u):
        key = (mk, alike_u)
        if key not in bucket_cands_cache:
            cands = []
            for ks in needs_by_kind_alike.get(mk, {}).values():
                rep_m = ks[0]
                if rule.implies(rule.who[rep_m], rule.who[rep_u]) and rule.can_meet(rep_m, rep_u):
                    cands.extend(ks)
            bucket_cands_cache[key] = cands
        return bucket_cands_cache[key]

    # 1. Pairwise conflicts (one minimum/target line vs maximums).
    raw_entries = []
    for k in on:
        for key in ('min', 'target'):
            least = rule.bound(k, key)
            found = [(limit, n, day) for limit, n, kind in limits if limit < least[1] and n != k
                     and MAXIMUM_OF.get(least[0]) == kind and (day := rule.once(rule.meet, k, n))] if least else []
            if found:
                raw_entries.append((((k, key, least[1]),), found))
                break

    # 2. Multi-minimum conflicts (2+ pairwise-disjoint minimums/targets vs maximums).
    multi = _multi_groups(rule, on, limits)
    # Deduplicate hits per group and sort maximums strictly (limit, n).
    multi_entries = []
    for sig, hits in multi.items():
        by_max = {}
        for limit, n, day in hits:
            prev = by_max.get(n)
            if prev is None or day < prev[2]:
                by_max[n] = (limit, n, day)
        multi_entries.append((sig, sorted(by_max.values(), key=lambda x: (x[0], x[1]))))

    # Drop any pairwise or smaller-group hit already subsumed by a same-or-earlier larger disjoint group on that maximum.
    def is_later(items, hit):
        _, n, _ = hit
        return any((rule.starts[x] or rule.today) > rule.today for x in (*(k for k, _, _ in items), n))

    all_raw = [*raw_entries, *multi_entries]
    kept = []
    for items, hits in all_raw:
        item_set = frozenset(items)
        remaining = []
        for hit in hits:
            hit_later = is_later(items, hit)
            subsumed = any(
                item_set < frozenset(other_items)
                and any(oh[1] == hit[1] and (not is_later(other_items, oh) or hit_later) for oh in other_hits)
                for other_items, other_hits in multi_entries
            )
            if not subsumed:
                remaining.append(hit)
        if remaining:
            kept.append((items, remaining))

    kept.sort(key=lambda pair: (pair[0][0][0], len(pair[0]), tuple(k for k, _, _ in pair[0])))
    for items, found in kept:
        others = [(limit, n) for limit, n, _ in found]
        total = sum(need for _, _, need in items)
        first = min(day for *_, day in found)
        later = all(is_later(items, hit) for hit in found)
        since = f' from {first.day} {first:%b %Y}' if later else ''
        entry = {
            'line': items[0][0], 'number': items[0][1], 'need': total,
            **({'needs': [{'line': k, 'number': key, 'need': need} for k, key, need in items]} if len(items) > 1 else {}),
            'others': [{'line': n, 'limit': limit} for limit, n in others],
            'first_day': first.isoformat(), 'later': later,
            'message': f'Cannot be met{since}: {_needs(items, numbers)}; {_at_most(others, numbers)}',
            'choices': _choices(rule, items, others, limits, kept, line_needs, max_buckets, cands_for_bucket),
        }
        out.append(entry)
    return json.dumps(out)


def session_meets(policy, pair, data, shift):
    """Whether all of these lines hold for this session at the same moment, whoever works it."""
    from .rule_lines import scope_of, when
    from .time import aware, local_midnight
    from .validation import scope_intervals, session_matches, session_scope
    rule, zone, spans = policy['definition']['rule'], data['organisation']['timezone'], []
    for line in (rule['lines'][n] for n in pair):
        scope, dates = session_scope(scope_of(line)), when(rule, line)
        if not session_matches(data, scope, shift):
            return False
        a, b = aware(shift['start']), aware(shift['end'])
        for start in filter(None, (_day(dates[0]), _day(policy.get('starts_on')))):
            a = max(a, local_midnight(start, zone))
        for end in filter(None, (_day(dates[1]), _day(policy.get('ends_on')))):
            b = min(b, local_midnight(end, zone))
        spans.append(scope_intervals(data, scope, None, a, b) if a < b else [])
    shared = spans[0]
    for more in spans[1:]:
        shared = [(max(a, c), min(b, d)) for a, b in shared for c, d in more if max(a, c) < min(b, d)]
        if not shared:
            return False
    return bool(shared)

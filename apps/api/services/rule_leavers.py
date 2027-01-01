"""Who leaves, or joins, a mandatory line when a proposed version of a rule takes the place of the rules in force."""
import json
import logging
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from packages.contracts import schemas as s
from packages.domain.conditions import (SCOPE_CONTEXT_BUDGET, ScopeContextLimit, change_points, choice_scopes, has_session_lines,
                                        scope_has_duty_witness, scope_segments)
from packages.domain.rule_lines import _earlier, _entry, _group, _later, bound_policies, expand, when
from packages.domain.time import local_midnight
from packages.domain.validation import index_person_rows, named_people, person_active_end, person_rows

# Judged at each duty by itself: lines for some of the days, or for wider places, add up to the same protection. Every other
# kind counts over days, where two counts are not one.
AT_EACH_DUTY = frozenset({'restriction', 'min_rest', 'forbidden_transition', 'supervision_limit', 'minimum_cover', 'maximum_participants',
                          'team_lead_requirement', 'handover_overlap', 'travel_buffer', 'absence_closure'})
# What holds afterwards, worst first: nothing, only a wish, the line on fewer days, hours or places, or a weaker mandatory number.
AFTER = ('nothing', 'wish', 'partly', 'weaker')
HORIZON = timedelta(days=366)
# In a scope: whom it holds for hangs on the other lines of its rule or on each choice, so the same words are not yet the same people.
NOT_BY_ITSELF = ('"each"', '"outranked_by"', '"inherited_level"', '"overridden_by"', '"own_line_of"', '"count_bucket"')
log = logging.getLogger(__name__)


def _numbers(row):
    """[number]: every number the lines of a rule set, as the checks read it: strength, scope and dates, after the more
    specific lines took theirs."""
    rule, out = row['definition']['rule'], []
    lines = rule.get('lines') or []
    for copy in expand(row):
        line, template, definition = lines[copy['template_line']['line']], copy['template_line'], copy['definition']
        ordered = definition['rule'].get('aim') == s.RANKED_TURNS  # a strict order, whatever strength it is stored with
        if definition['severity'] != 'mandatory' and definition['strength'] == 'off':
            continue
        start, end = copy.get('starts_on'), copy.get('ends_on')
        if definition['rule']['kind'] == 'block_quota':
            start, end = _later(start, definition['rule'].get('starts_on')), _earlier(end, definition['rule'].get('ends_on'))
        for key in template['slot'].split('+'):
            _, place, days, first, last, kind, counts = json.loads(_group(rule, line, key, list(line['numbers'])))
            out.append({'line': template['id'], 'key': key, 'value': line['numbers'][key].get('value'), 'kind': kind,
                        'measure': json.dumps([key, kind, counts], sort_keys=True), 'place': place, 'days': frozenset(days), 'hours': (first, last),
                        'must': definition['severity'] == 'mandatory' and not ordered, 'scope': definition['scope'], 'starts_on': start,
                        'ends_on': end, 'level': 'mandatory' if definition['severity'] == 'mandatory' else definition['strength']})
    return out


def _measured(rows):
    """{measure: what its lines say}: a measure whose lines read the same on both sides loses and gains nobody."""
    out = {}
    for row in rows:
        rule = row['definition']['rule']
        if not rule.get('on', True):
            continue
        for line in rule.get('lines') or []:
            keys = [key for key in line.get('numbers') or {} if key in _entry(rule)['numbers']]
            for key in keys:
                _, *_, kind, counts = json.loads(_group(rule, line, key, keys))
                out.setdefault(json.dumps([key, kind, counts], sort_keys=True), []).append(json.dumps(
                    [line['id'], *when(rule, line), row.get('starts_on'), row.get('ends_on'),
                     {k: v for k, v in line.items() if k not in ('note', 'settings')}], sort_keys=True, default=str))
    return {measure: sorted(found) for measure, found in out.items()}


def _same_rule(before, after, today):
    """Whether the proposal says what the one rule in force says from today on, but for its notes and line ids. Any other difference,
    also of the rule's own dates, settings or a line's date, is compared in full; so is a rule counted over a block, which its own
    start can change, and a strength for each choice. A rule that cannot be read raises here as it does there."""
    def said(rule):
        lines = [json.dumps({k: v for k, v in line.items() if k not in ('id', 'note')}, sort_keys=True, default=str) for line in rule.get('lines') or []]
        return json.dumps({**rule, 'on': rule.get('on', True), 'lines': sorted(lines)}, sort_keys=True, default=str)
    if len(before) != 1 or before[0]['definition'].get('workspace_id') != after['definition'].get('workspace_id'):
        return False
    [old], rule = before, after['definition']['rule']
    if (str(old.get('starts_on') or today) > str(today) or str(old.get('ends_on') or '') != str(after.get('ends_on') or '')
            or (text := said(rule)) != said(old['definition']['rule']) or 'block_quota' in text or 'each' in text):
        return False
    return not any(copy['kind'] == 'block_quota' for copy in expand(after))


def _all_kept(before, after, measures, today):
    """Whether every mandatory number of these measures stands on the other side word for word, from today on: then nobody leaves or
    joins one, and no person has to be read. False where the lines alone cannot tell. The rows are read with their tags (`_tagged`): a
    person's own line comes before a tag's, though both name people."""
    for row in (*before, after):
        rule = row['definition']['rule']
        if (rule['id'] == 'fair_share' or '"each"' in json.dumps(rule, default=str)
                or any(line.get('source_bindings') for line in rule.get('lines') or [])):
            return False
    def dates(number):
        return _later(number['starts_on'] and str(number['starts_on']), str(today)), number['ends_on'] and str(number['ends_on'])
    was, will = [number for row in before for number in _numbers(row)], _numbers(after)
    return all(any(_twin(number, other) and dates(number) == dates(other) for other in theirs)
               for mine, theirs in ((was, will), (will, was)) for number in mine if number['must'] and number['measure'] in measures)


def _twin(old, new):
    """Whether `new` is the mandatory number `old` for the same people, as far as that is plain. Their dates are not compared here."""
    from .rule_catalogue import _reach_scope_needs_duty_witness
    if not new['must'] or any(old[field] != new[field] for field in ('line', 'key', 'value', 'measure', 'place', 'days', 'hours', 'scope')):
        return False
    text = json.dumps(old['scope'], default=str)
    return not any(word in text for word in NOT_BY_ITSELF) and not _reach_scope_needs_duty_witness(old['scope'])


def _within(place, wider):
    """Whether every duty of `place` is one of `wider`, as far as that is plain: anywhere, the same, or a longer list of the same field."""
    if not wider or place == wider:
        return True
    def lists(tree):
        plain = {}
        for item in tree[1] if tree[0] == 'all' and len(tree) == 2 else [None]:
            if item is None or len(item) != 3 or item[1] != 'any' or not item[2] or item[0] in plain:
                return None
            plain[item[0]] = set(item[2])
        return plain
    mine, theirs = lists(place) if place else None, lists(wider)
    return mine is not None and theirs is not None and all(field in mine and mine[field] <= values for field, values in theirs.items())


def _replaces(old, news):
    """Whether these numbers together hold everywhere and whenever `old` did."""
    each = old['kind'] in AT_EACH_DUTY
    def holds(new):
        if not each and old['key'] == 'min':
            return new['place'] == old['place'] and new['hours'] == old['hours']  # "at least" counted over more duties asks less of these
        return _within(old['place'], new['place']) and new['hours'] in (old['hours'], ('00:00', '24:00'))
    days = [new['days'] for new in news if holds(new)]
    if not each and old['key'] == 'min':
        return old['days'] in days
    return any(old['days'] <= found for found in days) or each and old['days'] <= frozenset().union(*days)


def _as_strong(old, new):
    if old['key'] == 'max' and None not in (old['value'], new['value']):
        return new['value'] <= old['value']
    if old['key'] == 'min' and None not in (old['value'], new['value']):
        return new['value'] >= old['value']
    return old['value'] == new['value']


class _Side:
    """The numbers of one version and, person by person, the days they hold."""
    def __init__(self, data, rows, a, b, budget):
        rows = bound_policies(rows, {**data, '_catalogue_v2_materialized': True})
        self.data = {**data, 'policies': rows, '_person_dates_cache': {}, '_line_index_cache': {}, '_quota_subject_context_budget': budget}
        self.a, self.b, self.zone, self.budget = a, b, data['organisation']['timezone'], budget
        found = [number for row in rows for number in _numbers(row)]
        self.all, self.known = found, {}
        for number in found:
            number['who'] = named_people(number['scope'])

    def window(self, number):
        """(from, to): the dates of a number inside the days compared."""
        if 'window' not in number:
            number['window'] = tuple(bound(limit, local_midnight(date.fromisoformat(str(day)), self.zone)) if day else limit
                                     for bound, limit, day in ((max, self.a, number['starts_on']), (min, self.b, number['ends_on'])))
        return number['window']

    def by_choice(self, measures):
        """Whether a blank strength is taken for each choice of "Count: Each" by itself: one answer for the whole line would be wrong."""
        data = {**self.data, 'workspace': {'department_id': self.data['_department']}}
        return any(number['measure'] in measures and len(choice_scopes(data, number['scope'])) > 1 for number in self.all)

    def held(self, number, person):
        """[(from, to)]: when this number holds for this person."""
        if number['who'] is not None and person not in number['who']:
            return ()
        if 'held' not in number:  # numbers for the same people on the same dates share their answers
            number['held'] = self.known.setdefault((json.dumps(number['scope'], sort_keys=True, default=str), self.window(number)), {})
        known = number['held']
        if person not in known:
            lo, hi = self.window(number)
            known[person] = _joined(self._matched(number['scope'], person, lo, hi)) if lo < hi else ()
        return known[person]

    def trigger(self, number, person):
        """[(from, to)]: when this minimum-cover line protects this person as its trigger."""
        counts = json.loads(number['measure'])[2]
        named = counts.get('when_person_ids') or ()
        if named:
            return (self.window(number),) if person in named else ()
        tree = counts.get('when_conditions')
        if not tree:
            return (self.window(number),)
        if has_session_lines(tree, {'roles'}) and not self.data.get('generation_role_bindings'):
            raise ScopeContextLimit('Role trigger conditions need role bindings')
        lo, hi = self.window(number)
        scope = {'conditions': tree}
        return _joined((x, y) for x, y, matched in scope_segments(self.data, scope, person, None, lo, hi) if matched)

    def _matched(self, scope, person, lo, hi):
        from packages.domain.rule_map import scope_and_sources
        from .rule_catalogue import _reach_scope_needs_duty_witness
        spans = list(scope_segments(self.data, scope, person, None, lo, hi))
        if any(_reach_scope_needs_duty_witness(item) for item in scope_and_sources(self.data, scope, self.data['policies'])):
            department = self.data['policies'][0]['department_id']
            points = sorted({lo, hi, *(point for span in spans for point in span[:2]), *change_points(self.data, person, lo, hi)})
            return [(x, y) for x, y in zip(points, points[1:])
                    if scope_has_duty_witness(self.data, scope, person, x, y, department, budget=self.budget)]
        return [(x, y) for x, y, matched in spans if matched]


def _joined(spans):
    out = []
    for x, y in sorted(spans):
        if out and x <= out[-1][1]:
            out[-1] = (out[-1][0], max(y, out[-1][1]))
        elif x < y:
            out.append((x, y))
    return tuple(out)


def _belongs(data, person, a, b):
    """[(from, to)]: when this person is active and in the department."""
    zone = data['organisation']['timezone']
    end = person_active_end(data['people'][person], b, zone)
    out = []
    for row in person_rows(data, 'memberships', person) if end is not None else ():
        if row.get('active', True) and row['department_id'] == data['_department']:
            out.append((max(a, local_midnight(date.fromisoformat(str(row['starts_on'])), zone)),
                        min(end, local_midnight(date.fromisoformat(str(row['ends_on'])), zone)) if row.get('ends_on') else min(b, end)))
    return _joined(out)


def _meet(xs, ys):
    return _joined([(max(a, c), min(b, d)) for a, b in xs for c, d in ys if max(a, c) < min(b, d)])


def _subtract(xs, ys):
    """The portions of `xs` not covered by `ys`."""
    out = []
    for start, end in xs:
        points = sorted({start, end, *(point for span in ys for point in span if start < point < end)})
        out.extend((lo, hi) for lo, hi in zip(points, points[1:], strict=False) if not any(a <= lo and hi <= b for a, b in ys))
    return _joined(out)


def _eligibility_spans(data, person, services, lo, hi):
    """Dated eligibility intervals for one of the named services."""
    zone = data['organisation']['timezone']
    spans = []
    for row in person_rows(data, 'eligibilities', person):
        if row.get('active', True) is False or row.get('service_id') not in services:
            continue
        start = local_midnight(date.fromisoformat(str(row['starts_on'])), zone) if row.get('starts_on') else lo
        end = local_midnight(date.fromisoformat(str(row['ends_on'])), zone) if row.get('ends_on') else hi
        if (start := max(start, lo)) < (end := min(end, hi)):
            spans.append((start, end))
    return _joined(spans)


def _services(number):
    return set(number['scope'].get('service_ids') or ())


def _covered(side, number, person):
    """The dated coverage for a person, including service eligibility when that snapshot has it."""
    lo, hi = side.window(number)
    found = side.held(number, person)
    if found and number['kind'] in AT_EACH_DUTY and side.data.get('eligibilities') and (services := _services(number)):
        found = _meet(found, _eligibility_spans(side.data, person, services, lo, hi))
    return found


def _lost_trigger(old, same_line, mine, theirs, person, belongs):
    """Return trigger intervals no longer selected by an edited minimum-cover line."""
    before = _meet(mine.trigger(old, person), belongs[person])
    if not before:
        return ()
    after = _joined(span for new in same_line for span in theirs.trigger(new, person))
    return _subtract(before, after)


def _subjects(old, same_line, mine, people):
    """People named by a companion change, retaining disjoint companion and trigger pools."""
    companions = set(people) if old['who'] is None else set(old['who']) & set(people)
    if old['kind'] != 'minimum_cover' or not same_line:
        return companions
    triggers = {person for person in people if mine.trigger(old, person)}
    overlap = companions & triggers
    return overlap or companions


def _companion_unchanged(old, new):
    return all(old[field] == new[field] for field in ('line', 'key', 'value', 'place', 'days', 'hours', 'scope'))


def _gone(mine, theirs, measures, people, belongs):
    """{(line, number, what holds instead, those numbers, days): {people}}: whom a mandatory number of `mine` holds and `theirs` does not.
    The days are named when the person keeps the number on others.
    A changed number of the line itself, 5 to 6, is shown as the change ("was", "now") and nobody leaves by it. The line speaks here as soon as
    it no longer holds someone with a mandatory number of the same kind on every one of those days and duties: no limit, a wish, fewer people,
    days, hours or places, another way of counting."""
    out, olds = {}, [number for number in mine.all if number['must'] and number['measure'] in measures]
    for old in olds:
        lo, hi = mine.window(old)
        if lo >= hi:
            continue
        news = [new for new in theirs.all if new['key'] == old['key'] and (new['measure'] == old['measure'] or new['line'] == old['line'])
                and max(lo, theirs.window(new)[0]) < min(hi, theirs.window(new)[1])]  # one on other days holds nobody on these
        # A line id is the durable identity of an authored line. An unchanged sibling with the same measure can
        # replace a deleted line, but it must never replace a line that still exists and was edited in place.
        same_line = [new for new in news if new['line'] == old['line']]
        service_scope_changed = bool(same_line) and any(
            old['scope'].get('service_ids') != new['scope'].get('service_ids') for new in same_line)
        if service_scope_changed:
            old_services = _services(old)
            news = [new for new in news if new['line'] == old['line'] or old_services <= _services(new)]
        if any(new['line'] == old['line'] and theirs.window(new) == (lo, hi) and _twin(old, new) for new in news):
            continue

        if old['kind'] == 'minimum_cover':
            trigger_tree = json.loads(old['measure'])[2].get('when_conditions')
            if trigger_tree and has_session_lines(trigger_tree, {'roles'}) and not mine.data.get('generation_role_bindings'):
                raise ScopeContextLimit('Role trigger conditions need role bindings')

        # A companion line's `who` pool and its `when_*` trigger pool are separate subjects. A
        # trigger edit can remove a trigger person even while every companion remains covered.
        if old['kind'] == 'minimum_cover' and same_line:
            trigger_lost = {}
            trigger_people = [person for person in people if mine.trigger(old, person)]
            for person in trigger_people:
                found = _lost_trigger(old, same_line, mine, theirs, person, belongs)
                if found:
                    before = _meet(mine.trigger(old, person), belongs[person])
                    after = 'nothing' if found == before else 'partly'
                    days = () if after == 'nothing' else found
                    trigger_lost.setdefault((old['line'], old['key'], after, (), days), set()).add(person)
            out.update({key: found for key, found in trigger_lost.items()})
            if all(_companion_unchanged(old, new) for new in same_line):
                continue

        for person in sorted(_subjects(old, same_line, mine, people)):
            held = _meet(_covered(mine, old, person), belongs[person])
            if not held:
                continue
            spans = [(new, _covered(theirs, new, person), theirs.held(new, person)) for new in news]
            cuts = {point for _, found, raw in spans for span in (*found, *raw) for point in span}
            lost = {}
            for x, y in held:
                points = sorted({x, y, *(point for point in cuts if x < point < y)})
                for lo, hi in zip(points, points[1:]):
                    now = [new for new, found, raw in spans
                           if any(c <= lo and hi <= d for c, d in found)
                           or (any(c <= lo and hi <= d for c, d in raw)
                               and _services(old) - _services(new)
                               and _meet(_eligibility_spans(mine.data, person, _services(old) - _services(new), lo, hi), [(lo, hi)]))]
                    musts = [new for new in now if new['must']]
                    same = [new for new in musts if new['measure'] == old['measure']]
                    if _replaces(old, [new for new in same if new['line'] == old['line'] or _as_strong(old, new)]):
                        continue
                    after = 'weaker' if _replaces(old, same) else 'partly' if musts else 'wish' if now else 'nothing'
                    kept = tuple(sorted({(new['line'], new['key'], new['level']) for new in musts or now}))
                    lost.setdefault((after, kept), []).append((lo, hi))
            whole = _joined([span for found in lost.values() for span in found]) == held and len(lost) == 1
            for (after, kept), found in lost.items():
                days = () if whole else _joined(found)
                out.setdefault((old['line'], old['key'], after, kept, days), set()).add(person)
    return out


def _left_out(data, after, gone, old, a, b, budget):
    """{group of `_gone`: [(line, people)]}: the mandatory lines that would hold these people were they not left out of them ("is not").
    Each line is read by itself, so this names why a line does not hold them, not what the rule would do with them back in."""
    empty, out = {key: people for key, people in gone.items() if key[2] in ('nothing', 'wish')}, {}
    rule = after['definition']['rule']
    for line in rule.get('lines') or [] if empty and rule.get('on', True) else ():
        who = line.get('who') or {}
        conditions = who.get('conditions') or []
        kept = [item for item in conditions if item['op'] not in ('none', 'is_not')]
        if len(kept) == len(conditions) or who.get('match', 'all') != 'all':
            continue
        whole = {**{k: v for k, v in line.items() if k != 'who'}, **({'who': {**who, 'conditions': kept}} if kept else {})}
        side = _Side(data, [{**after, 'definition': {**after['definition'], 'rule': {**rule, 'lines': [whole]}}}], a, b, budget)
        for key, people in empty.items():
            lost = [number for number in old.all if number['must'] and (number['line'], number['key']) == key[:2]]
            musts = [new for new in side.all if new['must'] and any(new['key'] == number['key'] and new['measure'] == number['measure'] for number in lost)]
            found = [person for person in people if any(_meet(side.held(new, person), key[4] or old.held(number, person)) for new in musts for number in lost)]
            if found:
                out.setdefault(key, []).append((line['id'], len(found)))
    return out


def _said(found, zone, b, left_out=()):
    def day(point):
        return None if point >= b else point.astimezone(ZoneInfo(zone)).date().isoformat()
    rows = [{'line_id': line, 'number': key, 'after': after, 'people': len(people),
             'now': [{'line_id': other, 'number': number, 'level': level} for other, number, level in kept],
             'days': [{'starts_on': day(x), 'ends_on': day(y)} for x, y in days], 'person_ids': sorted(people),
             'left_out_of': [{'line_id': other, 'people': count} for other, count in dict(left_out).get((line, key, after, kept, days), ())]}
            for (line, key, after, kept, days), people in found.items()]
    return sorted(rows, key=lambda row: (AFTER.index(row['after']), -row['people'], row['line_id'], row['number'], json.dumps(row['days'])))


def period(rows, today, ends_on=None):
    """[first, last) to compare: from today, past every date the lines name, to the end of the proposal at most."""
    named = [str(day) for row in rows for line in row['definition']['rule'].get('lines') or [] for day in when(row['definition']['rule'], line) if day]
    last = max([today + HORIZON, *(date.fromisoformat(day) + timedelta(days=1) for day in named)])
    if ends_on:
        last = min(last, date.fromisoformat(str(ends_on)))
    return today, max(last, today + timedelta(days=1))


def changed(before, after):
    was, will = _measured(before), _measured([after])
    return {measure for measure in {*was, *will} if was.get(measure) != will.get(measure)} if before else set()


def _unknown(error):
    log.warning('Who leaves a mandatory line was not worked out: %s', type(error).__name__)  # the kind alone: its words may quote the rule
    return {'complete': False, 'leave': [], 'join': []}


def leavers(data, before, after, a, b):
    """What a proposal takes from people, and whom it brings under a mandatory line: `leave` and `join`. `before`: the versions in force it
    takes the place of, `after`: the proposed one, both as catalogue rows. `complete` is False when it could not be worked out, which is
    never the same as nobody."""
    measures = changed(before, after)
    if not measures:
        return {'complete': True, 'leave': [], 'join': []}
    data = {**data, '_person_rows': index_person_rows(data), '_department': after['department_id']}
    budget = [SCOPE_CONTEXT_BUDGET]
    try:
        old, new = _Side(data, before, a, b, budget), _Side(data, [after], a, b, budget)
        if old.by_choice(measures) or new.by_choice(measures):
            raise ScopeContextLimit('A strength differs between the choices of "Count: Each"')
        people = sorted(data['people'])
        belongs = {person: _belongs(data, person, a, b) for person in people}
        gone = _gone(old, new, measures, people, belongs)
        come = {key: found for key, found in _gone(new, old, measures, people, belongs).items() if key[2] in ('nothing', 'wish')}
        left_out = _left_out(data, after, gone, old, a, b, budget)
    except (ScopeContextLimit, ValueError, KeyError) as error:
        return _unknown(error)
    zone = data['organisation']['timezone']
    return {'complete': True, 'leave': _said(gone, zone, b, left_out), 'join': _said(come, zone, b)}


def of_proposal(db, actor, definition, replaced, ends_on=None):
    """`leavers` for a rule about to be saved, or one waiting: its definition as it will be stored and the versions it replaces."""
    from packages.domain import rule_catalogue_migration as migration
    from apps.api.serialization import record
    from apps.api.snapshots import tag_data
    from . import independence
    from .policies import people_period
    from .rule_catalogue import _tagged
    from .rule_family import as_department_rules
    from .scoring_defaults import seeded_rows
    before = as_department_rules(db, actor, seeded_rows(db, [record(row) for row in replaced if row.status == 'active']))
    if not before:
        return {'complete': True, 'leave': [], 'join': []}
    today = independence.today(db, actor.department_id)
    try:
        before = [_as_lines(migration, row) for row in before]
        after = {**before[0], 'id': '00000000-0000-4000-9000-000000000000', 'starts_on': str(today), 'ends_on': ends_on and str(ends_on),
                 'definition': definition}
        if _same_rule(before, after, today) or not (measures := changed(before, after)):
            return {'complete': True, 'leave': [], 'join': []}
        *old, new = _tagged({'tags': tag_data(db, [actor.department_id])}, [*before, after])
        if _all_kept(old, new, measures, today):
            return {'complete': True, 'leave': [], 'join': []}
    except (migration.Kept, ValueError, KeyError) as error:
        return _unknown(error)
    first, last = period([*before, after], today, ends_on)
    inputs, a, b = people_period(db, actor, first, last)
    data = {k: v for k, v in inputs.items() if k not in ('scheduling_facts', 'source_bindings', '_catalogue_v2_materialized')}
    *before, after = _tagged(data, [*before, after])
    return leavers(data, before, after, a, b)


def _as_lines(migration, row):
    if row['definition']['rule']['kind'] == 'catalogue':
        return row
    entry, lines = migration.lines_of(row)
    return {**row, 'definition': {**row['definition'], 'rule': {'kind': 'catalogue', 'id': entry, 'lines': lines}}}

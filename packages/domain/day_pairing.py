"""Same-day pairs: how many days one person works both a first and a second duty, over every run of weeks.

A day is the local date a duty starts on. It is a pair when one duty matches the first selector and another duty
matches the second. Validation and CP-SAT read the same days, weeks and windows.
"""
from collections import defaultdict
from datetime import timedelta

from .duty_selectors import DutySelector
from .patterns import day_of, week_index
from .time import local_midnight, week_start_of

KIND = 'day_pairing_limit'
CODE = 'DAY_PAIRING_LIMIT'


def duty_days(data, policy, pid, entries, focus):
    """Local day -> its governed duties as (first?, second?, in this rota and in force?, entry)."""
    from .validation import counting_policy, policy_applies
    rule, zone = policy['definition']['rule'], data['organisation']['timezone']
    first, second = (DutySelector(data, rule.get(f'{side}_where'), None, rule.get(f'{side}_start_time'),
                                  rule.get(f'{side}_end_time')) for side in ('first', 'second'))
    counted = counting_policy(policy)
    days = defaultdict(list)
    for entry in entries:
        shift, _, start, end, *_ = entry
        sides = first.matches(shift, start), second.matches(shift, start)
        if any(sides) and policy_applies(data, counted, pid, shift, start, end):
            focal = shift['id'] in focus and policy_applies(data, policy, pid, shift, start, end)
            days[day_of(start, zone)].append((*sides, focal, entry))
    return {day: rows for day, rows in sorted(days.items())
            if len(rows) > 1 and any(row[0] for row in rows) and any(row[1] for row in rows)}


def week_windows(data, rule, days):
    """Every run of `window_weeks` weeks that holds more of `days` than the limit, once per set of days."""
    week_start, width, seen = week_start_of(data), rule['window_weeks'], set()
    weeks = defaultdict(list)
    for day in days:
        weeks[week_index(day, week_start)].append(day)
    for start in sorted({week - back for week in weeks for back in range(width)}):
        held = tuple(day for week in range(start, start + width) for day in weeks.get(week, ()))
        if len(held) > rule['maximum'] and held not in seen:
            seen.add(held)
            yield held


def evaluate_day_pairing(data, policy, pid, entries, focus, add):
    from .validation import exception_for
    rule, zone = policy['definition']['rule'], data['organisation']['timezone']
    severity = 'error' if policy['definition']['severity'] == 'mandatory' else 'warning'
    days = duty_days(data, policy, pid, entries, focus)
    for held in week_windows(data, rule, days):
        focal = [row[3][0] for day in held for row in days[day] if row[2]]
        if not focal:
            continue
        a, b = local_midnight(held[0], zone), local_midnight(held[-1] + timedelta(days=1), zone)
        exception = exception_for(data, policy, pid, a, b)
        add('RULE_EXCEPTION' if exception else CODE, 'Approved exception applies' if exception else policy['name'],
            focal[-1]['id'], pid, a, b, 'warning' if exception else severity, policy,
            {'exception_id': exception['id']} if exception else
            {'pairs': len(held), 'maximum': rule['maximum'], 'window_weeks': rule['window_weeks'],
             'days': [day.isoformat() for day in held]})


def add_day_pairing_limits(model, data, by_person, penalise):
    """Count exactly the pairs the check counts. Pairs that fixed work already makes never stop the search."""
    from .conditions import counting_views, read_for
    from .cp_sat_score import ScoreModel
    from .solver_provenance import policy_name
    from .validation import exception_for, named_people

    zone, focus = data['organisation']['timezone'], set(data['focus_ids'])
    check, math = data.get('_check_budget', lambda: None), ScoreModel(model)
    policies = [policy for policy in data['policies'] if policy['definition']['rule']['kind'] == KIND]

    def literal(choice):
        """A choice nobody can change reads as its value."""
        low, high = math.bounds(choice)
        return low if low == high else choice

    for policy, takes in map(read_for, counting_views(data, policies)):
        rule, named = policy['definition']['rule'], named_people(policy['definition']['scope'])
        for pid, entries in sorted(by_person.items()):
            check()
            if named is not None and pid not in named or not takes(pid):
                continue
            days = duty_days(data, policy, pid, entries, focus)
            if len(days) <= rule['maximum']:
                continue
            paired, focal = {}, {}
            for day, rows in days.items():
                chosen = [(first, second, inside, literal(entry[4])) for first, second, inside, entry in rows]
                parts = [math.any([x for first, _, _, x in chosen if first]),
                         math.any([x for _, second, _, x in chosen if second])]
                if any(first and second for first, second, _, _ in chosen):  # one duty is never a pair with itself
                    parts.append(math.positive(sum(x for *_, x in chosen) - 1))
                paired[day] = math.minimum(parts, 1)
                focal[day] = math.any([x for _, _, inside, x in chosen if inside])
            for held in week_windows(data, rule, days):
                check()
                if not any(row[2] for day in held for row in days[day]):
                    continue
                pairs = [paired[day] for day in held]
                if all(isinstance(pair, int) for pair in pairs) and sum(pairs) <= rule['maximum']:
                    continue
                a, b = local_midnight(held[0], zone), local_midnight(held[-1] + timedelta(days=1), zone)
                if exception_for(data, policy, pid, a, b):
                    continue
                if policy['definition']['severity'] == 'mandatory':
                    if all(isinstance(pair, int) for pair in pairs):
                        continue  # nothing here can change; the check reports it
                    bound = max(rule['maximum'], sum(pair for pair in pairs if isinstance(pair, int)))
                    model.add(sum(pairs) <= bound).with_name(policy_name(
                        policy, data=data, person_ids=[pid],
                        session_ids=[row[3][0]['id'] for day in held for row in days[day] if row[2]]))
                    continue
                over = math.positive(sum(pairs) - rule['maximum'])
                here = math.any([math.minimum([paired[day], focal[day]], 1) for day in held])
                penalise(math.minimum([over, here], 1), {**policy, '_score_person': pid})

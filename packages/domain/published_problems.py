"""Which mandatory problems of a changed published rota were there before the change (#4952).

A problem is new unless it is shown to be older. The same check, with today's rules and today's people, runs with the change
and again with what it is measured by, and an older problem is no worse than in any of them:

* the published duties;
* the published duties as they were planned: whoever the change takes off, or takes a role from, is not away there;
* what the change leaves as it was: without everybody who comes new or gets a new role, lead or supervisor, and without every
  duty that gets another type, place or time.

What a person's own duties add up to, and the time between them, is measured by the first alone. What is no worse is marked
`already_published`. Whether such a problem still stops the change is the department's
setting; nothing here lowers a rule."""
import hashlib
import json
from collections import Counter
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from packages.contracts.schemas import ABSENCE_OPEN_POINT_KINDS
from .conditions import _requirements, cover_trigger_ids, reported_rule_id
from .feasibility import compare_findings
from .finding_identity import finding_key, public_finding_key
from .recurrence import inactive, with_series_state
from .time import DEFAULT_TIME_ZONE, aware, duration_hours
from .validation import (check_by_todays_supervision, chosen_role, evaluate, finding_observations, index_person_rows,
                         participation_for, prepare_draft_type_safety, supervision_commitments, with_other_supervision_today)

ABSENCE_OPEN_POINT_ORDER = {kind: idx for idx, kind in enumerate(ABSENCE_OPEN_POINT_KINDS)}
ABSENCE_OPEN_POINT_LABELS = {
    'supervision': 'Supervision',
    'team_lead': 'Team lead',
    'skill': 'Skill',
    'place': 'Open place',
}

# A finding between two duties of one person, and where it names them.
BETWEEN = {'MIN_REST': ('previous_shift_id', 'next_shift_id'), 'TRAVEL_BUFFER': ('previous_shift_id', 'next_shift_id'),
           'EXTERNAL_LOCATION_UNKNOWN': ('previous_shift_id', 'next_shift_id'), 'FORBIDDEN_TRANSITION': ('from_shift_id', 'to_shift_id')}
# A count over a window, and a count over a run, of one person's duties.
WINDOWS = frozenset({'MAX_HOURS', 'MAX_DUTIES'})
RUNS = {'CONSECUTIVE_DAYS': 'days', 'CONSECUTIVE_WEEKENDS': 'weekends', 'CONSECUTIVE_DUTY_DAYS': 'actual_days',
        'DAY_PAIRING_LIMIT': 'pairs'}
AFTER_RUN = 'REST_AFTER_DUTY_RUN'
COUNTS = WINDOWS | RUNS.keys() | {AFTER_RUN}
# What a person's own duties and nothing else decide: which role they have there, and who supervises them, is no part of it.
OWN_TIME = COUNTS | BETWEEN.keys() | {'TIME_OVERLAP'}
# The check files an open place under a person of that session who may not work it (rota_summary.grouped_findings).
BLOCKERS = frozenset({'UNAVAILABLE', 'NOT_ELIGIBLE', 'EXTERNAL_ROTATION', 'RESTRICTION'})
# Problems of a session that its people or sessions are counted for: the count says whether one is worse, also without whoever
# comes new. With any other one of a session (it is closed that day, say) whoever newly comes gets a duty that may not be.
COUNTED_IN_SESSION = frozenset({
    'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'LEAD_GAP', 'HANDOVER_OVERLAP', 'SUPERVISION_GAP',
    'SUPERVISION_PAIRING', 'SUPERVISOR_CAPACITY', 'SUPERVISOR_SCOPED_CAPACITY', 'MAXIMUM_PARTICIPANTS', 'SCOPED_PARTICIPANT_LIMIT',
    'RESOURCE_CAPACITY', 'POOLED_RESOURCE_CAPACITY'})
# A limit that could not be checked: nobody can say that it is no worse than it was.
UNCHECKED = frozenset({'QUOTA_SCOPE_LIMIT', 'QUOTA_CONTEXT_MISSING', 'QUOTA_PAIR_UNRESOLVED', 'QUOTA_PRORATION_UNRESOLVED', 'QUOTA_TIME_AMBIGUOUS', 'QUOTA_PRESENCE_INVALID'})
# Of these, what is about one person's own duties alone. Every other one depends on others too, so whoever changes can matter to it.
UNCHECKED_OF_ONE = frozenset({'QUOTA_PAIR_UNRESOLVED', 'QUOTA_PRORATION_UNRESOLVED', 'QUOTA_PRESENCE_INVALID'})
TOLERANCE = 1e-6


def unchecked(finding):
    return finding['code'] in UNCHECKED or finding.get('proven') is False or bool(finding.get('implementation_error'))


def roles_by_rank(data, shifts, published):
    """{(person, session): role} by rank and skill on the session's day, for everybody whom only one side gives a chosen role.
    A place that a planner saves again keeps no role that nobody chose, so what is stored says nothing about who changed."""
    chosen = {(p['person_id'], row['id']): chosen_role(p) for row in published for p in row['participants']}
    return {(p['person_id'], row['id']): participation_for(data, p['person_id'], row, aware(p['start']), aware(p['end']))
            for row in shifts for p in row['participants']
            if (p['person_id'], row['id']) in chosen and chosen_role(p) != chosen[p['person_id'], row['id']]}


def seats(shifts, by_rank=None):
    """Every person's place in these sessions, with all that decides how a rule counts it. The role is the one a planner chose,
    or the one `by_rank`."""
    return {(p['person_id'], shift['id']): json.dumps([
        shift['assignment_type_id'], shift.get('location_id'), sorted(shift.get('service_ids') or []),
        aware(shift['start']).isoformat(), aware(shift['end']).isoformat(), aware(p['start']).isoformat(), aware(p['end']).isoformat(),
        p.get('segments') or [], bool(p.get('overtime')), p.get('supervisor_person_id'), chosen_role(p) or (by_rank or {}).get((p['person_id'], shift['id'])), bool(p.get('team_lead'))],
        default=str) for shift in shifts if not shift.get('cancelled') and not inactive(shift) for p in shift['participants']}


def session_facts(shift):
    """What makes a session this session; who works it is not part of it."""
    return (shift['assignment_type_id'], shift.get('location_id'), sorted(shift.get('service_ids') or []), aware(shift['start']), aware(shift['end']))


def only_shorter(now, was):
    """Whether these are the same type, place and services at a part of the same time: what holds for every hour of it held before."""
    return was is not None and now[:3] == was[:3] and was[3] <= now[3] and now[4] <= was[4]


def own_time(finding):
    return finding['code'] in OWN_TIME or finding['code'].startswith(('QUOTA_', 'BALANCE_'))


def new_places(now, was):
    """Who has a place here that they did not have: they are new to the duty, or have another role, lead or supervisor there, or
    other times or breaks than a part of the old ones, or overtime. Whoever only loses the lead or the supervisor has nothing new."""
    def fresh(key, facts):
        if key not in was:
            return True
        old = json.loads(was[key])
        return (facts[7:9] != old[7:9] or facts[10] != old[10] or facts[9] not in (None, old[9]) or facts[11] and not old[11]
                or not all(only_shorter(*([*row[:3], *map(aware, row[at:at + 2])] for row in (facts, old))) for at in (3, 5)))
    return {key for key, seat in now.items() if was.get(key) != seat and fresh(key, json.loads(seat))}


def left_as_it_was(shifts, published, seats=seats):
    """The changed duties without everybody and every duty that is new in them; None where nobody and nothing is."""
    issued, fresh = {row['id']: session_facts(row) for row in published}, new_places(seats(shifts), seats(published))
    kept = [{**row, 'participants': [p for p in row['participants'] if (p['person_id'], row['id']) not in fresh]}
            if any((p['person_id'], row['id']) in fresh for p in row['participants']) else row
            for row in shifts if only_shorter(session_facts(row), issued.get(row['id']))]
    return kept if fresh or len(kept) < len(shifts) else None


def as_planned(data, shifts, published, seats=seats):
    """{what is recorded of people: the rows} without the absences of whoever the change takes off a duty, or takes a role or the
    lead from, during that duty: it lacks nobody because of them. None where nobody of them was away."""
    zone, now, taken = ZoneInfo(data['organisation']['timezone']), seats(shifts), {}
    going_on = {row['id'] for row in shifts if not row.get('cancelled') and not inactive(row)}
    times = {row['id']: (aware(row['start']), aware(row['end'])) for row in published}
    for (person, shift_id), seat in seats(published).items():
        current = now.get((person, shift_id))
        if shift_id not in going_on or current == seat:
            continue
        if current is not None:
            facts, stays = json.loads(seat), json.loads(current)
            if stays[10] == facts[10] and (not facts[11] or stays[11]):
                continue
        taken.setdefault(person, []).append(times[shift_id])
    if not taken:
        return None

    def without(row, start, end, first='start', last='end', read=aware, middle=None):
        """The parts of this row outside that time, and `middle` for the time itself."""
        if row.get(first) and end <= read(row[first]) or row.get(last) and read(row[last]) <= start:
            return [row]
        return [*([{**row, last: start.isoformat()}] if not row.get(first) or read(row[first]) < start else []),
                *([{**row, **middle, first: start.isoformat(), last: end.isoformat()}] if middle else []),
                *([{**row, first: end.isoformat()}] if not row.get(last) or end < read(row[last]) else [])]
    away, rotations = data.get('availability') or [], data.get('rotations') or []
    for person, spans in taken.items():
        for start, end in spans:
            away = [part for row in away for part in (without(row, start, end) if row['person_id'] == person else [row])]
            days = start.astimezone(zone).date(), (end - timedelta(microseconds=1)).astimezone(zone).date() + timedelta(days=1)
            rotations = [part for row in rotations for part in (
                without(row, *days, 'starts_on', 'ends_on', lambda day: date.fromisoformat(str(day)), {'department_available': True})
                if row['person_id'] == person and not row.get('department_available', True) else [row])]
    if away == (data.get('availability') or []) and rotations == (data.get('rotations') or []):
        return None
    # Dates remembered of these people belong to their other rows.
    return {'availability': away, 'rotations': rotations, '_person_dates_cache': {}}


def limit_key(finding):
    """One line of one rule for one person."""
    detail = finding.get('detail') or {}
    return finding.get('rule_id'), detail.get('line'), detail.get('slot'), json.dumps(detail.get('count_bucket')), finding.get('person_id')


def group_key(finding):
    detail = finding.get('detail') or {}
    return detail.get('weekday', detail.get('supervisor_person_id'))


def span(finding):
    return aware(finding['start']), aware(finding['end'])


def windows_to_count(findings):
    """The windows over a limit, to be counted once more on the published duties: {line of a rule: [(from, to)]}."""
    asked = {}
    for finding in findings:
        if finding['severity'] == 'error' and finding['code'] in WINDOWS:
            asked.setdefault(limit_key(finding), set()).add(span(finding))
    return asked


def no_shorter(now, was):
    """Whether a rest between the same two duties is as long as it was, and no more is asked than before. One that had no measured
    length excuses none that has."""
    if now.get('actual_hours') is None or was.get('actual_hours') is None:
        return now.get('actual_hours') is was.get('actual_hours')
    return was['actual_hours'] <= now['actual_hours'] + TOLERANCE and (
        now.get('required_hours') is was.get('required_hours') or now['required_hours'] <= was['required_hours'] + TOLERANCE)


def rest_after(finding, places):
    """From when to when the rest after a run was, among this person's `seats`; none if a duty elsewhere ends it."""
    times = [(aware(facts[5]), aware(facts[6])) for (person, _), seat in places.items() if person == finding['person_id'] for facts in [json.loads(seat)]]
    first, last = span(finding)
    found = [(ended, min((start for start, _ in times if start >= ended), default=last)) for _, ended in times if ended > first]
    return [(ended, start) for ended, start in found
            if start < last and abs(duration_hours(ended, start) - finding['detail']['actual_hours']) <= TOLERANCE]


# Two numbers of a problem under the names that every comparison knows them by.
MEASURES = {'minimum_minutes': 'required', 'observed_minutes': 'available', 'required_units': 'scheduled_sessions'}


def as_compared(finding):
    """The problem as it is compared. How many of the sessions in a room that is too full were not read themselves says how the
    check was made, not how full it is."""
    detail = finding.get('detail') or {}
    if not detail.keys() & {'published_sessions', *MEASURES}:
        return finding
    return {**finding, 'detail': {MEASURES.get(k, k): v for k, v in detail.items() if k != 'published_sessions'}}


def problem_key(finding):
    """The very same problem: the same facts by the same line of the same rule. Two rules can lack the same number of people."""
    return limit_key(finding), finding_key({key: value for key, value in as_compared(finding).items()
                                            if key not in {'change', 'candidates', 'already_published', 'from_absence', 'absence_open'}})


def in_the_time_of(finding, same, found):
    """Whether the very same problem was there all of this time: in one row before or in several, one after the other. Those `found`
    already are answered for by as many of them."""
    def without_time(row):
        detail = row.get('detail')
        if overlap := (detail or {}).get('overlap'):  # two duties at once: which two, not from when to when
            detail = {**detail, 'overlap': [overlap.get(key) for key in ('person_id', 'shift_id', 'other_shift_id')]}
        return problem_key({**row, 'start': None, 'end': None, 'message': None, 'detail': detail})
    if not (finding.get('start') and finding.get('end')):
        return False
    key, (start, end) = without_time(finding), span(finding)
    was, now = ([span(row) for row in rows if row.get('start') and row.get('end') and without_time(row) == key] for rows in (same, found))
    points = sorted({start, end, *(at for row in was + now for at in row if start < at < end)})
    return start < end and all(sum(a <= lo and hi <= b for a, b in was) > sum(a <= lo and hi <= b for a, b in now) for lo, hi in zip(points, points[1:]))


def less_of_a_shared_lead(finding, same):
    """Sessions that share a team lead: without one of them, the others lack no more than all of them did."""
    detail = finding.get('detail') or {}
    if finding['code'] != 'LEAD_GAP' or not detail.get('affected_shift_ids'):
        return False
    start, end = span(finding)
    return any(set(detail['affected_shift_ids']) <= set(f['detail'].get('affected_shift_ids') or ())
               and span(f)[0] <= start and end <= span(f)[1]
               and all(f['detail'].get(key, 0) >= detail.get(key, 0) for key in ('required', 'scheduled'))
               and all(f['detail'].get(key, 0) <= detail.get(key, 0) for key in ('available', 'maximum')) for f in same)


def duties_of(finding):
    """The sessions a problem names."""
    detail = finding.get('detail') or {}
    named = [finding, detail, detail.get('overlap') or {}]
    return ({row[key] for row in named for key in row if key.endswith('shift_id') and row[key]}
            | {sid for row in named for key in row if key.endswith('shift_ids') for sid in row[key] or ()})


def known_problems(errors, old, counted, shifts, published, seats=seats, problem_key=problem_key):
    """How many of each of these problems the `published` duties had already, no smaller: `old` are theirs.

    A problem is older if they had one by the same line of the same rule, about the same person and duties, no duty of it was
    given to somebody or got another type, place or time (a part of the old time is not another, and what a session lacks at one
    moment is compared by the clock), and it is no worse; each older one answers for one. Whatever cannot be shown to be older is
    new, so a kind of problem that nobody thought of here stops a change. What counts duties over a time is measured by its count
    instead, and a rest between the same two duties, of which only the time changed, by its length."""
    was, now = seats(published), seats(shifts)
    touched = {person for (person, _), _ in was.items() ^ now.items()}
    moved, other = {}, set()
    for (person, shift_id), seat in now.items():
        previous = was.get((person, shift_id))
        if previous == seat:
            continue
        facts = json.loads(seat)
        held = json.loads(previous) if previous is not None else None
        moved.setdefault(person, {})[shift_id] = aware(facts[5]), aware(facts[6])
        if held is None or held[7] != facts[7] or not all(only_shorter(
                *([*row[:3], *map(aware, row[at:at + 2])] for row in (facts, held))) for at in (3, 5)):
            other.add((person, shift_id))  # given to them, or another type, place or time; not just who leads or supervises
    fresh = new_places(now, was)
    issued = {row['id']: session_facts(row) for row in published}
    altered = {row['id'] for row in shifts if not only_shorter(session_facts(row), issued.get(row['id']))}
    elsewhere = {row['id'] for row in shifts if session_facts(row)[:3] != issued.get(row['id'], ())[:3]}
    named = {(p['person_id'], row['id']): p.get('supervisor_person_id') for row in published for p in row['participants']}
    left = {}
    for finding in old:
        left.setdefault((finding['code'], limit_key(finding)), []).append(finding)

    def of_another_duty(finding):
        person, duties = finding.get('person_id'), duties_of(finding)
        given = other if own_time(finding) else fresh
        if person is None:
            given = {sid for _, sid in fresh} if finding['code'] not in COUNTED_IN_SESSION else ()
            return any(sid in altered or sid in given for sid in duties)
        return any(sid in altered or (person, sid) in given for sid in duties)

    def supervisor_taken(finding):
        """Whether the change takes away who supervised this trainee here, also somebody who was not available any more."""
        seat = finding.get('person_id'), finding.get('shift_id')
        supervisor = named.get(seat), seat[1]
        return finding['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING', 'SUPERVISION_RANK'} and supervisor in was and (
            supervisor not in now or supervisor in fresh or seat in now and not json.loads(now[seat])[9])

    def new_duty_in(finding):
        start, end = span(finding)
        return any(a < end and start < b for a, b in moved.get(finding['person_id'], {}).values())

    def beside_a_given_duty(finding, ended, start):
        """Whether a duty given to this person ends where the rest begins, or begins where it ends."""
        return any(ended == end or start == begin for sid, (begin, end) in moved.get(finding['person_id'], {}).items()
                   if (finding['person_id'], sid) in other)

    def take(same, fits):
        """Whether an older one fits. It answers for this one alone."""
        found = next((i for i, f in enumerate(same) if fits(f)), None)
        if found is not None:
            same.pop(found)
        return found is not None

    def counts(finding, same):
        """A count over a window or a run of days, or a rest after a run: no more of it by this line within this time."""
        code, detail = finding['code'], finding.get('detail') or {}
        if code in WINDOWS and 'actual' in detail:
            return detail['actual'] <= counted.get((limit_key(finding), span(finding)), {}).get(group_key(finding), 0) + TOLERANCE
        if code in RUNS and RUNS[code] in detail:
            # Within a run as long: one that only overlaps could walk on, one day with every change.
            start, end = span(finding)
            return any(f['detail'][RUNS[code]] >= detail[RUNS[code]] and span(f)[0] <= start and end <= span(f)[1] for f in same)
        # The rest itself, not the run before it, and no new duty in either: a run cut short can ask for rest where none was due.
        # The very same rest after the very same run stays what it was, whatever else the person got meanwhile, but for a duty at its side.
        rests, key, fresh = rest_after(finding, now), problem_key(finding), new_duty_in(finding)
        return any((not beside_a_given_duty(finding, start, end) if problem_key(f) == key else not fresh) and start <= a and b <= end
                   for f in same for a, b in rest_after(f, was) for start, end in rests)

    older, compared = Counter(), {}
    for finding in errors:
        limit, detail, key = (finding['code'], limit_key(finding)), finding.get('detail') or {}, problem_key(finding)
        same = left.get(limit, [])
        if (not any(finding.get(field) for field in ('shift_id', 'start', 'rule_id'))  # it cannot be placed
                or unchecked(finding) and (finding['code'] not in UNCHECKED_OF_ONE
                                           or finding.get('person_id') is None or finding['person_id'] in touched)
                or supervisor_taken(finding)):
            continue
        if unchecked(finding):
            older[key] += take(same, lambda f: problem_key(f) == key)
        elif finding['code'] in COUNTS:
            older[key] += counts(finding, same)
        elif finding['code'] in BETWEEN and any(field in detail for field in BETWEEN[finding['code']]):
            pair = [detail.get(field) for field in BETWEEN[finding['code']]]
            # So much rest between these two, whenever they are now: both were theirs, and of the same type and place.
            measured = detail.get('actual_hours') is not None and all(pair) and not any(
                sid in elsewhere or (finding['person_id'], sid) in now and (finding['person_id'], sid) not in was for sid in pair)
            older[key] += (measured or not of_another_duty(finding)) and take(same, lambda f: (
                problem_key(f) == key or all(pair) and pair == [(f.get('detail') or {}).get(field) for field in BETWEEN[finding['code']]]
                and no_shorter(detail, f['detail'])))
        elif finding['code'].startswith(('QUOTA_', 'BALANCE_')) or not of_another_duty(finding):
            if take(same, lambda f: problem_key(f) == key):
                older[key] += 1
            else:
                compared.setdefault(limit, []).append(finding)
    for limit, rows in compared.items():
        same, found = left.get(limit, []), []
        worse = Counter(problem_key(f) for f in compare_findings({'findings': same}, {'findings': rows})['new_or_worse_findings'])
        for finding in rows:
            key = problem_key(finding)
            if not worse[key] or less_of_a_shared_lead(finding, same):
                older[key] += 1
            elif in_the_time_of(finding, same, found):
                older[key] += 1
                found.append(finding)
            else:
                worse[key] -= 1
    return older


def asked_for_newly(finding, data, shifts, fresh):
    """Whether somebody new in a duty is one of those because of whom this rule asks for others beside them there."""
    detail = finding.get('detail') or {}
    here = {(person, sid) for person, sid in fresh if sid in duties_of(finding)}
    if finding['code'] != 'SCOPED_COVERAGE_GAP' or not here:
        return False
    if any(person in (detail.get('supervisor_shortfalls') or ()) for person, _ in here):
        return True
    rules = [policy['definition']['rule'] for policy in data['policies'] if reported_rule_id(policy) == finding.get('rule_id')
             and (policy.get('template_line') or {}).get('line') == detail.get('line')]
    return any(cover_trigger_ids(data, rule, row, [person for person, sid in here if sid == row['id']])
               for rule in rules for row in shifts if row['id'] in {sid for _, sid in here})


def remembered(answer):
    """The same answer about the same object, while the caller holds on to it: a comparison asks for it many times."""
    known = {}

    def ask(asked):
        if id(asked) not in known:
            known[id(asked)] = asked, answer(asked)
        return known[id(asked)][1]
    return ask


def mandatory(findings):
    return [as_compared(f) for f in finding_observations({'findings': findings}) if f['severity'] == 'error']


def mark_already_published(findings, before, shifts, published, data=None, check=None, read=None, key=None):
    """The findings of the changed rota; those that it had already, as this module says, carry `already_published`.

    `before` is the check of `published`, the same sessions as they were issued, with the same session ids. Its
    `counted_windows` answer `windows_to_count`. `check(sessions, rows)` gives the findings of these sessions of the changed rota
    or, with `rows`, of the published ones with these records of people. It is asked only while a problem can still be older.
    `read` and `key` are `remembered` answers of `mandatory` and `problem_key`, for a caller who asks about the same findings again."""
    read, key = read or remembered(mandatory), key or remembered(problem_key)
    errors, old = mandatory(findings), read(before['findings'])
    if not errors or not old:
        return findings
    by_rank = roles_by_rank(data, shifts, published) if data else {}
    # Unchanged duties share the same object across these checks. An edited duty keeps its id, but is a different object.
    project = remembered(lambda shift: seats((shift,), by_rank))
    placed = remembered(lambda rows: {place: seat for shift in rows for place, seat in project(shift).items()})
    older = known_problems(errors, old, before.get('counted_windows') or {}, shifts, published, placed, key)

    def alone(finding):
        """What one person and their own duties decide: nobody who comes or goes beside them changes it."""
        return own_time(finding) or finding['code'] in BLOCKERS

    def also(rows, sessions):
        """Older only as far as in these too, but for what one person alone decides."""
        there = known_problems(errors, read(rows), {}, shifts, sessions, placed, key)
        for finding in errors:
            if not alone(finding):
                older[key(finding)] = min(older[key(finding)], there[key(finding)])
    if check and any(older[key(f)] and not alone(f) for f in errors):
        if planned := as_planned(data, shifts, published, placed):
            also(check(published, planned), published)
        if (rest := left_as_it_was(shifts, published, placed)) is not None:
            also(check(rest, None), rest)
        fresh = new_places(placed(shifts), placed(published))
        for finding in errors:
            if older[key(finding)] and asked_for_newly(finding, data, shifts, fresh):
                older[key(finding)] = 0

    def marked(finding):
        # Problems shown as one were there before only if every one of them was.
        rows = Counter(key(row) for row in finding_observations({'findings': [finding]}) if row['severity'] == 'error')
        if finding['severity'] != 'error' or any(older[row] < count for row, count in rows.items()):
            return finding
        older.subtract(rows)
        return {**finding, 'already_published': True}

    result = []
    for finding in findings:
        detail = finding.get('detail') or {}
        if finding['code'] in BLOCKERS and detail.get('derived_findings'):
            # A person who may not work here and a place left open are two problems: one can be older and the other not.
            alone = {**finding, 'detail': {k: v for k, v in detail.items() if k != 'derived_findings'} or None}
            there = older[problem_key(alone)] > 0
            apart = [row for row in detail['derived_findings'] if row['severity'] == 'error' and (older[problem_key({**finding, **row})] > 0) != there]
            if apart:
                kept = [row for row in detail['derived_findings'] if row not in apart]
                result.append(marked({**alone, 'detail': {**(alone['detail'] or {}), 'derived_findings': kept}} if kept else alone))
                result.extend(marked(row) for row in apart)
                continue
        if finding['code'] not in BLOCKERS and detail.get('derived_findings'):
            marked_parent = marked(finding)
            if not marked_parent.get('already_published'):
                updated_children, changed_child = [], False
                for row in detail['derived_findings']:
                    if row.get('severity') == 'error' and not row.get('already_published'):
                        merged = {**({} if {'shift_id', 'person_id', 'rule_id'} <= row.keys() else finding), **row}
                        ckey = key(merged)
                        if older[ckey] > 0:
                            older[ckey] -= 1
                            updated_children.append({**row, 'already_published': True})
                            changed_child = True
                            continue
                    updated_children.append(row)
                if changed_child:
                    marked_parent = {**marked_parent, 'detail': {**detail, 'derived_findings': updated_children}}
            result.append(marked_parent)
            continue
        result.append(marked(finding))
    return result


# What fewer duties of one person can leave behind, about nobody else: no rest where a run now ends or between two duties that
# had one between them, a minimum not reached.
LEFT_BEHIND = frozenset({AFTER_RUN, *BETWEEN, 'QUOTA_BELOW_MINIMUM', 'QUOTA_BELOW_TARGET'})


def _scope_asks_for_skill(node):
    """Whether a condition tree or scope dict selects by skill/capability."""
    if not isinstance(node, dict):
        return False
    if node.get('field') in {'capability_id', 'capability_ids'}:
        return True
    if node.get('capability_id') or node.get('capability_ids'):
        return True
    for key in ('conditions', 'any', 'all'):
        children = node.get(key)
        if isinstance(children, list) and any(_scope_asks_for_skill(child) for child in children):
            return True
        if isinstance(children, dict) and _scope_asks_for_skill(children):
            return True
    return False


def _skill_rule_keys(policies):
    keys = set()
    for policy in policies or ():
        definition = policy.get('definition') or {}
        rule = definition.get('rule') or {}
        if rule.get('kind') not in {'minimum_cover', 'staffing_combinations', 'catalogue'}:
            continue
        line = policy.get('template_line') or {}
        who = line.get('who')
        scope = definition.get('scope') or {}
        if _scope_asks_for_skill(who) or _scope_asks_for_skill(scope) or any(
            _scope_asks_for_skill(req) for req in _requirements(scope)
        ):
            keys.add((reported_rule_id(policy), line.get('line'), line.get('slot')))
    return keys


def _context_source_asks_for_skill(finding, context):
    if not context:
        return False
    detail = finding.get('detail') or {}
    source = (context.get('sources') or {}).get(json.dumps([finding.get('rule_id'), detail.get('line'), detail.get('slot')]))
    return bool(source and _scope_asks_for_skill(source.get('who')))


def absence_open_point_kind(finding, *, named_supervisors=(), skill_rule_keys=(), context=None):
    """Classify one mandatory observation that an absence itself leaves open (#4952).

    Returns one of `'supervision'`, `'team_lead'`, `'skill'`, `'place'`, or `None` for anything else
    (fail closed so non-open-point breaches such as supervisor capacity/rank or invalid handovers still stop).
    """
    if finding.get('severity') != 'error' or finding.get('already_published') or finding.get('from_absence') or unchecked(finding):
        return None
    code, detail = finding.get('code'), finding.get('detail') or {}
    if code == 'SUPERVISION_PAIRING':
        # Only a trainee left without a valid supervisor by the absence; an explicitly chosen invalid supervisor stays a stop.
        return None if (finding.get('person_id'), finding.get('shift_id')) in named_supervisors else 'supervision'
    if code in {'SUPERVISION_GAP', 'SUPERVISOR_REQUIRED'}:
        return 'supervision'
    if code == 'SCOPED_COVERAGE_GAP' and detail.get('supervisor_shortfalls'):
        return 'supervision'
    if code == 'LEAD_GAP' and 'maximum' not in detail:
        return 'team_lead'
    if code in {'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP'}:
        return 'skill'
    if code == 'SCOPED_COVERAGE_GAP' and (
        detail.get('capability_id')
        or (finding.get('rule_id'), detail.get('line'), detail.get('slot')) in skill_rule_keys
        or _context_source_asks_for_skill(finding, context)
    ):
        return 'skill'
    if code in {'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP'}:
        return 'place'
    return None


def with_absences_alone(check, away, *, named_supervisors=(), policies=None):
    """The check of a change that only reports these people absent: what that leaves in their own other duties is marked
    `from_absence` (shown and never stops), and every mandatory point the absence itself leaves open is tagged with its
    canonical `absence_open` kind (`supervision`, `team_lead`, `skill`, `place`). Fewer duties make no limit impossible
    to check, so one that names nobody was so before."""
    skill_keys = _skill_rule_keys(policies)
    context = check.get('fix_list_context')

    def marked(finding):
        if finding['severity'] == 'error' and unchecked(finding) and finding.get('person_id') is None:
            return {**finding, 'already_published': True}
        if (finding['severity'] == 'error' and (finding['code'] in LEFT_BEHIND or unchecked(finding))
                and finding.get('person_id') in away and not finding.get('already_published')):
            return {**finding, 'from_absence': True}
        detail = finding.get('detail') or {}
        if detail.get('derived_findings'):
            parent_obs = {**finding, 'detail': {k: v for k, v in detail.items() if k != 'derived_findings'} or None}
            parent_kind = absence_open_point_kind(
                parent_obs, named_supervisors=named_supervisors, skill_rule_keys=skill_keys, context=context)
            children, changed_child = [], False
            for row in detail['derived_findings']:
                merged = {**({} if {'shift_id', 'person_id', 'rule_id'} <= row.keys() else finding), **row}
                child_kind = absence_open_point_kind(
                    merged, named_supervisors=named_supervisors, skill_rule_keys=skill_keys, context=context)
                if child_kind and row.get('absence_open') != child_kind:
                    children.append({**row, 'absence_open': child_kind})
                    changed_child = True
                else:
                    children.append(row)
            if parent_kind or changed_child:
                return {
                    **finding,
                    **({'absence_open': parent_kind} if parent_kind else {}),
                    'detail': {**detail, 'derived_findings': children},
                }
            return finding
        kind = absence_open_point_kind(
            finding, named_supervisors=named_supervisors, skill_rule_keys=skill_keys, context=context)
        return {**finding, 'absence_open': kind} if kind else finding
    return {**check, 'only_absences': True, **{key: [marked(f) for f in check[key]] for key in ('findings', 'change_findings')}}


def _observation_stops(check, observation):
    if observation.get('severity') != 'error' or observation.get('from_absence'):
        return False
    if observation.get('already_published') and not check.get('older_problems_stop'):
        return False
    if check.get('only_absences') and check.get('absence_can_publish_uncovered') and observation.get('absence_open'):
        return False
    return True


def stops_change(check, finding):
    """Whether this problem stops the change that the check is of (#4952)."""
    if finding.get('severity') != 'error' or finding.get('from_absence'):
        return False
    if finding.get('already_published') and not check.get('older_problems_stop'):
        return False
    if check.get('only_absences') and check.get('absence_can_publish_uncovered'):
        if (finding.get('detail') or {}).get('derived_findings'):
            return any(_observation_stops(check, obs) for obs in finding_observations({'findings': [finding]}))
        return not finding.get('absence_open')
    return True


def _format_duty_label(session, start, end, tz_name):
    parts = []
    if session:
        if session.get('assignment_type_name'):
            parts.append(session['assignment_type_name'])
        if session.get('location_name'):
            parts.append(session['location_name'])
    if start:
        zone = ZoneInfo(tz_name or DEFAULT_TIME_ZONE)
        s_at = aware(start).astimezone(zone)
        if end:
            e_at = aware(end).astimezone(zone)
            if s_at.date() == e_at.date():
                parts.append(f'{s_at:%a} {s_at.day} {s_at:%b}, {s_at:%H:%M}–{e_at:%H:%M}')
            else:
                parts.append(f'{s_at:%a} {s_at.day} {s_at:%b} {s_at:%H:%M} – {e_at:%a} {e_at.day} {e_at:%b} {e_at:%H:%M}')
        else:
            parts.append(f'{s_at:%a} {s_at.day} {s_at:%b}, {s_at:%H:%M}')
    return ' · '.join(parts) if parts else 'Published duty'


def _point_sentence(point_kind, code, person_name, duty_label, rule_name, capability_name, detail):
    req, avail = detail.get('required'), detail.get('available')
    counts = f' ({avail} of {req})' if req is not None and avail is not None else ''
    if point_kind == 'supervision':
        if code == 'SUPERVISION_PAIRING' and person_name:
            return f'{person_name} has no named supervisor on {duty_label}'
        if code == 'SUPERVISION_GAP':
            return f'Not enough supervisors for trainees on {duty_label}{counts}'
        if detail.get('supervisor_shortfalls'):
            return f'Companion supervision short on {duty_label}'
        return f'{person_name}: needs a supervisor on {duty_label}' if person_name else f'Supervision open on {duty_label}'
    if point_kind == 'team_lead':
        if req == 1 and avail == 0:
            return f'No team lead on {duty_label}'
        return f'Team lead needed on {duty_label}{counts}'
    if point_kind == 'skill':
        label = capability_name or rule_name
        if label:
            return f'Missing required skill ({label}) on {duty_label}{counts}'
        return f'Required skill open on {duty_label}{counts}'
    if code == 'SCOPED_COVERAGE_GAP' and rule_name:
        return f'Open place ({rule_name}) on {duty_label}{counts}'
    if req is not None and avail is not None:
        return f'Open place on {duty_label} ({avail} of {req} covered)'
    return f'Open place on {duty_label}'


def absence_open_points(check, *, workspace_id=None, shift_id_map=None):
    """Canonical per-point list of everything an absence-only change itself leaves open (#4952).

    Pure reader (never mutates `check`), deterministically ordered:
    `supervision` -> `team_lead` -> `skill` -> `place`.
    Each item carries exact evidence and `evidence_hash` so approver confirmation binds to
    exactly what was shown.
    """
    if not check or check.get('scope') != 'published_changes' or not check.get('only_absences'):
        return []
    from .rota_summary import issue_key
    context = check.get('fix_list_context') or {}
    people = context.get('people') or {}
    sessions = context.get('sessions') or {}
    sources = context.get('sources') or {}
    capabilities = context.get('capabilities') or {}
    tz_name = context.get('timezone') or DEFAULT_TIME_ZONE
    wid = workspace_id if workspace_id is not None else (context.get('workspace') or {}).get('id')
    points, seen = [], set()
    raw_findings = check.get('change_findings', check.get('findings', []))
    for obs in finding_observations({'findings': raw_findings}):
        if obs.get('severity') != 'error' or obs.get('already_published') or obs.get('from_absence'):
            continue
        point_kind = obs.get('absence_open')
        if point_kind not in ABSENCE_OPEN_POINT_ORDER:
            continue
        code = obs['code']
        detail = obs.get('detail') or {}
        raw_sid = obs.get('shift_id')
        raw_sids = sorted({str(sid) for sid in (detail.get('affected_shift_ids') or ([raw_sid] if raw_sid else [])) if sid})
        sid = shift_id_map.get(raw_sid, raw_sid) if shift_id_map and raw_sid else raw_sid
        sids = sorted({shift_id_map.get(x, x) for x in raw_sids}) if shift_id_map else raw_sids
        person_id = obs.get('person_id')
        person_name = people.get(person_id) if person_id else None
        rule_id = obs.get('rule_id')
        line, slot = detail.get('line'), detail.get('slot')
        source = sources.get(json.dumps([rule_id, line, slot])) or {}
        rule_name = source.get('name') or None
        capability_id = detail.get('capability_id')
        capability_name = capabilities.get(capability_id) if capability_id else None
        start, end = obs.get('start'), obs.get('end')
        session_info = sessions.get(raw_sid) or (sessions.get(raw_sids[0]) if raw_sids else None)
        duty_label = _format_duty_label(session_info, start, end, tz_name)
        evidence = {
            'code': code,
            'point_kind': point_kind,
            'shift_id': raw_sid,
            'shift_ids': raw_sids,
            'person_id': person_id,
            'rule_id': rule_id,
            'line': line,
            'slot': slot,
            'start': start,
            'end': end,
            'capability_id': capability_id,
            'required': detail.get('required'),
            'available': detail.get('available'),
            'trainees': detail.get('trainees'),
            'qualified_supervisors': detail.get('qualified_supervisors'),
            'supervisor_shortfalls': detail.get('supervisor_shortfalls'),
        }
        evidence_hash = hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()
        point_id = 'aop:' + hashlib.sha256(json.dumps([
            wid, point_kind, code, raw_sids, person_id, rule_id, line, slot, capability_id, start, end, evidence_hash,
        ], sort_keys=True, default=str).encode()).hexdigest()[:24]
        if point_id in seen:
            continue
        seen.add(point_id)
        sentence = _point_sentence(point_kind, code, person_name, duty_label, rule_name, capability_name, detail)
        points.append({
            'id': point_id,
            'point_kind': point_kind,
            'label': ABSENCE_OPEN_POINT_LABELS[point_kind],
            'code': code,
            'shift_id': sid,
            'shift_ids': sids,
            'person_id': person_id,
            'person_name': person_name,
            'start': start,
            'end': end,
            'rule_id': rule_id,
            'rule_name': rule_name,
            'line': line,
            'slot': slot,
            'capability_id': capability_id,
            'capability_name': capability_name,
            'required': detail.get('required'),
            'available': detail.get('available'),
            'duty_label': duty_label,
            'sentence': sentence,
            'finding_key': obs.get('finding_key') or public_finding_key(obs),
            'issue_key': issue_key(obs),
            'evidence': evidence,
            'evidence_hash': evidence_hash,
        })
    points.sort(key=lambda p: (
        ABSENCE_OPEN_POINT_ORDER[p['point_kind']],
        p.get('start') or '',
        p.get('shift_id') or '',
        p.get('person_name') or '',
        p.get('person_id') or '',
        p['code'],
        p.get('rule_id') or '',
        p['id'],
    ))
    return points


def compare_with_published(data, result):
    """The check of an amendment, with the mandatory problems its published rota had already marked as such.

    `data['_published_sessions']` holds the published duties under the session ids of the amendment, and
    `_staged_absences` the absences this change reports: the published rota had none of them. Without a
    mandatory problem there is nothing to compare, and the second check is not made."""
    published = data.get('_published_sessions')
    if published is None or not any(f['severity'] == 'error' for f in result['findings']):
        return result
    workspace_id, ids = data['workspace']['id'], {row['id'] for row in published}
    own, others = ([row for row in data['shifts'] if (row.get('workspace_id') == workspace_id) == mine] for mine in (True, False))
    gone, todays = ids - {row['id'] for row in own}, set(data.get('_todays_supervision', ()))
    kept = {k: v for k, v in data.items() if k not in {
        '_published_sessions', '_staged_absences', '_person_rows', '_coverage_availability_cache', '_supervision_commitments', '_distribution_cache',
        '_workload_normalization_cache', '_workload_matches_cache', '_scope_interval_cache', '_policy_applies_cache',
        '_allocation_match_cache', '_overlap_witness', '_partial', '_series_state_cache'}}

    def check(sessions, **values):
        rota = {**kept, 'shifts': sessions + others, **values}
        rota['_person_rows'] = index_person_rows(rota)
        rota = with_series_state(rota)
        if sessions is published:
            rota.pop('_todays_supervision', None)
            rota['_draft_type_safety'] = {**(data.get('_draft_type_safety') or {}), **prepare_draft_type_safety(rota, published)}
            if waiting := [row for row in with_other_supervision_today(rota, published) if row['id'] in todays]:
                check_by_todays_supervision(rota, waiting)
        rota['_supervision_commitments'] = supervision_commitments(rota)
        return evaluate(rota, explain_findings=False, _skip_rounds=True)
    staged = data.get('_staged_absences', ())
    issued = {'availability': [row for row in data['availability'] if row.get('id') not in staged],
              'focus_ids': sorted({*data['focus_ids'], *gone}), '_issued_type_versions': ids,
              '_published_session_checks': {*data['_published_session_checks'], *gone}}

    def again(sessions, rows):
        if rows is not None:
            return check(sessions, **{**issued, **rows})['findings']
        there = {row['id'] for row in sessions}
        return check(sessions, focus_ids=[sid for sid in data['focus_ids'] if sid in there or sid not in {row['id'] for row in own}])['findings']
    before = check(published, **issued, _windows_to_count=windows_to_count(finding_observations(result)))
    return {**result, 'findings': mark_already_published(result['findings'], before, own, published, {**data, **issued}, again)}

"""Which mandatory problems of a changed published rota were there before the change (#4952).

The same check runs twice, with today's rules and today's people: once with the change, and once with the published
duties in its place. What the change neither causes nor makes worse is marked `already_published`. Whether such a
problem still stops the change is the department's setting; nothing here lowers a rule."""
import json
from collections import Counter

from .feasibility import compare_findings
from .finding_identity import finding_key
from .recurrence import inactive, with_series_state
from .time import aware, duration_hours
from .validation import (check_by_todays_supervision, evaluate, finding_observations, index_person_rows,
                         prepare_draft_type_safety, supervision_commitments, with_other_supervision_today)

# A finding between two duties of one person, and where it names them.
BETWEEN = {'MIN_REST': ('previous_shift_id', 'next_shift_id'), 'TRAVEL_BUFFER': ('previous_shift_id', 'next_shift_id'),
           'EXTERNAL_LOCATION_UNKNOWN': ('previous_shift_id', 'next_shift_id'), 'FORBIDDEN_TRANSITION': ('from_shift_id', 'to_shift_id')}
# A count over a window, and a count over a run, of one person's duties.
WINDOWS = frozenset({'MAX_HOURS', 'MAX_DUTIES'})
RUNS = {'CONSECUTIVE_DAYS': 'days', 'CONSECUTIVE_WEEKENDS': 'weekends', 'CONSECUTIVE_DUTY_DAYS': 'actual_days'}
AFTER_RUN = 'REST_AFTER_DUTY_RUN'
COUNTS = WINDOWS | RUNS.keys() | {AFTER_RUN}
# The check files an open place under a person of that session who may not work it (rota_summary.grouped_findings).
BLOCKERS = frozenset({'UNAVAILABLE', 'NOT_ELIGIBLE', 'EXTERNAL_ROTATION', 'RESTRICTION'})
# Problems of a session, about nobody, that its people or sessions are counted for: the count says whether one is worse. With any
# other one of a session (it is closed that day, say) whoever newly comes gets a duty that may not be.
COUNTED_IN_SESSION = frozenset({
    'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'LEAD_GAP', 'HANDOVER_OVERLAP', 'SUPERVISION_GAP',
    'SUPERVISION_PAIRING', 'SUPERVISOR_CAPACITY', 'SUPERVISOR_SCOPED_CAPACITY', 'MAXIMUM_PARTICIPANTS', 'SCOPED_PARTICIPANT_LIMIT',
    'RESOURCE_CAPACITY', 'POOLED_RESOURCE_CAPACITY'})
# A limit that could not be checked: nobody can say that it is no worse than it was.
UNCHECKED = frozenset({'QUOTA_SCOPE_LIMIT', 'QUOTA_CONTEXT_MISSING', 'QUOTA_PRORATION_UNRESOLVED', 'QUOTA_TIME_AMBIGUOUS', 'QUOTA_PRESENCE_INVALID'})
# Of these, what is about one person's own duties alone. Every other one depends on others too, so whoever changes can matter to it.
UNCHECKED_OF_ONE = frozenset({'QUOTA_PRORATION_UNRESOLVED', 'QUOTA_PRESENCE_INVALID'})
TOLERANCE = 1e-6


def unchecked(finding):
    return finding['code'] in UNCHECKED or finding.get('proven') is False or bool(finding.get('implementation_error'))


def seats(shifts):
    """Every person's place in these sessions, with all that decides how a rule counts it."""
    return {(p['person_id'], shift['id']): json.dumps([
        shift['assignment_type_id'], shift.get('location_id'), sorted(shift.get('service_ids') or []),
        aware(shift['start']).isoformat(), aware(shift['end']).isoformat(), aware(p['start']).isoformat(), aware(p['end']).isoformat(),
        p.get('segments') or [], bool(p.get('overtime')), p.get('supervisor_person_id'), p.get('participation'), bool(p.get('team_lead'))],
        default=str) for shift in shifts if not shift.get('cancelled') and not inactive(shift) for p in shift['participants']}


def session_facts(shift):
    """What makes a session this session; who works it is not part of it."""
    return (shift['assignment_type_id'], shift.get('location_id'), sorted(shift.get('service_ids') or []), aware(shift['start']), aware(shift['end']))


def only_shorter(now, was):
    """Whether these are the same type, place and services at a part of the same time: what holds for every hour of it held before."""
    return was is not None and now[:3] == was[:3] and was[3] <= now[3] and now[4] <= was[4]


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
    """Whether a rest between the same two duties is as long as it was. One that had no measured length excuses none that has."""
    if now.get('actual_hours') is None or was.get('actual_hours') is None:
        return now.get('actual_hours') is was.get('actual_hours')
    return was['actual_hours'] <= now['actual_hours'] + TOLERANCE


def rest_after(finding, places):
    """From when to when the rest after a run was, among this person's `seats`; none if a duty elsewhere ends it."""
    times = [(aware(facts[5]), aware(facts[6])) for (person, _), seat in places.items() if person == finding['person_id'] for facts in [json.loads(seat)]]
    first, last = span(finding)
    found = [(ended, min((start for start, _ in times if start >= ended), default=last)) for _, ended in times if ended > first]
    return [(ended, start) for ended, start in found
            if start < last and abs(duration_hours(ended, start) - finding['detail']['actual_hours']) <= TOLERANCE]


def as_compared(finding):
    """How many of the sessions in a room that is too full were not read themselves says how the check was made, not how full it is."""
    detail = finding.get('detail') or {}
    return {**finding, 'detail': {k: v for k, v in detail.items() if k != 'published_sessions'}} if 'published_sessions' in detail else finding


def problem_key(finding):
    """The very same problem: the same facts by the same line of the same rule. Two rules can lack the same number of people."""
    return limit_key(finding), finding_key({key: value for key, value in as_compared(finding).items()
                                            if key not in {'change', 'candidates', 'already_published', 'from_absence'}})


def in_part_of(finding, was):
    """The very same problem in a part of the time it had before."""
    if not all(row.get('start') and row.get('end') for row in (finding, was)):
        return False
    def without_time(row):
        detail = row.get('detail')
        if overlap := (detail or {}).get('overlap'):  # two duties at once: which two, not from when to when
            detail = {**detail, 'overlap': [overlap.get(key) for key in ('person_id', 'shift_id', 'other_shift_id')]}
        return {**row, 'start': None, 'end': None, 'message': None, 'detail': detail}
    start, end = span(finding)
    return span(was)[0] <= start and end <= span(was)[1] and problem_key(without_time(finding)) == problem_key(without_time(was))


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


def mark_already_published(findings, before, shifts, published):
    """The findings of the changed rota; those it provably had already, no smaller, carry `already_published`.

    `before` is the check of `published`, the same sessions as they were issued, with the same session ids. Its
    `counted_windows` answer `windows_to_count`. A finding is older if the published rota had one by the same line of the
    same rule, about the same person and duties, no duty of it was given to somebody or got another type, place or time (a part
    of the old time is not another, and what a session lacks at one moment is compared by the clock), and it is no worse; each older one answers for one. Whatever cannot be shown to be older is new, so a kind of problem that
    nobody thought of here stops a change. What counts duties over a time is measured by its count instead."""
    errors, old = ([as_compared(f) for f in finding_observations({'findings': rows}) if f['severity'] == 'error']
                   for rows in (findings, before['findings']))
    if not errors or not old:
        return findings
    was, now = seats(published), seats(shifts)
    touched = {person for (person, _), _ in was.items() ^ now.items()}
    held, moved, other = {key: json.loads(seat)[:8] for key, seat in was.items()}, {}, set()
    for (person, shift_id), seat in now.items():
        if was.get((person, shift_id)) != seat:
            facts = json.loads(seat)
            moved.setdefault(person, {})[shift_id] = aware(facts[5]), aware(facts[6])
            if (person, shift_id) not in held or held[person, shift_id][7] != facts[7] or not all(only_shorter(
                    *([*row[:3], *map(aware, row[at:at + 2])] for row in (facts, held[person, shift_id]))) for at in (3, 5)):
                other.add((person, shift_id))  # given to them, or another type, place or time; not just who leads or supervises
    issued = {row['id']: session_facts(row) for row in published}
    altered = {row['id'] for row in shifts if not only_shorter(session_facts(row), issued.get(row['id']))}
    # For what is counted at each moment, only another type, place or service makes a session another one; the clock compares the rest.
    elsewhere = {row['id'] for row in shifts if session_facts(row)[:3] != issued.get(row['id'], ())[:3]}
    joined = {shift_id for person, shift_id in now.keys() - was.keys()}
    counted, left = before.get('counted_windows') or {}, {}
    for finding in old:
        left.setdefault((finding['code'], limit_key(finding)), []).append(finding)

    def of_another_duty(finding):
        person, changed = finding.get('person_id'), altered
        if person is None and finding['code'] not in COUNTED_IN_SESSION:
            changed = altered | joined
        elif person is None and finding['code'] != 'HANDOVER_OVERLAP' and finding.get('start') and finding.get('end'):
            changed = elsewhere
        return any(sid in changed or (person, sid) in other for sid in duties_of(finding))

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
                                           or finding.get('person_id') is None or finding['person_id'] in touched)):
            continue
        if unchecked(finding):
            older[key] += take(same, lambda f: problem_key(f) == key)
        elif finding['code'] in COUNTS:
            older[key] += counts(finding, same)
        elif finding['code'] in BETWEEN and any(field in detail for field in BETWEEN[finding['code']]):
            pair = [detail.get(field) for field in BETWEEN[finding['code']]]
            given = any((finding['person_id'], sid) not in was for sid in pair if sid)
            measured = detail.get('actual_hours') is not None and all(pair)  # so much rest between these two, wherever they are now
            older[key] += not given and (measured or not of_another_duty(finding)) and take(same, lambda f: (
                problem_key(f) == key or all(pair) and pair == [(f.get('detail') or {}).get(field) for field in BETWEEN[finding['code']]]
                and no_shorter(detail, f['detail'])))
        elif finding['code'].startswith(('QUOTA_', 'BALANCE_')) or not of_another_duty(finding):
            if take(same, lambda f: problem_key(f) == key):
                older[key] += 1
            else:
                compared.setdefault(limit, []).append(finding)
    for limit, rows in compared.items():
        same = left.get(limit, [])
        worse = Counter(problem_key(f) for f in compare_findings({'findings': same}, {'findings': rows})['new_or_worse_findings'])
        for finding in rows:
            key = problem_key(finding)
            if worse[key] and not less_of_a_shared_lead(finding, same) and not take(same, lambda f: in_part_of(finding, f)):
                worse[key] -= 1
            else:
                older[key] += 1

    def marked(finding):
        # Problems shown as one were there before only if every one of them was.
        rows = Counter(problem_key(row) for row in finding_observations({'findings': [finding]}) if row['severity'] == 'error')
        if finding['severity'] != 'error' or any(older[key] < count for key, count in rows.items()):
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
        result.append(marked(finding))
    return result


# What fewer duties of one person can leave behind, about nobody else: no rest where a run now ends or between two duties that
# had one between them, a minimum not reached.
LEFT_BEHIND = frozenset({AFTER_RUN, *BETWEEN, 'QUOTA_BELOW_MINIMUM', 'QUOTA_BELOW_TARGET'})


def with_absences_alone(check, away):
    """The check of a change that only reports these people absent: what that leaves in their own other duties is marked
    `from_absence`. It is shown and never stops the change; what it leaves for others does. Fewer duties make no limit
    impossible to check, so one that names nobody was so before."""
    def marked(finding):
        if finding['severity'] == 'error' and unchecked(finding) and finding.get('person_id') is None:
            return {**finding, 'already_published': True}
        return ({**finding, 'from_absence': True} if finding['severity'] == 'error' and (finding['code'] in LEFT_BEHIND or unchecked(finding))
                and finding.get('person_id') in away and not finding.get('already_published') else finding)
    return {**check, 'only_absences': True, **{key: [marked(f) for f in check[key]] for key in ('findings', 'change_findings')}}


def stops_change(check, finding):
    """Whether this problem stops the change that the check is of. `older_problems_stop` is the department's setting (#4952)."""
    return finding['severity'] == 'error' and not finding.get('from_absence') and bool(
        check.get('older_problems_stop') or not finding.get('already_published'))


def compare_with_published(data, result):
    """The check of an amendment, with the mandatory problems its published rota had already marked as such.

    `data['_published_sessions']` holds the published duties under the session ids of the amendment, and
    `_staged_absences` the absences this change reports: the published rota had none of them. Without a
    mandatory problem there is nothing to compare, and the second check is not made."""
    published = data.get('_published_sessions')
    if published is None or not any(f['severity'] == 'error' for f in result['findings']):
        return result
    workspace_id, ids = data['workspace']['id'], {row['id'] for row in published}
    own = [row for row in data['shifts'] if row.get('workspace_id') == workspace_id]
    gone = ids - {row['id'] for row in own}
    kept = {k: v for k, v in data.items() if k not in {
        '_published_sessions', '_staged_absences', '_person_rows', '_coverage_availability_cache', '_supervision_commitments', '_todays_supervision', '_distribution_cache',
        '_workload_normalization_cache', '_workload_matches_cache', '_scope_interval_cache', '_policy_applies_cache',
        '_allocation_match_cache', '_overlap_witness', '_partial', '_series_state_cache'}}
    staged = data.get('_staged_absences', ())
    kept['availability'] = [row for row in data['availability'] if row.get('id') not in staged]
    kept['_person_rows'] = index_person_rows(kept)
    before = with_series_state({**kept, 'shifts': published + [row for row in data['shifts'] if row.get('workspace_id') != workspace_id],
        'focus_ids': sorted({*data['focus_ids'], *gone}), '_issued_type_versions': ids,
        '_published_session_checks': {*data['_published_session_checks'], *gone},
        '_windows_to_count': windows_to_count(finding_observations(result))})
    before['_draft_type_safety'] = {**(data.get('_draft_type_safety') or {}), **prepare_draft_type_safety(before, published)}
    todays = set(data.get('_todays_supervision', ()))
    if waiting := [row for row in with_other_supervision_today(before, published) if row['id'] in todays]:
        check_by_todays_supervision(before, waiting)
    before['_supervision_commitments'] = supervision_commitments(before)
    check = evaluate(before, explain_findings=False, _skip_rounds=True)
    findings = mark_already_published(result['findings'], check, own, published)
    return {**result, 'findings': findings}

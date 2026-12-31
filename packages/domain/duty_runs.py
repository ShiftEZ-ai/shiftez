"""Mandatory runs of selected duty types, for concrete and candidate schedules."""
from bisect import bisect_left
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import ceil
from zoneinfo import ZoneInfo

from packages.contracts.schemas import DUTY_RUN_MAX_DAYS, DUTY_RUN_MAX_REST_HOURS, MAX_DUTY_DURATION_MINUTES
from .time import aware, duration_hours, local_midnight

CAP = 'max_consecutive_duty_days'
REST = 'rest_after_duty_run'
CODES = {CAP: 'CONSECUTIVE_DUTY_DAYS', REST: 'REST_AFTER_DUTY_RUN'}
ONE_DAY = timedelta(days=1)


def rest_tail_days(hours):
    # A run belongs to the start day of its final duty. The following rest may cross a clock change.
    return ceil((hours + MAX_DUTY_DURATION_MINUTES / 60) / 24) + 1


MAX_CONTEXT_PADDING_DAYS = DUTY_RUN_MAX_DAYS + rest_tail_days(DUTY_RUN_MAX_REST_HOURS)


def context_padding(data):
    """Load the full witness even when only its first day or following duty is in this rota."""
    from .conditions import active_rules

    if not any(rule['kind'] == REST or rule.get('id') == REST
               for rule in (policy['definition']['rule'] for policy in data['policies'])):
        return 0
    return max((rule['run_days'] + rest_tail_days(rule['hours'])
                for policy in active_rules(data, overrides=False, read_quality={})
                if (rule := policy['definition']['rule'])['kind'] == REST), default=0)


@dataclass(frozen=True)
class Duty:
    shift: dict | None  # An external commitment has times, but no known duty type.
    start: datetime
    end: datetime

    @property
    def session_id(self):
        return self.shift['id'] if self.shift is not None else None


def external_duties(data, pid):
    from .validation import person_rows

    return [Duty(None, aware(row['start']), aware(row['end']))
            for row in person_rows(data, 'availability', pid) if row['kind'] == 'external_commitment']


def _effective_checks(required, effective, *, symbolic=False):
    """Require at least one duty inside the rule's effective window while preserving run history."""
    if any(all(index in effective for index in group) for group in required):
        yield required
        return
    if not symbolic:
        if any(index in effective for group in required for index in group):
            yield required
        return
    for position, group in enumerate(required):
        active = tuple(index for index in group if index in effective)
        if active:
            yield (*required[:position], active, *required[position + 1:])


def _counted_policy(data, policy):
    if not (policy.get('starts_on') or policy.get('ends_on')):
        return policy
    cache = data.get('_policy_applies_cache')
    entry = cache.get(('duty_run_counted', id(policy))) if cache is not None else None
    if entry is None or entry[0] is not policy:
        entry = policy, {**policy, 'starts_on': None, 'ends_on': None}
        if cache is not None:
            cache['duty_run_counted', id(policy)] = entry
    return entry[1]


def checks(data, policy, pid, duties, *, symbolic=False, counted=None):
    """Each violation needs one chosen duty per required group and none in blockers.

    A run counts each local participation start date once. Qualifying history
    outside the rule's effective dates is preserved when the run or its
    following work overlaps the effective period. Rest starts at the latest
    reserved end on the last run day, and work of any type can use up that rest.
    """
    from .validation import policy_applies

    rule = policy['definition']['rule']
    cap = rule['kind'] == CAP
    width = rule['maximum'] + 1 if cap else rule['run_days']
    zone = ZoneInfo(data['organisation']['timezone'])
    types = set(rule['assignment_type_ids'])
    dated = bool(policy.get('starts_on') or policy.get('ends_on'))
    if counted is None:
        counted = _counted_policy(data, policy)
    by_day = defaultdict(list)
    effective = set()
    for index, duty in enumerate(duties):
        if duty.shift is None or duty.shift['assignment_type_id'] not in types:
            continue
        applies = policy_applies(data, policy, pid, duty.shift, duty.start, duty.end)
        if applies or (dated and policy_applies(data, counted, pid, duty.shift, duty.start, duty.end)):
            by_day[duty.start.astimezone(zone).date()].append(index)
            if applies:
                effective.add(index)
    if len(by_day) < width or (cap and dated and not effective):
        return
    by_day = {day: tuple(group) for day, group in by_day.items()}
    by_start = sorted(range(len(duties)), key=lambda index: duties[index].start) if not cap else []
    starts = [duties[index].start for index in by_start]
    recent = deque(maxlen=width)
    previous = None
    check_budget = data.get('_check_budget', lambda: None)
    for day, group in sorted(by_day.items()):
        check_budget()
        if previous is not None and day - previous != ONE_DAY:
            recent.clear()
        recent.append(group)
        previous = day
        if len(recent) < width:
            continue
        if cap:
            required = tuple(recent)
            if not dated:
                yield required, (), None
            else:
                for active_required in _effective_checks(required, effective, symbolic=symbolic):
                    yield active_required, (), None
            continue

        # A continuing run has no rest obligation yet. On the final day only
        # its latest end can start the clock, so group equal ends together.
        following_day = by_day.get(day + ONE_DAY, ())
        by_end = defaultdict(list)
        for index in group:
            by_end[duties[index].end].append(index)
        earlier_days = tuple(recent)[:-1]
        for end, last in sorted(by_end.items()):
            check_budget()
            later = following_day + tuple(index for index in group if duties[index].end > end)
            continuing = set(later)
            work = []
            for position in range(bisect_left(starts, end), len(starts)):
                index = by_start[position]
                if duration_hours(end, starts[position]) >= rule['hours']:
                    break
                if index not in continuing:
                    work.append(index)
            if work:
                required = (*earlier_days, tuple(last), tuple(work))
                if not dated:
                    yield required, later, end
                else:
                    effective_ids = effective
                    if not any(all(index in effective for index in grp) for grp in (*earlier_days, tuple(last))):
                        work_effective = {
                            index for index in work
                            if duties[index].shift is not None
                            and policy_applies(data, policy, pid, duties[index].shift,
                                               duties[index].start, duties[index].end)
                        }
                        if work_effective:
                            effective_ids = effective | work_effective
                    for active_required in _effective_checks(required, effective_ids, symbolic=symbolic):
                        yield active_required, later, end


def rest_reaches_workspace(data, last, work):
    period = data.get('workspace')
    if not period:
        return False
    zone = data['organisation']['timezone']
    day = last.start.astimezone(ZoneInfo(zone)).date()
    first = date.fromisoformat(str(period['starts_on']))
    end = date.fromisoformat(str(period['ends_on']))
    # Removing a continuation on the following day can expose a breach in fixed work.
    return day < end and (day + ONE_DAY >= first or work.end > local_midnight(first, zone))


def evaluate_duty_run(data, policy, pid, entries, focus, add):
    rule = policy['definition']['rule']
    duties = [Duty(shift, start, end) for shift, _, start, end in entries]
    if rule['kind'] == REST:
        duties.extend(external_duties(data, pid))
    for required, blockers, rest_start in checks(data, policy, pid, duties):
        # Every row here is assigned. A later duty in the run postpones rest.
        if blockers:
            continue
        involved = [duties[index] for group in required for index in group]
        targets = [duty for duty in involved if duty.session_id in focus]
        target = max(targets, key=lambda duty: (duty.start, duty.end, duty.session_id), default=None)
        first = min(duty.start for duty in involved)
        if rest_start is None:
            if target is None:
                continue
            end = max(duty.end for duty in involved)
            detail = {'maximum': rule['maximum'], 'actual_days': len(required)}
        else:
            # The first duty that consumes rest is the shortest elapsed gap.
            work = min((duties[index] for index in required[-1]),
                       key=lambda duty: (duty.start, duty.end, duty.session_id or ''))
            if target is None and not rest_reaches_workspace(data, duties[required[-2][0]], work):
                continue
            end = max(work.end, target.end) if target else work.end
            detail = {'run_days': rule['run_days'], 'required_hours': rule['hours'],
                      'actual_hours': duration_hours(rest_start, work.start)}
        add(CODES[rule['kind']], policy['name'], target.session_id if target else None,
            pid, first, end, 'error', policy, detail)


def add_duty_run_constraints(model, data, choices, participants, decisions, *, staffing_demand=None):
    """Add duty-run limits; `staffing_demand` collects sessions whose continuation a rule may require."""
    from .solver_provenance import policy_name
    from .validation import named_people

    policies = [policy for policy in data['policies'] if policy['definition']['rule']['kind'] in CODES]
    if not policies:
        return
    shifts = {shift['id']: shift for shift in data['shifts']}
    assigned_before = {(sid, p['person_id']) for sid, shift in shifts.items() for p in shift['participants']}
    people = defaultdict(list)
    for sid, pid in participants:
        row = participants[sid, pid]
        people[pid].append(Duty(shifts[sid], aware(row['start']), aware(row['end'])))
    check_budget = data.get('_check_budget', lambda: None)
    for policy in policies:
        named = named_people(policy['definition']['scope'])
        counted = _counted_policy(data, policy)
        for pid, assigned in people.items():
            check_budget()
            if named is not None and pid not in named:
                continue
            duties = assigned + external_duties(data, pid) if policy['definition']['rule']['kind'] == REST else assigned
            editable = {index for index, duty in enumerate(duties) if (duty.session_id, pid) in decisions}
            if not editable:
                continue
            groups = {}

            def any_chosen(group):
                if group not in groups:
                    terms = [choices[duties[index].session_id, pid] for index in group]
                    if len(terms) == 1:
                        groups[group] = terms[0]
                    else:
                        selected = model.new_bool_var('duty_run_group')
                        model.add_max_equality(selected, terms)
                        groups[group] = selected
                return groups[group]

            for required, blockers, rest_start in checks(data, policy, pid, duties, symbolic=True, counted=counted):
                # A fixed continuation always postpones rest. Keep unchanged
                # fixed breaches visible through protected-work validation.
                if any(index not in editable for index in blockers):
                    continue
                touched = tuple(index for group in required for index in group if index in editable)
                # Preserve a continuation that already prevents a breach. A merely
                # eligible continuation must never force new work on someone with a fixed breach.
                prevent_removal = any((duties[index].session_id, pid) in assigned_before for index in blockers)
                if not touched and not prevent_removal:
                    continue
                unmet = [~any_chosen(group) for group in required if all(index in editable for index in group)]
                name = policy_name(policy, data=data, person_ids=[pid],
                                   session_ids=[duties[index].session_id for index in (*touched, *blockers)],
                                   start=rest_start)
                if not unmet and not prevent_removal:
                    # Every required group has fixed work. Block only a new assignment into this breach.
                    unmet.append(~any_chosen(touched))
                postponed = [choices[duties[index].session_id, pid] for index in blockers]
                if staffing_demand is not None:
                    # Postponing rest may need this person on an already staffed continuation.
                    staffing_demand.update(duties[index].session_id for index in blockers)
                model.add_bool_or(unmet + postponed).with_name(name)

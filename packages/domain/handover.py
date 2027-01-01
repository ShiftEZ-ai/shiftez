"""Qualified handovers shared by manual validation and the assignment model."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice
from zoneinfo import ZoneInfo

from packages.contracts.schemas import MAX_DUTY_DURATION_MINUTES

from .conditions import absolute_values, evaluate, scope_segments
from .generation_scope import pooled_anchor
from .input_manifest import digest
from .time import aware, merge_intervals


def pool_issues(lines, tags):
    """A literal person ceiling is static. Membership of a named group can change."""
    for n, line in enumerate(lines):
        who = line.get('who')
        named = set()

        def possible(condition, person):
            if condition['field'] != 'person_ids':
                return True
            names = absolute_values(condition)
            if names is None or not tags.keys().isdisjoint(names):
                return True
            if person is None:
                named.update(names)
            return evaluate(condition, lambda field: {person})

        # Try an unlisted person first. If they can qualify, no literal ceiling applies.
        if not who or evaluate(who, None, match_line=possible):
            continue
        eligible = (person for person in named if evaluate(who, person, match_line=possible))
        if len(list(islice(eligible, 2))) < 2:
            yield {'field': f'definition.rule.lines.{n}.who', 'code': 'INVALID_RULE_DEFINITION',
                   'message': f'Line {n + 1} needs two different people. Add another person or widen Who.'}


def handover_issue(data, by_id, editable, finding):
    """Explain which bookings prevent repair, including runs stopped before the solver starts."""
    detail = finding['detail']
    ids = detail['affected_shift_ids']
    local = ZoneInfo(data['organisation']['timezone'])
    period = data['workspace']
    protected = editable.isdisjoint(ids)

    def describe(duty):
        if duty['id'] in editable:
            reason = 'editable'
        elif duty.get('workspace_id') and duty['workspace_id'] != period.get('id'):
            from .quotas import linked_draft
            reason = 'fixed draft context' if linked_draft(data, duty['workspace_id']) else 'published'
        elif period.get('base_publication_id') or period.get('status') == 'published':
            reason = 'published'
        else:
            reason = 'locked' if duty['locked'] else 'outside this selection'
        return f"{duty['type_snapshot']['name']} {aware(duty['start']).astimezone(local):%d %b %H:%M} ({reason})"

    clinic = data['services'][detail['service_id']]['name']
    line = f" line {detail['line'] + 1}" if detail.get('line') is not None else ''
    action = 'This run cannot change either duty.' if protected else 'Review the duty times and qualified staff.'
    return {**{k: finding[k] for k in ('code', 'shift_id', 'person_id', 'start', 'end', 'rule_id', 'detail')},
            'protected': protected,
            'message': (f"{clinic} handover{line} from {describe(by_id[ids[0]])} to {describe(by_id[ids[1]])}. "
                        f"{finding['message']} {action}")}


def handover_groups(data, shifts, policy):
    """Join scheduled slots by service, booked place and incoming local day, before looking at staff.

    An absent or closed slot creates no pair. Multiple bookings in a slot are one unresolved
    transfer, including both occurrences of a repeated clock time on the same local date.
    """
    from .validation import session_scope, staffing_applies

    rule = policy['definition']['rule']
    scope = session_scope(policy['definition']['scope'])
    zone = ZoneInfo(data['organisation']['timezone'])
    departures, arrivals = defaultdict(list), defaultdict(list)
    for duty in shifts:
        typ = duty['assignment_type_id']
        if (typ not in (rule['from_type_id'], rule['to_type_id'])
                or rule['service_id'] not in duty['service_ids']
                or data['types'][typ]['department_id'] != policy['department_id']):
            continue
        local = aware(duty['start']).astimezone(zone)
        day, clock = local.date().toordinal(), local.strftime('%H:%M')
        if typ == rule['from_type_id'] and clock == rule['from_start']:
            departures[duty['location_id'], day + rule['from_days_before']].append(duty)
        if typ == rule['to_type_id'] and clock == rule['to_start']:
            arrivals[duty['location_id'], day].append(duty)

    for key, incoming in arrivals.items():
        if key not in departures:
            continue
        # Project the boundary date onto both sides for date and date-set selectors.
        def applies(duty, at):
            return staffing_applies(data, policy, {**duty, 'start': at}, at,
                                    at + timedelta(microseconds=1), scope=scope)

        right = [duty for duty in incoming if applies(duty, aware(duty['start']))]
        # A repeated clock can have two instants. Use the earlier one only to locate a
        # finding unless Where uniquely selects one of the incoming bookings.
        at = min(aware(duty['start']) for duty in right or incoming)
        left = [duty for duty in departures[key] if applies(duty, at)]
        if not left and not right:
            continue
        problem = None
        if not left or not right:
            missing = 'incoming' if not right else 'outgoing'
            problem = (f'Where excludes the {missing} duty. Include both sides of the scheduled handover '
                       'or change the clinic and duty settings.')
        elif len(left) != 1 or len(right) != 1 or aware(left[0]['start']) >= at:
            problem = ('This handover needs one earlier outgoing duty and one incoming duty. '
                       'Check the clinic, place and start times, or narrow Where.')
        yield (left or departures[key]) + (right or incoming), at, problem


def _qualified(data, policy, duty, a, b, attendees, boundaries):
    """Merge adjacent qualifying slices for each person, never across a break or a change of person."""
    from .validation import booked_duty, coverage_eligible, effective_type_definition, participation_coverage_boundaries

    # When selects the transfer once. Only qualifications must continue after that boundary.
    scope = {k: v for k, v in policy['definition']['scope'].items() if k not in ('weekdays', 'start_time', 'end_time')}
    boundary_duty = {**duty, 'start': a}

    definition = effective_type_definition(data, duty)
    check = data.get('_check_budget', lambda: None)
    for participant, intervals in attendees(duty):
        pid = participant['person_id']
        booked = booked_duty(duty, participant)
        check()
        cuts = participation_coverage_boundaries(data, duty, participant, a, b, intervals=intervals)
        for start, end in intervals:
            lo, hi = max(start, a), min(end, b)
            if lo >= hi:
                continue
            segments = scope_segments(data, scope, pid, boundary_duty, lo, hi, extra_points=cuts | boundaries)
            for x, y in merge_intervals((x, y) for x, y, matches in segments
                                        if matches and coverage_eligible(data, booked, definition, pid, x, y)):
                yield pid, x, y, bool(participant.get('overtime'))


def _transfer_id(service, affected):
    return digest([service, affected])


def measured_shortfall(finding):
    """A comparable handover needs a real duty pair and a possible whole-minute observation."""
    detail = finding.get('detail') or {}
    service, duties = detail.get('service_id'), detail.get('affected_shift_ids')
    minimum, observed = detail.get('minimum_minutes'), detail.get('observed_minutes')
    if (finding.get('proven', True) is not True or finding.get('implementation_error')
            or not isinstance(duties, list) or len(duties) != 2 or duties[0] == duties[1]
            or not all(isinstance(v, str) and v for v in (
                service, *duties, finding.get('rule_id'), finding.get('start'), finding.get('end')))
            or finding.get('shift_id') not in duties or detail.get('transfer_id') != _transfer_id(service, duties)
            or type(minimum) is not int or type(observed) is not int
            or not 0 <= observed < minimum <= MAX_DUTY_DURATION_MINUTES):
        return False
    try:
        return aware(finding['end']) - aware(finding['start']) >= timedelta(minutes=observed)
    except (ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class Handover:
    policy: dict
    anchor: str
    ids: tuple[str, ...]
    start: datetime
    end: datetime
    problem: str | None
    sides: tuple

    def detail(self):
        # Keep keys bounded for unresolved slots with many competing bookings.
        service = self.policy['definition']['rule']['service_id']
        affected = sorted(self.ids) if self.problem else list(self.ids)
        return {'service_id': service, 'affected_shift_ids': affected, 'transfer_id': _transfer_id(service, affected)}

    def observed(self):
        """Longest uninterrupted meeting between distinct people, in elapsed time."""
        longest = timedelta()
        # At each new start only the two latest ends per side matter. The furthest
        # end might belong to the same person, in which case use the other one.
        latest = [{}, {}]
        for start, end, side, pid in sorted((a, b, i, pid) for i, rows in enumerate(self.sides) for pid, a, b, _ in rows):
            for other, until in latest[1 - side].items():
                if other != pid:
                    longest = max(longest, min(end, until) - start)
            ends = latest[side]
            ends[pid] = max(end, ends.get(pid, end))
            if len(ends) > 2:
                del ends[min(ends, key=ends.get)]
        return longest

    def windows(self):
        """A meeting can start at the later of the two qualifying starts. No per-minute grid."""
        duration = timedelta(minutes=self.policy['definition']['rule']['minutes'])

        def qualifying_modes(side, start):
            people = defaultdict(set)
            for pid, x, y, overtime in side:
                if x <= start and start + duration <= y:
                    people[pid].add(overtime)
            return people

        for start in sorted({x for side in self.sides for _, x, y, _ in side if y - x >= duration}):
            left, right = (qualifying_modes(side, start) for side in self.sides)
            if left and right and len(left.keys() | right.keys()) >= 2:
                yield left, right


def handovers(data, shifts, focus, selected, attendees, *, touched=None, inputs=None):
    """Duty-side obligations survive even when nobody qualifies or the sessions only touch."""
    from .validation import coverage_boundary_inputs

    policies = [p for p in data['policies'] if p['definition']['rule']['kind'] == 'handover_overlap']
    if not policies:
        return
    authority, _ = inputs if inputs is not None else coverage_boundary_inputs(data)
    for policy in policies:
        for duties, start, problem in handover_groups(data, shifts, policy):
            ids = tuple(duty['id'] for duty in duties)
            if touched is not None and touched.isdisjoint(ids):
                continue
            anchor = pooled_anchor(ids, selected, focus)
            if anchor is None:
                continue
            end = start if problem else max(start, min(aware(duty['end']) for duty in duties))
            sides = ()
            if start < end:
                boundaries = set(authority[bisect_right(authority, start):bisect_left(authority, end)])
                sides = tuple(list(_qualified(data, policy, duty, start, end, attendees, boundaries)) for duty in duties)
            yield Handover(policy, anchor, ids, start, end, problem, sides)

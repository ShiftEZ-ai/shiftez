"""Shared classification for reasoned manual assignment overrides."""

from packages.contracts.schemas import NEVER_OVERRIDDEN, safety_rule
from .conditions import reported_rule_id
from .fairness import AWAY
from .time import aware, overlaps

REASON_ALLOWED_AVAILABILITY = AWAY | {'protected_time'}
ZERO_LIMIT_FINDING_CODES = frozenset({'QUOTA_ABOVE_MAXIMUM', 'MAX_DUTIES', 'MAX_HOURS',
                                     'CONSECUTIVE_DAYS', 'CONSECUTIVE_WEEKENDS'})
# Hard safety, eligibility, overlap, and structural constraints are never overrideable by a manual reason,
# even if a caller or stored policy tries to forge exception_allowed=True.
NEVER_OVERRIDE_CODES = frozenset({
    'TIME_OVERLAP', 'NOT_ELIGIBLE', 'PERSON_INACTIVE', 'MEMBERSHIP_MISSING',
    'RANK_NOT_ALLOWED', 'ELIGIBILITY_MISSING', 'RESTRICTION', 'MIN_REST',
    'FORBIDDEN_TRANSITION', 'CONSECUTIVE_DUTY_DAYS', 'REST_AFTER_DUTY_RUN',
    'SUPERVISOR_SCOPED_CAPACITY', 'SUPERVISION_RANK', 'SUPERVISOR_CAPACITY',
    'SUPERVISION_GAP', 'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING',
    'SCOPED_PARTICIPANT_LIMIT', 'MAXIMUM_PARTICIPANTS', 'LEAD_GAP',
    'LEAD_NOT_QUALIFIED', 'HANDOVER_OVERLAP', 'HANDOVER_AMBIGUOUS',
    'USUAL_ASSIGNEES_FIXED', 'CALENDAR_CLOSED', 'POOLED_RESOURCE_CAPACITY',
    'SUPERVISION_UNCONFIGURED', 'SUPERVISOR_SELECTION_INVALID',
    'EXTERNAL_CLASSIFICATION_UNKNOWN', 'EXTERNAL_LOCATION_UNKNOWN',
    'PARTICIPATION_INVALID', 'FULL_ASSIGNMENT_REQUIRED',
})


def has_override_reason(participant) -> bool:
    """Whether a participant dict or raw reason carries a valid audited override reason."""
    reason = participant.get('override_reason') if isinstance(participant, dict) else participant
    return isinstance(reason, str) and len(reason.strip()) >= 3


def standing_override_reason(shift_id, participant, overlap_pairs=()):
    """The stored reason of a booking, or None. A booking that overlaps another duty is never excused by its reason."""
    reason = participant.get('override_reason')
    if not has_override_reason(reason) or (shift_id, participant['person_id']) in overlap_pairs:
        return None
    return reason


def _person_availability(data, person_id):
    indexed = data.get('_person_rows')
    rows = data.get('availability', ())
    if indexed is not None:
        source_lengths = getattr(indexed, 'source_lengths', None)
        if source_lengths is None or source_lengths.get('availability') == len(rows):
            return indexed.get('availability', {}).get(person_id, ())
    return [row for row in rows if row.get('person_id') == person_id]


def availability_rows_overrideable(data, person_id, start, end, *, require_match=False, availability_id=None) -> bool:
    """Every overlapping availability record must be admissible (an external commitment stays a hard blocker)."""
    start, end = aware(start), aware(end)
    rows = [row for row in _person_availability(data, person_id)
            if overlaps(start, end, aware(row['start']), aware(row['end']))]
    if require_match and not rows:
        return False
    if not all(row.get('kind') in REASON_ALLOWED_AVAILABILITY for row in rows):
        return False
    return availability_id is None or any(row.get('id') == availability_id for row in rows)


def booking_stays_allowed(data, shift, participant, exclusions) -> bool:
    """Whether an unlocked existing booking with a typed reason may stay as booked despite candidate exclusions."""
    if not has_override_reason(participant):
        return False
    a, b = aware(shift['start']), aware(shift['end'])
    if aware(participant['start']) != a or aware(participant['end']) != b:
        return False
    for row in exclusions:
        code = row['code']
        if code in {'EXTERNAL_ROTATION', 'OVERTIME_NOT_ALLOWED'}:
            continue
        if code == 'UNAVAILABLE' and availability_rows_overrideable(
                data, participant['person_id'], a, b, require_match=False):
            continue
        return False
    return True


def _mandatory_zero_limit(finding) -> bool:
    # Read the limit the validator applied (the resolved catalogue line, prorated), not the
    # policy's top-level definition: per-person/rank lines carry their own numbers.
    detail = finding.get('detail') or {}
    limit = detail.get('amount') if finding.get('code') == 'QUOTA_ABOVE_MAXIMUM' else detail.get('maximum')
    return finding.get('severity') == 'error' and limit is not None and limit == 0


def _matching_policies(data, finding):
    rule_id = finding.get('rule_id')
    if not rule_id:
        return []
    policies = data.get('_active_policies')
    if policies is None:
        policies = data.get('policies') or ()
    matched = [p for p in policies
               if rule_id in (p.get('id'), p.get('_source_policy_id'))]
    if not matched:
        return []
    detail = finding.get('detail') or {}
    line = detail.get('line')
    slot = detail.get('slot')
    if line is not None or slot is not None:
        exact = [p for p in matched
                 if (line is None or (p.get('template_line') or {}).get('line') == line)
                 and (slot is None or (p.get('template_line') or {}).get('slot') == slot)]
        if exact:
            return exact
    return matched


def _is_safety_policy(policy) -> bool:
    defn = policy.get('definition') or {}
    if safety_rule(defn):
        return True
    rule = defn.get('rule') or {}
    return rule.get('kind') in NEVER_OVERRIDDEN


def policy_override_allowed(data, finding) -> bool:
    """Whether a finding's non-safety mandatory policy explicitly permits an audited manual override."""
    code = finding.get('code')
    if not code or code in NEVER_OVERRIDE_CODES or finding.get('severity') != 'error':
        return False
    matched = _matching_policies(data, finding)
    if not matched:
        return False
    if any(_is_safety_policy(p) for p in matched):
        return False
    return any(bool((p.get('definition') or {}).get('exception_allowed')) for p in matched)


def retained_override_reason(previous, person_id, start, end):
    """The stored reason an edit of one duty keeps: only while the same person stays on it at the same times.

    `previous` holds that duty's own bookings before the edit, by person (saved rows or their records)."""
    prior = previous.get(person_id)
    if prior is None:
        return None
    booked = prior if isinstance(prior, dict) else {key: getattr(prior, key) for key in ('start', 'end', 'override_reason')}
    if (aware(booked['start']), aware(booked['end'])) != (aware(start), aware(end)):
        return None
    return booked.get('override_reason')


def limit_override_allowed(data, policy, code) -> bool:
    """Whether a stored reason can excuse this rule line at all: a mandatory, non-safety line that allows exceptions."""
    line = policy.get('template_line') or {}
    return policy_override_allowed(data, {
        'code': code, 'severity': 'error' if policy['definition']['severity'] == 'mandatory' else 'warning',
        'rule_id': reported_rule_id(policy), 'detail': {k: line[k] for k in ('line', 'slot') if k in line}})


def limit_excuse(data, policy, code, overlap_pairs=()):
    """The one test of which bookings a personal limit leaves out of its count, for the check and for CP-SAT.

    A booking is left out only when it is kept, that person's own place has a stored reason, and the rule allows
    exceptions. A colleague's reason, a new place, and a safety rule or one without exceptions never leave work out."""
    allowed = None

    def excused(shift_id, participant, *, kept=True):
        nonlocal allowed
        if not kept or standing_override_reason(shift_id, participant, overlap_pairs) is None:
            return False
        if allowed is None:
            allowed = limit_override_allowed(data, policy, code)
        return allowed
    return excused


def assignment_reason_allowed(data, finding) -> bool:
    """Whether a typed reason may admit this manual blocker (availability or exception_allowed non-safety policy)."""
    code = finding.get('code')
    if not code or code in NEVER_OVERRIDE_CODES or finding.get('kind') == 'NOT ELIGIBLE':
        return False
    person_id = finding.get('person_id')
    start, end = finding.get('start'), finding.get('end')
    if not person_id or not start or not end:
        return False
    start, end = aware(start), aware(end)
    if code == 'EXTERNAL_ROTATION':
        from .validation import rotation_blocks  # the validator's own away-rotation test (organisation timezone)
        return rotation_blocks(data, person_id, start, end)
    if code == 'UNAVAILABLE':
        return availability_rows_overrideable(data, person_id, start, end,
                                              require_match=True,
                                              availability_id=finding.get('availability_id'))
    if finding.get('severity') != 'error':
        return False
    matched = _matching_policies(data, finding)
    if any(_is_safety_policy(p) for p in matched):
        return False
    if matched and any(bool((p.get('definition') or {}).get('exception_allowed')) for p in matched):
        return True
    if code in ZERO_LIMIT_FINDING_CODES:
        return _mandatory_zero_limit(finding)
    return False


def assignment_override_allowed(data, finding, *, change_list=False) -> bool:
    """Whether this workspace's assign command may admit the finding with a reason."""
    return not change_list and assignment_reason_allowed(data, finding)

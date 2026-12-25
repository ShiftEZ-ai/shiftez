"""Substance identity for before/after findings; citations remain available for audit."""
from .input_manifest import digest
from .validation import finding_observations


def finding_substance(value):
    """Keep code, severity, person(s), session(s), start/end/window, outside_rota and
    obligation detail: required/limit/maximum/amount/actual/available, metric,
    comparison, slot, count_bucket, capability, supervision, exception and other
    constraint facts (including quota_bound and rule_severity/strength). Unknown facts stay keyed.

    At the finding and its detail only, exclude citing rule_id, line/line_id and
    precedence rule_tier, display message/key,
    cause/fix_hints/proration/display decorations, and grouped derived_findings. Deeper values stay intact.
    finding_index expands those children into independent substance observations.
    """
    if isinstance(value, dict):
        ignored = {'finding_key', 'evidence_state', 'rule_id', 'rule_version', 'remediation_type', 'line', 'line_id', 'rule_tier', 'message', 'key',
                   'cause', 'fix_hints', 'proration', 'display', 'derived_findings'}
        if value.get('code') == 'UNAVAILABLE':
            ignored |= {'classification', 'leave_shift_ids'}  # Optional leave explanation, not another absence.
        substance = {k: v for k, v in value.items() if k not in ignored}
        if value.get('code') == 'UNAVAILABLE' and substance.get('detail'):
            substance['detail'] = {k: v for k, v in substance['detail'].items()
                                   if k not in {'classification', 'leave_shift_ids'}} or None
        if isinstance(substance.get('detail'), dict):
            if substance['detail'].get('quota_bound'):
                ignored.add('live_zero')  # The bound keeps its effective span; this marker cites the live source.
            if value.get('code') == 'BALANCE_GOAL' and substance['detail'].get('quota_bounds'):
                ignored.add('goal_id')  # The navigation key cites the policy and lines.
            substance['detail'] = {k: v for k, v in substance['detail'].items() if k not in ignored}
        return substance
    if isinstance(value, list):
        return [finding_substance(v) for v in value]
    return value


def finding_key(finding):
    return digest(finding_substance(finding))


def observation_key(finding):
    """`finding_key` of one checked constraint, without the candidate list a comparison leaves out."""
    return finding_key({k: v for k, v in finding.items() if k not in {'candidates', 'change'}})


def already_published(check):
    """Tells of a finding of this check whether the published rota has it already: every part of it, as bad or worse.

    The server's one answer (planning.revalidate): the gates, the Fix list and the page read it here. A check without it,
    from before or of any other rota, has none."""
    known = set(check.get('already_published') or ())
    return lambda finding: bool(known) and all(
        observation_key(row) in known for row in finding_observations({'findings': [finding]}) if row.get('severity') == 'error')


# Which of these broke the order of turns is not told to staff, so they are one finding to everyone.
DUTY_TURN_CODES = frozenset({'DUTY_ALTERNATION_PRIORITY', 'DUTY_ALTERNATION_SPLIT', 'DUTY_ALTERNATION_ORDER'})


def public_finding_key(finding):
    """The one `finding_key` every reader gets: planners, staff, the fix list and exports.

    It hashes the issue identity only (kind, rule, session, person and start), which a staff member's own row already
    shows. Measures, colleagues and other detail stay out: a hash of them would let a reader check guesses, and would
    rename the finding whenever a shortfall changes. `finding_key` above compares that substance and is not published.
    """
    from .rota_summary import issue_key
    if finding.get('code') in DUTY_TURN_CODES:
        finding = {**finding, 'code': 'DUTY_TURNS', 'shift_id': None}
    return digest(issue_key(finding))


def without_finding_keys(value):
    """A copy to compare with a check stored before findings carried their key, which only repeats other fields."""
    if isinstance(value, dict):
        return {k: without_finding_keys(v) for k, v in value.items() if k != 'finding_key'}
    if isinstance(value, list):
        return [without_finding_keys(v) for v in value]
    return value


def names_finding(key, finding):
    """Whether a request's `finding_key` means this finding: the published key, or the issue key a cause list holds."""
    from .rota_summary import issue_key
    return key in (public_finding_key(finding), issue_key(finding))


def citation(finding):
    detail = finding.get('detail') or {}
    line = detail.get('line')
    return {'rule_id': finding.get('rule_id'), 'line_id': detail.get('line_id'),
            'line_number': line + 1 if isinstance(line, int) else None}


def finding_index(validation):
    """One outcome per substance; keep the visible primary citation over grouped duplicates."""
    indexed = {}
    for finding in finding_observations(validation):
        key = finding_key(finding)
        if key not in indexed or citation(indexed[key]) == citation(finding):
            indexed[key] = finding
    return indexed


def recited_findings(before, after):
    """Unchanged outcomes with a changed citation, in stable before-observation order."""
    result = []
    for key, previous in before.items():
        if key not in after:
            continue
        old, new = citation(previous), citation(after[key])
        if old != new:
            result.append({'finding_key': key, 'code': previous['code'],
                **{k: previous.get(k) for k in ('person_id', 'shift_id', 'start', 'end')},
                **{f'{k}_before': v for k, v in old.items()},
                **{f'{k}_after': v for k, v in new.items()}})
    return result

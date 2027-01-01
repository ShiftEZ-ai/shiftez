"""Observed saved-assignment changes, independent of search feasibility proof."""
from datetime import date, timedelta
from typing import get_args
from zoneinfo import ZoneInfo

from .feasibility import compare_findings
from .finding_identity import names_finding
from .rota_summary import issue_key
from .time import DEFAULT_TIME_ZONE, aware
from .validation import finding_observations


def observed_effect(before, after):
    def phase(validation):
        findings = validation.get('findings', [])
        return {'status': 'requirements_conflict' if findings else 'candidate_feasible',
                'findings': findings, 'diagnostics': [], 'candidate_evidence': []}
    baseline, proposed = phase(before), phase(after)
    def delta(severities):
        forward = compare_findings(baseline, proposed, severities=severities, protect_intervals=False)
        reverse = compare_findings(proposed, baseline, severities=severities, protect_intervals=False)
        complete = forward['comparison_complete'] and reverse['comparison_complete']
        return ({'clears': sum(finding['change'] == 'new' for finding in reverse['new_or_worse_findings']) if complete else 0,
                 'adds': len(forward['new_or_worse_findings'])}, forward['recited'], complete)
    mandatory, mandatory_recited, mandatory_complete = delta(('error',))
    advisory, advisory_recited, advisory_complete = delta(('warning',))
    complete = mandatory_complete and advisory_complete and all(
        (v.get('quota_report') or {}).get('complete', True) and
        not any(f.get('implementation_error') or f.get('proven') is False for f in finding_observations(v))
        for v in (before, after))
    clears, adds = (mandatory[key] + advisory[key] for key in ('clears', 'adds'))
    return {'status': 'ready' if complete else 'unresolved', 'clears': clears, 'adds': adds,
            'mandatory': mandatory, 'advisory': advisory,
            'recited': mandatory_recited + advisory_recited,
            'effect': 'adds' if adds else 'clears' if clears else 'no_change',
            'summary': (' · '.join(f'{word} {count} problem' + ('s' if count != 1 else '')
                                   for word, count in (('Adds', adds), ('Clears', clears)) if count)
                        or 'No change') if complete else 'Check incomplete'}


_QUOTA_NON_NUMERIC_CODES = frozenset({
    'QUOTA_PAIR_UNRESOLVED', 'QUOTA_PRORATION_UNRESOLVED', 'QUOTA_CONTEXT_MISSING', 'QUOTA_SCOPE_LIMIT',
    'QUOTA_TIME_AMBIGUOUS', 'QUOTA_PRESENCE_INVALID', 'TARGET_OVERRIDE_STALE',
})


def _adjustment_field(adjustment, key):
    return adjustment.get(key) if isinstance(adjustment, dict) else getattr(adjustment, key, None)


def _field_numeric_bounds(kind, field):
    """Canonical [lo, hi] numeric bounds for a primitive rule field from contracts."""
    from packages.contracts.rule_catalogue import _MODELS
    from packages.contracts.schemas import QUOTA_AMOUNT_MAX

    lo, hi = 0, QUOTA_AMOUNT_MAX
    model = _MODELS.get(kind)
    info = model.model_fields.get(field) if model else None
    if info is None:
        return lo, hi
    ann = info.annotation
    args = get_args(ann)
    int_only = ann is int or (int in args and float not in args)
    for meta in getattr(info, 'metadata', ()):
        if (val := getattr(meta, 'ge', None)) is not None:
            lo = max(lo, val)
        if (val := getattr(meta, 'gt', None)) is not None:
            lo = max(lo, val + (1 if int_only else 0.01))
        if (val := getattr(meta, 'le', None)) is not None:
            hi = min(hi, val)
        if (val := getattr(meta, 'lt', None)) is not None:
            hi = min(hi, val - (1 if int_only else 0.01))
    return lo, hi


def probe_amounts_for_adjustment(policy, adjustment, *, remaining=()):
    """Most permissive valid number(s) for this adjustment from schema/line bounds, excluding the current amount."""
    if not policy or _adjustment_field(adjustment, 'mode') != 'set':
        return []
    from packages.contracts.rule_catalogue import catalogue_entry, slot_for_number, workload_settings
    from .rule_map import NUMBERS, NUMERIC_LIMITS

    rule = policy['definition']['rule']
    line_id = _adjustment_field(adjustment, 'line_id')
    number = _adjustment_field(adjustment, 'number')
    current = _adjustment_field(adjustment, 'amount')
    sibling_lo = sibling_hi = None
    kind = field = direction = None

    def normalized_line(row):
        if rule.get('id') == 'workload_limit' and row.get('measure') and row.get('period') and not row.get('settings'):
            return {**row, 'settings': workload_settings(
                row['measure'], row['period'], row.get('settings'), row.get('numbers') or {}, row.get('source_bindings'))}
        return row

    if line_id:
        if rule.get('kind') != 'catalogue':
            return []
        line = next((row for row in rule.get('lines') or []
                     if row.get('_source_identity', row['id']) == line_id), None)
        if line is None or number not in (line.get('numbers') or {}):
            return []
        line = normalized_line(line)
        catalogue = catalogue_entry(rule['id'], rule.get('catalogue_version', 1))
        slot = slot_for_number(catalogue, number, rule, line, line['numbers'])
        kind, field = slot.get('kind'), slot.get('field')
        min_val = (line['numbers'].get('min') or {}).get('value')
        max_val = (line['numbers'].get('max') or {}).get('value')
        target_val = (line['numbers'].get('target') or {}).get('value')
        if number == 'max':
            direction = 'up'
            lows = [v for v in (min_val, target_val) if v is not None]
            sibling_lo = max(lows) if lows else None
        elif number == 'min':
            direction = 'down'
            highs = [v for v in (target_val, max_val) if v is not None]
            sibling_hi = min(highs) if highs else None
        else:
            direction = 'both'
            sibling_lo, sibling_hi = min_val, max_val
    elif rule.get('kind') == 'catalogue':
        lines = rule.get('lines') or []
        if len(lines) != 1 or len(lines[0].get('numbers') or {}) != 1:
            return []
        line = normalized_line(lines[0])
        key = next(iter(line['numbers']))
        catalogue = catalogue_entry(rule['id'], rule.get('catalogue_version', 1))
        slot = slot_for_number(catalogue, key, rule, line, line['numbers'])
        kind, field = slot.get('kind'), slot.get('field')
        direction = 'up' if key == 'max' else 'down' if key == 'min' else 'both'
    else:
        kind = rule.get('kind')
        field = NUMBERS.get(kind, (None, None, None))[0]
        if kind == 'block_quota':
            comp = rule.get('comparison')
            direction = 'up' if comp == 'maximum' else 'down' if comp == 'minimum' else 'both'
        elif kind in NUMERIC_LIMITS or field == 'maximum':
            direction = 'up'
        elif field == 'minimum':
            direction = 'down'
        else:
            direction = 'both'

    if not kind or not field:
        return []
    lo, hi = _field_numeric_bounds(kind, field)
    if sibling_lo is not None:
        lo = max(lo, sibling_lo)
    if sibling_hi is not None:
        hi = min(hi, sibling_hi)
    if lo > hi:
        return []

    candidates = [hi] if direction == 'up' else [lo] if direction == 'down' else [hi, lo]
    if direction == 'both':
        for finding in remaining:
            actual = (finding.get('detail') or {}).get('actual')
            if isinstance(actual, (int, float)) and lo <= actual <= hi:
                candidates.append(actual)
    deduped = []
    for value in candidates:
        if current is not None and value == current:
            continue
        if value not in deduped:
            deduped.append(value)
    return deduped


def target_row_findings(before_validation, before_fix_list, *, cause_id=None, finding_keys=(), policy=None, adjustment=None):
    """Identify the exact row this adjustment was opened from (cause_id > finding_keys > active scope blockers)."""
    before_obs = list(finding_observations(before_validation))
    causes = (before_fix_list or {}).get('causes') or []

    if cause_id:
        cause = next((c for c in causes if c.get('id') == cause_id), None)
        if cause is not None:
            keys = set(cause.get('finding_keys') or ())
            matched = [f for f in before_obs if issue_key(f) in keys or any(names_finding(k, f) for k in keys)]
            must_only = cause.get('level') == 'must'
            if must_only:
                errors = [f for f in matched if f.get('severity') == 'error']
                if errors:
                    matched = errors
            return cause['id'], matched, must_only
        if not finding_keys:
            return None, [], True

    if finding_keys:
        keys = set(finding_keys)
        matched = [f for f in before_obs if issue_key(f) in keys or any(names_finding(k, f) for k in keys)]
        if not matched:
            return None, [], True
        must_only = any(f.get('severity') == 'error' for f in matched)
        if must_only:
            matched = [f for f in matched if f.get('severity') == 'error']
        return None, matched, must_only

    if not policy or adjustment is None:
        return None, [], True
    rule_id = policy.get('id')
    person_id = _adjustment_field(adjustment, 'person_id')
    line_id = _adjustment_field(adjustment, 'line_id')
    number = _adjustment_field(adjustment, 'number')
    line_index = None
    if line_id and policy['definition']['rule'].get('kind') == 'catalogue':
        lines = policy['definition']['rule'].get('lines') or []
        line_index = next((idx for idx, row in enumerate(lines)
                           if row.get('_source_identity', row.get('id')) == line_id), None)
    matched = []
    for finding in before_obs:
        if finding.get('severity') != 'error' or finding.get('rule_id') != rule_id:
            continue
        if person_id and finding.get('person_id') != person_id:
            continue
        detail = finding.get('detail') or {}
        if line_id:
            same_line = detail.get('line_id') == line_id or (line_index is not None and detail.get('line') == line_index)
            if not same_line:
                continue
        if number and detail.get('slot'):
            if number not in str(detail['slot']).split('+'):
                continue
        matched.append(finding)
    if not matched:
        return None, [], True
    matched_keys = {issue_key(f) for f in matched}
    matching_causes = [c['id'] for c in causes if matched_keys & set(c.get('finding_keys') or ())]
    return (matching_causes[0] if len(matching_causes) == 1 else None), matched, True


def remaining_target_findings(after_validation, after_fix_list, *, target_cause_id, target_findings, must_only):
    """Findings keeping the target row standing after an adjustment, and whether the cause row itself remains."""
    target_keys = {issue_key(f) for f in target_findings}
    after_obs = list(finding_observations(after_validation))
    remaining = [f for f in after_obs
                 if issue_key(f) in target_keys and (not must_only or f.get('severity') == 'error')]
    after_cause = (next((c for c in (after_fix_list or {}).get('causes') or [] if c.get('id') == target_cause_id), None)
                   if target_cause_id else None)
    if after_cause is not None:
        seen = {issue_key(f) for f in remaining}
        cause_keys = set(after_cause.get('finding_keys') or ())
        for finding in after_obs:
            key = issue_key(finding)
            if key in cause_keys and key not in seen and (not must_only or finding.get('severity') == 'error'):
                remaining.append(finding)
                seen.add(key)
    return remaining, after_cause is not None


def _outside_adjustment_dates(remaining, adjustment, timezone):
    starts_on = _adjustment_field(adjustment, 'starts_on')
    ends_on = _adjustment_field(adjustment, 'ends_on')
    if not starts_on or not ends_on:
        return False
    start_day = starts_on if isinstance(starts_on, date) else date.fromisoformat(str(starts_on))
    end_day = ends_on if isinstance(ends_on, date) else date.fromisoformat(str(ends_on))
    tz = ZoneInfo(timezone or DEFAULT_TIME_ZONE)
    for finding in remaining:
        raw_start = (finding.get('window') or {}).get('start') or finding.get('start')
        raw_end = (finding.get('window') or {}).get('end') or finding.get('end')
        if not raw_start:
            continue
        f_start = aware(raw_start).astimezone(tz).date()
        f_end = (aware(raw_end) - timedelta(microseconds=1)).astimezone(tz).date() if raw_end else f_start
        if f_start < start_day or f_end >= end_day:
            return True
    return False


def no_number_next_step(remaining, *, adjustment=None, timezone=None):
    """Name the real step that clears a row no adjustment number can remove."""
    codes = {finding.get('code') for finding in remaining}
    if 'EXTERNAL_CLASSIFICATION_UNKNOWN' in codes:
        return ('It comes from work recorded outside this rota — update or retract that external commitment '
                'under People › Leave (or Leave & availability), move this person’s duty on the schedule, '
                'or use Change the department rule….')
    if 'EXTERNAL_LOCATION_UNKNOWN' in codes:
        return ('It comes from work recorded outside this rota without a known place — update or retract that '
                'external commitment under People › Leave (or Leave & availability), or move this person’s duty '
                'on the schedule.')
    if 'SUPERVISOR_REQUIRED' in codes:
        return 'Open the session on the schedule and select a supervisor for this person’s duty.'
    if 'QUOTA_STRUCTURAL_SHORTFALL' in codes:
        return 'Add matching sessions, widen who can work them under People, or use Change the department rule….'
    if codes & _QUOTA_NON_NUMERIC_CODES:
        return 'Check this person’s dates and sessions or use Change the department rule….'
    if _outside_adjustment_dates(remaining, adjustment, timezone):
        return ('These adjustment dates do not cover the affected period — widen the dates on this form, '
                'move the duties on the schedule, or use Change the department rule….')
    return 'Change the affected duties on the schedule or use Change the department rule….'


def evaluate_adjustment_row_effect(before_validation, before_fix_list, after_validation, after_fix_list, *,
                                   effect_status, cause_id=None, finding_keys=(), policy=None, adjustment=None,
                                   try_amount=None, timezone=None):
    """Server verdict on whether this adjustment clears the row it was opened from, and whether any number can."""
    mode = _adjustment_field(adjustment, 'mode')
    if mode == 'clear':
        return None
    target_cause_id, target_findings, must_only = target_row_findings(
        before_validation, before_fix_list, cause_id=cause_id, finding_keys=finding_keys,
        policy=policy, adjustment=adjustment)
    if not target_findings and target_cause_id is None:
        return None
    if effect_status != 'ready':
        return {'status': 'unresolved', 'clears_row': False, 'can_clear_with_number': True,
                'message': 'The check could not be completed, so whether this number clears the row is not confirmed.',
                'next_step': None}
    remaining, cause_present = remaining_target_findings(
        after_validation, after_fix_list, target_cause_id=target_cause_id,
        target_findings=target_findings, must_only=must_only)
    if not remaining and not cause_present:
        return {'status': 'clears_row', 'clears_row': True, 'can_clear_with_number': True,
                'message': None, 'next_step': None}

    extreme_remaining = remaining
    if mode == 'set' and try_amount is not None:
        for candidate in probe_amounts_for_adjustment(policy, adjustment, remaining=remaining):
            trial = try_amount(candidate, need_fix_list=target_cause_id is not None)
            if trial is None:
                continue
            trial_validation, trial_fix_list = trial
            trial_remaining, trial_present = remaining_target_findings(
                trial_validation, trial_fix_list, target_cause_id=target_cause_id,
                target_findings=target_findings, must_only=must_only)
            if not trial_remaining and not trial_present:
                return {'status': 'does_not_clear_row', 'clears_row': False, 'can_clear_with_number': True,
                        'message': 'This number would not clear the row it was opened from.',
                        'next_step': None}
            if trial_remaining:
                extreme_remaining = trial_remaining

    return {'status': 'no_number_clears_row', 'clears_row': False, 'can_clear_with_number': False,
            'message': 'No number can clear the row it was opened from.',
            'next_step': no_number_next_step(extreme_remaining, adjustment=adjustment, timezone=timezone)}

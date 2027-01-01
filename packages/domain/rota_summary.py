"""Rota counts in explicit units, shared by every projection of a stored check."""

from .recurrence import inactive
from datetime import date, timedelta
from zoneinfo import ZoneInfo
import hashlib
import json
import math
from .quotas import QUOTA_DEVIATION_CODES, rounding_words
from .time import DEFAULT_TIME_ZONE, aware


def contract_cause_sentence(codes, family, fallback):
    """Use the plain contract message unless a family deliberately owns the wording."""
    if family in {'coverage', 'fairness', 'leave_conflict', 'supervision'}:
        return fallback
    from packages.contracts.schemas import FINDING_MESSAGES
    messages = [FINDING_MESSAGES[code] for code in sorted(codes) if code in FINDING_MESSAGES]
    return ' '.join(dict.fromkeys(messages)) if len(messages) == len(codes) and messages else fallback


def issue_key(finding):
    # A quota deviation belongs to its person and window. The session it cites, when only one duty counts, is evidence
    # that comes and goes as duties change, so it must not split or rename the issue.
    session = None if finding.get('code') in QUOTA_DEVIATION_CODES.values() else finding.get('shift_id')
    values = [str(value or '') for value in (finding.get('code'), finding.get('rule_id'), session,
                                             finding.get('person_id'), finding.get('start'))]
    if finding.get('code') == 'CATALOGUE_VALIDITY_CHANGED':
        values.extend(str((finding.get('detail') or {}).get(k) or '') for k in ('catalogue', 'record_id'))
    if finding.get('code') == 'PLACE_CAPACITY_INCREASED':
        values.append(str((finding.get('detail') or {}).get('resource_id') or ''))
    if transfer := (finding.get('detail') or {}).get('transfer_id'):
        values.append(transfer)
    return '|'.join(values)


def before_turn(finding):
    """The finding as it was before engine 116 where it stood on the duty of the other rota (#4891), else None."""
    detail = dict(finding.get('detail') or {})
    stood_on = detail.pop('stood_on', None)
    return stood_on and {**finding, 'shift_id': stood_on, 'detail': detail}


def acceptance(accepted, finding):
    """The stored acceptance of an issue. `accepted`: the rows by their key. One stored before the finding turned holds
    under the key it had then; new ones are stored under `issue_key`. Every reader of accepted issues asks here, or
    `fix_list`, which also compares the evidence of a gap that was accepted with a reason."""
    earlier = before_turn(finding)
    return accepted.get(issue_key(finding)) or (accepted.get(issue_key(earlier)) if earlier else None)


def accepted_by_key(accepted_issues):
    return {a['key'] if isinstance(a, dict) else a: a for a in accepted_issues or ()}


def submission_prerequisite(session_count):
    """Recorded sessions are required for submission; unknown historical counts are not inferred from cover."""
    if session_count == 0:
        return {'code': 'EMPTY_WORKSPACE', 'message': 'Add a session before submitting', 'action': 'add_session'}
    return None


def _collect_capability_ids(node, out):
    if isinstance(node, list):
        for child in node:
            _collect_capability_ids(child, out)
        return
    if not isinstance(node, dict):
        return
    if node.get('field') in {'capability_id', 'capability_ids'}:
        for val in node.get('values') or ():
            if isinstance(val, str) and val:
                out.add(val)
    cid = node.get('capability_id')
    if isinstance(cid, str) and cid:
        out.add(cid)
    cids = node.get('capability_ids')
    if isinstance(cids, list):
        for val in cids:
            if isinstance(val, str) and val:
                out.add(val)
    for key in ('conditions', 'any', 'all', 'who', 'scope', 'rule', 'requirements', 'capabilities', 'supervision', 'team_lead'):
        if key in node:
            _collect_capability_ids(node[key], out)


def _referenced_capability_names(data, shifts, active_policies=()):
    """Names of capabilities actually referenced by these sessions or active rules; never persist unused catalogue IDs."""
    raw_caps = data.get('capabilities') or {}
    if not raw_caps:
        return {}
    used = set()
    types = data.get('types') or {}
    for shift in shifts:
        type_row = shift.get('type_snapshot') or types.get(shift.get('assignment_type_id')) or {}
        if isinstance(type_row, dict):
            _collect_capability_ids(type_row.get('definition'), used)
    for policy in active_policies:
        if isinstance(policy, dict):
            _collect_capability_ids(policy.get('definition'), used)
            _collect_capability_ids(policy.get('template_line'), used)
    return {
        cid: name
        for cid in sorted(used)
        if isinstance((cap := raw_caps.get(cid)), dict) and (name := cap.get('name') or '')
    }


def fix_list_context(data):
    """Small presentation/source receipt; no second rule resolver or private absence text."""
    from .conditions import active_rules, _requirements, PERSON_FIELDS, reported_rule_id
    from packages.contracts.rule_catalogue import catalogue_entry, RULE_CATALOGUE_V2, entry_kinds
    from packages.contracts.schemas import NEVER_OVERRIDDEN, safety_rule
    from .rule_map import adjustable as rule_adjustable
    from .fix_list_facts import who_words, session_context
    policies = {}
    for p in data['policies']:
        policies[p['id']] = p
        sid = reported_rule_id(p)
        existing = policies.get(sid)
        if existing is None or (p.get('revision') or 0) > (existing.get('revision') or 0):
            policies[sid] = p
    active_policies = list(active_rules(data['policies'], context=data, counting=False))
    sources = {}
    for policy in active_policies:
        source_id = reported_rule_id(policy)
        original = policies.get(source_id) or policies.get(policy['id'], policy)
        rule = original['definition']['rule']
        entry = catalogue_entry(rule['id'], rule.get('catalogue_version', 1)) if rule['kind'] == 'catalogue' else None
        line = policy.get('template_line') or {}
        if entry is None:
            entry = next((e for e in RULE_CATALOGUE_V2 if rule['kind'] in entry_kinds(e)), None)
        who = line.get('who') or {'match': 'all', 'conditions': [node for node in
            _requirements(policy['definition']['scope']) if 'conditions' in node or node['field'] in PERSON_FIELDS]}
        words = who_words(data, who) or (None, None)
        source_kind = 'fact' if (policy.get('_fact_source') or original.get('_fact_source')) else 'policy'
        is_safe = safety_rule(original['definition']) or policy['definition']['rule']['kind'] in NEVER_OVERRIDDEN
        exception_allowed = bool(original['definition'].get(
            'exception_allowed', policy['definition'].get('exception_allowed', False)))
        has_per_person = bool(
            original['definition'].get('listed_only')
            or (original['definition'].get('per_person')
                and (rule['kind'] == 'block_quota' or line.get('line') is not None))
        )
        can_adjust = False
        unavailable_reason = None
        if source_kind == 'fact':
            unavailable_reason = "Personal scheduling facts cannot be adjusted per rota; propose a versioned change on the person's record instead."
        elif is_safe:
            unavailable_reason = 'Safety rules cannot be adjusted or relaxed for a rota.'
        elif rule['kind'] == 'catalogue':
            can_adjust = bool(line.get('id')) or rule_adjustable(rule)
            if not can_adjust:
                unavailable_reason = 'This rule has no single adjustable line for this rota; open the rule to propose a versioned change.'
        elif has_per_person:
            unavailable_reason = 'Combined rules with per-person lines cannot be adjusted as a whole for one person; propose a versioned rule change instead.'
        elif rule_adjustable(rule):
            can_adjust = True
        else:
            unavailable_reason = 'This rule does not allow per-rota adjustments; open the rule to propose a versioned change.'
        person_id = policy.get('_fact_person_id') or original.get('_fact_person_id')
        source_key = json.dumps([source_id, line.get('line'), line.get('slot')])
        rev = max((r for r in (original.get('revision'), policy.get('revision')) if r is not None), default=None)
        prev = sources.get(source_key)
        if prev is not None and (prev.get('policy_revision') or 0) > (rev or 0):
            continue
        sources[source_key] = {
            'kind': policy['definition']['rule']['kind'], 'name': original['name'],
            'source_kind': source_kind, 'policy_revision': rev,
            'line_id': line.get('id'), 'slot': line.get('slot'),
            'comparison': policy['definition']['rule'].get('comparison'),
            'who': who, 'who_label': words[0], 'who_many': words[1],
            'catalogue_id': entry['id'] if entry else None,
            'template': entry['fix_template'] if entry else None,
            'adjustable': can_adjust, 'exception_allowed': exception_allowed,
            **({'adjust_unavailable_reason': unavailable_reason} if unavailable_reason else {}),
            **({'person_id': person_id} if person_id else {})}
    focus = set(data['focus_ids'])
    person_shifts = {}
    sessions = {}
    active_shifts = []
    for shift in data['shifts']:
        if shift['id'] in focus and not inactive(shift):
            active_shifts.append(shift)
            sessions[shift['id']] = session_context(data, shift)
            for participant in shift['participants']:
                person_shifts.setdefault(participant['person_id'], set()).add(shift['id'])
    capabilities = _referenced_capability_names(data, active_shifts, active_policies)
    return {'sources': sources, 'people': {pid: p.get('display_name') or '' for pid, p in data['people'].items()},
            **({'capabilities': capabilities} if capabilities else {}),
            'focus_ids': sorted(focus), 'person_shift_ids': {pid: sorted(ids) for pid, ids in person_shifts.items()},
            'sessions': sessions, 'timezone': data['organisation']['timezone'],
            'weekend_days': (data.get('department') or {}).get('weekend_days'),
            'workspace': {k: data.get('workspace', {}).get(k) for k in ('id', 'starts_on', 'ends_on')}}


def with_fix_list_context(validation, data):
    """Default a missing context for a validation computed from this same `data`; never use it to refresh a stored check."""
    return validation if 'fix_list_context' in validation else {
        **validation, 'fix_list_context': fix_list_context(data)}


def refresh_fix_list_context(context, data, scope):
    """Refresh touched presentation receipts only; never resolve rules, check eligibility or load history."""
    from .fix_list_facts import session_context
    touched, people = set(scope['shifts']), set(scope['people'])
    focus = set(data['focus_ids'])
    sessions = {sid: row for sid, row in context.get('sessions', {}).items() if sid not in touched}
    person_shifts = {pid: set(ids) - touched for pid, ids in context.get('person_shift_ids', {}).items()}
    touched_shifts = []
    for shift in data['shifts']:
        if shift['id'] not in touched or shift['id'] not in focus or inactive(shift):
            continue
        touched_shifts.append(shift)
        sessions[shift['id']] = session_context(data, shift)
        for participant in shift['participants']:
            person_shifts.setdefault(participant['person_id'], set()).add(shift['id'])
    added_caps = _referenced_capability_names(data, touched_shifts)
    capabilities = {**(context.get('capabilities') or {}), **added_caps}
    return {**context, 'sessions': sessions, 'focus_ids': sorted(focus),
        **({'capabilities': capabilities} if capabilities else {}),
        'person_shift_ids': {pid: sorted(ids) for pid, ids in person_shifts.items()},
        'people': {**context.get('people', {}), **{pid: data['people'][pid].get('display_name') or '' for pid in people if pid in data['people']}},
        'timezone': data['organisation']['timezone'],
        'workspace': {k: data.get('workspace', {}).get(k) for k in ('id', 'starts_on', 'ends_on')}}


def cause_order(cause):
    """The one order of causes. Its last part is the cause's own identity, so no two causes ever tie."""
    from .published_problems import ABSENCE_OPEN_POINT_ORDER
    return (cause['level'] != 'must', not cause['safety'],
            ABSENCE_OPEN_POINT_ORDER.get(cause.get('absence_open'), 99), -cause['checks'], cause['id'])


def matching_causes(causes, *, level=None, remediation_type=None, sort='priority'):
    """Filter and deterministically order Fix-list causes; safety causes stay first in every sort order."""
    rows = [cause for cause in causes if (level is None or cause['level'] == level)
            and (remediation_type is None or cause['remediation_type'] == remediation_type)]
    if sort == 'new':
        return sorted(rows, key=lambda cause: (cause['level'] != 'must', not cause['safety'],
                                               not cause.get('new', False), -cause['checks'], cause['id']))
    return sorted(rows, key=cause_order)


def cause_reconciliation(causes):
    """Reconcile cause rows with their raw evidence and canonical finding keys."""
    from .finding_identity import public_finding_key
    raw = sum(len(cause.get('evidence') or ()) for cause in causes)
    unique = len({
        str(row.get('finding_key') or public_finding_key(row))
        for cause in causes for row in (cause.get('evidence') or ()) if isinstance(row, dict)
    })
    return {'raw_finding_count': raw, 'unique_finding_key_count': unique,
            'merged_finding_count': raw - unique, 'deduplicated': raw > len(causes) or raw > unique}


CHANGED_RULE_SENTENCE = 'The department has changed this rule'


def fix_list(check, places, accepted_issues=(), *, context=None):
    """The single cause-counting projection. Findings and strict validation remain immutable evidence.

    Quotas share a repair per person, then compatible decisions join across their source rules.
    Coverage shares a session and diagnosis at its strongest level. Fairness is not a breach.
    """
    from .validation import finding_observations, not_eligible_message
    from .finding_causes import APPROVED_LEAVE_SENTENCE, COVERAGE_CODES, DUTIES_DURING_APPROVED_LEAVE
    from .finding_identity import public_finding_key
    from packages.contracts.schemas import NEVER_OVERRIDDEN
    from packages.contracts.rule_catalogue import V2_CATALOGUE_BY_ID, catalogue_entry
    from .score import NOT_BREACHES
    from .draft_assignment_rules import assignment_limit_key
    from urllib.parse import urlencode
    from .fix_list_facts import coverage_signature, presentation, ordered_fixes, improvement_group, session_words
    context = context or check.get('fix_list_context') or {}
    if not isinstance(context, dict):
        context = {}
    raw_sources, raw_names = context.get('sources'), context.get('people')
    sources = raw_sources if isinstance(raw_sources, dict) else {}
    names = raw_names if isinstance(raw_names, dict) else {}
    policy_names_by_id = {}
    for source_key, src in sources.items():
        if isinstance(src, dict) and src.get('source_kind') != 'fact' and src.get('name'):
            try:
                parsed_key = json.loads(source_key)
            except (ValueError, TypeError):
                continue
            if not isinstance(parsed_key, list) or not parsed_key or not isinstance(parsed_key[0], str):
                continue
            source_rid = parsed_key[0]
            if source_rid and source_rid not in policy_names_by_id:
                policy_names_by_id[source_rid] = src['name']
    raw_sessions = context.get('sessions')
    session_locks = {sid: row.get('locked', False) for sid, row in (raw_sessions if isinstance(raw_sessions, dict) else {}).items() if isinstance(row, dict)}
    session_locks.update({row['shift_id']: row['locked'] for row in places.get('sessions', []) if 'locked' in row})
    findings = [f for f in check.get('change_findings', check.get('findings', [])) if f['severity'] in {'error', 'warning'}]
    # Union coverage parents by their actual sessions, including pooled requirements.
    parents = list(range(len(findings)))
    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i
    found_sources, who_keys, no_source = {}, {}, {}
    def source_for(row):
        detail = row.get('detail') or {}
        key = row.get('rule_id'), detail.get('line'), detail.get('slot')
        if key not in found_sources:
            found_sources[key] = sources.get(json.dumps(list(key)), no_source)
        return found_sources[key]
    def who_key(source):
        if id(source) not in who_keys:
            who_keys[id(source)] = json.dumps(source.get('who'), sort_keys=True)
        return who_keys[id(source)]
    def catalogue_for(row):
        return source_for(row).get('catalogue_id')
    def leave_classification(row):
        return (row.get('classification') or
                (row.get('cause') or {}).get('classification') or
                (row.get('detail') or {}).get('classification'))
    def older(row):
        """A limit the department has replaced since this draft was made (`conditions.active_rules`)."""
        return row['severity'] == 'warning' and (row.get('detail') or {}).get('older_version')
    def is_safety(row):
        kind = source_for(row).get('kind')
        # Advisory targets may use a safety primitive; only a mandatory breach is a safety finding.
        return row['severity'] == 'error' and (kind in NEVER_OVERRIDDEN or row['code'] == 'COVERAGE_GAP' or not kind
                                               or leave_classification(row) == DUTIES_DURING_APPROVED_LEAVE)
    reason_order = {'empty_population': 0, 'person_unavailable': 1, 'no_eligible_people': 2, 'capacity_short': 3}
    def diagnosis(rows):
        reasons = [(row.get('cause') or {}).get('code', 'unfilled') for row in rows if row['code'] in COVERAGE_CODES]
        return min(reasons, key=lambda code: (reason_order.get(code, 4), code)) if reasons else 'unfilled'
    observations, safety, coverage, seen, finding_keys = [], [], set(), {}, {}
    def keys_for(i):
        if i not in finding_keys:
            finding_keys[i] = issue_key(findings[i]), public_finding_key(findings[i])
        return finding_keys[i]
    # A problem the published rota had already stops a change only where the department wants that (#4952).
    # An absence-open point passes to approver confirmation when `absence_can_publish_uncovered` is on.
    from .published_problems import ABSENCE_OPEN_POINT_ORDER, stops_change

    def finding_mark(finding):
        for key in ('already_published', 'from_absence'):
            if finding.get(key):
                return key
        if not stops_change(check, finding):
            kinds = [obs['absence_open'] for obs in finding_observations({'findings': [finding]})
                     if obs.get('severity') == 'error' and obs.get('absence_open') in ABSENCE_OPEN_POINT_ORDER]
            if kinds:
                return 'absence_open:' + min(kinds, key=lambda k: ABSENCE_OPEN_POINT_ORDER[k])
        return ''

    marks = [finding_mark(f) for f in findings]
    passes = [bool(mark) and not stops_change(check, f) for mark, f in zip(marks, findings)]
    for i, finding in enumerate(findings):
        rows = list(finding_observations({'findings': [finding]}))
        observations.append(rows)
        safety.append(any(is_safety(row) for row in rows))
        if not any(row['code'] in COVERAGE_CODES for row in rows):
            continue
        reason, signature = diagnosis(rows), coverage_signature(rows, source_for, COVERAGE_CODES, who_key)
        for row in rows:
            if row['code'] not in COVERAGE_CODES or older(finding):
                continue
            coverage.add(i)
            for sid in (row.get('detail') or {}).get('affected_shift_ids') or [row.get('shift_id')]:
                if sid:
                    key = sid, reason, row['code'] == 'OPEN_EXTRA_COVER', catalogue_for(row) == 'companion_cover', signature, marks[i]
                    if key in seen:
                        parents[root(i)] = root(seen[key])
                    seen[key] = i
    components = {}
    for i in coverage:
        components.setdefault(root(i), []).append(i)
    identities = {}
    for indices in components.values():
        level = 'must' if any((findings[i]['severity'] == 'error' or safety[i]) and not passes[i] for i in indices) else 'could'
        rows = [row for i in indices for row in observations[i]]
        reason = diagnosis(rows)
        catalogues = {catalogue_for(row) for row in rows if row['code'] in COVERAGE_CODES}
        # Keep companion-cover and ordinary eligibility causes separate when they
        # affect different sessions; a mixed component still gets one honest,
        # generic cause instead of a misleading catalogue-specific sentence.
        catalogue_id = next(iter(catalogues)) if len(catalogues) == 1 else None
        identity = ('coverage', level, reason, any(safety[i] for i in indices), catalogue_id,
                    coverage_signature(rows, source_for, COVERAGE_CODES, who_key), marks[indices[0]])
        identities.update({i: identity for i in indices})
    groups = {}
    for i, finding in enumerate(findings):
        level = 'must' if (finding['severity'] == 'error' or safety[i]) and not passes[i] else 'could'
        if older(finding) and level != 'must':
            identity = ('changed_rule', level, None, finding.get('rule_id'), False, None, None)
        elif finding['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} and level != 'must':
            identity = ('fairness', 'could')
        elif finding['severity'] == 'warning' and finding['code'] in NOT_BREACHES:
            continue
        elif leave_classification(finding) == DUTIES_DURING_APPROVED_LEAVE and finding.get('person_id'):
            identity = ('leave_conflict', level, finding['person_id'], safety[i], marks[i])
        elif finding['code'] == 'NOT_ELIGIBLE' and (prog_subkey := not_eligible_message(finding.get('detail'))):
            identity = ('issue', level, finding.get('person_id'), finding.get('rule_id'), finding['code'], safety[i],
                        prog_subkey, marks[i])
        elif i in identities:
            identity = identities[i]
        elif finding['code'] == 'QUOTA_STRUCTURAL_SHORTFALL':
            identity = ('structural_shortfall', level, finding.get('person_id'), finding.get('rule_id'), safety[i], marks[i])
        elif finding['code'].startswith('QUOTA_') and finding.get('person_id'):
            identity = ('quota', level, finding['person_id'], safety[i], marks[i])
        else:
            identity = ('issue', level, finding.get('person_id'), finding.get('rule_id'), finding['code'], safety[i],
                        (finding.get('detail') or {}).get('transfer_id'), marks[i])
        groups.setdefault(identity, []).append(i)
    # One decision can repair colleagues sharing a connected rule set; unrelated rules stay separate.
    candidates = list(groups.items())
    decision_parents = list(range(len(candidates)))
    def decision_root(i):
        while decision_parents[i] != i:
            decision_parents[i] = decision_parents[decision_parents[i]]
            i = decision_parents[i]
        return i
    signatures, linked, adjust_reasons = [], {}, []
    _non_adjustable_codes = {
        'QUOTA_PRORATION_UNRESOLVED', 'QUOTA_CONTEXT_MISSING', 'QUOTA_SCOPE_LIMIT',
        'QUOTA_TIME_AMBIGUOUS', 'QUOTA_PRESENCE_INVALID', 'TARGET_OVERRIDE_STALE',
    }
    for n, (identity, indices) in enumerate(candidates):
        family, level = identity[:2]
        safe = any(safety[i] for i in indices) if family != 'fairness' else False
        repairs = {hint.get('action') for i in indices for row in observations[i] for hint in row.get('fix_hints') or []}
        cand_obs = [row for i in indices for row in observations[i]]
        cand_sources = [source_for(row) for row in cand_obs if row.get('rule_id')]
        adjust_reason = None
        can_adjust_rota = level == 'must' and not safe and family != 'coverage' and not any(
            row['code'] in _non_adjustable_codes for row in cand_obs)
        if can_adjust_rota:
            blocked_sources = [
                src for src in cand_sources
                if src.get('source_kind') == 'fact' or src.get('adjustable') is False
            ]
            if blocked_sources:
                can_adjust_rota = False
                adjust_reason = next(
                    (src.get('adjust_unavailable_reason') for src in blocked_sources if src.get('adjust_unavailable_reason')),
                    'This rule cannot be adjusted for a single rota; open its source to propose a versioned change.',
                )
        action = (({'no_eligible_people': 'open_eligibility', 'empty_population': 'open_eligibility',
                    'person_unavailable': 'choose_cover'}.get(identity[2]) or
                   ('add_sessions' if 'add_sessions' in repairs else 'open_eligibility'
                    if identity[2] == 'capacity_short' else 'autoschedule_scoped')) if family == 'coverage' else
                  'rebalance' if family == 'fairness' else 'choose_cover' if family == 'leave_conflict' else 'add_sessions' if 'add_sessions' in repairs
                  else 'open_programmes' if 'open_programmes' in repairs
                  else 'open_eligibility' if 'open_eligibility' in repairs
                  else 'open_line' if 'open_rule' in repairs
                  else 'adjust_rota' if can_adjust_rota
                  else 'open_line' if level == 'must' and not safe and family != 'coverage'
                  else 'autoschedule_scoped' if family == 'quota' else 'open_line')
        if family == 'structural_shortfall':
            action = 'open_line'
        if family == 'changed_rule':
            action = 'review_changes'
        if any(row['code'] == 'TYPE_VERSION_CHANGED' for i in indices for row in observations[i]):
            action = 'refresh_sessions'
        if (cand_obs and any(row['code'] == 'NOT_ELIGIBLE' and 'PROGRAMME_MISSING' in (
                (row.get('detail') or {}).get('qualification_failures') or ()) for row in cand_obs)
                and all(row['code'] == 'NOT_ELIGIBLE' or row['code'] in COVERAGE_CODES for row in cand_obs)):
            action = 'open_programmes'
        if family == 'coverage' and action == 'autoschedule_scoped' and any(
                session_locks.get(sid)
                for i in indices for row in observations[i]
                for sid in (row.get('detail') or {}).get('affected_shift_ids') or [row.get('shift_id')]):
            action = 'choose_cover'
        if family == 'coverage' and identity[2] == 'capacity_short' and any(
                row.get('rule_id') for i in indices for row in observations[i]):
            action = 'open_line'
        signature = (family if family in {'coverage', 'fairness', 'leave_conflict', 'changed_rule'} else 'rules', level,
                     identity[2] if family in {'coverage', 'leave_conflict'} else None, action, safe,
                     identity[4] if family == 'coverage' else None,
                     identity[5] if family == 'coverage' else identity[6] if family == 'issue' else None,
                     min(marks[i] for i in indices))
        rules = {row['rule_id'] for i in indices for row in observations[i] if row.get('rule_id')}
        tokens = rules or {findings[i]['code'] for i in indices}
        if family == 'leave_conflict':
            tokens = {DUTIES_DURING_APPROVED_LEAVE}
        elif family == 'fairness':
            tokens = {'fairness'}
        for token in tokens:
            key = signature, token
            if key in linked:
                decision_parents[decision_root(n)] = decision_root(linked[key])
            linked[key] = n
        signatures.append(signature)
        adjust_reasons.append(adjust_reason)
    decisions, decision_adjust_reasons = {}, {}
    for n, (_, indices) in enumerate(candidates):
        root_n = decision_root(n)
        decisions.setdefault(root_n, []).extend(indices)
        if adjust_reasons[n] and root_n not in decision_adjust_reasons:
            decision_adjust_reasons[root_n] = adjust_reasons[n]
    groups = {((signatures[n][0] if signatures[n][0] != 'rules' else
                'leave_conflict' if any(leave_classification(row) == DUTIES_DURING_APPROVED_LEAVE
                                        for i in indices for row in observations[i]) else
                'quota' if any(findings[i]['code'].startswith('QUOTA_') for i in indices) else 'issue'),
               signatures[n][1], signatures[n][2], signatures[n][3], signatures[n][4],
               signatures[n][5],
               # A rule-less decision is keyed by its codes (its linking tokens), so two never overwrite each other.
               tuple(sorted({row['rule_id'] for i in indices for row in observations[i] if row.get('rule_id')}
                            or {findings[i]['code'] for i in indices})), signatures[n][6], signatures[n][7]): (indices, decision_adjust_reasons.get(n))
              for n, indices in decisions.items()}
    accepted = {a['key']: a for a in accepted_issues if isinstance(a, dict)}
    assignment_limits = (check.get('fix_list_state') or {}).get('assignment_limits', {})
    causes = []
    period = human_date_range(*[str(context['workspace'][key]) for key in ('starts_on', 'ends_on')]) if all(
        context.get('workspace', {}).get(key) for key in ('starts_on', 'ends_on')) else 'the checked dates'
    for identity, (indices, adjust_unavailable_reason) in groups.items():
        family, level = identity[:2]
        keys = sorted({keys_for(i)[0] for i in indices})
        evidence, lines, who, pids, sids, starts, ends, rule_names, templates = [], {}, {}, set(), set(), [], [], set(), []
        closure_messages = []
        prefills = {}
        leave_duties = set()
        acknowledgeable = level == 'must'
        late_rules = set()
        for i in indices:
            for observation in observations[i]:
                detail = {k: v for k, v in (observation.get('detail') or {}).items() if k != 'derived_findings'}
                rid, line, slot = observation.get('rule_id'), detail.get('line'), detail.get('slot')
                source = source_for(observation)
                if source.get('who'):
                    who[who_key(source)] = source['who']
                if source.get('name'):
                    rule_names.add(source['name'])
                # Saved check context retains evidence; current catalogue templates own its presentation.
                entry = V2_CATALOGUE_BY_ID.get(source.get('catalogue_id')) or catalogue_entry(source.get('catalogue_id'))
                if entry:
                    templates.append(entry['fix_template'])
                if observation['severity'] == 'error':
                    # Unknown sources and built-in clinical checks fail closed, including derived safety evidence.
                    acknowledgeable &= bool(source.get('kind')) and source['kind'] not in NEVER_OVERRIDDEN
                    acknowledgeable &= observation['code'] not in COVERAGE_CODES
                    if assignment_limits and assignment_limit_key(observation) in assignment_limits:
                        acknowledgeable = False
                        late_rules.add(source.get('name') or observation['message'])
                if rid:
                    targets = detail.get('rule_lines') if observation['code'] == 'LEAD_COUNT_CONFLICT' else None
                    targets = targets or [{'policy_id': rid, 'line_index': line,
                                           'line_id': detail.get('line_id') or source.get('line_id'), 'slot': slot}]
                    targets = [(target, source) for target in targets]
                    against = (observation.get('cause') or {}).get('maximum') or {}
                    if against.get('rule_id'):
                        place = [against['rule_id'], against['line'], against['slot']]
                        targets.append(({'policy_id': place[0], 'line_index': place[1], 'line_id': against['line_id'],
                                         'slot': place[2]}, {'name': against['rule_name'], **sources.get(json.dumps(place), {}), 'comparison': 'maximum'}))
                    for target, owner in targets:
                        rule_id, number, bound = target['policy_id'], target['line_index'], target['slot']
                        target_line_id = target.get('line_id')
                        source_kind = owner.get('source_kind') or detail.get('source_kind') or 'policy'
                        person_ref = owner.get('person_id') or (observation.get('person_id') if source_kind == 'fact' else None)
                        query = {'source': rule_id,
                                 **({'line_id': target_line_id} if target_line_id and (source_kind == 'fact' or number is None) else {}),
                                 **({'line': number} if number is not None else {}),
                                 **({'person': person_ref} if person_ref and source_kind == 'fact' else {})}
                        lines[rule_id, str(number), bound] = {
                            'rule_id': rule_id, 'line': number, 'line_id': target_line_id, 'slot': bound,
                            'source_kind': source_kind,
                            **({'policy_revision': owner.get('policy_revision') or detail.get('policy_revision')}
                               if (owner.get('policy_revision') or detail.get('policy_revision')) is not None else {}),
                            **({'comparison': owner.get('comparison') or detail.get('comparison')}
                               if (owner.get('comparison') or detail.get('comparison')) is not None else {}),
                            **({'catalogue_id': owner.get('catalogue_id')} if owner.get('catalogue_id') is not None else {}),
                            **({'adjustable': owner.get('adjustable')} if 'adjustable' in owner else {}),
                            **({'exception_allowed': owner.get('exception_allowed')} if 'exception_allowed' in owner else {}),
                            **({'name': owner.get('name')} if owner.get('name') else {}),
                            **({'person_id': person_ref} if person_ref else {}),
                            'href': '#rules?' + urlencode(query)}
                if observation.get('person_id'):
                    pids.add(observation['person_id'])
                sids.update(detail.get('affected_shift_ids') or ([observation['shift_id']] if observation.get('shift_id') else []))
                observation_cause = observation.get('cause') or {}
                if leave_classification(observation) == DUTIES_DURING_APPROVED_LEAVE:
                    sids.update(observation.get('leave_shift_ids') or observation_cause.get('leave_shift_ids')
                                or detail.get('leave_shift_ids') or [])
                    if (family == 'leave_conflict' and observation['code'] == 'UNAVAILABLE'
                            and observation.get('person_id') and observation.get('shift_id')):
                        leave_duties.add((observation['person_id'], observation['shift_id']))
                hints = observation.get('fix_hints') or []
                evidence_ids = set(detail.get('affected_shift_ids') or ([observation['shift_id']] if observation.get('shift_id') else []))
                for hint in hints:
                    prefill = hint.get('prefill') or {}
                    if hint.get('action') == identity[3]:
                        window = context.get('workspace', {})
                        scoped_prefill = {**prefill}
                        for key, bound in (('starts_on', max), ('ends_on', min)):
                            if prefill.get(key) and window.get(key):
                                scoped_prefill[key] = bound(prefill[key], str(window[key]))
                        if 'focus_ids' in context and 'shift_ids' in prefill:
                            scoped_prefill['shift_ids'] = sorted(set(prefill['shift_ids']).intersection(context['focus_ids']))
                        prefills[json.dumps(scoped_prefill, sort_keys=True)] = scoped_prefill
                    if prefill.get('starts_on'):
                        starts.append(prefill['starts_on'])
                    if prefill.get('ends_on'):
                        ends.append(prefill['ends_on'])
                    evidence_ids.update(prefill.get('shift_ids') or [])
                if observation['code'] == 'ALLOCATION_ORDER' and starts and observation.get('start') and observation.get('end'):
                    # The hint names the open earlier place. The dates shown reach the place used before it as well.
                    zone = ZoneInfo(context.get('timezone', DEFAULT_TIME_ZONE))
                    starts.append(aware(observation['start']).astimezone(zone).date().isoformat())
                    ends.append(((aware(observation['end']) - timedelta(microseconds=1)).astimezone(zone).date()
                                 + timedelta(days=1)).isoformat())
                if family == 'fairness':
                    evidence_ids.update(context.get('person_shift_ids', {}).get(observation.get('person_id'), []))
                sids.update(evidence_ids)
                proration = detail.get('proration') or (observation.get('cause') or {}).get('proration')
                explanation = None
                if proration:
                    day_unit, full_unit = {
                        'rotation_weekdays': (' rotation days', 'department days'),
                        'countable_session_days': ('', 'matching session days'),
                        'eligible_duty_days': ('', 'eligible duty days'),
                    }.get(proration.get('basis'), ('', 'working days'))
                    if 'weekdays' in proration:
                        full_unit += ' on selected weekdays'
                    horizon = (f" × {proration['planned_days']} / {proration['window_days']} planned days"
                               if 'planned_days' in proration else '')
                    kept = (f"{proration['kept_days']} / {proration['counted_days']} days this rule counts"
                            if 'counted_days' in proration else '')
                    days = (f"{proration['working_days']}{day_unit} / {proration['full_working_days']} {full_unit}{horizon}"
                            if not kept or horizon or proration['working_days'] < proration['full_working_days'] else '')
                    ratio = (f"The configured amount of {proration['amount']:g} applies in full. "
                             if proration.get('status') in ('full', 'fixed') else
                             f"No {'days this rule counts are left' if kept else full_unit + ' are counted'} in this period; the amount is 0. "
                             if proration.get('status') == 'zero' else
                             f"{proration['configured_amount']:g} × {' × '.join(filter(None, (days, kept)))}, "
                             f"{rounding_words(proration, detail.get('metric'))} {proration['amount']:g}. "
                             if proration['full_working_days'] else
                             f"The window has no {full_unit}{horizon}; prorated to {proration['amount']:g}. "
                             if proration['amount'] != proration['configured_amount'] else
                             f"The window has no {full_unit}; the configured amount of {proration['amount']:g} still applies. ")
                    explanation = (ratio +
                        f"The check covers {human_date_range(proration['starts_on'], proration['ends_on'])}, "
                        'including published duties outside this draft; only this draft’s days can be replanned here.')
                session_evidence = [context['sessions'][sid] for sid in sorted(evidence_ids) if sid in context.get('sessions', {})]
                cause = observation_cause
                message = observation.get('message')
                if observation['code'] == 'NOT_ELIGIBLE':
                    if specific := not_eligible_message(detail):
                        message = specific
                reason = message
                if observation['code'] == 'CALENDAR_CLOSED' and (observation.get('display') or {}).get('closed_days'):
                    closure_messages.append(reason)
                if observation['code'] in COVERAGE_CODES and cause:
                    limit_blocks = cause.get('limit_blocks') if cause.get('code') == 'unfilled' else None
                    if isinstance(limit_blocks, dict) and limit_blocks.get('limits'):
                        parts = []
                        for entry in limit_blocks['limits']:
                            count = entry['count']
                            if entry.get('personal'):
                                parts.append(f'{count} at a personal limit')
                            else:
                                rid = entry.get('rule_id')
                                label = (policy_names_by_id.get(rid) if rid else None) or entry.get('name') or 'Mandatory limit'
                                parts.append(f'{count} at "{label}"')
                        eligible_count = limit_blocks.get('eligible_people', cause.get('eligible_people', 0))
                        reason = (f"{eligible_count} eligible, all at a limit: {', '.join(parts)}. "
                                  'Free up one of their duties, make somebody else eligible, or change the limit.')
                    else:
                        services = ', '.join(sorted({name for session in session_evidence for name in session['service_names']})) or 'these sessions'
                        reason = {'empty_population': f'Nobody matches this rule’s programme or group during {period}.',
                            'no_eligible_people': (f'No eligible companion meets {source.get("name") or "the companion requirement"} for {services} during {period}.'
                                if source.get('catalogue_id') == 'companion_cover' else
                                f'Nobody in the required group meets {source["name"]} for {services} during {period}.'
                                if observation['code'] == 'SCOPED_COVERAGE_GAP' and source.get('name') else
                                f'Nobody meets the eligibility requirements for {services} during {period}.'),
                            'person_unavailable': f'Eligible people are unavailable for {services} during {period}.',
                            'capacity_short': 'Eligible people or session capacity cannot meet this rule’s required cover.',
                            'unfilled': f'Eligible people can cover {services}; plan their duties.'}.get(cause.get('code'))
                        if reason:
                            reason = f"{cause.get('eligible_people', 0)} eligible: {reason[0].lower()}{reason[1:]}"
                evidence.append({**{k: observation.get(k) for k in ('code', 'severity', 'person_id', 'shift_id', 'rule_id', 'start', 'end', 'outside_rota')},
                    'rule_version': observation.get('rule_version') if observation.get('rule_version') is not None else source.get('policy_revision'),
                    'remediation_type': observation.get('remediation_type'),
                    'shift_ids': sorted(evidence_ids),
                    'sessions': session_evidence, 'rule_name': source.get('name') or message,
                    'message': message, 'reason': reason,
                    'issue_key': keys_for(i)[0], 'finding_key': keys_for(i)[1], 'person_name': names.get(observation.get('person_id')),
                    'rule_kind': source.get('kind'), 'catalogue_id': source.get('catalogue_id'),
                    'detail': detail, 'cause': observation.get('cause'),
                    'explanation': explanation})
        if not starts:
            starts = [str(context['workspace']['starts_on'])] if context.get('workspace', {}).get('starts_on') else []
            ends = [str(context['workspace']['ends_on'])] if context.get('workspace', {}).get('ends_on') else []
        diagnostic = identity[2] if family == 'coverage' else None
        action = identity[3]
        template = templates[0] if templates else V2_CATALOGUE_BY_ID['workload_limit']['fix_template']
        if family == 'leave_conflict':
            sentence = APPROVED_LEAVE_SENTENCE
        elif family == 'fairness':
            template = V2_CATALOGUE_BY_ID['fair_share']['fix_template']
        elif family == 'coverage':
            template = V2_CATALOGUE_BY_ID['people_per_session']['fix_template']
        elif any(row['code'] == 'SUPERVISION_PAIRING' for row in evidence):
            template = V2_CATALOGUE_BY_ID['supervision']['fix_template']
            family = 'supervision'
        people = ', '.join(names.get(pid, pid) for pid in sorted(pids))
        dates = human_date_range(max(min(starts), context.get('workspace', {}).get('starts_on') or min(starts)),
                                min(max(ends), context.get('workspace', {}).get('ends_on') or max(ends))) if starts and ends else ''
        rules = ', '.join(sorted(rule_names))
        need, have = ('needs', 'has') if len(pids) == 1 else ('need', 'have')
        people_subject = people if len(pids) == 1 else f'{len(pids)} people' if pids else 'These duties'
        metrics = {row['detail'].get('metric') for row in evidence}
        quantity = ('worked weekends' if metrics == {'weekends'} else
                    'clinic time' if metrics <= {'session_units', 'scheduled_hours', 'reserved_hours', None}
                    else 'duties and clinic time' if metrics & {'session_units', 'scheduled_hours', 'reserved_hours'} else 'duties')
        codes = {findings[i]['code'] for i in indices}
        # SW3-A-15: a double booking has no rule template; it is two duties at once, not a mix of duties.
        quota_phrase = (f'{have} two duties at the same time' if codes == {'TIME_OVERLAP'} else
                        f'{need} more {quantity}' if codes <= {'QUOTA_BELOW_MINIMUM', 'QUOTA_BELOW_TARGET'} else
                        f'{have} too ' + ('much' if quantity == 'clinic time' else 'many') + f' {quantity}' if codes <= {'QUOTA_ABOVE_MAXIMUM', 'QUOTA_ABOVE_TARGET'} else
                        f'{need} a different mix of duties and clinic time')
        sessions_subject = f'{len(sids)} session' + ('s' if len(sids) != 1 else '')
        extra_cover = all(row.get('code') == 'OPEN_EXTRA_COVER' for row in evidence)
        companion = any(row.get('catalogue_id') == 'companion_cover'
                        or (row.get('detail') or {}).get('supervisor_shortfalls') for row in evidence)
        shortfall_by_scope = {}
        for row in evidence:
            for sup_id, deficit in ((row.get('detail') or {}).get('supervisor_shortfalls') or {}).items():
                key = (row.get('shift_id'), row.get('rule_id'), sup_id)
                shortfall_by_scope[key] = max(shortfall_by_scope.get(key, 0), deficit)
        supervisor_shortfalls = {}
        for (_, _, sup_id), deficit in shortfall_by_scope.items():
            supervisor_shortfalls[sup_id] = supervisor_shortfalls.get(sup_id, 0) + deficit
        named_shortfalls = [
            {'person_id': sup_id, 'display_name': names.get(sup_id, sup_id), 'shortfall': count}
            for sup_id, count in sorted(supervisor_shortfalls.items(),
                                        key=lambda item: (names.get(item[0], item[0]), item[0]))
        ]
        impossible = next((row for row in evidence if row.get('rule_id') and
                           (row.get('cause') or {}).get('code') == 'capacity_short'), None)
        if impossible:
            from packages.contracts.rule_catalogue import staffing_pool_message
            cause = impossible['cause']
            coverage_sentence = (staffing_pool_message(impossible['rule_name'], cause['required'], cause['eligible_people'])
                if cause['required'] > cause['eligible_people'] else
                f'Rule cannot be met: {rules} needs more people than these sessions can hold.')
        elif extra_cover:
            coverage_sentence = f'Optional extra cover remains open for {sessions_subject}.'
        elif companion:
            coverage_sentence = (f'No eligible companion is available for {sessions_subject}.' if diagnostic == 'no_eligible_people'
                else f'{sessions_subject} ' + ('does' if len(sids) == 1 else 'do') + ' not meet the companion requirement.')
        elif family == 'coverage' and 'COVERAGE_GAP' not in codes and rules:
            coverage_sentence = (f'Nobody in the required group meets {rules} for {sessions_subject}.'
                if diagnostic in {'no_eligible_people', 'empty_population'} else
                f'{sessions_subject} ' + ('does' if len(sids) == 1 else 'do') + f' not meet {rules}.')
        else:
            coverage_sentence = {
                'no_eligible_people': (f'No eligible companion is available for {sessions_subject}.' if companion
                                       else f'Nobody eligible can cover {sessions_subject}.'),
                'person_unavailable': f'Eligible people are away for {sessions_subject}.',
                'empty_population': f'Nobody eligible matches the programme or group for {sessions_subject}.',
                'capacity_short': f'Too few eligible people or places can cover {sessions_subject}.'}.get(
                    diagnostic, f'{sessions_subject} ' + ('needs' if len(sids) == 1 else 'need') + ' cover.')
        if not pids and family != 'coverage':
            need, have = 'need', 'have'
        # Saved acknowledgements name a cause by this ID: only an older problem of a published rota adds its mark to it.
        cid = hashlib.sha256(json.dumps([context.get('workspace', {}).get('id'), identity if identity[-1] else identity[:-1]], sort_keys=True).encode()).hexdigest()[:24]
        # Saved acknowledgements hold this hash, made when each row named its issue key `finding_key`.
        hashed = [{**{k: v for k, v in row.items() if k != 'issue_key'}, 'finding_key': row['issue_key']} for row in evidence]
        evidence_hash = hashlib.sha256(f"[{', '.join(sorted(json.dumps(row, sort_keys=True) for row in hashed))}]".encode()).hexdigest()
        matches = [accepted.get(key, {}) for key in keys]
        # Quota and overlapping absence evidence can describe the same leave duty.
        checks = len(leave_duties) or len(indices)
        meta = template['meta'].format(people=people, dates=dates, rules=rules, checks=checks)
        if action == 'open_eligibility' and any(row['code'] == 'CAPABILITY_GAP' for row in evidence):
            meta += ' · A credentialer grants the required skill'
        acknowledged = (acknowledgeable and all(a.get('cause_id') == cid and a.get('evidence_hash') == evidence_hash
                                               and a.get('reason') for a in matches))
        scope = {'person_ids': [] if family == 'coverage' else sorted(pids),
                'shift_ids': sorted(sids.intersection(context['focus_ids']) if 'focus_ids' in context else sids),
                'starts_on': max(min(starts), context.get('workspace', {}).get('starts_on') or min(starts)) if starts else None,
                'ends_on': min(max(ends), context.get('workspace', {}).get('ends_on') or max(ends)) if ends else None,
                'rule_lines': sorted(lines.values(), key=lambda row: (row['rule_id'], str(row['line']), str(row['slot']))),
                'prefills': list(prefills.values()), 'keep_existing': True}
        if family == 'leave_conflict':
            scope['classification'] = DUTIES_DURING_APPROVED_LEAVE
        scope['who'] = list(who.values())
        facts, fact_sentence = presentation(context, check, evidence, sids, pids, template, level=level, family=family)
        named_sessions = sorted({context.get('sessions', {}).get(sid, {}).get('assignment_type_name') or '' for sid in sids})
        if (codes == {'SUPERVISION_GAP'} and all((row.get('detail') or {}).get('todays_requirement') for row in evidence)
                and all(named_sessions)):
            # A session of a published rota, perhaps one this amendment does not change: say which, and what to do there.
            fact_sentence = (f"{', '.join(named_sessions)}, {dates}: a trainee needs a supervisor under today's settings of the "
                             'duty type. Add a supervisor there or take the trainee off.')
        closed = (codes == {'CALENDAR_CLOSED'} and level == 'must' and check.get('scope') == 'published_changes' and all(named_sessions))
        if closed:
            zone = ZoneInfo(context.get('timezone', DEFAULT_TIME_ZONE))
            days = sorted({aware(row['start']).astimezone(zone).date() for row in evidence if row.get('start')})
            closed_on = ', '.join(human_date_range(day, day + timedelta(days=1)) for day in days) or dates
            fact_sentence = f"{', '.join(named_sessions)}, {closed_on}: closed at that time. Change the opening calendar or the duty first."
        # An impossible rule needs configuration repair; it is not simply an unfilled place.
        if impossible or extra_cover or (companion and not named_shortfalls):
            fact_sentence = None
        if named_shortfalls and not impossible:
            shortfall_text = ', '.join(f"{row['display_name']} (short {row['shortfall']})" for row in named_shortfalls)
            base_sentence = (fact_sentence or coverage_sentence).rstrip('.')
            fact_sentence = f'{base_sentence} — {shortfall_text}.'
            facts = {**facts, 'supervisor_shortfalls': named_shortfalls}
        fixes, eligible = ordered_fixes(action, scope, evidence, safety=identity[4], session_locks=session_locks,
                                        adjust_unavailable_reason=adjust_unavailable_reason)
        fallback_sentence = sentence if family == 'leave_conflict' else template['sentence'].format(
            people_subject=people_subject, need=need, have=have, quota_phrase=quota_phrase,
            sessions_subject=sessions_subject, coverage_sentence=coverage_sentence)
        cause_sentence = contract_cause_sentence(codes, family, fallback_sentence)
        against = {((row.get('cause') or {}).get('maximum') or {}).get('text') for row in evidence}
        if against and None not in against:
            cause_sentence = next(iter(against)) if len(against) == 1 else f'{len(against)} minimums are above a maximum.'
        elif codes in ({'LEAD_COUNT_CONFLICT'}, {'HANDOVER_AMBIGUOUS'}):
            cause_sentence = evidence[0]['message']
        elif codes == {'BALANCE_GOAL'} and level == 'must':
            cause_sentence = (evidence[0]['message'] if len(evidence) == 1
                              else f'{people_subject} exceed{"s" if len(pids) == 1 else ""} a mandatory share cap.')
        elif codes == {'RESOURCE_CAPACITY'} and any((row.get('detail') or {}).get('current_capacity') for row in evidence):
            drift = list(dict.fromkeys(row['message'] for row in evidence
                                       if (row.get('detail') or {}).get('current_capacity') and row.get('message')))
            cause_sentence = ' '.join(drift)
        elif codes == {'NOT_ELIGIBLE'}:
            programme_sentences = list(dict.fromkeys(
                msg for row in evidence if (msg := not_eligible_message(row.get('detail')))
            ))
            if programme_sentences:
                cause_sentence = ' · '.join(programme_sentences)
        if late_rules:
            quoted_rules = ', '.join(f'“{rule}”' for rule in sorted(late_rules))
            fact_sentence = f'The draft assignment edit conflicts with {quoted_rules}. Fix the conflict or undo the edit.'
        # A calendar cause can group several closures and ordinary gaps. Keep the
        # recorded names intact and retain the usual sentence for any ordinary gap.
        if closure_messages and (closed or len(closure_messages) < len(evidence)):
            closure_messages.append(fact_sentence if late_rules or closed else cause_sentence + '.')
        display_sentence = ' '.join(dict.fromkeys(closure_messages)) or session_words(fact_sentence or cause_sentence)
        if family == 'changed_rule':
            display_sentence = CHANGED_RULE_SENTENCE + (f': {rules}' if rules else '')
        session_findings = {}
        for row in evidence:
            for sid in row['shift_ids']:
                if sid in sids:
                    session_findings.setdefault(sid, row['issue_key'])
        from .validation import remediation_type_for
        remediation_priority = {'code': 0, 'data': 1, 'configuration': 2, 'override': 3, 'schedule': 4}
        cause_remediations = [
            row.get('remediation_type') or remediation_type_for(row.get('code'), detail=row.get('detail'))
            for row in evidence if row.get('code')
        ]
        cause_remediation_type = (min(cause_remediations, key=lambda item: remediation_priority.get(item, 5))
                                  if cause_remediations else 'schedule')
        ordered_lines = sorted(lines.values(), key=lambda row: (row['rule_id'], str(row['line']), str(row['slot'])))
        versions = [v for v in (row.get('rule_version') for row in evidence) if isinstance(v, int) and v >= 1]
        if not versions:
            versions = [v for v in (row.get('policy_revision') for row in ordered_lines) if isinstance(v, int) and v >= 1]
        cause_rule_version = versions[0] if versions else None
        mark = min(marks[i] for i in indices)
        mark_fields = ({'absence_open': mark.split(':', 1)[1]} if mark.startswith('absence_open:')
                       else {mark: True} if mark else {})
        causes.append({'id': cid, 'level': level, 'checks': checks,
            'who': list(who.values()), 'person_ids': sorted(pids), 'shift_ids': sorted(sids),
            **mark_fields,
            'safety': identity[4], 'new': cid not in check['fix_list_state']['previous_ids'] if check.get('fix_list_state') else False,
            'sentence': display_sentence,
            'meta': session_words(' · '.join(part for part in meta.split(' · ') if part)),
            **facts, 'session_findings': session_findings,
            'action': fixes[0], 'fixes': fixes, 'eligible_people': eligible,
            'group': improvement_group(fixes[0]['kind']) if level == 'could' else None,
            'evidence': evidence, 'score_gain': None, 'score_gain_estimated': False,
            'rule_lines': ordered_lines,
            'rule_version': cause_rule_version,
            'remediation_type': cause_remediation_type,
            'finding_keys': keys, 'evidence_hash': evidence_hash, 'acknowledgeable': bool(acknowledgeable and not identity[4]),
            'acknowledgement': matches[0] if acknowledged and not identity[4] else None})
    if any(issue_key(earlier) in accepted for f in findings if (earlier := before_turn(f))):
        # A gap accepted before its finding turned: the same evidence, told as it was then, has to match in full.
        then = fix_list({**check, 'change_findings': [before_turn(f) or f for f in findings]}, places, accepted_issues, context=context)
        held = {c['id']: c['acknowledgement'] for c in then['causes']}
        causes = [{**c, 'acknowledgement': c['acknowledgement'] or c['acknowledgeable'] and held.get(c['id']) or None} for c in causes]
    causes.sort(key=cause_order)
    must = [c for c in causes if c['level'] == 'must']
    # Attribute existing scorer losses once, without inventing an alternate score or solver promise.
    score = (check.get('score') or {}) if not check.get('scope') else {}
    losses = {}
    by_id = {cause['id']: cause for cause in causes}
    for cause in causes:
        if cause['level'] == 'could':
            keys = [('fairness',)] if cause['action']['kind'] == 'rebalance' else [
                ('rules', row.get('rule_id'), row.get('person_id'), row.get('shift_id'),
                 row['detail'].get('line'), row['detail'].get('slot')) for row in cause['evidence']]
            for key in keys:
                losses.setdefault(key, set()).add(cause['id'])
    for contribution in score.get('contributions', []):
        key = ('fairness',) if contribution['component'] == 'fairness' else tuple(contribution.get(k)
            for k in ('component', 'rule_id', 'person_id', 'shift_id', 'line', 'slot'))
        candidates = losses.get(key, set())
        if len(candidates) == 1:
            cause = by_id[next(iter(candidates))]
            cause['score_gain'] = round((cause['score_gain'] or 0) + contribution['points'], 1)
            cause['score_gain_estimated'] = True
    fairness = {issue_key(f) for i, f in enumerate(findings)
                if f['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} and f['severity'] != 'error' and not safety[i]}
    since = (check.get('fix_list_state') or {}).get('since')
    ids = {c['id'] for c in causes}
    prerequisite = submission_prerequisite(len(context['focus_ids']) if 'focus_ids' in context else None)
    return {'workspace_id': context.get('workspace', {}).get('id'), 'revision': None, 'fingerprint': check.get('fingerprint'),
        'summary': {'must': len(must), 'could': len(causes) - len(must),
            'checking': bool(check.get('checking')),
            'population_note': population_note(check),
            **({'rules_note': check['rules_note']} if check.get('rules_note') else {}),
            'since': {'at': since['at'], 'cleared': len(set(since['ids']) - ids), 'new': len(ids - set(since['ids']))} if since else None,
            'checked_at': checked_at(check),
            'places_filled': places['places_filled'], 'places_total': places['places_needed'], 'places_open': places['places_open'],
            'checks_must': sum(c['checks'] for c in must),
            'checks_could': sum(c['checks'] for c in causes if c['level'] == 'could') - len(fairness),
            'fairness_checks': len(fairness), 'acknowledged': sum(bool(c['acknowledgement']) for c in must),
            'score': None if must or prerequisite else score.get('score'), 'uncapped_score': score.get('uncapped_score'),
            'could_score_gain': (round(sum(c['score_gain'] for c in causes if c['level'] == 'could'), 1)
                if score and all(c['score_gain'] is not None for c in causes if c['level'] == 'could') else None),
            'submission_issue': prerequisite,
            'submit_blocked': bool(prerequisite) or any(not c['acknowledgement'] for c in must)}, 'causes': causes}


def population_note(check):
    population = check.get('planning_population')
    if population is None:
        return None
    count = population['inside_count']
    return (f"Checked for: {count} {'person' if count == 1 else 'people'} in the applied planning population"
            + (f"; {population['outside_count']} people outside this rota's population"
               if population['outside_count'] else ''))


def checked_at(check):
    return aware(check['evaluated_at']).isoformat().replace('+00:00', 'Z') if check.get('evaluated_at') else None


NO_CHECK_JOB_DEFAULTS = {
    'checking': False,
    'check_status': None,
    'check_queued_at': None,
    'check_started_at': None,
    'check_completed_at': None,
}
UNASSIGNED_LEAN_ATTRIBUTION = {
    'kind': 'unassigned',
    'classification': 'unassigned',
    'group_ids': [],
    'responsible_group_ids': [],
    'required_group_ids': [],
    'complete': False,
}
_PATCH_MARKERS = frozenset({'$d', '$u', '$s', '$l', '$v'})
_PRESERVED_CHECK_JOB_FIELDS = (
    'check_status',
    'check_queued_at',
    'check_started_at',
    'check_completed_at',
)


_MAX_SAFE_INT = (1 << 53) - 1  # 9007199254740991


def _canonical_number(value):
    if isinstance(value, int):
        # A JSON number reaches the browser as a double. Match its spelling only
        # when conversion is lossless, so a rounded integer fails the row proof.
        if abs(value) <= _MAX_SAFE_INT or value.bit_length() > 1024:
            return str(value)
        try:
            as_float = float(value)
        except OverflowError:
            return str(value)
        if as_float != value:
            return str(value)
        value = as_float
    if not math.isfinite(value):
        return 'null'
    if value == 0.0:
        return '0'
    if value.is_integer() and abs(value) <= _MAX_SAFE_INT:
        return str(int(value))
    raw = repr(value)
    sign = ''
    if raw.startswith('-'):
        sign = '-'
        raw = raw[1:]
    if 'e' in raw or 'E' in raw:
        mantissa, exp_str = raw.lower().split('e', 1)
        exp = int(exp_str)
    else:
        mantissa = raw
        exp = 0
    if '.' in mantissa:
        int_part, frac_part = mantissa.split('.', 1)
    else:
        int_part, frac_part = mantissa, ''
    digits = int_part + frac_part
    stripped = digits.lstrip('0')
    leading_zeros = len(digits) - len(stripped)
    norm_exp = exp + len(int_part) - 1 - leading_zeros
    sig = stripped.rstrip('0')
    coeff = sig[0] if len(sig) == 1 else f'{sig[0]}.{sig[1:]}'
    return f'{sign}{coeff}e{norm_exp}'


def _canonical_json(value):
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return _canonical_number(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, date):
        return json.dumps(value.isoformat(), ensure_ascii=True)
    if isinstance(value, (list, tuple)):
        return '[' + ','.join(_canonical_json(item) for item in value) + ']'
    if isinstance(value, dict):
        items = sorted(
            (
                (json.dumps(str(key), ensure_ascii=True), val)
                for key, val in value.items()
            ),
            key=lambda item: item[0],
        )
        return (
            '{'
            + ','.join(
                f'{key_json}:{_canonical_json(val)}'
                for key_json, val in items
            )
            + '}'
        )
    return json.dumps(str(value), ensure_ascii=True)


def lean_row_hash(row):
    """Deterministic 64-bit SHA-256 prefix over a lean Fix-list row."""
    normalized = {}
    for key, value in row.items():
        if key == 'row_hash':
            continue
        if key in ('already_published', 'from_absence') and not value:
            continue
        if key == 'attribution' and value == UNASSIGNED_LEAN_ATTRIBUTION:
            normalized[key] = None
            continue
        normalized[key] = value
    raw = _canonical_json(normalized).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:16]


def lean_fix_list_summary(summary):
    """Bounded FixListLeanSummary shared by view=lean and fix_list_delta."""
    rules_note_keys = ('rules_note',) if summary.get('rules_note') else ()
    summary_keys = (
        'must',
        'could',
        *NO_CHECK_JOB_DEFAULTS,
        'population_note',
        *rules_note_keys,
        'since',
        'checked_at',
        'places_filled',
        'places_total',
        'places_open',
        'checks_must',
        'checks_could',
        'fairness_checks',
        'acknowledged',
        'submit_blocked',
        'submission_issue',
        'score',
        'uncapped_score',
    )
    return {
        key: summary.get(key, NO_CHECK_JOB_DEFAULTS.get(key)) for key in summary_keys
    }


def lean_cause_row(cause, *, include_hash=True, include_new=True):
    """Bounded FixListLeanCause shared by view=lean and fix_list_delta."""
    from packages.contracts.schemas import FIX_ACTION_LABELS

    def action(row, cause_shift_ids):
        full_scope = row.get('scope') or {}
        dates = full_scope.get('dates') or {
            'starts_on': full_scope.get('starts_on'),
            'ends_on': full_scope.get('ends_on'),
        }
        scope = {
            'person_ids': list(full_scope.get('person_ids') or []),
            'dates': dates,
            'classification': full_scope.get('classification'),
            'prefills': list(full_scope.get('prefills') or []),
        }
        raw_shift_ids = full_scope.get('shift_ids')
        shift_ids = (
            list(cause_shift_ids or [])
            if raw_shift_ids is None
            else list(raw_shift_ids)
        )
        if shift_ids != list(cause_shift_ids or []):
            scope['shift_ids'] = shift_ids
        for key in ('shift_id', 'keep_existing'):
            if key in full_scope:
                scope[key] = full_scope[key]
        return {
            'kind': row['kind'],
            'label': FIX_ACTION_LABELS[row['kind']],
            'available': row.get('available', True),
            'unavailable_reason': row.get('unavailable_reason'),
            'scope': scope,
        }

    def attribution(item):
        value = item.get('attribution')
        if not value:
            return None
        attr_keys = (
            'classification',
            'group_ids',
            'responsible_group_ids',
            'required_group_ids',
            'complete',
        )
        return {
            'kind': value.get('kind') or value.get('classification'),
            **{key: value.get(key) for key in attr_keys},
        }

    def first_rule(item):
        for row in item.get('rule_lines') or ():
            if row.get('rule_id'):
                return row
        for row in item.get('evidence') or ():
            if row.get('rule_id'):
                detail = row.get('detail') or {}
                return {
                    'rule_id': row['rule_id'],
                    'line_id': row.get('line_id') or detail.get('line_id'),
                    'slot': row.get('slot') or detail.get('slot'),
                }
        if item.get('rule_id') is not None:
            return item
        return {}

    where = cause.get('where')
    session_findings = dict(cause.get('session_findings') or {})
    session_keys = set(session_findings.values())
    finding_keys = []
    seen = set()
    for key in cause.get('finding_keys') or ():
        if key in session_keys or key in seen:
            continue
        seen.add(key)
        finding_keys.append(key)
    rule = first_rule(cause)
    shift_ids = list(cause.get('shift_ids') or [])
    rule_version = (
        cause.get('rule_version')
        if cause.get('rule_version') is not None
        else rule.get('policy_revision')
    )
    where_label = (
        {'label': where['label']}
        if isinstance(where, dict) and 'label' in where
        else None
    )
    flags = {
        key: True
        for key in ('already_published', 'from_absence')
        if cause.get(key)
    }
    row = {
        'id': cause['id'],
        'level': cause['level'],
        'sentence': cause['sentence'],
        'shift_ids': shift_ids,
        'group': cause.get('group'),
        'action': action(cause['action'], shift_ids),
        'fixes': [action(item, shift_ids) for item in cause.get('fixes', [])],
        'safety': cause['safety'],
        'acknowledgeable': cause['acknowledgeable'],
        **({'new': bool(cause.get('new'))} if include_new else {}),
        'detail_line': cause.get('detail_line', ''),
        'supervisor_shortfalls': list(cause.get('supervisor_shortfalls') or []),
        'where': where_label,
        'session_findings': session_findings,
        'finding_keys': finding_keys,
        'person_ids': list(cause.get('person_ids') or []),
        'rule_id': rule.get('rule_id'),
        'line_id': rule.get('line_id'),
        'line': rule.get('line'),
        'slot': rule.get('slot'),
        'source_kind': rule.get('source_kind'),
        'policy_revision': rule.get('policy_revision'),
        'rule_version': rule_version,
        'remediation_type': cause.get('remediation_type'),
        'comparison': rule.get('comparison'),
        'catalogue_id': rule.get('catalogue_id'),
        'adjustable': rule.get('adjustable'),
        'exception_allowed': rule.get('exception_allowed'),
        'attribution': attribution(cause),
        'acknowledgement': cause.get('acknowledgement'),
        **flags,
        **({'absence_open': cause['absence_open']} if cause.get('absence_open') else {}),
    }
    if include_hash:
        row_for_hash = row if include_new else {**row, 'new': bool(cause.get('new'))}
        row['row_hash'] = lean_row_hash(row_for_hash)
    return row


def lean_fix_list(value):
    """Bounded reader projection over Fix-list causes, with per-row hashes."""
    header = {
        key: value.get(key) for key in ('workspace_id', 'revision', 'fingerprint')
    }
    notices = {'rule_notices': value['rule_notices']} if 'rule_notices' in value else {}
    return {
        **header,
        'summary': lean_fix_list_summary(value['summary']),
        'causes': [lean_cause_row(cause) for cause in value['causes']],
        'review_items': value.get('review_items', []),
        'planning_context': value.get('planning_context'),
        **notices,
    }


def _wrap_raw_patch(value):
    if isinstance(value, dict) and _PATCH_MARKERS.intersection(value):
        return {'$v': value}
    return value


def _patch_encoded_len(value):
    return len(
        json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=str)
    )


def _diff_lean_value(before, after):
    if isinstance(before, dict) and isinstance(after, dict):
        removed = sorted(key for key in before if key not in after)
        updated = {
            key: (
                _diff_lean_value(before[key], after[key])
                if key in before
                else _wrap_raw_patch(after[key])
            )
            for key in after
            if key not in before or before[key] != after[key]
        }
        patch = {
            **({'$d': updated} if updated else {}),
            **({'$u': removed} if removed else {}),
        }
        raw = _wrap_raw_patch(after)
        return patch if _patch_encoded_len(patch) < _patch_encoded_len(raw) else raw
    if isinstance(before, list) and isinstance(after, list):
        sorted_strings = (
            all(isinstance(item, str) for item in before)
            and all(isinstance(item, str) for item in after)
            and before == sorted(set(before))
            and after == sorted(set(after))
        )
        if sorted_strings:
            before_set, after_set = set(before), set(after)
            added = sorted(after_set - before_set)
            removed = sorted(before_set - after_set)
            set_patch = {
                '$s': {
                    **({'a': added} if added else {}),
                    **({'r': removed} if removed else {}),
                }
            }
            if _patch_encoded_len(set_patch) < _patch_encoded_len(after):
                return set_patch
        elif len(before) == len(after) > 0:
            pairs = enumerate(zip(before, after, strict=True))
            item_patches = {
                str(idx): _diff_lean_value(old_item, new_item)
                for idx, (old_item, new_item) in pairs
                if old_item != new_item
            }
            list_patch = {'$l': item_patches}
            if _patch_encoded_len(list_patch) < _patch_encoded_len(after):
                return list_patch
        return after
    return _wrap_raw_patch(after)


_PATCH_FAILED = object()


def _apply_lean_patch(before, patch):
    if isinstance(patch, dict) and _PATCH_MARKERS.intersection(patch):
        if '$v' in patch:
            return patch['$v']
        if '$s' in patch:
            spec = patch['$s']
            if not isinstance(before, list) or not isinstance(spec, dict):
                return _PATCH_FAILED
            added = spec.get('a') or []
            removed = spec.get('r') or []
            if not isinstance(added, list) or not isinstance(removed, list):
                return _PATCH_FAILED
            if not all(isinstance(x, str) for x in (*before, *added, *removed)):
                return _PATCH_FAILED
            rem = set(removed)
            return sorted({*(x for x in before if x not in rem), *added})
        if '$l' in patch:
            spec = patch['$l']
            if not isinstance(before, list) or not isinstance(spec, dict):
                return _PATCH_FAILED
            out = list(before)
            for idx_str, item_patch in spec.items():
                try:
                    idx = int(idx_str)
                except (TypeError, ValueError):
                    return _PATCH_FAILED
                if idx < 0 or idx >= len(out):
                    return _PATCH_FAILED
                patched_item = _apply_lean_patch(out[idx], item_patch)
                if patched_item is _PATCH_FAILED:
                    return _PATCH_FAILED
                out[idx] = patched_item
            return out
        if '$d' in patch or '$u' in patch:
            if not isinstance(before, dict):
                return _PATCH_FAILED
            out = dict(before)
            unset = patch.get('$u') or []
            if not isinstance(unset, list):
                return _PATCH_FAILED
            for key in unset:
                out.pop(key, None)
            updates = patch.get('$d') or {}
            if not isinstance(updates, dict):
                return _PATCH_FAILED
            for key, subpatch in updates.items():
                if key in out:
                    patched_val = _apply_lean_patch(out.get(key), subpatch)
                elif isinstance(subpatch, dict) and '$v' in subpatch:
                    patched_val = subpatch['$v']
                else:
                    patched_val = subpatch
                if patched_val is _PATCH_FAILED:
                    return _PATCH_FAILED
                out[key] = patched_val
            return out
        return _PATCH_FAILED
    return patch


# Bound the optional patch independently of the IDs used for edit notifications.
MAX_FIX_PATCH_ROWS = 64
MAX_FIX_PATCH_BYTES = 32 * 1024


def fix_list_delta(before, after):
    """Keep partial rows and hashes together so disclosure can drop the whole patch.
    The transport separately invalidates older readers' closed-panel caches."""
    old = {c['id']: c for c in (before or {}).get('causes', [])}
    current = {c['id']: c for c in (after or {}).get('causes', [])}
    added = sorted(current.keys() - old.keys())
    cleared = sorted(old.keys() - current.keys())
    changed = sorted(cid for cid in old.keys() & current.keys() if old[cid] != current[cid])
    after_summary = (after or {}).get('summary')
    delta = {
        'base': None,
        'cleared': cleared,
        'new': added,
        'changed': changed,
        'summary': lean_fix_list_summary(after_summary) if isinstance(after_summary, dict) else None,
    }
    if len(added) + len(changed) + len(cleared) > MAX_FIX_PATCH_ROWS:
        return {**delta, 'reread_required': True}

    rows, causes, patches = [], {}, {}
    for cid, cause in current.items():
        row = lean_cause_row(cause, include_hash=False)
        rows.append([cid, lean_row_hash(row)])
        row.pop('new')
        if cid not in old:
            causes[cid] = row
        elif old[cid] != cause:
            previous = lean_cause_row(old[cid], include_hash=False, include_new=False)
            if previous != row:
                patches[cid] = _diff_lean_value(previous, row)
    patch = {'rows': rows, 'causes': [causes[cid] for cid in added], 'patches': patches}
    delta['changed'] = sorted(patches)
    encoded = json.dumps(patch, ensure_ascii=False, separators=(',', ':'), default=str)
    if len(encoded.encode('utf-8', errors='backslashreplace')) > MAX_FIX_PATCH_BYTES:
        return {**delta, 'reread_required': True}
    before_summary = (before or {}).get('summary') or {}
    if before and before.get('fingerprint') and before_summary.get('checked_at'):
        delta['base'] = {'fingerprint': before['fingerprint'], 'checked_at': before_summary['checked_at']}
    return {**delta, 'lean_patch': patch}


def apply_fix_list_delta(
    held,
    delta,
    *,
    workspace_id=None,
    revision=None,
    fingerprint=None,
    base_publication_id=None,
    scope=None,
    reread_required=False,
    inputs_stale=False,
    group_version_id=None,
):
    """Apply an exact fix_list_delta to held view=lean; None on any mismatch."""
    if not isinstance(held, dict) or not isinstance(delta, dict):
        return None
    blocked = (
        reread_required
        or delta.get('reread_required')
        or base_publication_id
        or scope == 'published_changes'
        or inputs_stale
        or group_version_id
    )
    if blocked:
        return None
    planning_context = held.get('planning_context')
    if isinstance(planning_context, dict) and planning_context.get('groups'):
        return None
    held_causes = held.get('causes')
    if not isinstance(held_causes, list):
        return None
    if any(
        c.get('attribution') not in (None, UNASSIGNED_LEAN_ATTRIBUTION)
        for c in held_causes
    ):
        return None
    if workspace_id is not None and held.get('workspace_id') not in (
        None,
        workspace_id,
    ):
        return None
    base = delta.get('base')
    held_summary = held.get('summary') or {}
    if (
        not isinstance(base, dict)
        or not isinstance(base.get('revision'), int)
        or not isinstance(base.get('fingerprint'), str)
        or not base['fingerprint']
        or not isinstance(base.get('checked_at'), str)
        or not base['checked_at']
    ):
        return None
    if (
        held.get('revision') != base['revision']
        or held.get('fingerprint') != base['fingerprint']
        or not held_summary.get('checked_at')
        or aware(held_summary['checked_at']) != aware(base['checked_at'])
    ):
        return None
    if (
        revision is not None
        and held.get('revision') is not None
        and revision <= held['revision']
    ):
        return None

    cleared = delta.get('cleared') or []
    added_ids = delta.get('new') or []
    changed_ids = delta.get('changed') or []
    patch = delta.get('lean_patch')
    if not isinstance(patch, dict):
        return None
    added_causes = patch.get('causes')
    patches = patch.get('patches')
    if not isinstance(added_causes, list) or not isinstance(patches, dict):
        return None
    summary = delta.get('summary')
    if not isinstance(summary, dict):
        return None

    if delta.get('pending'):
        if cleared or added_ids or changed_ids or added_causes or patches:
            return None
        return {
            **held,
            'revision': revision if revision is not None else held.get('revision'),
            'summary': {**held_summary, **summary},
        }

    if held_summary.get('checking'):
        return None
    rows = patch.get('rows')
    if not isinstance(rows, list):
        return None

    use_unassigned_attribution = isinstance(planning_context, dict) or any(
        c.get('attribution') == UNASSIGNED_LEAN_ATTRIBUTION for c in held_causes
    )
    cleared_set = set(cleared)
    new_set = set(added_ids)
    changed_set = set(changed_ids)
    if set(patches.keys()) != changed_set:
        return None

    by_id = {}
    for cause in held_causes:
        cid = cause.get('id')
        if not isinstance(cid, str) or cid in cleared_set:
            continue
        plain = {k: v for k, v in cause.items() if k not in ('new', 'row_hash')}
        if plain.get('attribution') == UNASSIGNED_LEAN_ATTRIBUTION:
            plain['attribution'] = None
        by_id[cid] = plain

    for cid in changed_ids:
        if cid not in by_id:
            return None
        patched = _apply_lean_patch(by_id[cid], patches[cid])
        if (
            patched is _PATCH_FAILED
            or not isinstance(patched, dict)
            or patched.get('id') != cid
        ):
            return None
        by_id[cid] = patched

    added_seen = set()
    for cause in added_causes:
        if not isinstance(cause, dict) or not isinstance(cause.get('id'), str):
            return None
        cid = cause['id']
        if cid not in new_set or cid in added_seen:
            return None
        added_seen.add(cid)
        by_id[cid] = {k: v for k, v in cause.items() if k not in ('new', 'row_hash')}
    if added_seen != new_set:
        return None

    if len(rows) != len(by_id):
        return None
    next_causes = []
    seen = set()
    for entry in rows:
        if (
            not isinstance(entry, (list, tuple))
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or not isinstance(entry[1], str)
            or entry[0] in seen
            or entry[0] not in by_id
        ):
            return None
        cid, expected_hash = entry
        seen.add(cid)
        row = {**by_id[cid], 'new': cid in new_set}
        if use_unassigned_attribution and row.get('attribution') is None:
            row['attribution'] = dict(UNASSIGNED_LEAN_ATTRIBUTION)
        if lean_row_hash(row) != expected_hash:
            return None
        row['row_hash'] = expected_hash
        next_causes.append(row)

    next_summary = dict(summary)
    for key in _PRESERVED_CHECK_JOB_FIELDS:
        if next_summary.get(key) is None and held_summary.get(key) is not None:
            next_summary[key] = held_summary[key]

    must_count = sum(1 for c in next_causes if c.get('level') == 'must')
    could_count = sum(1 for c in next_causes if c.get('level') == 'could')
    if must_count != next_summary.get('must') or could_count != next_summary.get(
        'could'
    ):
        return None

    next_context = planning_context
    if isinstance(planning_context, dict) and isinstance(
        planning_context.get('counts'), dict
    ):
        next_context = {
            **planning_context,
            'counts': {**planning_context['counts'], 'unassigned': len(next_causes)},
        }

    next_workspace = (
        workspace_id if workspace_id is not None else held.get('workspace_id')
    )
    next_revision = revision if revision is not None else held.get('revision')
    next_fp = delta.get('fingerprint') or fingerprint or held.get('fingerprint')
    return {
        **held,
        'workspace_id': next_workspace,
        'revision': next_revision,
        'fingerprint': next_fp,
        'summary': next_summary,
        'causes': next_causes,
        'planning_context': next_context,
    }


def fix_list_effect_projection(before_data, before_validation, after_data, after_validation):
    """Owned presentation hook for the shared D6/rota-adjustment effect service."""
    phases = []
    for data, validation in ((before_data, before_validation), (after_data, after_validation)):
        focus = set(data['focus_ids'])
        # A stored before-check may carry a context built from older inputs: always rebuild it from this data.
        check = {**validation, 'fix_list_context': fix_list_context(data)}
        summary = rota_summary(check, [row for row in data['shifts'] if row['id'] in focus],
                               (data.get('workspace') or {}).get('accepted_issues') or [])
        phases.append({'validation': validation, 'summary': summary, 'fix_list': summary['fix_list']})
    return {'before': phases[0], 'after': phases[1],
            'fix_list_delta': fix_list_delta(phases[0]['fix_list'], phases[1]['fix_list'])}


def remember_fix_list(previous, current, *, submitted=False, accepted_issues=(), summary_cache=None):
    """Persist only derived ID receipts in the existing check JSON; edits retain their normal Undo."""
    from .draft_assignment_rules import settled_assignment_limits
    before = rota_summary(previous, accepted_issues=accepted_issues, compact=True, cache=summary_cache)['fix_list'] if previous else None
    at = current['evaluated_at']
    day = aware(at).astimezone(ZoneInfo((current.get('fix_list_context') or {}).get('timezone', DEFAULT_TIME_ZONE))).date().isoformat()
    state = (previous or {}).get('fix_list_state') or {}
    since = state.get('since')
    reset_since = submitted or not since or since.get('day') != day
    previous_ids = [c['id'] for c in (before or {'causes': []})['causes']]
    settled = settled_assignment_limits(previous or {}, current)
    current['fix_list_state'] = {'previous_ids': previous_ids, 'since': None if reset_since else since, **settled}
    after = rota_summary(current, accepted_issues=accepted_issues, compact=True, cache=summary_cache)['fix_list']
    if reset_since:
        since = {'at': at, 'day': day, 'ids': [c['id'] for c in after['causes']]}
        current['fix_list_state'] = {'previous_ids': previous_ids, 'since': since, **settled}
        after = {**after, 'summary': {**after['summary'], 'since': {'at': at, 'cleared': 0, 'new': 0}}}
    current['fix_list_delta'] = fix_list_delta(before, after)
    return current


def _proposal_changes(result, source=None):
    """Deduplicated proposal edits matching the review list: removing and re-adding the same person on a session is one change."""
    additions = list(result.get('additions') or [])
    removals = list(result.get('removals') or [])
    replaced = {
        (row['shift_id'], participant['person_id'])
        for row in additions
        for participant in (row.get('participant'),)
        if isinstance(row, dict) and isinstance(participant, dict)
        and row.get('shift_id') is not None and participant.get('person_id') is not None
    }
    by_assignment = {}
    if isinstance(source, dict) and any(isinstance(row, dict) and row.get('person_id') is None for row in removals):
        by_assignment = {
            (shift.get('id'), participant.get('id')): participant.get('person_id')
            for shift in source.get('shifts') or [] if isinstance(shift, dict)
            for participant in shift.get('participants') or [] if isinstance(participant, dict)
            if shift.get('id') is not None and participant.get('id') is not None and participant.get('person_id') is not None
        }
    kept_removals = []
    for row in removals:
        if isinstance(row, dict):
            sid = row.get('shift_id')
            pid = row.get('person_id')
            if pid is None and by_assignment:
                pid = by_assignment.get((sid, row.get('assignment_id')))
            if sid is not None and pid is not None and (sid, pid) in replaced:
                continue
        kept_removals.append(row)
    return [*additions, *kept_removals]


def generation_fix_lists_fallback(source, result):
    """Return a conservative projection when display-only Fix list wording cannot be built."""
    from copy import deepcopy
    from packages.contracts.rule_catalogue import FIX_LIST_WORDS

    sentence = FIX_LIST_WORDS['generation_fallback']
    saved = source.get('fix_list_before')
    if isinstance(saved, dict):
        before = deepcopy(saved)
    else:
        validation = result.get('validation') if isinstance(result.get('validation'), dict) else {}
        summary = result.get('summary') if isinstance(result.get('summary'), dict) else {}
        required = max(int(summary.get('required_places') or 0), 0)
        filled = max(int(summary.get('filled_places') or 0), 0)
        must = max(int(validation.get('error_count') or 0), 0)
        before = {'workspace_id': (source.get('workspace') or {}).get('id'), 'revision': None,
                  'fingerprint': source.get('fingerprint'),
                  'summary': {'submission_issue': None, 'population_note': None, 'must': must, 'could': 0,
                      'checking': False, 'since': None, 'checked_at': None,
                      'places_filled': filled, 'places_total': required, 'places_open': max(required - filled, 0),
                      'checks_must': must, 'checks_could': 0, 'fairness_checks': 0, 'acknowledged': 0,
                      'submit_blocked': bool(must), 'score': None, 'uncapped_score': None,
                      'could_score_gain': None}, 'causes': [], 'review_items': [], 'planning_context': None}
    after = deepcopy(before)
    after['fingerprint'] = result.get('input_fingerprint') or after.get('fingerprint')
    changes = len(_proposal_changes(result, source))
    return {'fix_list_before': before, 'fix_list_after': after,
            'open_places_before': None, 'open_places_after': (result.get('summary') or {}).get('open_places_count'),
            'score_delta': None,
            'changes_by_cause': [{'cause_id': None, 'sentence': sentence, 'level': 'could', 'changes': changes}],
            'fix_list_fallback': sentence}


def _generation_fix_lists(source, result):
    """Project a saved proposal in its complete rota context, outside any writer transaction."""
    from copy import deepcopy
    from .validation import evaluate
    from .score import saved_draft, saved_rota_score, selected_audience
    from .time import now
    scoring = source.get('generation_defaults', source.get('generation_options'))
    before = deepcopy({**source, **source.get('score_context', {})})
    after = deepcopy(before)
    removed = {(row['shift_id'], row['assignment_id']) for row in result.get('removals', [])}
    added = {}
    for row in result.get('additions', []):
        added.setdefault(row['shift_id'], []).append(row['participant'])
    for shift in after['shifts']:
        shift['participants'] = [p for p in shift['participants'] if (shift['id'], p.get('id')) not in removed] + added.get(shift['id'], [])
    scoped = selected_audience(before)
    if scoped:
        # Match score_before: selecting people for a run doesn't add them to the saved draft.
        before = saved_draft(before, applied=False)
    lists = []
    for data, saved in ((before, source.get('fix_list_before')), (after, None)):
        if saved is not None:
            lists.append(saved)
            continue
        if data is after and scoped and not (removed or added):
            # Apply cannot record an empty pass. Like score_saved, retain the whole draft's
            # findings even when the selected people alone met every minimum.
            lists.append(deepcopy(lists[0]))
            continue
        check = dict(result['validation']) if data is after and result.get('validation') is not None else evaluate(data, _skip_rounds=True)
        score = (result.get('summary') or {}).get('score_saved' if data is after else 'score_before')
        check['score'] = score if score is not None else saved_rota_score(data, check, scoring)
        check.update(fix_list_context=fix_list_context(data), evaluated_at=now().isoformat())
        lists.append(rota_summary(check, accepted_issues=(source.get('workspace') or {}).get('accepted_issues') or [])['fix_list'])
    causes_by_shift = {}
    for cause in lists[0]['causes']:
        for sid in cause['action']['scope']['shift_ids']:
            causes_by_shift.setdefault(sid, cause['id'])
    changes = {}
    for row in _proposal_changes(result, before):
        cid = causes_by_shift.get(row['shift_id'])
        changes[cid] = changes.get(cid, 0) + 1
    causes = {cause['id']: cause for cause in lists[0].get('causes', [])}
    return {'fix_list_before': lists[0], 'fix_list_after': lists[1],
        'open_places_before': lists[0]['summary']['places_open'], 'open_places_after': lists[1]['summary']['places_open'],
        'score_delta': round(lists[1]['summary']['uncapped_score'] - lists[0]['summary']['uncapped_score'], 1)
            if all(value['summary']['uncapped_score'] is not None for value in lists) else None,
        'changes_by_cause': [{'cause_id': cid, 'sentence': causes.get(cid, {}).get('sentence'),
                              'level': causes.get(cid, {}).get('level'), 'changes': count}
                             for cid, count in sorted(changes.items(), key=lambda row: row[0] or '')]}


def generation_fix_lists(source, result, *, stopped=None):
    """Never let display-only wording turn a valid solver result into a failed job."""
    from .solver_control import Cancelled, TimeLimit
    # Stop has already spent its shared finalization allowance; do not start more validation or scoring here.
    if result.get('stop_reason') == 'operator_stop':
        return generation_fix_lists_fallback(source, result)
    if stopped is not None:
        previous_check = source.get('_check_budget', lambda: None)
        def check():
            if stopped():
                raise Cancelled()
            previous_check()
        source = {**source, '_check_budget': check}
    try:
        source.get('_check_budget', lambda: None)()
        return _generation_fix_lists(source, result)
    except (Cancelled, TimeLimit):
        return generation_fix_lists_fallback(source, result)
    except Exception as exc:
        origin = exc.__traceback__
        while origin is not None and origin.tb_next is not None:
            origin = origin.tb_next
        fallback = generation_fix_lists_fallback(source, result)
        fallback['_fix_list_presentation_error'] = {
            'error_code': type(exc).__name__,
            'error_location': {'module': origin.tb_frame.f_globals.get('__name__'),
                               'function': origin.tb_frame.f_code.co_name,
                               'line': origin.tb_lineno} if origin is not None else None}
        return fallback


def grouped_findings(findings, coverage):
    """Keep a cover shortfall caused solely by assigned people's blockers on those issues."""
    blockers = {}
    for finding in findings:
        if finding['severity'] == 'error' and finding['code'] in {
                'UNAVAILABLE', 'NOT_ELIGIBLE', 'EXTERNAL_ROTATION', 'RESTRICTION'} and finding.get('person_id'):
            blockers.setdefault(finding.get('shift_id'), []).append(finding)
    segments = {(row['shift_id'], row.get('start'), row.get('end')): row for row in coverage}
    derived, kept = {}, []
    for finding in findings:
        if finding['code'] != 'COVERAGE_GAP' or finding['severity'] != 'error':
            kept.append(finding)
            continue
        row = segments.get((finding.get('shift_id'), finding.get('start'), finding.get('end')), {})
        # A gap the change opens never goes under a blocker the published rota had already (#4952).
        causes = [f for f in blockers.get(finding.get('shift_id'), [])
                  if bool(f.get('already_published')) == bool(finding.get('already_published')) and f.get('start') and f.get('end') and finding.get('start') and finding.get('end')
                  and aware(f['start']) <= aware(finding['start']) and aware(finding['end']) <= aware(f['end'])]
        excluded = row.get('scheduled', 0) - row.get('available_eligible', 0)
        if (row.get('scheduled', 0) >= (finding.get('detail') or {}).get('required', 1)
                and 0 < excluded <= len({f['person_id'] for f in causes})):
            shortfalls = derived.setdefault(id(causes[0]), [])
            shortfalls.append({**finding, 'detail': {k: v for k, v in (finding.get('detail') or {}).items()
                                                   if k != 'derived_findings'}})
            shortfalls.extend({**finding, **f} for f in (finding.get('detail') or {}).get('derived_findings', []))
        else:
            kept.append(finding)
    return [{**f, 'detail': {**(f.get('detail') or {}),
                            'derived_findings': [*(f.get('detail') or {}).get('derived_findings', []), *derived[id(f)]]}}
            if id(f) in derived else f for f in kept]


def normalized_score(score):
    if not score or not isinstance(score.get('settings'), dict):
        return score
    return {**score, 'settings': {k: v for k, v in score['settings'].items() if k != 'tolerance'}}


def shown_findings(findings, coverage):
    """The issues of a stored check as they are shown and counted: one per cause, or per rule, person and window."""
    from .validation import grouped_rule_findings
    return grouped_rule_findings(grouped_findings(findings, coverage), ())


ROUND_EVIDENCE_KEYS = frozenset({
    'weekly_rounds', 'rejected_rounds', '_rounds_pending',
    'ranked_turns', 'rejected_turns', '_ranked_pending',
})


def public_check(check):
    """Drop internal check keys and round-allocation evidence without mutating stored validation."""
    if not isinstance(check, dict):
        return check
    from .validation import INTERNAL_CHECK_KEYS
    excluded = INTERNAL_CHECK_KEYS | ROUND_EVIDENCE_KEYS
    return {key: value for key, value in check.items()
            if key not in excluded and not (isinstance(key, str) and key.startswith('_'))}


def normalized_check(check):
    """Project historical findings without changing stored validation or its safety verdict."""
    if not check:
        return check
    from .coverage import coverage_rows
    check = public_check(check)
    result = check
    score = normalized_score(check.get('score')) if not check.get('scope') else None
    if 'findings' in check:
        findings = shown_findings(check['findings'], check.get('coverage', []))
        errors = sum(f['severity'] == 'error' for f in findings)
        result = {**check, 'findings': findings, 'error_count': errors,
                  'warning_count': sum(f['severity'] == 'warning' for f in findings)}
        if score:
            score = {**score, 'blocking_count': errors}
    if (score and score.get('score') is not None and 'coverage' in check
            and not any(row['status'] not in {'cancelled', 'closed'} for row in check['coverage'])):
        score = None
    if 'coverage' in result:
        result = {**result, 'coverage': coverage_rows(result)}
    return {**result, 'score': score} if 'score' in check else result


def cause_groups(findings):
    """Group the same missing opportunity across people/rules; keep their stable issue references."""
    groups = {}
    for finding in findings:
        cause = finding.get('cause')
        if not cause:
            continue
        hints = finding.get('fix_hints', [])
        selector = {k: v for k, v in (hints[0]['prefill'] if hints else {}).items()
                    if k not in {'person_id', 'rule_id', 'shift_ids', 'starts_on', 'ends_on'}}
        identity = json.dumps([cause['code'], finding['severity'], selector], sort_keys=True)
        group = groups.setdefault(identity, {'key': hashlib.sha256(identity.encode()).hexdigest()[:20],
            'code': cause['code'], 'severity': finding['severity'], 'count': 0,
            'finding_keys': set(), 'person_ids': set(), 'rule_ids': set(), 'fix_hints': {}})
        if finding['key'] not in group['finding_keys']:
            group['count'] += 1
            group['finding_keys'].add(finding['key'])
        for field in ('person_id', 'rule_id'):
            if finding.get(field):
                group[field + 's'].add(finding[field])
        for hint in hints:
            # A group can span independently checked windows. Each form keeps its own exact range.
            global_action = hint['action'] in {'add_sessions', 'run_auto_schedule', 'open_rota'}
            value = {**hint, 'prefill': {**hint['prefill'], **({'person_id': None, 'rule_id': None} if global_action else {})}}
            group['fix_hints'][json.dumps(value, sort_keys=True)] = value
    return [{**g, 'finding_keys': sorted(g['finding_keys']), 'person_ids': sorted(g['person_ids']), 'rule_ids': sorted(g['rule_ids']),
             'fix_hints': list(g['fix_hints'].values())} for g in groups.values()]


def repair_task_identity(finding_key, observation):
    from .finding_causes import COVERAGE_CODES
    detail = observation.get('detail') or {}
    shifts = sorted(set(detail.get('affected_shift_ids') or ([observation['shift_id']] if observation.get('shift_id') else [])))
    interval = observation['code'] in COVERAGE_CODES and shifts and observation.get('start') and observation.get('end')
    identity = json.dumps(['coverage', shifts, observation['start'], observation['end']] if interval else ['issue', finding_key], sort_keys=True)
    return shifts, identity


def repair_counts(findings):
    """Compact counts use the full links' task identities, without constructing references, causes or hints."""
    from .validation import finding_observations
    blocking, advisory, observations = set(), set(), 0
    for finding in findings:
        key = issue_key(finding)
        for observation in finding_observations({'findings': [finding]}):
            observations += 1
            if observation['severity'] in {'error', 'warning'}:
                _, identity = repair_task_identity(key, observation)
                (blocking if observation['severity'] == 'error' else advisory).add(identity)
    return {'total_tasks': len(blocking | advisory), 'blocking_tasks': len(blocking),
            'advisory_tasks': len(advisory - blocking), 'observations': observations}


def requirement_references(findings, accepted_issues):
    """Exact source/interval observations behind compatible issue keys and overlapping repair tasks."""
    from .validation import finding_observations, remediation_type_for
    from .finding_identity import public_finding_key
    accepted = accepted_by_key(accepted_issues)
    issues, observations, tasks = [], [], {}
    for finding in findings:
        key = issue_key(finding)
        canonical_key = finding.get('finding_key') or public_finding_key(finding)
        detail_top = finding.get('detail') or {}
        f_remediation = finding.get('remediation_type') or remediation_type_for(
            finding.get('code'), detail=detail_top)
        issues.append({**{k: finding.get(k) for k in ('code', 'severity', 'shift_id', 'person_id', 'rule_id', 'rule_version')},
                       'remediation_type': f_remediation,
                       **{k: finding[k] for k in ('cause', 'fix_hints') if k in finding},
                       **({'supervisor_shortfalls': detail_top['supervisor_shortfalls']}
                          if detail_top.get('supervisor_shortfalls') else {}),
                       **{key: detail_top[key] for key in (
                           'lead_rejection_dimensions', 'lead_tier_summary',
                           'lead_candidate_count', 'lead_rejected_candidate_count')
                          if key in detail_top},
                       'key': key, 'finding_key': canonical_key, 'accepted': acceptance(accepted, finding) is not None})
        for observation in finding_observations({'findings': [finding]}):
            detail = observation.get('detail') or {}
            obs_remediation = observation.get('remediation_type') or remediation_type_for(
                observation.get('code'), detail=detail)
            ref = {**{k: observation.get(k) for k in ('code', 'severity', 'shift_id', 'person_id', 'rule_id', 'rule_version', 'start', 'end')},
                   'remediation_type': obs_remediation,
                   'issue_key': key, 'finding_key': canonical_key, 'line': detail.get('line'), 'slot': detail.get('slot'),
                   **({'supervisor_shortfalls': detail['supervisor_shortfalls']}
                      if detail.get('supervisor_shortfalls') else {})}
            # Include every source dimension, so independent same-window requirements never share an ID.
            identity = json.dumps([ref, detail], sort_keys=True)
            ref['id'] = hashlib.sha256(identity.encode()).hexdigest()
            if observation.get('evidence_state'):
                ref['evidence_state'] = observation['evidence_state']
            observations.append(ref)
            if observation['severity'] not in {'error', 'warning'}:
                continue
            shifts, task_identity = repair_task_identity(key, observation)
            task = tasks.setdefault(task_identity, {'key': hashlib.sha256(task_identity.encode()).hexdigest(),
                'shift_ids': shifts, 'start': ref['start'], 'end': ref['end'], 'severity': observation['severity'],
                'finding_keys': set(), 'canonical_finding_keys': set(), 'observation_ids': set()})
            if observation['severity'] == 'error':
                task['severity'] = 'error'
            task['finding_keys'].add(key)
            task['canonical_finding_keys'].add(canonical_key)
            task['observation_ids'].add(ref['id'])
    return issues, observations, [{**task, 'finding_keys': sorted(task['finding_keys']),
        'canonical_finding_keys': sorted(task['canonical_finding_keys']),
        'observation_ids': sorted(task['observation_ids'])} for task in tasks.values()]


def cause_summary(validation, accepted_issues=()):
    """The bounded cause-panel projection, without sessions or full Fix-list evidence."""
    from .validation import finding_observations
    check = normalized_check(validation) or {}
    findings = check.get('findings', [])
    issues, observations, tasks = requirement_references(findings, accepted_issues)
    cause_refs = []
    for finding, ref in zip(findings, issues):
        for observation in finding_observations({'findings': [finding]}):
            if observation.get('cause'):
                cause_refs.append({**ref, 'severity': observation['severity'],
                                   'cause': observation['cause'],
                                   'fix_hints': observation.get('fix_hints', [])})
    return {'observations': observations, 'repair_tasks': tasks,
            'cause_groups': cause_groups(cause_refs)}


def blocking_without_open_places(findings, deficits, legacy_open):
    """A parent belongs to open-seat repair only if every mandatory observation fits that exact deficit."""
    from .validation import finding_observations

    def seat_repair(observation):
        detail = observation.get('detail') or {}
        # Old unsegmented base gaps already denote an open place; never infer a scoped requirement from them.
        if (observation['code'] == 'COVERAGE_GAP' and not observation.get('start') and not observation.get('end')
                and legacy_open.get(observation.get('shift_id'), 0) > 0):
            return True
        if (observation['code'] not in {'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP'}
                or detail.get('affected_shift_ids') or not observation.get('start') or not observation.get('end')):
            return False
        deficit = deficits.get((observation.get('shift_id'), aware(observation['start']), aware(observation['end'])), 0)
        return 0 < detail.get('required', 0) - detail.get('available', 0) <= deficit

    return sum(f['severity'] == 'error' and not all(seat_repair(o) for o in
        finding_observations({'findings': [f]}) if o['severity'] == 'error') for f in findings)


def rota_summary(validation, shifts=None, accepted_issues=(), *, compact=False, cache=None):
    """A place is one required person on a session, filled throughout its required intervals.

    Count a session once: peak required cover and greatest coverage deficit across
    its intervals, including scoped/skill requirements. Non-staffing safety issues remain separate.
    Issues count findings, rather than affected sessions or people.
    """
    if cache is not None:
        import pickle
        from .input_manifest import digest
        from .validation import INTERNAL_CHECK_KEYS
        value = {key: item for key, item in (validation or {}).items()
                 if key not in INTERNAL_CHECK_KEYS | {'fix_list_delta', '_command_scope', 'evaluated_at', 'input_manifest'}}
        state = value.get('fix_list_state')
        if isinstance(state, dict):
            # Check times and delta receipts only label the summary; reuse the Fix list across restamps and resets.
            kept_state = {k: v for k, v in state.items() if k not in {'previous_ids', 'since'}}
            if kept_state:
                value['fix_list_state'] = kept_state
            else:
                value.pop('fix_list_state', None)
        accepted = sorted(accepted_issues) if isinstance(accepted_issues, (set, frozenset)) else accepted_issues
        key = digest([bool(validation), value, shifts, accepted, compact])
        if key not in cache:
            cache[key] = pickle.dumps(rota_summary(validation, shifts, accepted_issues, compact=compact),
                                      protocol=pickle.HIGHEST_PROTOCOL)
        result = pickle.loads(cache[key])
        fix = result['fix_list']
        previous_ids = set(state['previous_ids']) if isinstance(state, dict) and 'previous_ids' in state else None
        for cause in fix['causes']:
            cause['new'] = (cause['id'] not in previous_ids) if previous_ids is not None else False
        summary = fix['summary']
        summary['checked_at'] = checked_at(validation or {})
        since = state.get('since') if isinstance(state, dict) else None
        ids = {c['id'] for c in fix['causes']}
        summary['since'] = ({'at': since['at'], 'cleared': len(set(since['ids']) - ids),
                             'new': len(ids - set(since['ids']))} if since else None)
        return result
    check = normalized_check(validation) or {}
    from .validation import finding_observations
    from .supervision_teams import session_supervision_summary
    sessions, deficits, legacy_open = {}, {}, {}
    coverage_has_supervision = set()
    for row in check.get('coverage', []):
        if row['status'] in {'cancelled', 'closed'}:
            continue
        first_interval = row['shift_id'] not in sessions
        session = sessions.setdefault(row['shift_id'], {'shift_id': row['shift_id'],
            'places_needed': 0, 'places_open': 0, 'extra_cover_places_open': 0, 'has_gap': False,
            'supervisor_count': 0, 'trainee_count': 0, 'pairing_credit': 0})
        # Historical checks may only retain a gap status: it still represents at least one required place.
        required = row['places_needed']
        session['places_needed'] = max(session['places_needed'], required)
        deficit = row['places_open']
        session['places_open'] = max(session['places_open'], deficit)
        if 'supervisor_count' in row or 'trainee_count' in row or 'pairing_credit' in row:
            coverage_has_supervision.add(row['shift_id'])
            session['supervisor_count'] = max(session['supervisor_count'], row.get('supervisor_count', 0))
            session['trainee_count'] = max(session['trainee_count'], row.get('trainee_count', 0))
            row_credit = row.get('pairing_credit', 0)
            if row.get('supervisors') and (not session.get('supervisors') or row_credit >= session['pairing_credit']):
                session['supervisors'] = row['supervisors']
            session['pairing_credit'] = max(session['pairing_credit'], row_credit)
        if row.get('start') and row.get('end') and row['status'] == 'gap':
            deficits[row['shift_id'], aware(row['start']), aware(row['end'])] = deficit
        if first_interval and not row.get('start') and not row.get('end'):
            legacy_open[row['shift_id']] = deficit
        else:
            legacy_open.pop(row['shift_id'], None)
        session['has_gap'] |= row['status'] == 'gap'
    for finding in finding_observations(check):
        session = sessions.get(finding.get('shift_id'))
        if finding['code'] == 'OPEN_EXTRA_COVER' and session is not None:
            detail = finding.get('detail') or {}
            session['extra_cover_places_open'] = max(session['extra_cover_places_open'],
                max(0, detail.get('required', 0) - detail.get('available', 0)))
    for session in sessions.values():
        session['places_filled'] = session['places_needed'] - session['places_open']
        session['other_gaps'] = session['has_gap'] and not session['places_open']
    findings = check.get('findings', [])
    issue_refs, observations, tasks, cause_refs = [], [], [], []
    if not compact:
        issue_refs, observations, tasks = requirement_references(findings, accepted_issues)
        for finding, ref in zip(findings, issue_refs):
            for observation in finding_observations({'findings': [finding]}):
                if observation.get('cause'):
                    cause_refs.append({**ref, 'severity': observation['severity'], 'cause': observation['cause'],
                                       'fix_hints': observation.get('fix_hints', [])})
    for shift in shifts or []:
        if inactive(shift):
            continue
        session = sessions.setdefault(shift['id'], {'shift_id': shift['id'], 'places_needed': 0,
            'places_filled': 0, 'places_open': 0, 'extra_cover_places_open': 0, 'has_gap': False, 'other_gaps': False,
            'supervisor_count': 0, 'trainee_count': 0, 'pairing_credit': 0})
        session.update(start=shift['start'], end=shift['end'], locked=shift.get('locked', False),
                       person_ids=sorted({p['person_id'] for p in shift['participants']}))
        if shift['id'] not in coverage_has_supervision:
            sup = session_supervision_summary(shift['participants'])
            session.update(supervisor_count=sup['supervisor_count'], trainee_count=sup['trainee_count'],
                           pairing_credit=sup['pairing_credit'])
            if sup['supervisors']:
                session['supervisors'] = sup['supervisors']
    # The full summary has already built the tasks that the compact counts identify.
    blocking_tasks = sum(task['severity'] == 'error' for task in tasks)
    counts = repair_counts(findings) if compact else {
        'total_tasks': len(tasks), 'blocking_tasks': blocking_tasks,
        'advisory_tasks': len(tasks) - blocking_tasks, 'observations': len(observations)}
    issues = {'blocking': check.get('error_count', 0), 'advisory': check.get('warning_count', 0)}
    issues['blocking_without_open_places'] = blocking_without_open_places(findings, deficits, legacy_open)
    score = check.get('score') if sessions else None
    if score is not None:
        uncapped = score.get('uncapped_score', score.get('raw', score['score']))
        score = {**score, 'uncapped_score': uncapped, 'blocking_count': issues['blocking'],
                 'capped': score['capped'] if isinstance(score.get('capped'), bool) else score['score'] < uncapped}
    result = {'checked': bool(validation), 'scope': check.get('scope'),
            'valid': bool(sessions) and check.get('valid') if validation else None,
            **{field: sum(s[field] for s in sessions.values())
               for field in ('places_needed', 'places_filled', 'places_open', 'extra_cover_places_open')},
            'sessions_with_gaps': sum(s['has_gap'] for s in sessions.values()),
            'other_gaps': sum(s['other_gaps'] for s in sessions.values()),
            'sessions_with_open_extra_cover': sum(s['extra_cover_places_open'] > 0 for s in sessions.values()),
            'issues': issues, 'score': score, 'session_count': len(sessions), 'repair_counts': counts,
            **({} if compact else {'sessions': list(sessions.values()), 'findings': issue_refs,
                'observations': observations, 'repair_tasks': tasks, 'cause_groups': cause_groups(cause_refs)})}
    if note := population_note(check):
        result['population_note'] = note
    # Issued-layer pills count stored findings; draft Fix lists count repair causes.
    extra = [f for f in findings if f['code'] == 'OPEN_EXTRA_COVER' and f['severity'] == 'warning']
    # A compact summary leaves its sessions out; the Fix list still reads their current locks.
    result['fix_list'] = fix_list(check, {**result, 'sessions': list(sessions.values())}, accepted_issues)
    # SX-13: the issued layer's footer says causes as the rota's Fix list does ("5 could improve"), not stored checks.
    result['issued_counts'] = {'sessions_with_gaps': result['sessions_with_gaps'],
        'blocking': issues['blocking'], 'advisory': issues['advisory'] - len(extra),
        'extra_cover_sessions': len({f.get('shift_id') for f in extra if f.get('shift_id')}),
        'must': result['fix_list']['summary']['must'], 'could': result['fix_list']['summary']['could']}
    return result


def human_date_range(starts_on, ends_on):
    start, last = date.fromisoformat(str(starts_on)), date.fromisoformat(str(ends_on)) - timedelta(days=1)
    if start == last:
        dates = f'{start.day} {start:%b %Y}'
    elif (start.year, start.month) == (last.year, last.month):
        dates = f'{start.day}–{last.day} {last:%b %Y}'
    else:
        dates = f'{start.day} {start:%b %Y} – {last.day} {last:%b %Y}'
    return dates


def suggested_rota_name(starts_on, ends_on):
    return 'Rota ' + human_date_range(starts_on, ends_on)


def rota_coverage_gaps(rotas):
    """Uncovered date intervals between the union of non-archived rota periods."""
    rows = sorted(rotas, key=lambda r: (r['starts_on'], r['ends_on'], r['id']))
    gaps, previous = [], None
    for row in rows:
        if previous is not None and row['starts_on'] > previous['ends_on']:
            start, end = previous['ends_on'], row['starts_on']
            gaps.append({'starts_on': str(start), 'ends_on': str(end),
                         'days': (date.fromisoformat(str(end)) - date.fromisoformat(str(start))).days,
                         'before_workspace_id': previous['id'], 'after_workspace_id': row['id'],
                         'suggested_name': suggested_rota_name(start, end)})
        if previous is None or row['ends_on'] > previous['ends_on']:
            previous = row
    return gaps


def planning_projection(data, groups, value, *, identity_id, selected_version_id=None, validation=None):
    """Group presentation of the canonical causes; global totals and evidence never change."""
    from .planning_groups import GroupResolver
    from .conditions import scope_matches_throughout, tag_scope
    from .validation import prepare_assignment_trials
    data = prepare_assignment_trials(data) if groups else data
    resolver = GroupResolver(data, groups)
    heads = {gid: max(rows, key=lambda g: g['revision']) for gid, rows in resolver.groups.items()}
    editable = sorted(gid for gid, rows in resolver.groups.items() if any(identity_id in
        set(g['owner_identity_ids']) | set(g.get('co_editor_identity_ids', [])) for g in rows if g.get('active', True)))
    selected = next((g for rows in resolver.groups.values() for g in rows if g['version_id'] == selected_version_id), None)
    if selected is None and selected_version_id is None and len(editable) == 1:
        selected = heads[editable[0]]
    selected_id = selected['group_id'] if selected else None
    shifts = {s['id']: s for s in data['shifts']}
    focus = set(data['focus_ids'])
    population_cache = {}
    causes, partition = [], dict.fromkeys(('mine', 'coupling', 'other_pending', 'unassigned'), 0)
    totals = {gid: {'must': 0, 'could': 0, 'acknowledged': 0} for gid in heads}
    held = set()
    for cause in value['causes']:
        responsible, versions, unassigned = set(), set(), False
        sessions = [shifts[sid] for sid in cause['shift_ids'] if sid in shifts]
        if not sessions:
            sessions = [s for s in data['shifts'] if s['id'] in focus]
        complete = bool(sessions)
        for shift in sessions:
            pids = set(cause['person_ids'])
            if not pids:
                who = cause.get('who') or [{'match': 'all', 'conditions': []}]
                for condition in who:
                    key = json.dumps(condition, sort_keys=True), shift['id']
                    if key not in population_cache:
                        scope = tag_scope(data, {'conditions': condition})
                        population_cache[key] = {pid for pid in data['people'] if scope_matches_throughout(
                            data, scope, pid, shift, aware(shift['start']), aware(shift['end']))}
                    pids.update(population_cache[key])
            participants = {p['person_id']: p for p in shift.get('participants', [])}
            if any('SUPERVIS' in e.get('code', '') or e.get('rule_kind') == 'supervision' for e in cause['evidence']):
                pids.update(p.get('supervisor_person_id') for pid, p in participants.items()
                            if pid in pids and p.get('supervisor_person_id'))
            if not pids:
                unassigned, complete = True, False
            for pid in pids:
                group = resolver.primary(pid, shift, participants.get(pid))
                if group is None:
                    unassigned = True
                else:
                    responsible.add(group['group_id'])
                    versions.update(group['responsibility_version_ids'])
        classification = ('coupling' if len(responsible) > 1 or responsible and unassigned else
            'unassigned' if unassigned or not responsible else 'mine' if selected_id in responsible else 'other_pending')
        partition[classification] += 1
        blocking = cause['level'] == 'must' and not cause.get('acknowledgement')
        for gid in responsible:
            totals[gid][cause['level']] += 1
            totals[gid]['acknowledged'] += int(bool(cause.get('acknowledgement')))
        attribution = {'classification': classification, 'group_ids': sorted(responsible),
            'responsible_group_ids': sorted(responsible), 'required_group_ids': sorted(responsible) if classification == 'coupling' else [],
            'responsibility_version_ids': sorted(versions), 'complete': complete and not unassigned}
        causes.append({**cause, 'attribution': attribution, 'workflow_effect': {
            'blocks_group_completion': blocking and classification in {'mine', 'coupling', 'unassigned'},
            'blocks_submission': blocking, 'acknowledgeable': cause['acknowledgeable']}})
    # Holds describe actual cross-group pairs, not the number of broken checks.
    for shift in data['shifts']:
        if shift['id'] not in focus:
            continue
        participants = {p['person_id']: p for p in shift.get('participants', [])}
        for pid, p in participants.items():
            sup = participants.get(p.get('supervisor_person_id'))
            if sup:
                a, b = resolver.primary(pid, shift, p), resolver.primary(sup['person_id'], shift, sup)
                if a and b and a['group_id'] != b['group_id'] and (selected_id is None or selected_id in {a['group_id'], b['group_id']}):
                    held.add(shift['id'])
    # Shared cover pools can be filled by several groups: project their canonical coverage, never add group totals.
    from .validation import qualified, rule_coverage_people, effective_type_definition, index_person_rows
    cover_data = {**data, '_person_rows': index_person_rows(data), '_qualification_cache': {}}
    group_cover = {gid: [] for gid in heads}
    for row in (validation or {}).get('coverage', []):
        shift = shifts.get(row['shift_id'])
        if shift is None or shift['id'] not in focus or row['status'] in {'cancelled', 'closed'}:
            continue
        a, b = aware(row.get('start') or shift['start']), aware(row.get('end') or shift['end'])
        interval = {'start': a, 'end': b}
        definition = effective_type_definition(cover_data, shift)
        eligible = set()
        for pid in data['people']:
            if qualified(cover_data, pid, shift, definition, a, b):
                group = resolver.primary(pid, shift, interval)
                if group:
                    eligible.add(group['group_id'])
        available = dict.fromkeys(eligible, 0)
        for person in rule_coverage_people(cover_data, shift, a, b, definition=definition):
            group = resolver.primary(person['person_id'], shift, interval)
            if group and group['group_id'] in available:
                available[group['group_id']] += 1
        for gid, count in available.items():
            group_cover[gid].append({**row, 'available_eligible': count})
    fill = {gid: rota_summary({'coverage': rows, 'findings': []}, compact=True) for gid, rows in group_cover.items()}
    return {**value, 'causes': causes, 'planning_context': {
        'group_version_id': selected['version_id'] if selected else None, 'group_id': selected_id,
        'capabilities': {'editable_group_ids': editable}, 'counts': partition,
        'held': {'count': len(held), 'session_ids': sorted(held)},
        'groups': [{'group_id': gid, 'group_version_id': g['version_id'], 'name': g['name'],
            'filled': fill[gid]['places_filled'], 'total': fill[gid]['places_needed'],
            'is_mine': gid in editable, **totals[gid], 'ready': not any(c['level'] == 'must' and
                not c.get('acknowledgement') and gid in c['attribution']['group_ids'] for c in causes)} for gid, g in sorted(heads.items())]}}

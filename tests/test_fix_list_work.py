"""One pass over a check's findings builds its Fix list, with the keys and hashes saved decisions hold."""
import hashlib
import json

from packages.domain import fix_list_facts, rota_summary as domain
from packages.domain.finding_causes import COVERAGE_CODES


def gap_check(sessions, rules):
    """A check in which every session misses its base cover and one scoped requirement of each rule."""
    findings, coverage, sources = [], [], {}
    for r in range(rules):
        sources[json.dumps([f'rule-{r}', 0, 'minimum'])] = {
            'name': f'Rule {r}', 'kind': 'minimum_cover', 'catalogue_id': 'people_per_session', 'policy_revision': 2,
            'who': {'match': 'all', 'conditions': [{'field': 'rank_ids', 'op': 'any', 'values': [f'rank-{r % 2}']}]}}
    for n in range(sessions):
        at = {'shift_id': f'shift-{n}', 'start': f'2026-10-{n % 28 + 1:02}T08:00:00+00:00', 'end': f'2026-10-{n % 28 + 1:02}T12:00:00+00:00'}
        coverage.append({**at, 'status': 'gap', 'required': 1, 'available_eligible': 0})
        findings.append({**at, 'code': 'COVERAGE_GAP', 'severity': 'error', 'message': 'Cover is short',
                         'detail': {'required': 1, 'available': 0}, 'cause': {'code': 'no_eligible_people', 'eligible_people': 0}})
        findings += [{**at, 'code': 'SCOPED_COVERAGE_GAP', 'severity': 'error', 'rule_id': f'rule-{r}', 'message': f'Rule {r} is short',
                      'detail': {'required': 1, 'available': 0, 'line': 0, 'slot': 'minimum'},
                      'cause': {'code': 'unfilled', 'eligible_people': 3}} for r in range(rules)]
    context = {'sources': sources, 'people': {}, 'workspace': {'id': 'rota', 'starts_on': '2026-10-01', 'ends_on': '2026-10-29'},
               'focus_ids': [f'shift-{n}' for n in range(sessions)], 'timezone': 'UTC',
               'sessions': {f'shift-{n}': {'shift_id': f'shift-{n}', 'service_names': ['Ward'], 'locked': False} for n in range(sessions)}}
    return {'valid': False, 'error_count': len(findings), 'warning_count': 0, 'findings': findings, 'coverage': coverage,
            'fix_list_context': context}


def test_each_finding_is_diagnosed_and_named_once(monkeypatch):
    check, signatures, names = gap_check(sessions=20, rules=3), [], []
    signature, named = fix_list_facts.coverage_signature, domain.issue_key
    monkeypatch.setattr(fix_list_facts, 'coverage_signature', lambda *args: signatures.append(1) or signature(*args))
    places = domain.rota_summary(check)
    signatures.clear()
    monkeypatch.setattr(domain, 'issue_key', lambda finding: names.append(1) or named(finding))
    value = domain.fix_list(check, places)
    findings = len(check['findings'])
    assert sum(len(cause['evidence']) for cause in value['causes']) == findings
    # Once per finding and once per group of findings, not once per session, requirement and evidence row.
    assert findings <= len(signatures) <= findings * 2
    assert len(names) <= findings * 3


def test_evidence_hash_and_keys_keep_their_stored_form():
    """A saved acknowledgement holds this hash: another one would withdraw it."""
    for cause in domain.rota_summary(gap_check(sessions=6, rules=2))['fix_list']['causes']:
        rows = [{**{k: v for k, v in row.items() if k != 'issue_key'}, 'finding_key': row['issue_key']} for row in cause['evidence']]
        text = json.dumps(sorted(rows, key=lambda row: json.dumps(row, sort_keys=True)), sort_keys=True)
        assert cause['evidence_hash'] == hashlib.sha256(text.encode()).hexdigest()
        assert cause['finding_keys'] == sorted({row['issue_key'] for row in cause['evidence']})
        assert all(row['code'] in COVERAGE_CODES for row in cause['evidence'])


def test_compact_summary_has_the_same_fix_list_and_counts():
    check = gap_check(sessions=6, rules=2)
    check['findings'].append({'code': 'REST', 'severity': 'warning', 'person_id': 'one', 'rule_id': 'rest', 'message': 'Short rest'})
    shifts = [{'id': f'shift-{n}', 'start': '2026-10-01T08:00:00+00:00', 'end': '2026-10-01T12:00:00+00:00', 'locked': n == 2,
               'participants': []} for n in range(6)]
    full, compact = domain.rota_summary(check, shifts), domain.rota_summary(check, shifts, compact=True)
    assert compact['fix_list'] == full['fix_list']  # with the sessions' current locks, which the saved check does not know
    assert compact['fix_list'] != domain.rota_summary(check, compact=True)['fix_list']
    assert compact['repair_counts'] == full['repair_counts'] == domain.repair_counts(check['findings'])

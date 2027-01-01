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


def test_lean_fix_list_preserves_order_and_omits_detail_only_fields():
    from packages.contracts.schemas import FIX_ACTION_LABELS, FixListLean

    value = domain.rota_summary(gap_check(sessions=2, rules=1))['fix_list']
    value['causes'].reverse()
    cause = value['causes'][0]
    cause.update(where={'label': 'Ward', 'details': 'private'}, already_published=False,
                 from_absence=True, absence_open='place', new=True)
    cause['finding_keys'] = ['z', *cause['session_findings'].values(), 'a', 'z']
    cause['attribution'] = {'kind': 'other', 'classification': 'mine', 'group_ids': ['team'],
                            'responsible_group_ids': ['team'], 'required_group_ids': [], 'complete': True,
                            'responsibility_version_ids': ['internal']}
    cause['action'] = {**cause['action'], 'label': 'stale', 'scope': {'keep_existing': False}}
    value['summary'].update(rules_note='', check_status='running', checking=True)

    lean = domain.lean_fix_list(value)
    wire = FixListLean.model_validate(lean).model_dump(mode='json', exclude_unset=True)
    assert wire == lean
    assert [row['id'] for row in wire['causes']] == [c['id'] for c in value['causes']]
    assert 'rule_notices' not in wire
    assert 'rules_note' not in wire['summary'] and 'could_score_gain' not in wire['summary']
    assert wire['summary']['checking'] is True and wire['summary']['check_status'] == 'running'
    row = wire['causes'][0]
    assert row['new'] is True and row['from_absence'] is True and row['absence_open'] == 'place'
    assert {'already_published', 'evidence', 'evidence_hash', 'rule_lines', 'row_hash'}.isdisjoint(row)
    assert row['where'] == {'label': 'Ward'}
    assert row['finding_keys'] == ['z', 'a']
    assert row['attribution'] == {'kind': 'mine', 'classification': 'mine', 'group_ids': ['team'],
                                  'responsible_group_ids': ['team'], 'required_group_ids': [], 'complete': True}
    assert row['action']['label'] == FIX_ACTION_LABELS[cause['action']['kind']]
    assert row['action']['scope']['shift_ids'] == []
    assert row['action']['scope']['keep_existing'] is False
    assert 'shift_ids' not in row['fixes'][0]['scope']


def test_lean_summary_distinguishes_missing_check_data_and_optional_notices():
    value = domain.rota_summary(gap_check(sessions=0, rules=0))['fix_list']
    value['summary'].pop('checking')
    value['summary']['rules_note'] = 'Rules changed'
    value['rule_notices'] = []

    lean = domain.lean_fix_list(value)
    assert lean['summary']['checking'] is None
    assert lean['summary']['rules_note'] == 'Rules changed'
    assert lean['rule_notices'] == []


def test_lean_rule_comes_from_the_first_binding_line_then_evidence_only():
    value = domain.rota_summary(gap_check(sessions=1, rules=0))['fix_list']
    (cause,) = value['causes']
    cause.update(rule_id='top-level', rule_lines=[{}, {'rule_id': 'binding', 'policy_revision': 2}],
                 evidence=[{'rule_id': 'evidence', 'detail': {'line_id': 'line', 'slot': 'minimum'}}])

    binding = domain.lean_cause_row(cause)
    evidence = domain.lean_cause_row({**cause, 'rule_lines': []})
    neither = domain.lean_cause_row({**cause, 'rule_lines': [], 'evidence': []})
    assert (binding['rule_id'], binding['rule_version']) == ('binding', 2)
    assert (evidence['rule_id'], evidence['line_id'], evidence['slot']) == ('evidence', 'line', 'minimum')
    assert neither['rule_id'] is None

"""One pass over a check's findings builds its Fix list, with the keys and hashes saved decisions hold."""
from copy import deepcopy
import hashlib
import json
from unittest.mock import Mock

import pytest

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


@pytest.mark.parametrize('code, detail, suffix', [
    ('CATALOGUE_VALIDITY_CHANGED', None, '||'),
    ('CATALOGUE_VALIDITY_CHANGED', {'catalogue': 'é', 'record_id': 7, 'transfer_id': 't'}, '|é|7|t'),
    ('PLACE_CAPACITY_INCREASED', {}, '|'),
    ('PLACE_CAPACITY_INCREASED', {'resource_id': 'room', 'transfer_id': 't'}, '|room|t'),
    ('REST', [], ''),
    ('REST', {'transfer_id': 't'}, '|t'),
])
def test_issue_keys_keep_empty_fields_and_ordered_suffixes(code, detail, suffix):
    finding = {'code': code, 'shift_id': 's', 'rule_id': 0, 'person_id': 'p', 'detail': detail}
    assert domain.issue_key(finding) == f'{code}||s|p|{suffix}'


def test_quota_keys_ignore_the_cited_shift_and_invalid_transfers_are_not_stringified():
    for code in domain.QUOTA_DEVIATION_CODES.values():
        finding = {'code': code, 'rule_id': 'r', 'shift_id': 's', 'person_id': 'p', 'start': 'day'}
        assert domain.issue_key(finding) == f'{code}|r||p|day'
    with pytest.raises(TypeError):
        domain.issue_key({'code': 'REST', 'detail': {'transfer_id': 12}})
    with pytest.raises(AttributeError):
        domain.issue_key({'code': 'REST', 'detail': ['bad']})


def test_compact_repairs_match_full_task_keys_without_serializing_each_observation(monkeypatch):
    gap = gap_check(1, 0)['findings'][0]
    pooled = {**gap, 'severity': 'warning', 'detail': {'affected_shift_ids': ['z', 'a', 'z']}}
    child = {'code': 'LEAD_GAP', 'severity': 'error', 'detail': {'affected_shift_ids': ['a', 'z']}}
    findings = [pooled, {**gap, 'detail': {'derived_findings': [child]}},
                {**gap, 'end': None, 'severity': 'warning'}, {'code': 'INFORMATION', 'severity': 'info'}]
    before = deepcopy(findings)
    _, observations, tasks = domain.requirement_references(findings, ())
    identities = [
        ['coverage', ['a', 'z'], gap['start'], gap['end']],
        ['coverage', ['shift-0'], gap['start'], gap['end']],
        ['issue', f"COVERAGE_GAP||shift-0||{gap['start']}"],
    ]
    assert [task['key'] for task in tasks] == [hashlib.sha256(json.dumps(i).encode()).hexdigest() for i in identities]
    assert [task['severity'] for task in tasks] == ['error', 'error', 'warning']
    assert len(observations) == 5
    codec = Mock(wraps=json)
    monkeypatch.setattr(domain, 'json', codec)
    assert domain.repair_counts(findings) == {
        'total_tasks': 3, 'blocking_tasks': 2, 'advisory_tasks': 1, 'observations': 5}
    codec.dumps.assert_not_called()
    assert findings == before


def test_compact_repairs_keep_json_distinctions_in_malformed_stored_pools():
    gap = gap_check(1, 0)['findings'][0]
    findings = [{**gap, 'detail': {'affected_shift_ids': [sid]}} for sid in (True, 1, 1.0)]
    assert domain.repair_counts(findings) == {
        'total_tasks': 3, 'blocking_tasks': 3, 'advisory_tasks': 0, 'observations': 3}


def test_ordinary_gaps_use_exact_source_keys_without_parsing_unrelated_lines(monkeypatch):
    check = gap_check(1, 1)
    sources = check['fix_list_context']['sources']
    sources['["rule-0",0,"minimum"]'] = {'name': 'Wrong source'}
    sources['["rule-0", false, "minimum"]'] = {'name': 'Wrong line'}
    before = deepcopy(check)
    codec = Mock(wraps=json)
    monkeypatch.setattr(domain, 'json', codec)
    compact = domain.rota_summary(check, compact=True)
    codec.loads.assert_not_called()
    rows = [row for cause in compact['fix_list']['causes'] for row in cause['evidence'] if row['rule_id']]
    assert [row['rule_name'] for row in rows] == ['Rule 0']
    assert compact['issues'] == {'blocking': 2, 'blocking_without_open_places': 0, 'advisory': 0}
    assert compact['places_open'] == compact['sessions_with_gaps'] == 1
    assert check == before


def test_open_place_limits_use_first_policy_name_and_never_label_a_personal_fact():
    check = gap_check(1, 0)
    check['fix_list_context']['sources'] = {
        'invalid': {'name': 'Broken'}, '[["r"]]': {'name': 'Malformed'},
        '["r", 0, null]': {'name': 'Private', 'source_kind': 'fact'},
        '["r", 1, null]': {'name': 'Current'}, '["r", 2, null]': {'name': 'Second'},
        '["f", 0, null]': {'name': 'Private', 'source_kind': 'fact'}}
    check['findings'][0]['cause'] = {'code': 'unfilled', 'eligible_people': 4, 'limit_blocks': {'limits': [
        {'count': 1, 'rule_id': 'r', 'name': 'Old'}, {'count': 1, 'rule_id': 'f'},
        {'count': 1, 'personal': True, 'rule_id': 'r'}, {'count': 1, 'rule_id': 'missing', 'name': 'Fallback'}]}}
    before = deepcopy(check)
    full = domain.rota_summary(check)
    assert full['fix_list'] == domain.rota_summary(check, compact=True)['fix_list']
    [cause] = full['fix_list']['causes']
    assert cause['safety'] and cause['level'] == 'must' and not cause['acknowledgeable']
    assert full['fix_list']['summary']['submit_blocked']
    [evidence] = cause['evidence']
    assert evidence['reason'] == (
        '4 eligible, all at a limit: 1 at "Current", 1 at "Mandatory limit", 1 at a personal limit, 1 at "Fallback". '
        'Free up one of their duties, make somebody else eligible, or change the limit.')
    assert 'Private' not in json.dumps(full)
    assert check == before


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

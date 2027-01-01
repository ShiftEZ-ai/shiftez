"""Exact workloads and bound proration are read first: admission refuses them until writer activation, while a version
stored by a writer-activated release stays readable here through check, Apply, reload, approval and retirement."""
from copy import deepcopy
import json

import pytest

from packages.contracts import schemas
from packages.domain.validation import evaluate
from .test_overtime_volunteer import decide, offer, offer_rule
from .test_quota_proration_api import selected_calendar
from .test_regular_weekly_cap_with_overtime import OVERTIME, REGULAR, SECOND, _save
from .test_rule_catalogue_api import approve, line, person, propose

# The harness clock is 2026-10-03: a catalogue version takes effect from its activation day.
WEEK = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'window_alignment': 'calendar_week'}
EXACT = {'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'both', 'rounding': 'nearest'}
EXACT_ONE = {'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'range', 'amount': 1, 'maximum_amount': 1,
             **EXACT, 'proration_bounds': 'none'}


@pytest.fixture
def writer(monkeypatch):
    """Writes as a writer-activated release; calling the result returns to this reader-only release."""
    monkeypatch.setattr(schemas, 'QUOTA_PRORATION_WRITES', True)
    return lambda: monkeypatch.setattr(schemas, 'QUOTA_PRORATION_WRITES', False)


def quota_rows(h, w, who):
    report = evaluate(h.snapshot(w))['quota_report']
    assert report['complete'], report
    return {row['comparison']: {key: row.get(key) for key in ('amount', 'status', 'proration')}
            for row in report['rows'] if row['person_id'] == who and row['metric'] == 'duties'}


def counted(check, policy, who):
    return sorted((row['comparison'], row['actual'], row['amount'], row['status']) for row in check['quota_report']['rows']
                  if row['policy_id'] == policy['id'] and row['person_id'] == who)


def test_admission_activates_opt_in_quota_fields_and_blocks_when_writes_toggled_off(h, monkeypatch):
    who = h.seed['people'][0]
    assert schemas.QUOTA_PRORATION_WRITES is True
    entry = next(e for e in h.get('coordinator', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_period')
    assert set(schemas.QUOTA_PRORATION_FIELDS) <= set(entry['line_settings']['block_quota'])
    assert 'rounding' in entry['line_settings']['block_quota']
    # Direct and catalogue proposals succeed with writer activation enabled.
    created = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic exact workload', 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': EXACT_ONE, 'scope': {'person_id': who}, 'severity': 'mandatory'}})
    assert created['record']['definition']['rule']['workload_mode'] == 'exact'
    # Rollback guard: toggling writes off refuses new proposals without mutating existing records.
    monkeypatch.setattr(schemas, 'QUOTA_PRORATION_WRITES', False)
    before = h.get('auditor', '/api/policies?status=proposed')['policies']
    refused = h.command('coordinator', 'policy.create', {
        'name': 'Blocked exact workload', 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': EXACT_ONE, 'scope': {'person_id': who}, 'severity': 'mandatory'}},
        status=422)
    assert schemas.QUOTA_PRORATION_READ_ONLY in json.dumps(refused), refused
    refused = propose(h, 'duties_per_period', [line(who=person(who), numbers={'min': {'value': 6}, 'max': {'value': 6}})],
                      settings={'block_quota': {**WEEK, **EXACT}}, status=422)
    assert schemas.QUOTA_PRORATION_READ_ONLY in json.dumps(refused), refused
    assert h.get('auditor', '/api/policies?status=proposed')['policies'] == before


def test_exact_version_applies_only_after_approval_and_retiring_it_restores_the_legacy_reading(h, writer):
    selected_calendar(h)
    who = h.seed['people'][0]
    h.command('coordinator', 'availability.record', {'person_id': who, 'kind': 'recorded_leave',
        'private_reason': 'Synthetic leave', 'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-08T00:00:00+02:00'})
    w = h.workspace('Exact workload versions', WEEK['starts_on'], WEEK['ends_on'])
    legacy = approve(h, propose(h, 'duties_per_period', [line(who=person(who), numbers={
        'min': {'value': 6}, 'max': {'value': 6}})], settings={'block_quota': WEEK})['record'])
    w = h.refresh_draft_baseline(w)
    before = quota_rows(h, w, who)
    assert before['minimum']['amount'] == 2 and before['minimum']['proration']['rounding'] == 'up'
    assert 'status' not in before['minimum']['proration']
    assert before['maximum']['amount'] == 6 and before['maximum']['proration'] is None

    proposal = propose(h, 'duties_per_period', legacy['definition']['rule']['lines'],
                       settings={'block_quota': {**WEEK, **EXACT}}, policy_id=legacy['id'],
                       revision=legacy['revision'])['record']
    assert proposal['status'] == 'proposed'
    assert quota_rows(h, w, who) == before  # A waiting version changes nothing.
    h.command('coordinator', 'policy.activate', {'reason': 'Self approval'}, proposal['id'], proposal['revision'], status=403)
    exact = approve(h, proposal)
    writer()  # Everything below runs on the reader-only release, as after a rollback.
    detail = h.get('approver', '/api/rules/catalogue/duties_per_period/detail?policy_id=' + exact['id'])
    assert detail['check']['issues'] == []
    w = h.refresh_draft_baseline(w)
    after = quota_rows(h, w, who)
    # 6 × 1 / 5 working days = 1.2, rounded to the nearest whole duty, is both mandatory bounds.
    assert after['minimum']['amount'] == after['maximum']['amount'] == 1
    assert after['minimum']['proration'] == after['maximum']['proration']
    assert {key: after['maximum']['proration'][key] for key in ('status', 'workload_mode', 'rounding', 'numerator', 'denominator')} == {
        'status': 'prorated', 'workload_mode': 'exact', 'rounding': 'nearest', 'numerator': 6, 'denominator': 5}

    retired = {p['id']: p for p in h.get('auditor', '/api/policies?status=retired')['policies']}
    assert retired[legacy['id']]['definition']['rule']['settings'] == {'block_quota': WEEK}
    current = next(p for p in h.get('approver', '/api/policies?status=active')['policies'] if p['id'] == exact['id'])
    assert current['definition']['rule']['settings']['block_quota']['workload_mode'] == 'exact'
    restored = h.command('approver', 'policy.retire', {'reason': 'Roll back to the legacy version'},
                         current['id'], current['revision'])['restored_ids']
    assert restored == [legacy['id']]
    w = h.refresh_draft_baseline(w)
    assert quota_rows(h, w, who) == before


def test_zero_regular_maximum_with_overtime_excluded_survives_approval_and_reload(h, writer):
    who = h.seed['people'][0]
    w = h.workspace('Zero regular workload', '2026-10-04', '2026-10-11')
    policy = h.policy({'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'maximum', 'amount': 0,
                       'overtime': 'exclude', 'proration_bounds': 'maximum'}, {'person_id': who})
    writer()
    stored = next(p for p in h.get('auditor', '/api/policies?status=active')['policies'] if p['id'] == policy['id'])
    assert {k: stored['definition']['rule'][k] for k in ('amount', 'overtime', 'proration_bounds')} == {
        'amount': 0, 'overtime': 'exclude', 'proration_bounds': 'maximum'}
    assert 'workload_mode' not in stored['definition']['rule']
    rows = quota_rows(h, h.refresh_draft_baseline(w), who)
    assert (rows['maximum']['amount'], rows['maximum']['status']) == (0, 'met')
    assert rows['maximum']['proration']['effective_maximum'] == 0


def test_exact_regular_one_beside_offered_overtime_matches_check_reload_and_submit(h, writer):
    """The QA baseline (#3832) with an exact regular workload of one in place of the weekly cap."""
    who = h.seed['people'][0]
    offer_rule(h, volunteer_required=True)
    assert decide(h, offer(h)['record'])['record']['status'] == 'approved'
    cap = h.policy(EXACT_ONE, {'person_id': who})
    writer()

    regular = _save(h, h.workspace(), REGULAR, who, False)
    extra = _save(h, regular['workspace'], OVERTIME, who, True)
    w = extra['workspace']
    preview = evaluate(h.snapshot(w))
    assert counted(preview, cap, who) == [('maximum', 1, 1, 'met'), ('minimum', 1, 1, 'met')]
    current = h.detail(w)['workspace']
    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check the saved synthetic week'},
                        current['id'], current['revision'])['workspace']['validation']
    assert not [f for f in checked['findings'] if f.get('rule_id') == cap['id']], checked['findings']
    assert counted(evaluate(h.snapshot(w)), cap, who) == counted(preview, cap, who)  # Reload reads the same week.

    second = _save(h, h.detail(w)['workspace'], SECOND, who, False)
    check = second['workspace']['validation']
    breaches = [(f['code'], f['severity'], f['person_id'], f['detail']['actual'], f['detail']['amount'])
                for f in check['findings'] if f.get('rule_id') == cap['id']]
    assert breaches == [('QUOTA_ABOVE_MAXIMUM', 'error', who, 2, 1)], check['findings']
    assert check['valid'] is False
    assert counted(evaluate(h.snapshot(w)), cap, who) == [('maximum', 2, 1, 'above_maximum'), ('minimum', 2, 1, 'met')]
    refused = h.lifecycle(second['workspace'], 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert [(f['code'], f['detail']['actual']) for f in refused['details']['findings']
            if f.get('rule_id') == cap['id']] == [('QUOTA_ABOVE_MAXIMUM', 2)]
    assert h.detail(w)['workspace']['status'] == 'draft'


def test_generation_proposal_apply_and_reload_agree_on_an_exact_regular_amount(h, writer):
    from apps.api import models as m
    from apps.api.db import transaction
    from packages.domain.conditions import rule_holds
    from packages.domain.time import aware
    from packages.domain.validation import authority_intervals, qualification_failures

    def dated_evidence(source):
        records = {key: source[key] for key in (
            'memberships', 'categories', 'grants', 'capabilities', 'rotations', 'rotation_types', 'cohorts',
            'programme_memberships', 'programmes', 'eligibilities', 'closures')}
        decisions = {}
        for shift in source['shifts']:
            a, b = aware(shift['start']), aware(shift['end'])
            definition = source['types'][shift['assignment_type_id']]['definition']
            failures = qualification_failures(source, who, shift, definition, a, b)
            intervals = []
            for lo, hi in authority_intervals(source, a, b):
                holds = rule_holds(source, who, shift, lo, hi)
                intervals.append((lo.isoformat(), hi.isoformat(), {field: sorted(holds(field)) for field in (
                    'category_ids', 'programme_ids', 'rotation_type_ids', 'capability_ids', 'eligible_service_ids')}))
            decisions[shift['id']] = (failures, intervals)
        return deepcopy(records), decisions

    who = h.seed['people'][0]
    cap = h.policy(EXACT_ONE, {'person_id': who})
    writer()
    first = h.shift(h.workspace(), start=REGULAR[0], end=REGULAR[1], people=[])
    w = h.shift(first['workspace'], start=SECOND[0], end=SECOND[1], people=[])['workspace']
    w = h.detail(w)['workspace']
    evidence = dated_evidence(h.snapshot(w))
    job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': w['id']}, revision=w['revision'])['job']
    assert h.process_jobs()
    with transaction(h.app.state.engine) as db:
        frozen = deepcopy(db.get(m.Job, job['id']).input_snapshot)
    assert dated_evidence(frozen) == evidence
    proposal = h.get('coordinator', '/api/jobs/' + job['id'] + '?full=true')['job']['result']
    expected = [('maximum', 1, 1, 'met'), ('minimum', 1, 1, 'met')]
    assert proposal['status'] == 'candidate_feasible' and proposal['validation']['valid']
    [regular] = [a for a in proposal['additions'] if a['participant']['person_id'] == who]
    assert not regular['participant'].get('overtime') and not proposal.get('removals')
    assert counted(proposal['validation'], cap, who) == expected
    preview = h.snapshot(w)  # The proposal as the review shows it: this draft plus its additions.
    shifts = {s['id']: s for s in preview['shifts']}
    for n, item in enumerate(proposal['additions']):
        shifts[item['shift_id']]['participants'].append({'id': f'proposed-{n}', 'shift_id': item['shift_id'], 'participation': 'staff',
                                                          'overtime': False, 'team_lead': False, 'revision': 1, **item['participant']})
    assert dated_evidence(preview) == evidence
    proposed = counted(evaluate(preview), cap, who)
    assert proposed == expected
    w = h.detail(w)['workspace']
    receipt = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
                        'reason': 'Apply synthetic exact workload proposal'}, revision=w['revision'])['reconciliation']
    assert receipt['status'] == 'applied', receipt
    applied = h.snapshot(w)
    assert dated_evidence(applied) == evidence
    assert counted(evaluate(applied), cap, who) == proposed
    saved = h.detail(w)
    if saved['workspace']['validation'].get('scope') == 'command_changes':
        # A partial edit leaves the previous whole-rota report visibly stale until the worker finishes.
        assert saved['workspace']['validation']['fingerprint'] != saved['current_fingerprint']
        assert h.process_jobs()
        saved = h.detail(w)
    assert not saved['workspace']['validation'].get('scope')
    assert saved['workspace']['validation']['fingerprint'] == saved['current_fingerprint']
    assert counted(saved['workspace']['validation'], cap, who) == expected
    assert [(s['id'], p['overtime']) for s in saved['shifts'] for p in s['participants']
            if p['person_id'] == who] == [(regular['shift_id'], False)]
    h.lifecycle(saved['workspace'], 'validate')
    assert counted(h.detail(w)['workspace']['validation'], cap, who) == expected
    assert dated_evidence(h.snapshot(w)) == evidence
    assert counted(evaluate(h.snapshot(w)), cap, who) == proposed
    assert ('maximum', 2, 1, 'above_maximum') not in proposed


@pytest.mark.parametrize('field,value', [('proration_bounds', None), ('workload_mode', None),
                                         ('proration_bounds', 'both'), ('workload_mode', 'exact')])
def test_reader_refuses_new_format_at_every_write_boundary(h, monkeypatch, field, value):
    monkeypatch.setattr(schemas, 'QUOTA_PRORATION_WRITES', False)
    from sqlalchemy import func, select
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_bulk_rule_lines import _body
    from .test_scheduling_facts_api import workload

    def counts():
        with transaction(h.app.state.engine) as db:
            return [db.scalar(select(func.count()).select_from(model)) for model in
                    (m.Policy, m.SchedulingFact, m.DefinitionHistory, m.WorkspaceBaseline)]

    policy = approve(h, propose(h, 'workload_limit', [], catalogue_version=2)['record'])
    before = counts()
    numbers = {'min': {'value': 2}, 'max': {'value': 2}}
    block = {**WEEK, 'metric': 'duties', 'overtime': 'exclude', field: value}
    if value == 'exact':
        block['proration_bounds'] = 'both'
    settings = {'block_quota': block}
    own = line(numbers=numbers, settings=settings)
    fact = workload(h, line=own)
    for rule_settings, lines in [(settings, [line(numbers=numbers)]), ({}, [own])]:
        refused = propose(h, 'workload_limit', lines, settings=rule_settings, catalogue_version=2,
                          revision=policy['revision'], policy_id=policy['id'], status=422)
        assert schemas.QUOTA_PRORATION_READ_ONLY in json.dumps(refused), refused
    for command, body in [('person.workload.propose', fact), ('bulk.apply', _body(policy, [own]))]:
        refused = h.command('coordinator', command, body, status=422)
        assert schemas.QUOTA_PRORATION_READ_ONLY in json.dumps(refused), refused
    assert counts() == before


def test_rollback_reads_waiting_exact_detail_without_admitting_a_new_version(h, writer):
    proposal = propose(h, 'duties_per_period', [line(numbers={'min': {'value': 2}, 'max': {'value': 2}})],
                       settings={'block_quota': {**WEEK, **EXACT}})['record']
    writer()
    detail = h.get('approver', '/api/rules/catalogue/duties_per_period/detail?policy_id=' + proposal['id'])
    assert detail['check']['issues'] == detail['entry']['proposed']['check']['issues'] == []


def test_rollback_replays_approved_adjusted_baseline_and_fact_undo(h, writer):
    from .test_scheduling_facts_api import decide as decide_fact, workload

    who = h.seed['people'][0]
    cap = h.policy({'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'maximum',
                    'amount': 3, 'proration_bounds': 'maximum'}, {'person_id': who})
    draft = h.workspace()
    draft = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': cap['id'], 'mode': 'set',
                      'amount': 2, 'reason': 'Adjust this draft only'}, draft['id'], draft['revision'])['workspace']
    fact = workload(h)
    fact['line']['settings'] = {'block_quota': {'proration_bounds': 'maximum'}}
    active = decide_fact(h, h.command('coordinator', 'person.workload.propose', fact)['fact'])['fact']
    retired = decide_fact(h, active, 'retire')['fact']
    writer()
    assert counted(evaluate(h.snapshot(draft)), cap, who) == [('maximum', 0, 2, 'met')]
    assert h.detail(draft)['workspace']['rule_adjustments'][0]['amount'] == 2
    restored = decide_fact(h, retired, 'undo')['fact']
    assert restored['status'] == 'active'
    [saved] = h.get('coordinator', f'/api/people/{who}/scheduling-facts')['active']
    assert saved['id'] == active['id']
    assert saved['data']['line']['settings']['block_quota']['proration_bounds'] == 'maximum'


def test_rollback_feasibility_accepts_saved_revisions_only(h, writer):
    from .test_scheduling_facts_api import workload

    who = h.seed['people'][0]
    policy = h.policy(EXACT_ONE, {'person_id': who})
    body = workload(h)
    body['line']['period'].update(starts_on=WEEK['starts_on'], ends_on=WEEK['ends_on'])
    body['line']['settings'] = {'block_quota': {'proration_bounds': 'maximum'}}
    waiting = propose(h, 'duties_per_period', [line(who=person(who), numbers={
        'min': {'value': 1}, 'max': {'value': 1}})], settings={'block_quota': {**WEEK, **EXACT}})['record']
    fact = h.command('coordinator', 'person.workload.propose', body)['fact']
    w = h.shift(h.workspace(), start=REGULAR[0], end=REGULAR[1], people=[who])['workspace']
    writer()
    request = {'workspace_id': w['id'], 'kind': 'feasibility'}
    change = {'policy_id': policy['id'], 'expected_revision': policy['revision']}
    for changes, source in [({'rule_changes': [change]}, policy),
                            ({'rule_changes': [{'policy_id': waiting['id'], 'expected_revision': waiting['revision']}]}, waiting),
                            ({'fact_changes': [{'fact_id': fact['id'], 'expected_revision': fact['revision']}]}, fact)]:
        job = h.command('approver', 'job.create', {**request, **changes}, revision=w['revision'])['job']
        assert h.process_jobs()
        receipt = h.get('approver', '/api/jobs/' + job['id'])['job']
        assert receipt['status'] == 'succeeded' and receipt['result']['status'] == 'feasible', receipt
        if 'rule_changes' in changes:
            assert receipt['result']['comparison_complete'], receipt
        assert receipt['result']['bindings'][0]['policy_id'] == source['id']

    for command, source in [('policy.activate', waiting), ('person.workload.activate', fact)]:
        refused = h.command('approver', command, {'reason': 'Separate activation decision'},
                            source['id'], source['revision'], status=422)
        assert schemas.QUOTA_PRORATION_READ_ONLY in json.dumps(refused), refused

    definition = {'rule': EXACT_ONE, 'scope': {'person_id': who}, 'severity': 'mandatory'}
    for changes in [{'rule_changes': [{**change, 'definition': definition}]},
                    {'proposed_rule': {'name': 'Another workload', 'owner': 'Coordinator', 'source': 'Synthetic rule',
                                       'starts_on': '2026-01-01', 'definition': definition}}]:
        refused = h.command('approver', 'job.create', {**request, **changes}, revision=w['revision'], status=422)
        assert schemas.QUOTA_PRORATION_READ_ONLY in json.dumps(refused), refused


@pytest.mark.parametrize('mixed', [False, True])
def test_live_zero_keeps_the_exact_source_and_only_emits_its_maximum_until_refresh(h, writer, mixed):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.snapshots import domain_snapshot
    from packages.domain.cp_sat import generate
    from packages.domain.solver_rules import compatibility_issues

    selected_calendar(h)
    zero, positive = h.seed['people'][:2]
    w = h.shift(h.workspace(), people=[])['workspace']
    lines = [line(who=person(pid), numbers={'min': {'value': amount}, 'max': {'value': amount}})
             for pid, amount in [(zero, 0), (positive, 1)]]
    settings = {'block_quota': {**WEEK, **EXACT}}
    if mixed:
        for pair in lines:
            pair['settings'] = settings
        lines.append(line(who=person(h.seed['people'][2]), numbers={'min': {'value': 0}}))
        settings = {'block_quota': WEEK}
    policy = approve(h, propose(h, 'duties_per_period', lines, settings=settings)['record'])
    writer()
    # Ordinary draft reads also recheck new mandatory rules, independently of live zeros.
    current = evaluate(h.snapshot(w))
    assert current['quota_report']['complete']
    assert counted(current, policy, zero) == [('maximum', 0, 0, 'met'), ('minimum', 0, 0, 'met')]
    assert counted(current, policy, positive) == [('maximum', 0, 1, 'met'), ('minimum', 0, 1, 'below_minimum')]
    with transaction(h.app.state.engine) as db:
        snapshot = domain_snapshot(db, db.get(m.Workspace, w['id']), mandatory_rules=False)
    assert not compatibility_issues(snapshot)
    before = evaluate(snapshot)
    assert counted(before, policy, zero) == [('maximum', 0, 0, 'met')]
    assert not counted(before, policy, positive)
    live = next(p for p in snapshot['policies'] if p.get('_live_zero') and p['_source_policy_id'] == policy['id'])
    pair = next(item for item in live['definition']['rule']['lines'] if item['id'] == lines[0]['id'])
    del pair['numbers']['min']
    assert any(i['code'] == 'INVALID_RULE_DEFINITION' for i in compatibility_issues(snapshot))

    w = h.refresh_draft_baseline(w)
    result = generate(h.snapshot(w), time_budget_seconds=10, deterministic=True)
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert counted(result['validation'], policy, zero) == [('maximum', 0, 0, 'met'), ('minimum', 0, 0, 'met')]
    assert counted(result['validation'], policy, positive) == [('maximum', 1, 1, 'met'), ('minimum', 1, 1, 'met')]
    if mixed:
        assert counted(result['validation'], policy, h.seed['people'][2]) == [('minimum', 0, 0, 'met')]
    reloaded = h.snapshot(w)
    assert not compatibility_issues(reloaded)
    assert counted(evaluate(reloaded), policy, zero) == counted(result['validation'], policy, zero)


@pytest.mark.parametrize('scenario', ['available_extra', 'absent_extra', 'regular'])
def test_regular_minimum_excludes_overtime_only_sessions_before_explaining_absences(h, writer, scenario):
    from packages.domain.candidate_evidence import candidate_evidence
    from packages.domain.conditions import resolved_rule_context
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_causes import finding, type_definition, uid
    from .test_mandatory_quota_capacity import assert_shortage, solve

    who = h.seed['people'][0]
    offer_rule(h, volunteer_required=True)
    assert decide(h, offer(h)['record'])['record']['status'] == 'approved'
    rule = h.policy(EXACT_ONE, {'person_id': who})
    writer()
    w = h.shift(h.workspace(), start=OVERTIME[0], end=OVERTIME[1], people=[])['workspace']
    data = h.snapshot(w)
    type_definition(data, extra_cover=scenario != 'regular', requirements=[])
    [shift] = data['shifts']
    assert candidate_evidence(resolved_rule_context(data), who, shift)['eligible_and_available']
    if scenario == 'absent_extra':
        data['availability'] = [{'id': uid('partial'), 'kind': 'approved_leave', 'person_id': who,
                                 'start': OVERTIME[0], 'end': OVERTIME[1]}]
    cause = finding(data)['cause']
    if scenario == 'regular':
        assert cause['possible'] == 1 and not quota_shortfalls(data)
        assert solve(data)['status'] == 'candidate_feasible'
    else:
        assert cause['possible'] == 0 and cause['code'] == 'no_candidate_sessions'
        proof = assert_shortage(data, who, rule, 1, 0)
        assert not proof.get('blocked_dates')


@pytest.mark.parametrize('permission', ['none', 'pending', 'other_day', 'approved'])
def test_vacant_ordinary_duty_needs_an_authorized_overtime_form(h, permission):
    from packages.domain.cp_sat import generate
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_causes import finding, type_definition
    from .test_mandatory_quota_capacity import structural

    who = h.seed['people'][0]
    if permission != 'none':
        offer_rule(h, volunteer_required=True)
        request = offer(h)['record']
        if permission != 'pending':
            assert decide(h, request)['record']['status'] == 'approved'
    rule = h.policy({'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'minimum',
                     'amount': 1, 'overtime': 'only'}, {'person_id': who})
    start, end = REGULAR if permission == 'other_day' else OVERTIME
    w = h.shift(h.workspace(), start=start, end=end, people=[])['workspace']
    data = h.snapshot(w)
    type_definition(data, requirements=[])
    cause = finding(data)['cause']
    readiness = quota_shortfalls(data)
    result = generate(data, 10, deterministic=True)
    if permission == 'approved':
        assert (cause['possible'], cause['code']) == (1, 'unfilled')
        assert not readiness and not structural(result)
        assert result['status'] == 'candidate_feasible' and result['validation']['valid']
        assert counted(result['validation'], rule, who) == [('minimum', 1, 1, 'met')]
        [added] = [r for r in result['additions'] if r['participant']['person_id'] == who]
        assert added['participant']['overtime'] is True
    else:
        assert cause['possible'] == 0 and cause['code'] != 'unfilled'
        assert [(r['rule_ids'], r['possible']) for r in readiness] == [([rule['id']], 0)]
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        [proof] = structural(result)
        assert (proof['rule_id'], proof['available_upper_bound']) == (rule['id'], 0)


def test_approved_extra_cover_readiness_keeps_all_input_contexts_unchanged(h):
    from packages.domain.conditions import resolved_rule_context
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.validation import prepare_assignment_trials
    from .test_finding_causes import finding, type_definition

    who = h.seed['people'][0]
    offer_rule(h, volunteer_required=True)
    assert decide(h, offer(h)['record'])['record']['status'] == 'approved'
    rule = h.policy({'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'minimum',
                     'amount': 2, 'overtime': 'only'}, {'person_id': who})
    data = h.snapshot(h.shift(h.workspace(), start=OVERTIME[0], end=OVERTIME[1], people=[])['workspace'])
    type_definition(data, extra_cover=True, requirements=[])
    assert finding(data)['cause']['possible'] == 1
    for source in (data, resolved_rule_context(deepcopy(data)), prepare_assignment_trials(deepcopy(data))):
        assert '_allocation_index' not in source
        before = deepcopy(source)
        [short] = quota_shortfalls(source)
        assert (short['rule_ids'], short['person_ids'], short['required'], short['possible']) == (
            [rule['id']], [who], 2, 1)
        assert source == before
        assert getattr(source, 'read_quality', None) == getattr(before, 'read_quality', None)


def test_only_changeable_booked_overtime_can_become_regular_work(h, writer):
    from packages.domain.cp_sat import generate
    from packages.domain.feasibility import check
    from packages.domain.finding_causes import quota_shortfalls
    from .test_finding_causes import finding, type_definition
    from .test_generation_population import scope
    from .test_mandatory_quota_capacity import structural

    who = h.seed['people'][0]
    offer_rule(h, volunteer_required=True)
    assert decide(h, offer(h)['record'])['record']['status'] == 'approved'
    rule = h.policy(EXACT_ONE, {'person_id': who})
    writer()
    data = h.snapshot(_save(h, h.workspace(), OVERTIME, who, True)['workspace'])
    type_definition(data, requirements=[])
    [booked] = data['shifts'][0]['participants']
    booked['fixed'] = False
    data.pop('generation_options', None)
    for settings in ({}, {'generation_options': {}}, {'generation_options': {'search_minutes': 10}},
                     {'generation_options': {'mode': 'rebalance'}, 'generation_scope': scope('person_ids', who)},
                     {'generation_options': {'mode': 'fill_gaps'}}):
        source = {**data, **settings}
        before = deepcopy(source)
        cause = finding(source)['cause']
        assert (cause['actual'], cause['possible']) == (0, 0) and cause['code'] != 'unfilled'
        [short] = quota_shortfalls(source)
        assert (short['rule_ids'], short['possible']) == ([rule['id']], 0)
        result = generate(source, 10, deterministic=True)
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        [proof] = structural(result)
        assert proof['available_upper_bound'] == 0
        assert any(issue['code'] == 'PERSON_MINIMUM_SHORTFALL' for issue in result['precheck_issues'])
        assert source == before

    # Rule checks can change nonfixed attendance even when the saved run options say fill gaps.
    checked = check({'baseline': data, 'proposed': {**data, 'generation_options': {'mode': 'fill_gaps'}},
                     'bindings': [], 'check_seconds': 10,
                     'fingerprint': data['fingerprint']})
    for phase in checked['checks'].values():
        assert phase['status'] == 'candidate_feasible' and not structural(phase)
        [saved] = [f for f in phase['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM']
        assert (saved['cause']['actual'], saved['cause']['possible']) == (0, 1)

    data['generation_options'] = {'mode': 'rebalance'}
    assert finding(data)['cause']['possible'] == 1 and not quota_shortfalls(data)
    changed = generate(data, 10, deterministic=True)
    assert changed['status'] == 'candidate_feasible' and changed['validation']['valid']
    assert counted(changed['validation'], rule, who) == [('maximum', 1, 1, 'met'), ('minimum', 1, 1, 'met')]
    assert booked['overtime'] and not booked['fixed']
    booked['fixed'] = True
    assert finding(data)['cause']['possible'] == 0 and quota_shortfalls(data)[0]['possible'] == 0


def test_issued_personal_quota_dates_and_shared_selectors_stay_scoped_in_json_and_csv(h, writer):
    import csv
    import io

    selected_calendar(h)
    own, other = h.seed['people'][:2]
    for pid, day, kind in [(own, 5, 'recorded_leave'), (other, 6, 'off_duty')]:
        h.command('coordinator', 'availability.record', {
            'person_id': pid, 'kind': kind, 'private_reason': 'Private calendar note',
            **({'leave_type': 'Annual leave'} if kind == 'recorded_leave' else {}),
            'start': f'2026-10-{day:02}T00:00:00+02:00', 'end': f'2026-10-{day + 1:02}T00:00:00+02:00'})
    h.policy({'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'maximum', 'amount': 5,
              'proration_bounds': 'maximum'}, {'person_ids': [own, other]})
    writer()
    pub = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
    path = '/api/reports/' + pub
    exclusions = {own: ('2026-10-05', 'leave'), other: ('2026-10-06', 'off_duty')}
    for role, subjects in [('staff', {own}), ('coordinator', {own, other})]:
        report = h.get(role, path)['quotas']
        download = h.client(role).get(path + '?format=quotas')
        assert download.status_code == 200
        rows = {r['person_id']: r for r in report['rows']}
        exported = {r['person_id']: r for r in csv.DictReader(io.StringIO(download.content.decode('utf-8-sig')))}
        assert rows.keys() == exported.keys() == subjects
        for pid in subjects:
            day, reason = exclusions[pid]
            assert rows[pid]['proration']['excluded_dates'] == [{'date': day, 'reason': reason}]
            assert exported[pid]['proration_excluded_dates'] == f'{day}:{reason}'
            for key in ('starts_on', 'ends_on'):
                assert exported[pid]['proration_' + key] == rows[pid]['proration'][key] == WEEK[key]
        for text in (json.dumps(report), download.text):
            assert 'Private calendar note' not in text and 'Annual leave' not in text
            if role == 'staff':
                assert other not in text and 'off_duty' not in text
        if role == 'staff':
            detail = '/api/publications/' + pub
            assert h.get(role, detail)['snapshot']['quota_report'] == report
            assert 'quota_report' not in h.get(role, detail + '/coverage')['evaluation']
        else:
            assert set(rows[own]['scope']['person_ids']) == subjects


@pytest.mark.parametrize('source_kind', ['policy', 'fact'])
def test_worker_shortfall_evidence_limits_personal_references_in_both_job_views(h, writer, source_kind):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.serialization import job_result_summary
    from apps.api.services.job_reads import full_job_result
    from packages.domain.solver_progress import precheck_issues
    from .test_contextual_feasibility import use_checked_activation
    from .test_mandatory_quota_capacity import structural
    from .test_scheduling_facts_api import decide as decide_fact, workload

    who = h.seed['people'][0]
    if source_kind == 'fact':
        body = workload(h, maximum=1)
        body['line']['period'].update(starts_on=WEEK['starts_on'], ends_on=WEEK['ends_on'])
        body['line']['numbers']['min'] = {'value': 1, 'level': 'mandatory'}
        body['line']['settings'] = {'block_quota': {**EXACT, 'proration_bounds': 'none'}}
        source = decide_fact(h, h.command('coordinator', 'person.workload.propose', body)['fact'])['fact']
        changes = {'fact_changes': [{'fact_id': source['id'], 'expected_revision': source['revision']}]}
    else:
        source = h.policy(EXACT_ONE, {'person_id': who})
        changes = {'rule_changes': [{'policy_id': source['id'], 'expected_revision': source['revision']}]}
    writer()
    use_checked_activation(h)
    h.command('coordinator', 'availability.record', {
        'person_id': who, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': REGULAR[0], 'end': REGULAR[1], 'private_reason': 'Private absence note'})
    w = h.shift(h.workspace(), start=REGULAR[0], end=REGULAR[1], people=[])['workspace']
    for kind, role in [('generation', 'coordinator'), ('feasibility', 'approver')]:
        job = h.command(role, 'job.create', {'kind': kind, 'workspace_id': w['id'],
                        **(changes if kind == 'feasibility' else {})}, revision=w['revision'])['job']
        assert h.process_jobs()
        path = '/api/jobs/' + job['id']
        for suffix in ('', '?full=true'):
            result = h.get(role, path + suffix)['job']['result']
            checks = result['checks'] if kind == 'feasibility' else {'generation': result}
            if kind == 'feasibility':
                assert set(checks) == {'baseline', 'proposed'}
                assert result['bindings'][0]['policy_id'] == source['id']
            for check in checks.values():
                [proof] = structural(check)
                assert proof['source_kind'] == source_kind and proof['person_id'] == who
                assert not {'quota_bound', 'count_bucket', 'line', 'slot'} & proof.keys()
                assert (proof['required'], proof['available_upper_bound']) == (1, 0)
                assert proof['blocked_dates'] == [{'date': REGULAR[0][:10], 'code': 'UNAVAILABLE'}]
                assert 'Private absence note' not in str(proof) and 'Annual leave' not in str(proof)
                if source_kind == 'fact':
                    assert not {'rule_id', 'line_id', 'policy_revision'} & proof.keys()
                    assert source['id'] not in str(check.get('precheck_issues', []))
                else:
                    assert proof['rule_id'] == source['id']
            for denied in (['staff', 'approver'] if kind == 'generation' else ['staff']):
                assert 'blocked_dates' not in str(h.get(denied, path + suffix, status=403))

        if source_kind == 'fact' and kind == 'feasibility':
            with transaction(h.app.state.engine) as db:
                retained = full_job_result(db, db.get(m.Job, job['id']))
                [original] = structural(retained['checks']['proposed'])
            [progress] = precheck_issues([original], 'unresolved')
            assert original['quota_bound']
            assert progress['samples'] == [{'person_id': who}]
            compared = job_result_summary({'new_or_worse_findings': [{**original, 'change': 'new'}]})
            [proposed] = structural(result['checks']['proposed'])
            assert compared['new_or_worse_findings'] == [{**proposed, 'change': 'new'}]
            assert original['rule_id'] == source['id'] and original['line_id'] == body['line']['id']

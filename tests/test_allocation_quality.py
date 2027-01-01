"""Advisory allocation limits use the approved line and fail closed."""
from copy import deepcopy
from datetime import datetime

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from packages.domain.generation_scope import union_population
from packages.domain.proposal_reconciliation import overlay
from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt
from packages.domain.validation import evaluate
from .clock_support import freeze_clock
from .governance_support import retire_rule
from .test_generation_apply_scale import completed_proposal
from .test_generation_population import apply as apply_population, scope
from .test_rule_catalogue_api import approve, entry, line, person, propose
from .test_stored_check_after_apply import assert_check_current


def target(h, maximum, *, previous=None, **changes):
    fields = {'who': person(h.seed['people'][0]), 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'numbers': {'target': {'value': 1, 'level': 'medium'}}, **changes}
    if maximum != 'omitted':
        fields['apply_max_deficit'] = maximum
    if previous is None:
        return propose(h, 'duties_per_period', [line(**fields)])['record']
    ident = previous['definition']['rule']['lines'][0]['id']
    return propose(h, 'duties_per_period', [{'id': ident, **fields}],
                   policy_id=previous['id'], revision=previous['revision'])['record']


@pytest.fixture
def quota(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    return approve(h, target(h, 1))


@pytest.mark.parametrize('catalogue_id,numbers,maximum,message', [
    ('allocation_order', {'session_priority': {'value': 0, 'level': 'medium'}}, 2, 'shared round count'),
    ('people_per_session', {'target': {'value': 1, 'level': 'medium'}}, 1, 'person and period count'),
    ('duties_per_period', {'min': {'value': 1, 'level': 'mandatory'}}, 1, 'must be advisory'),
    ('duties_per_period', {'target': {'level': 'medium'}}, 1, 'person and period count'),
    ('duties_per_period', {'target': {'value': 1, 'level': 'medium'}}, -1, 'greater than or equal to 0'),
    ('duties_per_period', {'target': {'value': 1, 'level': 'medium'}}, True, 'valid number'),
    ('duties_per_period', {'target': {'value': 1, 'level': 'medium'}}, '1', 'valid number'),
])
def test_api_rejects_limits_without_an_advisory_shared_count(h, catalogue_id, numbers, maximum, message):
    rejected = propose(h, catalogue_id, [line(numbers=numbers, apply_max_deficit=maximum)], status=422)
    assert message in str(rejected['error'])
    assert entry(h, catalogue_id)['proposed'] is None


def test_api_rejects_order_limits_without_a_session_rank(h):
    rejected = propose(h, 'allocation_order', [line(numbers={'priority': {'value': 1, 'level': 'medium'}},
                                                    apply_max_deficit=2)], status=422)
    assert 'nonzero session rank' in str(rejected['error'])
    assert entry(h, 'allocation_order')['proposed'] is None


def test_api_adds_limit_to_an_approved_line_without_one(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    original = approve(h, target(h, 'omitted'))
    [original_line] = original['definition']['rule']['lines']
    assert 'apply_max_deficit' not in original_line

    pending = target(h, 0, previous=original)
    assert pending['status'] == 'proposed'
    assert pending['definition']['rule']['lines'][0]['apply_max_deficit'] == 0
    activated = approve(h, pending)
    assert activated['status'] == 'active'
    assert entry(h, 'duties_per_period')['rule']['id'] == activated['id']

    versions = h.get('coordinator', '/api/rules/catalogue/duties_per_period/history')['policies']
    version = next(row for row in versions if row['id'] == activated['id'])
    assert version['revision'] == activated['revision']
    [saved_line] = version['definition']['rule']['lines']
    assert saved_line['id'] == original_line['id']
    assert saved_line['apply_max_deficit'] == 0


def test_resumed_proposal_keeps_its_quota_measurement(h, quota):
    from packages.domain import cp_sat, solver_resume
    from .test_solver_search_budget import store_checkpoints

    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    saved = []
    first = cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved))
    assert first['status'] == 'candidate_feasible', first
    limits = allocation_quality_limits(data)
    quality = allocation_quality_receipt(limits, first['validation']['quota_report'])
    assert [(row['policy_id'], row['decision']) for row in quality] == [(quota['id'], 'passed')]

    resumed = cp_sat.generate(data, 3, deterministic=True, resume_state=solver_resume.compress_state(saved[0]))
    assert resumed['status'] == first['status'] and resumed['preparation_reused'], resumed
    assert allocation_quality_receipt(limits, resumed['validation']['quota_report']) == quality


def test_limit_versions_and_undo_preserve_the_approved_value(h, quota):
    def maximum(policy):
        return policy['definition']['rule']['lines'][0]['apply_max_deficit']

    pending = target(h, 0, previous=quota)
    assert maximum(pending) == 0
    assert maximum(entry(h, 'duties_per_period')['rule']) == 1
    approved = approve(h, pending)
    assert maximum(approved) == 0

    retired = retire_rule(h, approved, 'Undo the approved apply limit')
    assert retired['record']['status'] == 'retired'
    restored = entry(h, 'duties_per_period')['rule']
    if restored is None:
        history = h.get('coordinator', '/api/rules/catalogue/duties_per_period/history')['policies']
        prior = next(row for row in history if row['id'] == quota['id'])
        restored = h.command('approver', 'policy.restore', {'reason': 'Undo the approved apply limit'},
                             prior['id'], prior['revision'])['record']
    assert restored['id'] == quota['id'] and maximum(restored) == 1

    omitted = approve(h, target(h, 'omitted', previous=restored))
    assert maximum(omitted) == 1
    cleared = approve(h, target(h, None, previous=omitted))
    assert 'apply_max_deficit' not in cleared['definition']['rule']['lines'][0]


def test_limit_uses_the_worst_person_and_counting_window(h, quota):
    workspace = h.shift(h.workspace())['workspace']
    data = h.snapshot(workspace)
    policy = next(row for row in data['policies'] if row['id'] == quota['id'])
    [configured] = policy['definition']['rule']['lines']
    configured.update(who={'conditions': [{'field': 'person_ids', 'values': h.seed['people'][:2]}]},
                      ends_on='2026-10-06', apply_max_deficit=0.5,
                      settings={'block_quota': {'window_alignment': 'fixed', 'window_days': 1}})
    original = deepcopy(data)
    report = evaluate(data)['quota_report']
    rows = [row for row in report['rows'] if row['policy_id'] == quota['id']]
    assert len({row['person_id'] for row in rows}) == len({row['starts_on'] for row in rows}) == 2
    assert {row['actual'] for row in rows} == {0, 1}
    [receipt] = allocation_quality_receipt(allocation_quality_limits(data), report)
    assert receipt['decision'] == 'over_limit'
    assert receipt['worst_deficit'] == 1
    assert data == original


def test_conversion_keeps_named_apply_limits_on_rule_lines(h, quota):
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2

    workspace = h.shift(h.workspace())['workspace']
    data = h.snapshot(workspace)
    data = {**data, 'policies': [row for row in data['policies'] if row['id'] == quota['id']]}
    plan = plan_v2(data['policies'], department_id=workspace['department_id'])
    assert not plan['blocked'] and not plan['scheduling_facts']
    converted = after_snapshot(data, plan)
    limits = allocation_quality_limits(data)
    assert allocation_quality_limits(converted) == limits
    assert allocation_quality_receipt(limits, evaluate(converted)['quota_report']) == (
        allocation_quality_receipt(limits, evaluate(data)['quota_report']))


def pending_apply(h, *, person_index=0, **options):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    [shift] = h.snapshot(workspace)['shifts']
    addition = {'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][person_index], 'start': shift['start'], 'end': shift['end']}}
    job = completed_proposal(h, workspace, [addition], **options)
    return workspace, {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply reviewed suggestions'}


def test_kept_limit_reports_the_number_strength_when_it_becomes_mandatory(h, quota):
    [saved] = quota['definition']['rule']['lines']
    changed = {**saved, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}
    changed.pop('apply_max_deficit')
    rejected = propose(h, 'duties_per_period', [changed], status=422,
                       policy_id=quota['id'], revision=quota['revision'])
    assert any(row['field'].endswith('lines.0.numbers.min.level') and 'Clear the limit' in row['message']
               for row in rejected['error']['details'])
    assert entry(h, 'duties_per_period')['proposed'] is None

    proposed = propose(h, 'duties_per_period', [{**changed, 'apply_max_deficit': None}],
                       policy_id=quota['id'], revision=quota['revision'])['record']
    [updated] = proposed['definition']['rule']['lines']
    assert 'apply_max_deficit' not in updated
    assert updated['numbers']['min']['level'] == 'mandatory'


def record_leave(h, person_id, *, end='2026-10-11T00:00:00+02:00'):
    return h.command('coordinator', 'availability.record', {
        'person_id': person_id, 'kind': 'recorded_leave', 'start': '2026-10-04T00:00:00+02:00',
        'end': end, 'private_reason': 'Synthetic leave for quota review'})


@pytest.fixture(params=['outside_population', 'no_duty_in_window', 'no_membership', 'whole_window_leave'])
def without_counted_duties(h, monkeypatch, request):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    case = request.param
    bound = {'ends_on': '2026-10-05', 'weekdays': [2]} if case == 'no_duty_in_window' else {}
    target_policy = approve(h, target(h, 0, **bound))
    pid, other = h.seed['people'][:2]
    if case == 'whole_window_leave':
        record_leave(h, pid)
    if case == 'no_membership':
        with transaction(h.app.state.engine) as db:
            membership = db.scalars(select(m.Membership).where(m.Membership.person_id == pid)).one()
            membership_id, revision = membership.id, membership.revision
        h.command('coordinator', 'membership.end', {'ends_on': '2026-10-03', 'reason': 'Synthetic rank period ended'},
                  membership_id, revision)
    options = {'generation_scope': scope('person_ids', other)} if case == 'outside_population' else {}
    workspace, payload = pending_apply(h, person_index=1, **options)
    return case, target_policy, workspace, payload


def test_resolved_quota_without_counted_duties_passes_in_domain(h, without_counted_duties):
    case, policy, workspace, _ = without_counted_duties
    data = h.snapshot(workspace)
    if case == 'outside_population':
        data['applied_planning_population'] = [h.seed['people'][1]]
    report = evaluate(data)['quota_report']
    assert report['complete'] is True
    [quality] = allocation_quality_receipt(allocation_quality_limits(data), report)
    assert quality['policy_id'] == policy['id']
    assert quality['decision'] == 'passed' and quality['worst_deficit'] == 0
    count_rows = [row for row in report['rows'] if row['policy_id'] == policy['id']]
    if case == 'whole_window_leave':
        assert all(row['actual'] == row['amount'] == 0 for row in count_rows)
    else:
        assert quality['worst_row'] is None and count_rows == []


def test_resolved_quota_without_counted_duties_allows_another_assignment(h, without_counted_duties):
    _, policy, workspace, payload = without_counted_duties
    applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
    [quality] = receipt['allocation_quality']
    assert quality['policy_id'] == policy['id']
    assert quality['decision'] == 'passed' and quality['worst_deficit'] == 0
    [shift] = h.snapshot(workspace)['shifts']
    assert [p['person_id'] for p in shift['participants']] == [h.seed['people'][1]]


@pytest.mark.parametrize('status,limit', [('content_conflict', 0), ('unresolved', 0), ('unresolved', 1)])
def test_apply_keeps_the_reconciliation_reason_when_no_changes_fit(h, monkeypatch, status, limit):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, limit))
    workspace, payload = pending_apply(h)
    if status == 'content_conflict':
        [original] = h.snapshot(workspace)['shifts']
        workspace = h.command('coordinator', 'shift.update', {
            'workspace_id': workspace['id'], 'shift_id': original['id'],
            **{key: original[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'attributes')},
            'start': '2026-10-08T08:00:00+02:00', 'end': '2026-10-08T12:00:00+02:00', 'participants': []},
            revision=workspace['revision'])['workspace']
    else:
        record_leave(h, h.seed['people'][0], end='2026-10-05T00:00:00+02:00')
        workspace = h.detail(workspace)['workspace']
    before = h.snapshot(workspace)
    limits = allocation_quality_limits(before)
    [quality] = allocation_quality_receipt(limits, evaluate(before)['quota_report'])
    assert quality['decision'] == ('passed' if limit else 'over_limit')
    if limit:
        [session] = before['shifts']
        candidate = overlay(before, {'additions': [{'shift_id': session['id'], 'participant': {
            'person_id': h.seed['people'][0], 'start': session['start'], 'end': session['end']}}]}, [0], [])
        validation = evaluate(candidate)
        [candidate_quality] = allocation_quality_receipt(limits, validation['quota_report'])
        assert not validation['valid'] and candidate_quality['decision'] == 'passed'
    applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert applied['proposal_retained'] and receipt['status'] == status
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert 'allocation_quality' not in receipt
    if status == 'unresolved':
        assert any(f['code'] == 'UNAVAILABLE' for c in receipt['conflicting_placements'] for f in c['findings'])
    else:
        assert [c['code'] for c in receipt['conflicting_placements']] == ['CONTENT_CONFLICT']
    assert h.snapshot(workspace) == before


def test_apply_can_reduce_a_deficit_that_stays_over_the_limit(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, 0, numbers={'target': {'value': 3, 'level': 'medium'}}))
    workspace, payload = pending_apply(h)
    before = h.snapshot(workspace)
    limits = allocation_quality_limits(before)
    [previous] = allocation_quality_receipt(limits, evaluate(before)['quota_report'])
    assert previous['decision'] == 'over_limit' and previous['worst_deficit'] == 3
    applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
    [quality] = receipt['allocation_quality']
    assert quality['decision'] == 'passed' and quality['worst_deficit'] == 2


@pytest.fixture(params=['improving', 'worsening'])
def later_quota_pass(h, monkeypatch, request):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, 0, numbers={'target': {'value': 3, 'level': 'medium'}}))
    counted, other = h.seed['people'][:2]
    typ = h.configure('assignment_types', {'name': 'Quota review session', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']
    workspace = h.shift(h.workspace(), typ=typ['id'], people=[counted, other])['workspace']
    workspace = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                        typ=typ['id'], people=[])['workspace']
    day_one, day_two = sorted(h.snapshot(workspace)['shifts'], key=lambda shift: shift['start'])
    first = completed_proposal(h, workspace, [{'shift_id': day_two['id'], 'participant': {
        'person_id': other, 'start': day_two['start'], 'end': day_two['end']}}],
        generation_scope=scope('person_ids', other))
    applied = apply_population(h, workspace, first)
    assert applied['reconciliation']['status'] == 'applied'
    workspace = applied['workspace']
    assert_check_current(h, workspace)
    assert h.snapshot(workspace)['applied_planning_population'] == [other]

    generation_scope = scope('person_ids', counted, protection='rebalance_selected')
    if request.param == 'improving':
        additions = [{'shift_id': day_two['id'], 'participant': {
            'person_id': counted, 'start': day_two['start'], 'end': day_two['end']}}]
        return workspace, generation_scope, additions, [], 1
    old = next(row for row in day_one['participants'] if row['person_id'] == counted)
    removals = [{'shift_id': day_one['id'], 'assignment_id': old['id'], 'person_id': counted}]
    return workspace, generation_scope, [], removals, 3


def test_later_scoped_pass_compares_quota_deficits_over_its_expanded_audience(h, later_quota_pass):
    workspace, generation_scope, additions, removals, expected_deficit = later_quota_pass
    current = h.snapshot(workspace)
    limits = allocation_quality_limits(current)
    [old_audience] = allocation_quality_receipt(limits, evaluate(current)['quota_report'])
    assert old_audience['worst_deficit'] == 0
    population = union_population(current, [{'generation_scope': generation_scope}])
    before = {**current, 'applied_planning_population': population}
    candidate = overlay(before, {'additions': additions, 'removals': removals},
                        range(len(additions)), range(len(removals)))
    baseline = evaluate(before)['quota_report']
    [previous] = allocation_quality_receipt(limits, baseline)
    assert previous['worst_deficit'] == 2
    check = evaluate(candidate)
    assert check['valid']
    [quality] = allocation_quality_receipt(limits, check['quota_report'], baseline_report=baseline)
    assert quality['worst_deficit'] == expected_deficit
    assert quality['decision'] == ('passed' if additions else 'over_limit')


def test_apply_of_later_scoped_pass_admits_improvement_and_holds_worsening(h, later_quota_pass):
    workspace, generation_scope, additions, removals, expected_deficit = later_quota_pass
    job = completed_proposal(h, workspace, additions, removals, generation_scope=generation_scope,
                             generation_options={'mode': 'rebalance'})
    before = h.snapshot(workspace)
    applied = apply_population(h, workspace, job)
    receipt = applied['reconciliation']
    [quality] = receipt['allocation_quality']
    assert quality['worst_deficit'] == expected_deficit
    assert quality['decision'] == ('passed' if additions else 'over_limit')
    if additions:
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
        after = h.snapshot(workspace)
        assert after['applied_planning_population'] == sorted(h.seed['people'][:2])
        shift = next(row for row in after['shifts'] if row['id'] == additions[0]['shift_id'])
        assert {row['person_id'] for row in shift['participants']} == set(h.seed['people'][:2])
    else:
        assert receipt['status'] == 'allocation_quality_held' and applied['proposal_retained']
        assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
        assert h.snapshot(workspace) == before


def test_removal_only_can_fix_a_mandatory_problem_without_worsening_the_quota(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, target(h, 0))
    other = h.seed['people'][1]
    workspace = h.shift(h.workspace(), people=[other])['workspace']
    record_leave(h, other, end='2026-10-05T00:00:00+02:00')
    workspace = h.detail(workspace)['workspace']
    before = h.snapshot(workspace)
    check = evaluate(before)
    assert any(row['code'] == 'UNAVAILABLE' and row['severity'] == 'error' for row in check['findings'])
    [previous] = allocation_quality_receipt(allocation_quality_limits(before), check['quota_report'])
    assert previous['decision'] == 'over_limit' and previous['worst_deficit'] == 1
    [shift] = before['shifts']
    [old] = shift['participants']
    job = completed_proposal(h, workspace, [], [{'shift_id': shift['id'], 'assignment_id': old['id'], 'person_id': other}])
    applied = h.command('coordinator', 'generation.apply', {
        'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Remove an unavailable assignment'},
        revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied' and receipt['removal_indexes'] == [0]
    assert receipt['allocation_quality'] == [{**previous, 'decision': 'passed'}]
    after = h.snapshot(workspace)
    assert all(row['code'] != 'UNAVAILABLE' for row in evaluate(after)['findings'])
    assert not after['shifts'][0]['participants']


def test_missing_measurement_holds_an_otherwise_applicable_proposal(h, quota, monkeypatch):
    workspace, payload = pending_apply(h)
    before = h.snapshot(workspace)
    limits = allocation_quality_limits(before)
    incomplete = {**before, 'quota_context': {**before['quota_context'], 'complete': False}}
    [receipt] = allocation_quality_receipt(limits, evaluate(incomplete)['quota_report'])
    assert receipt['decision'] == 'missing_measurement'
    assert receipt['apply_max_deficit'] == 1
    assert receipt['worst_deficit'] is receipt['worst_row'] is None
    assert h.snapshot(workspace) == before

    original = planning.evaluate

    def without_measurement(*args, **kwargs):
        return {key: value for key, value in original(*args, **kwargs).items() if key != 'quota_report'}

    monkeypatch.setattr(planning, 'evaluate', without_measurement)
    result = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    assert result['reconciliation']['status'] == 'allocation_quality_held'
    assert result['reconciliation']['allocation_quality'] == [receipt]
    assert result['proposal_retained']
    assert h.snapshot(workspace) == before


def test_stale_approved_limit_cannot_apply_a_frozen_proposal(h, quota):
    workspace, payload = pending_apply(h)
    approve(h, target(h, 0, previous=quota))
    workspace = h.refresh_draft_baseline(h.detail(workspace)['workspace'])
    before = deepcopy(h.snapshot(workspace))
    result = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = result['reconciliation']
    assert receipt['status'] == 'revalidation_required'
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert 'allocation_quality' not in receipt
    assert h.snapshot(workspace) == before


def test_manifest_binds_advisory_apply_limit_and_version_without_its_label(h, quota):
    from packages.domain.input_manifest import manifest

    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    data['policies'] = deepcopy(data['policies'])
    rule = next(p for p in data['policies'] if p['id'] == quota['id'])
    before = manifest(data, include_review=True)
    rule['name'] = 'Updated label'
    renamed = manifest(data, include_review=True)
    assert renamed['token'] == before['token']
    rule['revision'] += 1
    revised = manifest(data, include_review=True)
    assert revised['token'] != before['token']
    rule['definition']['rule']['lines'][0]['apply_max_deficit'] = 0
    changed = manifest(data, include_review=True)
    assert changed['token'] != revised['token']
    assert changed['review_token'] == revised['review_token'] == renamed['review_token'] == before['review_token']


@pytest.mark.parametrize('advance_revision', [False, True])
def test_mixed_quota_apply_limit_requires_new_check_but_preserves_submission(h, advance_revision):
    from apps.api.services import reviews
    from packages.domain.input_manifest import manifest
    from .test_rule_lines_inherit import n

    first, second = h.seed['people'][:2]
    dates = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    lines = [line(who=person(first), numbers={'target': n(1, 'medium')}, apply_max_deficit=1, **dates),
             line(who=person(second), numbers={'max': n(3)}, **dates)]
    policy = approve(h, propose(h, 'duties_per_period', lines)['record'])
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    before = h.snapshot(w)

    def update(row, *, advisory):
        definition = deepcopy(row.definition)
        lines = definition['rule']['lines']
        if advisory:
            lines[0]['apply_max_deficit'] = 0
        else:
            lines[1]['numbers']['max']['value'] = 2
        row.definition = definition
        if advance_revision:
            row.revision += 1

    # A draft can see the live change before it reads that revision's evaluated copies.
    for live in (False, True):
        data = deepcopy(before)
        side = data['_live_safety_staleness'] if live else data
        side['policies'] = deepcopy(side['policies'])
        row = next(p for p in side['policies'] if p['id'] == policy['id'])
        row['definition']['rule']['lines'][0]['apply_max_deficit'] = 0
        if advance_revision:
            row['revision'] += 1
        original = deepcopy(data)
        evidence = manifest(data, include_review=True)
        assert data == original
        assert evidence['token'] != before['fingerprint']
        assert evidence['review_token'] == before['input_manifest']['review_token']

    for advisory in (True, False):
        with transaction(h.app.state.engine, write=True) as db:
            update(db.get(m.Policy, policy['id']), advisory=advisory)
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        after = h.snapshot(w)
        assert [v['apply_max_deficit'] for v in allocation_quality_limits(after).values()] == [0]
        assert after['fingerprint'] != before['fingerprint']
        assert (after['input_manifest']['review_token'] == before['input_manifest']['review_token']) is advisory
        with transaction(h.app.state.engine) as db:
            assert reviews.inputs_match(db.get(m.Workspace, w['id']), after) is advisory
        before = after


def order_line(limit, **fields):
    return line(numbers={'session_priority': {'value': 10, 'level': 'medium'}},
                apply_max_deficit=limit, **fields)


@pytest.mark.parametrize('limit,decision', [(0, 'over_limit'), (1, 'passed'), (2, 'passed')])
def test_order_limit_checks_the_selected_subset_and_linked_draft(cp_sat_engine, monkeypatch, limit, decision):
    from .test_generation_sequence import linked
    from apps.worker.main import review_allocation_quality

    h = cp_sat_engine
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    policy = approve(h, propose(h, 'allocation_order', [order_line(limit)], catalogue_version=2)['record'])
    earlier, later = linked(h)
    earlier = h.shift(earlier, '2026-10-04T15:00:00+03:00', '2026-10-04T19:00:00+03:00', people=[])['workspace']
    later = h.detail(later)['workspace']
    before, waiting = h.snapshot(earlier), h.snapshot(later)
    additions = [{'shift_id': s['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': s['start'], 'end': s['end']}} for s in before['shifts']]
    job = completed_proposal(h, earlier, additions)
    candidate = overlay(before, {'additions': additions}, [0, 1], [])
    review = review_allocation_quality(before, {'status': 'candidate_feasible', 'validation': evaluate(candidate)})
    [full] = review['allocation_quality']
    assert full['decision'] == 'passed' and full['worst_deficit'] == 0
    payload = {'workspace_id': earlier['id'], 'job_id': job['id'], 'addition_indexes': [0],
               'reason': 'Review selected allocation places'}
    if decision == 'over_limit':
        response = h.client('coordinator').post('/api/planner/continuation-preview', json={
            'proposal': payload, 'earlier_revision': earlier['revision'],
            'later_workspace_id': later['id'], 'later_revision': later['revision']})
        assert response.status_code == 409 and response.json()['error']['code'] == 'ALLOCATION_QUALITY_HELD'
    reply = h.command('coordinator', 'generation.apply', payload, revision=earlier['revision'])
    receipt = reply['reconciliation']
    [quality] = receipt['allocation_quality']
    assert quality['policy_id'] == policy['id'] and quality['scope'] == 'allocation_round'
    assert quality['decision'] == decision and quality['worst_deficit'] == 1
    row = quality['worst_row']
    assert (row['rank'], row['location_id'], row['available'], row['filled']) == (10, h.seed['locations'][0], 2, 1)
    if decision == 'over_limit':
        assert response.json()['error']['details'] == [quality]
        assert receipt['status'] == 'allocation_quality_held' and reply['proposal_retained']
        assert receipt['addition_indexes'] == [] and h.snapshot(earlier) == before and h.snapshot(later) == waiting
    else:
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
        assert_check_current(h, reply['workspace'])


def test_a_run_for_chosen_people_with_an_order_limit_stores_the_rotas_own_check(cp_sat_engine, monkeypatch):
    """The limit is measured with the run's people. The stored check is the whole rota's, for everyone."""
    h = cp_sat_engine
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, propose(h, 'allocation_order', [order_line(1)], catalogue_version=2)['record'])
    workspace = h.shift(h.workspace(), people=[])['workspace']
    workspace = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    person = h.seed['people'][0]
    seat = min(h.snapshot(workspace)['shifts'], key=lambda shift: shift['start'])
    job = completed_proposal(h, workspace, [{'shift_id': seat['id'], 'participant': {
        'person_id': person, 'start': seat['start'], 'end': seat['end']}}], generation_scope=scope('person_ids', person))
    applied = apply_population(h, workspace, job)
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied' and [row['scope'] for row in receipt['allocation_quality']] == ['allocation_round']
    assert_check_current(h, applied['workspace'])


def supervised_round(h, limit, *, place=1, count='places', lines=None, single_trainee=False, minimum=1):
    trainee, supervisor, second = h.seed['people']
    rank = h.seed['trainee_category']
    for pid in ((trainee,) if single_trainee else (trainee, second)):
        h.command('coordinator', 'membership.create', {'person_id': pid, 'category_id': rank,
                  'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Supervised place', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': minimum}], 'supervision': {'trainee_category_ids': [rank],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2,
            'require_pairing': True}}})['record']['id']
    rule = order_line(limit, settings={'allocation_preference': {'trainee_place': place, 'count': count}})
    approved = approve(h, propose(h, 'allocation_order', lines or [rule], catalogue_version=2)['record'])
    return typ, approved


@pytest.mark.parametrize('place,limit,decision', [
    (1, 0, 'passed'), (2, 0, 'over_limit'), (2, 1, 'passed'), (2, 1, 'missing_measurement')])
def test_trainee_place_apply_counts_the_selected_ordinal(h, monkeypatch, place, limit, decision):
    from apps.worker.main import review_allocation_quality
    from packages.contracts.schemas import AllocationQualityReceipt

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    typ, policy = supervised_round(h, limit, place=place)
    trainee, supervisor, _ = h.seed['people']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    workspace = h.shift(h.workspace(), typ=typ, people=[
        {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'}])['workspace']
    before = h.snapshot(workspace)
    [duty] = before['shifts']
    additions = [{'shift_id': duty['id'], 'participant': {'person_id': trainee, 'start': start, 'end': end,
                  'participation': 'trainee', 'supervisor_person_id': supervisor}}]
    # With just one trainee in the run, there is no second-place opportunity.
    options = {'generation_scope': scope('person_ids', trainee)} if decision == 'missing_measurement' else {}
    candidate = overlay(before, {'additions': additions}, [0], [])
    validation = evaluate({**candidate, **options})
    assert validation['valid']
    review = review_allocation_quality(before, {'status': 'candidate_feasible', 'validation': validation})
    [quality] = review['allocation_quality']
    assert AllocationQualityReceipt.model_validate(quality).model_dump(mode='json') == quality
    assert quality['policy_id'] == policy['id'] and quality['metric'] == 'trainee_places'
    assert quality['decision'] == decision
    if decision == 'missing_measurement':
        assert quality['worst_deficit'] is quality['worst_row'] is None
    else:
        assert quality['worst_deficit'] == place - 1
        row = quality['worst_row']
        assert (row['trainee_place'], row['available'], row['filled']) == (place, 1, int(place == 1))
    job = completed_proposal(h, workspace, additions, **options)
    result = h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                       'reason': 'Review supervision places'}, revision=workspace['revision'])
    receipt = result['reconciliation']
    assert receipt['allocation_quality'] == [quality]
    held = decision != 'passed'
    assert receipt['status'] == ('allocation_quality_held' if held else 'applied')
    assert (h.snapshot(workspace) == before) == held


@pytest.mark.parametrize('case', ['missing', 'stale'])
def test_order_limit_refuses_missing_round_or_revised_line(h, monkeypatch, case):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    # The configured week contains no Monday session. An absent count is not a measured zero.
    configured = order_line(2, weekdays=[0] if case == 'missing' else list(range(7)))
    policy = approve(h, propose(h, 'allocation_order', [configured], catalogue_version=2)['record'])
    workspace, payload = pending_apply(h)
    if case == 'stale':
        approve(h, propose(h, 'allocation_order', [{**configured, 'apply_max_deficit': 0}],
                           catalogue_version=2, policy_id=policy['id'], revision=policy['revision'])['record'])
        workspace = h.refresh_draft_baseline(h.detail(workspace)['workspace'])
    before = h.snapshot(workspace)
    reply = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = reply['reconciliation']
    assert reply['proposal_retained'] and receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert h.snapshot(workspace) == before
    if case == 'stale':
        assert receipt['status'] == 'revalidation_required' and 'allocation_quality' not in receipt
    else:
        assert receipt['status'] == 'allocation_quality_held'
        [quality] = receipt['allocation_quality']
        assert quality['line_id'] == configured['id'] and quality['decision'] == 'missing_measurement'
        assert quality['worst_deficit'] is quality['worst_row'] is None


def test_distinct_round_uses_the_scored_week_and_resets_at_the_week_boundary(h, monkeypatch):
    from packages.domain.conditions import active_rules
    from packages.domain.fill_priority import (allocation_order_rules, trainee_place_pairs, trainee_place_rows,
                                               weighted_trainee_place_rows)

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    typ, _ = supervised_round(h, 0, count='distinct_trainees')
    trainee, supervisor, _ = h.seed['people']
    workspace = h.workspace(end='2026-10-18')
    for day in ('05', '06', '12', '13'):
        start, end = (f'2026-10-{day}T{hour}:00:00+02:00' for hour in ('08', '12'))
        workspace = h.shift(workspace, start, end, typ=typ, people=[
            {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'},
            {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee',
             'supervisor_person_id': supervisor}])['workspace']
    data = h.snapshot(workspace)
    data['organisation']['week_start'] = 0
    original = deepcopy(data)
    check = evaluate(data)
    assert data == original
    [quality] = allocation_quality_receipt(allocation_quality_limits(data), None, rounds=check['allocation_rounds'])
    assert quality['metric'] == 'distinct_trainees' and quality['decision'] == 'over_limit'
    assert quality['worst_deficit'] == 1
    row = quality['worst_row']
    assert (row['available'], row['filled']) == (2, 1)
    rules = allocation_order_rules(active_rules(data['policies'], context=data))
    shifts = {s['id']: s for s in data['shifts']}
    rows = trainee_place_rows(data, shifts, trainee_place_pairs(data, shifts), rules)
    [(_, available, filled)] = weighted_trainee_place_rows(data, shifts, rules, 'weighted')
    assert sum(row[-1] for row in rows) == filled
    assert available == 4 and filled == check['trainee_places'][0]['filled'] == 2


def ranked_duty(h, monkeypatch, *, lines=None, minimum=1):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, propose(h, 'allocation_order', lines or [order_line(0)], catalogue_version=2)['record'])
    return h.configure('assignment_types', {'name': 'Ranked cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': minimum}]}})['record']['id']


def measured_orders(data, source=None):
    original = deepcopy(data)
    check = evaluate(data, allocation_round_source=source)
    assert data == original
    # Evaluation omits the key when no round was measured.
    return allocation_quality_receipt(allocation_quality_limits(data), None, rounds=check.get('allocation_rounds', ()))


def test_ranked_duty_advisory_cover_target_holds_apply(h, monkeypatch):
    typ = ranked_duty(h, monkeypatch)
    h.cover_target(2)
    workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
    before = h.snapshot(workspace)
    [duty] = before['shifts']
    additions = [{'shift_id': duty['id'], 'participant': {'person_id': h.seed['people'][0],
                  'start': duty['start'], 'end': duty['end']}}]
    job = completed_proposal(h, workspace, additions)
    receipt = h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                        'reason': 'Check desired cover'}, revision=workspace['revision'])['reconciliation']
    [quality] = receipt['allocation_quality']
    assert quality['decision'] == 'over_limit' and quality['worst_deficit'] == 1
    assert quality['worst_row']['available'] == 2 and quality['worst_row']['filled'] == 1
    assert receipt['status'] == 'allocation_quality_held' and h.snapshot(workspace) == before


@pytest.mark.parametrize('relief,deficit', [('10:00', 0), ('10:01', 1)])
def test_ranked_duty_fixed_relief_counts_continuous_cover(h, monkeypatch, relief, deficit):
    from .test_participation_segments import at

    typ = ranked_duty(h, monkeypatch)
    workspace = h.shift(h.workspace(), typ=typ, people=h.seed['people'][:2])['workspace']
    data = h.snapshot(workspace)
    first, second = data['shifts'][0]['participants']
    first.update(fixed=True, end=at('10:00'))
    second.update(fixed=True, start=at(relief))
    [quality] = measured_orders(data)
    assert quality['worst_deficit'] == deficit
    assert (quality['worst_row']['available'], quality['worst_row']['filled']) == (1, 1 - deficit)


@pytest.mark.parametrize('occupied', [True, False])
def test_ranked_duty_shares_one_seat_across_ranks(h, monkeypatch, occupied):
    high, low = h.seed['people'][:2]
    lines = [order_line(0, who=person(high)), line(who=person(low), apply_max_deficit=0,
             numbers={'session_priority': {'value': 5, 'level': 'medium'}})]
    typ = ranked_duty(h, monkeypatch, lines=lines)
    workspace = h.shift(h.workspace(), typ=typ, people=[high] if occupied else [])['workspace']
    data = h.snapshot(workspace)
    receipts = measured_orders(data)
    by_rank = {r['worst_row']['rank']: r for r in receipts}
    assert by_rank[10]['worst_deficit'] == int(not occupied)
    assert by_rank[5]['decision'] == 'passed' and by_rank[5]['worst_deficit'] == 0
    assert sum(r['worst_row']['available'] for r in receipts) == 1
    if occupied:
        # A kept lower rank uses the only seat before any movable work.
        [occupant] = data['shifts'][0]['participants']
        occupant.update(person_id=low, fixed=True)
        rows = {r['worst_row']['rank']: r['worst_row'] for r in measured_orders(data)}
        assert rows[5]['available'] == rows[5]['filled'] == 1 and rows[10]['available'] == 0


@pytest.mark.parametrize('people,deficit', [(1, 0), (0, 1)])
def test_ranked_duty_counts_shared_service_group_once(h, monkeypatch, people, deficit):
    typ = ranked_duty(h, monkeypatch, minimum=0)
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group'},
             {'service_ids': h.seed['services'][:2]})
    workspace = h.shift(h.workspace(), typ=typ, people=[], service=0)['workspace']
    workspace = h.shift(workspace, typ=typ, people=h.seed['people'][:people], service=1)['workspace']
    [quality] = measured_orders(h.snapshot(workspace))
    assert quality['worst_deficit'] == deficit
    assert (quality['worst_row']['available'], quality['worst_row']['filled']) == (1, people)


def ranked_people(*ranks):
    return [line(who=person(pid), apply_max_deficit=0,
                 numbers={'session_priority': {'value': rank, 'level': 'medium'}})
            for pid, rank in ranks]


def rank_counts(receipts):
    rows = [receipt['worst_row'] for receipt in receipts]
    assert all(rows), receipts
    return {row['rank']: (row['available'], row['filled']) for row in rows}


@pytest.mark.parametrize('kept', [False, True])
def test_round_protection_uses_the_original_roster_in_review_and_apply(h, monkeypatch, kept):
    from apps.worker.main import recover_checkpoint_candidate

    high, low = h.seed['people'][:2]
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((high, 10), (low, 5)))
    workspace = h.shift(h.workspace(), typ=typ, people=[low] if kept else [])['workspace']
    workspace = h.shift(workspace, '2026-10-04T14:00:00+02:00', '2026-10-04T18:00:00+02:00',
                        typ=typ, people=[])['workspace']
    before = h.snapshot(workspace)
    first, second = sorted(before['shifts'], key=lambda s: s['start'])
    options = ({'generation_options': {'mode': 'fill_gaps'}} if kept else
               {'generation_scope': scope('person_ids', high, low), 'generation_options': {'mode': 'rebalance'}})
    additions = [{'shift_id': s['id'], 'participant': {'person_id': pid, 'start': s['start'], 'end': s['end']}}
                 for s, pid in [(first, low), (second, high)] if not s['participants']]
    job = completed_proposal(h, workspace, additions, **options)
    review = recover_checkpoint_candidate({**before, **options}, {'checkpointed': True, 'additions': additions})
    expected = {10: (1, 1), 5: (1, 1)} if kept else {10: (2, 1), 5: (0, 0)}
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                      'addition_indexes': [0], 'reason': 'Check retained cover'}, revision=workspace['revision'])
    receipt = reply['reconciliation']
    assert rank_counts(review['allocation_quality']) == expected
    assert rank_counts(receipt['allocation_quality']) == (expected if kept else {10: (2, 0), 5: (0, 0)})
    assert receipt['status'] == ('applied' if kept else 'allocation_quality_held')
    if not kept:
        assert h.snapshot(workspace) == before


@pytest.mark.parametrize('distinct', [False, True])
def test_round_joint_capabilities_keep_each_clause_eligible(h, monkeypatch, distinct):
    first, shared, last = h.seed['people']
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((first, 10), (shared, 5), (last, 9)))
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[first, shared] if distinct else [shared])['workspace'])
    [duty] = data['shifts']
    [requirement] = duty['type_snapshot']['definition']['requirements']
    left, right = h.seed['capability'], h.seed['supervisor_capability']
    requirement.update(maximum=2 if distinct else 1, distinct_capability_seats=distinct,
                       capabilities=[{'capability_id': cap, 'minimum': 1} for cap in (left, right)])
    # Only the middle rank can cover both clauses. For distinct seats the last rank has only the first skill.
    data['grants'] = [{**data['grants'][0], 'person_id': pid, 'capability_id': cap, 'service_id': None}
                      for pid, cap in [(first, left), (shared, left), (shared, right), (last, left if distinct else right)]]
    assert evaluate(data)['valid']
    expected = {10: (int(distinct), int(distinct)), 9: (0, 0), 5: (1, 1)}
    assert rank_counts(measured_orders(data)) == expected
    requirement['capabilities'].reverse()
    assert rank_counts(measured_orders(data)) == expected
    if not distinct:
        # A partial search is not evidence that a rank has no available seat.
        monkeypatch.setattr('packages.domain.fill_priority.ROUND_CREDIT_WORK', 0)
        checked = evaluate(data)
        assert 'allocation_rounds' not in checked
        receipts = allocation_quality_receipt(allocation_quality_limits(data), checked.get('quota_report'))
        assert len(receipts) == 3 and {r['decision'] for r in receipts} == {'missing_measurement'}


def test_round_joint_cover_credits_present_equal_ranks_within_capacity(h, monkeypatch):
    first, shared, last = h.seed['people']
    typ = ranked_duty(h, monkeypatch)
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[first, last])['workspace'])
    [duty] = data['shifts']
    for participant in duty['participants']:
        participant['fixed'] = False
    [requirement] = duty['type_snapshot']['definition']['requirements']
    left, right = h.seed['capability'], h.seed['supervisor_capability']
    requirement.update(maximum=2, capabilities=[{'capability_id': cap, 'minimum': 1} for cap in (left, right)])
    data['grants'] = [{**data['grants'][0], 'person_id': pid, 'capability_id': cap, 'service_id': None}
                      for pid, cap in [(first, left), (shared, left), (shared, right), (last, right)]]
    assert evaluate(data)['valid']
    [quality] = measured_orders(data)
    assert quality['decision'] == 'passed' and quality['worst_deficit'] == 0
    assert rank_counts([quality]) == {10: (2, 2)}

    # Equal-rank attendance cannot displace a higher-ranked shared opportunity.
    ranked = deepcopy(data)
    order = next(p for p in ranked['policies'] if p['id'] == quality['policy_id'])
    order['definition']['rule']['lines'] = ranked_people((first, 10), (shared, 20), (last, 5))
    assert rank_counts(measured_orders(ranked)) == {20: (1, 0), 10: (0, 0), 5: (0, 0)}

    # With one seat, the absent person who can meet both minima is the only feasible choice.
    requirement['maximum'] = 1
    duty['participants'] = [p for p in duty['participants'] if p['person_id'] == first]
    assert rank_counts(measured_orders(data)) == {10: (1, 0)}


def test_round_companion_needs_a_named_trainee(h, monkeypatch):
    from .test_manual_supervision_staffing import clone_person
    from .test_participation_segments import at

    trainee, supervisor, _ = h.seed['people']
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    approve(h, propose(h, 'allocation_order', [order_line(0)], catalogue_version=2)['record'])
    rank = h.seed['trainee_category']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank,
              'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Companion duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0}], 'supervision': {'trainee_category_ids': [rank],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2}}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'companion_count': 'supervisor',
              'when_conditions': {'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]}},
             {'assignment_type_id': typ})
    people = [{'person_id': supervisor, 'start': at('08:00'), 'end': at('12:00'), 'participation': 'supervisor'},
              {'person_id': trainee, 'start': at('08:00'), 'end': at('12:00'), 'participation': 'trainee',
               'supervisor_person_id': supervisor}]
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=people)['workspace'])
    [duty] = data['shifts']
    [learner] = [p for p in duty['participants'] if p['person_id'] == trainee]
    assert rank_counts(measured_orders(data)) == {10: (1, 1)}
    learner['supervisor_person_id'] = None
    assert rank_counts(measured_orders(data)) == {10: (1, 0)}
    duty['participants'].remove(learner)
    assert rank_counts(measured_orders(data)) == {10: (1, 0)}

    learner['supervisor_person_id'] = supervisor
    duty['participants'].append(learner)
    other = clone_person(data, supervisor, 'Second supervisor')
    second = clone_person(data, trainee, 'Second trainee')
    [staff, learner] = duty['participants']
    extra = {**learner, 'id': second, 'person_id': second}
    duty['participants'].extend([{**staff, 'id': other, 'person_id': other}, extra])
    # Two trainees paired to the first supervisor leave the second supervisor's seat open.
    assert rank_counts(measured_orders(data)) == {10: (2, 1)}
    extra['supervisor_person_id'] = other
    assert rank_counts(measured_orders(data)) == {10: (2, 2)}


def test_round_pooled_cover_aligns_peer_relief(h, monkeypatch):
    from .test_participation_segments import at

    typ = ranked_duty(h, monkeypatch, minimum=0)
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group'},
             {'service_ids': h.seed['services'][:2]})
    workspace = h.shift(h.workspace(), typ=typ, people=[], service=0)['workspace']
    workspace = h.shift(workspace, typ=typ, people=h.seed['people'][:2], service=1)['workspace']
    original = h.snapshot(workspace)
    for relief, filled in [('10:00', 1), ('10:01', 0)]:
        data = deepcopy(original)
        anchor, peer = sorted(data['shifts'], key=lambda s: len(s['participants']))
        data['generation_session_ids'] = [anchor['id']]
        first, second = peer['participants']
        first['end'], second['start'] = at('10:00'), at(relief)
        assert rank_counts(measured_orders(data)) == {10: (1, filled)}

        # The same coverage recorded as shorter duties, both sorting before the long anchor.
        del data['generation_session_ids']
        anchor['id'] = 'long'
        data['shifts'] = [anchor, {**peer, 'id': 'first', 'end': first['end'], 'participants': [first]},
                          {**peer, 'id': 'last', 'start': second['start'], 'participants': [second]}]
        data['focus_ids'] = [s['id'] for s in data['shifts']]
        assert rank_counts(measured_orders(data)) == {10: (1, filled)}


def test_round_pooled_place_survives_a_selected_peer_joining_and_leaving(h, monkeypatch):
    from .test_participation_segments import at

    typ = ranked_duty(h, monkeypatch, minimum=0)
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group'},
             {'service_ids': h.seed['services'][:2]})
    workspace = h.shift(h.workspace(), typ=typ, people=[], service=0)['workspace']
    workspace = h.shift(workspace, at('09:00'), at('11:00'), typ=typ, people=[], service=1)['workspace']
    data = h.snapshot(workspace)
    _, short = sorted(data['shifts'], key=lambda s: s['start'])
    assert rank_counts(measured_orders(data)) == {10: (1, 0)}
    data['generation_session_ids'] = [short['id']]
    assert rank_counts(measured_orders(data)) == {10: (1, 0)}

    # The selected short duty is still one place. In full scope a duty extending
    # beyond its peer now needs its own place, even when their times overlap.
    later = {**short, 'id': 'later', 'start': at('12:00'), 'end': at('15:00')}
    data['shifts'].append(later)
    data['focus_ids'].append(later['id'])
    assert rank_counts(measured_orders(data)) == {10: (1, 0)}
    del data['generation_session_ids']
    assert rank_counts(measured_orders(data)) == {10: (2, 0)}
    later['start'] = at('11:30')
    assert rank_counts(measured_orders(data)) == {10: (2, 0)}


def pooled_round(h, monkeypatch):
    typ = ranked_duty(h, monkeypatch, lines=[order_line(1)], minimum=0)
    h.cover_target(1, {'service_ids': h.seed['services'][:2]}, settings={'aggregation': 'service_group'})
    return typ


def reviewed_apply(h, workspace, additions, **options):
    from apps.worker.main import recover_checkpoint_candidate

    before = h.snapshot(workspace)
    job = completed_proposal(h, workspace, additions, **options)
    with transaction(h.app.state.engine) as db:
        snapshot = db.get(m.Job, job['id']).input_snapshot
    review = recover_checkpoint_candidate(snapshot, {'checkpointed': True, 'additions': additions})
    reply = apply_population(h, workspace, job)
    receipt = reply['reconciliation']
    assert receipt['allocation_quality'] == review['allocation_quality']
    held = any(r['decision'] != 'passed' for r in receipt['allocation_quality'])
    assert receipt['status'] == ('allocation_quality_held' if held else 'applied')
    if held:
        assert reply['proposal_retained'] and receipt['addition_indexes'] == []
        assert h.snapshot(workspace) == before
    return receipt['allocation_quality']


def assert_round_apply(h, workspace, job, additions, expected, *, subset=False, removals=()):
    before = h.snapshot(workspace)
    payload = {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Check ranked opportunities'}
    if subset:
        payload['addition_indexes'] = list(range(len(additions) - 1))
    reply = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = reply['reconciliation']
    assert receipt['allocation_quality'] == expected
    if expected[0]['decision'] == 'over_limit':
        assert receipt['status'] == 'allocation_quality_held' and reply['proposal_retained']
        assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
        assert h.snapshot(workspace) == before
        with transaction(h.app.state.engine) as db:
            saved = db.get(m.Job, job['id'])
            assert saved.status == 'succeeded' and saved.result.get('applied') is None
            assert saved.result['additions'] == additions and saved.result['removals'] == list(removals)
    else:
        indexes = list(range(len(additions) - int(subset)))
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == indexes
        assert receipt['removal_indexes'] == list(range(len(removals)))
        after = h.snapshot(workspace)
        placed = {(s['id'], p['person_id']) for s in after['shifts'] for p in s['participants']}
        for i, row in enumerate(additions):
            assert ((row['shift_id'], row['participant']['person_id']) in placed) == (i in indexes)
        for row in removals:
            assert (row['shift_id'], row['person_id']) not in placed


@pytest.mark.parametrize('trainee', [False, True], ids=['ordinary', 'trainee'])
@pytest.mark.parametrize('subset', [False, True], ids=['full', 'subset'])
@pytest.mark.parametrize('op', ['any', 'none'])
def test_round_apply_uses_dated_launch_roles(h, monkeypatch, trainee, subset, op):
    from apps.worker.main import recover_checkpoint_candidate
    from packages.domain.generation_scope import population_allows
    from .test_participation_segments import at

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    ranked, supervisor, other = h.seed['people']
    # Both filters admit the ranked person on Monday. Only the positive filter admits them on Tuesday.
    binding = h.command('admin', 'role.grant', {
        'identity_id': h.seed['identities']['staff'], 'role': 'credentialer',
        'starts_on': '2026-10-05' if op == 'any' else '2026-10-06', 'ends_on': '2026-10-07',
        'reason': 'Synthetic dated scheduling role'})['record']
    population = scope('roles', 'credentialer')
    population['conditions']['conditions'][0]['op'] = op
    if trainee:
        settings = {'allocation_preference': {'trainee_place': 1, 'count': 'places'}}
        typ, _ = supervised_round(h, 0, lines=[order_line(0, who=person(ranked), settings=settings)])
    else:
        typ = ranked_duty(h, monkeypatch, lines=ranked_people((ranked, 10)), minimum=0)
        h.cover_target(1)
    workspace = h.workspace()
    for day in ('2026-10-05', '2026-10-06'):
        start, end = at('08:00', day), at('12:00', day)
        people = [{'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'}] if trainee else []
        workspace = h.shift(workspace, start, end, people=people, typ=typ)['workspace']
    first, second = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    additions = [addition(first, ranked)]
    if subset:
        additions.append(addition(second, ranked if op == 'any' else other))
    if trainee:
        for row in additions:
            row['participant'].update(participation='trainee', supervisor_person_id=supervisor)
    job = completed_proposal(h, workspace, additions, generation_scope=population)
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    assert population_allows(launch, first, ranked)
    assert population_allows(launch, second, ranked) == (op == 'any')
    review = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': additions})
    if subset:
        assert review['allocation_quality'][0]['decision'] == 'passed'
        assert rank_counts(review['allocation_quality']) == {10: (2, 2) if op == 'any' else (1, 1)}
        review = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': additions[:1]})
    expected = review['allocation_quality']
    [quality] = expected
    assert quality['metric'] == ('trainee_places' if trainee else 'allocation_places')
    assert rank_counts(expected) == {10: (2, 1) if op == 'any' else (1, 1)}
    assert (quality['decision'], quality['worst_deficit']) == (('over_limit', 1) if op == 'any' else ('passed', 0))
    # A later role change cannot redefine the launched population or grant Apply access.
    h.command('admin', 'role.revoke', {'reason': 'Synthetic role ended'}, binding['id'], binding['revision'])
    workspace = h.detail(workspace)['workspace']
    h.command('approver', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
              'reason': 'Check current permissions'}, revision=workspace['revision'], status=403)
    assert_round_apply(h, workspace, job, additions, expected, subset=subset)


@pytest.mark.parametrize('barrier,cut', [
    ('leave', 'none'), ('leave', 'launch'), ('leave', 'later'),
    ('available', 'none'), ('available', 'launch'), ('available', 'later'),
    ('restriction', 'launch'), ('qualification', 'launch'), ('later_leave', 'launch'),
])
def test_round_new_placement_needs_the_whole_duty(h, monkeypatch, barrier, cut):
    from datetime import date
    from apps.worker.main import recover_checkpoint_candidate
    from packages.domain.candidate_evidence import candidate_evidence
    from .test_participation_segments import at

    ranked, other, _ = h.seed['people']
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((ranked, 10)), minimum=0)
    h.cover_target(1)
    start, split, end = at('08:00'), at('10:00'), at('12:00')
    day = '2026-10-04'

    def partial_leave():
        h.command('coordinator', 'availability.record', {'person_id': ranked, 'kind': 'recorded_leave',
                  'start': split, 'end': end, 'private_reason': 'Synthetic partial absence'})

    if barrier == 'leave':
        partial_leave()
    elif barrier == 'restriction':
        h.policy({'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': '10:00', 'end_time': '12:00'},
                 {'person_id': ranked})
    elif barrier == 'qualification':
        day = '2026-10-06'
        start, split, end = at('22:00', '2026-10-05'), at('00:00', day), at('02:00', day)
        with transaction(h.app.state.engine, write=True) as db:
            db.scalar(select(m.Eligibility).where(m.Eligibility.person_id == ranked,
                      m.Eligibility.service_id == h.seed['services'][0])).starts_on = date.fromisoformat(day)
    workspace = h.shift(h.workspace(), start, end, typ=typ, people=[])['workspace']
    workspace = h.shift(workspace, at('14:00', day), at('18:00', day), typ=typ, people=[])['workspace']
    first, second = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])

    def add_context(w):
        return h.shift(w, split, end, location=1, typ=typ, people=[])['workspace']

    if cut == 'launch':
        workspace = add_context(workspace)
    additions = [addition(first, other), addition(second, ranked)]
    job = completed_proposal(h, workspace, additions, session_ids=[first['id'], second['id']],
                             generation_options={'mode': 'rebalance'})
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    reasons = {'leave': 'UNAVAILABLE', 'restriction': 'RESTRICTION', 'qualification': 'ELIGIBILITY_MISSING'}
    evidence = candidate_evidence(launch, ranked, first)
    assert {r['code'] for r in evidence['exclusions']} == ({reasons[barrier]} if barrier in reasons else set())
    review = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': additions})
    [quality] = review['allocation_quality']
    missed = barrier in {'available', 'later_leave'}
    assert rank_counts([quality]) == {10: (2, 1) if missed else (1, 1)}
    assert (quality['decision'], quality['worst_deficit']) == (('over_limit', 1) if missed else ('passed', 0))
    if cut == 'later':
        workspace = add_context(workspace)
    if barrier == 'later_leave':
        # The audience is frozen, but a new absence removes a previously possible placement at Apply.
        partial_leave()
        workspace = h.detail(workspace)['workspace']
        current = overlay(h.snapshot(workspace), {'additions': additions}, [0, 1], [])
        [quality] = measured_orders(current, source=launch)
        assert rank_counts([quality]) == {10: (1, 1)} and quality['decision'] == 'passed'
    assert_round_apply(h, workspace, job, additions, [quality])


def relief_ranks(high, low):
    # An unlimited higher rank must not hide a missed opportunity for the limited rank.
    return [line(who=person(high), numbers={'session_priority': {'value': 20, 'level': 'medium'}}),
            order_line(0, who=person(low))]


def check_booking_round(h, workspace, additions, selected, counts, *, extra=None, removals=(), later=None):
    from apps.worker.main import recover_checkpoint_candidate

    offered = additions + ([extra] if extra else [])
    job = completed_proposal(h, workspace, offered, removals, session_ids=selected,
                             generation_options={'mode': 'rebalance'})
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    proposal = {'checkpointed': True, 'additions': additions, 'removals': list(removals)}
    if extra:
        full = recover_checkpoint_candidate(launch, {**proposal, 'additions': offered})
        assert full['status'] == 'candidate_feasible', full['validation']['findings']
        assert full['allocation_quality']
    review = recover_checkpoint_candidate(launch, proposal)
    assert review['status'] == 'candidate_feasible', review['validation']['findings']
    [quality] = review['allocation_quality']
    if later:
        # At launch the higher rank is free. Only Apply sees the new reservation.
        assert rank_counts([quality]) == {10: (0, 0) if counts == (1, 0) else (2, 1)}
        workspace = later(workspace)
        current = overlay(h.snapshot(workspace), proposal, list(range(len(additions))), [])
        [quality] = measured_orders(current, source=launch)
    # Exercise the actual write or hold before comparing both receipts with the independent counts.
    assert_round_apply(h, workspace, job, offered, [quality], subset=bool(extra), removals=removals)
    assert rank_counts([quality]) == {10: counts}
    gap = counts[0] - counts[1]
    assert (quality['decision'], quality['worst_deficit']) == ('over_limit' if gap else 'passed', gap)


@pytest.mark.parametrize('kind,context,subset', [
    (kind, context, subset) for kind in ('early', 'whole', 'trainee')
    for context, subset in [('kept', False), ('kept', True), ('later', True), ('touching', False)]
] + [('early', mode, False) for mode in ('cancelled', 'movable', 'fixed')])
def test_round_other_booking_reserves_the_whole_duty(h, monkeypatch, kind, context, subset):
    from .test_participation_segments import at

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    high, low, other = h.seed['people']
    if kind == 'trainee':
        settings = {'allocation_preference': {'trainee_place': 1, 'count': 'places'}}
        typ, _ = supervised_round(h, 0, lines=[order_line(0, who=person(high), settings=settings)])
    else:
        lines = relief_ranks(high, low) if kind == 'early' else ranked_people((high, 10))
        approve(h, propose(h, 'allocation_order', lines, catalogue_version=2)['record'])
        requirement = {'minimum': 0, 'target': 1, 'to_minute': 120 if kind == 'early' else None}
        typ = h.configure('assignment_types', {'name': 'Ranked place', 'starts_on': '2020-01-01',
                          'definition': {'requirements': [requirement]}})['record']['id']

    workspace = h.workspace()
    for start, end in [('08:00', '12:00')] + ([] if kind == 'early' else [('14:00', '18:00')]):
        people = [{'person_id': low, 'start': at(start), 'end': at(end),
                   'participation': 'supervisor'}] if kind == 'trainee' else []
        workspace = h.shift(workspace, at(start), at(end), typ=typ, people=people)['workspace']
    duties = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    selected = [d['id'] for d in duties]

    def reserve(w):
        start, end = ('12:00', '14:00') if context == 'touching' else ('10:00', '12:00')
        participant = {'person_id': high, 'start': at(start), 'end': at(end), 'fixed': context == 'fixed'}
        return h.shift(w, at(start), at(end), people=[participant], location=1)['workspace']

    if context != 'later':
        workspace = reserve(workspace)
        [peer] = [d for d in h.snapshot(workspace)['shifts'] if d['id'] not in selected]
        if context == 'cancelled':
            workspace = h.command('coordinator', 'shift.action', {'workspace_id': workspace['id'],
                'shift_ids': [peer['id']], 'action': 'cancel', 'reason': 'Release the reservation'},
                revision=workspace['revision'])['workspace']
        if context in ('movable', 'fixed'):
            selected.append(peer['id'])
    blocked = context in ('kept', 'later', 'fixed')
    if kind == 'trainee':
        additions = [addition(duties[1], high)]
        extra = addition(duties[0], other)
        for row in [*additions, extra]:
            row['participant'].update(participation='trainee', supervisor_person_id=low)
    else:
        additions = [addition(duties[0], other)]
        if kind == 'whole':
            additions.append(addition(duties[1], high))
        extra = addition(duties[0], low)
    counts = (int(blocked), 0) if kind == 'early' else (1 if blocked else 2, 1)
    check_booking_round(h, workspace, additions, selected, counts, extra=extra if subset else None,
                        later=reserve if context == 'later' else None)
    if kind == 'trainee' and context != 'later':
        from packages.domain.conditions import active_rules
        from packages.domain.fill_priority import (allocation_order_rules, trainee_place_pairs, trainee_place_rows,
                                                   weighted_trainee_place_rows)

        # The scorer also builds opportunities directly, without an Apply launch snapshot.
        data = h.snapshot(workspace)
        data['generation_session_ids'] = selected
        shifts = {s['id']: s for s in data['shifts'] if s['id'] in selected}
        rules = allocation_order_rules(active_rules(data['policies'], context=data))
        rows = trainee_place_rows(data, shifts, trainee_place_pairs(data, shifts), rules)
        [(_, available, filled)] = weighted_trainee_place_rows(data, shifts, rules, 'weighted')
        assert sum(row[-1] for row in rows) == filled
        assert available == counts[0]


@pytest.mark.parametrize('trainee', [False, True], ids=['ordinary', 'trainee'])
@pytest.mark.parametrize('mode', ['fill_gaps', 'keep_existing', 'rebalance'])
@pytest.mark.parametrize('timing,subset', [('before', False), ('after', False), ('after', True), ('proposal', False)])
def test_round_booking_on_selected_peer(h, monkeypatch, trainee, mode, timing, subset):
    from apps.worker.main import recover_checkpoint_candidate
    from .test_participation_segments import at

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    high, low, other = h.seed['people']
    if trainee:
        settings = {'allocation_preference': {'trainee_place': 1, 'count': 'places'}}
        typ, _ = supervised_round(h, 0, lines=[order_line(0, who=person(high), settings=settings)])
    else:
        approve(h, propose(h, 'allocation_order', relief_ranks(high, low), catalogue_version=2)['record'])
        typ = h.configure('assignment_types', {'name': 'Early target', 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 0, 'target': 1, 'to_minute': 120}]}})['record']['id']
    peer_type = h.configure('assignment_types', {'name': 'Optional peer', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0}]}})['record']['id']
    workspace = h.workspace()
    for start, end in [('08:00', '12:00')] + ([('14:00', '18:00')] if trainee else []):
        people = [{'person_id': low, 'start': at(start), 'end': at(end),
                   'participation': 'supervisor'}] if trainee else []
        workspace = h.shift(workspace, at(start), at(end), typ=typ, people=people)['workspace']
    booking = {'person_id': high, 'start': at('10:00'), 'end': at('12:00'), 'fixed': False}
    workspace = h.shift(workspace, at('10:00'), at('12:00'), location=1, typ=peer_type,
                        people=[booking] if timing == 'before' else [])['workspace']
    first, peer, *later = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    if trainee:
        additions = [addition(later[0], high)]
        extra = addition(first, other)
        for row in [*additions, extra]:
            row['participant'].update(participation='trainee', supervisor_person_id=low)
    else:
        additions, extra = [addition(first, other)], addition(first, low)
    if timing == 'proposal':
        additions.append({'shift_id': peer['id'], 'participant': booking})
    offered = additions + ([extra] if subset else [])
    options = {'generation_options': {'mode': 'fill_gaps' if mode == 'fill_gaps' else 'rebalance'}}
    if mode == 'keep_existing':
        options['generation_scope'] = scope('person_ids', *h.seed['people'])
    job = completed_proposal(h, workspace, offered, **options)
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    proposal = {'checkpointed': True, 'additions': additions}
    review = recover_checkpoint_candidate(launch, proposal)
    assert review['status'] == 'candidate_feasible', review['validation']['findings']
    expected = review['allocation_quality']
    free, busy = ((2, 1), (1, 1)) if trainee else ((0, 0), (1, 0))
    protected = mode != 'rebalance' and timing != 'proposal'
    assert rank_counts(expected) == {10: busy if protected and timing == 'before' else free}
    if timing == 'after':
        fields = {key: peer[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end')}
        workspace = h.command('coordinator', 'shift.update', {**fields, 'workspace_id': workspace['id'],
            'shift_id': peer['id'], 'participants': [booking]}, revision=workspace['revision'])['workspace']
        current = h.snapshot(workspace)
        candidate = overlay(current, proposal, [0], [])
        expected = measured_orders({**candidate, '_round_launch': (launch, current, set())}, source=launch)
    assert_round_apply(h, workspace, job, offered, expected, subset=subset)
    assert rank_counts(expected) == {10: busy if protected else free}
    assert expected[0]['decision'] == ('over_limit' if protected != trainee else 'passed')


def single_trainee_round(h, monkeypatch, limited=True, *, count='places', minimum=1):
    from .test_participation_segments import at

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    trainee, first, second = h.seed['people']
    rule = order_line(0, who=person(trainee), settings={'allocation_preference': {'trainee_place': 1, 'count': count}})
    if not limited:
        del rule['apply_max_deficit']
    typ, _ = supervised_round(h, 0, lines=[rule], single_trainee=True, minimum=minimum)
    start, end = at('08:00'), at('12:00')
    supervisors = [{'person_id': pid, 'start': start, 'end': end, 'participation': 'supervisor', 'fixed': True}
                   for pid in (first, second)]
    seat = {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee',
            'supervisor_person_id': first, 'fixed': False}
    return typ, seat, supervisors


@pytest.mark.parametrize('subset', [False, True], ids=['full', 'subset'])
@pytest.mark.parametrize('case', ['keep_existing', 'fixed', 'rebalance_selected', 'fill_gaps', 'proposal'])
def test_round_named_trainee_pair_protection(h, monkeypatch, subset, case):
    from apps.worker.main import recover_checkpoint_candidate
    from .test_participation_segments import at

    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    seat['fixed'] = case == 'fixed'
    people = [first, second] if case == 'proposal' else [first, seat]
    workspace = h.shift(h.workspace(), typ=typ, people=people)['workspace']
    if subset:
        workspace = h.shift(workspace, at('14:00'), at('16:00'), people=[second['person_id']])['workspace']
    duty, *later = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    placed = seat if case == 'proposal' else {**second, 'fixed': False}
    additions = [{'shift_id': duty['id'], 'participant': placed}]
    offered = additions + ([addition(later[0], first['person_id'])] if subset else [])
    protection = 'keep_existing' if case in ('keep_existing', 'proposal') else 'rebalance_selected'
    job = completed_proposal(h, workspace, offered, generation_scope=scope('person_ids', *h.seed['people'],
        protection=protection), generation_options={'mode': 'fill_gaps' if case == 'fill_gaps' else 'rebalance'})
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    review = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': additions})
    assert review['status'] == 'candidate_feasible', review['validation']['findings']
    expected = review['allocation_quality']
    assert_round_apply(h, workspace, job, offered, expected, subset=subset)
    immutable = case in ('keep_existing', 'fixed')
    assert rank_counts(expected) == {10: (1 if immutable else 2, 1)}
    assert expected[0]['decision'] == ('passed' if immutable else 'over_limit')


@pytest.mark.parametrize('limited', [False, True], ids=['unlimited', 'limited'])
@pytest.mark.parametrize('kept', [False, True], ids=['proposed', 'kept'])
def test_round_solver_trainee_objective_uses_launch_reservations(h, monkeypatch, limited, kept):
    from apps.worker.main import recover_checkpoint_candidate, review_allocation_quality
    from packages.domain.cp_sat import generate
    from packages.domain.score import schedule_score

    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited)
    h.policy({'kind': 'minimum_cover', 'minimum': 2}, {'service_ids': h.seed['services'][:1]})
    workspace = h.shift(h.workspace(), typ=typ, people=[first, seat] if kept else [first])['workspace']
    workspace = h.shift(workspace, typ=typ, people=[second], location=1, service=1)['workspace']
    launch = h.snapshot(workspace)
    launch['generation_options'] = {'mode': 'fill_gaps', 'allocation_order': 'weighted'}
    result = generate(launch, 10, deterministic=True, workers=1)
    assert result['status'] == 'candidate_feasible', result
    assert result['solver_status'] in ('OPTIMAL', 'FEASIBLE') and result['validation']['valid']
    assert not result['removals'] and len(result['additions']) == int(not kept)
    if not kept:
        placed = result['additions'][0]['participant']
        assert (placed['person_id'], placed['supervisor_person_id']) == (seat['person_id'], first['person_id'])
    review = review_allocation_quality(launch, result)
    checkpoint = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': result['additions']})
    assert checkpoint['status'] == 'candidate_feasible'
    assert checkpoint.get('allocation_quality') == review.get('allocation_quality')
    if limited:
        assert rank_counts(review['allocation_quality']) == {10: (1 if kept else 2, 1)}
        assert review['allocation_quality'][0]['decision'] == ('passed' if kept else 'over_limit')
    else:
        assert 'allocation_quality' not in review
    saved = overlay(launch, result, range(len(result['additions'])), [])
    assert schedule_score(saved, evaluate(saved))['components']['preferences']['value'] == 1
    expected = 1 if kept else 0.5
    assert result['compiled_component_values']['preferences'] == pytest.approx(expected, abs=0.0001)
    assert result['objective_components']['preferences']['value'] == pytest.approx(expected, abs=0.0001)


@pytest.mark.parametrize('limited,booking,subset', [
    (limited, booking, subset) for limited in ('incumbent', 'relief')
    for booking, subset in [('movable', False), ('movable', True), ('fixed', False), ('contiguous', False)]
] + [('relief', 'removed', False), ('relief', 'removed', True), ('relief', 'filled', False)])
def test_round_break_needs_real_relief(h, monkeypatch, limited, booking, subset):
    from .test_participation_segments import person as segmented

    high, low, other = h.seed['people']
    lines = relief_ranks(high, low) if limited == 'relief' else ranked_people((high, 10))
    typ = ranked_duty(h, monkeypatch, lines=lines)
    incumbent = segmented(high, fixed=booking == 'fixed')
    if booking == 'contiguous':
        incumbent['segments'] = []
    workspace = h.shift(h.workspace(), typ=typ, people=[incumbent])['workspace']
    [duty] = h.snapshot(workspace)['shifts']
    [seat] = duty['participants']
    removals = [{'shift_id': duty['id'], 'assignment_id': seat['id'],
                 'person_id': high}] if booking == 'removed' else []
    additions = [addition(duty, low if booking == 'filled' else other)]
    counts = (1, 1) if limited == 'incumbent' else (int(booking != 'contiguous'), int(booking == 'filled'))
    check_booking_round(h, workspace, additions, [duty['id']], counts, removals=removals,
                        extra=addition(duty, low) if subset else None)


def joint_search(h, monkeypatch):
    # A redundant per-duty target gives every assignment a second demand. Keep
    # both demands so these cases still exercise the joint search.
    monkeypatch.setattr('packages.domain.fill_priority._equivalent_demands', list)
    h.cover_target(1)


def addition(duty, pid):
    return {'shift_id': duty['id'], 'participant': {
        'person_id': pid, 'start': duty['start'], 'end': duty['end']}}


def test_round_pooled_chain_counts_each_extending_duty_in_review_and_apply(h, monkeypatch):
    from .test_participation_segments import at

    typ = pooled_round(h, monkeypatch)
    workspace = h.workspace()
    for service, start, end in [(0, '08:00', '12:00'), (1, '11:30', '15:30'), (0, '15:00', '19:00')]:
        workspace = h.shift(workspace, at(start), at(end), typ=typ, people=[], service=service)['workspace']
    data = h.snapshot(workspace)
    first, middle, last = sorted(data['shifts'], key=lambda s: s['start'])
    [empty] = measured_orders(data)
    assert empty['decision'] == 'over_limit' and empty['worst_deficit'] == 3
    assert rank_counts([empty]) == {10: (3, 0)}
    [partial] = measured_orders({**data, 'generation_session_ids': [middle['id'], last['id']]})
    assert partial['decision'] == 'over_limit' and partial['worst_deficit'] == 2
    [quality] = reviewed_apply(h, workspace, [addition(first, h.seed['people'][0])])
    assert quality['decision'] == 'over_limit' and quality['worst_deficit'] == 2
    assert rank_counts([quality]) == {10: (3, 1)}


@pytest.mark.parametrize('context', [True, False], ids=['context', 'nested'])
def test_round_overlapping_pools_at_scale_and_exhausted_measurement(monkeypatch, context):
    from packages.domain.rule_catalogue_migration import who_where
    from .test_participation_segments import at
    from .test_rule_catalogue_guard import catalogue
    from .test_schedule_score_scale import department

    data = department()
    assert len(data['people']) == 150
    order = catalogue('allocation_order', order_line(0))
    order['definition']['rule']['catalogue_version'] = 2
    _, where = who_where({'service_ids': list(data['services'])[:3]})
    cover = catalogue('people_per_session', line(where=where, numbers={'target': {'value': 1, 'level': 'medium'}}),
                      settings={'minimum_cover': {'aggregation': 'service_group'}})
    data.update(policies=[order, cover], availability=[], shifts=data['shifts'][:3])
    for policy in data['policies']:
        policy['department_id'] = data['workspace']['department_id']
    earlier, later, relief = data['shifts']
    room = data['locations'][earlier['location_id']]
    later['location_id'] = 'second'
    data['locations']['second'] = {**room, 'id': 'second'}
    # Two places with a common relief option require joint search. Only
    # the overlap competes, and the relief cannot fill both places.
    spans = [('08:00', '12:00', '08:00', '11:30'), ('11:30', '15:30', '12:00', '15:30'),
             ('11:30', '12:00', '11:30', '12:00')]
    for duty, (start, end, on, off) in zip(data['shifts'], spans):
        participant = {**duty['participants'][0], 'start': at(on), 'end': at(off), 'overtime': False, 'fixed': True}
        duty.update(start=at(start), end=at(end), participants=[participant], locked=False)
        duty['type_snapshot']['definition']['requirements'] = []
    if context:
        relief.update(start=at('11:00'), end=at('12:30'))
        relief['participants'][0].update(start=relief['start'], end=relief['end'])
    for earlier['id'], later['id'] in [('a', 'z'), ('z', 'a')]:
        data['shifts'].reverse()
        data['focus_ids'] = [s['id'] for s in data['shifts']]
        data['generation_session_ids'] = [s['id'] for s in data['shifts'] if not context or s is not relief]
        [quality] = measured_orders(data)
        assert quality['decision'] == 'over_limit' and rank_counts([quality]) == {10: (1, 0)}
        assert quality['worst_row']['location_id'] == later['location_id']
    monkeypatch.setattr('packages.domain.fill_priority.ROUND_CREDIT_WORK', 1)
    [missing] = allocation_quality_receipt(allocation_quality_limits(data), None,
                                           rounds=evaluate(data).get('allocation_rounds', ()))
    assert missing['decision'] == 'missing_measurement' and missing['worst_row'] is None


@pytest.mark.parametrize('context', [True, False], ids=['context', 'nested'])
def test_round_shared_relief_goes_to_the_earlier_place_in_review_and_apply(h, monkeypatch, context):
    from apps.worker.main import recover_checkpoint_candidate
    from .test_participation_segments import at

    typ = pooled_round(h, monkeypatch)
    left, right, relief = h.seed['people']
    workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
    workspace = h.shift(workspace, at('11:30'), at('15:30'), typ=typ, service=1, location=1, people=[])['workspace']
    start, end = ('11:00', '12:30') if context else ('11:30', '12:00')
    workspace = h.shift(workspace, at('08:00'), at(start), typ=typ, people=[left])['workspace']
    workspace = h.shift(workspace, at(start), at(end), typ=typ, people=[relief])['workspace']
    workspace = h.shift(workspace, at(end), at('15:30'), typ=typ, service=1, location=1, people=[right])['workspace']
    # The later location is already at its limit. Apply must hold if relief
    # covers the earlier place, and must never count that person twice.
    workspace = h.shift(workspace, at('16:00'), at('17:00'), typ=typ, location=1, people=[])['workspace']
    workspace = h.shift(workspace, at('18:00'), at('19:00'), typ=typ, people=[])['workspace']
    data = h.snapshot(workspace)
    earlier, later, gap, extra = sorted((s for s in data['shifts'] if not s['participants']), key=lambda s: s['start'])
    cover = next(s for s in data['shifts'] if any(p['person_id'] == relief for p in s['participants']))
    options = {'generation_options': {'mode': 'fill_gaps'}}
    selected = [s['id'] for s in data['shifts'] if not context or s is not cover]
    [result] = reviewed_apply(h, workspace, [addition(extra, left)], session_ids=selected, **options)
    assert result['decision'] == 'over_limit' and result['worst_deficit'] == 2
    assert result['worst_row']['location_id'] == later['location_id']
    assert rank_counts([result]) == {10: (2, 0)}
    [split] = reviewed_apply(h, workspace, [addition(gap, left)], session_ids=selected[::-1], **options)
    assert split['decision'] == 'passed' and split['worst_deficit'] == 1

    data.update(options)
    for earlier['id'], later['id'] in [('a', 'z'), ('z', 'a')]:
        for duties in (data['shifts'], data['shifts'][::-1]):
            ids = [s['id'] for s in duties]
            selection = [s['id'] for s in duties if not context or s is not cover]
            view = {**data, 'shifts': duties, 'focus_ids': ids, 'generation_session_ids': selection}
            for duty, expected in [(extra, result), (gap, split)]:
                proposal = {'checkpointed': True, 'additions': [addition(duty, left)]}
                assert recover_checkpoint_candidate(view, proposal)['allocation_quality'] == [expected]


def test_round_concurrent_rank_tie_prefers_the_earlier_duty(h, monkeypatch):
    from .test_participation_segments import at

    high = h.seed['people'][0]
    typ = ranked_duty(h, monkeypatch, lines=[order_line(0, who=person(high))])
    workspace = h.shift(h.workspace(), typ=typ, people=[high])['workspace']
    workspace = h.shift(workspace, at('11:30'), at('15:30'), typ=typ, location=1, people=[])['workspace']
    data = h.snapshot(workspace)
    earlier, later = sorted(data['shifts'], key=lambda s: s['start'])
    [participant] = earlier['participants']
    participant['end'] = at('11:30')
    later['participants'] = [{**participant, 'id': 'second', 'start': at('12:00'), 'end': later['end']}]
    for earlier['id'], later['id'] in [('a', 'z'), ('z', 'a')]:
        for duties in (data['shifts'], data['shifts'][::-1]):
            [quality] = measured_orders({**data, 'shifts': duties, 'focus_ids': [s['id'] for s in duties]})
            assert quality['worst_deficit'] == 1
            assert quality['worst_row']['location_id'] == earlier['location_id']


@pytest.mark.parametrize('fixed', [False, True])
def test_round_concurrent_places_respect_one_assignment_per_person(h, monkeypatch, fixed):
    high, low = h.seed['people'][:2]
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((high, 20), (low, 10)))
    workspace = h.shift(h.workspace(), typ=typ, people=[high] if fixed else [])['workspace']
    workspace = h.shift(workspace, typ=typ, people=[], service=1)['workspace']
    data = h.snapshot(workspace)
    first, second = sorted(data['shifts'], key=lambda s: s['service_ids'] != h.seed['services'][:1])
    additions = [addition(second, low)]
    if not fixed:
        additions.append(addition(first, high))
    receipts = reviewed_apply(h, workspace, additions, generation_options={'mode': 'fill_gaps' if fixed else 'rebalance'})
    assert rank_counts(receipts) == {20: (1, 1), 10: (1, 1)}
    assert {r['decision'] for r in receipts} == {'passed'}


def test_round_fixed_context_reserves_time_even_with_no_ranked_demand(h, monkeypatch):
    from .test_participation_segments import at

    high, low = h.seed['people'][:2]
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((high, 20), (low, 10)))
    workspace = h.shift(h.workspace(), at('07:00'), at('13:00'), typ=typ, people=[high])['workspace']
    workspace = h.shift(workspace, typ=typ, people=[low], service=1)['workspace']
    data = h.snapshot(workspace)
    earlier, later = sorted(data['shifts'], key=lambda s: s['start'])
    data['generation_session_ids'] = [later['id']]
    earlier['type_snapshot']['definition']['requirements'][0]['minimum'] = 0
    assert rank_counts(measured_orders(data)) == {20: (0, 0), 10: (1, 1)}
    data['focus_ids'] = [later['id']]
    assert rank_counts(measured_orders(data)) == {20: (0, 0), 10: (1, 1)}


def test_round_concurrent_places_at_scale_and_exhausted_measurement(monkeypatch):
    assert_concurrent_places_at_scale(monkeypatch, {10: (1, 1)})


def test_round_redundant_cover_target_at_scale_keeps_the_polynomial_matcher(monkeypatch):
    # A per-duty advisory target equal to the duty minimum adds a second
    # demand on every assignment. Under the same budget it must not hide
    # the ordinary measurement of 20 duties x 150 interchangeable people.
    assert_concurrent_places_at_scale(monkeypatch, {10: (20, 20)}, everyone=True, target=True)


def assert_concurrent_places_at_scale(monkeypatch, expected, *, everyone=False, target=False):
    from .test_rule_catalogue_guard import catalogue
    from .test_schedule_score_scale import department

    data = department()
    assert len(data['people']) == 150
    high, *others = data['people']
    policy = catalogue('allocation_order', order_line(0) if everyone else order_line(0, who=person(high)))
    policies = [policy]
    if target:
        policies.append(catalogue('people_per_session', line(numbers={'target': {'value': 1, 'level': 'medium'}})))
    for row in policies:
        row['department_id'] = data['workspace']['department_id']
    policy['definition']['rule']['catalogue_version'] = 2
    template = data['shifts'][0]
    data.update(policies=policies, availability=[], shifts=data['shifts'][:20])
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    for duty, pid in zip(data['shifts'], [high, *others]):
        participant = {**template['participants'][0], 'id': pid, 'person_id': pid, 'overtime': False}
        duty.update(start=template['start'], end=template['end'], participants=[participant], locked=False)
        requirement = duty['type_snapshot']['definition']['requirements'][0]
        requirement['minimum'] = 1
        if target:
            requirement['maximum'] = None
    [quality] = measured_orders(data)
    assert quality['decision'] == 'passed' and rank_counts([quality]) == expected
    monkeypatch.setattr('packages.domain.fill_priority.ROUND_CREDIT_WORK', 0)
    checked = evaluate(data)
    [missing] = allocation_quality_receipt(allocation_quality_limits(data), None,
                                           rounds=checked.get('allocation_rounds', ()))
    assert missing['decision'] == 'missing_measurement' and missing['worst_row'] is None


def test_round_shared_location_is_independent_of_ids_order_and_selection(h, monkeypatch):
    from .test_participation_segments import at

    typ = pooled_round(h, monkeypatch)
    workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
    workspace = h.shift(workspace, typ=typ, people=[], service=1, location=1)['workspace']
    workspace = h.shift(workspace, at('14:00'), at('18:00'), typ=typ, people=[])['workspace']
    data = h.snapshot(workspace)
    first, peer, later = sorted(data['shifts'], key=lambda s: (s['start'], s['location_id'] != h.seed['locations'][0]))
    [applied] = reviewed_apply(h, workspace, [addition(later, h.seed['people'][0])])
    assert applied['decision'] == 'passed' and applied['worst_row']['location_id'] is None
    for first['id'], peer['id'] in [('a', 'z'), ('z', 'a')]:
        data['shifts'].reverse()
        data['focus_ids'] = [s['id'] for s in data['shifts']]
        [shared] = measured_orders(data)
        assert shared['decision'] == 'passed' and shared['worst_deficit'] == 1
        assert shared['worst_row']['location_id'] is None
        assert rank_counts([shared]) == {10: (1, 0)}
        for chosen, deficit in [(first, 2), (peer, 1)]:
            selected = [chosen['id'], later['id']]
            [quality] = measured_orders({**data, 'generation_session_ids': selected})
            assert quality['worst_deficit'] == deficit
            assert quality['decision'] == ('passed' if deficit == 1 else 'over_limit')
            if deficit == 2:
                assert quality['worst_row']['location_id'] == first['location_id']


def test_round_pooled_week_uses_the_selected_duty_and_allows_context_cover(h, monkeypatch):
    from .test_participation_segments import at

    typ = pooled_round(h, monkeypatch)
    workspace = h.shift(h.workspace(), at('22:00'), at('02:00', '2026-10-05'), typ=typ)['workspace']
    workspace = h.shift(workspace, at('00:30', '2026-10-05'), at('01:30', '2026-10-05'),
                        typ=typ, people=[], service=1, location=1)['workspace']
    data = h.snapshot(workspace)
    data['organisation']['week_start'] = 0
    outer, inner = sorted(data['shifts'], key=lambda s: s['start'])
    [full] = measured_orders(data)
    assert full['worst_row']['week_start'] == '2026-09-28'
    assert rank_counts([full]) == {10: (1, 1)}
    data['generation_session_ids'] = [inner['id']]
    [selected] = measured_orders(data)
    row = selected['worst_row']
    assert (row['week_start'], row['location_id']) == ('2026-10-05', inner['location_id'])
    assert selected['decision'] == 'passed' and rank_counts([selected]) == {10: (1, 1)}

    # Extending into a new week creates a separate place there, even though
    # both starts fall on the same UTC day.
    del data['generation_session_ids']
    inner['end'] = at('04:00', '2026-10-05')
    [extended] = measured_orders(data)
    assert extended['worst_deficit'] == 1 and extended['decision'] == 'passed'
    assert extended['worst_row']['week_start'] == '2026-10-05'
    assert rank_counts([extended]) == {10: (1, 0)}


def test_round_deferred_rank_follows_unranked_people(h, monkeypatch):
    deferred, other, _ = h.seed['people']
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((deferred, -10)))
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[other])['workspace'])
    assert rank_counts(measured_orders(data)) == {-10: (0, 0)}
    [duty] = data['shifts']
    [requirement] = duty['type_snapshot']['definition']['requirements']
    requirement['minimum'] = 3
    assert rank_counts(measured_orders(data)) == {-10: (1, 0)}
    requirement['minimum'] = 1
    [occupant] = duty['participants']
    occupant.update(person_id=deferred, fixed=True)
    assert rank_counts(measured_orders(data)) == {-10: (1, 1)}


@pytest.mark.parametrize('joint', [False, True], ids=['flow', 'joint'])
def test_round_equal_windows_share_only_the_tied_credit(h, monkeypatch, joint):
    from apps.worker.main import recover_checkpoint_candidate
    from .test_participation_segments import at

    high, left, right = h.seed['people']
    typ = ranked_duty(h, monkeypatch, lines=[order_line(1, who=person(high))])
    if joint:
        joint_search(h, monkeypatch)
    workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
    workspace = h.shift(workspace, typ=typ, location=1, people=[])['workspace']
    workspace = h.shift(workspace, at('14:00'), at('18:00'), typ=typ, people=[])['workspace']
    data = h.snapshot(workspace)
    first, peer, later = sorted(data['shifts'], key=lambda s: (s['start'], s['location_id'] != h.seed['locations'][0]))

    def additions():
        return [addition(first, left), addition(peer, right), addition(later, left)]

    [applied] = reviewed_apply(h, workspace, additions())
    original = deepcopy(data)
    outcomes = set()
    for first['id'], peer['id'] in [('a', 'z'), ('z', 'a')]:
        locations = h.seed['locations'][:2]
        for first['location_id'], peer['location_id'] in (locations, locations[::-1]):
            later['location_id'] = first['location_id']
            for duties in (data['shifts'], data['shifts'][::-1]):
                view = {**data, 'shifts': duties, 'focus_ids': [s['id'] for s in duties]}
                proposal = {'checkpointed': True, 'additions': additions()}
                [quality] = recover_checkpoint_candidate(view, proposal)['allocation_quality']
                row = quality['worst_row']
                outcomes.add((quality['decision'], quality['worst_deficit'], row['location_id'], row['available'], row['filled']))
    assert outcomes == {('passed', 1, None, 1, 0)}
    assert applied == quality
    assert_independent_places(h, original, applied['policy_id'], joint, monkeypatch)


@pytest.mark.parametrize('joint', [False, True], ids=['single', 'joint'])
def test_round_equal_rank_different_lines_hold_without_attribution(h, monkeypatch, joint):
    from apps.worker.main import recover_checkpoint_candidate

    first, second, other = h.seed['people']
    lines = [order_line(0, who=person(first)), order_line(1, who=person(second))]
    typ = ranked_duty(h, monkeypatch, lines=lines)
    if joint:
        joint_search(h, monkeypatch)
    workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
    data = h.snapshot(workspace)
    [duty] = data['shifts']
    rows = reviewed_apply(h, workspace, [addition(duty, other)])
    order = next(p for p in data['policies'] if p['id'] == rows[0]['policy_id'])
    outcomes = set()
    for left, right in [(first, second), (second, first)]:
        for configured, pid in zip(order['definition']['rule']['lines'], (left, right)):
            configured['who'] = person(pid)
        for people in (data['people'], dict(reversed(data['people'].items()))):
            proposal = {'checkpointed': True, 'additions': [addition(duty, other)]}
            quality = recover_checkpoint_candidate({**data, 'people': people}, proposal)['allocation_quality']
            outcomes.add(tuple(sorted((r['apply_max_deficit'], r['decision'], r['worst_deficit']) for r in quality)))
    assert outcomes == {((0, 'missing_measurement', None), (1, 'missing_measurement', None))}
    assert rows == quality and all(r['worst_row'] is None for r in rows)
    if not joint:
        assert_competing_lines_survive_trimming(h, data, order)


def assert_independent_places(h, data, policy_id, joint, monkeypatch):
    first, second, other = h.seed['people']
    order = next(p for p in data['policies'] if p['id'] == policy_id)
    order['definition']['rule']['lines'] = [order_line(1)]
    # Both morning places have independent ranked supply. The later place
    # at the first location must still take that location over its limit.
    [quality] = measured_orders(data)
    assert quality['decision'] == 'over_limit' and rank_counts([quality]) == {10: (2, 0)}
    assert quality['worst_row']['location_id'] == h.seed['locations'][0]

    duties = sorted(data['shifts'], key=lambda s: s['start'])
    with monkeypatch.context() as patch:
        assert_round_budget({**data, 'generation_session_ids': [duties[0]['id'], duties[-1]['id']]}, joint, patch)

    lines = [order_line(0, who=person(first)), order_line(1, who=person(second))]
    order['definition']['rule']['lines'] = lines
    morning = duties[:2]
    for duties in (morning, morning[::-1]):
        view = {**data, 'shifts': duties, 'focus_ids': [s['id'] for s in duties]}
        # Either person could take either place. Each line gets exactly
        # one place, with no arbitrary choice between locations.
        receipts = measured_orders(view)
        assert sorted(r['decision'] for r in receipts) == ['over_limit', 'passed']
        assert all(r['worst_row']['location_id'] is None and r['worst_row']['available'] == 1 for r in receipts)

        single = {**view, 'generation_session_ids': [duties[0]['id']]}
        proposal = {'additions': [addition(duties[0], first), addition(duties[1], other)]}
        present = overlay(single, proposal, [0, 1], [])
        rows = {r['line_id']: r['worst_row'] for r in measured_orders(present)}
        assert rows[lines[0]['id']]['location_id'] == duties[0]['location_id']
        assert rows[lines[0]['id']]['available'] == rows[lines[0]['id']]['filled'] == 1
        assert rows[lines[1]['id']]['available'] == 0


def assert_round_budget(data, joint, monkeypatch):
    # One single demand has three incidences. With two overlapping
    # demands there are six incidences and two transitions over one
    # then two states, each with two residual cells.
    monkeypatch.setattr('packages.domain.fill_priority.ROUND_CREDIT_WORK', 12 if joint else 3)
    for sid in data['generation_session_ids']:
        assert rank_counts(measured_orders({**data, 'generation_session_ids': [sid]})) == {10: (1, 0)}
    [missing] = allocation_quality_receipt(allocation_quality_limits(data), None,
                                           rounds=evaluate(data).get('allocation_rounds', ()))
    assert missing['decision'] == 'missing_measurement' and missing['worst_row'] is None


def assert_competing_lines_survive_trimming(h, data, order):
    first, second, third = sorted(h.seed['people'])
    shared = person(first)
    shared['conditions'][0]['values'].append(second)
    order['definition']['rule']['lines'] = [order_line(0, who=shared), order_line(1, who=person(third))]
    [duty] = data['shifts']
    [requirement] = duty['type_snapshot']['definition']['requirements']
    cap = h.seed['capability']
    requirement['capabilities'] = [{'capability_id': cap, 'minimum': 1}]
    data['grants'] = [{**data['grants'][0], 'person_id': pid, 'capability_id': cap, 'service_id': None}
                      for pid in (first, second, third)]
    # The headcount and capability clauses need one person. The first
    # two candidates alone would hide the competing approved line.
    for distinct in (False, True):
        requirement['distinct_capability_seats'] = distinct
        for people in (data['people'], dict(reversed(data['people'].items()))):
            view = {**data, 'people': people}
            receipts = allocation_quality_receipt(allocation_quality_limits(view), None,
                                                  rounds=evaluate(view).get('allocation_rounds', ()))
            assert len(receipts) == 2
            assert all(r['decision'] == 'missing_measurement' for r in receipts)


@pytest.mark.parametrize('joint', [False, True], ids=['flow', 'joint'])
def test_round_proven_location_totals_survive_duty_ties(h, monkeypatch, joint):
    from .test_participation_segments import at

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    first, second, other = h.seed['people']
    who = person(first)
    who['conditions'][0]['values'].append(second)
    approve(h, propose(h, 'allocation_order', [order_line(2, who=who)], catalogue_version=2)['record'])
    for pid, service in [(first, 1), (second, 0)]:
        h.policy({'kind': 'restriction'}, {'person_id': pid, 'service_ids': [h.seed['services'][service]]})
    typ = h.configure('assignment_types', {'name': 'Local places', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 1}]}})['record']['id']
    if joint:
        joint_search(h, monkeypatch)
    workspace = h.workspace()
    for location in (0, 1, 0, 1):
        workspace = h.shift(workspace, typ=typ, people=[], service=location, location=location)['workspace']
    for start, end in [('13:00', '14:00'), ('15:00', '16:00')]:
        workspace = h.shift(workspace, at(start), at(end), typ=typ, people=[])['workspace']
    duties = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    [quality] = reviewed_apply(h, workspace, [addition(duties[-1], other)])
    assert quality['decision'] == 'over_limit' and quality['worst_deficit'] == 3
    assert rank_counts([quality]) == {10: (3, 0)}
    assert quality['worst_row']['location_id'] == h.seed['locations'][0]


def assert_missing_round(data):
    from apps.worker.main import recover_checkpoint_candidate

    [quality] = recover_checkpoint_candidate(data, {'checkpointed': True, 'additions': []})['allocation_quality']
    assert quality['decision'] == 'missing_measurement' and quality['worst_row'] is None


def test_round_overlapping_requirements_keep_two_places(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    high, left, right = h.seed['people']
    approve(h, propose(h, 'allocation_order', [order_line(2, who=person(high))], catalogue_version=2)['record'])
    workspace = h.workspace()
    for name, interval in [('Early', {'to_minute': 180}), ('Late', {'from_minute': 60})]:
        typ = h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 1, **interval}]}})['record']['id']
        workspace = h.shift(workspace, typ=typ, people=[])['workspace']
    data = h.snapshot(workspace)
    first, second = data['shifts']
    [quality] = reviewed_apply(h, workspace, [addition(first, left), addition(second, right)])
    assert quality['decision'] == 'passed' and rank_counts([quality]) == {10: (2, 0)}

    # Without the late-only interval, the tie could either continue the
    # early duty or open a second place. Neither total is proved.
    for duty in data['shifts']:
        for typ in (duty['type_snapshot'], data['types'][duty['assignment_type_id']]):
            [requirement] = typ['definition']['requirements']
            requirement['to_minute'] = 180
    assert_missing_round(data)


@pytest.mark.parametrize('reverse', [False, True])
def test_round_distinct_trainee_tie_holds_both_lines(h, monkeypatch, reverse):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    first, supervisor, second = h.seed['people']
    settings = {'allocation_preference': {'trainee_place': 1, 'count': 'distinct_trainees'}}
    lines = [order_line(i, who=person(pid), settings=settings) for i, pid in enumerate((first, second))]
    lines[0]['id'], lines[1]['id'] = sorted((row['id'] for row in lines), reverse=reverse)
    typ, _ = supervised_round(h, 0, lines=lines)
    workspace = h.shift(h.workspace(), typ=typ, people=[supervisor])['workspace']
    [duty] = h.snapshot(workspace)['shifts']
    additions = [addition(duty, pid) for pid in (first, second)]
    for row in additions:
        row['participant'].update(participation='trainee', supervisor_person_id=supervisor)
    receipts = reviewed_apply(h, workspace, additions)
    assert len(receipts) == 2
    assert all(r['decision'] == 'missing_measurement' and r['worst_row'] is None for r in receipts)


def test_round_only_selected_trainee_opportunities_count(h, monkeypatch):
    from .test_participation_segments import at

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    trainee, supervisor, _ = h.seed['people']
    typ, _ = supervised_round(h, 0)
    workspace = h.shift(h.workspace(), typ=typ, people=[supervisor])['workspace']
    workspace = h.shift(workspace, at('13:00'), at('16:00'), typ=typ, people=[supervisor])['workspace']
    data = h.snapshot(workspace)
    selected, context = sorted(data['shifts'], key=lambda s: s['start'])
    row = addition(selected, trainee)
    row['participant'].update(participation='trainee', supervisor_person_id=supervisor)
    [quality] = reviewed_apply(h, workspace, [row], session_ids=[selected['id']])
    assert quality['decision'] == 'passed' and rank_counts([quality]) == {10: (1, 1)}

    # The supervisor is still unavailable if booked on an unselected duty.
    data['generation_session_ids'] = [selected['id']]
    for item in (context, *context['participants']):
        item.update(start=selected['start'], end=selected['end'])
    assert_missing_round(data)


def test_round_locked_duty_cannot_offer_an_absent_candidate(h, monkeypatch):
    from .test_participation_segments import at

    high = h.seed['people'][0]
    typ = ranked_duty(h, monkeypatch, lines=[order_line(0, who=person(high))], minimum=0)
    h.cover_target(1)
    workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
    workspace = h.shift(workspace, at('14:00'), at('18:00'), typ=typ, people=[])['workspace']
    locked, editable = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    workspace = h.command('coordinator', 'shift.action', {'workspace_id': workspace['id'],
        'shift_ids': [locked['id']], 'action': 'lock', 'reason': 'Keep the open duty'},
        revision=workspace['revision'])['workspace']
    [quality] = reviewed_apply(h, workspace, [addition(editable, high)])
    assert quality['decision'] == 'passed' and rank_counts([quality]) == {10: (1, 1)}


def test_round_work_for_one_of_ninety_concurrent_groups(monkeypatch):
    from packages.domain import fill_priority
    from .test_rule_catalogue_guard import catalogue
    from .test_schedule_score_scale import department

    data = department()
    assert len(data['people']) == 150
    high = next(iter(data['people']))
    order = catalogue('allocation_order', order_line(0, who=person(high)))
    order['department_id'] = data['workspace']['department_id']
    order['definition']['rule']['catalogue_version'] = 2
    # Exercise just one five-duty group with its share of the monthly budget.
    groups = len(data['shifts']) // 5
    assert groups == 90
    duties = data['shifts'][:15:3]
    for duty in duties:
        duty.update(participants=[], locked=False)
        duty['type_snapshot']['definition']['requirements'][0]['minimum'] = 1
    data.update(policies=[order], availability=[], shifts=duties, focus_ids=[d['id'] for d in duties])
    monkeypatch.setattr(fill_priority, 'ROUND_CREDIT_WORK', fill_priority.ROUND_CREDIT_WORK // groups)
    [quality] = measured_orders(data)
    assert quality['decision'] == 'over_limit' and rank_counts([quality]) == {10: (1, 0)}


@pytest.mark.parametrize('joint', [False, True, 'cost_range'])
def test_round_staggered_windows_rank_covers_alike_in_both_matchers(monkeypatch, joint):
    from collections import Counter
    from datetime import timedelta
    from ortools.graph.python import min_cost_flow
    from packages.domain import fill_priority

    matching_costs = fill_priority._matching_costs
    used, statuses = [], []

    def costs(*args):
        used.append(None if joint is True else matching_costs(*args))
        if joint == 'cost_range':
            # One shared offset keeps every cover's order, as each cover
            # makes the same number of assignments, but leaves OR-Tools'
            # accepted cost range.
            used[-1] = {key: cost + 2 ** 58 for key, cost in used[-1].items()}
        return used[-1]

    class Recorded(min_cost_flow.SimpleMinCostFlow):
        def solve_max_flow_with_min_cost(self):
            statuses.append(super().solve_max_flow_with_min_cost())
            return statuses[-1]

    monkeypatch.setattr(min_cost_flow, 'SimpleMinCostFlow', Recorded)

    monkeypatch.setattr(fill_priority, '_matching_costs', costs)
    start = datetime.fromisoformat('2026-10-05T08:00:00+00:00')
    duties = [f'duty-{n}' for n in range(4)]
    windows = {sid: (start + timedelta(hours=n), start + timedelta(hours=6)) for n, sid in enumerate(duties)}
    # Each person holds one ranked line. Duties start an hour apart.
    eligible = {'high': (20, duties[:2]), 'low': (10, duties[::3]), 'mid': (5, duties[2:])}
    members = {sid: {pid: (rank, [{'id': f'line-{rank}'}]) for pid, (rank, where) in eligible.items()
                     if sid in where} for sid in duties}
    demands = [fill_priority._Demand((sid,), {(sid, pid) for pid in members[sid]}, set(), 1) for sid in duties]
    credits = fill_priority._joint_credits(
        demands, members, Counter(dict.fromkeys(duties, 1)), set(), windows,
        {(sid,): f'location-{n}' for n, sid in enumerate(duties)}, lambda units: True, lambda: None)
    assert used and (used[-1] is None) == (joint is True)
    # A rejected cost range falls back to the joint search.
    assert statuses == ([] if joint is True else
                        [Recorded.BAD_COST_RANGE] if joint else [Recorded.OPTIMAL] * len(statuses))
    assert statuses or joint is True
    # Both matchers give the highest rank the earliest place first.
    placed = {}
    for (lines, window, missing), row in credits.items():
        assert missing and row.least == row.most and row.total == 1
        [(rule_id, _, _)] = lines
        [anchor] = row.least
        placed[rule_id] = anchor[0], window == windows[anchor[0]]
    assert placed == {'line-20': ('duty-0', True), 'line-10': ('duty-3', True), 'line-5': ('duty-2', True)}


@pytest.mark.parametrize('count', ['places', 'distinct_trainees'])
@pytest.mark.parametrize('reverse', [False, True])
def test_round_equal_lines_for_the_same_trainee_hold_in_either_order(h, monkeypatch, count, reverse):
    from .test_participation_segments import at

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    trainee, supervisor, second = h.seed['people']
    settings = {'allocation_preference': {'trainee_place': 1, 'count': count}}
    both = person(trainee)
    both['conditions'][0]['values'].append(second)
    # The limited line also counts a filled trainee. Only rule order
    # could decide which line owns the open place for the shared trainee.
    lines = [order_line(0, who=both, settings=settings), order_line(5, who=person(trainee), settings=settings)]
    ids = sorted(row['id'] for row in lines)
    if reverse:
        lines.reverse()
    for row, ident in zip(lines, ids):
        row['id'] = ident
    typ, _ = supervised_round(h, 0, lines=lines)
    workspace = h.shift(h.workspace(), typ=typ, people=[supervisor])['workspace']
    workspace = h.shift(workspace, at('13:00'), at('16:00'), typ=typ, people=[supervisor])['workspace']
    filled, _ = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    row = addition(filled, second)
    row['participant'].update(participation='trainee', supervisor_person_id=supervisor)
    receipts = reviewed_apply(h, workspace, [row])
    assert receipts and all(r['decision'] == 'missing_measurement' and r['worst_row'] is None for r in receipts)


def test_trainee_places_offer_no_absent_trainee_on_a_published_base(h, monkeypatch):
    from packages.domain.conditions import active_rules
    from packages.domain.fill_priority import allocation_order_rules, trainee_place_opportunities

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    trainee, supervisor, _ = h.seed['people']
    typ, _ = supervised_round(h, 0)
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[
        {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'}])['workspace'])
    shifts = {shift['id']: shift for shift in data['shifts']}
    rules = allocation_order_rules(active_rules(data['policies'], context=dict(data)))
    assert rules

    def offered():
        return {pid for *_, members in trainee_place_opportunities(data, shifts, rules, rules) for pid in members}

    assert trainee in offered()
    # Like the solver, a publication-based workspace adds no one.
    data['workspace']['base_publication_id'] = '00000000-0000-4000-8000-000000000999'
    assert not offered()


def test_round_flow_cost_range_holds_no_filled_staggered_roster(monkeypatch):
    from datetime import timedelta
    from packages.contracts.schemas import TypeDefinition
    from .test_rule_catalogue_guard import catalogue
    from .test_schedule_score_scale import department

    data = department()
    template = data['shifts'][0]
    definition = TypeDefinition(requirements=[{'minimum': 1}]).model_dump(mode='json')
    # Five ranked people, with no leave or restrictions, start an hour apart.
    ranked = list(zip(list(data['people'])[41:46], (50, 40, 30, 20, 10)))
    order = catalogue('allocation_order', *ranked_people(*ranked))
    order['department_id'] = data['workspace']['department_id']
    order['definition']['rule']['catalogue_version'] = 2
    start = datetime.fromisoformat(template['start'])
    duties = []
    for n, (pid, _) in enumerate(ranked[:4]):
        duty = deepcopy(template)
        a, b = (value.isoformat() for value in (start + timedelta(hours=n), start + timedelta(hours=6)))
        duty.update(id=f'{template["id"][:-1]}{n}', start=a, end=b, locked=False, participants=[
            {'id': f'{pid[:-1]}{n}', 'person_id': pid, 'start': a, 'end': b, 'participation': 'staff',
             'overtime': False}])
        duty['type_snapshot']['definition'] = deepcopy(definition)
        duties.append(duty)
    kept = {pid for pid, _ in ranked}
    data.update(policies=[order], availability=[], shifts=duties, focus_ids=[d['id'] for d in duties],
                people={pid: data['people'][pid] for pid in kept},
                memberships=[row for row in data['memberships'] if row['person_id'] in kept],
                eligibilities=[row for row in data['eligibilities'] if row['person_id'] in kept])
    # Exact tie costs for these five people exceed what OR-Tools accepts.
    receipts = measured_orders(data)
    assert [r['decision'] for r in receipts] == ['passed'] * 5
    assert rank_counts(receipts) == {50: (1, 1), 40: (1, 1), 30: (1, 1), 20: (1, 1), 10: (0, 0)}


def later_duty(data, duty, people, ident='added-after-launch'):
    """The same duty one day later, created after the run was launched."""
    from datetime import timedelta

    def later(value):
        return (datetime.fromisoformat(value) + timedelta(days=1)).isoformat()

    copy = deepcopy(duty)
    copy.update(id=ident, start=later(duty['start']), end=later(duty['end']))
    copy['participants'] = [{**p, 'id': f'{ident}-{n}', 'start': later(p['start']), 'end': later(p['end'])}
                            for n, p in enumerate(people)]
    data['shifts'].append(copy)
    data['focus_ids'].append(ident)
    return copy


@pytest.mark.parametrize('explicit', [False, True], ids=['implicit', 'explicit'])
@pytest.mark.parametrize('trainee', [False, True], ids=['ordinary', 'trainee'])
@pytest.mark.parametrize('added', ['filled', 'empty'])
def test_round_selection_is_frozen_at_launch(h, monkeypatch, explicit, trainee, added):
    from apps.worker.main import recover_checkpoint_candidate

    # A Monday-only line has no round in a Sunday launch, so a filled duty added
    # later must not supply one. An empty added duty must not hold a full line.
    weekdays = {'weekdays': [0]} if added == 'filled' else {}
    if trainee:
        settings = {'allocation_preference': {'trainee_place': 1, 'count': 'places'}}
        typ, _ = supervised_round(h, 0, lines=[order_line(0, settings=settings, **weekdays)])
        learner, supervisor, _ = h.seed['people']
        start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
        people = [{'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'},
                  {'person_id': learner, 'start': start, 'end': end, 'participation': 'trainee',
                   'supervisor_person_id': supervisor}]
    else:
        typ = ranked_duty(h, monkeypatch, lines=[order_line(0, **weekdays)])
        people = h.seed['people'][:1]
    launch = h.snapshot(h.shift(h.workspace(), typ=typ, people=people)['workspace'])
    [sunday] = launch['shifts']
    if explicit:
        launch['generation_session_ids'] = [sunday['id']]
    current = deepcopy(launch)
    current.pop('generation_session_ids', None)
    later_duty(current, sunday, sunday['participants'] if added == 'filled' else
               [p for p in sunday['participants'] if p.get('participation') == 'supervisor'])
    # Without the launch, the added duty is a round of its own.
    [unfrozen] = measured_orders(current)
    assert unfrozen['decision'] == ('passed' if added == 'filled' else 'over_limit')
    [frozen] = measured_orders(current, source=launch)
    if added == 'filled':
        assert frozen['decision'] == 'missing_measurement' and frozen['worst_row'] is None
    else:
        assert frozen['decision'] == 'passed' and frozen['worst_deficit'] == 0
        assert (frozen['worst_row']['available'], frozen['worst_row']['filled']) == (1, 1)
    # The checkpoint review measures the same frozen selection.
    review = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': []})
    assert review['allocation_quality'] == [frozen]


@pytest.mark.parametrize('case', ['recurring', 'overtime'])
def test_round_new_candidates_need_the_recurring_pool_and_overtime_authority(h, monkeypatch, case):
    from apps.worker.main import recover_checkpoint_candidate
    from .test_overtime_extra_cover import extra_type

    outsider, usual, _ = h.seed['people']
    # The outsider ranks higher but cannot be placed on this duty.
    lines = ranked_people((outsider, 10), (usual, 5))
    typ = ranked_duty(h, monkeypatch, lines=lines, minimum=2)
    if case == 'overtime':
        typ = extra_type(h, 'gap')['id']
        h.policy({'kind': 'allocation_overtime'}, {'person_id': usual}, severity='advisory')
        workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
        [duty] = h.snapshot(workspace)['shifts']
        offered = addition(duty, usual)
        offered['participant']['overtime'] = True
        receipts = reviewed_apply(h, workspace, [offered])
        assert rank_counts(receipts) == {10: (0, 0), 5: (1, 1)}
        assert {r['decision'] for r in receipts} == {'passed'}
        return
    workspace = h.shift(h.workspace(), typ=typ, people=[usual])['workspace']
    data = h.snapshot(workspace)
    [duty] = data['shifts']
    assert rank_counts(measured_orders(data)) == {10: (1, 0), 5: (1, 1)}
    duty['series_snapshot'] = {'definition': {'usual_assignees_fixed': True, 'default_person_ids': [usual]}}
    receipts = measured_orders(data)
    assert rank_counts(receipts) == {10: (0, 0), 5: (1, 1)}
    assert {r['decision'] for r in receipts} == {'passed'}
    review = recover_checkpoint_candidate(data, {'checkpointed': True, 'additions': []})
    assert review['allocation_quality'] == receipts


@pytest.mark.parametrize('case, protection, authorized', [
    ('recurring', 'keep_existing', True), ('overtime', 'keep_existing', True),
    ('recurring', 'rebalance_selected', True), ('overtime', 'rebalance_selected', True),
    ('overtime', 'rebalance_selected', False),
], ids=['recurring', 'overtime', 'movable_recurring', 'movable_overtime', 'movable_unauthorized_overtime'])
def test_round_removed_launch_booking_stays_an_opportunity_in_review_and_apply(h, monkeypatch, case, protection,
                                                                               authorized):
    from apps.worker.main import recover_checkpoint_candidate
    from packages.domain.generation import kept_order_assignments
    from .test_overtime_extra_cover import extra_type

    outsider, usual, _ = h.seed['people']
    # Only the outsider's line is limited. A launch booking does not grant overtime authority.
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((outsider, 10)))
    if case == 'overtime':
        typ = extra_type(h, 'gap')['id']
        # Without authority the solver cannot place the movable outsider again on extra cover.
        h.policy({'kind': 'allocation_overtime'}, {} if authorized else {'person_id': usual}, severity='advisory')
    workspace = h.shift(h.workspace(), typ=typ, people=[outsider])['workspace']
    [duty] = h.snapshot(workspace)['shifts']
    if case == 'recurring':
        # The default pool excludes the outsider, who was booked by hand before launch.
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Shift, duty['id']).series_snapshot = {
                'definition': {'usual_assignees_fixed': True, 'default_person_ids': [usual]}}
    before = h.snapshot(workspace)
    [duty] = before['shifts']
    [booked] = duty['participants']
    offered = addition(duty, usual)
    offered['participant']['overtime'] = case == 'overtime'
    removals = [{'shift_id': duty['id'], 'assignment_id': booked['id'], 'person_id': outsider}]
    options = {'generation_scope': scope('person_ids', outsider, usual, protection=protection),
               'generation_options': {'mode': 'rebalance'}}
    job = completed_proposal(h, workspace, [offered], removals, **options)
    with transaction(h.app.state.engine) as db:
        snapshot = db.get(m.Job, job['id']).input_snapshot
    # Only keep_existing protects the launch booking; rebalance_selected leaves it movable.
    protected = protection == 'keep_existing'
    assert ((duty['id'], outsider) in kept_order_assignments(snapshot)) == protected
    review = recover_checkpoint_candidate(snapshot, {'checkpointed': True, 'additions': [offered], 'removals': removals})
    # An unauthorized outsider is a measured zero, not an opportunity.
    counts = {10: (1, 0)} if authorized else {10: (0, 0)}
    assert rank_counts(review['allocation_quality']) == counts
    if authorized:
        [measured] = review['allocation_quality']
        assert (measured['decision'], measured['worst_deficit'], measured['apply_max_deficit']) == ('over_limit', 1, 0)
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                      'addition_indexes': [0], 'removal_indexes': [0], 'reason': 'Check removed booking'},
                      revision=workspace['revision'], status=409 if protected else 200)
    if protected:
        # A fabricated removal of protected work is refused before reconciliation.
        assert reply['error']['code'] == 'PROTECTED_ASSIGNMENT'
        assert h.snapshot(workspace) == before
        with transaction(h.app.state.engine) as db:
            retained = db.get(m.Job, job['id'])
            assert retained.status == 'succeeded'
            assert retained.result['additions'] == [offered] and retained.result['removals'] == removals
        return
    receipt = reply['reconciliation']
    [quality] = receipt['allocation_quality']
    assert receipt['allocation_quality'] == review['allocation_quality']
    assert rank_counts([quality]) == counts
    if not authorized:
        assert (quality['decision'], quality['worst_deficit']) == ('passed', 0)
        assert receipt['status'] == 'applied'
        assert receipt['addition_indexes'] == receipt['removal_indexes'] == [0]
        [after] = h.snapshot(workspace)['shifts']
        assert [p['person_id'] for p in after['participants']] == [usual]
        return
    assert (quality['decision'], quality['worst_deficit'], quality['apply_max_deficit']) == ('over_limit', 1, 0)
    assert receipt['status'] == 'allocation_quality_held' and reply['proposal_retained']
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert h.snapshot(workspace) == before


@pytest.mark.parametrize('shortcut', [True, False], ids=['shortcut', 'joint'])
@pytest.mark.parametrize('distinct', [True, False])
def test_round_skill_seats_give_a_padding_rank_no_place(h, monkeypatch, distinct, shortcut):
    left_skill, right_skill, ranked = h.seed['people']
    typ = ranked_duty(h, monkeypatch, lines=ranked_people((ranked, 10)), minimum=2)
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[left_skill, right_skill])['workspace'])
    [duty] = data['shifts']
    for participant in duty['participants']:
        participant['fixed'] = False
    [requirement] = duty['type_snapshot']['definition']['requirements']
    left, right = h.seed['capability'], h.seed['supervisor_capability']
    requirement.update(maximum=3, distinct_capability_seats=distinct,
                       capabilities=[{'capability_id': cap, 'minimum': 1} for cap in (left, right)])
    data['grants'] = [{**data['grants'][0], 'person_id': pid, 'capability_id': cap, 'service_id': None}
                      for pid, cap in [(left_skill, left), (right_skill, right)]]
    assert evaluate(data)['valid']
    if not shortcut:
        monkeypatch.setattr('packages.domain.fill_priority._distinct_credits', lambda *args: None)
    # The two skill holders are the only minimal cover. A third person would
    # pad the duty, so the ranked line has no place to miss.
    [quality] = measured_orders(data)
    assert quality['decision'] == 'passed' and rank_counts([quality]) == {10: (0, 0)}

    # When the skills alone cannot meet the headcount, the ranked person does have a place.
    requirement['minimum'] = 3
    [quality] = measured_orders(data)
    assert quality['decision'] == 'over_limit' and rank_counts([quality]) == {10: (1, 0)}


@pytest.mark.parametrize('shared', [False, True], ids=['local', 'shared'])
def test_round_tied_local_rounds_name_a_location_and_shared_stays_shared(h, monkeypatch, shared):
    from .test_participation_segments import at

    if shared:
        typ = pooled_round(h, monkeypatch)
        later = {}
    else:
        typ = ranked_duty(h, monkeypatch)
        later = {'start': at('14:00'), 'end': at('18:00')}
    workspace = h.shift(h.workspace(), typ=typ, people=[])['workspace']
    workspace = h.shift(workspace, **later, typ=typ, people=[], service=1, location=1)['workspace']
    data = h.snapshot(workspace)
    first, second = data['shifts']
    for first['id'], second['id'] in [('a', 'z'), ('z', 'a')]:
        for first['location_id'], second['location_id'] in (h.seed['locations'][:2], h.seed['locations'][1::-1]):
            for duties in (data['shifts'], data['shifts'][::-1]):
                [quality] = measured_orders({**data, 'shifts': duties, 'focus_ids': [s['id'] for s in duties]})
                row = quality['worst_row']
                assert (quality['worst_deficit'], row['available'], row['filled']) == (1, 1, 0)
                # Each independent location misses one of one: name a real one, in any order.
                assert row['location_id'] == (None if shared else min(h.seed['locations'][:2]))


@pytest.mark.parametrize('subset', [False, True], ids=['full', 'subset'])
def test_round_promotion_keeps_usual_booking(h, monkeypatch, subset):
    from apps.api.services.jobs import recurring_lead_promotions
    from apps.worker.main import recover_checkpoint_candidate
    from .test_series_reconciliation import materialise, template
    from .test_team_lead import lead_type

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    high, low, other = h.seed['people']
    ranks = relief_ranks(high, low)
    for row in ranks:
        row['where'] = {'conditions': [{'field': 'location_ids', 'values': h.seed['locations'][:1]}]}
    approve(h, propose(h, 'allocation_order', ranks, catalogue_version=2)['record'])
    early = h.configure('assignment_types', {'name': 'Early target', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 1, 'to_minute': 120}]}})['record']['id']
    led = lead_type(h, requirements=[{'minimum': 1, 'maximum': 1}])
    series = template(h, assignment_type_id=led, location_id=h.seed['locations'][1], definition={
        'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'days': [{'weekday': 6, 'start_time': '10:00', 'end_time': '12:00'}],
        'service_ids': h.seed['services'][:1], 'default_person_ids': [high], 'usual_assignees_fixed': True})
    workspace = h.shift(materialise(h, series), typ=early, people=[])['workspace']
    duty, peer = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    [original] = peer['participants']
    promotion = {'shift_id': peer['id'], 'participant': {**original, 'team_lead': True}}
    removals = [{'shift_id': peer['id'], 'person_id': high, 'assignment_id': original['id']}]
    additions = [promotion] + ([addition(duty, other)] if subset else [])
    job = completed_proposal(h, workspace, additions, removals, generation_options={'mode': 'rebalance'},
        generation_scope=scope('person_ids', *h.seed['people'], protection='rebalance_selected'))
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    proposal = {'checkpointed': True, 'additions': [promotion], 'removals': removals}
    assert recurring_lead_promotions(launch, proposal) == {original['id']: (0, 0)}
    recovered = recover_checkpoint_candidate(launch, proposal)
    assert recovered['status'] == 'candidate_feasible', recovered['validation']['findings']
    expected = recovered['allocation_quality']
    assert rank_counts(expected) == {10: (1, 0)} and expected[0]['decision'] == 'over_limit'
    assert_round_apply(h, workspace, job, additions, expected, subset=subset, removals=removals)


def assert_round_preferences(result, value):
    assert result['status'] == 'candidate_feasible', result
    assert result['solver_status'] in ('OPTIMAL', 'FEASIBLE') and result['validation']['valid']
    assert result['objective_components']['preferences']['value'] == pytest.approx(value, abs=0.0001)
    assert result['compiled_component_values']['preferences'] == pytest.approx(value, abs=0.0001)


def require_paired_cover(h, typ, first):
    rank = h.configure('categories', {'name': 'Paired cover', 'starts_on': '2020-01-01'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': first['person_id'], 'category_id': rank,
              'starts_on': '2020-01-01'})
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'companion_count': 'supervisor',
              'when_conditions': {'conditions': [{'field': 'category_ids', 'values': [rank]}]}},
             {'assignment_type_id': typ})


@pytest.mark.parametrize('subset', [False, True], ids=['full', 'subset'])
def test_round_apply_solved_companion_pair(cp_sat_engine, monkeypatch, subset):
    from apps.worker.main import process_one, recover_checkpoint_candidate
    from packages.domain import solver_rules
    from .test_generation_population import create
    from .test_participation_segments import at

    h = cp_sat_engine
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    h.policy({'kind': 'minimum_cover', 'minimum': 3}, {'assignment_type_id': typ})
    require_paired_cover(h, typ, first)
    created = h.shift(h.workspace(), typ=typ, people=[first, seat])
    extra = h.shift(created['workspace'], at('14:00'), at('16:00'), people=[])
    workspace = extra['workspace']
    job = create(h, workspace, generation_options={'mode': 'fill_gaps'})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        result, launch = row.result, row.input_snapshot
    assert result['status'] == 'candidate_feasible' and not result['removals']
    assert result['solver_status'] in ('OPTIMAL', 'FEASIBLE')
    additions = result['additions']
    assert {a['shift_id'] for a in additions} == {created['shift_id'], extra['shift_id']}
    indexes = [i for i, a in enumerate(additions) if not subset or a['shift_id'] == created['shift_id']]
    recovered = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': [additions[i] for i in indexes]})
    expected = result['allocation_quality']
    assert rank_counts(expected) == {10: (1, 1)} and expected[0]['decision'] == 'passed'
    assert recovered['allocation_quality'] == expected
    payload = {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Review paired cover'}
    if subset:
        payload['addition_indexes'] = indexes
    with monkeypatch.context() as upgrade:
        upgrade.setattr(solver_rules, 'COMPILER_VERSION', 'different-compiler')
        before = h.snapshot(workspace)
        refused = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'], status=409)
        assert refused['error']['code'] == 'STALE_SCHEDULER'
        assert h.snapshot(workspace) == before
        with transaction(h.app.state.engine) as db:
            retained = db.get(m.Job, job['id'])
            assert retained.status == 'succeeded' and retained.result == result
    reply = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = reply['reconciliation']
    assert receipt['status'] == 'applied' and receipt['addition_indexes'] == indexes
    assert receipt['allocation_quality'] == expected and not receipt['removal_indexes']
    assert_check_current(h, reply['workspace'])
    duty, later = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
    assigned = {p['person_id']: p for p in duty['participants']}
    assert second['person_id'] in assigned
    assert assigned[seat['person_id']]['supervisor_person_id'] == first['person_id']
    assert bool(later['participants']) == (not subset)


@pytest.mark.parametrize('case', ['companion', 'weekly', 'plain', 'rebalance'])
def test_round_solver_recorded_pair(h, monkeypatch, case):
    from apps.worker.main import recover_checkpoint_candidate, review_allocation_quality
    from packages.domain.cp_sat import generate

    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    h.policy({'kind': 'minimum_cover', 'minimum': 3}, {'assignment_type_id': typ})
    if case in ('companion', 'rebalance'):
        require_paired_cover(h, typ, first)
    workspace = h.shift(h.workspace(), typ=typ, people=[first, seat])['workspace']
    launch = h.snapshot(workspace)
    if case == 'weekly':
        from .test_engine_workload_review import policy
        strict = line(who=person(seat['person_id']), numbers={'session_priority': {'value': 10, 'level': 'mandatory'}},
                      settings={'allocation_preference': {'strict_weekly_group': 1}})
        launch['policies'].append(policy(launch, {'kind': 'catalogue', 'id': 'allocation_order',
                                                  'catalogue_version': 2, 'lines': [strict]}))
    launch['generation_options'] = {'mode': 'rebalance' if case == 'rebalance' else 'fill_gaps',
                                    'allocation_order': 'weighted'}
    result = generate(launch, 10, deterministic=True, workers=1)
    assert result['status'] == 'candidate_feasible', result
    assert any(a['participant']['person_id'] == second['person_id'] for a in result['additions'])
    if case == 'weekly':
        assert result['validation']['weekly_rounds']['decision'] == 'proven'
    protected = case in ('companion', 'weekly')
    if protected:
        assert not result['removals']
    receipt = review_allocation_quality(launch, result)['allocation_quality']
    recovered = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': result['additions'],
                                                       'removals': result['removals']})
    assert recovered['status'] == 'candidate_feasible' and recovered['allocation_quality'] == receipt
    assert rank_counts(receipt) == {10: (1 if protected else 2, 1)}
    assert receipt[0]['decision'] == ('passed' if protected else 'over_limit')
    assert_round_preferences(result, 1 if protected else .5)


@pytest.mark.parametrize('limited', [False, True])
def test_round_solver_repairs_movable_overlap(h, monkeypatch, limited):
    from apps.worker.main import review_allocation_quality
    from packages.domain.cp_sat import generate
    from uuid import uuid4

    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited)
    workspace = h.shift(h.workspace(), typ=typ, people=[first, seat])['workspace']
    launch = h.snapshot(h.shift(workspace, typ=typ, people=[second], location=1)['workspace'])
    a, b = sorted(launch['shifts'], key=lambda s: len(s['participants']), reverse=True)
    movable = next(p for p in a['participants'] if p['person_id'] == seat['person_id'])
    b['participants'].append({**movable, 'fixed': True, 'id': str(uuid4()), 'supervisor_person_id': second['person_id']})
    launch['generation_options'] = {'mode': 'rebalance', 'allocation_order': 'weighted'}
    invalid = evaluate(launch)
    assert not invalid['valid'] and any(f['code'] == 'TIME_OVERLAP' for f in invalid['findings'])
    result = generate(launch, 10, deterministic=True, workers=1)
    assert result['status'] == 'candidate_feasible', result
    assert not result['additions'] and [r['assignment_id'] for r in result['removals']] == [movable['id']]
    if limited:
        assert rank_counts(review_allocation_quality(launch, result)['allocation_quality']) == {10: (1, 1)}
    assert_round_preferences(result, 1)


@pytest.mark.parametrize('arrives', [False, True])
def test_round_solver_required_mentor_presence(h, monkeypatch, arrives):
    from packages.domain.cp_sat import generate
    from .test_attachments import setup, supervisor_of

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    trainee, other, mentor, typ = setup(h)
    rule = order_line(0, who=person(trainee), settings={'allocation_preference': {'trainee_place': 1, 'count': 'places'}})
    approve(h, propose(h, 'allocation_order', [rule], catalogue_version=2)['record'])
    workspace = h.shift(h.workspace(), typ=typ, people=[] if arrives else [mentor])['workspace']
    launch = h.snapshot(workspace)
    if not arrives:
        [duty] = launch['shifts']
        duty['participants'][0]['fixed'] = False
        for definition in (duty['type_snapshot']['definition'], launch['types'][typ]['definition']):
            definition['requirements'][0].update(minimum=2, maximum=2)
            definition['supervision']['require_pairing'] = True
        h.command('coordinator', 'availability.record', {'person_id': mentor, 'kind': 'recorded_leave',
            'start': duty['start'], 'end': duty['end'], 'private_reason': 'Synthetic mentor departure'})
        launch['availability'] = h.snapshot(workspace)['availability']
    launch['generation_options'] = {'mode': 'rebalance', 'allocation_order': 'weighted'}
    result = generate(launch, 10, deterministic=True, workers=1)
    assert result['status'] == 'candidate_feasible', result
    assert supervisor_of(result, trainee) == (mentor if arrives else other)
    assert [r['person_id'] for r in result['removals']] == ([] if arrives else [mentor])
    # A departed mentor leaves the personal attachment unmet, but the place is filled.
    assert_round_preferences(result, 1 if arrives else .5)


def round_score_workspace(h, monkeypatch, *, kept=False, limited=False):
    from packages.domain.score import COMPONENTS

    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited)
    h.policy({'kind': 'minimum_cover', 'minimum': 2}, {'service_ids': h.seed['services'][:1]})
    workspace = h.shift(h.workspace(), typ=typ, people=[first, seat] if kept else [first])['workspace']
    workspace = h.shift(workspace, typ=typ, people=[second], location=1, service=1)['workspace']
    launch = h.snapshot(workspace)
    options = {'mode': 'fill_gaps', 'allocation_order': 'weighted',
               'scoring': {'weights': {k: int(k == 'preferences') for k in COMPONENTS}}}
    launch.update(generation_options=options, generation_defaults=options)
    return workspace, launch


@pytest.mark.parametrize('limited', [False, True])
def test_round_live_saved_score_and_target(h, monkeypatch, limited):
    from packages.domain import cp_sat, score, solver_resume
    from packages.domain.solver_control import SolverControl
    from .test_solver_search_budget import store_checkpoints

    _, launch = round_score_workspace(h, monkeypatch, limited=limited)
    updates, states, reasons = [], [], []
    original = SolverControl.target_stop_reason

    def observe(control, *args):
        reason = original(control, *args)
        reasons.append(reason)
        return reason

    monkeypatch.setattr(SolverControl, 'target_stop_reason', observe)
    result = cp_sat.generate(launch, 10, deterministic=True, workers=1, progress=updates.append,
                             checkpoint=store_checkpoints(states))
    assert_round_preferences(result, .5)
    saved = score.progress_score(result['summary']['score_saved'])
    assert saved['total'] == 100 and saved['components']['preferences'] == 1
    fresh = [u['best_score'] for u in updates if u.get('stage') == 'improving' and u.get('best_score')]
    updates.clear()
    reasons.clear()
    launch['generation_options'] = {**launch['generation_options'], 'target_score': 90}
    resumed = cp_sat.generate(launch, 10, deterministic=True, workers=1, progress=updates.append,
                              resume_state=solver_resume.compress_state(states[0]))
    assert resumed['preparation_reused']
    assert score.progress_score(resumed['summary']['score_saved']) == saved
    assert fresh and all(value == saved for value in fresh)
    assert saved in [u.get('best_score') for u in updates if u.get('stage') == 'improving']
    assert 'target_score' in reasons


def test_round_upgrade_recompiles_old_preparation_and_reuses_current(h, monkeypatch):
    from packages.domain import cp_sat, solver_resume
    from packages.domain.fill_priority import RoundBookings
    from .test_solver_search_budget import store_checkpoints

    _, launch = round_score_workspace(h, monkeypatch, kept=True)
    old, current = [], []

    def solve(resume=None, save=None):
        return cp_sat.generate(launch, 10, deterministic=True, workers=1,
            resume_state=solver_resume.compress_state(resume) if resume else None,
            checkpoint=store_checkpoints(save) if save is not None else None)

    # Simulate a preparation made before a kept seat excluded overlapping duties.
    # Keep every input and the solver library identical across the upgrade.
    with monkeypatch.context() as previous:
        previous.setattr(solver_resume, 'COMPILER_VERSION', 'prior-compiler')
        previous.setattr(RoundBookings, 'conflicts', lambda *args: False)
        assert_round_preferences(solve(save=old), .5)
    assert old[0]['model'] and old[0]['prepared']
    rebuilt = solve(old[0], current)
    assert not rebuilt['preparation_reused'] and current[0]['key'] != old[0]['key']
    assert_round_preferences(rebuilt, 1)
    reused = solve(current[0])
    assert reused['preparation_reused']
    assert_round_preferences(reused, 1)


def test_round_upgrade_rejects_old_checkpoint_and_legacy_restore(h, monkeypatch):
    from types import SimpleNamespace
    from apps.worker import main as worker
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import cp_sat, solver_resume, solver_rules
    from packages.domain.generation import duty_labels
    from .test_solver_search_budget import store_checkpoints

    _, launch = round_score_workspace(h, monkeypatch)
    launch.update(generation_engine='cp_sat', compiler_version=solver_rules.COMPILER_VERSION)
    options = GenerationOptions.model_validate(launch['generation_options'])
    saved, incumbents = [], []

    def capture(state):
        store_checkpoints(saved)(state)
        if (state.get('result') or {}).get('checkpointed') and state.get('provisional') is False:
            incumbents.append(saved[0])

    solved = cp_sat.generate(launch, 10, deterministic=True, workers=1, checkpoint=capture)
    assert_round_preferences(solved, .5)
    state = incumbents[-1]
    job = SimpleNamespace(input_snapshot=launch, input_fingerprint=launch['fingerprint'], result=None,
                          search_control=None, read_metadata=None,
                          resume_state=solver_resume.compress_state(state), resume_checkpoint=state)
    stopped = {'status': 'needs_more_time', 'stop_reason': 'operator_stop'}
    recovered = worker.recover_saved_checkpoint(job, stopped)
    assert recovered['validation']['valid'] and recovered['removals'] == solved['removals'] == []
    [addition] = recovered['additions']
    duty = next(s for s in launch['shifts'] if s['id'] == addition['shift_id'])
    assert [{**addition, **duty_labels(launch, duty)}] == solved['additions']
    legacy = {**state, 'key': solver_resume.resume_key(launch, options, False, False, legacy=True)}
    assert legacy['key'] != state['key']
    assert cp_sat.generate(launch, 10, deterministic=True, workers=1, resume_state=legacy)['preparation_reused']
    with monkeypatch.context() as upgrade:
        for module in (solver_rules, solver_resume, cp_sat):
            upgrade.setattr(module, 'COMPILER_VERSION', 'different-compiler')
        assert worker.recover_saved_checkpoint(job, stopped) is None
        rebuilt = cp_sat.generate(launch, 10, deterministic=True, workers=1, resume_state=legacy)
        assert not rebuilt['preparation_reused'] and rebuilt['algorithm_version'] == cp_sat.COMPILER_VERSION
        assert_round_preferences(rebuilt, .5)


@pytest.mark.parametrize('identity', ['score', 'validator'])
def test_round_upgrade_refreshes_old_check_without_writing(h, monkeypatch, identity):
    from apps.api.services import rota_summary
    from packages.domain import score, validation
    from packages.domain.fill_priority import RoundBookings
    from .test_keep_assignments_default import settings

    settings(h, {'mode': 'fill_gaps', 'allocation_order': 'weighted'})
    workspace, _ = round_score_workspace(h, monkeypatch, kept=True)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        with monkeypatch.context() as previous:
            previous.setattr(RoundBookings, 'conflicts', lambda *args: False)
            if identity == 'score':
                previous.setattr(score, 'VERSION', 'prior-score')
                previous.setattr(rota_summary, 'SCORE_VERSION', score.VERSION)
            else:
                previous.setattr(validation, 'ENGINE_VERSION', 'prior-validator')
            data = []
            stale = planning.revalidate(db, row, include_internal=True, data_out=data)
            defaults = data[0]['department']['generation_defaults']
            assert rota_summary.reusable_check(stale, stale['fingerprint'], defaults)
            assert stale['score']['components']['preferences']['value'] == .5
            assert any(f['code'] == 'OPEN_TRAINEE_PLACE' for f in stale['findings'])
    before = h.snapshot(workspace)
    assert not rota_summary.reusable_check(stale, stale['fingerprint'], defaults)
    with transaction(engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        token, fresh, _, _ = rota_summary.summary_check(db, row)
        assert token == before['fingerprint'] != stale['fingerprint']
        assert fresh['score']['components']['preferences']['value'] == 1
        assert not any(f['code'] == 'OPEN_TRAINEE_PLACE' for f in fresh['findings'])
        assert row.validation == stale and not db.is_modified(row)
    assert h.snapshot(workspace) == before
    with transaction(engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        current = planning.revalidate(db, row, include_internal=True)
        assert rota_summary.reusable_check(current, token, defaults)
    with transaction(engine) as db:
        monkeypatch.setattr(rota_summary, 'evaluate', lambda *a, **kw: pytest.fail('Current check should be reused'))
        _, reused, _, _ = rota_summary.summary_check(db, db.get(m.Workspace, workspace['id']))
        assert reused['score'] == current['score'] and reused['findings'] == current['findings']


def test_round_upgrade_requires_new_review_and_proposal(cp_sat_engine, monkeypatch):
    from packages.domain import solver_rules
    from .test_generation_population import create
    from apps.worker.main import process_one

    h = cp_sat_engine
    workspace, _ = round_score_workspace(h, monkeypatch)
    job = create(h, workspace)
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        proposal = db.get(m.Job, job['id']).result
    assert proposal['status'] == 'candidate_feasible' and proposal['additions']
    with monkeypatch.context() as upgrade:
        upgrade.setattr(solver_rules, 'COMPILER_VERSION', 'different-compiler')
        before = h.snapshot(workspace)
        assert apply_population(h, workspace, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
        assert h.snapshot(workspace) == before
        with transaction(h.app.state.engine) as db:
            retained = db.get(m.Job, job['id'])
            assert retained.status == 'succeeded' and retained.result == proposal
    applied = apply_population(h, workspace, job)
    assert applied['reconciliation']['status'] == 'applied'
    submitted = h.lifecycle(applied['workspace'], 'submit')['workspace']
    with monkeypatch.context() as upgrade:
        upgrade.setattr(solver_rules, 'COMPILER_VERSION', 'different-compiler')
        before = h.snapshot(submitted)
        assert h.lifecycle(submitted, 'approve', 'approver', status=409)['error']['code'] == 'STALE_INPUTS'
        assert h.snapshot(submitted) == before
    assert h.lifecycle(submitted, 'approve', 'approver')['workspace']['status'] == 'approved'

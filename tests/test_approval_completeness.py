"""A saved-assignment delta never substitutes for a complete approval comparison."""
from contextlib import contextmanager
from copy import deepcopy
import re

import pytest
from sqlalchemy import delete, func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.job_reads import full_job_result
from apps.api.settings import quota_policy_limit
from apps.api.snapshots import currency_hint, currency_match, feasibility_fingerprints
from apps.worker.main import process_one
from packages.domain import feasibility
from . import once_a_minute
from .unit_seed import case_seed  # noqa: F401
from .test_contextual_feasibility import use_checked_activation
from .test_rule_catalogue_api import line, propose


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue('pg' if request.param == 'postgresql' else 'h')


@pytest.fixture
def approval_receipt(backend):
    return checked_approval(backend)


def checked_approval(h, level=None, **fields):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    policy = propose(h, 'duties_per_week', [line(numbers={'max': {'value': 5, **({'level': level} if level else {})}}, **fields)])['record']
    use_checked_activation(h)
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    return h, workspace, policy, job


@pytest.mark.parametrize('change', ['none', 'other_workspace', 'other_rota_shift', 'archive', 'coarse_revision'])
def test_review_ready_receipt_remains_activatable_after_unrelated_changes(approval_receipt, change):
    h, workspace, policy, job = approval_receipt
    if change == 'coarse_revision':
        # Also exercise the fallback when a coarse invalidation cannot prove currency.
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    elif change != 'none':
        other = h.workspace('Unrelated historical rota', start='2025-01-05', end='2025-01-12')
        if change == 'other_rota_shift':
            h.shift(other, start='2025-01-06T08:00:00+02:00', end='2025-01-06T12:00:00+02:00', people=[])
        if change == 'archive':
            h.lifecycle(other, 'archive')
    with transaction(h.app.state.engine) as db:
        current = db.get(m.Workspace, workspace['id'])
        receipt = db.get(m.Job, job['id'])
        hint = receipt.read_metadata['input_snapshot']['currency_hint']
        assert currency_match(hint, currency_hint(db, current)) is (change != 'coarse_revision')
        assert receipt.input_fingerprint == feasibility_fingerprints(db, [current])[current.id]
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    effect, = review['effect']
    assert review['ready'] and effect['status'] == 'ready' and effect['job_id'] == job['id']
    activated = h.command('approver', 'policy.activate', {'reason': 'Independent current receipt review',
        'check_job_ids': [job['id']]}, policy['id'], policy['revision'])
    assert activated['record']['status'] == 'active'
    assert activated['context_check_evidence'][0]['check_job_id'] == job['id']


def test_reviewed_rota_edit_requires_a_fresh_receipt_before_activation(approval_receipt):
    h, workspace, policy, job = approval_receipt
    workspace = h.shift(workspace, start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    with transaction(h.app.state.engine) as db:
        current = db.get(m.Workspace, workspace['id'])
        receipt = db.get(m.Job, job['id'])
        hint = receipt.read_metadata['input_snapshot']['currency_hint']
        assert not currency_match(hint, currency_hint(db, current))
        current_fingerprint = feasibility_fingerprints(db, [current])[current.id]
        assert receipt.input_fingerprint != current_fingerprint
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    effect, = review['effect']
    assert not review['ready'] and effect['status'] == 'not_checked'
    refused = h.command('approver', 'policy.activate', {'reason': 'Stale receipt', 'check_job_ids': [job['id']]},
        policy['id'], policy['revision'], status=409)
    assert refused['error']['code'] == 'RULE_CHECK_REQUIRED'
    fresh = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=workspace['revision'])['job']
    assert fresh['id'] != job['id'] and process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, fresh['id']).input_fingerprint == current_fingerprint
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    effect, = review['effect']
    assert review['ready'] and effect['status'] == 'ready' and effect['job_id'] == fresh['id']
    activated = h.command('approver', 'policy.activate', {'reason': 'Independent fresh receipt review',
        'check_job_ids': [fresh['id']]}, policy['id'], policy['revision'])
    assert activated['record']['status'] == 'active'
    assert activated['context_check_evidence'][0]['check_job_id'] == fresh['id']


def test_complete_rule_check_needs_matching_phase_evidence():
    from apps.api.serialization import job_result_projection
    from apps.api.services.rule_effects import inconsistent_check

    phase = {'status': 'candidate_feasible', 'solver_status': 'FEASIBLE', 'diagnostics': [],
             'findings': [], 'candidate_evidence': [{'shift_id': 'session', 'person_id': 'candidate'}]}
    result = {'checks': {'baseline': phase, 'proposed': phase}, 'status': 'feasible',
              'saved_assignments_compared': True, 'comparison_complete': True, 'pre_existing_conflict': False,
              'full_feasibility_established': True, 'conflict_resolved': False, 'newly_introduced_contradiction': False}
    summary = job_result_projection('feasibility', result)['result']
    assert not inconsistent_check(summary)
    assert inconsistent_check({**summary, 'saved_assignments_compared': False})
    for key in ('candidate_evidence', 'diagnostics'):
        incomplete = {k: v for k, v in phase.items() if k != key}
        changed = {**result, 'checks': {'baseline': incomplete, 'proposed': incomplete}}
        assert inconsistent_check(job_result_projection('feasibility', changed)['result'])
    summary['checks']['proposed']['candidate_evidence_count'] = 0
    assert inconsistent_check(summary)


def test_previous_compiler_receipt_is_rejected_on_unchanged_inputs(approval_receipt):
    assert_stale_compiler_receipt(approval_receipt, 'cp-sat-44')


def test_pre_handover_compiler_receipt_needs_a_fresh_review(approval_receipt):
    assert_stale_compiler_receipt(approval_receipt, 'cp-sat-60')


def test_pre_repair_handover_receipt_needs_a_fresh_review(approval_receipt):
    assert_stale_compiler_receipt(approval_receipt, 'cp-sat-61')


def replace_check_evidence(db, job, **changes):
    """Change a real receipt consistently so the control isolates one refusal reason."""
    from apps.api.serialization import job_result_projection
    stage = db.get(m.JobFeasibilityResult, (job.id, job.attempts))
    stage.payload = {**stage.payload, **changes}
    job.result_summary = job_result_projection(job.kind, stage.payload)
    job.input_snapshot = {**job.input_snapshot, **{key: changes[key] for key in ('bindings', 'compiler_version')
                                                   if key in changes}}


def assert_stale_compiler_receipt(approval_receipt, version):
    h, workspace, policy, job = approval_receipt
    path = f"/api/policies/{policy['id']}/review"
    before = h.get('approver', path)
    effect, = before['effect']
    assert before['ready'] and effect['status'] == 'ready' and effect['job_id'] == job['id']
    with transaction(h.app.state.engine, write=True) as db:
        current = db.get(m.Workspace, workspace['id'])
        receipt = db.get(m.Job, job['id'])
        assert receipt.input_fingerprint == feasibility_fingerprints(db, [current])[current.id]
        # Keep workspace currency and policy bindings current to isolate the compiler guard.
        replace_check_evidence(db, receipt, compiler_version=version)

    review = h.get('approver', path)
    effect, = review['effect']
    assert not review['ready'] and effect['status'] == 'not_checked'
    refused = h.command('approver', 'policy.activate', {
        'reason': 'Independent review of a stale compiler receipt', 'check_job_ids': [job['id']],
    }, policy['id'], policy['revision'], status=409)
    assert refused['error']['code'] == 'RULE_CHECK_REQUIRED'


@pytest.mark.parametrize("previous", ["cp-sat-56", "cp-sat-57", "cp-sat-58", "cp-sat-59",
                                      "cp-sat-60", "cp-sat-61", "cp-sat-62", "cp-sat-63", "cp-sat-64",
                                      "cp-sat-69"])
def test_superseded_overtime_compiler_receipts_are_rejected_on_unchanged_inputs(approval_receipt, previous):
    assert_stale_compiler_receipt(approval_receipt, previous)


def test_temporary_binding_is_rejected_by_review_and_activation(approval_receipt):
    h, _, policy, job = approval_receipt
    with transaction(h.app.state.engine, write=True) as db:
        receipt = db.get(m.Job, job['id'])
        result = deepcopy(full_job_result(db, receipt))
        # Keep the hashes current so this isolates the temporary-change guard in both consumers.
        result['bindings'][0]['temporary_change'] = True
        replace_check_evidence(db, receipt, bindings=result['bindings'])
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    effect, = review['effect']
    assert not review['ready'] and effect['status'] == 'not_checked'
    refused = h.command('approver', 'policy.activate', {'reason': 'Temporary changes cannot approve the saved rule',
        'check_job_ids': [job['id']]}, policy['id'], policy['revision'], status=409)
    assert refused['error']['code'] == 'RULE_CHECK_REQUIRED'


@pytest.mark.parametrize('safety', [False, True])
@pytest.mark.parametrize('complete', [False, True])
def test_review_and_activation_share_completeness_and_safety(backend, monkeypatch, safety, complete):
    h = backend
    workspace = h.shift(h.workspace(), people=[])['workspace']
    policy = propose(h, 'people_per_session' if safety else 'duties_per_week',
        [line(numbers={'max': {'value': 5}})])['record']
    use_checked_activation(h)
    generate = feasibility.generate
    def solve(*args, **kwargs):
        result = generate(*args, **kwargs)
        assert result['status'] == 'candidate_feasible'
        if not complete:
            result.update(status='unknown_time_limit', solver_status='UNKNOWN')
        return result
    monkeypatch.setattr(feasibility, 'generate', solve)
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    checked = h.get('approver', f"/api/jobs/{job['id']}")['job']['result']
    assert checked['effect']['status'] == 'ready'
    assert checked['comparison_complete'] is complete
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    effect, = review['effect']
    assert effect['status'] == ('ready' if complete else 'unresolved')
    assert effect['comparison_complete'] is complete
    assert review['ready'] is complete
    assert review['requires_acknowledgement'] is (not complete)
    assert review['can_decide'] is (complete or not safety)
    if not complete:
        assert 'Time limit reached' in effect['summary'] and 'No change' not in effect['summary']
    payload = {'reason': 'Independently reviewed the incomplete search', 'check_job_ids': [job['id']]}
    if not complete:
        denied = h.command('approver', 'policy.activate', payload, policy['id'], policy['revision'], status=409)
        assert denied['error']['code'] == 'RULE_CHECK_UNRESOLVED'
        no_reason = h.command('approver', 'policy.activate', {**payload, 'reason': '', 'acknowledge_unresolved': True},
            policy['id'], policy['revision'], status=(409, 422))
        assert no_reason.get('error')
        payload['acknowledge_unresolved'] = True
    decision = h.command('approver', 'policy.activate', payload, policy['id'], policy['revision'],
        status=409 if safety and not complete else 200)
    if safety and not complete:
        assert decision['error']['code'] == 'RULE_CHECK_UNRESOLVED'
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Policy, policy['id']).status == 'proposed'
        return
    assert decision['record']['status'] == 'active'
    evidence, = decision['context_check_evidence']
    assert evidence['comparison_complete'] is complete
    assert bool(evidence.get('acknowledged_unresolved')) is (not complete)
    if not complete:
        assert evidence['effect']['status'] == 'unresolved'
        assert 'Time limit reached' in evidence['summary']
    with transaction(h.app.state.engine) as db:
        audit = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'policy.activate',
            m.AuditEvent.target_id == policy['id']))
        assert audit.detail['context_check_evidence'] == decision['context_check_evidence']


@pytest.mark.parametrize('with_receipt', [False, True])
def test_safety_cannot_acknowledge_missing_or_incomplete_receipt(backend, with_receipt):
    h = backend
    workspace = h.shift(h.workspace(), people=[])['workspace']
    policy = propose(h, 'people_per_session', [line(numbers={'min': {'value': 1}})])['record']
    use_checked_activation(h)
    # Attach evidence in both cases. A receipt for a second overlapping draft cannot
    # stand in for the missing receipt on the first draft.
    checked = workspace if with_receipt else h.shift(h.workspace('Second draft'), people=[])['workspace']
    job = h.command('approver', 'job.create', {'workspace_id': checked['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=checked['revision'])['job']
    assert process_one(h.app.state.engine)
    if with_receipt:
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Job, job['id'])
            replace_check_evidence(db, row, comparison_complete=False, no_new_problems=False)
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    assert not review['can_decide']
    denied = h.command('approver', 'policy.activate', {'reason': 'Safety cannot accept uncertainty',
        'acknowledge_unresolved': True, 'check_job_ids': [job['id']]}, policy['id'], policy['revision'], status=409)
    assert denied['error']['code'] == 'RULE_CHECK_UNRESOLVED'
    if with_receipt:
        assert denied['error']['details'] == {'workspace_id': workspace['id'], 'check_job_id': job['id']}
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, policy['id']).status == 'proposed'


# Every receipt kind binds the engines that built it: validator, compiler, score, fairness and quota.
# A receipt built by an earlier score, fairness or validator engine must not approve a rule even when
# its data inputs are unchanged. Each stale case has a current control on the same synthetic inputs.
EARLIER_ENGINES = [('score', 'score-v13'), ('score', 'score-v14'), ('fairness', 'fairness-v12'),
                   ('fairness', 'fairness-v13'), ('fairness', 'fairness-v14'), ('validator', 'manual-core-72'),
                   ('validator', 'manual-core-73'), ('validator', 'manual-core-74')]


def engine_module(component):
    from packages.domain import fairness as fairness_engine, score, validation
    return {'score': (score, 'VERSION'), 'fairness': (fairness_engine, 'VERSION'),
            'validator': (validation, 'ENGINE_VERSION')}[component]


def receipt_under(h, monkeypatch, workspace, policy, version=None, component=None):
    """Queue and run one feasibility receipt, optionally end to end under an earlier engine."""
    with monkeypatch.context() as patch:
        if component:
            patch.setattr(*engine_module(component), version)
        job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
            'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
            revision=workspace['revision'])['job']
        assert process_one(h.app.state.engine)
    return job


def stale_approval(h, monkeypatch, component, version):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    policy = propose(h, 'duties_per_week', [line(numbers={'max': {'value': 5}})])['record']
    use_checked_activation(h)
    return workspace, policy, receipt_under(h, monkeypatch, workspace, policy, version, component)


def recompute_spy(monkeypatch):
    from apps.api.services import policies
    calls, original = [], policies.feasibility_fingerprints
    def counted(db, rows, **kwargs):
        calls.append(sorted(row.id for row in rows))
        return original(db, rows, **kwargs)
    monkeypatch.setattr(policies, 'feasibility_fingerprints', counted)
    return calls


def approval_state(h, policy, job_ids):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Policy, policy['id'])
        jobs = {job.id: job for job in db.execute(select(
            m.Job.id, m.Job.input_fingerprint, m.Job.input_snapshot, m.Job.read_metadata, m.Job.result, m.Job.result_summary, m.Job.status
        ).where(m.Job.id.in_(job_ids)))}
        assert set(jobs) == set(job_ids)
        audits = db.scalar(select(func.count()).select_from(m.AuditEvent).where(
            m.AuditEvent.target_id == policy['id']))
        return row.status, row.revision, deepcopy(row.definition), jobs, audits


def assert_stale_refused(h, policy, job_ids, calls, reason):
    before = approval_state(h, policy, job_ids)
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    assert not review['ready'] and all(e['status'] == 'not_checked' for e in review['effect'])
    refused = h.command('approver', 'policy.activate', {'reason': reason, 'check_job_ids': job_ids},
                        policy['id'], policy['revision'], status=409)
    assert refused['error']['code'] == 'RULE_CHECK_REQUIRED'
    # Activation recomputed the authoritative fingerprint once, in one batch, and compared the original receipt.
    assert len(calls) == 1
    # Review and refusal change nothing: no restamped receipt, no policy change, no audit event.
    assert approval_state(h, policy, job_ids) == before


@pytest.mark.parametrize('component,version', EARLIER_ENGINES)
def test_receipt_from_an_earlier_engine_is_refused_by_review_and_activation(backend, monkeypatch, component, version):
    h = backend
    _, policy, job = stale_approval(h, monkeypatch, component, version)
    calls = recompute_spy(monkeypatch)
    assert_stale_refused(h, policy, [job['id']], calls, 'Independent review of a receipt from an earlier engine')
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, policy['id']).status == 'proposed'


def test_current_engine_receipt_activates_on_the_fast_path(backend, monkeypatch):
    from apps.api.snapshots import FEASIBILITY_RECEIPT_TOOLCHAIN
    from packages.domain.input_manifest import digest, toolchain
    h = backend
    _, policy, job = stale_approval(h, monkeypatch, None, None)
    with transaction(h.app.state.engine) as db:
        # The real processed receipt exposes its engines through the bounded projection activation reads.
        recorded = db.scalar(select(FEASIBILITY_RECEIPT_TOOLCHAIN).where(m.Job.id == job['id']))
    assert recorded == digest(toolchain(quota_policy_limit()))
    calls = recompute_spy(monkeypatch)
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    effect, = review['effect']
    assert review['ready'] and effect['status'] == 'ready' and effect['job_id'] == job['id']
    activated = h.command('approver', 'policy.activate', {'reason': 'Independent current receipt review',
        'check_job_ids': [job['id']]}, policy['id'], policy['revision'])
    assert activated['record']['status'] == 'active'
    assert activated['context_check_evidence'][0]['check_job_id'] == job['id']
    assert calls == []  # A current hint and current toolchain prove currency without a full snapshot.


@pytest.mark.parametrize('stale_first', [True, False], ids=['stale-created-first', 'current-created-first'])
@pytest.mark.parametrize('request_order', ['stale-listed-first', 'current-listed-first'])
@pytest.mark.parametrize('component,version', [('score', 'score-v14'), ('fairness', 'fairness-v12')])
def test_mixed_receipts_activate_only_through_the_current_receipt(backend, monkeypatch, component, version,
                                                                  stale_first, request_order):
    h = backend
    workspace = h.shift(h.workspace(), people=[])['workspace']
    policy = propose(h, 'duties_per_week', [line(numbers={'max': {'value': 5}})])['record']
    use_checked_activation(h)
    if stale_first:
        stale = receipt_under(h, monkeypatch, workspace, policy, version, component)
        current = receipt_under(h, monkeypatch, workspace, policy)
    else:
        current = receipt_under(h, monkeypatch, workspace, policy)
        stale = receipt_under(h, monkeypatch, workspace, policy, version, component)
    assert stale['id'] != current['id']
    ids = [stale['id'], current['id']]
    if request_order == 'current-listed-first':
        ids.reverse()
    before = approval_state(h, policy, ids)[3]
    activated = h.command('approver', 'policy.activate', {'reason': 'Independent review of mixed receipts',
        'check_job_ids': ids}, policy['id'], policy['revision'])
    assert activated['record']['status'] == 'active'
    # The stale receipt never becomes the current fingerprint, so it is never the evidence.
    assert [e['check_job_id'] for e in activated['context_check_evidence']] == [current['id']]
    assert approval_state(h, policy, ids)[3] == before


@pytest.mark.parametrize('metadata', ['missing', 'malformed', 'no-components', 'components-string', 'foreign-toolchain',
                                      'digest-number', 'hint-missing', 'hint-malformed'])
@pytest.mark.parametrize('engine', ['current', 'fairness-v12'])
@pytest.mark.parametrize('cache', ['cold', 'invalidated', 'cached'])
def test_missing_or_malformed_receipt_metadata_cannot_prove_currency(
        backend, monkeypatch, metadata, engine, cache, case_seed):  # noqa: F811
    """Damages the evidence a real receipt holds: its baseline manifest, or its currency hint.

    Review reads that manifest only when no current canonical fingerprint projection exists, so each case
    runs with the projection absent, stale and current."""
    from apps.api.services.read_projections import CANONICAL_AUDIENCE, input_stamp
    from apps.api.snapshots import context_draft_hints
    from packages.domain.input_manifest import digest, toolchain
    h = backend
    component, version = (None, None) if engine == 'current' else ('fairness', engine)
    rota, policy, job = case_seed(
        h, (stale_approval, component, version), lambda target: stale_approval(target, monkeypatch, component, version),
        configure=use_checked_activation)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        frozen = deepcopy(row.input_snapshot)
        manifest = frozen['baseline']['input_manifest']
        tools = digest({**toolchain(quota_policy_limit()), **({component: version} if component else {})})
        assert 'input_manifest' not in frozen and manifest['components']['toolchain'] == tools
        if metadata == 'missing':
            frozen['baseline'].pop('input_manifest')
        elif metadata == 'malformed':
            frozen['baseline']['input_manifest'] = 'not a manifest'
        elif metadata in ('no-components', 'components-string'):
            manifest['components'] = ['toolchain'] if metadata == 'no-components' else 'toolchain'
        elif metadata in ('foreign-toolchain', 'digest-number'):
            manifest['components']['toolchain'] = 'synthetic-unknown-toolchain' if metadata == 'foreign-toolchain' else 15
        row.input_snapshot = frozen
        if metadata.startswith('hint-'):
            value = deepcopy(row.read_metadata)
            if metadata == 'hint-missing':
                value['input_snapshot'].pop('currency_hint', None)
            else:
                value['input_snapshot']['currency_hint'] = 'not a hint'
            row.read_metadata = value
    with transaction(h.app.state.engine, write=True) as db:
        C = m.WorkspaceReadProjection
        workspace = db.get(m.Workspace, rota['id'])
        token = feasibility_fingerprints(db, [workspace])[workspace.id]
        stamp = input_stamp(db, workspace, for_feasibility=True,
                            context_hint=context_draft_hints(db, [workspace]).get(workspace.id, {}))
        db.execute(delete(C).where(C.workspace_id == workspace.id, C.kind == 'feasibility_fingerprint'))
        if cache != 'cold':
            db.add(C(workspace_id=workspace.id, audience=CANONICAL_AUDIENCE, kind='feasibility_fingerprint',
                     stamp=stamp if cache == 'cached' else 'synthetic-stale-stamp', value=token))
    calls = recompute_spy(monkeypatch)
    if engine == 'current':
        # Only a current projection proves currency without the manifest; a damaged hint never does.
        review = h.get('approver', f"/api/policies/{policy['id']}/review")
        effect, = review['effect']
        proven = cache == 'cached' and not metadata.startswith('hint-')
        assert review['ready'] is proven and effect['status'] == ('ready' if proven else 'not_checked')
        # Unprovable metadata falls back to the authoritative fingerprint, which still matches the receipt.
        before = approval_state(h, policy, [job['id']])[3]
        activated = h.command('approver', 'policy.activate', {'reason': 'Independent review after recompute',
            'check_job_ids': [job['id']]}, policy['id'], policy['revision'])
        assert activated['record']['status'] == 'active'
        assert len(calls) == 1
        assert approval_state(h, policy, [job['id']])[3] == before  # Recompute never restamps the receipt.
    else:
        assert_stale_refused(h, policy, [job['id']], calls, 'Unprovable metadata from an earlier engine')


BATCH_KINDS = {'refused': ('current', 'mixed', 'stale', 'inconsistent', 'damaged', 'absent'),
               'activates': ('current', 'mixed', 'damaged')}


def batch_receipts(h, monkeypatch, kinds):
    """One real rota per kind, all affected by one proposed rule, each with its persisted feasibility receipts.

    inconsistent: an earlier engine's receipt whose baseline toolchain alone now reads as the current digest.
    damaged: a current receipt whose baseline manifest is unreadable, so only a recompute can prove it."""
    from packages.domain.input_manifest import digest, toolchain
    from datetime import date, timedelta
    rotas = {}
    for n, kind in enumerate(kinds):
        start = date(2026, 10, 4) + timedelta(days=7 * n)
        rota = h.workspace(f'Batch rota {kind}', start=start.isoformat(), end=(start + timedelta(days=7)).isoformat())
        rotas[kind] = h.shift(rota, start=f'{start + timedelta(days=1)}T08:00:00+02:00',
                              end=f'{start + timedelta(days=1)}T12:00:00+02:00', people=[])['workspace']
    policy = propose(h, 'duties_per_week', [line(numbers={'max': {'value': 5}})])['record']
    use_checked_activation(h)
    receipts, evidence = {}, {}
    for kind, rota in rotas.items():
        if kind == 'current' or kind == 'damaged':
            receipts[kind] = [receipt_under(h, monkeypatch, rota, policy)]
        elif kind == 'mixed':
            receipts[kind] = [receipt_under(h, monkeypatch, rota, policy, 'score-v14', 'score'),
                              receipt_under(h, monkeypatch, rota, policy)]
        elif kind in ('stale', 'inconsistent'):
            receipts[kind] = [receipt_under(h, monkeypatch, rota, policy, 'fairness-v12', 'fairness')]
        else:
            receipts[kind] = []
        if kind in ('current', 'mixed', 'damaged'):
            evidence[rota['id']] = receipts[kind][-1]['id']
    current = digest(toolchain(quota_policy_limit()))
    with transaction(h.app.state.engine, write=True) as db:
        for kind in ('inconsistent', 'damaged'):
            if kind not in receipts:
                continue
            row = db.get(m.Job, receipts[kind][0]['id'])
            frozen = deepcopy(row.input_snapshot)
            if kind == 'inconsistent':
                assert frozen['baseline']['input_manifest']['components']['toolchain'] != current
                frozen['baseline']['input_manifest']['components']['toolchain'] = current
            else:
                frozen['baseline']['input_manifest'] = 'not a manifest'
            row.input_snapshot = frozen
    return policy, rotas, receipts, evidence


def rebuild_spy(monkeypatch):
    """Fallback calls (rota ids per call) and the full snapshots each call actually rebuilt (rota ids)."""
    from apps.api import snapshots
    from apps.api.services import policies
    calls, rebuilds, active = [], [], []
    original_fingerprints, original_snapshot = policies.feasibility_fingerprints, snapshots.domain_snapshot
    def fingerprints(db, rows, **kwargs):
        calls.append(sorted(row.id for row in rows))
        active.append(True)
        try:
            return original_fingerprints(db, rows, **kwargs)
        finally:
            active.pop()
    def snapshot(db, workspace, *args, **kwargs):
        if active:
            rebuilds.append(workspace.id)
        return original_snapshot(db, workspace, *args, **kwargs)
    monkeypatch.setattr(policies, 'feasibility_fingerprints', fingerprints)
    monkeypatch.setattr(snapshots, 'domain_snapshot', snapshot)
    return calls, rebuilds


JOB_BLOB_LOAD = re.compile(
    r'(?:(?<![\w.(])|\bCAST\s*\(\s*)(?:jobs(?:_\d+)?\.(?:input_snapshot|result)|job_feasibility_results(?:_\d+)?\.payload)'
    r'\b(?=\s*(?:AS\b|,|FROM\b|$))', re.IGNORECASE)


def assert_projection_cost(statements):
    """PostgreSQL must not reparse an entire proposal for each projected field."""
    for statement in statements:
        assert not JOB_BLOB_LOAD.search(statement)
        assert not re.search(r'\b(?:sha256|md5|digest)\s*\(', statement, re.I)
        if 'json_typeof(jobs.result)' in statement:
            assert statement.count('json_to_record(jobs.result)') == 1
            # Root type, requested fields, null-sensitive checkpoint marker, optional receipt.
            assert len(re.findall(r'\bjobs\.result\b', statement)) <= 4
        assert statement.count('sha256_hex(') <= 3


@contextmanager
def job_blob_loads(engine):
    """Observe whole frozen inputs, inline results and staged feasibility payloads.

    A bare or cast column (optionally table-aliased) followed by AS, a comma or FROM is a full load; a bounded JSON path
    projection wraps the column in a function or follows it with a path operator, and a predicate follows it
    with a comparison, so neither matches."""
    loads = []
    pattern = JOB_BLOB_LOAD
    def record(_conn, _cursor, statement, *_args):
        if pattern.search(statement):
            loads.append(statement)
    once_a_minute.listen(engine, record)
    try:
        yield loads
    finally:
        once_a_minute.remove(engine, record)


def stored_job_blobs(engine, job_ids):
    """Read the exact successful attempt outside both observed windows."""
    job, proof = m.Job, m.JobFeasibilityResult
    with transaction(engine) as db:
        rows = db.execute(select(job.id, job.attempts, job.input_snapshot, job.result, job.result_summary, proof.payload)
                          .join(proof, (proof.job_id == job.id) & (proof.attempt == job.attempts))
                          .where(job.id.in_(job_ids), job.kind == 'feasibility', job.status == 'succeeded'))
        blobs = {row.id: row for row in rows}
    assert set(blobs) == set(job_ids)
    assert all(row.payload and row.result_summary for row in blobs.values())
    return blobs


def test_job_blob_observer_separates_full_loads_from_bounded_reads():
    """The observer's pattern on representative statements from both dialects."""
    from sqlalchemy import create_engine
    engine = create_engine('sqlite://')
    with job_blob_loads(engine) as loads:
        with engine.connect() as connection:
            connection.exec_driver_sql('CREATE TABLE jobs (id TEXT, input_snapshot TEXT, result TEXT, result_summary TEXT)')
            for statement in ('SELECT jobs.input_snapshot AS jobs_input_snapshot FROM jobs',
                              'SELECT jobs.id, jobs.input_snapshot FROM jobs',
                              'SELECT CAST(jobs.input_snapshot AS TEXT) FROM jobs',
                              'SELECT jobs.result, jobs.id FROM jobs',
                              'SELECT jobs.id, jobs.result \nFROM jobs'):
                connection.exec_driver_sql(statement)
            full = len(loads)
            for statement in ("SELECT json_extract(jobs.input_snapshot, '$.baseline') AS anon_1 FROM jobs",
                              'SELECT jobs.result_summary AS jobs_result_summary FROM jobs',
                              'SELECT jobs.id FROM jobs WHERE jobs.result IS NOT NULL'):
                connection.exec_driver_sql(statement)
    assert full == 5 and len(loads) == 5, loads
    postgres_path = JOB_BLOB_LOAD
    assert not postgres_path.search("SELECT (jobs.input_snapshot -> 'baseline') AS anon_1 FROM jobs")
    assert not postgres_path.search("SELECT jobs.input_snapshot #> '{baseline,input_manifest}' AS anon_1 FROM jobs")
    assert postgres_path.search('SELECT jobs_1.input_snapshot AS jobs_1_input_snapshot FROM jobs AS jobs_1')


@pytest.mark.parametrize('cache', ['cold', 'warm'])
@pytest.mark.parametrize('batch', BATCH_KINDS)
def test_persisted_receipt_batch_resolves_each_rota_once_from_bounded_projections(backend, monkeypatch, batch, cache):
    """A real multi-rota activation: current, mixed, stale-only, inconsistent, damaged and absent receipts.

    The cache state is set before review. A damaged receipt is ready only from a valid canonical projection (warm);
    cold, review cannot prove it. Activation is separate: only rotas whose receipts cannot prove currency reach the
    fallback, in one call. Cold, each is rebuilt once; warm, the canonical projection answers it with no rebuild.
    No receipt blob is loaded, restamped or audited."""
    from apps.api.services.read_projections import CANONICAL_AUDIENCE, input_stamp
    from apps.api.snapshots import context_draft_hints
    h = backend
    engine = h.app.state.engine
    policy, rotas, receipts, evidence = batch_receipts(h, monkeypatch, BATCH_KINDS[batch])
    job_ids = [job['id'] for jobs in receipts.values() for job in jobs]
    pending = sorted(rotas[kind]['id'] for kind in ('stale', 'inconsistent', 'damaged') if kind in rotas)
    with transaction(engine, write=True) as db:
        C = m.WorkspaceReadProjection
        db.execute(delete(C).where(C.workspace_id.in_([rota['id'] for rota in rotas.values()]),
                                   C.kind == 'feasibility_fingerprint'))
        if cache == 'warm':
            for wid in pending:
                workspace = db.get(m.Workspace, wid)
                stamp = input_stamp(db, workspace, for_feasibility=True,
                                    context_hint=context_draft_hints(db, [workspace]).get(wid, {}))
                db.add(C(workspace_id=wid, audience=CANONICAL_AUDIENCE, kind='feasibility_fingerprint', stamp=stamp,
                         value=feasibility_fingerprints(db, [workspace])[wid]))
    with transaction(engine) as db:
        C = m.WorkspaceReadProjection
        seeded = sorted(db.scalars(select(C.workspace_id).where(
            C.workspace_id.in_([rota['id'] for rota in rotas.values()]), C.kind == 'feasibility_fingerprint')))
    assert seeded == (pending if cache == 'warm' else [])  # Readiness below is read from this exact cache state.
    blobs = stored_job_blobs(engine, job_ids)
    with transaction(engine) as db:
        control = db.get(m.Job, job_ids[0])
        with job_blob_loads(engine) as control_loads:
            assert full_job_result(db, control) == blobs[control.id].payload
        assert any('job_feasibility_results.payload' in sql for sql in control_loads), control_loads
    before = approval_state(h, policy, job_ids)
    with job_blob_loads(engine) as review_loads:
        review = h.get('approver', f"/api/policies/{policy['id']}/review")
    assert review_loads == []
    assert stored_job_blobs(engine, job_ids) == blobs
    assert approval_state(h, policy, job_ids) == before
    effects = {effect['workspace_id']: effect for effect in review['effect']}
    assert set(effects) == {rota['id'] for rota in rotas.values()}
    for kind, rota in rotas.items():
        ready = kind in ('current', 'mixed') or (kind == 'damaged' and cache == 'warm')
        assert (effects[rota['id']]['status'] == 'ready') is ready, kind
        if ready:
            assert effects[rota['id']]['job_id'] == evidence[rota['id']]
        elif kind == 'damaged':
            assert effects[rota['id']]['status'] == 'not_checked' and not effects[rota['id']].get('job_id')
    assert review['ready'] is (batch == 'activates' and cache == 'warm')
    calls, rebuilds = rebuild_spy(monkeypatch)
    with job_blob_loads(engine) as loads:
        reply = h.command('approver', 'policy.activate', {'reason': 'Independent review of a batch of rotas',
            'check_job_ids': job_ids}, policy['id'], policy['revision'], status=200 if batch == 'activates' else 409)
    assert calls == [pending]  # One fallback call for exactly the unresolved rotas.
    assert sorted(rebuilds) == (pending if cache == 'cold' else [])  # Cold rebuilds each once; warm none.
    assert loads == []
    if batch == 'activates':
        assert reply['record']['status'] == 'active'
        assert {e['workspace_id']: e['check_job_id'] for e in reply['context_check_evidence']} == evidence
        assert approval_state(h, policy, job_ids)[3] == before[3]  # Receipts untouched.
    else:
        assert reply['error']['code'] == 'RULE_CHECK_REQUIRED'
        assert approval_state(h, policy, job_ids) == before  # No restamp, no policy change, no audit event.
    assert stored_job_blobs(engine, job_ids) == blobs  # Every original frozen input and result is unchanged.


@pytest.mark.parametrize('damage', ['timeout-summary', 'timeout-both', 'missing', 'binding', 'fingerprint'])
def test_selected_ordinary_authority_precedes_safety_decision(backend, monkeypatch, damage):
    from sqlalchemy import update

    h = backend
    workspace = h.shift(h.workspace(), people=[])['workspace']
    policy = propose(h, 'people_per_session', [line(numbers={'max': {'value': 5}})])['record']
    use_checked_activation(h)
    if damage.startswith('timeout'):
        generate = feasibility.generate

        def timed_out(*args, **kwargs):
            return {**generate(*args, **kwargs), 'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN'}

        monkeypatch.setattr(feasibility, 'generate', timed_out)
    job_id = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]},
        revision=workspace['revision'])['job']['id']
    assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, job_id)
        stage = db.get(m.JobFeasibilityResult, (job_id, job.attempts))
        assert stage and job.result is None
        assert stage.payload['comparison_complete'] is (not damage.startswith('timeout'))
        if damage.startswith('timeout'):
            flags = dict(comparison_complete=True, no_new_problems=True, new_or_worse_findings=[])
            summary = deepcopy(job.result_summary)
            summary['result'].update(flags)
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(result_summary=summary))
            if damage == 'timeout-both':
                stage.payload = {**stage.payload, **flags}
        elif damage == 'missing':
            db.delete(stage)
        elif damage == 'binding':
            stage.payload = {**stage.payload, 'bindings': []}
        else:
            stage.payload = {**stage.payload, 'input_fingerprint': 'other'}
    before = approval_state(h, policy, [job_id])
    shifts = h.detail(workspace)['shifts']
    review = h.get('approver', f"/api/policies/{policy['id']}/review")
    assert not review['ready'] and not review['can_decide']
    for acknowledged in (False, True):
        payload = {'reason': 'Check saved authority', 'check_job_ids': [job_id], 'acknowledge_unresolved': acknowledged}
        for many in (False, True):
            if many:
                refused = h.command('approver', 'policy.activate_many', {**payload, 'items': [
                    {'policy_id': policy['id'], 'expected_revision': policy['revision']}]}, status=409)
            else:
                refused = h.command('approver', 'policy.activate', payload, policy['id'], policy['revision'], status=409)
            assert refused['error']['code'] == 'RULE_INTRODUCES_CONFLICT'
    assert approval_state(h, policy, [job_id]) == before
    assert h.detail(workspace)['shifts'] == shifts

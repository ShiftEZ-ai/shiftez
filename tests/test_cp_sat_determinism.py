"""Deterministic CP-SAT model build verification, drift detection, and safe persistence (#4162)."""
import copy
from dataclasses import replace
import json
import logging
import os
import subprocess
import sys

import pytest

from apps.api.main import create_app
from packages.domain import cp_sat, cp_sat_determinism


DUTY = {'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T16:00:00+02:00'}


@pytest.fixture(autouse=True)
def clean_determinism_state():
    cp_sat_determinism.clear_recorded_determinism_state()
    yield
    cp_sat_determinism.clear_recorded_determinism_state()


def _two_person_snapshot(h):
    """A simple editable rota with two eligible synthetic people and one duty."""
    ws = h.shift(h.workspace('Synthetic deterministic rota'), people=[], **DUTY)['workspace']
    data = h.snapshot(ws)
    org_id = data['organisation']['id']
    dept_id = data['workspace']['department_id']
    ws_id = data['workspace']['id']
    return data, org_id, dept_id, ws_id


def test_healthy_deterministic_runs_match_and_record_no_drift(h):
    data, org_id, dept_id, ws_id = _two_person_snapshot(h)

    first = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)
    second = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)

    assert first['status'] == 'candidate_feasible'
    assert second['status'] == 'candidate_feasible'
    assert first['deterministic_build'] == second['deterministic_build']
    build = first['deterministic_build']
    assert len(build['input_hash']) == 64
    assert len(build['proto_hash']) == 64
    assert build['variables'] > 0
    assert build['constraints'] > 0
    assert 'determinism_drift' not in first
    assert 'determinism_drift' not in second
    assert cp_sat_determinism.recorded_drifts(organisation_id=org_id, department_id=dept_id, workspace_id=ws_id) == []


def test_nondeterministic_runs_skip_determinism_overhead(h):
    data, org_id, _, _ = _two_person_snapshot(h)

    result = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=False)

    assert result['status'] == 'candidate_feasible'
    assert 'deterministic_build' not in result
    assert 'determinism_drift' not in result
    assert cp_sat_determinism.recorded_drifts(organisation_id=org_id) == []
    assert len(cp_sat_determinism._DETERMINISTIC_BUILDS) == 0


def test_different_input_without_fingerprint_bump_has_no_false_positive_drift(h):
    data, org_id, _, _ = _two_person_snapshot(h)
    first = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)

    # Mutate a semantic input (adding a mandatory restriction) while leaving fingerprint untouched.
    mutated = copy.deepcopy(data)
    pid = sorted(mutated['people'])[0]
    mutated['policies'].append(h.policy({'kind': 'restriction'}, {'person_id': pid}))
    second = cp_sat.generate(mutated, 2, workers=1, deterministic=True)

    assert first['deterministic_build']['input_hash'] != second['deterministic_build']['input_hash']
    assert 'determinism_drift' not in second
    assert cp_sat_determinism.recorded_drifts(organisation_id=org_id) == []


def test_injected_divergent_deterministic_build_is_detected_saved_pii_free_and_tenant_isolated(h, monkeypatch, caplog):
    data, org_id, dept_id, ws_id = _two_person_snapshot(h)
    target_pid = sorted(data['people'])[0]
    target_sid = data['shifts'][0]['id']
    # Plant recognizable synthetic names/emails to verify zero PII leaks into drift diagnostics or logs.
    data['people'][target_pid]['name'] = 'Synthetic Person Alpha'
    data['people'][target_pid]['email'] = 'alpha@synthetic.invalid'

    baseline = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)
    assert 'determinism_drift' not in baseline

    # Simulate #4162: a second deterministic build of the exact same input spuriously refuses one eligible person.
    real_evidence = cp_sat.candidate_evidence

    def spurious_refusal(evidence_data, person_id, shift, *args, **kwargs):
        report = real_evidence(evidence_data, person_id, shift, *args, **kwargs)
        if person_id == target_pid and shift['id'] == target_sid:
            return {
                **report,
                'eligible_and_available': False,
                'exclusions': [{'code': 'RESTRICTION', 'rule_id': 'synthetic-rule-1', 'rule_revision': 1}],
            }
        return report

    monkeypatch.setattr(cp_sat, 'candidate_evidence', spurious_refusal)
    with caplog.at_level(logging.ERROR, logger='rota.solver'):
        divergent = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)

    drift = divergent.get('determinism_drift')
    assert drift is not None
    assert drift['source'] == 'in_process'
    assert drift['organisation_id'] == org_id
    assert drift['department_id'] == dept_id
    assert drift['workspace_id'] == ws_id
    assert drift['input_hash'] == baseline['deterministic_build']['input_hash']
    assert drift['baseline']['proto_hash'] == baseline['deterministic_build']['proto_hash']
    assert drift['observed']['proto_hash'] == divergent['deterministic_build']['proto_hash']
    assert drift['baseline']['proto_hash'] != drift['observed']['proto_hash']
    assert drift['variable_delta'] < 0
    assert drift['observed']['refused_choices_count'] == drift['baseline']['refused_choices_count'] + 1

    # Refused choices and exact diff pinpoint the spuriously refused person and session.
    expected_refusal = {
        'shift_id': target_sid,
        'person_id': target_pid,
        'codes': ['RESTRICTION'],
        'rule_ids': ['synthetic-rule-1'],
    }
    assert expected_refusal in drift['refused_choices']
    assert drift['refused_choices_diff']['only_in_observed'] == [expected_refusal]
    assert drift['refused_choices_diff']['only_in_baseline'] == []

    # Saved in the tenant-scoped in-process store and strictly isolated from other organisations.
    saved = cp_sat_determinism.recorded_drifts(organisation_id=org_id, department_id=dept_id, workspace_id=ws_id)
    assert len(saved) == 1
    assert saved[0]['input_hash'] == drift['input_hash']
    assert saved[0]['refused_choices'] == drift['refused_choices']
    assert cp_sat_determinism.recorded_drifts(organisation_id='other-org-id') == []
    with pytest.raises(ValueError):
        cp_sat_determinism.recorded_drifts(organisation_id=None)

    # Another tenant running with an identical input never collides with org_id's baseline.
    other_tenant = copy.deepcopy(data)
    other_tenant['organisation'] = {**other_tenant['organisation'], 'id': 'other-org-id'}
    other_result = cp_sat.generate(other_tenant, 2, workers=1, deterministic=True)
    assert 'determinism_drift' not in other_result
    assert cp_sat_determinism.recorded_drifts(organisation_id='other-org-id') == []

    # Zero PII in saved diagnostic payload and structured log.
    serialized = json.dumps(drift, sort_keys=True)
    assert 'Synthetic Person Alpha' not in serialized
    assert 'alpha@synthetic.invalid' not in serialized
    drift_logs = [rec for rec in caplog.records if rec.message == 'cp_sat_deterministic_model_drift']
    assert len(drift_logs) == 1
    assert drift_logs[0].input_hash == drift['input_hash']
    assert drift_logs[0].organisation_id == org_id
    assert 'Synthetic Person Alpha' not in repr(drift_logs[0].__dict__)


def test_worker_detects_and_persists_cross_process_determinism_drift(h, monkeypatch):
    """Two separate worker processes (empty in-process cache) building different models from the same input."""
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.clients.clear()

    ws = h.shift(h.workspace('Synthetic cross-process drift'), people=[], **DUTY)['workspace']
    snap = h.snapshot(ws)
    target_pid = sorted(snap['people'])[0]
    target_sid = snap['shifts'][0]['id']

    real_generate = cp_sat.generate
    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, *args, **kwargs: real_generate(
        snapshot, 2, workers=1, deterministic=True,
        **{k: v for k, v in kwargs.items() if k not in {'workers', 'deterministic'}},
    ))

    # First deterministic job establishes the baseline in jobs.result.
    job1 = h.command('coordinator', 'job.create', {'workspace_id': ws['id'], 'kind': 'generation'},
                     revision=h.detail(ws)['workspace']['revision'])['job']
    h.process_jobs()
    first = h.get('coordinator', '/api/jobs/' + job1['id'])['job']
    assert first['status'] == 'succeeded', first
    assert 'deterministic_build' in first['result']
    assert 'determinism_drift' not in first['result']

    # Simulate a fresh worker process (clear in-process ledger) and a healthy repeat -> zero drift.
    cp_sat_determinism.clear_recorded_determinism_state()
    job2 = h.command('coordinator', 'job.create', {'workspace_id': ws['id'], 'kind': 'generation'},
                     revision=h.detail(ws)['workspace']['revision'])['job']
    h.process_jobs()
    healthy = h.get('coordinator', '/api/jobs/' + job2['id'])['job']
    assert healthy['status'] == 'succeeded', healthy
    assert healthy['result']['deterministic_build'] == first['result']['deterministic_build']
    assert 'determinism_drift' not in healthy['result']

    # Simulate a fresh worker process where one eligible choice is spuriously refused.
    cp_sat_determinism.clear_recorded_determinism_state()
    real_evidence = cp_sat.candidate_evidence

    def spurious_refusal(evidence_data, person_id, shift, *args, **kwargs):
        report = real_evidence(evidence_data, person_id, shift, *args, **kwargs)
        if person_id == target_pid and shift['id'] == target_sid:
            return {
                **report,
                'eligible_and_available': False,
                'exclusions': [{'code': 'UNAVAILABLE', 'record_id': 'synthetic-abs-1'}],
            }
        return report

    monkeypatch.setattr(cp_sat, 'candidate_evidence', spurious_refusal)
    job3 = h.command('coordinator', 'job.create', {'workspace_id': ws['id'], 'kind': 'generation'},
                     revision=h.detail(ws)['workspace']['revision'])['job']
    h.process_jobs()
    drifted = h.get('coordinator', '/api/jobs/' + job3['id'])['job']
    assert drifted['status'] == 'succeeded', drifted
    drift = drifted['result'].get('determinism_drift')
    assert drift is not None
    assert drift['source'] == 'cross_process'
    assert drift['baseline_job_id'] == job2['id']
    assert drift['input_hash'] == first['result']['deterministic_build']['input_hash']
    assert drift['variable_delta'] < 0
    assert {
        'shift_id': target_sid,
        'person_id': target_pid,
        'codes': ['UNAVAILABLE'],
        'rule_ids': [],
    } in drift['refused_choices']


def test_supervisable_sessions_and_focus_order_are_invariant_across_hash_seeds():
    """Real cp_sat_goals.add_score_goals (supervisable_sessions) must produce identical model protos across PYTHONHASHSEED."""
    script = """
import json
from ortools.sat.python import cp_model
from packages.domain import cp_sat_determinism, cp_sat_goals

# Minimal synthetic data exercising cp_sat_goals.add_score_goals with share_by='supervisable_sessions'.
sup_ids = [f'sup-{i:02d}' for i in range(8)]
trn_ids = [f'trn-{i:02d}' for i in range(2)]
all_ids = sup_ids + trn_ids
start, end = '2026-10-04T08:00:00+00:00', '2026-10-04T16:00:00+00:00'
shift = {
    'id': 's1', 'start': start, 'end': end, 'service_ids': ['svc1'],
    'assignment_type_id': 't1', 'type_revision': 1, 'locked': False, 'participants': [],
    'type_snapshot': {'id': 't1', 'department_id': 'd1', 'definition': {
        'requirements': [{'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': None, 'maximum': None, 'capabilities': []}],
        'supervision': {'trainee_category_ids': ['cat-trn'], 'capability_id': 'cap-sup', 'trainees_per_supervisor': 1, 'require_pairing': True},
    }},
}
policy = {
    'id': 'goal-1', 'name': 'Synthetic supervision fairness', 'department_id': 'd1',
    'status': 'active', 'active': True, 'revision': 1,
    'definition': {
        'severity': 'advisory', 'strength': 'medium', 'scope': {},
        'rule': {'kind': 'balance_goal', 'metric': 'supervision', 'aim': 'equal_share',
                 'period': 'rota', 'share_by': 'supervisable_sessions', 'comparison': 'within_group'},
    },
}
data = {
    'organisation': {'id': 'org-1', 'timezone': 'UTC', 'week_start': 0},
    'department': {'id': 'd1', 'weekend_days': [4, 5]},
    'departments': {'d1': {'id': 'd1', 'weekend_days': [4, 5]}},
    'workspace': {'id': 'ws-1', 'department_id': 'd1', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'status': 'draft'},
    'people': {pid: {'id': pid, 'active': True} for pid in all_ids},
    'memberships': [
        {'id': f'm-{pid}', 'person_id': pid, 'department_id': 'd1',
         'category_id': 'cat-sup' if pid in sup_ids else 'cat-trn', 'starts_on': '2020-01-01', 'ends_on': None}
        for pid in all_ids
    ],
    'eligibilities': [
        {'id': f'e-{pid}', 'person_id': pid, 'service_id': 'svc1', 'starts_on': '2020-01-01', 'ends_on': None}
        for pid in all_ids
    ],
    'grants': [
        {'id': f'g-{pid}', 'person_id': pid, 'department_id': 'd1', 'capability_id': 'cap-sup',
         'service_id': None, 'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False}
        for pid in sup_ids
    ],
    'categories': {'cat-sup': {'id': 'cat-sup'}, 'cat-trn': {'id': 'cat-trn'}},
    'capabilities': {'cap-sup': {'id': 'cap-sup'}},
    'services': {'svc1': {'id': 'svc1', 'department_id': 'd1'}},
    'locations': {},
    'programmes': {}, 'programme_memberships': [], 'cohorts': {}, 'rotations': [], 'rotation_types': {},
    'availability': [], 'date_sets': {}, 'tags': {}, 'mentorships': [],
    'types': {'t1': shift['type_snapshot']},
    'shifts': [shift],
    'policies': [policy],
    'focus_ids': ['s1'],
}
model = cp_model.CpModel()
choices = {('s1', pid): model.new_bool_var(f's1:{pid}') for pid in all_ids}
participants = {
    ('s1', pid): {'id': f'a-{pid}', 'person_id': pid, 'start': start, 'end': end,
                  'participation': 'supervisor' if pid in sup_ids else 'trainee', 'overtime': False}
    for pid in all_ids
}
pairings = {('s1', tid, sid): model.new_bool_var(f'pair:{tid}:{sid}') for tid in trn_ids for sid in sup_ids}
cp_sat_goals.add_score_goals(model, data, choices, participants, {}, pairings, {'s1'}, {'low': 1, 'medium': 2, 'high': 4})
print(json.dumps(cp_sat_determinism.model_fingerprint(model), sort_keys=True))
"""
    outputs = []
    for seed in ('1', '42', '99991', '314159'):
        env = {**os.environ, 'PYTHONHASHSEED': seed}
        proc = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, check=True, env=env)
        outputs.append(proc.stdout.strip())
    assert len(set(outputs)) == 1, outputs


def test_proto_inspection_runtime_error_logs_pii_free_warning_and_never_crashes_generation(h, monkeypatch, caplog):
    data, org_id, _, _ = _two_person_snapshot(h)
    secret_detail = 'Synthetic Secret Proto Detail'

    class _ExplodingProtoProxy:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

        def __str__(self):
            raise RuntimeError(secret_detail)

    class _ModelProxy:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        @property
        def proto(self):
            return _ExplodingProtoProxy(self._wrapped.proto)

    real_observe = cp_sat_determinism.observe_deterministic_build
    monkeypatch.setattr(
        cp_sat_determinism,
        'observe_deterministic_build',
        lambda snapshot, options, model, evidence, **kwargs: real_observe(
            snapshot, options, _ModelProxy(model), evidence, **kwargs
        ),
    )

    with caplog.at_level(logging.WARNING, logger='rota.solver'):
        result = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)

    assert result['status'] == 'candidate_feasible'
    assert 'deterministic_build' not in result
    assert 'determinism_drift' not in result
    assert len(cp_sat_determinism._DETERMINISTIC_BUILDS) == 0
    assert len(cp_sat_determinism._DETERMINISTIC_DRIFTS) == 0
    assert cp_sat_determinism.recorded_drifts(organisation_id=org_id) == []
    warnings = [rec for rec in caplog.records if rec.message == 'cp_sat_model_fingerprint_unavailable']
    assert len(warnings) == 1
    assert warnings[0].error_code == 'RuntimeError'
    assert secret_detail not in repr(warnings[0].__dict__)

    # Any unexpected exception inside observe_deterministic_build also degrades cleanly without crashing.
    caplog.clear()
    monkeypatch.setattr(cp_sat_determinism, 'observe_deterministic_build', real_observe)

    def _boom(_evidence):
        raise RuntimeError(secret_detail)

    monkeypatch.setattr(cp_sat_determinism, 'extract_refused_choices', _boom)
    with caplog.at_level(logging.WARNING, logger='rota.solver'):
        fallback = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)

    assert fallback['status'] == 'candidate_feasible'
    assert 'deterministic_build' not in fallback
    assert 'determinism_drift' not in fallback
    obs_warnings = [rec for rec in caplog.records if rec.message == 'cp_sat_determinism_observation_unavailable']
    assert len(obs_warnings) == 1
    assert obs_warnings[0].error_code == 'RuntimeError'
    assert secret_detail not in repr(obs_warnings[0].__dict__)


def test_input_serialization_error_logs_pii_free_warning_and_never_crashes_generation(h, caplog):
    data, org_id, _, _ = _two_person_snapshot(h)
    secret_detail = 'Synthetic Secret Input Detail'

    class _ExplodingValue:
        def __str__(self):
            raise RuntimeError(secret_detail)

        def __repr__(self):
            raise RuntimeError(secret_detail)

    # Direct hashing of an unserializable value, a set containing one, and a circular reference all fail closed.
    with caplog.at_level(logging.WARNING, logger='rota.solver'):
        assert cp_sat_determinism.deterministic_input_hash({'bad': _ExplodingValue()}, {}) is None
        assert cp_sat_determinism.deterministic_input_hash({'bad_set': {_ExplodingValue()}}, {}) is None
        cyclic: dict = {}
        cyclic['self'] = cyclic
        assert cp_sat_determinism.deterministic_input_hash(cyclic, {}) is None

    hash_warnings = [rec for rec in caplog.records if rec.message == 'cp_sat_deterministic_input_hash_unavailable']
    assert [rec.error_code for rec in hash_warnings] == ['RuntimeError', 'RuntimeError', 'ValueError']
    for rec in hash_warnings:
        assert secret_detail not in repr(rec.__dict__)

    # End-to-end deterministic generation must still succeed when an opaque snapshot value fails serialization.
    caplog.clear()
    broken_snapshot = copy.deepcopy(data)
    broken_snapshot['_round_breaches'] = _ExplodingValue()
    with caplog.at_level(logging.WARNING, logger='rota.solver'):
        result = cp_sat.generate(broken_snapshot, 2, workers=1, deterministic=True)

    assert result['status'] == 'candidate_feasible'
    assert 'deterministic_build' not in result
    assert 'determinism_drift' not in result
    assert len(cp_sat_determinism._DETERMINISTIC_BUILDS) == 0
    assert len(cp_sat_determinism._DETERMINISTIC_DRIFTS) == 0
    assert cp_sat_determinism.recorded_drifts(organisation_id=org_id) == []
    gen_warnings = [rec for rec in caplog.records if rec.message == 'cp_sat_deterministic_input_hash_unavailable']
    assert len(gen_warnings) == 1
    assert gen_warnings[0].error_code == 'RuntimeError'
    assert secret_detail not in repr(gen_warnings[0].__dict__)


def test_missing_or_blank_organisation_id_fails_closed_for_determinism_caches(h, monkeypatch):
    from ortools.sat.python import cp_model

    data, _, dept_id, ws_id = _two_person_snapshot(h)
    target_pid = sorted(data['people'])[0]
    target_sid = data['shifts'][0]['id']
    real_evidence = cp_sat.candidate_evidence

    def spurious_refusal(evidence_data, person_id, shift, *args, **kwargs):
        report = real_evidence(evidence_data, person_id, shift, *args, **kwargs)
        if person_id == target_pid and shift['id'] == target_sid:
            return {
                **report,
                'eligible_and_available': False,
                'exclusions': [{'code': 'RESTRICTION', 'rule_id': 'synthetic-rule-unscoped', 'rule_revision': 1}],
            }
        return report

    # Direct observation with completely omitted 'organisation' must neither write nor read shared caches.
    bare_snapshot = {'department': {'id': dept_id}, 'workspace': {'id': ws_id}}
    assert cp_sat_determinism.tenant_scope(bare_snapshot) == (None, dept_id, ws_id)
    bare_model = cp_model.CpModel()
    bare_model.new_bool_var('x')
    build_a, drift_a = cp_sat_determinism.observe_deterministic_build(bare_snapshot, {}, bare_model, [])
    assert isinstance(build_a, dict)
    assert drift_a is None
    assert len(cp_sat_determinism._DETERMINISTIC_BUILDS) == 0
    assert len(cp_sat_determinism._DETERMINISTIC_DRIFTS) == 0

    # Even if a bogus (None, ...) key existed in _DETERMINISTIC_BUILDS, missing org_id must never read it.
    poisoned_key = ((None, dept_id, ws_id), build_a['input_hash'])
    cp_sat_determinism._DETERMINISTIC_BUILDS[poisoned_key] = (
        {**build_a, 'variables': build_a['variables'] + 99, 'proto_hash': '0' * 64},
        (),
    )
    try:
        build_b, drift_b = cp_sat_determinism.observe_deterministic_build(bare_snapshot, {}, bare_model, [])
        assert build_b == build_a
        assert drift_b is None
        assert len(cp_sat_determinism._DETERMINISTIC_DRIFTS) == 0
    finally:
        cp_sat_determinism.clear_recorded_determinism_state()

    # End-to-end generation with omitted, None, empty, or whitespace organisation_id never writes or reads caches.
    for org_override in ('omit_id', {'id': None}, {'id': ''}, {'id': '   '}):
        unscoped = copy.deepcopy(data)
        if org_override == 'omit_id':
            unscoped['organisation'].pop('id', None)
        else:
            unscoped['organisation'] = {**unscoped['organisation'], **org_override}

        assert cp_sat_determinism.tenant_scope(unscoped)[0] is None

        monkeypatch.setattr(cp_sat, 'candidate_evidence', real_evidence)
        first = cp_sat.generate(copy.deepcopy(unscoped), 2, workers=1, deterministic=True)
        assert first['status'] == 'candidate_feasible'
        assert isinstance(first.get('deterministic_build'), dict)
        assert 'determinism_drift' not in first
        assert len(cp_sat_determinism._DETERMINISTIC_BUILDS) == 0
        assert len(cp_sat_determinism._DETERMINISTIC_DRIFTS) == 0

        monkeypatch.setattr(cp_sat, 'candidate_evidence', spurious_refusal)
        second = cp_sat.generate(copy.deepcopy(unscoped), 2, workers=1, deterministic=True)
        assert second['status'] == 'candidate_feasible'
        assert isinstance(second.get('deterministic_build'), dict)
        assert 'determinism_drift' not in second
        assert len(cp_sat_determinism._DETERMINISTIC_BUILDS) == 0
        assert len(cp_sat_determinism._DETERMINISTIC_DRIFTS) == 0

    with pytest.raises(ValueError):
        cp_sat_determinism.recorded_drifts(organisation_id='')
    with pytest.raises(ValueError):
        cp_sat_determinism.recorded_drifts(organisation_id='   ')


"""Least-used-lead scoring must not read search-only protection as a saved booking's own protection."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from packages.domain import cp_sat, score
from packages.domain.proposal_reconciliation import overlay
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate
from .test_allocation_quality import single_trainee_round
from .test_autosched_completion_p0 import clock, slow_completion_control, stopped_coupled_result
from .test_generation_population import create, scope
from .test_participation_segments import at
from .test_round_saved_score import draft_score, lead_turn_duties, preferences
from .test_staff_wishes import department_settings


def lead_warnings(validation):
    return [(f['shift_id'], f['person_id']) for f in validation['findings'] if f['code'] == 'LEAD_TURNS_PREFERENCE']


def later_lead_turn(h, w, typ, lead, alternative, alternative_fixed):
    """Two lead duties led by one person; the second also has a qualified alternative with fewer turns."""
    for day in ('2026-10-05', '2026-10-06'):
        hours = {'start': at('08:00', day), 'end': at('12:00', day)}
        roster = [{**hours, 'person_id': lead, 'team_lead': True, 'fixed': False}]
        if day == '2026-10-06':
            roster.append({**hours, 'person_id': alternative, 'fixed': alternative_fixed})
        later = h.shift(w, typ=typ, people=roster, **hours)
        w = later['workspace']
    return later


@pytest.mark.parametrize('alternative_fixed', [False, True], ids=['movable', 'fixed'])
def test_minimum_repair_live_score_and_target_use_saved_protection(h, monkeypatch, alternative_fixed):
    """G1: the repair's temporary freeze must not raise its live score above the saved score."""
    from packages.domain import generation
    from .test_generation_apply_scale import completed_proposal
    from .test_round_participation import extra_supervisor

    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': preferences('rebalance')},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited=False)
    short = extra_supervisor(h)
    h.command('coordinator', 'availability.record', {'person_id': short, 'kind': 'recorded_leave',
        'start': at('08:00'), 'end': at('12:00'), 'private_reason': 'Synthetic absence'})
    duty = h.configure('assignment_types', {'name': 'Quota repair duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 6, 'maximum': 6}]}})['record']['id']
    h.policy({'kind': 'block_quota', 'comparison': 'minimum', 'amount': 1, 'metric': 'duties',
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': short})
    led = lead_turn_duties(h, first['person_id'], second['person_id'])
    h.policy({'kind': 'restriction'}, {'person_id': short, 'assignment_type_id': led})
    a = h.shift(h.workspace(), typ=typ, people=[first, second, {**seat, 'fixed': True}])
    c = h.shift(a['workspace'], at('14:00'), at('18:00'), typ=duty, people=[first['person_id']])
    later = later_lead_turn(h, c['workspace'], led, first['person_id'], second['person_id'], alternative_fixed)
    data = h.snapshot(later['workspace'])
    defaults = data['department']['generation_defaults']
    data.update(generation_defaults=defaults,
                generation_options={**defaults, 'diagnostic_seconds': 5, 'target_score': 90})
    before = score.schedule_score(data, evaluate(data), defaults)
    existing = sum(len(s['participants']) for s in data['shifts'])
    partial = {'status': 'candidate_with_gaps', 'input_fingerprint': data['fingerprint'],
               'additions': [], 'removals': [], 'summary': {'score_before': before,
               'existing_assignments': existing, 'changes_kept': existing}}
    partial['validation'] = evaluate(overlay(data, partial, [], []))
    assert generation.deficit_score(partial['validation']) == (5, 1, 0)
    expected = [] if alternative_fixed else [(later['shift_id'], first['person_id'])]
    assert lead_warnings(partial['validation']) == expected

    updates, reasons = [], []

    class ObservedControl(SolverControl):
        def target_stop_reason(self, objective, best_bound):
            reason = super().target_stop_reason(objective, best_bound)
            reasons.append(reason)
            return reason

    real = cp_sat.generate

    def observed(snapshot, *args, cancelled=None, **kwargs):
        assert '_control' not in kwargs
        return real(snapshot, *args, cancelled=cancelled, _control=ObservedControl(updates.append, cancelled), **kwargs)

    monkeypatch.setattr(cp_sat, 'generate', observed)
    repaired = generation.repair_minima(data, partial, 5, deterministic=True)
    monkeypatch.setattr(cp_sat, 'generate', real)

    assert repaired.get('summary', {}).get('score_saved'), (reasons, repaired.get('stop_reason'))
    saved = score.progress_score(repaired['summary']['score_saved'])
    live = [u['best_score']['total'] for u in updates if u.get('stage') == 'improving' and u.get('best_score')]
    assert live, updates
    assert set(live) == {saved['total']}, (live, saved)
    assert reasons and ('target_score' in reasons) <= (saved['total'] >= 90), (reasons, live, saved)
    assert repaired['minimum_repair']['added'] == 1
    assert lead_warnings(repaired['validation']) == expected
    # The summary's saved score is the score of the independently reloaded draft.
    job = completed_proposal(h, later['workspace'], repaired['additions'], generation_options={'mode': 'rebalance'})
    w = later['workspace']
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Save the repaired candidate'}, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    draft = h.snapshot(w)
    assert draft_score(draft) == saved
    assert lead_warnings(evaluate(draft)) == expected


@pytest.mark.parametrize('population', [None, 'keep_existing'])
def test_scoped_run_scores_lead_preference_as_reloaded_draft(cp_sat_engine, monkeypatch, population):
    """G2: run protection is not a saved booking's protection, so the summary must match the reloaded draft."""
    from .clock_support import freeze_clock
    from datetime import datetime

    h = cp_sat_engine
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': preferences('fill_gaps')},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    _, lead, alternative = h.seed['people']
    typ = lead_turn_duties(h, lead, alternative)
    later = later_lead_turn(h, h.workspace(), typ, lead, alternative, alternative_fixed=False)
    w = later['workspace']
    current = h.snapshot(w)
    assert lead_warnings(evaluate(current)) == [(later['shift_id'], lead)]
    before = draft_score(current)
    assert before['components']['preferences'] < 1
    audience = scope('person_ids', alternative) if population else None
    job = create(h, w, audience, generation_options={'mode': 'fill_gaps', 'target_score': 90})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        result = db.get(m.Job, job['id']).result
    assert result['status'] == 'candidate_feasible', result
    assert score.progress_score(result['summary']['score_before']) == before
    if result['additions'] or result['removals']:
        reply = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
            'reason': 'Save the lead turns'}, revision=w['revision'])
        assert reply['reconciliation']['status'] == 'applied'
    draft = h.snapshot(w)
    saved = draft_score(draft)
    assert score.progress_score(result['summary']['score_saved']) == saved
    # The live score that drives the target stop is the saved rota's score, not the protected run's.
    assert (result['stop_reason'] == 'target_score') <= (saved['total'] >= 90), (result['stop_reason'], saved)
    if not (result['additions'] or result['removals']):
        assert lead_warnings(evaluate(draft)) == [(later['shift_id'], lead)]


def fairness_draft(h, monkeypatch):
    from datetime import datetime
    from .clock_support import freeze_clock

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    defaults = preferences('fill_gaps')
    defaults['scoring']['weights'] = {name: int(name == 'fairness') for name in score.COMPONENTS}
    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': defaults},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    _, lead, alternative = h.seed['people']
    typ = lead_turn_duties(h, lead, alternative)
    later = later_lead_turn(h, h.workspace(), typ, lead, alternative, alternative_fixed=False)
    return later, typ, lead, alternative


@pytest.mark.parametrize('gap', [False, True], ids=['empty', 'applied'])
def test_scoped_fairness_at_target_comparison_and_reload(cp_sat_engine, monkeypatch, gap, record_property):
    h = cp_sat_engine
    later, typ, lead, alternative = fairness_draft(h, monkeypatch)
    w = later['workspace']
    if gap:
        open_duty = h.shift(w, at('08:00', '2026-10-07'), at('12:00', '2026-10-07'), typ=typ, people=[])
        w = open_duty['workspace']
    current = h.snapshot(w)
    before = draft_score(current)
    assert 0 < before['components']['fairness'] <= 1
    assert 'applied_planning_population' not in current
    live, comparisons = [], []

    class ObservedControl(SolverControl):
        def incumbent_score(self, solution):
            update = super().incumbent_score(solution)
            if update.get('best_score'):
                live.append(update['best_score'])
            return update

        def target_stop_reason(self, objective, best_bound):
            reason = super().target_stop_reason(objective, best_bound)
            comparisons.append((self.best_score, reason))
            return reason

    job = create(h, w, scope('person_ids', alternative), generation_options={'target_score': 90},
                 session_ids=[(open_duty if gap else later)['shift_id']])
    monkeypatch.setattr(cp_sat, 'SolverControl', ObservedControl)
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        result = db.get(m.Job, job['id']).result
    assert result['status'] == 'candidate_feasible', result
    assert not result['removals']
    assert score.progress_score(result['summary']['score_before']) == before
    payload = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Check scoped lead assignments'}
    if gap:
        [addition] = result['additions']
        assert addition['shift_id'] == open_duty['shift_id']
        assert addition['participant']['person_id'] == alternative and addition['participant']['team_lead']
        reply = h.command('coordinator', 'generation.apply', payload, revision=w['revision'])
        assert reply['reconciliation']['status'] == 'applied'
    else:
        assert result['additions'] == []
        rejected = h.command('coordinator', 'generation.apply', payload, revision=w['revision'], status=422)
        assert rejected['error']['code'] == 'NO_ADDITIONS'
    draft = h.snapshot(w)
    saved = draft_score(draft)
    if gap:
        assert draft['applied_planning_population'] == [alternative]
        assert saved['total'] >= 90
    else:
        assert 'applied_planning_population' not in draft
        assert saved == before and saved['total'] < 90
        assert lead_warnings(evaluate(draft)) == [(later['shift_id'], lead)]
    record_property('score_before', before['total'])
    record_property('score_reloaded', saved['total'])
    record_property('target_comparisons', str(comparisons))
    assert score.progress_score(result['summary']['score_saved']) == saved
    assert live and all(value == saved for value in live), (live, saved)
    assert comparisons and all(total == saved['total'] for total, _ in comparisons), comparisons
    assert any(reason == 'target_score' for _, reason in comparisons) == gap, comparisons
    assert gap or result['stop_reason'] != 'target_score'


def test_group_footer_distinguishes_lead_edits_with_identical_attendance(h, monkeypatch):
    from ortools.sat.python import cp_model
    from packages.contracts.schemas import GenerationOptions

    later, _, lead, alternative = fairness_draft(h, monkeypatch)
    sid = later['shift_id']
    draft = {**h.snapshot(later['workspace']), 'applied_planning_population': [lead]}
    defaults = draft['department']['generation_defaults']
    launch = {**draft, 'generation_defaults': defaults, 'generation_options': {**defaults, 'mode': 'rebalance'},
              'generation_session_ids': [sid], 'planning_population': {sid: [lead, alternative]}}
    options = GenerationOptions.model_validate(launch['generation_options'])
    prepared = cp_sat._prepare(launch, 5, 1, SolverControl(), options, False, False, deterministic=True)
    for chosen in (lead, alternative):
        model = prepared['model'].clone()
        for pid in (lead, alternative):
            model.add(prepared['choices'][sid, pid] == 1)
            model.add(prepared['lead_vars'][sid, pid] == int(pid == chosen))
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        assert solver.solve(model) == cp_model.OPTIMAL
        values = list(solver.response_proto.solution)
        assignments = cp_sat.checkpoint_assignments(prepared, values)
        candidate = cp_sat.checkpoint_candidate(launch, prepared, values, assignments)
        count = 0 if chosen == lead else 2
        assert len(candidate['additions']) == len(candidate['removals']) == count
        after = overlay(draft, candidate, range(count), range(count))
        if count:
            after['applied_planning_population'] = sorted([lead, alternative])
        expected = draft_score(after)
        assert (expected == draft_score(draft)) == (chosen == lead)
        assert score.compiled_progress_score(prepared['score_program'], values, prepared['scoring']) == expected


def test_scoped_legacy_footer_falls_back_to_current_draft_with_prior_pass(h, monkeypatch):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import solver_resume

    later, _, lead, alternative = fairness_draft(h, monkeypatch)
    draft = {**h.snapshot(later['workspace']), 'applied_planning_population': [lead]}
    before = draft_score(draft)
    defaults = draft['department']['generation_defaults']
    launch = {**draft, 'generation_defaults': defaults, 'generation_options': {**defaults, 'target_score': 90},
              'generation_scope': scope('person_ids', alternative), 'generation_session_ids': [later['shift_id']]}
    combined = {**draft, 'applied_planning_population': sorted([lead, alternative])}
    assert before['components']['fairness'] != draft_score(combined)['components']['fairness']
    options = GenerationOptions.model_validate(launch['generation_options'])
    prepared = cp_sat._prepare(launch, 5, 1, SolverControl(), options, False, False, deterministic=True)
    prepared['score_program'].pop('scoped_edits')
    key = solver_resume.resume_key(launch, options, False, False)
    legacy = solver_resume.prepared_state(key, prepared)
    updates = []
    result = cp_sat.generate(launch, 5, workers=1, deterministic=True, resume_state=legacy, progress=updates.append)
    assert result['preparation_reused'] and result['status'] == 'candidate_feasible'
    assert not result['additions'] and not result['removals']
    assert updates[0]['best_score'] is None
    assert not any(row.get('best_score') for row in updates if row['stage'] == 'improving')
    assert result['stop_reason'] != 'target_score'
    assert score.progress_score(result['summary']['score_saved']) == before
    assert launch['applied_planning_population'] == [lead]


@pytest.mark.parametrize('gap', [False, True], ids=['empty', 'filled'])
def test_stopped_coupled_pass_scores_only_projected_edits(gap, clock, monkeypatch):
    """The joint witness can name a new audience even when this group saves nothing."""
    from .test_preparation_commitments import snapshot

    draft = snapshot(sessions=3, people=3)
    first, second, incoming = draft['people']
    draft['policies'] = [p for p in draft['policies'] if p['kind'] == 'balance_goal']
    draft['applied_planning_population'] = [first, second]
    defaults = preferences('fill_gaps')
    defaults['scoring']['weights'] = {name: int(name == 'fairness') for name in score.COMPONENTS}
    draft['department']['generation_defaults'] = defaults
    seats = draft['shifts'][0]['participants']
    for index, duty in enumerate(draft['shifts']):
        duty['revision'] = 1
        duty['participants'] = [{**seat, 'id': f'seat-{index}-{pid}', 'person_id': pid,
                                 'start': duty['start'], 'end': duty['end'], 'overtime': False}
                                for seat, pid in zip(seats, (first, second))]
    if gap:
        draft['shifts'][-1]['type_snapshot']['definition']['requirements'][0]['minimum'] = 3
    before = draft_score(draft)
    combined = sorted(draft['people'])
    assert draft_score({**draft, 'applied_planning_population': combined}) != before
    launch = {**draft, 'generation_defaults': defaults, 'generation_options': defaults,
              'planning_group_id': 'synthetic', 'lookahead': 'coupled',
              'generation_scope': scope('person_ids', incoming),
              'planning_population': {sid: [incoming] for sid in draft['focus_ids']}}
    result = stopped_coupled_result(launch, slow_completion_control(clock, monkeypatch), clock, monkeypatch)
    assert not result['removals'] and len(result['additions']) == int(gap)
    after = overlay(draft, result, range(int(gap)), [])
    if gap:
        assert result['additions'][0]['participant']['person_id'] == incoming
        after['applied_planning_population'] = combined
    assert score.progress_score(result['summary']['score_before']) == before
    assert score.progress_score(result['summary']['score_saved']) == draft_score(after)

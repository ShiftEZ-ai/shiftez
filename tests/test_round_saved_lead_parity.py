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

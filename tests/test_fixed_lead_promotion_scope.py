"""A fixed usual assignee named team lead keeps the same booking under a population run and on a supervised duty."""
from dataclasses import replace
from uuid import uuid4

import pytest

from apps.api.main import create_app
from apps.api.services import jobs
from apps.worker.main import process_one
from packages.domain import cp_sat, generation
from packages.domain.validation import evaluate, finding_observations
from scripts.golden_scenarios import load_pack
from tests.golden_cache import compiled_golden_harness
from tests.scheduler_departments import apply
from tests.test_team_lead import lead_type, only_lead_capable

LEAD = next(spec for spec in load_pack() if spec['id'] == 'A-LEAD-01')
START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'


def population(person, protection):
    return {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]},
            'protection': protection}


def use_engine(h, engine):
    for client in h.clients.values():
        client.close()
    h.clients.clear()
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, generation_engine=engine)
    h.app = create_app(h.settings)


@pytest.mark.parametrize('engine', ['legacy', 'cp_sat'])
def test_population_run_that_replaces_work_promotes_the_fixed_assignee_in_place(
        tmp_path_factory, database_template, monkeypatch, engine):
    with compiled_golden_harness(tmp_path_factory, database_template, LEAD) as (h, compiled):
        use_engine(h, engine)
        ids = compiled['ids']
        workspace = h.refresh_draft_baseline(h.detail(compiled['workspace'])['workspace'])
        [duty] = [row for row in h.detail(workspace)['shifts'] if row.get('series_id') == ids['lead_series']]
        [original] = duty['participants']
        assert original['fixed'] and not original['team_lead'] and original['person_id'] == ids['p0']

        def run(protection):
            job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': workspace['id'],
                'generation_options': {'mode': 'rebalance'}, 'session_ids': [duty['id']],
                'generation_scope': population(ids['p0'], protection)}, revision=workspace['revision'])['job']
            while process_one(h.app.state.engine, solver_workers=1):
                pass
            return job, h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']

        # Keeping existing work protects the usual assignee's booking, lead flag included.
        _, kept = run('keep_existing')
        assert kept['generation_scope']['protection'] == 'keep_existing'
        assert not kept['removals'] and not kept['additions'] and kept['status'] != 'candidate_feasible'

        job, proposal = run('rebalance_selected')
        assert proposal['generation_scope']['protection'] == 'rebalance_selected'
        assert proposal['status'] == 'candidate_feasible'
        [addition] = proposal['additions']
        [removal] = proposal['removals']
        assert addition['participant']['id'] == removal['assignment_id'] == original['id']
        payload = {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply reviewed population lead'}
        # Without the recognised promotion, the scoped apply check refuses the fixed booking.
        with monkeypatch.context() as patched:
            patched.setattr(jobs, 'recurring_lead_promotions', lambda snapshot, result: {})
            refused = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'], status=409)
        assert refused['error']['code'] == 'PROTECTED_ASSIGNMENT'
        workspace = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])['workspace']
        [applied] = [row for row in h.detail(workspace)['shifts'] if row['id'] == duty['id']]
        assert applied['participants'] == [{**original, 'team_lead': True, 'revision': original['revision'] + 1}]


@pytest.mark.parametrize('engine', [generation.generate, cp_sat.generate])
def test_supervised_fixed_supervisor_is_promoted_without_changing_the_trainee_pairing(h, engine):
    trainee, supervisor = h.seed['people'][:2]
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    typ = lead_type(h, requirements=[{'minimum': 1, 'maximum': 2}], supervision={
        'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
        'trainees_per_supervisor': 1, 'require_pairing': True})
    w = h.shift(h.workspace(), typ=typ, people=[
        {'person_id': trainee, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': supervisor, 'start': START, 'end': END, 'participation': 'supervisor'}])['workspace']
    data = only_lead_capable(h.snapshot(w), supervisor)
    data['generation_options'] = {'mode': 'rebalance'}
    [duty] = data['shifts']
    duty.update(series_id=str(uuid4()), series_snapshot={'definition': {
        'usual_assignees_fixed': True, 'default_person_ids': [trainee, supervisor]}})
    for row in duty['participants']:
        row['fixed'] = True
    booked = {row['person_id']: dict(row) for row in duty['participants']}
    assert booked[trainee]['supervisor_person_id'] == supervisor and not booked[supervisor]['team_lead']
    assert {f['code'] for f in finding_observations(evaluate(data)) if f['severity'] == 'error'} == {'LEAD_GAP'}

    result = engine(data, 5)

    assert result['status'] == 'candidate_feasible', result
    [addition] = result['additions']
    [removal] = result['removals']
    assert removal['assignment_id'] == booked[supervisor]['id']
    assert addition['participant'] == {**booked[supervisor], 'team_lead': True}
    assert jobs.recurring_lead_promotions(data, result) == {booked[supervisor]['id']: (0, 0)}
    draft = apply(data, result)
    validation = evaluate(draft)
    assert validation['valid'], validation['findings']
    [after] = draft['shifts']
    assert {row['person_id']: row for row in after['participants']} == {
        trainee: booked[trainee], supervisor: {**booked[supervisor], 'team_lead': True}}

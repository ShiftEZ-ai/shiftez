"""Auto-schedule names a supervisor or a lead for somebody already on a duty: a role that a planner chose for them stays chosen (#5418)."""
from functools import partial

import pytest

from apps.worker.main import process_one
from packages.domain.cp_sat import generate
from packages.domain.validation import chosen_role
from .test_role_on_duty import both, by_hand, check, ends, places, staffed, use_cp_sat
from .test_rule_catalogue_api import approve, line, propose
from .test_rule_catalogue_api import person as somebody

CASES = [('trainee', 'supervisor'), ('trainee', 'lead'), ('supervisor', 'lead')]


def its_duties(h, rota):
    """Where a rule applies: on duties of this rota's type."""
    return {'conditions': [{'field': 'assignment_type_ids', 'values': [h.detail(rota)['shifts'][0]['assignment_type_id']]}]}


def on_duty(h, named, **seat):
    """One person on two duties, entered by hand; the run has their supervisor to name, by an attachment, or the lead, by a rule."""
    rota, person, member = staffed(h, 'hand', **seat)
    if named == 'lead':
        one = {'value': 1, 'level': 'mandatory'}
        approve(h, propose(h, 'team_leads', [line(where=its_duties(h, rota), who=somebody(person), numbers={'min': one, 'max': one})])['record'])
    else:
        h.configure('mentorships', {'person_id': person, 'mentor_id': h.seed['people'][1], 'starts_on': '2020-01-01',
                                    'strength': 'required'}, role='coordinator')
    return rota, person, member


def run(h, rota, mode, *, part=False, **options):
    """Auto-schedule, and its changes applied: all of them, or those of the first duty only."""
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation', 'generation_options': {'mode': mode}},
                    revision=h.detail(rota)['workspace']['revision'])['job']
    while h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] in ('queued', 'running'):
        assert process_one(h.app.state.engine, settings=h.settings, **options)
    result = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']
    one = min(result['additions'], key=lambda row: row['participant']['start'])['shift_id']
    chosen = {f'{key[:-1]}_indexes': [i for i, row in enumerate(result[key]) if row['shift_id'] == one] for key in ('additions', 'removals')} if part else {}
    h.command('coordinator', 'generation.apply', {'workspace_id': rota['id'], 'job_id': job['id'], 'reason': 'Apply the reviewed run', **chosen},
              revision=h.detail(rota)['workspace']['revision'])
    return result


def alone(h, rota, shift, person):
    """Everybody else is taken off the duty: what stands against it."""
    [left] = [{key: p[key] for key in ('person_id', 'start', 'end', 'participation', 'overtime', 'team_lead', 'segments', 'fixed')}
              for p in shift['participants'] if p['person_id'] == person]
    refused = h.command('coordinator', 'shift.update', {'workspace_id': rota['id'], 'shift_id': shift['id'], 'participants': [{**left, 'supervisor_person_id': None}],
        **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}},
        revision=h.detail(rota)['workspace']['revision'], status=422)
    return {finding['code'] for finding in refused['error']['details']['findings']}


@both
@pytest.mark.parametrize('part', [False, True], ids=['whole', 'part'])
@pytest.mark.parametrize('role, named', CASES)
def test_a_chosen_role_stays_chosen_when_the_run_names_a_supervisor_or_a_lead(h, role, named, part):
    supervised = role == 'trainee' and named == 'lead'
    rota, person, member = on_duty(h, named, participation=role, **({} if supervised else {'supervisor_person_id': None}))
    ends(h, member)  # neither trainee by rank nor supervisor by skill
    assert len(by_hand(check(h, rota))) == 1
    result = run(h, rota, 'fill_gaps', part=part)
    assert {row['participant']['person_id'] for row in result['additions']} == {person} and len(result['additions']) == 2
    after = places(h, rota, person)
    assert [bool(p['team_lead'] if named == 'lead' else p['supervisor_person_id']) for _, p in after] == [True, not part]
    assert [(chosen_role(p), p['source']) for _, p in after] == [(role, 'manual')] * 2
    assert len(by_hand(check(h, rota))) == 1
    if role == 'trainee':
        assert 'SUPERVISION_PAIRING' in alone(h, rota, after[0][0], person)  # they still need a supervisor


def test_a_role_by_rank_stays_by_rank_when_the_run_names_the_supervisor(h):
    rota, person, member = on_duty(h, 'supervisor', supervisor_person_id=None)
    run(h, rota, 'fill_gaps')
    after = places(h, rota, person)
    assert [(chosen_role(p), p['source'], p['role_on_duty'], bool(p['supervisor_person_id'])) for _, p in after] == [(None, 'auto_schedule', 'trainee', True)] * 2
    ends(h, member)
    assert [p.get('role_on_duty') for _, p in places(h, rota, person)] == [None, None]


@pytest.mark.parametrize('way', ['basic', 'full'])
def test_a_rebalance_that_places_somebody_anew_reads_them_by_rank_as_before(h, way):
    """It proposes another role than the chosen one, so that is what it writes."""
    if way == 'full':
        use_cp_sat(h)
    rota, person, member = staffed(h, 'hand', participation='trainee', **({'supervisor_person_id': None} if way == 'basic' else {}))
    ends(h, member)
    run(h, rota, 'rebalance', **({'scheduler': partial(generate, time_budget_seconds=5)} if way == 'full' else {}))
    assert {(p['participation'], p['source']) for _, p in places(h, rota, person)} == {('staff', 'auto_schedule')}

"""A draft whose duty type was changed afterwards: its inputs can be stored, and real jobs run on them."""
import json
from dataclasses import replace

import pytest

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.api.main import create_app
from apps.worker import main as worker
from packages.contracts import schemas as s
from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat
from packages.domain.solver_control import SolverControl
from packages.domain.solver_resume import prepared_state, resume_key
from tests.test_duty_staffing_approval import decide


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
def store(request):
    return request.getfixturevalue(request.param)


def use(h, engine):
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, generation_engine=engine)
    h.app = create_app(h.settings)
    h.clients.clear()


class Clinic:
    """Two trainees and a lead who may supervise them."""

    def __init__(self, h):
        self.h = h
        self.first, self.second, self.lead = h.seed['people']
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.query(m.Membership).filter(m.Membership.person_id.in_((self.first, self.second))):
                row.category_id = h.seed['trainee_category']

    def definition(self, places=1, supervised=False, each=None, named=False):
        return {'purpose': 'staffed', 'requirements': [{'minimum': places}], 'supervision': {
            'trainee_category_ids': [self.h.seed['trainee_category']], 'capability_id': self.h.seed['supervisor_capability'],
            'trainees_per_supervisor': each, 'require_pairing': named} if supervised else None}

    def duty(self, name, **settings):
        return self.h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
                                                     'definition': self.definition(**settings)})['record']

    def change(self, duty, **settings):
        fields = s.CATALOGUE_SCHEMAS['assignment_types'].model_fields
        reply = self.h.configure('assignment_types', {**{key: duty[key] for key in fields if key in duty},
                                                      'definition': self.definition(**settings)}, duty['id'], duty['revision'])
        if proposal := reply.get('staffing_proposal'):  # a lower minimum waits for a second person
            decide(self.h, proposal)

    def rota(self, name, *duties, people=None):
        rota = self.h.workspace(name)
        for day, duty in enumerate(duties, 5):
            rota = self.h.shift(rota, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00',
                                people=[self.lead] if people is None else people, typ=duty['id'])['workspace']
        return rota

    def job(self, rota, kind='generation', **options):
        rota = self.h.detail(rota)['workspace']
        return self.h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': kind, **options},
                              revision=rota['revision'])['job']

    def finished(self, job):
        with transaction(self.h.app.state.engine) as db:
            row = db.get(m.Job, job['id'])
            return row.status, row.error_code, row.result

    def scheduled(self, rota):
        """What a real Auto-schedule job leaves: its state, and how many people each session then has."""
        job = self.job(rota)
        self.h.process_jobs()
        status, error, result = self.finished(job)
        sessions = sorted(self.h.snapshot(rota)['shifts'], key=lambda row: row['start'])
        added = [row['shift_id'] for row in (result or {}).get('additions', ())]
        return status, error, (result or {}).get('status'), [len(row['participants']) + added.count(row['id']) for row in sessions]


# What is changed after the draft: the settings before and after, and those the older draft is filled by. That is
# always the stricter half, so it is a new draft's own answer except where a limit was lowered or taken away.
SUPERVISED, NAMED = {'supervised': True}, {'supervised': True, 'named': True}
CHANGES = {
    'nothing': ({'places': 2}, {'places': 2}, {'places': 2}),
    'minimum raised': ({'places': 1}, {'places': 3}, {'places': 3}),
    'minimum lowered': ({'places': 3}, {'places': 1}, {'places': 3}),
    'supervision added': ({'places': 2}, {'places': 2, **SUPERVISED}, {'places': 2, **SUPERVISED}),
    'supervision removed': ({'places': 2, **SUPERVISED}, {'places': 2}, {'places': 2, **SUPERVISED}),
    'supervision with named supervisors removed': ({'places': 2, **NAMED}, {'places': 2}, {'places': 2, **NAMED}),
    'limit set': ({'places': 3, **SUPERVISED}, {'places': 3, **SUPERVISED, 'each': 1}, {'places': 3, **SUPERVISED, 'each': 1}),
}


@pytest.mark.parametrize('engine', ['legacy', 'cp_sat'])
def test_auto_schedule_runs_in_a_draft_whose_duty_type_was_changed(store, engine):
    use(store, engine)
    clinic = Clinic(store)
    duties = {name: clinic.duty(name, **before) for name, (before, _, _) in CHANGES.items()}
    older = {name: clinic.rota('Older rota, ' + name, duty) for name, duty in duties.items()}
    both = clinic.rota('Older rota, two at once', duties['minimum raised'], duties['supervision added'])
    for name, (before, after, _) in CHANGES.items():
        if after != before:
            clinic.change(duties[name], **after)
    changed = {name for name, rota in older.items() if store.snapshot(rota).get('_draft_type_safety')}
    assert changed == CHANGES.keys() - {'nothing'} and len(store.snapshot(both)['_draft_type_safety']) == 2
    result = {name: clinic.scheduled(rota) for name, rota in older.items()}
    new = {name: clinic.scheduled(clinic.rota('New rota, ' + name, clinic.duty('New ' + name, **holds)))
           for name, (_, _, holds) in CHANGES.items()}
    assert result == new
    assert all(row[0] == 'succeeded' for row in result.values())
    alone = [result[name][3][0] for name in ('minimum raised', 'supervision added')]
    assert clinic.scheduled(both) == ('succeeded', None, result['nothing'][2], alone)


def test_a_stopped_run_in_such_a_draft_continues_from_its_saved_model(store, monkeypatch):
    use(store, 'cp_sat')
    clinic, engine = Clinic(store), store.app.state.engine
    duty = clinic.duty('Ward round', places=1)
    rota = clinic.rota('Older rota', duty)
    clinic.change(duty, places=2, supervised=True)
    job = clinic.job(rota)
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, store.settings)
    with transaction(engine) as db:
        kept = db.get(m.Job, job['id']).input_snapshot
    assert kept['_draft_type_safety'] and kept == claim['input']
    options = GenerationOptions.model_validate(kept['generation_options'])
    # The saved run and the one still in memory are the same model.
    key = resume_key(kept, options, False, False)
    assert key == resume_key(claim['input'], options, False, False) == worker.generation_preparation_key(kept)
    state = prepared_state(key, cp_sat._prepare(claim['input'], 3, 1, SolverControl(), options, False, False))
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, {
        'status': 'unknown_time_limit', 'algorithm_version': kept['compiler_version'],
        'input_fingerprint': kept['fingerprint'], 'additions': [], 'removals': []}, None))
    continued = store.command('coordinator', 'job.continue', {'minutes': 10, 'reason': 'More time'}, job['id'])['job']
    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Continuation rebuilt its saved model'))
    assert worker.process_one(engine)
    status, _, result = clinic.finished(continued)
    assert status == 'succeeded' and result['status'] == 'candidate_feasible' and result['preparation_reused']
    assert result['validation']['valid'] and len(result['additions']) == 1


def test_the_other_jobs_run_in_such_a_draft(store):
    use(store, 'cp_sat')
    clinic = Clinic(store)
    duty = clinic.duty('Ward round', places=1)
    rota = clinic.rota('Older rota', duty)
    clinic.change(duty, places=2, supervised=True)
    jobs = {kind: clinic.job(rota, kind) for kind in ('feasibility', 'validation')}
    detail = store.detail(rota)
    options = store.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': rota['id'], 'shift_id': detail['shifts'][0]['id'], 'expected_revision': detail['workspace']['revision']})
    assert options.status_code == 200, options.text
    while worker.process_one(store.app.state.engine, settings=store.settings):
        pass
    assert {kind: clinic.finished(job)[:2] for kind, job in jobs.items()} == dict.fromkeys(jobs, ('succeeded', None))
    assert {row['status'] for row in options.json()['candidates'] if row['person_id'] != clinic.lead} == {'ok'}


def unstorable(value, path=''):
    """Every place that JSON would refuse, or read back as something else."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                yield f'{path}: key {key!r}'
            yield from unstorable(item, f'{path}.{key}')
    elif isinstance(value, list):
        for item in value:
            yield from unstorable(item, path + '[]')
    elif not (value is None or isinstance(value, (str, int, float, bool))):
        yield f'{path}: {type(value).__name__}'


def test_every_part_of_such_a_draft_is_stored_as_it_is(h):
    clinic = Clinic(h)
    duties = [clinic.duty(name, **before) for name, (before, _, _) in list(CHANGES.items())[:5]]
    rota = clinic.rota('Older rota', *duties)
    for duty, (before, after, _) in zip(duties, CHANGES.values()):
        clinic.change(duty, **after)
    h.policy({'kind': 'min_rest', 'hours': 10})
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, h.seed['locations'][0]).name = 'Another name'
        db.get(m.Service, h.seed['services'][0]).active = False
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    data = h.snapshot(rota)
    assert len(data['_draft_type_safety']) == 4
    assert sorted(set(unstorable(data))) == []
    assert json.loads(json.dumps(data)) == data


def test_a_v015_stored_draft_safety_snapshot_reads_like_a_fresh_one(h):
    """A v0.1.5 job snapshot keeps the text key and list value expected by the new reader."""
    from packages.domain.validation import effective_type_definition

    clinic = Clinic(h)
    duty = clinic.duty('Ward round', places=1)
    rota = clinic.rota('Older rota', duty)
    clinic.change(duty, places=2, supervised=True)
    fresh = h.snapshot(rota)
    stored = json.loads(json.dumps(fresh))
    assert all(isinstance(key, str) and isinstance(value, list)
               for key, value in stored['_draft_type_safety'].items())
    assert effective_type_definition(stored, stored['shifts'][0]) == effective_type_definition(fresh, fresh['shifts'][0])

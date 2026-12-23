"""A wrong answer kept by the model build must not decide whether its own rota is safe (#4162).

Each case lets the build read one false fact, then restores the truth and leaves exactly one table made from the false
fact behind. The build therefore places somebody who may not work, and only a check that works it out again can tell."""
import copy
from dataclasses import replace
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.main import create_app
from packages.domain import cp_sat, validation
from packages.domain.recurrence import with_series_state
from packages.domain.validation import index_person_rows

DUTY = {'start': '2026-10-04T20:00:00+02:00', 'end': '2026-10-05T08:00:00+02:00'}
FACTS = ('memberships', 'eligibilities', 'grants')


def one_person(h):
    """An overnight duty that needs one person, and one person in the department."""
    data = h.snapshot(h.shift(h.workspace(), people=[], **DUTY)['workspace'])
    pid = h.seed['people'][0]
    for name in FACTS:
        data[name] = [row for row in data[name] if row['person_id'] == pid]
    return data, pid


def definitions(data):
    return [data['types'][data['shifts'][0]['assignment_type_id']]['definition'], data['shifts'][0]['type_snapshot']['definition']]


def skill(h, data, pid):
    grant = data['grants'].pop()
    for definition in definitions(data):
        definition['requirements'][0]['capabilities'] = [{'capability_id': grant['capability_id'], 'minimum': 1}]
    return '_capabilities_cache', lambda false: false['grants'].append(grant)


def rank(h, data, pid):
    """A rule keeps this rank off the duty."""
    held = data['memberships'][0]['category_id']
    other = next(key for key in data['categories'] if key != held)
    data['policies'].append(restriction(h, {'category_id': held}))
    return '_categories_cache', lambda false: false['memberships'][0].update(category_id=other)


def person_rows(h, data, pid):
    """The index is shared when a recurring session closes without its usual people."""
    data['shifts'][0]['series_snapshot'] = {'definition': {'close_when_all_usual_unavailable': True, 'default_person_ids': [pid]}}
    clinic = data['shifts'][0]['service_ids'][0]
    ended = next(n for n, row in enumerate(data['eligibilities']) if row['service_id'] == clinic)
    data['eligibilities'][ended]['ends_on'] = '2026-10-01'
    return '_person_rows', lambda false: false['eligibilities'][ended].update(ends_on=None)


def change_point(h, data, pid):
    """A rule keeps holders of a skill off the duty, and the person holds it from midnight on."""
    grant = data['grants'].pop()
    data['policies'].append(restriction(h, {'conditions': {'match': 'all', 'conditions': [
        {'field': 'capability_ids', 'op': 'any', 'values': [grant['capability_id']]}]}}))
    data['grants'].append({**grant, 'starts_on': '2026-10-05'})
    return '_person_dates_cache', lambda false: false['grants'].pop()


def scope_time(h, data, pid):
    data['policies'].append(restriction(h, {'person_id': pid, 'start_time': '22:00', 'end_time': '24:00'}))
    return '_scope_interval_cache', None


def restriction(h, scope):
    return h.policy({'kind': 'restriction'}, scope)


def build_with(monkeypatch, table, lie):
    """Run the real build on the false facts; afterwards only `table` still holds what they gave."""
    prepare, intervals = cp_sat._prepare, validation._scope_intervals

    def planted(snapshot, *args, **kwargs):
        false = copy.deepcopy(snapshot)
        with monkeypatch.context() as during:
            if lie is None:
                during.setattr(validation, '_scope_intervals', lambda data, scope, *rest: (
                    [] if scope.get('start_time') == '22:00' else intervals(data, scope, *rest)))
            else:
                lie(false)
            prepared = prepare(false, *args, **kwargs)
        data = prepared['data']
        assert data[table], 'the build filled the table under test'
        data.update({name: copy.deepcopy(snapshot[name]) for name in FACTS})
        receipt = data.get('_series_state_cache')
        for key in [key for key in data if key.startswith('_') and key.endswith('_cache') and key != table]:
            del data[key]
        if table == '_person_rows':
            # The index is reused only for the same records, so its receipt has to name the true ones.
            current = with_series_state(data, cache=True)['_series_state_cache']
            data['_series_state_cache'] = {**current, 'person_rows': receipt['person_rows']}
        else:
            data['_person_rows'] = index_person_rows(data)
        return prepared

    monkeypatch.setattr(cp_sat, '_prepare', planted)


@pytest.mark.parametrize('case', [skill, rank, person_rows, change_point, scope_time], ids=lambda case: case.__name__)
def test_the_final_check_refuses_a_rota_built_on_a_wrong_table(h, monkeypatch, case):
    data, pid = one_person(h)
    table, lie = case(h, data, pid)
    honest = cp_sat.generate(copy.deepcopy(data), 2, deterministic=True)
    assert honest['additions'] == [], 'this person may not work'
    build_with(monkeypatch, table, lie)
    chosen, translate = [], cp_sat._translate_participants
    monkeypatch.setattr(cp_sat, '_translate_participants', lambda data, shift, people, *rest: (
        chosen.extend(people), translate(data, shift, people, *rest))[1])
    result = cp_sat.generate(data, 2, deterministic=True)
    assert chosen == [pid], 'the wrong table made the build place this person'
    assert (result['status'], result['additions']) == ('translation_error', [])


def test_the_final_check_accepts_the_same_person_when_they_may_work(h):
    data, pid = one_person(h)
    result = cp_sat.generate(data, 2, deterministic=True)
    assert result['status'] == 'candidate_feasible'
    assert [row['participant']['person_id'] for row in result['additions']] == [pid]


def no_skill(h, pid):
    """The duty needs a skill whose grant was revoked."""
    grant = next(row for row in h.snapshot(h.workspace('Synthetic facts'))['grants'] if row['person_id'] == pid)
    typ = h.configure('assignment_types', {'name': 'Synthetic skilled duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'capabilities': [{'capability_id': grant['capability_id'], 'minimum': 1}]}]}})['record']
    return typ['id'], lambda db: setattr(db.get(m.CapabilityGrant, grant['id']), 'revoked', True), None


def ended_clinic(h, pid):
    rows = [row['id'] for row in h.snapshot(h.workspace('Synthetic facts'))['eligibilities'] if row['person_id'] == pid]

    def end(db):
        for ident in rows:
            db.get(m.Eligibility, ident).ends_on = date(2026, 10, 1)
    return None, end, 'NOT_ELIGIBLE'


def barred_rank(h, pid):
    """The person now holds the rank a rule keeps off the duty."""
    data = h.snapshot(h.workspace('Synthetic facts'))
    held = next(row for row in data['memberships'] if row['person_id'] == pid)
    other = next(key for key in data['categories'] if key != held['category_id'])
    restriction(h, {'category_id': other})
    return None, lambda db: setattr(db.get(m.Membership, held['id']), 'category_id', other), 'RESTRICTION'


def barred_from_midnight(h, pid):
    """The person holds a skill from midnight on, and a rule keeps its holders off the duty."""
    grant = next(row for row in h.snapshot(h.workspace('Synthetic facts'))['grants'] if row['person_id'] == pid)
    restriction(h, {'conditions': {'match': 'all', 'conditions': [
        {'field': 'capability_ids', 'op': 'any', 'values': [grant['capability_id']]}]}})
    return None, lambda db: setattr(db.get(m.CapabilityGrant, grant['id']), 'starts_on', date(2026, 10, 5)), 'RESTRICTION'


def barred_hours(h, pid):
    rule = restriction(h, {'person_id': pid, 'start_time': '22:00', 'end_time': '24:00'})
    return None, rule['id'], 'RESTRICTION'


@pytest.mark.parametrize('case', [no_skill, ended_clinic, barred_rank, barred_from_midnight, barred_hours],
                         ids=lambda case: case.__name__)
def test_apply_refuses_a_stored_rota_built_on_a_false_fact(h, monkeypatch, case):
    """The build and its final check both read the false fact, so the run stores the rota as safe. Apply reads the truth."""
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.clients.clear()
    pid = h.seed['people'][0]
    typ, change, code = case(h, pid)
    rota = h.shift(h.workspace(), people=[], typ=typ, **DUTY)['workspace']
    believed = {name: h.snapshot(rota)[name] for name in FACTS}
    if case is barred_from_midnight:
        believed['grants'] = [row for row in believed['grants'] if row['person_id'] != pid]
    if callable(change):
        with transaction(h.app.state.engine, write=True) as db:
            change(db)
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    generate = cp_sat.generate
    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, *args, **kwargs: generate(
        {**snapshot, **copy.deepcopy(believed), 'policies': [row for row in snapshot['policies'] if row['id'] != change]},
        *args, **kwargs))
    only = {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [pid]}]},
            'protection': 'keep_existing'}
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation', 'generation_scope': only},
                    revision=h.detail(rota)['workspace']['revision'])['job']
    h.process_jobs()
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded', job
    assert job['result']['status'] == 'candidate_feasible'
    assert [row['participant']['person_id'] for row in job['result']['additions']] == [pid]
    before = h.snapshot(rota)

    reply = h.command('coordinator', 'generation.apply', {'workspace_id': rota['id'], 'job_id': job['id'],
        'reason': 'Apply the synthetic run'}, revision=h.detail(rota)['workspace']['revision'])

    if case is no_skill:
        # The empty duty lacked the skill already. The person may attend the draft, but the gap stays open.
        def errors(validation):
            return {f['code'] for f in validation['findings'] if f['severity'] == 'error'}
        assert errors(reply['validation']) == {'CAPABILITY_GAP'} and not reply['validation']['valid'], 'shown with the reply to Apply'
        assert reply['fix_list']['summary']['submit_blocked']
        [cause] = [row for row in reply['fix_list']['causes'] if row['level'] == 'must']
        assert cause['safety'] and not cause['acknowledgeable']
        saved = h.detail(rota)['workspace']
        assert errors(saved['validation']) == {'CAPABILITY_GAP'}

        def refused(role, kind, code, status, **payload):
            reply = h.command(role, kind, {'reason': 'Synthetic decision', **payload}, rota['id'],
                              h.detail(rota)['workspace']['revision'], status=status)
            assert reply['error']['code'] == code, reply
            return reply
        refused('coordinator', 'workspace.submit', 'VALIDATION_FAILED', 422)
        refused('coordinator', 'workspace.submit', 'SAFETY_RULE', 409,
                acknowledgements=[{'cause_id': cause['id'], 'reason': 'Synthetic attempt to accept the gap'}])
        refused('coordinator', 'workspace.publish', 'WORKFLOW_STATE', 409)
        # Even a rota that reached approval some other way is checked again.
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, rota['id']).status = 'approved'
        gap = refused('coordinator', 'workspace.publish', 'VALIDATION_FAILED', 422)
        assert 'CAPABILITY_GAP' in errors(gap['error']['details'])
        return
    assert reply['proposal_retained'] and reply['reconciliation']['addition_indexes'] == []
    assert any(code in finding['code'] for placement in reply['reconciliation']['conflicting_placements']
               for finding in placement['findings']), reply['reconciliation']
    assert h.snapshot(rota) == before
    assert all(not shift['participants'] for shift in before['shifts'])

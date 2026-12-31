"""Auto-schedule keeps a role a planner chose against rank and plans supervision by it (#5418, #5585)."""
from copy import deepcopy
from functools import partial

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from packages.domain.cp_sat import generate
from packages.domain.supervision_teams import shown_role
from packages.domain.validation import chosen_role, evaluate, finding_observations
from .test_role_on_duty import both, by_hand, check, ends, places, staffed, use_cp_sat
from .test_todays_lists_stored import WEEKS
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


def generate_job(h, rota, mode, *, way='basic', **options):
    """Run Auto-schedule to completion and return the job record."""
    if way == 'full' and 'scheduler' not in options:
        options = {**options, 'scheduler': partial(generate, time_budget_seconds=5)}
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation', 'generation_options': {'mode': mode}},
                    revision=h.detail(rota)['workspace']['revision'])['job']
    while h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] in ('queued', 'running'):
        assert process_one(h.app.state.engine, settings=h.settings, **options)
    return h.get('coordinator', '/api/jobs/' + job['id'])['job']


def apply_job(h, rota, job, *, part=False):
    result = job['result']
    one = min(result['additions'], key=lambda row: row['participant']['start'])['shift_id']
    chosen = {f'{key[:-1]}_indexes': [i for i, row in enumerate(result[key]) if row['shift_id'] == one] for key in ('additions', 'removals')} if part else {}
    return h.command('coordinator', 'generation.apply', {'workspace_id': rota['id'], 'job_id': job['id'], 'reason': 'Apply the reviewed run', **chosen},
                     revision=h.detail(rota)['workspace']['revision'])


def run(h, rota, mode, *, part=False, way='basic', **options):
    """Auto-schedule, and its changes applied: all of them, or those of the first duty only."""
    job = generate_job(h, rota, mode, way=way, **options)
    apply_job(h, rota, job, part=part)
    return job['result']


def alone(h, rota, shift, person):
    """Everybody else is taken off the duty: what stands against it."""
    [left] = [{key: p[key] for key in ('person_id', 'start', 'end', 'participation', 'overtime', 'team_lead', 'segments', 'fixed')}
              for p in shift['participants'] if p['person_id'] == person]
    refused = h.command('coordinator', 'shift.update', {'workspace_id': rota['id'], 'shift_id': shift['id'], 'participants': [{**left, 'supervisor_person_id': None}],
        **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}},
        revision=h.detail(rota)['workspace']['revision'], status=422)
    return {finding['code'] for finding in refused['error']['details']['findings']}


def create_duty(h, rota, start, end, *, duty, service_id, people):
    return h.command('coordinator', 'shift.create', {
        'workspace_id': rota['id'], 'assignment_type_id': duty, 'location_id': h.seed['locations'][0],
        'service_ids': [service_id], 'start': start, 'end': end, 'participants': people, 'attributes': {},
        'override_reason': 'Synthetic assignment for independent validation',
    }, revision=h.detail(rota)['workspace']['revision'])['workspace']


def isolated_draft(h, *, way='basic', named=None, **seat):
    """Two duties on an isolated clinic where only this person and one supervisor are eligible, so rebalance keeps both."""
    if way == 'full':
        use_cp_sat(h)
    clinic = h.configure('services', {'name': 'Synthetic isolated clinic', 'starts_on': '2020-01-01'})['record']['id']
    supervisor = h.seed['people'][1]
    person = h.configure('people', {'display_name': 'Synthetic trainee'})['record']['id']
    for who in (person, supervisor):
        h.command('credentialer', 'eligibility.create', {'person_id': who, 'service_id': clinic, 'starts_on': '2020-01-01'})
    h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']['id']
    member = h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': rank, 'starts_on': '2020-01-01'})['record']
    duty = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2, 'maximum': 2}], 'maximum_duration_minutes': 960, 'supervision': {
            'trainee_category_ids': [rank], 'require_pairing': True, 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': None}}})['record']['id']
    rota = h.workspace('Synthetic isolated rebalance', '2026-10-04', '2026-10-18')
    for start, end in WEEKS:
        people = [
            {'person_id': supervisor, 'start': start, 'end': end},
            {'person_id': person, 'start': start, 'end': end, 'supervisor_person_id': supervisor, **seat},
        ]
        rota = create_duty(h, rota, start, end, duty=duty, service_id=clinic, people=people)
    if named == 'lead':
        one = {'value': 1, 'level': 'mandatory'}
        approve(h, propose(h, 'team_leads', [line(where=its_duties(h, rota), who=somebody(person), numbers={'min': one, 'max': one})])['record'])
    elif named == 'supervisor':
        h.configure('mentorships', {'person_id': person, 'mentor_id': supervisor, 'starts_on': '2020-01-01',
                                    'strength': 'required'}, role='coordinator')
    return h.detail(rota)['workspace'], person, member


def unsupervised_draft(h, *, way, has_supervisor):
    """A chosen trainee whose original supervisor goes on leave; a replacement supervisor is available only if requested."""
    if way == 'full':
        use_cp_sat(h)
    clinic = h.configure('services', {'name': 'Synthetic isolated clinic', 'starts_on': '2020-01-01'})['record']['id']
    leaving_supervisor, replacement = h.seed['people'][0], h.seed['people'][1]
    trainee = h.configure('people', {'display_name': 'Synthetic chosen trainee'})['record']['id']
    other = h.configure('people', {'display_name': 'Synthetic colleague'})['record']['id']
    rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']['id']
    eligible_people = [leaving_supervisor, trainee, replacement if has_supervisor else other]
    for person in eligible_people:
        h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': clinic, 'starts_on': '2020-01-01'})
        if person in (trainee, other):
            h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    duty = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2, 'maximum': 2}], 'maximum_duration_minutes': 960, 'supervision': {
            'trainee_category_ids': [rank], 'require_pairing': True, 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': None}}})['record']['id']
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T16:00:00+02:00'
    rota = h.workspace('Synthetic unsupervised chosen trainee', '2026-10-04', '2026-10-11')
    rota = create_duty(h, rota, start, end, duty=duty, service_id=clinic, people=[
        {'person_id': leaving_supervisor, 'start': start, 'end': end},
        {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': leaving_supervisor},
    ])
    h.command('coordinator', 'availability.record', {
        'person_id': leaving_supervisor, 'kind': 'recorded_leave', 'start': start, 'end': end,
        'private_reason': 'Synthetic leave leaving chosen trainee unsupervised',
    })
    return h.detail(rota)['workspace'], trainee, replacement


def unconfigured_supervision_draft(h, *, way='full', has_replacement=True, locked=False, fixed=False):
    """A duty with no supervision configured holding a planner-chosen trainee."""
    if way == 'full':
        use_cp_sat(h)
    clinic = h.configure('services', {'name': 'Synthetic unsupervised clinic', 'starts_on': '2020-01-01'})['record']['id']
    trainee = h.configure('people', {'display_name': 'Synthetic chosen trainee'})['record']['id']
    replacement = h.configure('people', {'display_name': 'Synthetic replacement'})['record']['id'] if has_replacement else None
    for person in [trainee, *([replacement] if replacement else [])]:
        h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': clinic, 'starts_on': '2020-01-01'})
        h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    duty = h.configure('assignment_types', {'name': 'Synthetic unconfigured duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'maximum': 1}], 'maximum_duration_minutes': 960, 'supervision': None}})['record']['id']
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T16:00:00+02:00'
    rota = h.workspace('Synthetic unconfigured supervision', '2026-10-04', '2026-10-11')
    rota = create_duty(h, rota, start, end, duty=duty, service_id=clinic, people=[
        {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'fixed': fixed},
    ])
    if locked:
        shift = h.detail(rota)['shifts'][0]
        h.command('coordinator', 'shift.action', {
            'workspace_id': rota['id'], 'shift_ids': [shift['id']], 'action': 'lock',
            'reason': 'Synthetic lock for protected supervision check',
        }, revision=h.detail(rota)['workspace']['revision'])
    return h.detail(rota)['workspace'], trainee, replacement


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


@both
@pytest.mark.parametrize('way', ['basic', 'full'])
@pytest.mark.parametrize('role', ['trainee', 'supervisor'])
def test_rebalance_does_not_list_unchanged_chosen_role_as_a_change(h, way, role):
    rota, person, member = isolated_draft(
        h, way=way, participation=role, **({'supervisor_person_id': None} if role == 'supervisor' else {}))
    ends(h, member)
    assert len(by_hand(check(h, rota))) == 1
    # Nothing needs changing: no additions and no removals.
    job = generate_job(h, rota, 'rebalance', way=way)
    assert job['status'] == 'succeeded' and job['result']['additions'] == [] and job['result']['removals'] == []
    # Adding an unrelated open shift fills only that shift; the two unchanged duties with the chosen role stay untouched.
    kept_ids = {shift['id'] for shift in h.detail(rota)['shifts']}
    duty_id = h.detail(rota)['shifts'][0]['assignment_type_id']
    start, end = '2026-10-15T08:00:00+02:00', '2026-10-15T16:00:00+02:00'
    rota = h.shift(h.detail(rota)['workspace'], start, end, typ=duty_id, service=1, people=[])['workspace']
    result = run(h, rota, 'rebalance', way=way)
    assert result['additions'] and all(row['shift_id'] not in kept_ids for row in result['additions'])
    assert all(row['shift_id'] not in kept_ids for row in result['removals'])
    kept_places = [(shift, p) for shift, p in places(h, rota, person) if shift['id'] in kept_ids]
    assert [(chosen_role(p), p['source']) for _, p in kept_places] == [(role, 'manual')] * 2
    assert len(by_hand(check(h, rota))) == 1
    if role == 'trainee':
        assert 'SUPERVISION_PAIRING' in alone(h, rota, kept_places[0][0], person)


@both
@pytest.mark.parametrize('way', ['basic', 'full'])
@pytest.mark.parametrize('part', [False, True], ids=['whole', 'part'])
@pytest.mark.parametrize('role', ['trainee', 'supervisor'])
def test_rebalance_keeps_chosen_role_applied_whole_and_in_part(h, way, role, part):
    named = 'supervisor' if role == 'trainee' else 'lead'
    rota, person, member = isolated_draft(h, way=way, named=named, participation=role, supervisor_person_id=None)
    ends(h, member)  # neither trainee by rank nor supervisor by skill
    assert len(by_hand(check(h, rota))) == 1
    result = run(h, rota, 'rebalance', part=part, way=way)
    assert {row['participant']['person_id'] for row in result['additions']} == {person} and len(result['additions']) == 2
    assert {row['person_id'] for row in result['removals']} == {person} and len(result['removals']) == 2
    after = places(h, rota, person)
    assert [bool(p['team_lead'] if named == 'lead' else p['supervisor_person_id']) for _, p in after] == [True, not part]
    assert [(chosen_role(p), p['source']) for _, p in after] == [(role, 'manual')] * 2
    assert len(by_hand(check(h, rota))) == 1
    if role == 'trainee':
        assert 'SUPERVISION_PAIRING' in alone(h, rota, after[0][0], person)


@pytest.mark.parametrize('way', ['basic', 'full'])
@pytest.mark.parametrize('has_supervisor', [True, False], ids=['with-supervisor', 'without-supervisor'])
def test_rebalance_adds_supervisor_for_chosen_trainee_or_says_why_not(h, way, has_supervisor):
    rota, trainee, supervisor = unsupervised_draft(h, way=way, has_supervisor=has_supervisor)
    job = generate_job(h, rota, 'rebalance', way=way)
    result = job['result']
    if has_supervisor:
        assert job['status'] == 'succeeded' and result['status'] == 'candidate_feasible'
        apply_job(h, rota, job)
        [(shift, seat)] = places(h, rota, trainee)
        assert (chosen_role(seat), seat['source'], seat['supervisor_person_id']) == ('trainee', 'manual', supervisor)
        assert any(p['person_id'] == supervisor for p in shift['participants'])
        assert 'SUPERVISION_PAIRING' in alone(h, rota, shift, trainee)
    elif way == 'full':
        assert result['status'] == 'requirements_conflict'
        assert result['additions'] == [] and result['removals'] == []
        assert result['conflict']['message']
    else:
        assert result['status'] == 'candidate_with_gaps'
        assert any(r['person_id'] == trainee and 'supervisor' in r['reason'].lower() for r in result['removals'])
        assert all(a['participant']['person_id'] != trainee for a in result['additions'])
        assert any(u['code'] == 'COVERAGE_GAP' for u in result['unmet_requirements'])


@pytest.mark.parametrize('way', ['basic', 'full'])
@pytest.mark.parametrize('part', [False, True], ids=['whole', 'part'])
def test_rebalance_keeps_role_by_rank_as_by_rank(h, way, part):
    rota, person, member = isolated_draft(h, way=way, named='supervisor', supervisor_person_id=None)
    run(h, rota, 'rebalance', part=part, way=way)
    after = places(h, rota, person)
    assert [(chosen_role(p), shown_role(p), bool(p['supervisor_person_id'])) for _, p in after] == [
        (None, 'trainee', True), (None, 'trainee', not part)]
    assert after[0][1]['source'] == 'auto_schedule'
    ends(h, member)
    assert [shown_role(p) for _, p in places(h, rota, person)] == ['staff', 'staff']
    assert not by_hand(check(h, rota))


@pytest.mark.parametrize('part', [False, True], ids=['whole', 'part'])
@pytest.mark.parametrize('role', ['trainee', 'supervisor'])
def test_apply_keeps_chosen_role_whatever_role_the_proposal_brings(h, role, part):
    rota, person, member = isolated_draft(
        h, way='basic', named='lead', participation=role, **({'supervisor_person_id': None} if role == 'supervisor' else {}))
    ends(h, member)
    job = generate_job(h, rota, 'rebalance', way='basic')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        # Simulate a proposal carrying a different role ('staff') for the same person on the same duty.
        row.result = {**row.result, 'additions': [
            {**addition, 'participant': {**addition['participant'], 'participation': 'staff'}}
            if addition['participant']['person_id'] == person else addition
            for addition in row.result['additions']]}
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert len(job['result']['additions']) == 2
    apply_job(h, rota, job, part=part)
    after = places(h, rota, person)
    assert [bool(p['team_lead']) for _, p in after] == [True, not part]
    assert [(chosen_role(p), p['participation'], p['source']) for _, p in after] == [(role, role, 'manual')] * 2
    assert len(by_hand(check(h, rota))) == 1
    if role == 'trainee':
        assert 'SUPERVISION_PAIRING' in alone(h, rota, after[0][0], person)


def test_chosen_roles_preparation_key_and_determinism_hash_are_json_safe():
    from packages.contracts.schemas import GenerationOptions
    from packages.domain.cp_sat_determinism import deterministic_input_hash
    from packages.domain.generation import _chosen_roles
    from packages.domain.solver_resume import in_memory_preparation_key

    opts = GenerationOptions()
    snapshot = {
        'fingerprint': 'synthetic-chosen-roles',
        'organisation': {'id': 'org-1'}, 'department': {'id': 'dept-1'}, 'workspace': {'id': 'ws-1'},
        'shifts': [{'id': 'shift-1', 'participants': [
            {'person_id': 'person-1', 'participation': 'trainee', 'source': 'manual'},
            {'person_id': 'person-2', 'participation': 'trainee', 'source': 'auto_schedule'},
        ]}],
        'people': {}, 'policies': [], 'generation_options': opts.model_dump(mode='json'),
    }
    roles = _chosen_roles(snapshot)
    assert roles == {'shift-1': {'person-1': 'trainee'}}
    first = {**snapshot, '_chosen_roles': roles}
    second = {**snapshot, '_chosen_roles': {'shift-1': {'person-1': 'supervisor'}}}
    assert in_memory_preparation_key(first, opts, False, False) is not None
    assert in_memory_preparation_key(first, opts, False, False) != in_memory_preparation_key(second, opts, False, False)
    assert deterministic_input_hash(first, opts) is not None
    assert deterministic_input_hash(first, opts) != deterministic_input_hash(second, opts)


@pytest.mark.parametrize('has_replacement', [True, False], ids=['with-replacement', 'without-replacement'])
def test_cp_sat_rebalance_chosen_trainee_when_supervision_unconfigured(h, has_replacement):
    rota, trainee, replacement = unconfigured_supervision_draft(h, way='full', has_replacement=has_replacement)
    job = generate_job(h, rota, 'rebalance', way='full')
    result = job['result']
    assert result['status'] != 'translation_error'
    if has_replacement:
        assert job['status'] == 'succeeded' and result['status'] == 'candidate_feasible'
        assert any(r['person_id'] == trainee for r in result['removals'])
        assert all(a['participant']['person_id'] != trainee for a in result['additions'])
        assert {a['participant']['person_id'] for a in result['additions']} == {replacement}
        apply_job(h, rota, job)
        assert places(h, rota, trainee) == []
        [(_, seat)] = places(h, rota, replacement)
        assert (chosen_role(seat), seat['participation'], seat['source']) == (None, 'staff', 'auto_schedule')
    else:
        assert result['status'] == 'requirements_conflict'
        assert result['additions'] == [] and result['removals'] == []
        assert result['conflict']['message']


@pytest.mark.parametrize('way, mode, locked, fixed', [
    ('full', 'fill_gaps', False, False),
    ('full', 'rebalance', True, False),
    ('full', 'rebalance', False, True),
    ('basic', 'rebalance', False, False),
], ids=['cp-sat-fill-gaps', 'cp-sat-locked', 'cp-sat-fixed', 'basic-rebalance'])
def test_protected_or_basic_chosen_trainee_without_supervision_fails_closed(h, way, mode, locked, fixed):
    rota, trainee, _ = unconfigured_supervision_draft(h, way=way, has_replacement=True, locked=locked, fixed=fixed)
    job = generate_job(h, rota, mode, way=way)
    result = job['result']
    assert result['status'] == 'invalid_inputs'
    codes = {f['code'] for f in result.get('issues', ())} | {
        f['code'] for f in (result.get('validation') or {}).get('findings', ())}
    assert 'SUPERVISION_UNCONFIGURED' in codes
    [(_, seat)] = places(h, rota, trainee)
    assert (chosen_role(seat), seat['participation'], seat['source']) == ('trainee', 'trainee', 'manual')


def extra_cover_chosen_role_draft(h, *, cap_participation, chosen_as_trainee=True):
    """Extra-cover duty (min=max=2, unfilled=gap) with fixed supervisor and staff-by-rank second person."""
    use_cp_sat(h)
    clinic = h.configure('services', {'name': 'Synthetic extra-cover clinic', 'starts_on': '2020-01-01'})['record']['id']
    supervisor = h.seed['people'][1]
    person = h.configure('people', {'display_name': 'Synthetic extra-cover staff'})['record']['id']
    for who in (person, supervisor):
        h.command('credentialer', 'eligibility.create', {'person_id': who, 'service_id': clinic, 'starts_on': '2020-01-01'})
    h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    trainee_rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']['id']
    duty = h.configure('assignment_types', {'name': 'Synthetic supervised extra-cover', 'starts_on': '2020-01-01', 'definition': {
        'extra_cover': True, 'extra_cover_unfilled': 'gap',
        'requirements': [{'minimum': 2, 'maximum': 2}], 'maximum_duration_minutes': 960, 'supervision': {
            'trainee_category_ids': [trainee_rank], 'require_pairing': True,
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': None}}})['record']['id']
    h.policy({'kind': 'allocation_overtime'}, {'person_id': supervisor, 'assignment_type_id': duty}, severity='advisory')
    cap = h.policy({
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': 'duties', 'comparison': 'maximum', 'amount': 3, 'participation': list(cap_participation),
    })
    h.policy({'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']]},
             {'person_id': person, 'assignment_type_id': duty}, severity='advisory')
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T16:00:00+02:00'
    rota = h.workspace('Synthetic extra-cover chosen role', '2026-10-04', '2026-10-11')
    second_seat = {'person_id': person, 'start': start, 'end': end, 'overtime': True}
    if chosen_as_trainee:
        second_seat.update(participation='trainee', supervisor_person_id=supervisor)
    rota = h.command('coordinator', 'shift.create', {
        'workspace_id': rota['id'], 'assignment_type_id': duty, 'location_id': h.seed['locations'][0],
        'service_ids': [clinic], 'start': start, 'end': end, 'attributes': {},
        'participants': [
            {'person_id': supervisor, 'start': start, 'end': end, 'overtime': True, 'fixed': True},
            second_seat,
        ],
    }, revision=h.detail(rota)['workspace']['revision'])['workspace']
    return h.detail(rota)['workspace'], person


def test_cp_sat_rebalance_extra_cover_chosen_trainee_matches_validator_parity(h):
    rota, person = extra_cover_chosen_role_draft(h, cap_participation=['trainee'], chosen_as_trainee=True)
    snapshot = h.snapshot(rota)
    snapshot['generation_options'] = {'mode': 'rebalance'}
    before = deepcopy(snapshot)

    validated = evaluate(snapshot)
    assert validated['valid'] is True
    assert not any(f['code'] == 'OVERTIME_NOT_ALLOWED' for f in finding_observations(validated))

    # Full worker job path: ordinary CP-SAT Rebalance returns OPTIMAL with zero edits.
    job = generate_job(h, rota, 'rebalance', way='full')
    result = job['result']
    assert job['status'] == 'succeeded'
    assert result['status'] == 'candidate_feasible'
    assert result['solver_status'] == 'OPTIMAL'
    assert result['additions'] == [] and result['removals'] == []
    assert result['validation']['valid'] is True

    # Direct CP-SAT call preserves snapshot immutability and never reuses stale extra-cover evidence.
    direct = generate(snapshot, 5, workers=1)
    assert snapshot == before
    assert direct['status'] == 'candidate_feasible' and direct['solver_status'] == 'OPTIMAL'
    assert direct['additions'] == [] and direct['removals'] == []
    [person_evidence] = [row for row in direct['candidate_evidence'] if row['person_id'] == person]
    assert person_evidence['eligible_and_available'] is True
    assert 'OVERTIME_NOT_ALLOWED' not in {r['code'] for r in person_evidence['exclusions']}

    [shift] = snapshot['shifts']
    stale_evidence = [{
        'person_id': person, 'shift_id': shift['id'], 'start': shift['start'], 'end': shift['end'],
        'eligible_and_available': False,
        'exclusions': [{'code': 'OVERTIME_NOT_ALLOWED', 'assignment_type_id': shift['assignment_type_id']}],
        'boundary': person_evidence['boundary'],
    }]
    rechecked = generate(snapshot, 5, workers=1, _candidate_evidence=stale_evidence)
    assert snapshot == before
    assert rechecked['status'] == 'candidate_feasible' and rechecked['solver_status'] == 'OPTIMAL'
    assert rechecked['additions'] == [] and rechecked['removals'] == []
    [rechecked_row] = [row for row in rechecked['candidate_evidence'] if row['person_id'] == person]
    assert rechecked_row['eligible_and_available'] is True


@pytest.mark.parametrize('cap_participation, chosen_as_trainee', [
    (['staff'], True),
    (['trainee'], False),
], ids=['chosen-trainee-cap-staff-only', 'unchosen-staff-cap-trainee-only'])
def test_cp_sat_rebalance_extra_cover_role_excluded_by_cap_cannot_be_placed(h, cap_participation, chosen_as_trainee):
    rota, person = extra_cover_chosen_role_draft(h, cap_participation=cap_participation, chosen_as_trainee=chosen_as_trainee)
    snapshot = h.snapshot(rota)
    snapshot['generation_options'] = {'mode': 'rebalance'}

    validated = evaluate(snapshot)
    assert any(f['code'] == 'OVERTIME_NOT_ALLOWED' and f.get('person_id') == person
               for f in finding_observations(validated))

    result = generate(snapshot, 5, workers=1)
    assert result['status'] == 'requirements_conflict'
    assert result['solver_status'] == 'INFEASIBLE'
    assert result['additions'] == [] and result['removals'] == []
    [person_evidence] = [row for row in result['candidate_evidence'] if row['person_id'] == person]
    assert person_evidence['eligible_and_available'] is False
    assert 'OVERTIME_NOT_ALLOWED' in {r['code'] for r in person_evidence['exclusions']}

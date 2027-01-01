"""A draft answers with today's duty type: each of its settings is either applied, or the draft says that the duty type
changed and cannot be submitted (#4766)."""
from copy import deepcopy
from itertools import product

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.issues import best_replacements
from packages.contracts import schemas as s
from packages.domain import cp_sat, generation
from packages.domain.validation import effective_type_definition, evaluate, prepare_draft_type_safety
from tests.test_generation_apply_scale import completed_proposal

LIMITED = {'programme_required': True}


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
def store(request):
    return request.getfixturevalue(request.param)


class Clinic:
    """A lead, a trainee who is in both programmes and a trainee who is in none; duty types with a supervisor."""

    def __init__(self, h):
        self.h = h
        self.outsider, self.member, self.lead = h.seed['people']
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.query(m.Membership).filter(m.Membership.person_id.in_((self.outsider, self.member))):
                row.category_id = h.seed['trainee_category']
        self.programmes = [h.configure('programmes', {'name': name, 'starts_on': '2020-01-01'})['record']['id']
                           for name in ('First programme', 'Second programme')]
        for person, programme in product((self.member, self.lead), self.programmes):
            h.configure('programme_memberships', {'person_id': person, 'programme_id': programme,
                                                  'starts_on': '2020-01-01', 'ends_on': '2030-01-01'})

    def definition(self, *, on_trainees=False, programmes=(), places=1, named=False):
        # What a save leaves out is kept (#4734): a limit is taken away by sending it switched off.
        return {'purpose': 'staffed', 'requirements': [{'minimum': places}], 'required_programme_ids': list(programmes),
                'supervision': {'trainee_category_ids': [self.h.seed['trainee_category']],
                                'capability_id': self.h.seed['supervisor_capability'], 'trainees_per_supervisor': None,
                                'require_pairing': named,
                                'programme_required': on_trainees}}

    def duty(self, name, **limit):
        return self.h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
                                                     'definition': self.definition(**limit)})['record']

    def change(self, duty, **limit):
        fields = s.CATALOGUE_SCHEMAS['assignment_types'].model_fields
        return self.h.configure('assignment_types', {**{key: duty[key] for key in fields if key in duty},
                                                     'definition': self.definition(**limit)},
                                duty['id'], duty['revision'])['record']

    def rota(self, name, duty, *teams):
        rota = self.h.workspace(name)
        for day, people in enumerate(teams, 5):
            rota = self.h.shift(rota, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00',
                                people=people, typ=duty['id'])['workspace']
        return rota

    def rotas(self, name, duty):
        """A rota with a session that has open places and one the member works; a rota with the outsider put in by hand."""
        return (self.rota(name, duty, [self.lead], [self.lead, self.member]),
                self.rota(name + ', by hand', duty, [self.lead, self.outsider]))

    def answers(self, rota, by_hand):
        """Everybody who decides who works a session: list, check, replacement, both schedulers and Submit."""
        h = self.h
        detail = h.detail(rota)
        workspace = detail['workspace']
        open_session, full_session = (row['id'] for row in sorted(detail['shifts'], key=lambda row: row['start']))
        listed = h.client('coordinator').post('/api/planner/fill-options', json={
            'workspace_id': workspace['id'], 'shift_id': open_session, 'expected_revision': workspace['revision']})
        assert listed.status_code == 200, listed.text
        data = h.snapshot(workspace)
        replacement, = best_replacements(data, {(full_session, self.member): ['replace']}, set(h.seed['people']))
        placed = [scheduler.generate(deepcopy(data), 5) for scheduler in (generation, cp_sat)]
        submitted = h.lifecycle(h.detail(by_hand)['workspace'], 'submit', status=(200, 422))
        return {
            'listed': {row['person_id']: row['status'] for row in listed.json()['candidates']},
            'check': {(row['code'], row['person_id']) for row in evaluate(h.snapshot(by_hand))['findings']
                      if row['severity'] == 'error'},
            'replacement': replacement['replacement_id'],
            'schedulers': [(result['status'], {row['participant']['person_id'] for row in result.get('additions', ())})
                           for result in placed],
            'submit': {(row['code'], row['person_id']) for row in submitted['error']['details']['findings']
                       if row['severity'] == 'error'} if 'error' in submitted else 'submitted'}


@pytest.mark.parametrize('limited', [True, False], ids=['added', 'taken-away'])
def test_an_older_draft_answers_like_a_new_one_after_the_limit_on_trainees_changed(store, limited):
    clinic = Clinic(store)
    duty = clinic.duty('Ward round', on_trainees=not limited, places=3)
    old = clinic.rotas('Older rota', duty)
    duty = clinic.change(duty, on_trainees=limited, places=3)
    answers = clinic.answers(*old)
    assert (answers['listed'][clinic.outsider] == 'blocked') is limited
    assert (('NOT_ELIGIBLE', clinic.outsider) in answers['check']) is limited
    assert (answers['replacement'] == clinic.outsider) is not limited
    assert all((clinic.outsider in placed) is not limited for _, placed in answers['schedulers'])
    if limited:
        assert ('NOT_ELIGIBLE', clinic.outsider) in answers['submit']
    assert not any(code == 'TYPE_VERSION_CHANGED' for code, _ in answers['check'])
    assert answers == clinic.answers(*clinic.rotas('New rota', duty))


def filled(data, scheduler):
    """What a scheduler leaves behind: its status, everybody on the session, and what the check then says."""
    result = scheduler.generate(deepcopy(data), 5)
    session, = data['shifts']
    removed = {row['assignment_id'] for row in result.get('removals', ())}
    people = [row['person_id'] for row in session['participants'] if row['id'] not in removed]
    people += [row['participant']['person_id'] for row in result.get('additions', ())]
    return result['status'], sorted(people), sorted((row['code'], row['person_id'] or '') for row in result.get('issues', ()))


@pytest.mark.parametrize('named', [False, True], ids=['', 'named-supervisors'])
@pytest.mark.parametrize('limited', [True, False], ids=['added', 'taken-away'])
def test_both_schedulers_fill_an_older_draft_like_a_new_one(h, limited, named):
    """Somebody put in by hand counts, or not, by today's limit: neither a place left open nor one person too many."""
    clinic = Clinic(h)
    teams = {'nobody': [], 'lead': [clinic.lead], 'lead and outsider': [clinic.lead, clinic.outsider]}
    duty = clinic.duty('Ward round', on_trainees=not limited, places=2, named=named)
    old = {name: clinic.rota('Older rota, ' + name, duty, team) for name, team in teams.items()}
    duty = clinic.change(duty, on_trainees=limited, places=2, named=named)
    results = {}
    for name, team in teams.items():
        drafts = h.snapshot(old[name]), h.snapshot(clinic.rota('New rota, ' + name, duty, team))
        for scheduler in (generation, cp_sat):
            results[name, scheduler.__name__.rsplit('.')[-1]] = [filled(data, scheduler) for data in drafts]
    assert {key: older for key, (older, _) in results.items()} == {key: new for key, (_, new) in results.items()}
    if not named:
        assert (clinic.member in results['lead and outsider', 'cp_sat'][0][1]) is limited


@pytest.mark.parametrize('before, after', [((), (0,)), ((0,), (1,)), ((0,), ())], ids=['added', 'another', 'taken-away'])
def test_a_limit_on_the_whole_duty_still_asks_for_a_refresh(h, before, after):
    clinic = Clinic(h)
    duty = clinic.duty('Ward round', programmes=[clinic.programmes[i] for i in before])
    old = clinic.rota('Older rota', duty, [clinic.lead, clinic.member])
    clinic.change(duty, programmes=[clinic.programmes[i] for i in after])
    data = h.snapshot(old)
    assert {row['code'] for row in evaluate(data)['findings'] if row['severity'] == 'error'} == {'TYPE_VERSION_CHANGED'}
    assert {scheduler.generate(deepcopy(data), 5)['status'] for scheduler in (generation, cp_sat)} == {'invalid_inputs'}
    assert h.lifecycle(old, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_finished_proposal_from_before_the_limit_places_nobody_it_excludes(store):
    h, clinic = store, Clinic(store)
    duty = clinic.duty('Ward round', places=2)
    rota = clinic.rota('Older rota', duty, [clinic.lead])
    session, = h.snapshot(rota)['shifts']
    job = completed_proposal(h, rota, [{'shift_id': session['id'], 'participant': {
        'person_id': clinic.outsider, 'start': session['start'], 'end': session['end']}}])
    clinic.change(duty, on_trainees=True, places=2)
    applied = h.command('coordinator', 'generation.apply', {'workspace_id': rota['id'], 'job_id': job['id'],
        'reason': 'Review proposed assignment'}, revision=h.detail(rota)['workspace']['revision'])
    assert applied['proposal_retained'] and not applied['reconciliation']['addition_indexes']
    assert h.snapshot(rota)['shifts'][0]['participants'] == session['participants']


def test_a_saved_check_is_worked_out_again_after_the_limit_changed(h):
    clinic = Clinic(h)
    duty = clinic.duty('Ward round')
    rota = clinic.rota('Older rota', duty, [clinic.lead, clinic.outsider])
    saved = h.lifecycle(rota, 'validate')['workspace']
    assert saved['validation']['valid']
    clinic.change(duty, on_trainees=True)
    assert h.snapshot(saved)['fingerprint'] != saved['validation']['fingerprint']
    assert not h.lifecycle(h.detail(saved)['workspace'], 'validate')['workspace']['validation']['valid']


@pytest.mark.parametrize('booked', [True, False], ids=['with-a-session', 'without-a-session'])
@pytest.mark.parametrize('limited', [True, False], ids=['added', 'taken-away'])
def test_the_refresh_preview_shows_the_limit_that_holds(h, limited, booked):
    """Also for a duty type the draft has no session of: a session added now follows today's limit."""
    clinic = Clinic(h)
    duty = clinic.duty('Ward round', on_trainees=not limited)
    team = [clinic.lead, clinic.member]
    rota = clinic.rota('Older rota', duty, *([team] if booked else []))
    clinic.change(duty, on_trainees=limited)
    preview = h.get('coordinator', f"/api/workspaces/{rota['id']}/baseline/refresh-preview")
    field, = (field for change in preview['changes'] for item in change.get('catalogue_changes') or ()
              for field in item['fields'] if field['field'] == 'definition.supervision.programme_required')
    assert not field.get('both_limits')
    assert bool(field['draft']) is bool(field['department']) is limited
    if not booked:
        rota = h.shift(h.detail(rota)['workspace'], people=team, typ=duty['id'])['workspace']
    data = h.snapshot(rota)
    assert bool(effective_type_definition(data, data['shifts'][0])['supervision'].get('programme_required')) is limited


@pytest.mark.parametrize('limited', [True, False], ids=['added', 'taken-away'])
def test_a_published_rota_keeps_the_limit_it_was_issued_with(store, limited):
    from apps.api.snapshots import domain_snapshot
    h, clinic = store, Clinic(store)
    duty = clinic.duty('Ward round', on_trainees=not limited)
    team = [clinic.lead, clinic.outsider if limited else clinic.member]
    issued = h.publish(clinic.rota('Issued rota', duty, team))['workspace']

    def today():
        with transaction(h.app.state.engine) as db:
            data = domain_snapshot(db, db.get(m.Workspace, issued['id']), operational=True)
        return effective_type_definition(data, data['shifts'][0]), [
            row for row in evaluate(data)['findings'] if row['severity'] == 'error']

    before = today()
    assert bool(before[0]['supervision'].get('programme_required')) is not limited and not before[1]
    clinic.change(duty, on_trainees=limited)
    assert today() == before


@pytest.mark.parametrize('issued, captured, live', list(product([False, True], repeat=3)))
def test_the_limit_of_today_holds_whatever_the_draft_saw_before(issued, captured, live):
    def definition(limited):
        return {'requirements': [], 'supervision': {'trainee_category_ids': ['junior'], 'capability_id': 'teaches',
                                                    'trainees_per_supervisor': None, 'require_pairing': False,
                                                    **(LIMITED if limited else {})}}
    session = {'id': 'session', 'workspace_id': 'draft', 'assignment_type_id': 'duty', 'type_revision': 1,
               'type_snapshot': {'definition': definition(issued)}, 'start': '2026-10-04T08:00:00+00:00',
               'end': '2026-10-04T12:00:00+00:00'}
    duty = {'revision': 3, 'definition': definition(live)}
    if captured != live:
        duty['draft_safety'] = {'captured': definition(captured), 'live': definition(live)}
    data = {'workspace': {'id': 'draft', 'status': 'draft', 'base_publication_id': None},
            'organisation': {'timezone': 'UTC'}, 'types': {'duty': duty}}
    data['_draft_type_safety'] = prepare_draft_type_safety(data, [session])
    assert effective_type_definition(data, session) == definition(live)
    assert session['type_snapshot']['definition'] == definition(issued)


ID, OTHER = '00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000002'
# What an older draft does with each setting of a duty type when it differs from today's: two values, the second the
# stricter one where one is.
APPLIED = {'supervision.programme_required': (False, True)}
STRICTER = {'requirements.minimum': (1, 2), 'requirements.maximum': (4, 3), 'requirements.capabilities.minimum': (1, 2),
            'supervision.trainees_per_supervisor': (3, 2), 'supervision.require_pairing': (False, True)}
# A cover period with other hours or skills stands beside the one the draft knows: both hold.
BOTH = {'requirements.from_minute': (0, 30), 'requirements.to_minute': (None, 60),
        'requirements.capabilities.capability_id': (ID, OTHER), 'requirements.distinct_capability_seats': (False, True)}
TOLD = {
    'purpose': ('staffed', 'group'), 'extra_cover': (False, True), 'extra_cover_unfilled': ('open', 'gap'),
    'maximum_duration_minutes': (720, 600), 'default_timing': (None, {'start_time': '08:00', 'end_time': '12:00'}),
    'allowed_category_ids': ([], [ID]), 'allowed_location_type_ids': ([], [ID]), 'programme_required': (False, True),
    'required_programme_ids': ([], [ID]), 'allow_shared_services': (False, True),
    'shared_duty_reason': ('', 'One common duty'), 'resources': ([], [s.ResourceRequirement(resource_pool_id=ID, units=1).model_dump()]),
    'lead': (None, {'minimum': 1}), 'workload_credit_per_hour': (1, 2), 'session_units': (1, 2),
    'mandatory_compensation': (None, s.MandatoryCompensation(date_set_id=ID, participation='staff',
                                                           overtime_rate_bps=13500).model_dump()),
    'session_unit_basis': ('fixed', 'proportional'), 'training_credit_per_hour': (0, 1),
    'fields': ([], [{'key': 'room', 'label': 'Room', 'kind': 'text'}]), 'requirements.target': (None, 2),
    'supervision.trainee_category_ids': ([ID], [ID, OTHER]), 'supervision.capability_id': (ID, OTHER)}
NO_MEANING = {'schema_version', 'colour'}


def every_setting(model=s.TypeDefinition, path=''):
    nested = {'requirements': s.RequirementSegment, 'requirements.capabilities': s.CapabilityClause,
              'supervision': s.Supervision}
    for name in model.model_fields:
        inner = nested.get(path + name)
        yield from every_setting(inner, path + name + '.') if inner else (path + name,)


def test_each_setting_of_a_duty_type_is_sorted_into_what_an_older_draft_does_with_it():
    assert set(every_setting()) == APPLIED.keys() | STRICTER.keys() | BOTH.keys() | TOLD.keys() | NO_MEANING


def test_each_setting_of_a_duty_type_is_applied_or_told_when_it_differs(h):
    base = h.snapshot(h.shift(h.workspace())['workspace'])
    template = {**s.TypeDefinition().model_dump(), 'requirements': [{'from_minute': 0, 'to_minute': None, 'minimum': 1,
        'target': None, 'maximum': 4, 'capabilities': [{'capability_id': ID, 'minimum': 1}],
        'distinct_capability_seats': False}],
        'supervision': {'trainee_category_ids': [ID], 'capability_id': ID, 'trainees_per_supervisor': 3,
                        'require_pairing': False, 'programme_required': False}}

    def given(path, value):
        definition = row = deepcopy(template)
        *way, name = path.split('.')
        for step in way:
            row = row[step][0] if isinstance(row[step], list) else row[step]
        row[name] = value
        return definition

    def read(definition, path):
        for step in path.split('.'):
            definition = definition[0] if isinstance(definition, list) else definition
            definition = definition.get(step)
        return definition

    wrong = []
    for path, values in {**APPLIED, **STRICTER, **BOTH, **TOLD}.items():
        for old, new in (values, values[::-1]):
            data = deepcopy(base)
            session, = data['shifts']
            duty = data['types'][session['assignment_type_id']]
            duty.pop('draft_safety', None)
            session['type_snapshot'] = {**deepcopy(duty), 'definition': given(path, old)}
            duty.update(definition=given(path, new), revision=session['type_revision'] + 1)
            data['_draft_type_safety'] = prepare_draft_type_safety(data, data['shifts'])
            told = any(row['code'] == 'TYPE_VERSION_CHANGED' and row['severity'] == 'error'
                       for row in evaluate(data)['findings'])
            result = effective_type_definition(data, session)
            if path in TOLD:
                right = told
            elif path in BOTH:
                right = not told and all(any(read({'requirements': [row]}, path) == value for row in result['requirements'])
                                         for value in values)
            else:
                right = not told and (read(result, path) or False) == (new if path in APPLIED else values[1])
            if not right:
                wrong.append((path, old, new, told))
    assert not wrong


@pytest.mark.parametrize('limited', [True, False], ids=['supervised-later', 'no-longer-supervised'])
def test_supervision_set_later_holds_and_taken_away_keeps_only_the_supervisor(limited):
    whole = {'trainee_category_ids': ['junior'], 'capability_id': 'teaches', 'trainees_per_supervisor': 2, **LIMITED}
    old, new = ({'requirements': [], 'supervision': value} for value in ((None, whole) if limited else (whole, None)))
    session = {'id': 'session', 'workspace_id': 'draft', 'assignment_type_id': 'duty', 'type_revision': 1,
               'type_snapshot': {'definition': old}, 'start': '2026-10-04T08:00:00+00:00',
               'end': '2026-10-04T12:00:00+00:00'}
    data = {'workspace': {'id': 'draft', 'status': 'draft', 'base_publication_id': None},
            'organisation': {'timezone': 'UTC'}, 'types': {'duty': {'revision': 2, 'definition': new}}}
    data['_draft_type_safety'] = prepare_draft_type_safety(data, [session])
    kept = effective_type_definition(data, session)['supervision']
    assert kept == whole if limited else kept == {key: value for key, value in whole.items() if key not in LIMITED}

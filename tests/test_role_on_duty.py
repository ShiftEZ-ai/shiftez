"""What somebody is on a duty is read by rank and skill on its day, whoever placed them, unless a planner chose (#5418)."""
from contextlib import contextmanager
from copy import deepcopy
from functools import partial

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker import main as worker
from apps.worker.main import process_one
from packages.domain import supervision_teams, validation
from packages.domain.cp_sat import generate
from packages.domain.input_manifest import manifest, shift_input
from packages.domain.validation import chosen_role, participation_for, role_on_duty, stored_role
from .conftest import TEST_ZONE
from .test_blank_strength_stored import numbered
from .test_generation_superseded_apply import apply
from .test_template_scheduler_audit import use_cp_sat
from .test_todays_lists_stored import WEEKS
from .test_validation_score_wave2_equivalence import _public, _rich_department, _stamp_previous

both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
QUOTA = {'kind': 'block_quota', 'starts_on': '2026-09-06', 'ends_on': '2026-10-18', 'metric': 'duties'}
RULES = {
    'supervised every week': ({'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 7, 'same_supervisor': False},
                              'SUPERVISION_CONTINUITY'),
    'one duty as staff': ({**QUOTA, 'comparison': 'maximum', 'amount': 1, 'participation': ['staff']}, 'QUOTA_ABOVE_MAXIMUM'),
    'two duties as trainee': ({**QUOTA, 'comparison': 'minimum', 'amount': 2, 'participation': ['trainee']}, 'QUOTA_BELOW_MINIMUM')}


def errors(check):
    return {f['code'] for f in check['findings'] if f['severity'] == 'error'}


def by_hand(check):
    return [f for f in check['findings'] if f['code'] == 'ROLE_SET_BY_HAND']


def filled(h, rota, person, additions, **options):
    """Auto-schedule places this person on so many duties more."""
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation', 'generation_scope': {
        'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]},
        'protection': 'keep_existing'}}, revision=rota['revision'])['job']
    while h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] in ('queued', 'running'):
        assert process_one(h.app.state.engine, settings=h.settings, **options)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded' and len(job['result']['additions']) == additions, job.get('error_code')
    return apply(h, rota, job)['workspace']


def staffed(h, way, rule=None, **seat):
    """A supervisor and a trainee on one duty in each of two weeks; the trainee is placed by `way`."""
    if way == 'full':
        use_cp_sat(h)
    supervisor = h.seed['people'][1]
    person = h.configure('people', {'display_name': 'Synthetic trainee'})['record']['id']  # without the skill to supervise
    h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
    h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']
    member = h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': rank['id'], 'starts_on': '2020-01-01'})['record']
    duty = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2, 'maximum': 2}], 'maximum_duration_minutes': 960, 'supervision': {
            'trainee_category_ids': [rank['id']], 'require_pairing': True, 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': None}}})['record']
    if rule:
        h.policy(rule, {'person_id': person})
    rota = h.workspace('Synthetic two weeks', '2026-10-04', '2026-10-18')
    for start, end in WEEKS:
        people = [{'person_id': supervisor, 'start': start, 'end': end}]
        if way == 'hand':
            people.append({'person_id': person, 'start': start, 'end': end, 'supervisor_person_id': supervisor, **seat})
        rota = h.shift(rota, start, end, typ=duty['id'], people=people)['workspace']
    if way != 'hand':
        rota = filled(h, rota, person, 2, **({'scheduler': partial(generate, time_budget_seconds=5)} if way == 'full' else {}))
    return h.detail(rota)['workspace'], person, member


def ends(h, member):
    h.command('coordinator', 'membership.end', {'ends_on': '2026-10-04', 'reason': 'Synthetic end of training'}, member['id'], member['revision'])


def check(h, rota):
    return h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']


def places(h, rota, person):
    return [(shift, p) for shift in h.detail(rota)['shifts'] for p in shift['participants'] if p['person_id'] == person]


def save(h, rota, shift, person, **change):
    """The session form: everybody comes back with what is stored, and one person with `change`."""
    fields = ('person_id', 'start', 'end', 'participation', 'overtime', 'supervisor_person_id', 'team_lead', 'segments', 'fixed')
    people = [{**{key: p[key] for key in fields}, **(change if p['person_id'] == person else {})} for p in shift['participants']]
    return h.command('coordinator', 'shift.update', {'workspace_id': rota['id'], 'shift_id': shift['id'], 'participants': people,
        **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}},
        revision=h.detail(rota)['workspace']['revision'])['workspace']


@both
@pytest.mark.parametrize('rule', RULES)
@pytest.mark.parametrize('way', ['basic', 'full', 'hand'])
def test_a_rank_that_ended_is_seen_whoever_placed_the_person(h, way, rule):
    definition, code = RULES[rule]
    rota, _, member = staffed(h, way, definition)
    assert not errors(check(h, rota))
    ends(h, member)
    refused = h.lifecycle(h.detail(rota)['workspace'], 'submit', status=422)
    assert refused['error']['code'] == 'VALIDATION_FAILED'
    found = check(h, rota)
    assert errors(found) == {code} and not by_hand(found)


@both
@pytest.mark.parametrize('way', ['basic', 'hand'])
def test_a_published_rota_keeps_its_answer_and_the_check_of_today_says_the_change(h, way):
    rule, code = RULES['supervised every week']
    rota, _, member = staffed(h, way, rule)
    h.publish(rota)
    ends(h, member)
    [publication] = h.get('coordinator', '/api/publications')['publications']
    issued = h.get('coordinator', '/api/publications/' + publication['id'])
    today = h.get('coordinator', f"/api/publications/{publication['id']}/coverage")
    assert not errors(issued['original_validation']) and errors(today['evaluation']) == {code}
    amendment = h.workspace('Synthetic amendment', '2026-10-04', '2026-10-18', base=publication['id'])
    assert errors(check(h, amendment)) == {code}


@pytest.mark.parametrize('change', [{'overtime': True}, {'fixed': True}])
def test_a_save_that_leaves_the_role_alone_does_not_choose_it(h, change):
    rule, code = RULES['supervised every week']
    rota, person, member = staffed(h, 'basic', rule)
    for shift, _ in places(h, rota, person):
        save(h, rota, shift, person, **change)
    ends(h, member)
    found = check(h, rota)
    assert errors(found) == {code} and not by_hand(found)


def test_a_role_that_differs_from_the_rank_stays_chosen_through_save_copy_and_undo(h):
    rota, person, member = staffed(h, 'hand')
    ends(h, member)
    for shift, _ in places(h, rota, person):
        save(h, rota, shift, person, participation='trainee')
    [advice] = by_hand(check(h, rota))
    assert (advice['person_id'], advice['severity']) == (person, 'info')
    assert (advice['detail']['role'], advice['detail']['by_rank']) == ('trainee', 'staff')
    shift, _ = places(h, rota, person)[0]
    save(h, rota, shift, person, overtime=True)
    assert [chosen_role(p) for _, p in places(h, rota, person)] == ['trainee', 'trainee']
    now = h.detail(rota)['workspace']
    copy = h.command('coordinator', 'workspace.create', {'name': 'Synthetic copy', 'starts_on': '2026-10-18', 'ends_on': '2026-11-01',
        'source_workspace_id': now['id'], 'source_revision': now['revision'], 'copy_people': True})['workspace']
    assert [chosen_role(p) for _, p in places(h, copy, person)] == ['trainee', 'trainee']
    save(h, rota, places(h, rota, person)[0][0], person, participation='staff')
    assert [chosen_role(p) for _, p in places(h, rota, person)] == [None, 'trainee']
    now = h.detail(rota)['workspace']
    h.command('coordinator', 'workspace.undo', {'reason': 'Synthetic undo'}, now['id'], now['revision'])
    assert [chosen_role(p) for _, p in places(h, rota, person)] == ['trainee', 'trainee']


@both
@pytest.mark.parametrize('way', ['basic', 'full'])
def test_auto_schedule_fills_a_rota_that_holds_a_role_kept_by_hand(h, way):
    """The advice belongs to a person and to no session, so a run that checks session by session leaves it out."""
    if way == 'full':
        use_cp_sat(h)  # before the first request: a client signed in earlier keeps asking the app without the solver
    rota, person, member = staffed(h, 'hand', participation='trainee')
    ends(h, member)
    assert len(by_hand(check(h, rota))) == 1
    start, end = '2026-10-15T08:00:00+02:00', '2026-10-15T12:00:00+02:00'
    duty, supervisor = places(h, rota, person)[0][0]['assignment_type_id'], h.seed['people'][1]
    rota = h.shift(h.detail(rota)['workspace'], start, end, typ=duty, people=[
        {'person_id': supervisor, 'start': start, 'end': end}])['workspace']
    rota = filled(h, rota, person, 1, **({'scheduler': partial(generate, time_budget_seconds=5)} if way == 'full' else {}))
    assert [chosen_role(p) for _, p in places(h, rota, person)] == ['trainee', 'trainee', None]
    assert len(by_hand(check(h, rota))) == 1


def test_a_save_about_somebody_else_keeps_the_advice():
    """The check after a save reads again only what the save touched, and says the same as a whole check."""
    data = _rich_department(n_people=10, n_days=7, shifts_per_day=2)
    supervision = {'capability_id': 'skill', 'trainee_category_ids': ['another'], 'trainees_per_supervisor': 1, 'require_pairing': False}
    for holder in (*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])):
        holder['definition'] = {**holder['definition'], 'supervision': supervision}
    one, two = data['shifts'][0]['participants'][0], next(
        p for shift in data['shifts'] for p in shift['participants'] if p['person_id'] != data['shifts'][0]['participants'][0]['person_id'])
    one['participation'] = two['participation'] = 'supervisor'
    data['input_manifest'] = manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    previous = _stamp_previous(validation.evaluate(data, session_parts=True), data)
    assert {f['person_id'] for f in by_hand(previous)} == {one['person_id'], two['person_id']}
    before = {'workspace': data['workspace'], 'shifts': deepcopy(data['shifts'])}
    one['overtime'] = not one.get('overtime', False)
    data['input_manifest'] = manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    scope = validation.incremental_edit_scope(data, before, previous, {})
    assert scope and two['person_id'] not in scope['people']
    again, whole = (validation.evaluate({**data, **part}, session_parts=True) for part in ({'_partial': scope}, {}))
    assert _public(again) == _public(whole) and len(by_hand(again)) == 2


@pytest.mark.parametrize('mode', ['fill_gaps', 'rebalance'])
@pytest.mark.parametrize('way', ['basic', 'full'])
def test_auto_schedule_again_does_not_hide_a_rank_that_ended(h, way, mode):
    rule, code = RULES['supervised every week']
    rota, person, member = staffed(h, way, rule)
    ends(h, member)
    now = h.detail(rota)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
        'generation_options': {'mode': mode}}, revision=now['revision'])['job']
    options = {'scheduler': partial(generate, time_budget_seconds=5)} if way == 'full' else {}
    while h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] in ('queued', 'running'):
        assert process_one(h.app.state.engine, settings=h.settings, **options)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded', job.get('error_code')
    if job['result'].get('additions') or job['result'].get('removals'):
        apply(h, rota, job)
    assert places(h, rota, person) and errors(check(h, rota)) == {code}
    now = h.detail(rota)['workspace']
    h.command('coordinator', 'workspace.submit', {'reason': 'Synthetic submit'}, now['id'], now['revision'], status=422)


@pytest.mark.parametrize('chosen', [True, False])
def test_only_a_role_chosen_against_the_rank_goes_along_with_a_move_and_a_swap(h, chosen):
    rota, person, member = staffed(h, 'hand' if chosen else 'basic')
    ends(h, member)
    if chosen:
        for shift, _ in places(h, rota, person):
            save(h, rota, shift, person, participation='trainee')
    expected = 'trainee' if chosen else None
    other = h.configure('people', {'display_name': 'Synthetic colleague'})['record']['id']
    h.command('credentialer', 'eligibility.create', {'person_id': other, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
    h.command('coordinator', 'membership.create', {'person_id': other, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    (first, seat), (second, there) = places(h, rota, person)
    # Another colleague takes the second duty, so that the two can swap.
    keep = [{key: p[key] for key in ('person_id', 'start', 'end')} for p in second['participants'] if p['person_id'] != person]
    fields = {key: second[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
    h.command('coordinator', 'shift.update', {'workspace_id': rota['id'], 'shift_id': second['id'], **fields, 'participants': [
        *keep, {'person_id': other, 'start': second['start'], 'end': second['end']}]}, revision=h.detail(rota)['workspace']['revision'])

    def role(on):
        [(shift, place)] = places(h, rota, person)
        assert shift['id'] == on['id']
        return chosen_role(place)
    for target in (second, first):  # there, and back again
        now = h.detail(rota)
        seats = {p['person_id']: p['id'] for shift in now['shifts'] for p in shift['participants'] if p['person_id'] in (person, other)}
        h.command('coordinator', 'draft.swap', {'workspace_id': rota['id'], 'first_assignment_id': seats[person],
            'second_assignment_id': seats[other], 'reason': 'Synthetic swap'}, revision=now['workspace']['revision'])
        assert role(target) == expected
    now = h.detail(rota)['workspace']
    h.command('coordinator', 'shift.update', {'workspace_id': rota['id'], 'shift_id': second['id'], **fields, 'participants': keep},
              revision=now['revision'])
    [(_, seat)] = places(h, rota, person)
    h.command('coordinator', 'draft.move', {'workspace_id': rota['id'], 'assignment_id': seat['id'], 'target_shift_id': second['id'],
        'reason': 'Synthetic move', **({'supervisor_person_id': h.seed['people'][1]} if chosen else {})}, revision=h.detail(rota)['workspace']['revision'])
    assert role(second) == expected


def test_a_notice_and_the_history_say_what_was_changed_and_never_a_role_that_nobody_chose(h):
    from apps.worker.main import duty_changes_text
    rota, person, _ = staffed(h, 'basic')
    published = h.publish(rota)
    amendment = h.workspace('Synthetic amendment', '2026-10-04', '2026-10-18', base=published['publication_id'])
    shift, seat = places(h, amendment, person)[0]
    assert seat['participation'] == 'trainee'  # as Auto-schedule stored it
    amendment = save(h, amendment, shift, person, overtime=True)
    edits = str(h.get('coordinator', f"/api/workspaces/{amendment['id']}/shifts/{shift['id']}/history"))
    assert 'Overtime changed for' in edits and 'Participation changed for' not in edits
    done = h.publish(amendment)
    with transaction(h.app.state.engine) as db:
        [told] = db.query(m.Outbox).filter(m.Outbox.event_key == 'publication:' + done['publication_id'])
        assert set(told.payload['person_changes']) == {person}
        was, now = duty_changes_text(told.payload['person_changes'][person], 'Etc/GMT-2')
    assert was.endswith(' · as trainee') and now.endswith(' · as trainee, overtime')


def test_a_role_of_an_earlier_version_is_asked_about_once_and_blocks_nothing(h):
    rota, person, member = staffed(h, 'hand', participation='trainee')
    assert not by_hand(check(h, rota))  # it says what the rank says
    with transaction(h.app.state.engine, write=True) as db:
        for place in db.query(m.Assignment).filter(m.Assignment.person_id == person):
            place.source = None
    ends(h, member)
    found = check(h, rota)
    assert len(by_hand(found)) == 1 and not errors(found)
    h.publish(h.detail(rota)['workspace'])


def test_a_rank_that_changes_in_the_night_counts_only_when_it_holds_for_the_whole_duty(h):
    rota, person, member = staffed(h, 'hand')
    data = h.snapshot(rota)
    shift = next(row for row in data['shifts'] if row['workspace_id'] == rota['id'])
    night = {**shift, 'id': 'night', 'start': '2026-10-05T20:00:00+02:00', 'end': '2026-10-06T08:00:00+02:00'}
    seat = {**next(p for p in shift['participants'] if p['person_id'] == person), 'start': night['start'], 'end': night['end']}

    def ending(day):
        rows = [{**row, 'ends_on': day} if row['id'] == member['id'] else row for row in data['memberships']]
        view = {key: value for key, value in data.items() if key == '_duty_categories' or not key.startswith('_')}
        return role_on_duty({**view, 'memberships': rows}, night, seat)
    assert ending('2026-10-07') == 'trainee' and ending('2026-10-06') != 'trainee' and ending('2026-10-05') != 'trainee'


@pytest.mark.parametrize('ranks,says', [
    ([('first', '2020-01-01', '2026-10-06')], 'staff'), ([('first', '2026-10-06', None)], 'staff'), ([('first', '2026-10-05', None)], 'trainee'),
    ([('first', '2020-01-01', '2026-10-06'), ('second', '2026-10-06', None)], 'trainee'),
    ([('first', '2020-01-01', '2026-10-06'), ('other', '2026-10-06', None)], 'staff')],
    ids=['ends in the night', 'begins in the night', 'begins before', 'another trainee rank', 'another rank'])
@pytest.mark.parametrize('source', ['auto_schedule', 'manual'])
def test_a_rank_that_begins_ends_or_becomes_another_is_read_on_the_day_whoever_placed_the_person(ranks, says, source):
    start, end = '2026-10-05T20:00:00+02:00', '2026-10-06T08:00:00+02:00'
    data = {'organisation': {'timezone': TEST_ZONE}, 'types': {'t': {'department_id': 'd'}}, 'grants': [],
            'categories': {key: {'id': key, 'starts_on': '2020-01-01', 'ends_on': None} for key in ('first', 'second', 'other')},
            'capabilities': {'skill': {'id': 'skill', 'starts_on': '2020-01-01', 'ends_on': None}},
            'memberships': [{'id': key, 'person_id': 'p', 'department_id': 'd', 'category_id': key, 'starts_on': first, 'ends_on': last}
                            for key, first, last in ranks]}
    seat = {'id': 'x', 'person_id': 'p', 'start': start, 'end': end, 'source': source,
            'participation': 'trainee' if source == 'auto_schedule' and says == 'staff' else 'staff'}  # what the scheduler once stored
    night = {'id': 'n', 'assignment_type_id': 't', 'service_ids': ['s'], 'start': start, 'end': end, 'participants': [seat],
             'type_snapshot': {'definition': {'supervision': {'trainee_category_ids': ['first', 'second'], 'capability_id': 'skill'}}}}
    assert role_on_duty(data, night, seat) == says


@contextmanager
def before_the_update(patch, check_number=100):
    """The last builds that took the stored role as the answer, with their own numbers."""
    with numbered(patch, f'manual-core-{check_number}', {98: 'cp-sat-97'}.get(check_number, f'cp-sat-{check_number}'), f'bounded-greedy-{check_number - 21}') as earlier:
        for module in (validation, supervision_teams):
            earlier.setattr(module, 'chosen_role', lambda p: None if p['participation'] == 'staff' else p['participation'])
        yield


@pytest.mark.parametrize('check_number', [98, 99, 100])
@pytest.mark.parametrize('rule', ['supervised every week', 'two duties as trainee'])
def test_an_open_draft_checked_before_the_update_needs_a_new_check_which_says_the_rank_that_ended(h, monkeypatch, rule, check_number):
    definition, code = RULES[rule]
    rota, person, member = staffed(h, 'basic', definition)
    ends(h, member)
    with before_the_update(monkeypatch, check_number):
        assert not errors(check(h, rota))
        assert h.detail(rota)['workspace']['validation_current'] is True
    now = h.detail(rota)['workspace']
    assert now['validation_current'] is False
    refused = h.lifecycle(now, 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED' and code in errors(refused['details'])
    assert code in errors(check(h, rota))
    assert h.detail(rota)['workspace']['validation_current'] is True


@pytest.mark.parametrize('check_number', [98, 99, 100])
@pytest.mark.parametrize('state', ['finished', 'running'])
def test_a_proposal_and_a_run_of_before_the_update_are_refused_where_only_a_limit_reads_differently(h, monkeypatch, state, check_number):
    use_cp_sat(h)
    rota, person, member = staffed(h, 'hand', RULES['two duties as trainee'][0], participation='trainee')
    with transaction(h.app.state.engine, write=True) as db:  # as Auto-schedule stored them: the limit held
        for place in db.query(m.Assignment).filter(m.Assignment.person_id == person):
            place.source = 'auto_schedule'
    open_day = [stamp.replace('2026-10-05', '2026-10-07') for stamp in WEEKS[0]]
    rota = h.shift(rota, *open_day, typ=h.detail(rota)['shifts'][0]['assignment_type_id'], people=[])['workspace']
    ends(h, member)
    before = [p['id'] for shift in h.detail(rota)['shifts'] for p in shift['participants']]
    with before_the_update(monkeypatch, check_number):
        job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation'}, revision=rota['revision'])['job']
        if state == 'running':
            claim = worker.retry_write(h.app.state.engine, worker.claim_job)
            worker.prepare_deferred_generation(h.app.state.engine, claim, h.settings)
        while state == 'finished' and h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] in ('queued', 'running'):
            assert process_one(h.app.state.engine, settings=h.settings, scheduler=partial(generate, time_budget_seconds=5))
    if state == 'running':  # its worker stops for the update, and its lease runs out
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Job, job['id']).heartbeat_at = m.now().replace(year=2020)
        process_one(h.app.state.engine, settings=h.settings)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    if state == 'running':
        assert (job['status'], job['error_code'], job.get('result')) == ('failed', 'STALE_SCHEDULER', None)
    else:
        assert job['status'] == 'succeeded', job.get('error_code')
        assert apply(h, rota, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
    assert job['result_stale'] is True
    assert [p['id'] for shift in h.detail(rota)['shifts'] for p in shift['participants']] == before


def test_who_chose_a_role():
    place = {'id': 'a', 'person_id': 'p', 'participation': 'trainee', 'start': WEEKS[0][0], 'end': WEEKS[0][1]}
    for source, chosen in (('auto_schedule', None), ('swap', None), ('manual', 'trainee'), ('import', 'trainee'), (None, 'trainee')):
        assert chosen_role({**place, 'source': source}) == chosen
        assert chosen_role({**place, 'participation': 'staff', 'source': source}) is None
        read = shift_input({'participants': [{**place, 'source': source}], 'type_snapshot': {}})['participants'][0]
        assert bool(read.get('role_by_rank')) is (chosen is None)
        # Taken over as it is, it stays what it was; another role is a choice.
        assert stored_role('trainee', 'manual', {**place, 'source': source}) == ('trainee' if chosen else 'staff')
        assert stored_role('supervisor', 'manual', {**place, 'source': source}) == 'supervisor'
    assert stored_role('trainee', 'swap', {**place, 'source': 'swap'}) == 'trainee'
    assert participation_for({'_participation_cache': {('p', 's', 1, 2): 'trainee'}}, 'p', {'id': 's'}, 1, 2) == 'trainee'

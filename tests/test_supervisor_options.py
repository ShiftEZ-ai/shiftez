"""Supervisor options: the shared validator's per-interval verdict on naming one trainee's supervisor.

Synthetic people and records only. Every offered supervisor is one the session save accepts; every refused one is
refused by the save with the same pairing problem. People are listed and named only with authority on the
session's local day. The endpoint never writes."""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import supervisor_options
from packages.contracts import schemas as s
from .governance_support import other_department_person
from .historical_staffing import retained_staffing
from .test_be_wave4_draft_actions import DAY, REASON, edit_command, post, state
from .unit_seed import fast_shift, fast_workspace

PATH = '/api/planner/supervisor-options'
NIGHT = ('2026-10-04T20:00:00+02:00', '2026-10-05T08:00:00+02:00')


def supervised(h, *, grant=None, minimum=1, per_supervisor=1):
    """A synthetic trainee rank, supervision qualification and supervised duty; `grant` None records no grant."""
    trainee, supervisor, other = h.seed['people']
    rank = h.configure('categories', {'name': 'Synthetic options trainee rank', 'starts_on': '2020-01-01'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank, 'starts_on': '2020-01-01'})
    capability = h.configure('capabilities', {'name': 'Synthetic options supervision',
                                              'starts_on': '2020-01-01'})['record']['id']
    if grant is not None:
        h.command('credentialer', 'grant.create', {'person_id': supervisor, 'capability_id': capability,
            'starts_on': '2020-01-01', 'evidence': 'Synthetic supervision qualification', **grant})
    typ = h.configure('assignment_types', {'name': 'Synthetic options supervised duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': minimum}], 'supervision': {'trainee_category_ids': [rank],
            'capability_id': capability, 'trainees_per_supervisor': per_supervisor,
            'require_pairing': False}}})['record']['id']
    return SimpleNamespace(trainee=trainee, supervisor=supervisor, other=other, typ=typ, rank=rank,
                           capability=capability)


def local_person(h, name, **membership):
    """A synthetic person whose only local link is one dated department membership."""
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=h.seed['organisation_id'], display_name=name)
        db.add(person)
        db.flush()
        db.add(m.Membership(department_id=h.seed['department_id'], category_id=h.seed['category'],
                            person_id=person.id, **membership))
        return person.id


def share(h, enabled):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).share_people_between_departments = enabled


def seat(person, span=DAY, **fields):
    return {'person_id': person, 'start': span[0], 'end': span[1], **fields}


def inputs(shift):
    return [{key: row[key] for key in s.ParticipantInput.model_fields if key in row} for row in shift['participants']]


def body(h, w, typ, people, trainee, span=DAY, shift_id=None):
    return {'workspace_id': w['id'], 'expected_revision': w['revision'], 'trainee_person_id': trainee,
            **({'shift_id': shift_id} if shift_id else {}),
            'shift': {'assignment_type_id': typ, 'location_id': h.seed['locations'][0],
                      'service_ids': [h.seed['services'][0]], 'start': span[0], 'end': span[1], 'attributes': {},
                      'participants': people}}


def ask(h, value, status=200, role='coordinator'):
    response = h.client(role).post(PATH, json=value)
    assert response.status_code == status, response.text
    return response.json()


def listed(result):
    return {row['supervisor_person_id'] for row in result['decisions']}


def decision(result, person):
    return next(row for row in result['decisions'] if row['supervisor_person_id'] == person)


def codes(row):
    return [reason['code'] for interval in row['intervals'] for reason in interval['reasons']]


def assert_generic_refusal(error):
    assert error == {'code': 'NOT_FOUND', 'message': 'Person not found', 'details': None}


def saved_session(h, case, span=DAY, *, gap=False):
    """The trainee and both other people saved unpaired on one supervised session (`gap`: no one can supervise)."""
    people = [seat(case.trainee, span, participation='trainee'), seat(case.supervisor, span), seat(case.other, span)]
    created = (retained_staffing(h, fast_workspace(h), *span, typ=case.typ, people=people) if gap
               else fast_shift(h, fast_workspace(h), *span, typ=case.typ, people=people))
    w = created['workspace']
    shift = next(row for row in h.detail(w)['shifts'] if row['id'] == created['shift_id'])
    return w, shift


def name(shift, trainee, supervisor):
    return [{**row, 'supervisor_person_id': supervisor} if row['person_id'] == trainee else row
            for row in inputs(shift)]


@pytest.mark.parametrize(('grant', 'expected'), [
    ({}, None),
    (None, 'GRANT_MISSING'),
    ({'ends_on': '2026-10-01'}, 'GRANT_EXPIRED'),
    ({'starts_on': '2026-10-05'}, 'GRANT_NOT_YET_VALID'),
    ('second-clinic', 'GRANT_WRONG_CLINIC'),
], ids=['current', 'missing', 'expired', 'future', 'other-clinic'])
def test_editor_options_match_the_session_save(h, grant, expected):
    if grant == 'second-clinic':
        grant = {'service_id': h.seed['services'][1]}
    case = supervised(h, grant=grant)
    w, shift = saved_session(h, case, gap=expected is not None)
    before = state(h, w)
    result = ask(h, body(h, w, case.typ, inputs(shift), case.trainee, shift_id=shift['id']))
    assert state(h, w) == before  # read-only: no content, revision, history, receipt or outbox change
    assert result['is_trainee'] is True and result['expected_revision'] == w['revision']
    assert listed(result) <= {case.supervisor, case.other}
    row = decision(result, case.supervisor)
    if expected is None:
        assert result['eligible_ids'] == [case.supervisor] and row['eligible']
        assert all(interval['eligible'] and not interval['reasons'] for interval in row['intervals'])
    else:
        assert case.supervisor not in result['eligible_ids'] and not row['eligible']
        reason = next(r for i in row['intervals'] for r in i['reasons'] if r['code'] == expected)
        assert reason['credential_remediable'] is True and reason['message']
    assert result['can_manage_credentials'] is False  # a coordinator cannot record grants
    # Manual save parity: the same named link saves exactly when offered, or is refused atomically.
    edit = edit_command(w, shift, name(shift, case.trainee, case.supervisor))
    if expected is None:
        saved = post(h, edit)
        link = next(p for row in saved['shifts'] if row['id'] == shift['id'] for p in row['participants']
                    if p['person_id'] == case.trainee)['supervisor_person_id']
        assert link == case.supervisor
    else:
        error = post(h, edit, status=422)['error']
        assert error['code'] == 'EDIT_INVALID'
        assert any(f['code'] == 'SUPERVISION_PAIRING' for f in error['details']['findings'])
        assert state(h, w) == before


def test_partial_grant_marks_each_day_of_an_overnight_duty(h):
    case = supervised(h, grant={'ends_on': '2026-10-05'})
    w = fast_workspace(h)
    people = [seat(case.trainee, NIGHT, participation='trainee'), seat(case.supervisor, NIGHT)]
    row = decision(ask(h, body(h, w, case.typ, people, case.trainee, span=NIGHT)), case.supervisor)
    assert not row['eligible']
    first, second = row['intervals']
    assert first['eligible'] and not first['reasons']
    assert not second['eligible'] and [r['code'] for r in second['reasons']] == ['GRANT_EXPIRED']
    assert first['end'] == second['start']


def test_candidate_trace_reports_mandatory_rest_without_private_details(h):
    case = supervised(h, grant={})
    h.policy({'kind': 'min_rest', 'hours': 11})
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 14, 'group_by': 'supervisor'},
             {'person_id': case.trainee})
    w = fast_workspace(h)
    prior = ('2026-10-04T00:00:00+02:00', '2026-10-04T04:00:00+02:00')
    fast_shift(h, w, *prior, typ=case.typ, people=[seat(case.supervisor, prior, participation='supervisor')])
    w = h.detail(w)['workspace']
    target = fast_shift(h, w, *DAY, typ=case.typ, people=[
        seat(case.trainee, participation='trainee'), seat(case.supervisor), seat(case.other)])
    w, target = target['workspace'], next(row for row in h.detail(target['workspace'])['shifts']
                                          if row['id'] == target['shift_id'])

    # Eligible already-seated supervisor stays consistent across decision and intervals despite pre-existing MIN_REST.
    eligible_result = ask(h, body(h, w, case.typ, inputs(target), case.trainee, shift_id=target['id']))
    eligible_trace = decision(eligible_result, case.supervisor)
    assert eligible_trace['eligible'] is True
    assert all(interval['eligible'] and not interval['reasons'] for interval in eligible_trace['intervals'])

    # Once pairing is refused (supervisor at cap), pairing_reasons surfaces the mandatory rest code without private facts.
    other_day = ('2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')
    fast_shift(h, w, *other_day, typ=case.typ, people=[
        seat(case.trainee, other_day, participation='trainee', supervisor_person_id=case.supervisor),
        seat(case.supervisor, other_day, participation='supervisor')])
    w = h.detail(w)['workspace']
    result = ask(h, body(h, w, case.typ, inputs(target), case.trainee, shift_id=target['id']))

    trace = decision(result, case.supervisor)
    assert trace['eligible'] is False
    assert all(not interval['eligible'] for interval in trace['intervals'])
    assert 'MIN_REST' in codes(trace)
    assert all('display_name' not in reason and 'private' not in reason['message'].lower()
               for interval in trace['intervals'] for reason in interval['reasons'])


def test_trainee_classification_is_separate_from_the_exact_choice(h):
    case = supervised(h, grant={})
    w = fast_workspace(h)
    # A dated trainee rank needs a supervisor even when booked as staff and alone on the duty.
    alone = ask(h, body(h, w, case.typ, [seat(case.trainee, participation='staff')], case.trainee))
    assert (alone['is_trainee'], alone['eligible_ids'], alone['decisions']) == (True, [], [])
    # With the qualified supervisor present the classification is unchanged; the choice is exactly that person.
    paired = ask(h, body(h, w, case.typ, [seat(case.trainee), seat(case.supervisor), seat(case.other)], case.trainee))
    assert paired['is_trainee'] is True and paired['eligible_ids'] == [case.supervisor]
    assert not decision(paired, case.other)['eligible']
    # Ordinary staff on a supervised duty, and anyone on a duty without supervision, need none; nobody is listed.
    staff = ask(h, body(h, w, case.typ, [seat(case.other), seat(case.supervisor)], case.other))
    assert (staff['is_trainee'], staff['eligible_ids'], staff['decisions']) == (False, [], [])
    plain = ask(h, body(h, w, h.seed['type'], [seat(case.trainee), seat(case.supervisor)], case.trainee))
    assert (plain['is_trainee'], plain['eligible_ids'], plain['decisions']) == (False, [], [])


@pytest.mark.parametrize('membership', [
    {'starts_on': date(2020, 1, 1), 'ends_on': date(2026, 10, 1)},
    {'starts_on': date(2026, 10, 20)},
], ids=['expired-local', 'future-only-local'])
def test_a_past_or_future_local_link_is_neither_listed_nor_newly_saved(h, membership):
    case = supervised(h, grant={})
    former = local_person(h, 'Synthetic dated supervisor', **membership)
    w, shift = saved_session(h, case)
    result = ask(h, body(h, w, case.typ, [*inputs(shift), seat(former)], case.trainee, shift_id=shift['id']))
    assert former not in listed(result) and former not in result['eligible_ids']
    assert case.supervisor in result['eligible_ids']
    # The same person as trainee is refused without saying who or why.
    refused = ask(h, body(h, w, case.typ, [seat(former), seat(case.supervisor)], former), status=404)
    assert_generic_refusal(refused['error'])
    # The save names nobody without destination-day authority, even with a historical local link.
    before = state(h, w)
    error = post(h, edit_command(w, shift, [*name(shift, case.trainee, former), seat(former)]), status=404)['error']
    assert_generic_refusal(error)
    assert state(h, w) == before


def test_shared_people_follow_the_organisation_switch_and_its_revocation(h):
    case = supervised(h, grant={})
    shared = other_department_person(h)
    w = fast_workspace(h)
    value = body(h, w, case.typ, [seat(case.trainee), seat(case.supervisor), seat(shared)], case.trainee)
    share(h, True)
    result = ask(h, value)
    assert shared in listed(result) and shared not in result['eligible_ids']
    assert 'MEMBERSHIP_MISSING' in codes(decision(result, shared))  # not appointed here: never certified
    share(h, False)  # revoked: the same proposal is refused without saying who
    assert_generic_refusal(ask(h, value, status=404)['error'])


def test_another_organisations_person_is_refused_without_detail(h):
    case = supervised(h, grant={})
    with transaction(h.app.state.engine, write=True) as db:
        foreign = m.Organisation(name='Synthetic other organisation')
        db.add(foreign)
        db.flush()
        stranger = m.Person(organisation_id=foreign.id, display_name='Fictional stranger')
        db.add(stranger)
        db.flush()
        stranger = stranger.id
    share(h, True)
    w = fast_workspace(h)
    for people, trainee in (([seat(case.trainee), seat(stranger)], case.trainee),
                            ([seat(stranger), seat(case.supervisor)], stranger)):
        response = ask(h, body(h, w, case.typ, people, trainee), status=404)
        assert_generic_refusal(response['error'])
        assert stranger not in str(response) and 'Fictional' not in str(response)


def test_unconfigured_saved_links_are_kept_and_never_listed(h):
    case = supervised(h, grant={})
    former = local_person(h, 'Synthetic retired supervisor', starts_on=date(2020, 1, 1), ends_on=date(2026, 10, 1))
    created = fast_shift(h, fast_workspace(h), *DAY, people=[seat(case.trainee), seat(case.supervisor)])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == created['shift_id'],
                                                              m.Assignment.person_id == case.trainee))
        row.supervisor_person_id = former
    w = h.detail(created['workspace'])['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == created['shift_id'])
    people = [{k: v for k, v in p.items() if k != 'supervisor_person_id'} for p in inputs(shift)]
    result = ask(h, body(h, w, h.seed['type'], people, case.trainee, shift_id=shift['id']))
    assert (result['is_trainee'], result['eligible_ids'], result['decisions']) == (False, [], [])
    saved = post(h, edit_command(w, shift, people))  # the omitted link keeps the saved one
    kept = next(p for r in saved['shifts'] if r['id'] == shift['id'] for p in r['participants']
                if p['person_id'] == case.trainee)
    assert kept['supervisor_person_id'] == former


def test_options_need_a_draft_coordinator_the_current_revision_and_the_trainee(h):
    case = supervised(h, grant={})
    w, shift = saved_session(h, case)
    people = inputs(shift)
    value = body(h, w, case.typ, people, case.trainee, shift_id=shift['id'])
    for role in ('staff', 'approver', 'credentialer'):
        h.client(role)  # sign-in is audited; sign in before the no-write baseline
    before = state(h, w)
    for role in ('staff', 'approver', 'credentialer'):
        ask(h, value, status=403, role=role)
    assert ask(h, {**value, 'expected_revision': w['revision'] + 1}, status=409)['error']['code'] == 'STALE_REVISION'
    others = [p for p in people if p['person_id'] != case.trainee]
    ask(h, {**value, 'shift': {**value['shift'], 'participants': others}}, status=422)  # trainee not proposed
    ask(h, {**value, 'move_assignment_id': shift['participants'][0]['id']}, status=422)  # a move sends no body
    ask(h, {key: v for key, v in value.items() if key != 'shift'}, status=422)  # nothing proposed
    assert state(h, w) == before


def test_destination_authority_reads_do_not_grow_with_the_people_named(h):
    share(h, True)
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')
    shift = {'start': DAY[0]}
    statements = []

    def counted(*_):
        statements.append(1)

    engine = h.app.state.engine
    counts = []
    for people in (h.seed['people'][:1], [*h.seed['people'], other_department_person(h)]):
        statements.clear()
        event.listen(engine, 'before_cursor_execute', counted)
        try:
            with transaction(engine) as db:
                allowed = supervisor_options.destination_people(db, actor, people, shift)
        finally:
            event.remove(engine, 'before_cursor_execute', counted)
        assert allowed == set(people)
        counts.append(len(statements))
    assert counts[1] <= counts[0] + 1  # one shared-people read at most, never one read per person


@pytest.mark.parametrize(('code', 'disclosed'), [
    ('GRANT_EXPIRED', True), ('NOT_QUALIFIED', False), ('UNAVAILABLE', False), ('MIN_REST', False),
    ('CAPACITY_FULL', False)])
def test_reasons_disclose_credentials_only_to_readers(code, disclosed):
    from packages.domain import supervisor_reasons
    reader = SimpleNamespace(permits=lambda *roles: True)
    hidden = SimpleNamespace(permits=lambda *roles: False)
    shown = supervisor_options._reason(supervisor_options.disclosure_for(reader), code)
    assert shown['code'] == code and shown['message'] and shown['credential_remediable'] is disclosed
    restricted = supervisor_options._reason(supervisor_options.disclosure_for(hidden), code)
    if code in supervisor_options.CREDENTIAL_CODES or code in (supervisor_reasons.ATTENDANCE_CODES | supervisor_reasons.REST_CODES):
        assert restricted == supervisor_options.RESTRICTED and restricted['credential_remediable'] is False
    else:
        assert restricted == shown


def test_automatic_naming_chooses_the_lowest_loaded_supervisor(monkeypatch):
    """pick=True balances across linked shifts (ignoring cancelled shifts), while ask=False keeps ambiguous trainees open."""
    shift = {
        'id': 'shift', 'type_snapshot': {'definition': {'supervision': {'require_pairing': True}}},
        'participants': [
            {'id': 'trainee-seat', 'person_id': 'trainee', 'start': DAY[0], 'end': DAY[1]},
        ],
    }
    linked_shift = {
        'id': 'linked-shift', 'type_snapshot': {'definition': {'supervision': {'require_pairing': True}}},
        'participants': [
            {'id': 'other-seat', 'person_id': 'trainee', 'start': DAY[0], 'end': DAY[1],
             'supervisor_person_id': 'busy'},
        ],
    }
    cancelled_shift = {
        'id': 'cancelled-shift', 'cancelled': True,
        'type_snapshot': {'definition': {'supervision': {'require_pairing': True}}},
        'participants': [
            {'id': 'cancelled-seat', 'person_id': 'other', 'start': DAY[0], 'end': DAY[1],
             'supervisor_person_id': 'free'},
            {'id': 'cancelled-seat-2', 'person_id': 'other-2', 'start': DAY[0], 'end': DAY[1],
             'supervisor_person_id': 'free'},
        ],
    }
    proposed = {'shifts': [shift]}
    monkeypatch.setattr(supervisor_options, 'supervisor_choices',
                        lambda *_args, **_kwargs: {'is_trainee': True, 'eligible_ids': ['busy', 'free']})
    monkeypatch.setattr(supervisor_options, 'domain_snapshot',
                        lambda *_args, **_kwargs: {'shifts': [shift, linked_shift, cancelled_shift]})
    monkeypatch.setattr('packages.domain.validation.attached_to', lambda *_args, **_kwargs: {})
    monkeypatch.setattr('packages.domain.validation.presence_intervals',
                        lambda participant: [(participant['start'], participant['end'])])

    open_trainees = supervisor_options.name_supervisors(
        None, None, None, proposed, [('shift', 'trainee')], ask=False)
    assert open_trainees == ['trainee']
    assert 'supervisor_person_id' not in shift['participants'][0]

    returned = supervisor_options.name_supervisors(
        None, None, None, proposed, [('shift', 'trainee')], pick=True)

    assert returned == []
    assert shift['participants'][0]['supervisor_person_id'] == 'free'


def test_every_reason_code_has_safe_wording():
    from packages.domain import supervisor_reasons
    produced = {'NOT_PRESENT', 'PERSON_INACTIVE', 'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED', 'ELIGIBILITY_MISSING',
                'OVERLAPPING_DUTY', 'SUPERVISOR_IS_TRAINEE', 'SKILL_NOT_CURRENT', 'NOT_QUALIFIED',
                'RANK_NOT_SUPERVISED', 'ATTACHMENT_ELSEWHERE', 'CAPACITY_FULL', 'PAIRING_REFUSED',
                *supervisor_reasons.GRANT_CODES, *supervisor_reasons.ATTENDANCE_CODES,
                *supervisor_reasons.REST_CODES}
    assert produced <= set(supervisor_options.MESSAGES)


def test_draft_move_omits_an_unset_supervisor_from_its_payload():
    value = s.DraftMove(workspace_id='00000000-0000-4000-8000-000000000001',
                        assignment_id='00000000-0000-4000-8000-000000000002',
                        target_shift_id='00000000-0000-4000-8000-000000000003', reason=REASON)
    assert 'supervisor_person_id' not in value.model_dump(mode='json')
    explicit = s.DraftMove.model_validate({**value.model_dump(mode='json'), 'supervisor_person_id': None})
    assert explicit.model_dump(mode='json') == value.model_dump(mode='json')


def set_local_dates(h, person, **dates):
    """Change only the dates of `person`'s own local department membership (their local authority)."""
    with transaction(h.app.state.engine, write=True) as db:
        rows = db.scalars(select(m.Membership).where(m.Membership.person_id == person,
                                                     m.Membership.department_id == h.seed['department_id'])).all()
        assert rows
        for row in rows:
            for key, value in dates.items():
                setattr(row, key, value)


def at(day):
    return f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00'


def retimed(shift, span):
    return {**shift, 'start': span[0], 'end': span[1],
            'participants': [{**p, 'start': span[0], 'end': span[1]} for p in shift['participants']]}


def link_of(shift, person):
    return next(p for p in shift['participants'] if p['person_id'] == person)['supervisor_person_id']


def seat_id(shift, person):
    return next(p for p in shift['participants'] if p['person_id'] == person)['id']


def assert_seat_refusal(error, seats):
    """A saved pair that cannot be kept: only the visible seats, never who or why."""
    assert error == {'code': 'SUPERVISOR_UNAVAILABLE', 'details': {'seats': seats},
                     'message': 'A named supervisor cannot be kept on this session’s day. '
                                'Choose another supervisor for these seats.'}


@pytest.mark.parametrize('link', ['omitted', 'explicit'])
@pytest.mark.parametrize(('dates', 'saved_on', 'moved_to'), [
    ({'ends_on': date(2026, 10, 5)}, '2026-10-04', '2026-10-06'),
    ({'starts_on': date(2026, 10, 5)}, '2026-10-06', '2026-10-04'),
], ids=['into-expired-local', 'into-future-only-local'])
def test_a_retimed_supervised_session_rechecks_its_saved_supervisor(h, dates, saved_on, moved_to, link):
    case = supervised(h, grant={})
    set_local_dates(h, case.supervisor, **dates)
    span = at(saved_on)
    created = fast_shift(h, fast_workspace(h), *span, typ=case.typ, people=[
        seat(case.trainee, span, participation='trainee', supervisor_person_id=case.supervisor),
        seat(case.supervisor, span)])
    w = h.detail(created['workspace'])['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == created['shift_id'])
    assert link_of(shift, case.trainee) == case.supervisor
    target = retimed(shift, at(moved_to))
    people = inputs(target)
    if link == 'omitted':
        people = [{k: v for k, v in p.items() if k != 'supervisor_person_id'} for p in people]
    before = state(h, w)
    options = ask(h, body(h, w, case.typ, people, case.trainee, span=at(moved_to), shift_id=shift['id']))
    assert case.supervisor not in listed(options) and options['eligible_ids'] == []
    edit = edit_command(w, target, people)
    seats = [{'assignment_id': seat_id(shift, case.trainee), 'person_id': case.trainee}]
    preview = h.client('coordinator').post('/api/planner/preview', json=edit)
    assert preview.status_code == 409, preview.text
    assert_seat_refusal(preview.json()['error'], seats)
    assert_seat_refusal(post(h, edit, status=409)['error'], seats)
    # No fallback supervisor, no clear, no revision, history, receipt or outbox: the session is as it was.
    assert state(h, w) == before


def test_sharing_revoked_after_preview_refuses_the_saved_shared_supervisor(h):
    case = supervised(h, grant={})
    shared = other_department_person(h)
    share(h, True)
    created = fast_shift(h, fast_workspace(h), *DAY, typ=case.typ, people=[
        seat(case.trainee, participation='trainee'), seat(case.supervisor)])
    with transaction(h.app.state.engine, write=True) as db:  # a shared supervisor saved while sharing was on
        db.add(m.Assignment(shift_id=created['shift_id'], segments=[], **s.ParticipantInput(
            person_id=shared, start=DAY[0], end=DAY[1]).model_dump(exclude={'segments'})))
        db.scalar(select(m.Assignment).where(m.Assignment.shift_id == created['shift_id'],
                                             m.Assignment.person_id == case.trainee)).supervisor_person_id = shared
    w = h.detail(created['workspace'])['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == created['shift_id'])
    edit = edit_command(w, shift, inputs(shift))
    trial = h.client('coordinator').post('/api/planner/preview', json=edit)
    assert trial.status_code == 200, trial.text
    share(h, False)
    before = state(h, w)
    error = post(h, edit, status=409)['error']
    assert_seat_refusal(error, [{'assignment_id': seat_id(shift, case.trainee), 'person_id': case.trainee}])
    assert state(h, w) == before and link_of(next(r for r in h.detail(w)['shifts'] if r['id'] == shift['id']),
                                             case.trainee) == shared


def test_copying_carries_links_as_new_associations_on_the_copy_day(h):
    case = supervised(h, grant={})
    former = local_person(h, 'Synthetic retired copy supervisor', starts_on=date(2020, 1, 1), ends_on=date(2026, 10, 1))
    set_local_dates(h, case.supervisor, ends_on=date(2026, 10, 5))
    supervised_row = fast_shift(h, fast_workspace(h), *DAY, typ=case.typ, people=[
        seat(case.trainee, participation='trainee', supervisor_person_id=case.supervisor), seat(case.supervisor)])
    w = supervised_row['workspace']

    def copy_of(w, shift_id, days=2):
        return {'workspace_id': w['id'], 'shift_ids': [shift_id], 'offset_days': days, 'reason': REASON}

    before = state(h, w)
    refused = h.command('coordinator', 'shift.copy', copy_of(w, supervised_row['shift_id']), revision=w['revision'],
                        status=404)
    assert_generic_refusal(refused['error'])
    assert state(h, w) == before
    plain = fast_shift(h, w, *at('2026-10-05'), people=[seat(case.trainee, at('2026-10-05')),
                                                       seat(case.other, at('2026-10-05'))])
    with transaction(h.app.state.engine, write=True) as db:  # a historical link on a duty without supervision
        db.scalar(select(m.Assignment).where(m.Assignment.shift_id == plain['shift_id'],
                                             m.Assignment.person_id == case.trainee)).supervisor_person_id = former
    w = h.detail(plain['workspace'])['workspace']
    before = state(h, w)
    # A copy is a new association on a new day: the legacy link is not carried without current authority.
    refused = h.command('coordinator', 'shift.copy', copy_of(w, plain['shift_id']), revision=w['revision'], status=404)
    assert_generic_refusal(refused['error'])
    assert state(h, w) == before


def test_bulk_session_creation_names_nobody_without_destination_authority(h):
    from .test_bulk_draft_session_creation import creation
    case = supervised(h, grant={})
    former = local_person(h, 'Synthetic former bulk supervisor', starts_on=date(2020, 1, 1), ends_on=date(2026, 10, 1))
    w = fast_workspace(h)
    item = creation(h, w)
    item['payload']['participants'] = [seat(case.trainee, supervisor_person_id=former), seat(former)]
    before = state(h, w)
    error = h.command('coordinator', 'bulk.apply', {'items': [item], 'reason': REASON}, status=404)['error']
    assert (error['code'], error['message']) == ('NOT_FOUND', 'Person not found')
    assert state(h, w) == before


def test_a_bulk_edit_with_a_note_answers_for_a_lapsed_link_as_the_save_does(h):
    """The reason names nobody and the session is unchanged, which bulk refuses; the lapsed link is still answered first."""
    case = supervised(h, grant={})
    created = fast_shift(h, fast_workspace(h), *DAY, typ=case.typ, people=[
        seat(case.trainee, participation='trainee', supervisor_person_id=case.supervisor), seat(case.supervisor)])
    w = h.detail(created['workspace'])['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == created['shift_id'])
    edit = edit_command(w, shift, inputs(shift))
    item = {'item_kind': 'shift.update', 'target_id': w['id'], 'expected_revision': w['revision'], 'payload': edit['payload']}
    kept = h.command('coordinator', 'bulk.apply', {'items': [item], 'reason': REASON}, status=409)['error']
    assert kept['code'] == 'EDIT_INVALID' and 'one person' in kept['message']
    set_local_dates(h, case.supervisor, ends_on=date(2026, 10, 1))
    before = state(h, w)
    saved = post(h, edit, status=409)['error']
    bulk = h.command('coordinator', 'bulk.apply', {'items': [item], 'reason': REASON}, status=409)['error']
    assert saved['code'] == bulk['code'] == 'SUPERVISOR_UNAVAILABLE' and saved['message'] == bulk['message']
    assert state(h, w) == before


def add_shared_link(h, shift_id, trainee, shared, span=DAY):
    """A shared supervisor seated and linked as saved state (sharing was on when it was named)."""
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Assignment(shift_id=shift_id, segments=[], **s.ParticipantInput(
            person_id=shared, start=span[0], end=span[1]).model_dump(exclude={'segments'})))
        db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift_id,
                                             m.Assignment.person_id == trainee)).supervisor_person_id = shared


def test_a_retained_shared_supervisor_survives_a_namesake_but_a_new_choice_does_not(h):
    case = supervised(h, grant={})
    shared = other_department_person(h)
    share(h, True)
    created = fast_shift(h, fast_workspace(h), *DAY, typ=case.typ, people=[
        seat(case.trainee, participation='trainee'), seat(case.supervisor)])
    add_shared_link(h, created['shift_id'], case.trainee, shared)
    other_department_person(h)  # a namesake joins elsewhere in the organisation
    w = h.detail(created['workspace'])['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == created['shift_id'])
    # The exact saved pair on the same configured session and day is retained in options, preview and save.
    assert shared in listed(ask(h, body(h, w, case.typ, inputs(shift), case.trainee, shift_id=shift['id'])))
    edit = edit_command(w, shift, inputs(shift))
    assert h.client('coordinator').post('/api/planner/preview', json=edit).status_code == 200
    saved = post(h, edit)
    assert link_of(next(r for r in saved['shifts'] if r['id'] == shift['id']), case.trainee) == shared
    # The same person as a new choice on another session is ambiguous: refused without saying who or why.
    w = saved['workspace']
    fresh = [seat(case.trainee, at('2026-10-06'), supervisor_person_id=shared), seat(shared, at('2026-10-06'))]
    value = {**body(h, w, case.typ, fresh, case.trainee, span=at('2026-10-06'))['shift'],
             'workspace_id': w['id'], 'override_reason': REASON}
    before = state(h, w)
    error = post(h, {'kind': 'shift.create', 'expected_revision': w['revision'], 'payload': value}, status=404)['error']
    assert_generic_refusal(error)
    assert state(h, w) == before


def test_refusals_never_tell_a_hidden_person_from_an_unknown_one(h):
    case = supervised(h, grant={})
    hidden = local_person(h, 'Synthetic hidden supervisor', starts_on=date(2020, 1, 1), ends_on=date(2026, 10, 1))
    with transaction(h.app.state.engine, write=True) as db:
        foreign = m.Organisation(name='Synthetic unrelated organisation')
        db.add(foreign)
        db.flush()
        stranger = m.Person(organisation_id=foreign.id, display_name='Fictional unrelated person')
        db.add(stranger)
        db.flush()
        unknown = stranger.id
    # A new choice: hidden, foreign and never-seen ids are refused identically.
    w, shift = saved_session(h, case)
    new_choice = [post(h, edit_command(w, shift, name(shift, case.trainee, pid)), status=404)['error']
                  for pid in (hidden, unknown, '00000000-0000-4000-8000-00000000abcd')]
    assert new_choice[0] == new_choice[1] == new_choice[2]
    assert_generic_refusal(new_choice[0])
    # A saved pair that can no longer be kept: identical seat-only refusals for a hidden and an unknown supervisor.
    refusals = []
    for pid in (hidden, unknown):
        w, shift = saved_session(h, case)
        with transaction(h.app.state.engine, write=True) as db:
            db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift['id'],
                                                 m.Assignment.person_id == case.trainee)).supervisor_person_id = pid
        w = h.detail(w)['workspace']
        shift = next(r for r in h.detail(w)['shifts'] if r['id'] == shift['id'])
        before = state(h, w)
        error = post(h, edit_command(w, shift, inputs(shift)), status=409)['error']
        assert_seat_refusal(error, [{'assignment_id': seat_id(shift, case.trainee), 'person_id': case.trainee}])
        assert pid not in str(error) and state(h, w) == before
        refusals.append({**error, 'details': None})
    assert refusals[0] == refusals[1]


def retype(h, typ, supervision):
    """Change the live type's supervision as a catalogue edit does: a new type revision and new scheduling inputs."""
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.AssignmentType, typ)
        row.definition = {**{k: v for k, v in row.definition.items() if k != 'supervision'},
                          **({'supervision': supervision} if supervision else {})}
        row.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def test_effective_supervision_is_resolved_per_session_as_the_validator_does(h):
    """Issued, captured and live definitions in both drift directions; two sessions of one type may differ."""
    from apps.api.errors import Problem
    from apps.api.snapshots import domain_snapshot, workspace_content
    from packages.domain.validation import supervision_configured
    from .governance_support import second_department
    case = supervised(h, grant={})
    with transaction(h.app.state.engine) as db:
        supervision = db.get(m.AssignmentType, case.typ).definition['supervision']
    retype(h, case.typ, None)
    w = fast_workspace(h)  # captures the type without supervision
    first = fast_shift(h, w, *DAY, typ=case.typ, people=[case.supervisor])  # issued without supervision
    retype(h, case.typ, supervision)
    second = fast_shift(h, first['workspace'], *NIGHT, typ=case.typ, people=[case.other])  # issued with it
    captured = fast_workspace(h, name='Synthetic captured supervision draft')  # captures the supervised type
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')
    engine = h.app.state.engine

    def resolved(workspace_id):
        with transaction(engine) as db:
            workspace = db.get(m.Workspace, workspace_id)
            rows = workspace_content(db, workspace)['shifts']
            data = domain_snapshot(db, workspace)
            ours = supervisor_options.configured_sessions(db, actor, workspace, rows)
            validator = {row['id']: supervision_configured(data, row) for row in data['shifts']
                         if row['workspace_id'] == workspace_id}
            assert ours == validator  # one rule: the validator's own resolution for every session
            proposal = {'id': None, 'assignment_type_id': case.typ, 'type_snapshot': None,
                        'start': DAY[0], 'end': DAY[1]}
            return ours, supervisor_options.session_configured(db, actor, workspace, proposal)

    # The live type gained supervision: it tightens the session issued without it.
    sessions, proposal = resolved(w['id'])
    assert sessions == {first['shift_id']: True, second['shift_id']: True} and proposal is True
    retype(h, case.typ, None)
    # The live type dropped it again: only the session issued with supervision keeps it; nothing was captured.
    sessions, proposal = resolved(w['id'])
    assert sessions == {first['shift_id']: False, second['shift_id']: True} and proposal is False
    # Captured only: a draft whose baseline captured supervision keeps it for a session saved now.
    assert resolved(captured['id']) == ({}, True)
    # The options answer carries the same decision for an editor proposal and for each Move target.
    w = h.detail(w)['workspace']
    shifts = {row['id']: row for row in h.detail(w)['shifts']}
    editor = ask(h, body(h, w, case.typ, [seat(case.supervisor)], case.supervisor))
    assert editor['supervision_configured'] is False and editor['is_trainee'] is False and not editor['decisions']
    held = ask(h, body(h, captured, case.typ, [seat(case.supervisor)], case.supervisor))
    assert held['supervision_configured'] is True and held['is_trainee'] is False and not held['decisions']
    moves = {}
    for source, target, person in ((first, second, case.supervisor), (second, first, case.other)):
        moving = next(p['id'] for p in shifts[source['shift_id']]['participants'] if p['person_id'] == person)
        moves[target['shift_id']] = ask(h, {'workspace_id': w['id'], 'expected_revision': w['revision'],
                                            'trainee_person_id': person, 'shift_id': target['shift_id'],
                                            'move_assignment_id': moving})['supervision_configured']
    assert moves == {second['shift_id']: True, first['shift_id']: False}
    # The type is read in the actor's scope: another department's type is not found.
    second_department(h)
    foreign = h.command('separate-admin', 'catalogue.create', {'catalogue': 'assignment_types', 'value': {
        'name': 'Synthetic other department duty', 'starts_on': '2020-01-01', 'definition': {
            'requirements': [{'minimum': 1}]}}, 'reason': 'Synthetic other department type'})['record']['id']
    with transaction(engine) as db, pytest.raises(Problem) as refused:
        supervisor_options.session_configured(db, actor, db.get(m.Workspace, w['id']), {
            'id': None, 'assignment_type_id': foreign, 'type_snapshot': None, 'start': DAY[0], 'end': DAY[1]})
    assert refused.value.status == 404


def test_strict_checks_for_many_sessions_read_once_per_local_day(h):
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')
    people = h.seed['people']
    engine, statements, counts = h.app.state.engine, [], []

    def counted(*_):
        statements.append(1)

    for requests in ([({'start': DAY[0]}, {people[0]})],
                     [({'start': at('2026-10-04')[0]}, {pid}) for pid in people] * 3,
                     [({'start': at(day)[0]}, set(people)) for day in ('2026-10-04', '2026-10-05')]):
        statements.clear()
        event.listen(engine, 'before_cursor_execute', counted)
        try:
            with transaction(engine) as db:
                supervisor_options.require_destination_people_by_day(db, actor, requests)
        finally:
            event.remove(engine, 'before_cursor_execute', counted)
        counts.append(len(statements))
    assert counts[1] == counts[0]  # nine sessions on one day: one check
    assert counts[2] <= 2 * counts[0]  # two days: one check each


def test_series_reconcile_checks_carried_pairs_atomically_and_keeps_unconfigured_ones(h):
    from .test_series_reconciliation import amend_template, materialise, reconcile, template
    case = supervised(h, grant={})
    former = local_person(h, 'Synthetic retired series supervisor', starts_on=date(2020, 1, 1), ends_on=date(2026, 10, 1))
    outcomes = {}
    for label, typ, supervisor in (('configured', case.typ, case.supervisor), ('unconfigured', h.seed['type'], former)):
        series = template(h, days=(0,), assignment_type_id=typ)
        w = materialise(h, series)
        [row] = [r for r in h.detail(w)['shifts'] if r['series_id'] == series['id']]
        with transaction(h.app.state.engine, write=True) as db:
            for person, link in ((case.trainee, supervisor), (case.supervisor, None)):
                db.add(m.Assignment(shift_id=row['id'], segments=[], **s.ParticipantInput(
                    person_id=person, start=row['start'], end=row['end'],
                    supervisor_person_id=link).model_dump(exclude={'segments'})))
        if label == 'configured':
            set_local_dates(h, case.supervisor, ends_on=date(2026, 10, 5))  # lapses before the occurrence day
        w = h.detail(w)['workspace']
        row = next(r for r in h.detail(w)['shifts'] if r['id'] == row['id'])
        series = amend_template(h, series)
        before = state(h, w)
        outcomes[label] = reconcile(h, w, series, status=(409, 200), replace_modified=True)
        if label == 'configured':
            assert_seat_refusal(outcomes[label]['error'],
                                [{'assignment_id': seat_id(row, case.trainee), 'person_id': case.trainee}])
            assert state(h, w) == before  # atomic: nothing dropped, rematched or rewritten
            set_local_dates(h, case.supervisor, ends_on=None)
        else:
            kept = next(r for r in h.detail(w)['shifts'] if r['id'] == row['id'])
            assert link_of(kept, case.trainee) == former  # an unchanged legacy link on a duty without supervision


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_candidate_evaluation_never_holds_the_writer(h, monkeypatch):
    import threading
    import uuid
    from .governance_support import identity
    case = supervised(h, grant={})
    w = fast_workspace(h)
    identity(h, 'options-bystander', ['coordinator'])
    other = h.command('options-bystander', 'workspace.create', {'name': 'Synthetic unrelated rota', 'starts_on':
        '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None}, hydrate_validation=False)['workspace']
    h.client('coordinator')  # sign-in is audited: before the baseline
    before = state(h, w)
    entered, release, replies = threading.Event(), threading.Event(), {}
    real = supervisor_options.people_index

    def held(source):
        entered.set()
        assert release.wait(120)
        return real(source)

    monkeypatch.setattr(supervisor_options, 'people_index', held)
    value = body(h, w, case.typ, [seat(case.trainee, participation='trainee'), seat(case.supervisor)], case.trainee)
    asking = threading.Thread(target=lambda: replies.update(options=h.client('coordinator').post(PATH, json=value)))
    asking.start()
    try:
        assert entered.wait(120)  # candidate evaluation is running and held here
        unrelated = {'kind': 'shift.create', 'expected_revision': other['revision'], 'payload': {
            'workspace_id': other['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
            'service_ids': [h.seed['services'][0]], 'start': DAY[0], 'end': DAY[1], 'attributes': {},
            'participants': [seat(case.other)], 'override_reason': REASON}}
        saving = threading.Thread(target=lambda: replies.update(save=h.client('options-bystander').post(
            '/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json=unrelated)))
        saving.start()
        saving.join(120)
        assert not saving.is_alive() and replies['save'].status_code == 200, replies.get('save')
    finally:
        release.set()
        asking.join(120)
    assert replies['options'].status_code == 200, replies['options'].text
    assert replies['options'].json()['eligible_ids'] == [case.supervisor]
    after = state(h, w)
    assert after[0] == before[0]  # the rolled-back editor trial left the rota, its revision and history as they were
    # Global evidence moved only by the unrelated save: one change set, one audit event and one receipt.
    assert after[1] == (before[1][0] + 1, before[1][1] + 1, before[1][2] + 1, before[1][3])


def crowd(h, w, shift_id, count):
    """`count` more empty copies of one saved session in the same draft, written directly: a large real draft."""
    from datetime import timedelta
    from sqlalchemy import inspect
    with transaction(h.app.state.engine, write=True) as db:
        template = db.get(m.Shift, shift_id)
        services = list(db.scalars(select(m.ShiftService.service_id).where(m.ShiftService.shift_id == shift_id)))
        fields = [attr.key for attr in inspect(m.Shift).column_attrs if attr.key not in ('id', 'lineage_id')]
        for number in range(1, count + 1):
            row = m.Shift(**{key: getattr(template, key) for key in fields}, id=m.uid())
            row.start, row.end = (template.start + timedelta(minutes=5 * number),
                                  template.end + timedelta(minutes=5 * number))
            db.add(row)
            db.add_all(m.ShiftService(shift_id=row.id, service_id=service) for service in services)
        workspace = db.get(m.Workspace, w['id'])
        workspace.revision += 1
        workspace.content_revision += 1
        return {'id': workspace.id, 'revision': workspace.revision}


def assignment_of(h, shift_id, person):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(m.Assignment.id).where(m.Assignment.shift_id == shift_id,
                                                       m.Assignment.person_id == person))


def move_body(w, person, assignment_id, target_id):
    return {'workspace_id': w['id'], 'expected_revision': w['revision'], 'trainee_person_id': person,
            'shift_id': target_id, 'move_assignment_id': assignment_id}


def large_draft(h, typ, person, *, workspace=None):
    """A Move source with `person`, an empty target and over 1000 sessions in all, of one type."""
    source = fast_shift(h, workspace or fast_workspace(h), *DAY, typ=typ, people=[person])
    target = fast_shift(h, source['workspace'], *NIGHT, typ=typ, people=[])
    w = crowd(h, target['workspace'], target['shift_id'], 1003)
    return w, source['shift_id'], target['shift_id'], assignment_of(h, source['shift_id'], person)


def forbid_whole_rota(monkeypatch):
    def expensive(*_, **__):
        raise AssertionError('the whole-rota snapshot or staffing trial ran for an unconfigured session')
    for name in ('domain_snapshot', 'people_index', 'supervision_plan', 'supervision_pool_context'):
        monkeypatch.setattr(supervisor_options, name, expensive)


def test_an_unconfigured_session_is_answered_before_the_whole_rota_bound(h, monkeypatch):
    """Over 1000 sessions: ordinary Move and editor still get the authoritative unconfigured answer, only after
    the tenant, proposal, revision, inputs, group, person and destination checks; denied and stale still refuse."""
    staff = h.seed['people'][0]
    # Saved while the draft is small: saving into the crowded one checks the whole rota, which is not under test here.
    later = fast_shift(h, fast_workspace(h), '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[])
    w, source, target, moving = large_draft(h, h.seed['type'], staff, workspace=later['workspace'])
    shifts = {row['id']: row for row in h.detail(w)['shifts'] if row['id'] in (source, target)}
    assert len(h.detail(w)['shifts']) > supervisor_options.MAX_SCOPE_SHIFTS
    forbid_whole_rota(monkeypatch)
    unconfigured = {'supervision_configured': False, 'is_trainee': False, 'eligible_ids': [], 'decisions': []}
    move = ask(h, move_body(w, staff, moving, target))
    editor = ask(h, body(h, w, h.seed['type'], inputs(shifts[source]), staff, shift_id=source))
    added = ask(h, body(h, w, h.seed['type'], [seat(staff, NIGHT)], staff, span=NIGHT))  # Add session
    for answer in (move, editor, added):
        assert {key: answer[key] for key in unconfigured} == unconfigured
    # Denied and stale: refused exactly as before, never answered as unconfigured.
    assert ask(h, {**move_body(w, staff, moving, target), 'expected_revision': w['revision'] - 1},
               status=409)['error']['code'] == 'STALE_REVISION'
    assert ask(h, move_body(w, h.seed['people'][1], moving, target), status=422)['error']['code'] == 'TRAINEE_MISMATCH'
    ask(h, move_body(w, staff, moving, target), status=403, role='staff')
    # A person without authority on the target's local day is not found, before any verdict.
    leaver = local_person(h, 'Synthetic leaving colleague', starts_on=date(2020, 1, 1), ends_on=date(2026, 10, 5))
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Assignment(shift_id=source, person_id=leaver,
                            start=datetime.fromisoformat(DAY[0]).astimezone(timezone.utc),
                            end=datetime.fromisoformat(DAY[1]).astimezone(timezone.utc)))
        workspace = db.get(m.Workspace, w['id'])
        workspace.revision += 1
        workspace.content_revision += 1
        w = {'id': workspace.id, 'revision': workspace.revision}
    assert_generic_refusal(ask(h, move_body(w, leaver, assignment_of(h, source, leaver), later['shift_id']),
                               status=404)['error'])
    # Inputs that change after an externally prepared proposal still refuse as stale, never with a verdict.
    w = h.detail(w)['workspace']
    shifts = {row['id']: row for row in h.detail(w)['shifts'] if row['id'] == source}
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')
    inp = s.SupervisorOptionsInput.model_validate(
        body(h, w, h.seed['type'], inputs(shifts[source]), staff, shift_id=source))
    with transaction(h.app.state.engine) as db:
        prepared = supervisor_options.editor_proposal(db, actor, inp)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, actor.organisation_id).input_revision += 1
    from apps.api.errors import Problem
    with transaction(h.app.state.engine) as db, pytest.raises(Problem) as stale:
        supervisor_options.evaluate_options(db, actor, inp, prepared=prepared)
    assert (stale.value.status, stale.value.code) == (409, 'STALE_INPUTS')


def test_a_captured_only_supervised_session_keeps_the_whole_rota_bound(h):
    """The live type has no supervision but the draft captured it: configured, so the session bound still refuses."""
    case = supervised(h, grant={})
    captured = fast_workspace(h)
    with transaction(h.app.state.engine) as db:
        supervision = db.get(m.AssignmentType, case.typ).definition['supervision']
    retype(h, case.typ, None)
    w, source, target, moving = large_draft(h, case.typ, case.supervisor, workspace=captured)
    shift = next(row for row in h.detail(w)['shifts'] if row['id'] == source)
    for value in (move_body(w, case.supervisor, moving, target),
                  body(h, w, case.typ, inputs(shift), case.supervisor, shift_id=source)):
        assert ask(h, value, status=409)['error']['code'] == 'STAFFING_SCOPE_LIMIT'
    # Control: the same live type in a draft that never captured supervision is answered as unconfigured.
    retype(h, case.typ, supervision)
    retype(h, case.typ, None)
    plain = fast_shift(h, fast_workspace(h), *DAY, typ=case.typ, people=[case.supervisor])
    shift = h.detail(plain['workspace'])['shifts'][0]
    answer = ask(h, body(h, plain['workspace'], case.typ, inputs(shift), case.supervisor, shift_id=shift['id']))
    assert answer['supervision_configured'] is False


@pytest.mark.parametrize('case', ['allowed', 'denied', 'revoked before request', 'revoked between passes', 'inputs moved'])
def test_options_need_group_authority_over_the_exact_edit_in_both_passes(h, monkeypatch, case):
    """Each case is its own world. The read-only HTTP route refuses a proposal outside the owner's group and
    refuses once ownership is revoked. Direct two-pass callers (`editor_proposal` then `evaluate_options`) also
    re-check currency and group authority on pass two before evaluating any person."""
    from apps.api.errors import Problem
    from .test_planning_groups_drafts import integrated
    own, outsider = h.seed['people'][:2]
    w, shift, group_row = integrated(h, people=[outsider])
    shift = h.detail(w)['shifts'][0]
    span = (shift['start'], shift['end'])
    forbid_whole_rota(monkeypatch)
    kept = [*inputs(shift), seat(own, span)]  # adds the owner's own person, keeps the other group's seat exactly
    value = body(h, w, shift['assignment_type_id'], kept if case != 'denied' else [seat(own, span)], own,
                 shift_id=shift['id'])

    def revoke_group_ownership():
        with transaction(h.app.state.engine, write=True) as db:
            current = db.scalar(select(m.PlanningGroupVersion).where(
                m.PlanningGroupVersion.group_id == group_row['group_id'])
                .order_by(m.PlanningGroupVersion.revision.desc()).limit(1))
            db.add(m.PlanningGroupVersion(
                group_id=current.group_id, department_id=current.department_id, revision=current.revision + 1,
                definition={**current.definition, 'owner_identity_ids': [h.seed['identities']['admin']]},
                actor_id=h.seed['identities']['admin'], reason='Synthetic ownership change', previous_id=current.id))

    before = state(h, w)
    if case == 'allowed':
        assert ask(h, value)['supervision_configured'] is False
    elif case == 'denied':
        assert ask(h, value, status=403)['error']['code'] == 'GROUP_EDIT_AUTHORITY'
    elif case == 'revoked before request':
        revoke_group_ownership()
        assert ask(h, value, status=403)['error']['code'] == 'GROUP_EDIT_AUTHORITY'
    else:
        actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                      'Synthetic options reader', frozenset({'coordinator'}), None, '')
        inp = s.SupervisorOptionsInput.model_validate(value)
        if case == 'revoked between passes':
            monkeypatch.setattr(supervisor_options, '_currency', lambda *a, **kw: ('held',))
        with transaction(h.app.state.engine) as db:
            prepared = supervisor_options.editor_proposal(db, actor, inp)
        revoke_group_ownership()
        with transaction(h.app.state.engine) as db, pytest.raises(Problem) as refused:
            supervisor_options.evaluate_options(db, actor, inp, prepared=prepared)
        if case == 'inputs moved':
            assert (refused.value.status, refused.value.code) == (409, 'STALE_INPUTS')
        else:
            assert (refused.value.status, refused.value.code) == (403, 'GROUP_EDIT_AUTHORITY')
    after = state(h, w)
    # The rota is unchanged: its sessions, revisions and evidence. (A recorded group change itself moves the
    # department's inputs and planning context, which the detail read reports.)
    assert after[0]['shifts'] == before[0]['shifts'] and after[1] == before[1]
    assert {key: after[0]['workspace'][key] for key in ('revision', 'content_revision')} == {
        key: before[0]['workspace'][key] for key in ('revision', 'content_revision')}


def test_an_exchange_checks_group_authority_before_any_pairing(h):
    """A refused group never learns which pairing would fail: the exchange is refused for group authority first.
    The Rota Coordinator passes the group check and still meets the pairing check; an exchange within the group
    saves. No link stays on a place for the next person, so nobody is tied to a colleague who may not be named."""
    from .test_planning_groups_drafts import integrated, tree
    own, outsider, third = h.seed['people']
    w, shift, _ = integrated(h, people=[outsider], membership=tree(own, third))
    hidden = local_person(h, 'Synthetic future colleague', starts_on=date(2026, 12, 1))
    w = h.shift(w, *NIGHT, people=[seat(own, NIGHT)], role='admin')['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', role='admin',
                people=[seat(third, ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'))])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        theirs = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift['id']))
        theirs.supervisor_person_id = hidden
        workspace = db.get(m.Workspace, w['id'])
        workspace.revision += 1
        w = {'id': workspace.id, 'revision': workspace.revision}
        seats = {row.person_id: row.id for row in db.scalars(select(m.Assignment).join(m.Shift).where(
            m.Shift.workspace_id == w['id']))}

    def exchange(first, second, role='coordinator', status=200, **named):
        return h.command(role, 'draft.swap', {'workspace_id': w['id'], 'first_assignment_id': seats[first],
                                              'second_assignment_id': seats[second], 'reason': REASON, **named},
                         revision=w['revision'], status=status)
    before = state(h, w)
    with transaction(h.app.state.engine) as db:
        audit_ids = set(db.scalars(select(m.AuditEvent.id)))
    naming = {'supervisors': {own: hidden}}
    refused = [exchange(outsider, own, status=403, **named)['error'] for named in ({}, naming)]
    assert refused[0] == refused[1] and refused[0]['code'] == 'GROUP_EDIT_AUTHORITY'
    wrong = [exchange(outsider, own, role='admin', status=422, supervisors={own: person})['error'] for person in (hidden, m.uid())]
    assert wrong[0] == wrong[1] and wrong[0]['code'] == 'SUPERVISOR_SELECTION_INVALID'
    after = state(h, w)
    assert (after[0], after[1][0], after[1][2:]) == (before[0], before[1][0], before[1][2:]), 'Nothing exchanged'
    # The only new audit evidence is the payload-free refusal of the coordinator's exchanges for group authority.
    with transaction(h.app.state.engine) as db:
        audits = [(row.action, (row.detail or {}).get('error_code'), row.actor_id, (row.detail or {}).get('command_kind'))
                  for row in db.scalars(select(m.AuditEvent).where(m.AuditEvent.id.notin_(audit_ids)))]
    assert audits == 2 * [('command.refused', 'GROUP_EDIT_AUTHORITY', h.seed['identities']['coordinator'], 'draft.swap')]
    w = exchange(own, third)['workspace']  # allowed: both seats in the owner's group, no link
    exchange(outsider, third, role='admin')  # the owner holds the third person's place since then, and comes from it
    with transaction(h.app.state.engine) as db:
        came = db.get(m.Assignment, seats[outsider])
        assert (came.person_id, came.supervisor_person_id) == (own, None)


LATER_DAY = ('2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')


def lapsed_world(h, minimum=1):
    """A supervised duty taking three trainees per supervisor and, all valid today: a second qualified supervisor,
    the visible trainee (dated rank), a colleague who holds the trainee rank too, and a trainee by participation.
    `revoke()` then makes, before October: the second supervisor's local membership end, the colleague's rank end
    (a former trainee) and the participation trainee's local membership end (no longer visible)."""
    case = supervised(h, grant={}, minimum=minimum, per_supervisor=3)
    lapsed = local_person(h, 'Synthetic lapsing supervisor', starts_on=date(2020, 1, 1))
    hidden = local_person(h, 'Synthetic lapsing trainee', starts_on=date(2020, 1, 1))
    h.command('credentialer', 'grant.create', {'person_id': lapsed, 'capability_id': case.capability,
              'starts_on': '2020-01-01', 'evidence': 'Synthetic supervision qualification'})
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Eligibility(department_id=h.seed['department_id'], person_id=person, starts_on=date(2020, 1, 1),
                                 service_id=h.seed['services'][0]) for person in (lapsed, hidden))
    h.command('coordinator', 'membership.create', {'person_id': case.other, 'category_id': case.rank,
                                                   'starts_on': '2020-01-01'})

    def revoke():
        set_local_dates(h, lapsed, ends_on=date(2026, 10, 1))
        set_local_dates(h, hidden, ends_on=date(2026, 10, 1))
        with transaction(h.app.state.engine, write=True) as db:
            db.scalar(select(m.Membership).where(m.Membership.person_id == case.other,
                                                 m.Membership.category_id == case.rank)).ends_on = date(2026, 10, 1)
    case.revoke = revoke
    return case, lapsed, hidden


def saved_links(h, w, span, links, typ):
    """A supervised session saved through the session save with `links` ({person: (participation, supervisor)}),
    valid when saved: the links read back exactly."""
    created = fast_shift(h, w, *span, typ=typ, people=[
        seat(person, span, participation=participation, **({'supervisor_person_id': supervisor} if supervisor else {}))
        for person, (participation, supervisor) in links.items()])
    with transaction(h.app.state.engine) as db:
        saved = {row.person_id: (row.participation, row.supervisor_person_id) for row in db.scalars(
            select(m.Assignment).where(m.Assignment.shift_id == created['shift_id']))}
    assert saved == links, 'The world starts valid: every link was saved as chosen'
    return created['workspace'], created['shift_id']


def test_final_pairings_are_decided_for_the_whole_command_whatever_the_order(h):
    """Service level, real authority reads: not found wins anywhere; otherwise one aggregated 409 of visible current
    trainee seats in session order, the same for mixed and visible-only failures; hidden or former alone is not
    found; an automatic pair is never retained, even with a saved pair's ids. Nothing is written."""
    from apps.api.errors import Problem
    from apps.api.snapshots import workspace_content
    case, lapsed, hidden = lapsed_world(h)
    w = fast_workspace(h)
    w, visible_only = saved_links(h, w, DAY, {case.trainee: ('trainee', lapsed), lapsed: ('staff', None)}, case.typ)
    w, mixed = saved_links(h, w, NIGHT, {case.trainee: ('trainee', lapsed), case.other: ('staff', lapsed),
                                         hidden: ('trainee', lapsed), lapsed: ('staff', None)}, case.typ)
    w, hidden_only = saved_links(h, w, LATER_DAY, {case.other: ('staff', lapsed), hidden: ('trainee', lapsed),
                                                   lapsed: ('staff', None)}, case.typ)
    w, fine = saved_links(h, w, LATER_DAY, {case.trainee: ('trainee', case.supervisor),
                                            case.supervisor: ('staff', None)}, case.typ)
    case.revoke()
    w = h.detail(w)['workspace']
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')
    before = state(h, w)

    def outcome(*entries):
        with transaction(h.app.state.engine) as db:
            workspace = db.get(m.Workspace, w['id'])
            rows = {row['id']: row for row in workspace_content(db, workspace)['shifts']}
            try:
                supervisor_options.require_final_pairings(db, actor, workspace, [
                    (rows[sid], rows[sid]['participants'] if extra is None else rows[sid]['participants'] + extra,
                     None if new else rows[sid], automatic) for sid, extra, new, automatic in entries])
            except Problem as refused:
                return refused.status, refused.code, refused.message, refused.details
            return 'kept'

    def seat_of(shift_id, person):
        return {'assignment_id': assignment_of(h, shift_id, person), 'person_id': person}
    alone = outcome((visible_only, None, False, ()))
    assert alone[:2] == (409, 'SUPERVISOR_UNAVAILABLE') and alone[3] == {'seats': [seat_of(visible_only, case.trainee)]}
    # Mixed: hidden and former-trainee failures beside it change nothing but the listed seat's own id.
    together = outcome((mixed, None, False, ()))
    assert together[:3] == alone[:3] and together[3] == {'seats': [seat_of(mixed, case.trainee)]}
    assert outcome((hidden_only, None, False, ()))[:2] == (404, 'NOT_FOUND')
    # Several sessions: one aggregated reply in session order, whichever order the command read them in.
    forward = outcome((visible_only, None, False, ()), (hidden_only, None, False, ()), (mixed, None, False, ()))
    backward = outcome((mixed, None, False, ()), (hidden_only, None, False, ()), (visible_only, None, False, ()))
    assert forward == backward and forward[3] == {'seats': [seat_of(visible_only, case.trainee),
                                                            seat_of(mixed, case.trainee)]}
    # An unauthorised new link anywhere is not found, before or after a visible saved failure.
    assert outcome((visible_only, None, False, ()), (hidden_only, None, True, ()))[:2] == (404, 'NOT_FOUND')
    assert outcome((hidden_only, None, True, ()), (visible_only, None, False, ()))[:2] == (404, 'NOT_FOUND')
    # An automatic pair is never retained, even when its ids coincide with the saved pair.
    assert outcome((visible_only, None, False, {(case.trainee, lapsed)}))[:2] == (404, 'NOT_FOUND')
    # Positive control: an authorised kept pair passes.
    assert outcome((fine, None, False, ())) == 'kept'
    assert state(h, w)[1] == before[1]  # no change set, audit event, receipt or outbox from any check


def test_final_pairing_trainee_read_skips_manifest_without_changing_refusal(h, monkeypatch):
    """The post-save trainee classification has identical refusal details without building input evidence."""
    from apps.api import snapshots
    from apps.api.errors import Problem
    from packages.domain import input_manifest
    from apps.api.snapshots import workspace_content

    case, lapsed, _ = lapsed_world(h)
    w, shift_id = saved_links(h, fast_workspace(h), DAY, {
        case.trainee: ('trainee', lapsed), lapsed: ('staff', None)}, case.typ)
    set_local_dates(h, lapsed, ends_on=date(2026, 10, 1))
    w = h.detail(w)['workspace']
    shift = next(row for row in h.detail(w)['shifts'] if row['id'] == shift_id)
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')
    real_snapshot = snapshots.domain_snapshot
    real_manifest = input_manifest.manifest

    def run(*, force_manifest):
        calls, built = [], []

        def snapshot(db, workspace, *args, **kwargs):
            if force_manifest:
                kwargs['include_manifest'] = True
            calls.append(kwargs.copy())
            return real_snapshot(db, workspace, *args, **kwargs)

        monkeypatch.setattr(snapshots, 'domain_snapshot', snapshot)
        monkeypatch.setattr(input_manifest, 'manifest',
                            lambda *args, **kwargs: built.append(1) or real_manifest(*args, **kwargs))
        with transaction(h.app.state.engine) as db:
            workspace = db.get(m.Workspace, w['id'])
            row = workspace_content(db, workspace)['shifts'][0]
            try:
                supervisor_options.require_final_pairings(
                    db, actor, workspace,
                    [(row, name(row, case.trainee, lapsed), row, ())])
            except Problem as error:
                result = error.status, error.code, error.details
            else:
                result = 'kept'
        return result, calls, built

    skipped, skipped_calls, skipped_builds = run(force_manifest=False)
    full, full_calls, full_builds = run(force_manifest=True)
    assert skipped == full
    assert skipped_calls == [dict(include_fairness=False, include_objectives=False, include_manifest=False)]
    assert full_calls == [dict(include_fairness=False, include_objectives=False, include_manifest=True)]
    assert skipped_builds == [] and full_builds == [1]


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_save_refuses_mixed_and_visible_only_lapsed_links_alike_and_changes_nothing(h):
    """Through the API: three sessions saved valid, then the supervisor's local membership, a colleague's trainee rank
    and a participation trainee's local membership lapse. An edit keeping the links gets the same 409 whether the
    former and the invisible trainee's lapsed links sit beside the visible one or not; those alone are not found."""
    case, lapsed, hidden = lapsed_world(h)
    worlds = {}
    for label, links in (
            ('visible only', {case.trainee: ('trainee', lapsed), lapsed: ('staff', None)}),
            ('mixed', {case.trainee: ('trainee', lapsed), case.other: ('staff', lapsed), hidden: ('trainee', lapsed),
                       lapsed: ('staff', None)}),
            ('hidden and former only', {case.other: ('staff', lapsed), hidden: ('trainee', lapsed),
                                        lapsed: ('staff', None)})):
        worlds[label] = saved_links(h, fast_workspace(h), DAY, links, case.typ)
    case.revoke()
    replies = {}
    for label, (w, shift_id) in worlds.items():
        w = h.detail(w)['workspace']
        shift = next(r for r in h.detail(w)['shifts'] if r['id'] == shift_id)
        before = state(h, w)
        status = 404 if label == 'hidden and former only' else 409
        reply = post(h, edit_command(w, shift, inputs(shift)), status=status)
        assert state(h, w) == before, 'Whole refusal: no unlink, substitution, revision or evidence'
        error = reply['error']
        if status == 409:
            assert error['details']['seats'] == [{'assignment_id': seat_id(shift, case.trainee),
                                                  'person_id': case.trainee}]
            error = {**error, 'details': None}
        replies[label] = error
    assert replies['mixed'] == replies['visible only']
    assert_generic_refusal(replies['hidden and former only'])


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_move_refuses_lapsed_links_on_both_ends_alike_whichever_end_or_day_comes_first(h):
    """A real Move between two sessions: one holds a visible current trainee's lapsed saved link, the other only a
    former trainee's and an invisible trainee's. Moving either way, with either session on the earlier day, gives the
    same single refusal naming only the visible trainee's seat, and changes nothing. Before the command-wide check
    the answer depended on which session's day was read first, and a former trainee's seat was listed."""
    case, lapsed, hidden = lapsed_world(h, minimum=6)
    worlds = {}
    for visible_day in ('earlier', 'later'):
        for direction in ('from visible', 'to visible'):
            spans = (DAY, LATER_DAY) if visible_day == 'earlier' else (LATER_DAY, DAY)
            mover = {case.supervisor: ('staff', None)}
            w, visible = saved_links(h, fast_workspace(h), spans[0], {
                case.trainee: ('trainee', lapsed), lapsed: ('staff', None),
                **(mover if direction == 'from visible' else {})}, case.typ)
            w, other = saved_links(h, w, spans[1], {
                case.other: ('staff', lapsed), hidden: ('trainee', lapsed), lapsed: ('staff', None),
                **(mover if direction == 'to visible' else {})}, case.typ)
            worlds[visible_day, direction] = w, visible, other
    case.revoke()
    replies = {}
    for (visible_day, direction), (w, visible, other) in worlds.items():
        source, target = (visible, other) if direction == 'from visible' else (other, visible)
        w = h.detail(w)['workspace']
        before = state(h, w)
        reply = post(h, {'kind': 'draft.move', 'expected_revision': w['revision'], 'payload': {
            'workspace_id': w['id'], 'assignment_id': assignment_of(h, source, case.supervisor),
            'target_shift_id': target, 'reason': REASON}}, status=409)
        assert state(h, w) == before, 'Whole refusal: nothing moved, unlinked, substituted or revised'
        assert reply['error']['details'] == {'seats': [
            {'assignment_id': assignment_of(h, visible, case.trainee), 'person_id': case.trainee}]}, reply
        replies[visible_day, direction] = reply
    # Stable fields are identical in every order; each response keeps its own correlation id.
    stable = [{**reply['error'], 'details': None} for reply in replies.values()]
    assert all(row == stable[0] for row in stable) and stable[0]['code'] == 'SUPERVISOR_UNAVAILABLE'
    correlations = [reply['correlation_id'] for reply in replies.values()]
    assert all(isinstance(value, str) and value for value in correlations) and len(set(correlations)) == len(replies)


def attached_trainee(h, case):
    """A visible current trainee (dated rank, eligible) with a required attachment to the case's supervisor: on a
    supervised session without a named supervisor, the save names that supervisor automatically."""
    person = local_person(h, 'Synthetic attached trainee', starts_on=date(2020, 1, 1))
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Eligibility(department_id=h.seed['department_id'], person_id=person, starts_on=date(2020, 1, 1),
                             service_id=h.seed['services'][0]))
    h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': case.rank,
                                                   'starts_on': '2020-01-01'})
    h.configure('mentorships', {'person_id': person, 'mentor_id': case.supervisor, 'starts_on': '2026-10-01',
                                'ends_on': '2026-11-01', 'strength': 'required'}, role='coordinator')
    return person


def naming_calls(monkeypatch):
    """Record each automatic naming and each session write the session save attempts, in order."""
    from apps.api.services import planning
    calls = []
    for name in ('name_attached_supervisors', 'write_shift'):
        def recorded(*args, _name=name, _real=getattr(planning, name), **kwargs):
            calls.append(_name)
            return _real(*args, **kwargs)
        monkeypatch.setattr(planning, name, recorded)
    return calls


@pytest.mark.parametrize('path', ['preview', 'save'])
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_lapsed_kept_link_refuses_before_anyone_is_named_or_written(h, monkeypatch, path):
    """A session keeps a visible trainee's lapsed link and gains a trainee the save would pair automatically. The
    refusal comes before naming or writing, with exactly the visible-only reply; nothing changes. Control: with a
    qualifying kept link the same addition reaches naming and saves the automatic pair."""
    case, lapsed, hidden = lapsed_world(h)
    newcomer = attached_trainee(h, case)
    w, lapsing = saved_links(h, fast_workspace(h), DAY, {
        case.trainee: ('trainee', lapsed), lapsed: ('staff', None), case.supervisor: ('staff', None)}, case.typ)
    control, qualifying = saved_links(h, fast_workspace(h), DAY, {
        case.trainee: ('trainee', case.supervisor), case.supervisor: ('staff', None)}, case.typ)
    case.revoke()
    calls = naming_calls(monkeypatch)

    def send(world, shift, participants, status):
        edit = edit_command(world, shift, participants)
        if path == 'preview':
            reply = h.client('coordinator').post('/api/planner/preview', json=edit)
            assert reply.status_code == status, reply.text
            return reply.json()
        return post(h, edit, status=status)
    w = h.detail(w)['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == lapsing)
    before = state(h, w)
    visible_only = send(w, shift, inputs(shift), 409)
    joined = send(w, shift, [*inputs(shift), seat(newcomer)], 409)
    assert joined['error'] == visible_only['error']
    assert_seat_refusal(joined['error'], [{'assignment_id': seat_id(shift, case.trainee), 'person_id': case.trainee}])
    assert calls == [] and state(h, w) == before, 'Refused before any trial write or naming; nothing changed'
    control = h.detail(control)['workspace']
    shift = next(r for r in h.detail(control)['shifts'] if r['id'] == qualifying)
    send(control, shift, [*inputs(shift), seat(newcomer)], 200)
    assert 'write_shift' in calls and 'name_attached_supervisors' in calls, 'A qualifying kept link reaches naming'
    if path == 'save':
        saved = next(r for r in h.detail(control)['shifts'] if r['id'] == qualifying)
        assert link_of(saved, newcomer) == case.supervisor


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('order', ['kept first', 'changed first'])
@pytest.mark.parametrize('change', ['new', 'redirected'])
def test_an_unauthorised_chosen_link_wins_over_a_lapsed_kept_one_in_any_order(h, monkeypatch, change, order):
    """A save that keeps a visible trainee's lapsed link and also chooses a new or redirected supervisor without
    authority is not found, whichever seat comes first, before naming or writing."""
    case, lapsed, hidden = lapsed_world(h)
    newcomer = attached_trainee(h, case)
    links = {case.trainee: ('trainee', lapsed), lapsed: ('staff', None), case.supervisor: ('staff', None)}
    if change == 'redirected':
        links[newcomer] = ('staff', case.supervisor)
    w, shift_id = saved_links(h, fast_workspace(h), DAY, links, case.typ)
    case.revoke()
    calls = naming_calls(monkeypatch)
    w = h.detail(w)['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == shift_id)
    kept = [p for p in inputs(shift) if p['person_id'] != newcomer]
    chosen = seat(newcomer, supervisor_person_id=lapsed)  # the lapsed supervisor, chosen afresh for this seat
    participants = [*kept, chosen] if order == 'kept first' else [chosen, *kept]
    before = state(h, w)
    assert_generic_refusal(post(h, edit_command(w, shift, participants), status=404)['error'])
    assert calls == [] and state(h, w) == before


def other_rank_type(h, case):
    """A second supervised duty with the same qualification, supervising only a synthetic rank nobody holds."""
    rank = h.configure('categories', {'name': 'Synthetic unheld trainee rank', 'starts_on': '2020-01-01'})['record']['id']
    return h.configure('assignment_types', {'name': 'Synthetic other rank supervised duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}], 'supervision': {'trainee_category_ids': [rank],
            'capability_id': case.capability, 'trainees_per_supervisor': 3, 'require_pairing': False}}})['record']['id']


class _Kept(Exception):
    """Rolls back a pairing check that passed."""


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('saved_as', ['ranked type', 'other rank type'])
def test_a_lapsed_kept_link_is_listed_by_the_proposed_type_not_the_saved_one(h, monkeypatch, saved_as):
    """A kept link whose supervisor lapsed: whether the trainee's seat is listed follows the proposed session's own
    effective type (the live one the save issues), not the saved session's. The trainee holds the first type's rank
    only: old→new and the reverse each change the verdict. Both authority passes run, supervisors then trainees;
    the trainee's local membership revoked between them is not found. Nothing is written."""
    from apps.api.errors import Problem
    from apps.api.snapshots import workspace_content
    case, lapsed, _ = lapsed_world(h)
    other = other_rank_type(h, case)
    w, shift_id = saved_links(h, fast_workspace(h), DAY, {case.trainee: ('staff', lapsed), lapsed: ('staff', None)},
                              case.typ)
    if saved_as == 'other rank type':  # synthetic: the saved session was issued the other type
        with transaction(h.app.state.engine, write=True) as db:
            row, typ = db.get(m.Shift, shift_id), db.get(m.AssignmentType, other)
            row.assignment_type_id, row.type_revision = other, typ.revision
            row.type_snapshot = {**row.type_snapshot, 'id': other, 'name': typ.name, 'revision': typ.revision,
                                 'definition': typ.definition}
    case.revoke()
    w = h.detail(w)['workspace']
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')
    real = supervisor_options.destination_people
    before = state(h, w)

    def outcome(proposed_type, revoke_between=False):
        calls = []

        def counted(db, actor, person_ids, shift, **kwargs):
            calls.append(set(person_ids))
            if revoke_between and len(calls) == 2:  # after the supervisors' pass, before the trainees' pass
                for membership in db.scalars(select(m.Membership).where(
                        m.Membership.person_id == case.trainee, m.Membership.department_id == h.seed['department_id'])):
                    membership.ends_on = date(2026, 10, 1)
                db.flush()
            return real(db, actor, person_ids, shift, **kwargs)
        monkeypatch.setattr(supervisor_options, 'destination_people', counted)
        try:
            with transaction(h.app.state.engine, write=True) as db:
                workspace = db.get(m.Workspace, w['id'])
                saved = next(row for row in workspace_content(db, workspace)['shifts'] if row['id'] == shift_id)
                supervisor_options.require_final_pairings(db, actor, workspace, [(
                    {**saved, 'assignment_type_id': proposed_type, 'type_snapshot': None}, saved['participants'],
                    saved, ())])
                raise _Kept()
        except Problem as refused:
            result = (refused.status, refused.code, refused.details if refused.status == 409 else None)
        except _Kept:
            result = 'kept'
        finally:
            monkeypatch.setattr(supervisor_options, 'destination_people', real)
        assert calls == [{lapsed}, {case.trainee}], 'Both authority passes: the supervisors, then the trainees'
        return result

    listed_seat = (409, 'SUPERVISOR_UNAVAILABLE',
                   {'seats': [{'assignment_id': assignment_of(h, shift_id, case.trainee), 'person_id': case.trainee}]})
    unlisted = (404, 'NOT_FOUND', None)
    # Proposed as the ranked type: the trainee needs supervision there, whichever type was saved.
    assert outcome(case.typ) == listed_seat
    # Proposed as the other type: no rank it supervises, so nothing to list, whichever type was saved.
    assert outcome(other) == unlisted
    # The trainee's visibility revoked between the passes: not found, even where the proposed type lists them.
    assert outcome(case.typ, revoke_between=True) == unlisted
    assert state(h, w) == before, 'No change set, audit event, receipt or outbox from any check'


def test_supervisor_options_with_cold_verified_baseline_never_raises_raiseload(h):
    """Regression: `_issued` must not populate `baseline_rows(db)` with a `raiseload=True` ORM row."""
    from sqlalchemy import inspect
    from apps.api import snapshots, workspace_baselines as wb
    from apps.api.services import staffing

    def clear_caches():
        with wb._VERIFIED_BASELINES_LOCK:
            wb._VERIFIED_BASELINES.clear()
        with staffing._STAFFING_INDEX_LOCK:
            staffing._STAFFING_INDEX_CACHE.clear()

    case = supervised(h, grant={})
    w, shift = saved_session(h, case)
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic options reader', frozenset({'coordinator'}), None, '')

    clear_caches()
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        supervisor_options._issued(db, actor, workspace, [shift])
        assert not any(
            isinstance(obj, m.WorkspaceBaseline) and 'canonical_payload' in inspect(obj).unloaded
            for obj in db.identity_map.values()
        )
        assert not wb.baseline_rows(db)
        baseline, payload = snapshots._verified_baseline(db, workspace)
        assert baseline is not None and isinstance(payload, dict)

    clear_caches()
    result = ask(h, body(h, w, case.typ, inputs(shift), case.trainee, shift_id=shift['id']))
    assert result['is_trainee'] is True and result['eligible_ids'] == [case.supervisor]


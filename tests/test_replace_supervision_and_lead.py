"""Replacing somebody others depend on, in a draft session: a supervised trainee, their supervisor, the team lead.

As in test_replace_person_admission: the panel's list, the preview and the save have to give one answer."""
import pytest

from tests.test_be18_command_latency import worker_up
from tests.test_governed_leadership import activate, line, proposal
from tests.test_replace_person_admission import (MONDAY, REASON, SAVES, full_check, listed, preview, refused_alike,
                                                 replacing, save, seat_of, session)

START, END = (f'2026-10-{MONDAY:02d}T{hour}:00+02:00' for hour in ('08:00', '12:00'))
# What the page writes for whoever takes the place, unless the list planned more for them.
PLAIN = {'fixed': False, 'supervisor_person_id': None, 'team_lead': False}


def seat(person, **more):
    return {'person_id': person, 'start': START, 'end': END, **more}


def supervised_type(h, trainees, supervisors, pairing=True):
    """A duty where each of these trainees needs one of these supervisors, one each; `pairing`: by name."""
    for person in trainees:
        h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['trainee_category'],
                                                       'starts_on': '2020-01-01'})
    skill = h.configure('capabilities', {'name': 'Synthetic supervision', 'starts_on': '2020-01-01'})['record']['id']
    for person in supervisors:
        h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': skill,
                                                   'starts_on': '2020-01-01', 'evidence': 'Synthetic qualification'})
    return h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': skill, 'trainees_per_supervisor': 1, 'require_pairing': pairing}}})['record']['id']


def booked(h, people, typ=None, later=True):
    added = h.shift(h.workspace(), START, END, people=people, typ=typ)
    if later:
        worker_up(h)
    return added['workspace'], session(h, added['workspace'], added['shift_id'])


def codes(findings, severity='error'):
    return {(f['code'], f.get('person_id')) for f in findings if f['severity'] == severity}


def refused_everywhere(h, w, shift, old, new, code, whose=None, listed_too=True, **more):
    """No list, preview or save lets this through, a reason changes nothing, and nothing is saved."""
    if listed_too:
        row, _ = listed(h, w, shift, old, new)
        assert (row['status'], row['override_allowed']) == ('blocked', False), row
        assert (code, whose) in codes(row['findings']), row
    for reason in (None, REASON):
        for refusal in refused_alike(h, replacing(w, shift, old, new, reason, **{**PLAIN, **more}), 'EDIT_INVALID'):
            assert (code, whose) in codes(refusal['details']['findings']), refusal


def saved_everywhere(h, w, shift, command, fingerprint=None):
    """The preview and the save let it through, and the whole rota has no violation afterwards."""
    trial = preview(h, command)
    assert not codes(trial['validation']['findings'])
    saved = save(h, command, fingerprint=fingerprint)['workspace']
    assert not codes(full_check(h, saved)['findings'])
    return saved, session(h, saved, shift['id'])


@SAVES
def test_a_trainee_who_takes_over_from_a_trainee_is_saved_with_a_named_supervisor_or_not_at_all(h, later):
    old, supervisor, new = h.seed['people']
    typ = supervised_type(h, [old, new], [supervisor])
    w, shift = booked(h, [seat(old, supervisor_person_id=supervisor), supervisor], typ, later)
    # Whoever leaves takes the pair along: without a name of their own the new trainee has nobody.
    refused_everywhere(h, w, shift, old, new, 'SUPERVISION_PAIRING', new, listed_too=False)

    row, result = listed(h, w, shift, old, new)
    plan = row['supervision']['proposal']
    assert (row['status'], row['findings'], plan['supervisor_person_id']) == ('ok', [], supervisor)
    command = replacing(w, shift, old, new, **plan)
    saved, after = saved_everywhere(h, w, shift, command, result['assignment_stamp'])
    assert {p['person_id']: p['supervisor_person_id'] for p in after['participants']} == {new: supervisor, supervisor: None}
    assert seat_of(after, supervisor) == seat_of(shift, supervisor)
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Take the replacement back'}, w['id'], saved['revision'])
    assert session(h, undone['workspace'], shift['id'])['participants'] == shift['participants']


def test_somebody_who_needs_no_supervision_takes_a_trainees_place_without_the_pair(h):
    old, supervisor, new = h.seed['people']
    typ = supervised_type(h, [old], [supervisor])
    w, shift = booked(h, [seat(old, supervisor_person_id=supervisor), supervisor], typ)
    row, result = listed(h, w, shift, old, new)
    assert (row['status'], row['findings'], row.get('supervision')) == ('ok', [], None)
    _, after = saved_everywhere(h, w, shift, replacing(w, shift, old, new, **PLAIN), result['assignment_stamp'])
    assert {p['person_id']: p['supervisor_person_id'] for p in after['participants']} == {new: None, supervisor: None}


@SAVES
@pytest.mark.parametrize('named', [True, False], ids=['named', 'not-named'])
def test_a_supervisor_is_not_replaced_by_somebody_who_may_not_supervise(h, named, later):
    trainee, old, new = h.seed['people']
    typ = supervised_type(h, [trainee], [old], pairing=named)
    w, shift = booked(h, [seat(trainee, participation='trainee', supervisor_person_id=old if named else None), old], typ, later)
    refused_everywhere(h, w, shift, old, new, 'SUPERVISION_GAP')
    if named:
        refused_everywhere(h, w, shift, old, new, 'SUPERVISION_PAIRING', trainee)


def test_a_trainee_follows_to_the_new_supervisor_only_when_the_edit_says_so(h):
    """The new supervisor is qualified. The trainee is still named to the old one, who is no longer there."""
    trainee, old, new = h.seed['people']
    typ = supervised_type(h, [trainee], [old, new])
    w, shift = booked(h, [seat(trainee, supervisor_person_id=old), old], typ)
    refused_everywhere(h, w, shift, old, new, 'SUPERVISION_PAIRING', trainee)

    command = replacing(w, shift, old, new, **PLAIN)
    next(p for p in command['payload']['participants'] if p['person_id'] == trainee)['supervisor_person_id'] = new
    _, after = saved_everywhere(h, w, shift, command)
    assert {p['person_id']: p['supervisor_person_id'] for p in after['participants']} == {trainee: new, new: None}


def test_a_qualified_supervisor_takes_over_where_nobody_is_named(h):
    trainee, old, new = h.seed['people']
    typ = supervised_type(h, [trainee], [old, new], pairing=False)
    w, shift = booked(h, [trainee, old], typ)
    row, result = listed(h, w, shift, old, new)
    assert (row['status'], row['findings']) == ('ok', [])
    _, after = saved_everywhere(h, w, shift, replacing(w, shift, old, new, **PLAIN), result['assignment_stamp'])
    assert {p['person_id'] for p in after['participants']} == {trainee, new}


@SAVES
def test_the_only_team_lead_is_replaced_only_by_somebody_named_lead_who_may_lead(h, later):
    lead, able, unable = h.seed['people']
    activate(h, proposal(h, [line(h.seed['type'], [lead, able])]))
    w, shift = booked(h, [seat(lead, team_lead=True)], later=later)
    assert not codes(full_check(h, w)['findings'])
    # Taking the place is not taking the lead: the list says so for both of them, and who of them may lead.
    for new in (able, unable):
        assert listed(h, w, shift, lead, new)[0]['can_lead'] is (new == able)
        refused_everywhere(h, w, shift, lead, new, 'LEAD_GAP')
    refused_everywhere(h, w, shift, lead, unable, 'LEAD_NOT_QUALIFIED', unable, listed_too=False, team_lead=True)

    _, after = saved_everywhere(h, w, shift, replacing(w, shift, lead, able, **{**PLAIN, 'team_lead': True}))
    assert {p['person_id']: p['team_lead'] for p in after['participants']} == {able: True}


def test_replacing_somebody_beside_the_team_lead_leaves_the_lead_alone(h):
    lead, old, new = h.seed['people']
    activate(h, proposal(h, [line(h.seed['type'], [lead])]))
    w, shift = booked(h, [seat(lead, team_lead=True), old])
    row, result = listed(h, w, shift, old, new)
    assert (row['status'], row['findings'], row['can_lead']) == ('ok', [], False)
    _, after = saved_everywhere(h, w, shift, replacing(w, shift, old, new, **PLAIN), result['assignment_stamp'])
    assert seat_of(after, lead) == seat_of(shift, lead)


@pytest.mark.parametrize('role', ['team lead', 'supervisor'])
def test_the_list_for_a_draft_asks_nobody_to_take_over_a_role(h, role):
    """Only a published duty asks. In a draft the lead and the pairs are edited on the session itself."""
    first, able, third = h.seed['people']
    if role == 'team lead':
        activate(h, proposal(h, [line(h.seed['type'], [first, able])]))
        w, shift = booked(h, [seat(first, team_lead=True)])
    else:
        typ = supervised_type(h, [third], [first, able])
        w, shift = booked(h, [seat(third, supervisor_person_id=first), first], typ)
    row, result = listed(h, w, shift, first, able)
    assert row['status'] == 'blocked' and not [r for r in result['candidates'] if 'handover' in r]

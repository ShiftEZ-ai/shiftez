"""Replacing the only team lead, or a trainee's supervisor, on a published duty is one step that says who takes over."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import staffing
from apps.worker.main import deliver_notifications
from packages.domain import leadership
from packages.domain.participation import depends_on, hand_over, without
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_engine_workload_review import policy
from .test_fill_options import options
from .test_governed_leadership import activate, line, proposal
from .test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401
from .test_reason_stays_with_its_person import FIRST, issued, rota, seats as reasons, send, undo  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace

ROLES = ('team_lead', 'supervisor_person_id')


def colleague(h, name, *, supervises=True, trainee=False):
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=h.seed['organisation_id'], display_name=name)
        db.add(person)
        db.flush()
        since = {'person_id': person.id, 'department_id': h.seed['department_id'], 'starts_on': date(2020, 1, 1)}
        db.add(m.Membership(category_id=h.seed['trainee_category' if trainee else 'category'], **since))
        db.add_all(m.Eligibility(service_id=service, **since) for service in h.seed['services'])
        for skill in ('capability', *(('supervisor_capability',) if supervises else ())):
            db.add(m.CapabilityGrant(capability_id=h.seed[skill], granted_by=h.seed['identities']['credentialer'],
                                     evidence='Synthetic qualification', **since))
        return person.id


def duty_type(h, per_supervisor=None, rank=None, minimum=1, ranks=None):
    supervision = {'supervision': {'trainee_category_ids': ranks or [rank or h.seed['trainee_category']],
                   'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': per_supervisor,
                   'require_pairing': True}} if per_supervisor else {}
    return h.configure('assignment_types', {'name': 'Duty with roles', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': minimum}], **supervision}})['record']['id']


def booked(person, **more):
    return {'person_id': person, 'start': FIRST[0], 'end': FIRST[1], **more}


def published(h, typ, *people):
    w = fast_shift(h, fast_workspace(h), *FIRST, typ=typ, people=list(people))['workspace']
    return issued(h, fast_publish(h, w)['publication_id'])


def listed(h, publication_id, leaving, revision=None):
    """The list for replacing this person, as the page asks for it: the hidden draft, then who may take the place."""
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=publication_id, revision=revision)
    [shift] = ready['shifts']
    place = next(p['id'] for p in shift['participants'] if p['person_id'] == leaving)
    rows = options(h, ready['workspace'], shift['id'], replace_assignment_id=place)['candidates']
    return {row['person_id']: row for row in rows}, ready['workspace']


def replace(h, publication_id, duty, leaving, coming, workspace, lead=None, pairs=None, status=200, **more):
    named = {} if lead is None and pairs is None else {'handover': {'team_lead_person_id': lead or None, 'supervisors': [
        {'trainee_person_id': trainee, 'supervisor_person_id': supervisor} for trainee, supervisor in (pairs or {}).items()]}}
    return h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': duty['id'], 'person_id': coming,
        'assignment_id': next(p['id'] for p in duty['participants'] if p['person_id'] == leaving),
        'reason': 'Arrange cover for a published duty', **named, **more}, target=publication_id,
        revision=workspace['revision'], status=status)


def roles(h, workspace):
    [shift] = h.detail(workspace)['shifts']
    return {p['person_id']: tuple(p[key] for key in ROLES) for p in shift['participants']}


def exactly(h, workspace):
    [shift] = h.detail(workspace)['shifts']
    return [{key: value for key, value in p.items() if key not in {'shift_id', 'revision'}} for p in shift['participants']]


def publish(h, publication_id, reply):
    sent = h.lifecycle(send(h, publication_id, reply)['workspace'], 'approve', 'approver')['workspace']
    return issued(h, h.lifecycle(sent, 'publish')['publication_id'])


def choices(row, role):
    handed = row['handover'][role]
    return ([c['person_id'] for c in handed['choices']], handed['person_id']) if role == 'team_lead' else [
        (t['person_id'], [c['person_id'] for c in t['choices']], t['supervisor_person_id']) for t in handed]


def test_what_a_duty_loses_with_a_person_goes_only_where_it_is_given():
    rows = [{'id': 'a', 'person_id': 'old', 'team_lead': True}, {'id': 'b', 'person_id': 't', 'supervisor_person_id': 'old'},
            {'id': 'c', 'person_id': 'x', 'supervisor_person_id': 'y', 'team_lead': False}]
    assert depends_on(rows, rows[0]) == (True, ['t']) and depends_on(rows, rows[2]) == (False, [])
    before = [dict(row) for row in rows]
    assert hand_over(rows, 'x', {'t': 'x'}) == [rows[0], {**rows[1], 'supervisor_person_id': 'x'}, {**rows[2], 'team_lead': True}]
    assert without(rows, rows[0]) == [{**rows[1], 'supervisor_person_id': None}, rows[2]] and without(rows, rows[2]) == rows[:2]
    assert hand_over(rows, None, {}) == rows == before


def test_the_only_team_lead_is_replaced_in_one_step_and_undo_gives_back_the_old_state(rota):  # noqa: F811
    h = rota
    lead, able, unable = h.seed['people']
    activate(h, proposal(h, [line(h.seed['type'], [lead, able])]))
    publication_id, duty = published(h, None, booked(lead, team_lead=True, overtime=False))
    rows, workspace = listed(h, publication_id, lead)
    before = exactly(h, workspace)
    assert (rows[able]['status'], rows[able]['findings'], choices(rows[able], 'team_lead')) == ('ok', [], ([able], able))
    assert (rows[unable]['status'], choices(rows[unable], 'team_lead')) == ('blocked', ([], None))
    assert 'LEAD_GAP' in {f['code'] for f in rows[unable]['findings']}

    asked = replace(h, publication_id, duty, lead, able, workspace, status=422)['error']
    assert (asked['code'], asked['details']) == ('HANDOVER_REQUIRED', {'team_lead': True, 'trainee_person_ids': []})
    assert exactly(h, workspace) == before, 'nothing changes without a word'

    changed = replace(h, publication_id, duty, lead, able, workspace, lead=able)
    assert roles(h, changed['workspace']) == {able: (True, None)} and not changed['change']['must_fix']
    assert changed['change']['handover'] == {'team_lead_person_id': able, 'supervisors': []}
    undone = undo(h, publication_id, changed, changed)
    assert exactly(h, undone['workspace']) == before
    again = replace(h, publication_id, duty, lead, able, undone['workspace'], lead=able)
    _, after = publish(h, publication_id, again)
    assert [(p['person_id'], p['team_lead']) for p in after['participants']] == [(able, True)]


def test_somebody_already_there_leads_when_the_new_person_may_not(rota):  # noqa: F811
    h = rota
    lead, new, here = h.seed['people']
    second = colleague(h, 'Synthetic second lead')
    activate(h, proposal(h, [line(h.seed['type'], [lead, here, second])]))
    publication_id, duty = published(h, None, booked(lead, team_lead=True), here, second)
    rows, workspace = listed(h, publication_id, lead)
    able, chosen = choices(rows[new], 'team_lead')
    assert (rows[new]['status'], set(able), chosen) == ('ok', {here, second}, None), 'two may: the coordinator chooses'
    changed = replace(h, publication_id, duty, lead, new, workspace, lead=second)
    assert roles(h, changed['workspace']) == {new: (False, None), here: (False, None), second: (True, None)}
    assert not changed['change']['must_fix'] and send(h, publication_id, changed)['workspace']['status'] == 'submitted'


def test_nobody_is_asked_about_the_lead_while_another_lead_stays(rota):  # noqa: F811
    """Two lead the duty and one is enough: whoever comes joins as anybody does, also when they may lead."""
    h = rota
    leaving, stays, able = h.seed['people']
    unable = colleague(h, 'Synthetic newcomer')
    activate(h, proposal(h, [line(h.seed['type'], [leaving, stays, able], maximum=2)]))
    publication_id, duty = published(h, None, booked(leaving, team_lead=True), booked(stays, team_lead=True))
    rows, workspace = listed(h, publication_id, leaving)
    before = exactly(h, workspace)
    for new in (able, unable):
        assert (rows[new]['status'], rows[new]['findings'], rows[new].get('handover')) == ('ok', [], None), rows[new]
        changed = replace(h, publication_id, duty, leaving, new, workspace)
        assert roles(h, changed['workspace']) == {stays: (True, None), new: (False, None)}
        assert not changed['change']['must_fix']
        workspace = undo(h, publication_id, changed, changed)['workspace']
        assert exactly(h, workspace) == before
    refused = replace(h, publication_id, duty, leaving, able, workspace, lead=able, status=422)
    assert refused['error']['code'] == 'HANDOVER_INVALID', 'nobody is made a lead beside the one who stays'
    changed = replace(h, publication_id, duty, leaving, unable, workspace)
    _, after = publish(h, publication_id, changed)
    assert {p['person_id']: p['team_lead'] for p in after['participants']} == {stays: True, unable: False}


def test_the_trainee_is_still_handed_over_while_another_lead_stays(rota):  # noqa: F811
    h = rota
    leaving, stays, trainee = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    new = colleague(h, 'Synthetic newcomer')
    typ = duty_type(h, 1)
    activate(h, proposal(h, [line(typ, [leaving, stays], maximum=2)]))
    publication_id, duty = published(h, typ, booked(leaving, team_lead=True), booked(stays, team_lead=True), booked(trainee, supervisor_person_id=leaving))
    rows, workspace = listed(h, publication_id, leaving)
    assert 'team_lead' not in rows[new]['handover'] and [t['person_id'] for t in rows[new]['handover']['supervision']] == [trainee]
    asked = replace(h, publication_id, duty, leaving, new, workspace, status=422)['error']
    assert (asked['code'], asked['details']) == ('HANDOVER_REQUIRED', {'team_lead': False, 'trainee_person_ids': [trainee]})
    changed = replace(h, publication_id, duty, leaving, new, workspace, pairs={trainee: new})
    assert roles(h, changed['workspace']) == {stays: (True, None), new: (False, None), trainee: (False, new)}
    assert not changed['change']['must_fix']


@pytest.mark.parametrize('why', ['the rules ask for two', 'the other one leads half the time', 'the other one may not lead any more'])
def test_the_lead_is_handed_over_when_the_other_lead_is_not_enough(rota, why):  # noqa: F811
    h = rota
    leaving, stays, new = h.seed['people']
    two, half, barred = (why == reason for reason in (
        'the rules ask for two', 'the other one leads half the time', 'the other one may not lead any more'))
    rule = activate(h, proposal(h, [line(h.seed['type'], [leaving, stays, new], minimum=2 if two else 1, maximum=2, continuity='continuous')]))
    half_the_time = [{'start': FIRST[0], 'end': '2026-10-06T09:00:00+02:00'}, {'start': '2026-10-06T11:00:00+02:00', 'end': FIRST[1]}]
    publication_id, duty = published(h, None, booked(leaving, team_lead=True),
                                     booked(stays, team_lead=True, **({'segments': half_the_time} if half else {})))
    if barred:
        activate(h, proposal(h, [line(h.seed['type'], [leaving, new], maximum=2, continuity='continuous')],
                             expected_policy_id=rule['id'], expected_revision=rule['revision']))
    rows, workspace = listed(h, publication_id, leaving)
    assert choices(rows[new], 'team_lead') == ([new], new), rows[new]
    asked = replace(h, publication_id, duty, leaving, new, workspace, status=422)['error']
    assert (asked['code'], asked['details']) == ('HANDOVER_REQUIRED', {'team_lead': True, 'trainee_person_ids': []})
    changed = replace(h, publication_id, duty, leaving, new, workspace, lead=new)
    assert roles(h, changed['workspace']) == {stays: (True, None), new: (True, None)}
    if not barred:
        assert not changed['change']['must_fix']


@pytest.mark.parametrize('named', ['somebody who may not', 'nobody'])
def test_a_duty_that_needs_a_lead_is_never_sent_without_one(rota, named):  # noqa: F811
    h = rota
    lead, able, unable = h.seed['people']
    activate(h, proposal(h, [line(h.seed['type'], [lead, able])]))
    publication_id, duty = published(h, None, booked(lead, team_lead=True))
    _, workspace = listed(h, publication_id, lead)
    changed = replace(h, publication_id, duty, lead, unable, workspace, lead=unable if named != 'nobody' else '')
    codes = {f['code'] for f in changed['change']['must_fix']}
    assert codes & {'LEAD_GAP', 'LEAD_NOT_QUALIFIED'}
    assert send(h, publication_id, changed, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_the_trainees_follow_to_a_new_supervisor_who_may_take_them(rota):  # noqa: F811
    h = rota
    old, new, first = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': first, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    second = colleague(h, 'Synthetic second trainee', supervises=False, trainee=True)
    publication_id, duty = published(h, duty_type(h, 2), old, booked(first, supervisor_person_id=old), booked(second, supervisor_person_id=old))
    rows, workspace = listed(h, publication_id, old)
    before = exactly(h, workspace)
    assert (rows[new]['status'], rows[new]['findings']) == ('ok', [])
    assert choices(rows[new], 'supervision') == [(ident, [new], new) for ident in sorted((first, second))]
    changed = replace(h, publication_id, duty, old, new, workspace, pairs={first: new, second: new})
    assert roles(h, changed['workspace']) == {new: (False, None), first: (False, new), second: (False, new)}
    assert not changed['change']['must_fix']
    assert exactly(h, undo(h, publication_id, changed, changed)['workspace']) == before
    again = replace(h, publication_id, duty, old, new, h.get('coordinator', f'/api/publications/{publication_id}/pending-changes')[
        'workspace'], pairs={first: new, second: new})
    _, after = publish(h, publication_id, again)
    assert {p['person_id']: p['supervisor_person_id'] for p in after['participants']} == {new: None, first: new, second: new}


@pytest.mark.parametrize('per_supervisor, free', [(2, True), (1, False)], ids=['has room', 'has a trainee already'])
def test_a_supervisor_already_there_takes_the_trainee_only_with_room(rota, per_supervisor, free):  # noqa: F811
    h = rota
    old, here, trainee = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    theirs = colleague(h, 'Synthetic other trainee', supervises=False, trainee=True)
    new = colleague(h, 'Synthetic colleague', supervises=False)
    publication_id, duty = published(h, duty_type(h, per_supervisor), old, here, booked(trainee, supervisor_person_id=old),
                                     booked(theirs, supervisor_person_id=here))
    rows, workspace = listed(h, publication_id, old)
    assert choices(rows[new], 'supervision') == [(trainee, [here] if free else [], here if free else None)]
    assert (rows[new]['status'] == 'ok') is free, rows[new]
    changed = replace(h, publication_id, duty, old, new, workspace, pairs={trainee: here})
    assert roles(h, changed['workspace'])[trainee] == (False, here)
    assert bool(changed['change']['must_fix']) is not free
    sent = send(h, publication_id, changed, status=200 if free else 422)
    assert sent['workspace']['status'] == 'submitted' if free else sent['error']['code'] == 'VALIDATION_FAILED'


def test_only_a_lead_who_is_there_all_the_time_is_offered_and_the_new_person_is_not_blocked_by_another(rota):  # noqa: F811
    h = rota
    leaving, new, _ = h.seed['people']
    partial, full = (colleague(h, name, supervises=False) for name in ('AAA Partial', 'ZZZ Full'))
    activate(h, proposal(h, [line(h.seed['type'], [leaving, partial, full], maximum=2, continuity='continuous')]))
    away = [{'start': FIRST[0], 'end': '2026-10-06T09:30:00+02:00'}, {'start': '2026-10-06T11:00:00+02:00', 'end': FIRST[1]}]
    publication_id, duty = published(h, None, booked(leaving, team_lead=True), booked(partial, segments=away), full)
    rows, workspace = listed(h, publication_id, leaving)
    assert (rows[new]['status'], choices(rows[new], 'team_lead')) == ('ok', ([full], full)), rows[new]
    refused = replace(h, publication_id, duty, leaving, new, workspace, lead=partial)
    assert 'LEAD_GAP' in {f['code'] for f in refused['change']['must_fix']}
    changed = replace(h, publication_id, duty, leaving, new, undo(h, publication_id, refused, refused)['workspace'], lead=full)
    assert not changed['change']['must_fix']
    assert send(h, publication_id, changed)['workspace']['status'] == 'submitted'


def two_trainees(h, room=1, narrow=False, comes=False):
    """A supervisor of two trainees leaves; two others stay, each with `room`. `narrow`: BBB may supervise only the rank of
    the trainee who is looked at first, so whoever gives AAA to that one leaves the other without. Whoever comes supervises nobody;
    with `comes` the second trainee is not there yet."""
    leaving, _, _ = h.seed['people']
    ranks = [h.seed['trainee_category'], h.configure('categories', {'name': 'Synthetic second rank', 'starts_on': '2020-01-01'})['record']['id']]
    trainees = sorted(colleague(h, f'Synthetic trainee {number}', supervises=False, trainee=True) for number in (1, 2))
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.Membership).where(m.Membership.person_id == trainees[1])).category_id = ranks[1]
    aaa, bbb = colleague(h, 'AAA'), colleague(h, 'BBB')
    new = colleague(h, 'Synthetic newcomer', supervises=False)
    for supervisor in (aaa, bbb):
        h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': room}, {'person_id': supervisor})
    if narrow:
        h.policy({'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': ranks[:1]}, {'person_id': bbb})
    publication_id, duty = published(h, duty_type(h, 2, minimum=3 if comes else 1, ranks=ranks), leaving, aaa, bbb,
                                     *(booked(trainee, supervisor_person_id=leaving) for trainee in (trainees[:1] if comes else trainees)))
    return publication_id, duty, leaving, new, trainees, aaa, bbb


def test_two_trainees_get_the_only_pairs_that_work(rota):  # noqa: F811
    h = rota
    publication_id, duty, leaving, new, (first, second), aaa, bbb = two_trainees(h, narrow=True)
    rows, workspace = listed(h, publication_id, leaving)
    assert (rows[new]['status'], choices(rows[new], 'supervision')) == ('ok', [(first, [bbb], bbb), (second, [aaa], aaa)]), rows[new]
    assert 'pairs' not in rows[new]['handover']
    changed = replace(h, publication_id, duty, leaving, new, workspace, pairs={first: bbb, second: aaa})
    assert not changed['change']['must_fix']
    assert send(h, publication_id, changed)['workspace']['status'] == 'submitted'


def test_two_trainees_with_one_place_at_each_supervisor_can_be_given_either_way(rota):  # noqa: F811
    h = rota
    publication_id, duty, leaving, new, (first, second), aaa, bbb = two_trainees(h)
    rows, workspace = listed(h, publication_id, leaving)
    assert (rows[new]['status'], choices(rows[new], 'supervision')) == ('ok', [(first, [aaa, bbb], None), (second, [aaa, bbb], None)]), rows[new]
    assert sorted(rows[new]['handover']['pairs']) == sorted([[aaa, bbb], [bbb, aaa]])
    both = replace(h, publication_id, duty, leaving, new, workspace, pairs={first: aaa, second: aaa})
    assert both['change']['must_fix']
    workspace = undo(h, publication_id, both, both)['workspace']
    for pair in ({first: aaa, second: bbb}, {first: bbb, second: aaa}):
        changed = replace(h, publication_id, duty, leaving, new, workspace, pairs=pair)
        assert not changed['change']['must_fix'], pair
        workspace = undo(h, publication_id, changed, changed)['workspace']


def test_a_trainee_who_comes_and_the_one_who_stays_are_decided_together(rota):  # noqa: F811
    """The one who stays could take the only supervisor the other may have; they can both be supervised, so nothing is blocked."""
    h = rota
    publication_id, duty, leaving, _, (stays, comes), aaa, bbb = two_trainees(h, narrow=True, comes=True)
    rows, workspace = listed(h, publication_id, leaving)
    row = rows[comes]
    assert (row['status'], choices(row, 'supervision')) == ('ok', [(stays, [bbb], bbb)]), row
    assert row['supervision']['proposal']['supervisor_person_id'] == aaa
    changed = replace(h, publication_id, duty, leaving, comes, workspace, pairs={stays: bbb}, supervisor_person_id=aaa)
    assert not changed['change']['must_fix']
    assert send(h, publication_id, changed)['workspace']['status'] == 'submitted'


def test_the_supervisor_chosen_for_a_trainee_who_comes_leaves_the_other_for_the_one_who_stays(rota):  # noqa: F811
    h = rota
    publication_id, duty, leaving, _, (stays, comes), aaa, bbb = two_trainees(h, comes=True)
    rows, workspace = listed(h, publication_id, leaving)
    assert rows[comes]['supervision']['choice_required'] and rows[comes]['status'] != 'blocked'
    assert [row['supervisor_person_id'] for row in rows[comes]['supervision']['choices']] == [aaa, bbb]
    assert sorted(rows[comes]['handover']['pairs']) == sorted([[aaa, bbb], [bbb, aaa]])  # who stays, then who comes
    [shift] = h.detail(workspace)['shifts']
    place = next(p['id'] for p in shift['participants'] if p['person_id'] == leaving)
    for mine, other in ((aaa, bbb), (bbb, aaa)):
        asked = options(h, workspace, shift['id'], replace_assignment_id=place, supervisor_person_id=mine)['candidates']
        row = next(row for row in asked if row['person_id'] == comes)
        assert (row['status'], choices(row, 'supervision')) == ('ok', [(stays, [other], other)]), row
        assert row['supervision']['proposal']['supervisor_person_id'] == mine


def test_two_trainees_are_free_to_choose_where_there_is_room_for_both(rota):  # noqa: F811
    h = rota
    publication_id, _, leaving, new, (first, second), aaa, bbb = two_trainees(h, room=2)
    rows, _ = listed(h, publication_id, leaving)
    assert (rows[new]['status'], choices(rows[new], 'supervision')) == ('ok', [(first, [aaa, bbb], None), (second, [aaa, bbb], None)]), rows[new]
    assert 'pairs' not in rows[new]['handover']


@pytest.mark.parametrize('trials', [0, 2])
def test_a_search_that_stops_early_offers_and_never_blocks(rota, monkeypatch, trials):  # noqa: F811
    """Then everybody who has the skill is on offer, also for a rank they may not take: saving checks the choice."""
    h = rota
    publication_id, _, leaving, new, (first, second), aaa, bbb = two_trainees(h, narrow=True)
    monkeypatch.setattr(staffing, 'PAIRING_TRIALS', trials)
    rows, _ = listed(h, publication_id, leaving)
    assert (rows[new]['status'], choices(rows[new], 'supervision')) == ('ok', [(first, [aaa, bbb], None), (second, [aaa, bbb], None)]), rows[new]


def test_a_search_that_stops_early_leaves_a_trainee_who_comes_every_supervisor(rota, monkeypatch):  # noqa: F811
    h = rota
    publication_id, duty, leaving, _, (stays, comes), aaa, bbb = two_trainees(h, comes=True)
    monkeypatch.setattr(staffing, 'PAIRING_TRIALS', 1)
    _, workspace = listed(h, publication_id, leaving)
    [shift] = h.detail(workspace)['shifts']
    place = next(p['id'] for p in shift['participants'] if p['person_id'] == leaving)
    for mine in (None, aaa, bbb):
        asked = options(h, workspace, shift['id'], replace_assignment_id=place, **({'supervisor_person_id': mine} if mine else {}))['candidates']
        row = next(row for row in asked if row['person_id'] == comes)
        assert row['status'] != 'blocked' and choices(row, 'supervision') == [(stays, [aaa, bbb], None)], row
        assert [able['supervisor_person_id'] for able in row['supervision']['choices']] == [aaa, bbb]
    changed = replace(h, publication_id, duty, leaving, comes, workspace, pairs={stays: aaa}, supervisor_person_id=bbb)
    assert not changed['change']['must_fix']


def test_lead_and_trainee_can_go_to_different_people_in_the_same_step(rota):  # noqa: F811
    h = rota
    old, new, trainee = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    here = colleague(h, 'Synthetic colleague there', supervises=False)
    typ = duty_type(h, 1)
    activate(h, proposal(h, [line(typ, [old, here])]))
    publication_id, duty = published(h, typ, booked(old, team_lead=True, overtime=False), here, booked(trainee, supervisor_person_id=old))
    rows, workspace = listed(h, publication_id, old)
    assert (rows[new]['status'], choices(rows[new], 'team_lead'), choices(rows[new], 'supervision')) == (
        'ok', ([here], here), [(trainee, [new], new)])
    changed = replace(h, publication_id, duty, old, new, workspace, lead=here, pairs={trainee: new})
    assert roles(h, changed['workspace']) == {new: (False, None), here: (True, None), trainee: (False, new)}
    assert not changed['change']['must_fix']


def test_the_roles_go_only_to_people_on_the_duty_and_only_when_somebody_replaces(rota):  # noqa: F811
    h = rota
    old, new, trainee = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    away = colleague(h, 'Synthetic colleague elsewhere')
    publication_id, duty = published(h, duty_type(h, 1), old, booked(trainee, supervisor_person_id=old))
    _, workspace = listed(h, publication_id, old)
    before = exactly(h, workspace)
    for named in ({'pairs': {trainee: away}}, {'pairs': {trainee: old}}, {'pairs': {trainee: trainee}}, {'pairs': {}}, {'pairs': {new: new}},
                  {'pairs': {trainee: new}, 'lead': new}):
        assert replace(h, publication_id, duty, old, new, workspace, status=422, **named)['error']['code'] == 'HANDOVER_INVALID', named
    assert replace(h, publication_id, duty, old, new, workspace, pairs={trainee: new}, kind='add', status=422)['error']['code'] == 'HANDOVER_INVALID'
    assert exactly(h, workspace) == before
    # Nobody depends on the trainee: they are replaced without a word about roles, and an empty one changes nothing.
    replaced = replace(h, publication_id, duty, trainee, new, workspace, pairs={})
    assert set(roles(h, replaced['workspace'])) == {old, new} and not roles(h, replaced['workspace'])[old][0]


def test_whoever_comes_has_no_reason_of_the_person_who_leaves(rota):  # noqa: F811
    """As for every replacement: the reason was given for the person who leaves."""
    h = rota
    lead, able, _ = h.seed['people']
    activate(h, proposal(h, [line(h.seed['type'], [lead, able])]))
    h.command('coordinator', 'availability.record', {'person_id': lead, 'start': FIRST[0], 'end': FIRST[1],
              'kind': 'actual_absence', 'private_reason': 'Synthetic leave'})
    publication_id, duty = published(h, None, booked(lead, team_lead=True))
    _, workspace = listed(h, publication_id, lead)
    held = reasons(h, workspace)
    assert held[aware(FIRST[0]), lead][0]
    changed = replace(h, publication_id, duty, lead, able, workspace, lead=able)
    assert reasons(h, changed['workspace'])[aware(FIRST[0]), able][0] is None


def told(h, publication_id, role):
    with transaction(h.app.state.engine, write=True) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + publication_id))
        deliver_notifications(db, event)
        event_id = event.id
    return [n for n in h.get(role, '/api/notifications')['notifications'] if n['outbox_id'] == event_id]


def test_the_approver_reads_both_and_the_trainee_who_stays_hears_who_supervises_them(rota):  # noqa: F811
    h = rota
    old, new, trainee = h.seed['people']
    identity(h, 'trainee_login', ['staff'], trainee)
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    publication_id, duty = published(h, duty_type(h, 1), old, booked(trainee, supervisor_person_id=old))
    _, workspace = listed(h, publication_id, old)
    changed = replace(h, publication_id, duty, old, new, workspace, pairs={trainee: new})
    sent = send(h, publication_id, changed)
    [session] = sent['change_diff']['sessions']
    pairs = {side: {p['person_id']: p['supervisor_person_id'] for p in session[side]['participants']} for side in ('before', 'after')}
    assert pairs == {'before': {old: None, trainee: old}, 'after': {new: None, trainee: new}}
    approved = h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    next_id = h.lifecycle(approved, 'publish')['publication_id']
    [notice] = told(h, next_id, 'trainee_login')
    with transaction(h.app.state.engine) as db:
        names = {pid: db.get(m.Person, pid).display_name for pid in (old, new)}
    assert 'new supervisor' in notice['message'] and not [name for name in names.values() if name in notice['message']]
    assert [d['supervisor'] for d in notice['duty_changes']['added']] == [names[new]]
    assert [d['supervisor'] for d in notice['duty_changes']['removed']] == [names[old]]


@pytest.mark.parametrize('kind', ['staff', 'trainee', 'supervisor'])
def test_the_new_person_has_their_own_role_and_takes_the_trainee_only_as_a_supervisor(rota, kind):  # noqa: F811
    """A supervisor with a trainee is replaced beside another supervisor who has room for two."""
    h = rota
    old, here, trainee = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    new = colleague(h, 'Synthetic newcomer', supervises=kind == 'supervisor', trainee=kind == 'trainee')
    publication_id, duty = published(h, duty_type(h, 2), old, here, booked(trainee, supervisor_person_id=old))
    rows, workspace = listed(h, publication_id, old)
    row = rows[new]
    takes = new if kind == 'supervisor' else here
    assert (row['status'], choices(row, 'supervision')) == ('ok', [(trainee, [new, here] if kind == 'supervisor' else [here], takes)]), row
    own = row['supervision']['proposal']['supervisor_person_id'] if kind == 'trainee' else None
    assert own == (here if kind == 'trainee' else None)
    changed = replace(h, publication_id, duty, old, new, workspace, pairs={trainee: takes}, supervisor_person_id=own)
    assert changed['change']['role'] == kind and not changed['change']['must_fix']
    assert roles(h, changed['workspace']) == {new: (False, own), here: (False, None), trainee: (False, takes)}
    assert send(h, publication_id, changed)['workspace']['status'] == 'submitted'


def one_lead(h):
    lead, able, other = h.seed['people']
    activate(h, proposal(h, [line(h.seed['type'], [lead, able, other])]))
    publication_id, duty = published(h, None, booked(lead, team_lead=True))
    _, workspace = listed(h, publication_id, lead)
    return lead, able, other, publication_id, duty, workspace


def count(h, publication_id):
    return len([c for c in h.get('coordinator', f'/api/publications/{publication_id}/pending-changes')['changes'] if c['status'] == 'draft'])


def test_an_old_page_is_refused_and_a_repeated_press_is_one_change(rota):  # noqa: F811
    h = rota
    lead, able, other, publication_id, duty, workspace = one_lead(h)
    identity(h, 'second_coordinator', ['coordinator'])
    payload = {'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': duty['participants'][0]['id'], 'person_id': able,
               'reason': 'Arrange cover for a published duty', 'handover': {'team_lead_person_id': able, 'supervisors': []}}
    once, again = (h.command('coordinator', 'publication.change', payload, publication_id, workspace['revision'], key='4747-the-same-press')
                   for _ in range(2))
    assert once['change']['id'] == again['change']['id'] and count(h, publication_id) == 1
    late = h.command('second_coordinator', 'publication.change', {**payload, 'person_id': other, 'handover': {
        'team_lead_person_id': other, 'supervisors': []}}, publication_id, workspace['revision'], status=409)
    assert late['error']['code'] == 'STALE_REVISION'
    assert roles(h, once['workspace']) == {able: (True, None)} and count(h, publication_id) == 1


@pytest.mark.postgres
def test_two_coordinators_at_the_same_moment_make_one_change(pg):
    h = pg
    lead, able, other, publication_id, duty, workspace = one_lead(h)
    identity(h, 'second_coordinator', ['coordinator'])
    for role in ('coordinator', 'second_coordinator'):
        h.client(role)

    def press(role, person):
        return h.command(role, 'publication.change', {'kind': 'replace', 'shift_id': duty['id'], 'person_id': person,
            'assignment_id': duty['participants'][0]['id'], 'reason': 'Arrange cover for a published duty',
            'handover': {'team_lead_person_id': person, 'supervisors': []}}, publication_id, workspace['revision'], status=(200, 409))
    with ThreadPoolExecutor(2) as pool:
        replies = [task.result() for task in (pool.submit(press, 'coordinator', able), pool.submit(press, 'second_coordinator', other))]
    [won] = [r for r in replies if 'change' in r]
    [lost] = [r for r in replies if 'error' in r]
    assert lost['error']['code'] == 'STALE_REVISION' and count(h, publication_id) == 1
    assert roles(h, won['workspace']) == {won['change']['person_id']: (True, None)}


def test_a_duty_in_progress_can_be_handed_over_and_one_that_is_over_or_closed_cannot(rota, monkeypatch):  # noqa: F811
    h = rota
    lead, able, _, publication_id, duty, workspace = one_lead(h)

    def at(moment):
        freeze_clock(monkeypatch, aware(moment))
        h.clients.pop('coordinator').close()
    at('2026-10-06T10:00:00+02:00')
    changed = replace(h, publication_id, duty, lead, able, workspace, lead=able)
    assert roles(h, changed['workspace']) == {able: (True, None)}
    undone = undo(h, publication_id, changed, changed)
    closed = h.command('coordinator', 'publication.change', {'kind': 'cancel', 'shift_id': duty['id'], 'reason': 'Close this session'},
                       publication_id, undone['workspace']['revision'])
    refused = replace(h, publication_id, duty, lead, able, closed['workspace'], lead=able, status=409)
    assert refused['error']['code'] == 'ASSIGNMENT_LOCKED'
    reopened = undo(h, publication_id, closed, closed)
    at('2026-10-06T13:00:00+02:00')
    assert replace(h, publication_id, duty, lead, able, reopened['workspace'], lead=able, status=404)['error']['code'] == 'NOT_FOUND'


def test_nobody_of_another_organisation_can_hand_over_or_be_handed_a_role(tenants):  # noqa: F811
    """On PostgreSQL as the application's own database role, so that row security is in force."""
    h, _, theirs, _ = tenants
    lead, able, _, publication_id, duty, workspace = one_lead(h)
    before = exactly(h, workspace)
    payload = {'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': duty['participants'][0]['id'], 'person_id': able,
               'reason': 'Arrange cover for a published duty', 'handover': {'team_lead_person_id': able, 'supervisors': []}}
    for revision in (workspace['revision'], None):
        assert h.command(OTHER + 'coordinator', 'publication.change', payload, publication_id, revision, status=404)['error']['code'] == 'NOT_FOUND'
    outsider = theirs['people'][1]
    assert h.command('coordinator', 'publication.change', {**payload, 'person_id': outsider, 'handover': {
        'team_lead_person_id': outsider, 'supervisors': []}}, publication_id, workspace['revision'], status=404)['error']['code'] == 'NOT_FOUND'
    assert h.command('coordinator', 'publication.change', {**payload, 'handover': {'team_lead_person_id': outsider, 'supervisors': []}},
                     publication_id, workspace['revision'], status=422)['error']['code'] == 'HANDOVER_INVALID'
    assert exactly(h, workspace) == before and count(h, publication_id) == 0


NIGHT = '2026-10-05T20:00:00+02:00', '2026-10-06T08:00:00+02:00'


def beside_another_duty(h, hours):
    """A duty that keeps one of its two leads, and another one at the same time with a lead of its own. A rule asks for two
    leads on both together."""
    leaving, stays, elsewhere = h.seed['people']
    typ = duty_type(h)
    w = fast_shift(h, fast_workspace(h), *hours, typ=typ, people=[stays])['workspace']
    w = fast_shift(h, w, *hours, typ=typ, people=[elsewhere], service=1)['workspace']
    data = h.snapshot(w)
    rule = line(typ, [leaving, stays, elsewhere], minimum=2, maximum=None, continuity='continuous')
    rule['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    data['policies'] = [policy(data, {'kind': 'catalogue', 'id': 'team_leads', 'lines': [rule]})]
    duty, peer = (next(row for row in data['shifts'] if row['participants'][0]['person_id'] == person) for person in (stays, elsewhere))
    for row in (duty, peer):
        row['participants'][0]['team_lead'] = True
    return data, duty, peer


@pytest.mark.parametrize('hours', [FIRST, NIGHT], ids=['by day', 'over midnight'])
def test_a_lead_on_another_duty_counts_only_for_the_time_it_lasts(h, hours):
    data, duty, peer = beside_another_duty(h, hours)
    assert leadership.still_led(data, duty)
    peer['participants'][0]['team_lead'] = False
    assert not leadership.still_led(data, duty)
    until = aware(hours[0]) + (aware(hours[1]) - aware(hours[0])) / 3
    peer.update(end=until.isoformat())
    peer['participants'][0].update(team_lead=True, end=until.isoformat())
    assert not leadership.still_led(data, duty)


@pytest.mark.parametrize('state', [{'cancelled': True, 'cancellation_reason': 'Synthetic cancellation'},
                                   {'closed': True, 'series_state_frozen': True}], ids=['cancelled', 'closed'])
@pytest.mark.parametrize('hours', [FIRST, NIGHT], ids=['by day', 'over midnight'])
def test_a_lead_on_a_duty_that_does_not_take_place_is_not_the_second_one(h, hours, state):
    """The rule for simultaneous duties counts only duties that take place (#4837); `still_led` reads the same count."""
    data, duty, peer = beside_another_duty(h, hours)
    assert leadership.still_led(data, duty)
    peer.update(state)
    assert not leadership.still_led(data, duty)


def test_a_lead_that_no_rule_asks_for_is_not_asked_about_and_can_be_named(rota):  # noqa: F811
    h = rota
    leaving, here, new = h.seed['people']
    publication_id, duty = published(h, None, booked(leaving, team_lead=True), here)
    rows, workspace = listed(h, publication_id, leaving)
    before = exactly(h, workspace)
    offered = rows[new]['handover']['team_lead']
    assert rows[new]['status'] == 'ok' and {c['person_id'] for c in offered['choices']} == {new, here}
    assert (offered['person_id'], offered['optional']) == (None, True)

    for named, lead in (({}, None), ({'pairs': {}}, None), ({'lead': here}, here), ({'lead': new}, new)):
        changed = replace(h, publication_id, duty, leaving, new, workspace, **named)
        assert roles(h, changed['workspace']) == {person: (person == lead, None) for person in (here, new)}, named
        assert not changed['change']['must_fix']
        workspace = undo(h, publication_id, changed, changed)['workspace']
        assert exactly(h, workspace) == before
    outsider = colleague(h, 'Synthetic colleague elsewhere')
    assert replace(h, publication_id, duty, leaving, new, workspace, lead=outsider, status=422)['error']['code'] == 'HANDOVER_INVALID'

    changed = replace(h, publication_id, duty, leaving, new, workspace)
    sent = send(h, publication_id, changed)
    [session] = sent['change_diff']['sessions']
    assert [[p['person_id'] for p in session[side]['participants'] if p['team_lead']] for side in ('before', 'after')] == [[leaving], []]
    approved = h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    _, after = issued(h, h.lifecycle(approved, 'publish')['publication_id'])
    assert {p['person_id']: p['team_lead'] for p in after['participants']} == {here: False, new: False}


def test_an_absent_colleague_is_not_offered_as_lead_where_no_rule_asks_for_one(rota):  # noqa: F811
    h = rota
    leaving, here, new = h.seed['people']
    away = colleague(h, 'Synthetic absent colleague')
    publication_id, _ = published(h, duty_type(h), booked(leaving, team_lead=True), here, away)
    h.command('coordinator', 'availability.record', {'person_id': away, 'start': FIRST[0], 'end': FIRST[1],
              'kind': 'actual_absence', 'private_reason': 'Synthetic leave'})
    rows, _ = listed(h, publication_id, leaving)
    lead = rows[new]['handover']['team_lead']
    assert lead['optional'] and sorted(c['person_id'] for c in lead['choices']) == sorted([here, new])


def test_a_rule_that_only_says_who_may_lead_asks_for_nobody(rota):  # noqa: F811
    """At least none, at most two: nobody has to be named, and only those the rule names can be."""
    h = rota
    leaving, may, new = h.seed['people']
    may_not = colleague(h, 'Synthetic colleague there')
    activate(h, proposal(h, [line(h.seed['type'], [leaving, may], minimum=0, maximum=2, continuity='continuous')]))
    publication_id, duty = published(h, None, booked(leaving, team_lead=True), may, may_not)
    rows, workspace = listed(h, publication_id, leaving)
    assert rows[new]['handover']['team_lead'] == {'choices': [{'person_id': may, 'display_name': name(h, may)}], 'person_id': None, 'optional': True}
    changed = replace(h, publication_id, duty, leaving, new, workspace)
    assert roles(h, changed['workspace']) == {new: (False, None), may: (False, None), may_not: (False, None)}
    assert not changed['change']['must_fix']


def name(h, person):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Person, person).display_name

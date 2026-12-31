"""A published duty: a trainee who stays gets a supervisor who is on the duty already, with the absence or as a change of its own (#5095)."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_fill_options import options
from .test_published_replace_hands_over import colleague, exactly, publish, replace, roles, told, two_trainees
from .test_published_supervision_notice import with_a_trainee
from .test_reason_stays_with_its_person import rota, send, undo  # noqa: F401


def seat(duty, person):
    return next(p['id'] for p in duty['participants'] if p['person_id'] == person)


def absent(h, publication_id, duty, person, pairs=None, after=None, lead=None, status=200):
    named = {} if pairs is None else {'handover': {'team_lead_person_id': lead, 'supervisors': [
        {'trainee_person_id': trainee, 'supervisor_person_id': supervisor} for trainee, supervisor in pairs.items()]}}
    return h.command('coordinator', 'publication.change', {'kind': 'absence', 'absence_reason': 'sick', 'reason': 'Reported sick',
        'shift_id': duty['id'], 'assignment_id': seat(duty, person), **named}, target=publication_id,
        revision=after['workspace']['revision'] if after else None, status=status)


def supervise(h, publication_id, duty, trainee, supervisor=None, after=None, status=200):
    return h.command('coordinator', 'publication.change', {'kind': 'supervise', 'shift_id': duty['id'], 'person_id': trainee,
        'reason': 'Somebody else supervises', **({'supervisor_person_id': supervisor} if supervisor else {})}, target=publication_id,
        revision=after['workspace']['revision'] if after else None, status=status)


def pairs_of(duty):
    return {p['person_id']: p['supervisor_person_id'] for p in duty['participants']}


def pairing(findings):
    return [(f['person_id'], f['severity']) for f in findings if f['code'] == 'SUPERVISION_PAIRING']


def test_an_absence_names_who_is_there_already_and_both_hear_it_once(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    identity(h, 'trainee_login', ['staff'], trainee)
    identity(h, 'here_login', ['staff'], here)
    changed = absent(h, publication_id, duty, supervisor, {trainee: here})
    assert not changed['change']['must_fix']
    assert roles(h, changed['workspace']) == {here: (False, None), trainee: (False, here)}
    sent = send(h, publication_id, changed)
    [session] = sent['change_diff']['sessions']
    assert [pairs_of(session[side]) for side in ('before', 'after')] == [
        {supervisor: None, here: None, trainee: supervisor}, {here: None, trainee: here}]
    approved = h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    after_id = h.lifecycle(approved, 'publish')['publication_id']
    [after] = h.get('coordinator', '/api/publications/' + after_id)['snapshot']['shifts']
    assert pairs_of(after) == {here: None, trainee: here}
    [notice] = told(h, after_id, 'trainee_login')
    [theirs] = [n for n in h.get('here_login', '/api/notifications')['notifications'] if n['outbox_id'] == notice['outbox_id']]
    assert 'you supervise 1 trainee' in theirs['message']
    with transaction(h.app.state.engine) as db:
        name = db.get(m.Person, here).display_name
        absences = list(db.execute(select(m.Availability.person_id, m.Availability.kind)))
    assert [d['supervisor'] for d in notice['duty_changes']['added']] == [name]
    assert absences == [(supervisor, 'actual_absence')]


@pytest.mark.parametrize('uncovered', [False, True], ids=['cover_first', 'approver_confirms'])
@pytest.mark.parametrize('open_place', ['nobody asked', 'left open by name'])
def test_with_nobody_named_a_required_supervisor_stays_required(rota, open_place, uncovered):  # noqa: F811
    h = rota
    from .test_older_problems_stop import switch_older_problems
    switch_older_problems(h, False, absence_can_publish_uncovered=uncovered)
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    changed = absent(h, publication_id, duty, supervisor, None if open_place == 'nobody asked' else {trainee: None})
    assert roles(h, changed['workspace']) == {here: (False, None), trainee: (False, None)}
    assert pairing(changed['validation']['findings']) == [(trainee, 'error')]
    if not uncovered:
        assert pairing(changed['change']['must_fix']) == [(trainee, 'error')]
        refused = send(h, publication_id, changed, status=422)['error']
        assert refused['code'] == 'VALIDATION_FAILED' and pairing(refused['details']['findings']) == [(trainee, 'error')]
    else:
        assert not changed['change']['must_fix']
        assert [(p['point_kind'], p['person_id']) for p in changed['absence_open_points']] == [('supervision', trainee)]
        sent = send(h, publication_id, changed)
        [item] = sent['review_items']
        assert item['kind'] == 'absence_open_point' and item['source']['point_kind'] == 'supervision'
        assert h.lifecycle(sent['workspace'], 'approve', 'approver', status=409)['error']['code'] == 'REVIEW_DECISIONS_REQUIRED'
        approved = h.command('approver', 'workspace.approve', {
            'reason': 'Confirmed supervision gap',
            'decisions': [{'item_id': item['id'], 'kind': 'absence_open_point', 'accept': True,
                           'evidence_hash': item['source']['evidence_hash']}],
        }, sent['workspace']['id'], sent['workspace']['revision'])['workspace']
        assert 'publication_id' in h.lifecycle(approved, 'publish')


def test_the_absence_first_and_the_supervisor_after_it_store_the_same_as_one_step(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)

    def stored(workspace):
        return [{key: value for key, value in p.items() if key != 'id'} for p in exactly(h, workspace)]
    one = absent(h, publication_id, duty, supervisor, {trainee: here})
    together = stored(one['workspace'])
    back = undo(h, publication_id, one, one)
    assert roles(h, back['workspace'])[trainee] == (False, supervisor)
    first = absent(h, publication_id, duty, supervisor, after=back)
    second = supervise(h, publication_id, duty, trainee, after=first)  # only one may: named, and said in the reply
    assert second['change']['supervisor_person_id'] == here
    assert stored(second['workspace']) == together and not second['change']['must_fix']
    # Undo gives each step back alone, the later one first.
    held = h.command('coordinator', 'publication.change.undo', {'change_id': first['change']['id'], 'reason': 'Not absent'},
                     target=publication_id, revision=second['workspace']['revision'], status=409)
    assert held['error']['code'] == 'CHANGE_HAS_DEPENDENTS'
    opened = undo(h, publication_id, second, second)
    assert roles(h, opened['workspace']) == {here: (False, None), trainee: (False, None)}
    _, after = publish(h, publication_id, supervise(h, publication_id, duty, trainee, here, after=opened))
    assert pairs_of(after) == {here: None, trainee: here}


def test_a_trainee_changes_to_another_supervisor_while_both_stay(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    third = colleague(h, 'Fictional person who may not supervise', supervises=False)
    added = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': duty['id'], 'person_id': third,
                      'reason': 'One more'}, target=publication_id)
    for wrong, status in ((third, 422), (trainee, 422)):
        assert supervise(h, publication_id, duty, trainee, wrong, after=added, status=status)['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
    # Two others may: nobody is chosen without being asked for, and the one they have is no answer.
    more = colleague(h, 'Fictional further supervisor')
    added = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': duty['id'], 'person_id': more,
                      'reason': 'And one who may supervise'}, target=publication_id, revision=added['workspace']['revision'])
    asked = supervise(h, publication_id, duty, trainee, after=added, status=409)['error']
    assert asked['code'] == 'SUPERVISOR_CHOICE_REQUIRED'
    assert [(q['person_id'], set(q['supervisor_person_ids'])) for q in asked['details']['choices']] == [(trainee, {here, more})]
    assert supervise(h, publication_id, duty, trainee, supervisor, after=added, status=422)['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
    assert supervise(h, publication_id, duty, here, supervisor, after=added, status=422)['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
    _, after = publish(h, publication_id, supervise(h, publication_id, duty, trainee, here, after=added))
    assert pairs_of(after) == {supervisor: None, here: None, third: None, more: None, trainee: here}


def test_only_the_trainees_of_whoever_is_absent_go_and_only_to_somebody_there(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    away = colleague(h, 'Fictional person elsewhere')
    for pairs in ({}, {trainee: supervisor}, {trainee: away}, {trainee: trainee}, {here: trainee}, {trainee: here, here: None}):
        refused = absent(h, publication_id, duty, supervisor, pairs, status=422)['error']
        assert refused['code'] == 'HANDOVER_INVALID', pairs
    # They supervise nobody: an absence without a question, as before.
    assert roles(h, absent(h, publication_id, duty, here)['workspace']) == {supervisor: (False, None), trainee: (False, supervisor)}


def test_the_page_reads_who_may_take_over_if_nobody_comes(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=publication_id)
    [shift] = ready['shifts']
    left = options(h, ready['workspace'], shift['id'], replace_assignment_id=seat(shift, supervisor))['handover']
    [row] = left['supervision']
    assert (row['person_id'], [c['person_id'] for c in row['choices']], row['supervisor_person_id']) == (trainee, [here], here)
    assert set(left) == {'supervision'}
    assert 'handover' not in options(h, ready['workspace'], shift['id'], replace_assignment_id=seat(shift, here))


def test_two_trainees_share_the_places_of_those_who_stay_when_nobody_comes(rota):  # noqa: F811
    h = rota
    publication_id, duty, leaving, _, (first, second), aaa, bbb = two_trainees(h)
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=publication_id)
    [shift] = ready['shifts']
    left = options(h, ready['workspace'], shift['id'], replace_assignment_id=seat(shift, leaving))['handover']
    assert [(row['person_id'], [c['person_id'] for c in row['choices']], row['supervisor_person_id']) for row in left['supervision']] == [
        (first, [aaa, bbb], None), (second, [aaa, bbb], None)]
    assert sorted(left['pairs']) == sorted([[aaa, bbb], [bbb, aaa]])
    assert set(left) == {'supervision', 'pairs'}
    changed = absent(h, publication_id, duty, leaving, {first: bbb, second: aaa}, after=ready)
    assert not pairing(changed['change']['must_fix'])
    assert roles(h, changed['workspace']) == {aaa: (False, None), bbb: (False, None), first: (False, bbb), second: (False, aaa)}


def test_an_absence_withdrawn_later_leaves_the_new_pair(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    publication_id, duty = publish(h, publication_id, absent(h, publication_id, duty, supervisor, {trainee: here}))
    with transaction(h.app.state.engine) as db:
        absence = db.scalar(select(m.Availability).where(m.Availability.person_id == supervisor))
        ident, revision = absence.id, absence.revision
    h.command('coordinator', 'availability.retract', {'reason': 'Was not absent'}, ident, revision)
    back = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': duty['id'], 'person_id': supervisor,
        'reason': 'They come after all'}, target=publication_id)
    _, after = publish(h, publication_id, back)
    assert pairs_of(after) == {here: None, trainee: here, supervisor: None}


def test_whoever_takes_the_place_of_the_absent_supervisor_can_be_the_one_named(rota):  # noqa: F811
    """One step: the absence, who comes, and that they supervise the trainee."""
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    comes = colleague(h, 'Fictional further supervisor')
    identity(h, 'trainee_login', ['staff'], trainee)
    identity(h, 'comes_login', ['staff'], comes)
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=publication_id)['workspace']
    changed = replace(h, publication_id, duty, supervisor, comes, ready, pairs={trainee: comes}, absence_reason='sick')
    assert not changed['change']['must_fix']
    after_id = h.lifecycle(h.lifecycle(send(h, publication_id, changed)['workspace'], 'approve', 'approver')['workspace'], 'publish')['publication_id']
    [after] = h.get('coordinator', '/api/publications/' + after_id)['snapshot']['shifts']
    assert pairs_of(after) == {here: None, comes: None, trainee: comes}
    [notice] = told(h, after_id, 'trainee_login')
    [theirs] = [n for n in h.get('comes_login', '/api/notifications')['notifications'] if n['outbox_id'] == notice['outbox_id']]
    assert 'new supervisor' in notice['message'] and 'you supervise 1 trainee' in theirs['message']
    with transaction(h.app.state.engine) as db:
        assert list(db.execute(select(m.Availability.person_id, m.Availability.kind))) == [(supervisor, 'actual_absence')]


def test_after_an_absence_somebody_who_is_added_can_supervise_the_trainee(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    comes = colleague(h, 'Fictional further supervisor')
    first = absent(h, publication_id, duty, supervisor)
    added = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': duty['id'], 'person_id': comes,
                      'reason': 'One who may supervise'}, target=publication_id, revision=first['workspace']['revision'])
    _, after = publish(h, publication_id, supervise(h, publication_id, duty, trainee, comes, after=added))
    assert pairs_of(after) == {here: None, comes: None, trainee: comes}


def test_an_absence_does_not_say_who_leads(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    refused = absent(h, publication_id, duty, supervisor, {trainee: here}, lead=here, status=422)['error']
    assert refused['code'] == 'HANDOVER_INVALID' and 'Replace also names who leads' in refused['message']

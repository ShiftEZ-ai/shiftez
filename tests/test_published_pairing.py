"""Published amendments and staff swaps retain session pairing and recheck the resulting safety facts."""
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from packages.domain.supervision_teams import shown_role
from .test_added_person_has_own_role import listed
from .test_published_changes import change

pytestmark = pytest.mark.postgres


@pytest.fixture
def h(pg):
    return pg


def paired_publication(h, move=None):
    trainee, supervisor, replacement = h.seed['people'][:3]
    if move:  # whoever moves is what their rank says there, so this one is a trainee by rank
        h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Named supervision', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']
    def participants(day, lead, learner):
        start, end = f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00'
        return start, end, [
            {'person_id': learner, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': lead},
            {'person_id': lead, 'start': start, 'end': end, 'participation': 'supervisor'}]
    start, end, people = participants('04', supervisor, trainee)
    w = h.shift(h.workspace(), start, end, typ=typ['id'], people=people)['workspace']
    start, end, people = participants('05', replacement, trainee)
    if move:
        people = [people[1]]
        if move == 'move_with_supervisor':
            people[0]['person_id'] = supervisor
    w = h.shift(w, start, end, typ=typ['id'], people=people)['workspace']
    pub = h.publish(w)['publication_id']
    return pub, h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts']


def assignment(shift, participation):
    return next(p for p in shift['participants'] if p['participation'] == participation)


def handing(shift, supervisor):
    """Whoever replaces a supervisor says who takes the trainee: here the person who comes."""
    return {'handover': {'supervisors': [{'trainee_person_id': assignment(shift, 'trainee')['person_id'], 'supervisor_person_id': supervisor}]}}


@pytest.mark.parametrize('kind', ['replace_supervisor', 'replace_trainee', 'swap_supervisors', 'move_trainee', 'move_with_supervisor'])
def test_published_pairing_survives_changes(h, kind):
    pub, shifts = paired_publication(h, move=kind if kind.startswith('move') else None)
    source, target = shifts
    supervisor = assignment(source, 'supervisor')
    trainee = assignment(source, 'trainee')
    replacement = assignment(target, 'supervisor')
    values = {'assignment_id': supervisor['id'], 'person_id': replacement['person_id']}
    if kind == 'replace_supervisor':
        values.update(handing(source, replacement['person_id']))
    elif kind == 'replace_trainee':
        values.update(assignment_id=trainee['id'])
    elif kind == 'swap_supervisors':
        values.update(kind='swap', target_shift_id=target['id'], target_assignment_id=replacement['id'], person_id=None)
    elif kind.startswith('move'):
        values.update(kind='move', assignment_id=trainee['id'], target_shift_id=target['id'], person_id=None)
    result = change(h, pub, source, **values)
    rows = h.detail(result['workspace'])['shifts']
    first = next(sh for sh in rows if sh['start'] == source['start'])
    if kind.startswith('move'):
        moved = next(sh for sh in rows if sh['start'] == target['start'])
        # The supervisor of the duty they come to, the only one there: no link to somebody who stays behind.
        assert {p['person_id']: (shown_role(p), p['supervisor_person_id']) for p in moved['participants']} == {
            trainee['person_id']: ('trainee', replacement['person_id']), replacement['person_id']: ('supervisor', None)}
        assert (replacement['person_id'] == supervisor['person_id']) == (kind == 'move_with_supervisor')
        assert result['validation']['valid']
    elif kind == 'replace_trainee':
        # Whoever comes is a supervisor by their own skills: nothing of the trainee's goes to them.
        assert {p['person_id']: (shown_role(p), p['supervisor_person_id']) for p in first['participants']} == {
            supervisor['person_id']: ('supervisor', None), replacement['person_id']: ('supervisor', None)}
        came = next(p for p in first['participants'] if p['person_id'] == replacement['person_id'])
        assert (came['overtime'], came['team_lead'], came['fixed'], came['segments'], came.get('override_reason')) == (False, False, False, [], None)
        made = result['change']
        assert (made['role'], made['supervisor_person_id'], made['must_fix']) == ('supervisor', None, [])
        assert result['validation']['valid']
    else:
        assert assignment(first, 'trainee')['supervisor_person_id'] == replacement['person_id']
        assert result['validation']['valid']
        if kind == 'swap_supervisors':
            second = next(sh for sh in rows if sh['start'] == target['start'])
            assert assignment(second, 'trainee')['supervisor_person_id'] == supervisor['person_id']
    assert h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts'] == shifts


def test_another_trainee_in_the_place_keeps_the_named_supervisor(h):
    """The list proposes the supervisor who was named, the only one there; the change takes them for the new trainee."""
    pub, shifts = paired_publication(h)
    source, supervisor, leaving = shifts[0], assignment(shifts[0], 'supervisor')['person_id'], assignment(shifts[0], 'trainee')
    coming = h.configure('people', {'display_name': 'Second trainee'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': coming, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    h.command('credentialer', 'eligibility.create', {'person_id': coming, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
    proposal = listed(h, pub, source, coming, leaving['person_id'])['supervision']['proposal']
    result = change(h, pub, source, assignment_id=leaving['id'], person_id=coming, supervisor_person_id=proposal['supervisor_person_id'])
    first = next(sh for sh in h.detail(result['workspace'])['shifts'] if sh['start'] == source['start'])
    assert {p['person_id']: (shown_role(p), p['supervisor_person_id']) for p in first['participants']} == {
        supervisor: ('supervisor', None), coming: ('trainee', supervisor)}
    assert (result['change']['must_fix'], result['validation']['valid']) == ([], True)


def test_ineligible_supervisor_is_flagged_and_cannot_submit(h):
    pub, shifts = paired_publication(h)
    person = h.configure('people', {'display_name': 'Unqualified replacement'})['record']
    # Of the department, so they may be named; without the skill to supervise.
    h.command('coordinator', 'membership.create', {'person_id': person['id'], 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    result = change(h, pub, shifts[0], assignment_id=assignment(shifts[0], 'supervisor')['id'], person_id=person['id'],
                    **handing(shifts[0], person['id']))
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in result['validation']['findings']}
    assert result['change']['must_fix']
    h.command('coordinator', 'publication.changes.submit', {'reason': 'Attempt unsafe pairing'},
              target=pub, revision=result['workspace']['revision'], status=422)


def test_staff_swap_preview_and_prepared_content_share_pairing(h):
    pub, shifts = paired_publication(h)
    one, two = [assignment(sh, 'supervisor') for sh in shifts]
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, pub)
        eligibility = swaps.Eligibility(db, publication)
        assert eligibility.pair(one['id'], two['id'])['eligible']
        expected = swaps.expected_content(db, publication, SimpleNamespace(
            first_assignment_id=one['id'], second_assignment_id=two['id'],
            recipient_person_id=two['person_id'], proposer_person_id=one['person_id'], kind='exchange'), eligibility.data)
    w = h.workspace(base=pub)
    rows = h.detail(w)['shifts']
    result = h.command('coordinator', 'draft.swap', {'workspace_id': w['id'],
        'first_assignment_id': assignment(rows[0], 'supervisor')['id'],
        'second_assignment_id': assignment(rows[1], 'supervisor')['id'], 'reason': 'Swap qualified supervisors'}, revision=w['revision'])
    assert result['validation']['valid']
    assert swaps.semantic_content(h.detail(result['workspace'])['shifts']) == expected


def test_replacement_enforces_configured_supervisor_capacity(h):
    pub, shifts = paired_publication(h)
    replacement = assignment(shifts[1], 'supervisor')['person_id']
    h.policy({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 0}, {'person_id': replacement})
    result = change(h, pub, shifts[0], assignment_id=assignment(shifts[0], 'supervisor')['id'], person_id=replacement,
                    **handing(shifts[0], replacement))
    assert 'SUPERVISOR_SCOPED_CAPACITY' in {f['code'] for f in result['validation']['findings']}
    h.command('coordinator', 'publication.changes.submit', {'reason': 'Attempt excess supervision'},
              target=pub, revision=result['workspace']['revision'], status=422)

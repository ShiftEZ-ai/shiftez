"""The working copy behind the changes of a published rota is no rota of its own (#4573). It stays when every change is
undone and serves the next one, so each answer that offers rotas leaves it out, with changes in it and without."""
import json

import pytest

from .governance_support import identity
from .test_published_changes import change, issued
from .test_published_operational import attention

DATABASES = pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
PERIOD = 'start=2026-10-04&end=2026-10-11'


def offered(h):
    """What offers rotas: the answer's name -> its text."""
    person = h.seed['people'][2]
    paths = {'the list of rotas': '/api/workspaces', 'Home': '/api/home', 'the strip on Home': f'/api/home/rotas?{PERIOD}',
             'the days of the Schedule': f'/api/schedule/days?{PERIOD}', 'the sources of the rules': '/api/rules/catalogue',
             'the card of a person': f'/api/people/{person}/card', 'the score of a person': f'/api/people/{person}/score'}
    return {name: json.dumps(h.get('coordinator', path)) for name, path in paths.items()}


def naming(h, workspace_id):
    return {name for name, text in offered(h).items() if workspace_id in text}


@DATABASES
def test_the_copy_is_offered_nowhere_and_serves_the_next_change(request, database):
    h = request.getfixturevalue(database)
    pub, shifts = issued(h)
    prepared = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Look at a replacement'}, pub)
    copy = prepared['workspace']['id']
    assert naming(h, copy) == set()
    changed = change(h, pub, shifts[0])
    assert changed['workspace']['id'] == copy and naming(h, copy) == set()
    undone = h.command('coordinator', 'publication.change.undo', {'change_id': changed['change']['id'], 'reason': 'Keep it as issued'},
                       target=pub, revision=changed['workspace']['revision'])
    assert naming(h, copy) == set()
    again = change(h, pub, shifts[1])
    assert again['workspace']['id'] == copy and again['workspace']['revision'] > undone['workspace']['revision']
    assert [c['status'] for c in h.get('coordinator', f'/api/publications/{pub}/pending-changes')['changes']
            if c['id'] == again['change']['id']] == ['draft']


@DATABASES
def test_a_rota_of_its_own_and_a_change_sent_for_review_stay_offered(request, database):
    h = request.getfixturevalue(database)
    pub, shifts = issued(h)
    changed = change(h, pub, shifts[0])
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review this cover'}, target=pub,
                     revision=changed['workspace']['revision'])['workspace']['id']
    assert sent != changed['workspace']['id']
    assert {'the list of rotas', 'Home', 'the strip on Home', 'the days of the Schedule'} <= naming(h, sent)
    own = h.workspace('A rota of its own')['id']
    assert naming(h, own) >= {'the list of rotas', 'the strip on Home', 'the days of the Schedule', 'the sources of the rules',
                              'the score of a person'}
    assert naming(h, changed['workspace']['id']) == set()


@DATABASES
def test_a_warning_on_a_published_duty_leads_to_an_amendment_never_to_the_copy(request, database):
    h = request.getfixturevalue(database)
    pub, shifts = issued(h)
    h.command('coordinator', 'availability.record', {'person_id': shifts[0]['participants'][0]['person_id'], 'kind': 'actual_absence',
        'start': shifts[0]['start'], 'end': shifts[0]['end'], 'private_reason': 'Synthetic absence'})
    h.command('coordinator', 'publication.changes.prepare', {'reason': 'Look at a replacement'}, pub)
    warned, = attention(h)
    assert warned['action']['amendment_workspace_id'] is None and warned['action']['amendment_shift_state'] == 'not_created'
    amendment = h.workspace('Amendment of the issued rota', base=pub)
    warned, = attention(h)
    assert warned['action']['amendment_workspace_id'] == amendment['id']


@DATABASES
def test_a_discard_leaves_the_unsent_change_of_a_colleague_as_it_is(request, database):
    """Two people on one published rota: they share its list of changes, and a discard takes back the one change it names."""
    h = request.getfixturevalue(database)
    pub, shifts = issued(h)
    identity(h, 'colleague', ['coordinator'])
    mine = change(h, pub, shifts[0])
    replace = lambda who, revision, status=200: h.command(who, 'publication.change', {'kind': 'replace', 'shift_id': shifts[1]['id'],
        'assignment_id': shifts[1]['participants'][0]['id'], 'person_id': h.seed['people'][2], 'reason': 'Cover the second duty'},
        target=pub, revision=revision, status=status)
    theirs = replace('colleague', mine['workspace']['revision'])
    discard = lambda revision, status=200: h.command('coordinator', 'publication.change.undo', {'change_id': mine['change']['id'],
        'reason': 'Keep it as issued'}, target=pub, revision=revision, status=status)
    # A page that has not seen the colleague's change yet is refused, and reads the list again.
    assert discard(mine['workspace']['revision'], 409)['error']['code'] == 'STALE_REVISION'
    discard(theirs['workspace']['revision'])
    pending = h.get('colleague', f'/api/publications/{pub}/pending-changes')
    assert {c['id']: c['status'] for c in pending['changes'] if c['status'] != 'withdrawn'} == {theirs['change']['id']: 'draft'}
    assert pending['workspace']['id'] == theirs['workspace']['id'] and naming(h, theirs['workspace']['id']) == set()
    seated = {s['id']: [p['person_id'] for p in s['participants']] for s in h.detail(theirs['workspace'])['shifts']}
    assert sorted(seated.values()) == sorted([[h.seed['people'][0]], [h.seed['people'][2]]])
    sent = h.command('colleague', 'publication.changes.submit', {'reason': 'Review this cover'}, target=pub, revision=pending['workspace']['revision'])
    assert [c['id'] for c in sent['changes'] if c['status'] == 'submitted'] == [theirs['change']['id']]


def test_the_copy_says_whose_changes_it_holds(h):
    pub, shifts = issued(h)
    copy = change(h, pub, shifts[0])['workspace']['id']
    read = h.detail(copy)['workspace']
    assert read['published_change_copy'] is True and read['base_publication_id'] == pub
    assert h.detail(h.workspace('Amendment of the issued rota', base=pub))['workspace']['published_change_copy'] is False

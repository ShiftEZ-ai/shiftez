"""An archived published rota keeps its days (issue 4840): nobody reads it, but its publication stays current and the
database refuses another one on its days. A new rota there is refused when it is made; a draft that exists already is
refused at Submit, Approve and Publish. The refusal names the archived rota, its days and the way out: restore it."""
import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction

CODE = 'ARCHIVED_ROTA_KEEPS_DAYS'


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def rotas(request):
    return request.getfixturevalue(request.param)


def published(h, name='October rota', start='2026-10-04', end='2026-10-11', **extra):
    """A published rota with one session, in the morning of its first day."""
    w = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': start, 'ends_on': end, **extra})['workspace']
    w = h.shift(w, f'{start}T08:00:00+02:00', f'{start}T12:00:00+02:00')['workspace']
    return h.publish(w)


def archive(h, publication):
    return h.lifecycle(h.detail(publication['workspace'])['workspace'], 'archive')['workspace']


def create(h, start, end, status=200, role='coordinator', **extra):
    return h.command(role, 'workspace.create', {'name': 'Planned again', 'starts_on': start, 'ends_on': end, **extra},
                     status=status)


def kept(h, role='coordinator', **query):
    return h.get(role, '/api/schedule/overlaps?' + '&'.join(f'{k}={v}' for k, v in query.items()))['archived']


def draft_beside(h):
    """A draft for 8–14 October with a session on the 12th, made while the published rota (4–10 October) is in force."""
    return h.shift(create(h, '2026-10-08', '2026-10-15')['workspace'], '2026-10-12T08:00:00+02:00',
                   '2026-10-12T12:00:00+02:00')['workspace']


@pytest.mark.parametrize('start, end, days', [
    ('2026-10-04', '2026-10-11', '4–10 Oct 2026'),
    ('2026-10-08', '2026-10-15', '8–10 Oct 2026'),
    ('2026-10-01', '2026-10-05', '4 Oct 2026'),
])
def test_a_new_rota_for_archived_published_days_is_refused_where_it_is_made(rotas, start, end, days):
    h = rotas
    publication = published(h)
    archived = archive(h, publication)
    with transaction(h.app.state.engine) as db:
        before = db.scalar(select(func.count()).select_from(m.Workspace))
    refused = create(h, start, end, status=409)['error']
    assert refused['code'] == CODE
    assert refused['message'] == f'“October rota” is archived and keeps {days}. Restore it first.'
    [row] = refused['details']['archived']
    assert (row['id'], row['workspace_id'], row['revision'], row['can_restore']) == (
        publication['publication_id'], archived['id'], archived['revision'], True)
    # The same answer before the press, and nothing was stored.
    assert kept(h, starts_on=start, ends_on=end) == [row]
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Workspace)) == before


def test_the_days_beside_an_archived_published_rota_are_free(rotas):
    h = rotas
    archive(h, published(h))
    for start, end in (('2026-10-01', '2026-10-04'), ('2026-10-11', '2026-10-18')):
        assert kept(h, starts_on=start, ends_on=end) == []
        w = create(h, start, end)['workspace']
        w = h.shift(w, f'{start}T08:00:00+02:00', f'{start}T12:00:00+02:00')['workspace']
        assert h.publish(w)['publication_id']


def test_an_archived_draft_keeps_no_days(rotas):
    h = rotas
    h.lifecycle(create(h, '2026-10-04', '2026-10-11')['workspace'], 'archive')
    assert kept(h, starts_on='2026-10-04', ends_on='2026-10-11') == []
    assert create(h, '2026-10-04', '2026-10-11')['workspace']['id']


def test_every_way_to_start_a_rota_from_the_archived_one_is_refused(rotas):
    h = rotas
    publication = published(h)
    pid = publication['publication_id']
    archive(h, publication)
    for start, end, extra in (
            ('2026-10-04', '2026-10-11', {'base_publication_id': pid}),
            ('2026-10-06', '2026-10-18', {'replaces_publication_id': pid}),
            ('2026-10-04', '2026-10-11', {'visibility': 'private', 'purpose': 'sandbox'})):
        assert create(h, start, end, status=409, **extra)['error']['code'] == CODE
    assert h.command('coordinator', 'publication.changes.prepare', {'reason': 'Change the published rota'}, target=pid,
                     status=409)['error']['code'] == CODE


@pytest.mark.parametrize('step', ['submit', 'approve', 'publish'])
def test_a_draft_made_before_the_archive_is_refused_at_its_next_step_until_the_rota_is_restored(rotas, step):
    h = rotas
    publication = published(h)
    w = draft_beside(h)
    for action, role in (('submit', 'coordinator'), ('approve', 'approver')):
        if action == step:
            break
        w = h.lifecycle(w, action, role)['workspace']
    archived = archive(h, publication)
    role = 'approver' if step == 'approve' else 'coordinator'
    refused = h.lifecycle(w, step, role, status=409)['error']
    assert refused['code'] == CODE
    way_out = 'Ask a coordinator to restore it first.' if step == 'approve' else 'Restore it first.'
    assert refused['message'] == '“October rota” is archived and keeps 8–10 Oct 2026. ' + way_out
    [row] = refused['details']['archived']
    assert row['overlap'] == {'starts_on': '2026-10-08', 'ends_on': '2026-10-11'}
    assert h.detail(w)['workspace']['status'] == w['status']  # nothing moved

    h.lifecycle(archived, 'restore')
    assert kept(h, workspace_id=w['id']) == []
    if step == 'submit':
        assert h.lifecycle(w, step)['workspace']['status'] == 'submitted'
    if step == 'publish':  # as before the archive: the planner chooses how it fits beside the published rota
        assert h.lifecycle(w, step, status=409)['error']['code'] == 'OVERLAPPING_PUBLICATION'


def test_a_reviewer_can_still_return_a_rota_for_archived_days(rotas):
    h = rotas
    publication = published(h)
    w = h.lifecycle(draft_beside(h), 'submit')['workspace']
    archive(h, publication)
    assert h.lifecycle(w, 'reopen', 'approver')['workspace']['status'] == 'draft'


def test_restored_the_days_are_planned_anew_by_replacing_from_a_date(rotas):
    h = rotas
    publication = published(h)
    pid = publication['publication_id']
    archived = archive(h, publication)
    again = {'replaces_publication_id': pid}
    assert create(h, '2026-10-06', '2026-10-15', status=409, **again)['error']['code'] == CODE
    h.lifecycle(archived, 'restore')
    done = published(h, 'New plan', '2026-10-06', '2026-10-15', **again)
    assert done['replaced'] == {'publication_id': pid, 'effective_until': '2026-10-06'}


def test_a_partly_replaced_rota_keeps_only_its_own_days(rotas):
    h = rotas
    first = published(h)
    second = published(h, 'Second half', '2026-10-08', '2026-10-15', replaces_publication_id=first['publication_id'])
    archive(h, first)
    # Its last days belong to the rota that replaced it.
    assert [(r['name'], r['overlap']['ends_on']) for r in kept(h, starts_on='2026-10-04', ends_on='2026-10-15')] == [
        ('October rota', '2026-10-08')]
    assert kept(h, starts_on='2026-10-08', ends_on='2026-10-15') == []
    archive(h, second)
    refused = create(h, '2026-10-04', '2026-10-15', status=409)['error']
    assert refused['message'] == ('“October rota” is archived and keeps 4–7 Oct 2026; “Second half” is archived and keeps '
                                  '8–14 Oct 2026. Restore them first.')


def test_the_refusal_says_who_may_restore(h):
    archive(h, published(h))
    query = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    assert {role: (kept(h, role, **query)[0]['can_restore'], kept(h, role, **query)[0]['ask'])
            for role in ('coordinator', 'approver', 'auditor')} == {
        'coordinator': (True, 'coordinator'), 'approver': (False, 'coordinator'), 'auditor': (False, 'coordinator')}


def test_a_draft_on_archived_days_is_marked_in_the_list_and_on_home(h):
    publication = published(h)
    w = draft_beside(h)

    def marks():
        row = next(r for r in h.get('coordinator', '/api/workspaces')['workspaces'] if r['id'] == w['id'])
        home = [i['count'] for i in h.get('coordinator', '/api/home')['attention'] if i['key'] == 'overlap']
        return row['overlap'], home
    pid = publication['publication_id']
    assert marks() == ({'drafts': [], 'publications': [pid]}, [1])
    archived = archive(h, publication)
    assert marks() == ({'drafts': [], 'publications': [], 'archived': [pid]}, [1])
    h.lifecycle(archived, 'restore')
    assert marks() == ({'drafts': [], 'publications': [pid]}, [1])

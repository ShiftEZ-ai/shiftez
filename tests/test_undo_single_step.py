"""Undo follows the active edit history and stops when its earliest edit has been undone."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services.planning import edit_availability
from packages.contracts import schemas as s

REASON = 'Independent test review decision'
BOTH_DBS = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def test_undo_walks_back_available_edits_then_refuses(h):
    created = h.shift(h.workspace()); w = created['workspace']; sid = created['shift_id']
    locked = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [sid], 'action': 'lock', 'reason': REASON}, revision=w['revision'])
    assert locked['workspace']['can_undo'] is True
    assert h.detail(w)['workspace']['can_undo'] is True
    undone = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], locked['workspace']['revision'])
    assert undone['workspace']['can_undo'] is True
    detail = h.detail(w)
    assert detail['workspace']['can_undo'] is True
    assert not detail['shifts'][0]['locked']
    assert detail['shifts'][0]['lineage_id'] is None
    older = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], undone['workspace']['revision'])
    assert older['workspace']['can_undo'] is False
    assert h.get('coordinator', f"/api/workspaces/{w['id']}?view=compact")['workspace']['can_undo'] is False
    again = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], older['workspace']['revision'], status=409)
    assert again['error']['code'] == 'NO_UNDO'
    assert again['error']['message'] == 'Nothing left to undo'
    assert h.detail(w)['shifts'] == []


def test_the_undo_description_names_the_target_and_a_stale_target_cannot_undo_another_edit(h):
    first = h.shift(h.workspace(), people=[], role='admin')['workspace']
    edit = first['undo_edit']
    assert edit['own'] and edit['id'] == first['undo_change_id']
    assert edit['label'] == 'added a session'
    assert datetime.fromisoformat(edit['at']).utcoffset() is not None
    path = f"/api/workspaces/{first['id']}"
    other = h.get('coordinator', path)['workspace']['undo_edit']
    assert other == {**edit, 'own': False, 'author': other['author']}
    assert other['author']
    for view in ('compact', 'schedule'):
        assert h.get('coordinator', f'{path}?view={view}')['workspace']['undo_edit'] == other
    assert h.get('approver', path)['workspace']['undo_edit'] is None

    second = h.shift(first, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    refused = h.command('coordinator', 'workspace.undo', {'reason': REASON, 'undo_of': edit['id']},
                        first['id'], second['revision'], status=409)
    assert refused['error']['code'] == 'STALE_UNDO'
    assert len(h.detail(first)['shifts']) == 2
    undone = h.command('coordinator', 'workspace.undo', {'reason': REASON, 'undo_of': second['undo_edit']['id']},
                       first['id'], second['revision'])['workspace']
    assert undone['can_undo'] and undone['undo_edit'] is None
    assert h.detail(first)['workspace']['undo_edit'] == {**other, 'revision': undone['revision']}


def test_jobs_share_undo_only_for_the_requested_revision_and_reader(h, monkeypatch):
    from apps.api.services import people

    w = h.shift(h.workspace(), people=[], role='admin')['workspace']
    path = '/api/jobs?workspace_id=' + w['id']
    projected = path + '&undo_revision=' + str(w['revision'])
    own = h.client('admin').get(projected)
    assert own.status_code == 200
    assert own.json()['workspace'] == {k: w[k] for k in ('id', 'revision', 'content_revision', 'can_undo', 'undo_edit')}
    assert own.json()['workspace']['undo_edit']['own']
    tag = {'If-None-Match': own.headers['etag']}
    assert h.client('admin').get(projected, headers=tag).status_code == 304
    plain = h.client('admin').get(path, headers=tag)
    assert plain.status_code == 200 and 'workspace' not in plain.json()
    for role in ('approver', 'operator'):
        assert 'workspace' not in h.get(role, path)
        assert h.client(role).get(projected, headers=tag).status_code == 403
    other = h.client('coordinator').get(projected, headers=tag)
    assert other.status_code == 200 and other.headers['etag'] != own.headers['etag']
    target = other.json()['workspace']['undo_edit']
    assert target == h.detail(w)['workspace']['undo_edit']
    assert not target['own'] and target['author']
    # Losing visibility must invalidate a conditional reply even without a draft or jobs change.
    with monkeypatch.context() as masked:
        masked.setattr(people, 'visible_identity_names', lambda db, actor, ids: {})
        hidden = h.client('coordinator').get(projected, headers={'If-None-Match': other.headers['etag']})
        assert hidden.status_code == 200
        assert hidden.json()['workspace']['undo_edit'] == {**target, 'author': None}
    assert 'workspace' not in h.get('coordinator', '/api/jobs')
    h.get('coordinator', '/api/jobs?undo_revision=1', status=422)
    second = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    stale = h.client('admin').get(projected, headers=tag)
    assert stale.status_code == 200 and 'workspace' not in stale.json()
    current = h.get('coordinator', path + '&undo_revision=' + str(second['revision']))
    assert current['workspace']['undo_edit'] == second['undo_edit']


def test_jobs_check_draft_access_before_an_undo_validator(h):
    from .governance_support import identity, second_department
    from .test_planning_groups_drafts import private

    identity(h, 'outside_planner', ['coordinator'], department=second_department(h))
    w = h.shift(private(h), people=[])['workspace']
    path = '/api/jobs?workspace_id=' + w['id']
    query = path + '&undo_revision=' + str(w['revision'])
    owner = h.client('coordinator').get(query)
    assert owner.status_code == 200 and owner.json()['workspace']['undo_edit']['own']
    tag = {'If-None-Match': owner.headers['etag']}
    assert h.client('admin').get(query, headers=tag).status_code == 404
    shared = h.command('coordinator', 'workspace.share', {'reason': REASON}, w['id'], w['revision'])['workspace']
    query = path + '&undo_revision=' + str(shared['revision'])
    tag = {'If-None-Match': h.client('coordinator').get(query).headers['etag']}
    assert 'workspace' not in h.get('admin', path)
    assert h.client('admin').get(query, headers=tag).status_code == 403
    assert h.client('outside_planner').get(query, headers=tag).status_code == 404


def test_undo_stops_at_a_reopened_review_boundary(h):
    created = h.shift(h.workspace())
    w, sid = created['workspace'], created['shift_id']
    submitted = h.lifecycle(w, 'submit')['workspace']
    reopened = h.lifecycle(submitted, 'reopen')['workspace']
    locked = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [sid],
        'action': 'lock', 'reason': REASON}, revision=reopened['revision'])
    undone = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], locked['workspace']['revision'])
    assert undone['workspace']['can_undo'] is False
    assert not h.detail(w)['shifts'][0]['locked']


def test_undo_can_clear_acknowledgements_without_crossing_the_review_boundary(h):
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': 'duties', 'comparison': 'minimum', 'amount': 3}, {'person_id': h.seed['people'][0]})
    w = h.shift(h.workspace())['workspace']
    cause, = [c for c in h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")['causes'] if c['acknowledgeable']]
    submitted = h.command('coordinator', 'workspace.submit', {
        'reason': REASON, 'acknowledgements': [{'cause_id': cause['id'], 'reason': REASON}],
    }, w['id'], w['revision'])['workspace']
    reopened = h.lifecycle(submitted, 'reopen')['workspace']
    assert h.detail(reopened)['workspace']['can_undo'] is True

    undone = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], reopened['revision'])['workspace']
    assert undone['accepted_issues'] == []
    assert undone['can_undo'] is False
    refused = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], undone['revision'], status=409)
    assert refused['error']['code'] == 'NO_UNDO'
    assert len(h.detail(w)['shifts']) == 1


@BOTH_DBS
def test_edit_availability_mirrors_sandbox_and_group_edit_access(h):
    from .governance_support import identity, second_department
    from .test_planning_groups_drafts import group, integrated, private

    other_dept = second_department(h)
    # 1. Shared sandbox: another coordinator can read it, must not learn its Undo/Redo history, and cannot undo it.
    sandbox = h.shift(private(h, role='coordinator'), people=[], role='coordinator')['workspace']
    sandbox = h.command('coordinator', 'workspace.share', {'reason': REASON}, sandbox['id'], sandbox['revision'])['workspace']
    sandbox_path = f"/api/workspaces/{sandbox['id']}"
    for suffix in ('', '?view=compact', '?view=schedule'):
        owner_read = h.get('coordinator', sandbox_path + suffix)
        assert owner_read['workspace']['can_undo'] is True
        owner_edit = s.UndoEdit.model_validate(owner_read['workspace']['undo_edit'])
        assert owner_edit.own is True and owner_edit.revision == sandbox['revision']
        viewer_read = h.get('admin', sandbox_path + suffix)
        assert viewer_read['workspace']['can_undo'] is False
        assert viewer_read['workspace']['undo_edit'] is None
        assert viewer_read['can_redo'] is False
    assert h.get('admin', f"/api/jobs?workspace_id={sandbox['id']}&undo_revision={sandbox['revision']}", status=403)['error']['code'] == 'DRAFT_OWNER_ONLY'
    assert h.command('admin', 'workspace.undo', {'reason': REASON}, sandbox['id'], sandbox['revision'], status=403)['error']['code'] == 'DRAFT_OWNER_ONLY'

    # 2. Private sandbox: denied readers get no Undo/Redo history even at the service boundary.
    secret = h.shift(private(h, role='coordinator'), people=[], role='coordinator')['workspace']
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, secret['id'])
        admin_actor = Actor(h.seed['identities']['admin'], h.seed['department_id'], h.seed['organisation_id'],
                            'Fictional admin', frozenset({'admin', 'coordinator'}), None, 'test-session')
        outside_actor = Actor(h.seed['identities']['separate-admin'], other_dept, h.seed['organisation_id'],
                              'Fictional separate-admin', frozenset({'admin', 'coordinator'}), None, 'test-session')
        assert edit_availability(db, admin_actor, ws) == ({'can_undo': False, 'undo_edit': None}, False)
        assert edit_availability(db, outside_actor, ws) == ({'can_undo': False, 'undo_edit': None}, False)

    # 3. Integrated rota: only the Rota Coordinator and active in-period group editors learn Undo availability.
    unscoped_id = identity(h, 'unscoped_planner', ['coordinator'])
    inactive_id = identity(h, 'inactive_group_planner', ['coordinator'])
    expired_id = identity(h, 'expired_group_planner', ['coordinator'])
    assert unscoped_id and inactive_id and expired_id
    rota, _, active_group = integrated(h, people=[], owner='coordinator')
    group(h, people=[h.seed['people'][1]], owner='inactive_group_planner', name='Inactive group', active=False)
    group(h, people=[h.seed['people'][2]], owner='expired_group_planner', name='Earlier group',
          starts_on='2026-09-01', ends_on='2026-10-01', active=True)
    rota_path = f"/api/workspaces/{rota['id']}"
    jobs_path = f"/api/jobs?workspace_id={rota['id']}&undo_revision={rota['revision']}"
    for denied_role in ('unscoped_planner', 'inactive_group_planner', 'expired_group_planner'):
        for suffix in ('', '?view=compact', '?view=schedule'):
            read = h.get(denied_role, rota_path + suffix)
            assert read['workspace']['can_undo'] is False
            assert read['workspace']['undo_edit'] is None
            assert read['can_redo'] is False
        jobs_read = h.get(denied_role, jobs_path)
        assert jobs_read['workspace']['can_undo'] is False
        assert jobs_read['workspace']['undo_edit'] is None
        assert h.command(denied_role, 'workspace.undo', {'reason': REASON}, rota['id'], rota['revision'],
                         status=403)['error']['code'] == 'GROUP_EDIT_AUTHORITY'

    for allowed_role in ('admin', 'coordinator'):
        read = h.get(allowed_role, rota_path)
        assert read['workspace']['can_undo'] is True
        s.UndoEdit.model_validate(read['workspace']['undo_edit'])
    coord_detail = h.client('coordinator').get(rota_path)
    coord_jobs = h.client('coordinator').get(jobs_path)
    assert coord_detail.status_code == 200 and coord_jobs.status_code == 200
    assert coord_jobs.json()['workspace']['can_undo'] is True

    # Removing coordinator from the active group drops Undo availability immediately, including conditional reads.
    h.command('admin', 'planning_group.update', {
        'definition': {**active_group['definition'], 'owner_identity_ids': [h.seed['identities']['admin']]},
        'reason': REASON,
    }, active_group['group_id'], active_group['revision'])
    after_detail = h.client('coordinator').get(rota_path, headers={'If-None-Match': coord_detail.headers['etag']})
    assert after_detail.status_code == 200
    assert after_detail.json()['workspace']['can_undo'] is False
    assert after_detail.json()['workspace']['undo_edit'] is None
    after_jobs = h.client('coordinator').get(jobs_path, headers={'If-None-Match': coord_jobs.headers['etag']})
    assert after_jobs.status_code == 200
    assert after_jobs.json()['workspace']['can_undo'] is False
    assert after_jobs.json()['workspace']['undo_edit'] is None


@BOTH_DBS
def test_masked_editor_undo_description_uses_null_author_across_reads(h):
    from .governance_support import identity

    editor_id = identity(h, 'masked_editor', ['coordinator'])
    saved = h.shift(h.workspace(), people=[], role='masked_editor')['workspace']
    path = f"/api/workspaces/{saved['id']}"
    jobs_path = f"/api/jobs?workspace_id={saved['id']}&undo_revision={saved['revision']}"
    before_detail = h.client('coordinator').get(path)
    before_jobs = h.client('coordinator').get(jobs_path)
    assert before_detail.status_code == 200 and before_jobs.status_code == 200
    visible = s.UndoEdit.model_validate(before_detail.json()['workspace']['undo_edit'])
    assert visible.own is False and visible.author == 'Fictional masked_editor'

    # An editor with no visible display name projects author=None across every Undo read and busts conditional ETags.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, editor_id).display_name = ''
        db.get(m.Department, h.seed['department_id']).revision += 1

    for suffix, headers in (('', {'If-None-Match': before_detail.headers['etag']}),
                            ('?view=compact', {}), ('?view=schedule', {})):
        reply = h.client('coordinator').get(path + suffix, headers=headers)
        assert reply.status_code == 200
        body = reply.json()['workspace']
        assert body['can_undo'] is True
        masked = s.UndoEdit.model_validate(body['undo_edit'])
        assert masked == visible.model_copy(update={'author': None})
    jobs_reply = h.client('coordinator').get(jobs_path, headers={'If-None-Match': before_jobs.headers['etag']})
    assert jobs_reply.status_code == 200
    assert jobs_reply.json()['workspace']['can_undo'] is True
    assert s.UndoEdit.model_validate(jobs_reply.json()['workspace']['undo_edit']) == visible.model_copy(update={'author': None})


@BOTH_DBS
def test_concurrent_colleague_edit_cannot_become_silent_undo_target(h):
    created = h.shift(h.workspace(), people=[], role='coordinator')['workspace']
    first_edit = s.UndoEdit.model_validate(created['undo_edit'])
    coord = h.client('coordinator')
    colleague = h.client('admin')

    undo_key, edit_key = str(uuid4()), str(uuid4())
    undo_body = {
        'kind': 'workspace.undo',
        'target_id': created['id'],
        'expected_revision': created['revision'],
        'payload': {'reason': REASON, 'undo_of': first_edit.id},
    }
    colleague_body = {
        'kind': 'shift.create',
        'expected_revision': created['revision'],
        'payload': {
            'workspace_id': created['id'],
            'assignment_type_id': h.seed['type'],
            'location_id': h.seed['locations'][0],
            'service_ids': [h.seed['services'][0]],
            'start': '2026-10-05T08:00:00+02:00',
            'end': '2026-10-05T12:00:00+02:00',
            'participants': [],
        },
    }
    gate = Barrier(2)

    def send(who):
        gate.wait()
        if who == 'undo':
            return coord.post('/api/commands', headers={'idempotency-key': undo_key}, json=undo_body)
        return colleague.post('/api/commands', headers={'idempotency-key': edit_key}, json=colleague_body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        undo_reply, edit_reply = list(pool.map(send, ('undo', 'edit')))

    assert sorted((undo_reply.status_code, edit_reply.status_code)) in ([200, 409], [200, 503]), (
        undo_reply.text, edit_reply.text)

    if edit_reply.status_code == 200:
        # Colleague committed first: coordinator's concurrent Undo must not silently undo the colleague's edit.
        assert h.get('coordinator', f'/api/commands/{undo_key}', status=404)['error']['code'] == 'RECEIPT_NOT_FOUND'
        if undo_reply.status_code == 503:
            assert undo_reply.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
            undo_reply = coord.post('/api/commands', headers={'idempotency-key': undo_key}, json=undo_body)
        assert undo_reply.status_code == 409 and undo_reply.json()['error']['code'] == 'STALE_REVISION'
        detail = h.detail(created)
        assert len(detail['shifts']) == 2
        assert detail['workspace']['revision'] == created['revision'] + 1
        latest = s.UndoEdit.model_validate(detail['workspace']['undo_edit'])
        assert latest.id != first_edit.id and latest.own is False
        # Even at the new revision, the stale undo_of target cannot undo the colleague's edit.
        stale = h.command('coordinator', 'workspace.undo', {'reason': REASON, 'undo_of': first_edit.id},
                          created['id'], detail['workspace']['revision'], status=409)
        assert stale['error']['code'] == 'STALE_UNDO'
        assert len(h.detail(created)['shifts']) == 2
    else:
        # Coordinator's Undo committed first: it undid only its own edit and the colleague's edit was rejected.
        assert undo_reply.status_code == 200
        assert h.get('admin', f'/api/commands/{edit_key}', status=404)['error']['code'] == 'RECEIPT_NOT_FOUND'
        if edit_reply.status_code == 503:
            assert edit_reply.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
            edit_reply = colleague.post('/api/commands', headers={'idempotency-key': edit_key}, json=colleague_body)
        assert edit_reply.status_code == 409 and edit_reply.json()['error']['code'] == 'STALE_REVISION'
        detail = h.detail(created)
        assert detail['shifts'] == []
        assert detail['workspace']['can_undo'] is False
        assert detail['workspace']['undo_edit'] is None

    # Deterministically verify the colleague-won half regardless of which thread won the race above,
    # both with and without undo_of.
    base = h.shift(h.workspace('Colleague-ahead fixture'), people=[], role='coordinator')['workspace']
    base_edit = s.UndoEdit.model_validate(base['undo_edit'])
    ahead = h.shift(base, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[], role='admin')['workspace']
    for payload in ({'reason': REASON}, {'reason': REASON, 'undo_of': base_edit.id}):
        refused = h.command('coordinator', 'workspace.undo', payload, base['id'], base['revision'], status=409)
        assert refused['error']['code'] == 'STALE_REVISION'
    stale = h.command('coordinator', 'workspace.undo', {'reason': REASON, 'undo_of': base_edit.id},
                      base['id'], ahead['revision'], status=409)
    assert stale['error']['code'] == 'STALE_UNDO'
    assert len(h.detail(base)['shifts']) == 2

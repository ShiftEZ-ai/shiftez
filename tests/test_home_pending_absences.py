"""Home follows the staged absence through successive review workspaces."""
from dataclasses import replace

import pytest

from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services import home as home_service
from apps.api.services.home import home

from .governance_support import identity, second_department
from .test_be16_published import send
from .test_published_changes import change, issued, leave_display


def attention(h, role='coordinator'):
    items = h.get(role, '/api/home')['attention']
    assert 'Private explanation' not in str(items)
    return [item for item in items if 'absence_days' in item or item['key'] == 'absence_pending']


def withdraw(h, pub):
    pending = h.get('coordinator', f'/api/publications/{pub}/pending-changes')
    return h.command('coordinator', 'publication.changes.withdraw', {'reason': 'Take back for changes'},
                     target=pub, revision=pending['workspace']['revision'])


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_absence_follows_the_actionable_home_row_until_publication(request, backend):
    h = request.getfixturevalue(backend)
    second_department(h)
    identity(h, 'both', ['coordinator', 'approver'])
    identity(h, 'lead', ['programme_lead'])
    pub, shifts = issued(h)
    leave_display(h, 'none')
    result = change(h, pub, shifts[0], absence_reason='Private explanation')
    pending = {'key': 'absence_pending', 'count': 1, 'sample': [
        {'day': '2026-10-04', 'shift_id': shifts[0]['id'], 'status': 'draft'}]}
    assert attention(h) == [pending]
    for role in ('approver', 'staff', 'auditor', 'lead', 'separate-admin'):
        assert attention(h, role) == []

    sent = send(h, pub, result)['workspace']
    pending['sample'][0]['status'] = 'submitted'
    assert attention(h) == [pending]
    for role in ('approver', 'both'):
        review, = attention(h, role)
        assert review['key'] == 'reviews' and review['rota_id'] == sent['id']
        assert review['absence_days'] == ['2026-10-04']
        assert review['amendment'] == {'changes': 1, 'reasons': []}
    for role in ('staff', 'auditor', 'lead', 'separate-admin'):
        assert attention(h, role) == []

    h.lifecycle(sent, 'reopen', 'approver')
    returned, = attention(h)
    assert returned['key'] == 'returned' and returned['absence_days'] == ['2026-10-04']
    assert not attention(h, 'approver')
    result = withdraw(h, pub)
    pending['sample'][0]['status'] = 'draft'
    assert attention(h) == [pending]
    again = send(h, pub, result)['workspace']
    approved = h.lifecycle(again, 'approve', 'approver')['workspace']
    for role in ('coordinator', 'approver'):
        ready, = attention(h, role)
        assert ready['key'] == 'to_publish' and ready['absence_days'] == ['2026-10-04']
    h.lifecycle(approved, 'publish')
    assert not attention(h) and not attention(h, 'approver')


def test_upgrade_rebuilds_a_v28_home_stored_without_pending_absences(h, monkeypatch):
    pub, shifts = issued(h)
    change(h, pub, shifts[0], absence_reason='sick')
    build = home_service._home_uncached

    def before_pending_absences(*args, **kwargs):
        value = build(*args, **kwargs)
        return {**value, 'attention': [{k: v for k, v in item.items() if k != 'absence_days'}
                                       for item in value['attention'] if item['key'] != 'absence_pending']}

    with monkeypatch.context() as v28:
        v28.setattr(home_service, '_HOME_PROJECTION_VERSION', 28)
        with v28.context() as older_build:
            older_build.setattr(home_service, '_home_uncached', before_pending_absences)
            assert attention(h) == []
        assert attention(h) == []  # The stored v28 Home is served even to the current builder.

    row, = attention(h)
    assert row == {'key': 'absence_pending', 'count': 1, 'sample': [
        {'day': '2026-10-04', 'shift_id': shifts[0]['id'], 'status': 'draft'}]}


def test_mark_absent_excludes_handover_undo_and_non_actionable_reviews(h):
    pub, shifts = issued(h)
    change(h, pub, shifts[0])
    assert attention(h) == []
    marked = change(h, pub, shifts[1], kind='absence', person_id=None)
    # The duty, not the rota start, must fall inside Home's configured half-open window.
    token = h.client('coordinator').cookies['rota_session']
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, token, settings=h.settings)
        short = home(db, actor, settings=replace(h.settings, workspace_read_max_days=2))
        assert 'absence_pending' not in {item['key'] for item in short['attention']}
    row, = attention(h)
    assert row['sample'] == [{'day': '2026-10-05', 'shift_id': shifts[1]['id'], 'status': 'draft'}]
    h.command('coordinator', 'publication.change.undo', {'reason': 'Duty restored', 'change_id': marked['change']['id']},
              target=pub, revision=marked['workspace']['revision'])
    assert not attention(h)
    sent = send(h, pub, change(h, pub, shifts[1], absence_reason='sick'))['workspace']
    review, = attention(h, 'approver')
    assert review['amendment'] == {'changes': 2, 'reasons': ['sick']}
    assert review['absence_days'] == ['2026-10-05']
    h.policy({'kind': 'max_hours', 'hours': 100, 'window': 'week'})
    stale, = attention(h)
    assert stale['key'] == 'resubmit' and stale['rota_id'] == sent['id']
    assert stale['absence_days'] == ['2026-10-05']
    assert not attention(h, 'approver')


def test_archived_candidate_leaves_an_unsent_absence_until_restored_resent_or_undone(h):
    pub, shifts = issued(h)
    result = change(h, pub, shifts[0], absence_reason='sick')
    draft, = attention(h)
    sent = send(h, pub, result)['workspace']
    assert attention(h, 'approver')[0]['rota_id'] == sent['id']
    archived = h.lifecycle(sent, 'archive')['workspace']
    assert attention(h) == [draft]
    assert attention(h, 'approver') == []

    restored = h.lifecycle(archived, 'restore')['workspace']
    assert attention(h, 'approver')[0]['rota_id'] == sent['id']
    assert attention(h)[0]['sample'][0]['status'] == 'submitted'
    h.lifecycle(restored, 'archive')
    pending = h.get('coordinator', f'/api/publications/{pub}/pending-changes')
    resent = send(h, pub, pending)['workspace']
    assert resent['id'] != sent['id']
    assert attention(h, 'approver')[0]['rota_id'] == resent['id']
    h.lifecycle(resent, 'archive')
    assert attention(h) == [draft]
    pending = h.get('coordinator', f'/api/publications/{pub}/pending-changes')
    h.command('coordinator', 'publication.change.undo', {'reason': 'Restored duty', 'change_id': result['change']['id']},
              target=pub, revision=pending['workspace']['revision'])
    assert attention(h) == attention(h, 'approver') == []

"""Reviewed cover stages the same draft evidence and uses the same review gates as individual edits."""
import json
from unittest.mock import patch

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import planning, published_changes as changes
from apps.api.snapshots import project_series_shifts, workspace_shifts
from packages.contracts.schemas import PublicationChangeInput
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity, other_department_person
from .test_added_person_has_own_role import own_places
from .test_item6_capacity_slot_absence_closure import close
from .test_overtime_extra_cover import extra_type
from .test_published_change_single_edit_perf import _seed_published_rota
from .test_published_changes import issued
from .test_published_pairing import assignment, handing, paired_publication
from .test_published_replace_hands_over import booked, colleague, published
from .test_reason_stays_with_its_person import SECOND, send
from .test_timeline_data import actor_for
from .unit_seed import SqliteScenarioPool, fast_publish, fast_shift, fast_workspace, restore_scenario

PRIVATE = 'Synthetic private workbook note'
both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


@pytest.fixture(scope='module')
def cover_pool(tmp_path_factory, database_template):
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('reviewed-cover'), *database_template)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(name='h')
def harness(request, cover_pool):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        return request.getfixturevalue('pg')
    return cover_pool.prepare_test()


def cover(shift, person=None, kind='replace', **options):
    return PublicationChangeInput(kind=kind, shift_id=shift['id'], person_id=person, reason=PRIVATE,
        assignment_id=None if kind == 'add' else shift['participants'][0]['id'], **options)


def stage(h, pub, values, revision=None, role='coordinator'):
    with transaction(h.app.state.engine, write=True) as db:
        return changes.stage_cover_batch(db, actor_for(h, db, role), pub, values, expected_revision=revision)


def _with_closed_session(h):
    w = fast_shift(h, fast_workspace(h))['workspace']
    w = fast_shift(h, w, *SECOND, people=[h.seed['people'][1]])['workspace']
    close(h, h.detail(w)['shifts'][1], h.seed['people'][1])
    pub = fast_publish(h, h.detail(w)['workspace'])['publication_id']
    return pub, h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts']


@pytest.mark.parametrize('path', ['single', 'batch', 'prepared'])
def test_recorded_closure_on_another_session_does_not_block_cover(h, path):
    pub, (first, closed) = restore_scenario(h, 'closed', _with_closed_session)
    assert closed['closed']
    proposal = cover(first, h.seed['people'][2], absence_reason='')
    if path == 'single':
        result = h.command('coordinator', 'publication.change', proposal.model_dump(mode='json'), target=pub)
    else:
        revision = None
        if path == 'prepared':
            ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Review cover'}, target=pub)
            revision = ready['workspace']['revision']
        result = stage(h, pub, [proposal], revision)
    assert not result['stopping']
    edit, = result['change_diff']['sessions']
    assert edit['before']['id'] == first['id']
    assert h.snapshot(result['workspace'])['shifts'][1]['closed']


@pytest.mark.parametrize('edit', ['closure', 'lock'])
def test_real_change_elsewhere_in_empty_prepared_list_blocks_batch(h, edit):
    pub, (first, _) = issued(h)
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Review cover'}, target=pub)
    other = ready['shifts'][1]
    workspace = ready['workspace']
    if edit == 'closure':
        close(h, other, h.seed['people'][1])
    else:
        # Simulate an inconsistent copy even with a matching list revision.
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Shift, other['id']).locked = True
    with pytest.raises(Problem) as exc:
        stage(h, pub, [cover(first, h.seed['people'][2], absence_reason='')], workspace['revision'])
    assert exc.value.code == 'CHANGE_SESSION_AMBIGUOUS'
    assert not h.get('coordinator', f'/api/publications/{pub}/pending-changes')['changes']


def _mixed_overtime(h):
    leaving, staying, _ = sorted(h.seed['people'])
    extra = colleague(h, 'Synthetic extra')
    typ = extra_type(h, requirements=[{'minimum': 1}])
    pub, shift = published(h, typ['id'], booked(leaving, overtime=True), booked(staying))
    return pub, shift, extra


@pytest.mark.parametrize('batch', [False, True])
def test_add_after_replace_keeps_the_same_overtime_and_stored_states(h, batch, monkeypatch):
    pub, shift, extra = restore_scenario(h, 'mixed', _mixed_overtime)
    _, staying, coming = sorted(h.seed['people'])
    values = [cover(shift, coming, absence_reason=''), cover(shift, extra, 'add')]
    if batch:
        def project(db, *args, **kwargs):
            db.flush()
            return project_series_shifts(db, *args, **kwargs)

        monkeypatch.setattr(changes, 'project_series_shifts', project)
        stage(h, pub, values)
    else:
        revision = None
        for value in values:
            result = h.command('coordinator', 'publication.change', value.model_dump(mode='json'), target=pub, revision=revision)
            revision = result['workspace']['revision']
    with transaction(h.app.state.engine) as db:
        row = changes.change_list(db, pub)
        replaced, added = row.changes
        saved, = workspace_shifts(db, row.workspace_id)
        assert saved['revision'] == replaced['before'][0]['revision'] + (1 if batch else 2)
        assert [(p['person_id'], p['overtime']) for p in saved['participants']] == sorted([
            (staying, False), (coming, True), (extra, False)])
        assert replaced['after'] == added['before']
        assert added['after'] == [saved]


@both
def test_mixed_cover_needs_independent_approval_and_only_then_records_absences(h):
    pub, shifts = issued(h)
    identity(h, 'cover_editor', ['coordinator', 'approver'])
    first, second = shifts
    original, absent, replacement = h.seed['people']
    result = stage(h, pub, [cover(first, replacement, absence_reason=''),
                            cover(second, kind='absence', absence_reason='sick'),
                            cover(second, original, 'add')], role='cover_editor')
    one, two, three = result['changes']
    assert [c['kind'] for c in result['changes']] == ['replace', 'absence', 'add']
    assert all(c['status'] == 'draft' for c in result['changes'])
    assert not one['records_absence']
    assert two['sessions'][0]['after_person_ids'] == three['sessions'][0]['before_person_ids'] == []
    assert three['sessions'][0]['after_person_ids'] == [original]
    assert result['validation']['scope'] == 'published_changes' and not result['stopping']
    assert len(result['change_diff']['sessions']) == 2
    assert h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts'] == shifts
    with transaction(h.app.state.engine) as db:
        row = changes.change_list(db, pub)
        workspace = db.get(m.Workspace, row.workspace_id)
        assert workspace.status == 'draft' and workspace.revision == 2 and row.revision == 2
        assert [a['person_id'] for a in changes.staged_availability(db, workspace)] == [absent]
        assert not db.scalar(select(m.Availability.id).where(m.Availability.kind == 'actual_absence'))
        history, = db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.object_id == row.id))
        edit, = db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace.id))
        assert edit.actor_id == h.seed['identities']['cover_editor'] == history.actor_id
        assert PRIVATE not in json.dumps([row.changes, history.snapshot, history.reason, edit.reason])
        assert [c['id'] for c in history.snapshot['changes']] == [one['id'], two['id'], three['id']]

    partial = h.command('coordinator', 'publication.changes.submit', {
        'reason': 'Try sending only the absence', 'change_ids': [two['id']], 'urgency': 'urgent'},
        target=pub, revision=result['workspace']['revision'], status=409)
    assert partial['error']['code'] == 'CHANGE_HAS_DEPENDENTS'
    sent = send(h, pub, result)
    assert all(c['status'] == 'submitted' for c in sent['changes'])
    assert h.lifecycle(sent['workspace'], 'approve', 'cover_editor', status=403)['error']['code'] == 'SELF_APPROVAL'
    approved = h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.Availability.id).where(m.Availability.kind == 'actual_absence'))
    final = h.lifecycle(approved, 'publish')
    with transaction(h.app.state.engine) as db:
        absence, = db.scalars(select(m.Availability).where(m.Availability.kind == 'actual_absence'))
        assert (absence.person_id, absence.private_reason, aware(absence.start)) == (absent, 'sick', aware(second['start']))
        assert db.get(m.Publication, final['publication_id']).current
    with pytest.raises(Problem) as exc:
        stage(h, pub, [cover(first, replacement, absence_reason='')])
    assert exc.value.code == 'SUPERSEDED_BASE'


def test_later_invalid_assignment_and_combined_safety_failure_leave_no_trace(h):
    pub, (first, second) = issued(h)
    replacement = h.seed['people'][2]
    good = cover(first, replacement, absence_reason='')
    bad = cover(second, replacement, absence_reason='').model_copy(update={'assignment_id': m.uid()})
    with transaction(h.app.state.engine, write=True) as db:
        actor = actor_for(h, db)
        with pytest.raises(Problem) as exc:
            changes.stage_cover_batch(db, actor, pub, [good, bad], expected_revision=None)
        assert exc.value.code == 'NOT_FOUND'
        assert changes.change_list(db, pub) is None
        assert not db.scalar(select(m.Workspace.id).where(m.Workspace.base_publication_id == pub))

    # The two duties are 20 hours apart. Each replacement alone is safe.
    rule = h.policy({'kind': 'min_rest', 'hours': 24}, {})
    later = cover(second, replacement, absence_reason='other')
    for value in (good, later):
        with transaction(h.app.state.engine, write=True) as db:
            trial = db.begin_nested()
            result = changes.stage_cover_batch(db, actor_for(h, db), pub, [value], expected_revision=None)
            assert result['validation']['valid']
            trial.rollback()
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(Problem) as exc:
            changes.stage_cover_batch(db, actor_for(h, db), pub, [good, later], expected_revision=None)
        assert exc.value.code == 'VALIDATION_FAILED'
        assert any(f['code'] == 'MIN_REST' and f['rule_id'] == rule['id'] for f in exc.value.details['findings'])
        assert changes.change_list(db, pub) is None
        assert not db.scalar(select(m.Workspace.id).where(m.Workspace.base_publication_id == pub))
        assert not db.scalar(select(m.DefinitionHistory.id).where(m.DefinitionHistory.kind == 'publication_change_lists'))


def test_undo_same_duty_in_reverse_order_without_losing_other_cover(h):
    pub, (first, second) = issued(h)
    old, extra, replacement = h.seed['people']
    staged = stage(h, pub, [cover(first, replacement, absence_reason='other'), cover(first, extra, 'add'),
                            cover(second, replacement, absence_reason='')])
    one, two, three = staged['changes']
    assert one['records_absence'] and not three['records_absence']
    assert one['sessions'][0]['after_person_ids'] == two['sessions'][0]['before_person_ids'] == [replacement]

    def undo(change, previous, status=200):
        return h.command('coordinator', 'publication.change.undo', {'change_id': change['id'], 'reason': 'Restore duty'},
                         target=pub, revision=previous['workspace']['revision'], status=status)

    assert undo(one, staged, 409)['error']['code'] == 'CHANGE_HAS_DEPENDENTS'
    partial = undo(two, staged)
    assert [[p['person_id'] for p in sh['participants']] for sh in h.detail(partial['workspace'])['shifts']] == [
        [replacement], [replacement]]
    left = undo(one, partial)
    assert [[p['person_id'] for p in sh['participants']] for sh in h.detail(left['workspace'])['shifts']] == [
        [old], [replacement]]
    assert [c['status'] for c in left['changes']] == ['withdrawn', 'withdrawn', 'draft']
    with transaction(h.app.state.engine) as db:
        assert not changes.staged_availability(db, db.get(m.Workspace, left['workspace']['id']))


def test_explicit_choice_scope_conflicts_and_leave_blockers(h):
    pub, (first, second) = issued(h)
    person = h.seed['people'][2]
    proposal = cover(first, person, absence_reason='')
    outside = other_department_person(h)
    for values, error in (
        ([], 'CHANGE_SELECTION'),
        ([cover(first, person)], 'ABSENCE_DECISION_REQUIRED'),
        ([cover(first, kind='absence', absence_reason='')], 'ABSENCE_DECISION_REQUIRED'),
        ([cover(first, person, absence_reason=PRIVATE)], 'ABSENCE_DECISION_REQUIRED'),
        ([cover(first, person, 'add', absence_reason='other')], 'INVALID_CHANGE'),
        ([proposal, cover(first, kind='absence', absence_reason='other')], 'INVALID_CHANGE'),
        ([proposal, cover(first, person, 'add')], 'DUPLICATE_PARTICIPATION'),
        ([proposal, cover(first, first['participants'][0]['person_id'], 'add')], 'INVALID_CHANGE'),
        ([proposal, cover(second, outside, 'add')], 'NOT_FOUND'),
    ):
        with pytest.raises(Problem) as exc:
            stage(h, pub, values)
        assert exc.value.code == error
    with pytest.raises(Problem) as exc:
        stage(h, pub, [proposal], role='staff')
    assert exc.value.code == 'FORBIDDEN'
    h.command('coordinator', 'availability.record', {'person_id': person, 'start': second['start'],
        'end': second['end'], 'kind': 'actual_absence', 'private_reason': PRIVATE})
    with pytest.raises(Problem) as exc:
        stage(h, pub, [proposal, cover(second, person, 'add')])
    assert exc.value.code == 'PERSON_UNAVAILABLE'
    assert PRIVATE not in json.dumps(exc.value.details)
    assert h.get('coordinator', f'/api/publications/{pub}/pending-changes')['workspace'] is None


def test_a_foreign_coordinator_cannot_stage_here_or_supply_a_replacement(h):
    from types import SimpleNamespace
    from .test_organisation_isolation import second_organisation

    pub, (first, second) = issued(h)
    good = cover(first, h.seed['people'][2], absence_reason='')
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        foreign = actor_for(SimpleNamespace(seed=other), db, 'b_coordinator')
        outsider = cover(second, other['people'][0], 'add')
        for actor, values in ((foreign, [good]), (actor_for(h, db), [good, outsider])):
            with pytest.raises(Problem) as exc:
                changes.stage_cover_batch(db, actor, pub, values, expected_revision=None)
            assert exc.value.code == 'NOT_FOUND'
        assert changes.change_list(db, pub) is None


def test_prepared_revision_and_pending_changes_are_not_absorbed(h):
    pub, (first, second) = issued(h)
    replacement = h.seed['people'][2]
    proposal = cover(first, replacement, absence_reason='')
    other = cover(second, replacement, absence_reason='')
    with pytest.raises(Problem) as exc:
        stage(h, pub, [proposal], revision=1)
    assert exc.value.code == 'STALE_REVISION'
    prepared = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Review changes'}, target=pub)
    revision = prepared['workspace']['revision']
    with pytest.raises(Problem) as exc:
        stage(h, pub, [proposal], revision=revision + 1)
    assert exc.value.code == 'STALE_REVISION'
    staged = stage(h, pub, [proposal], revision=revision)
    assert staged['workspace']['revision'] == revision + 1

    def check_pending(status):
        pending = h.get('coordinator', f'/api/publications/{pub}/pending-changes')
        with pytest.raises(Problem) as exc:
            stage(h, pub, [other], revision=pending['workspace']['revision'])
        assert exc.value.code == 'CHANGE_IN_REVIEW'
        current = h.get('coordinator', f'/api/publications/{pub}/pending-changes')
        assert current['workspace']['revision'] == pending['workspace']['revision']
        assert [(c['id'], c['status']) for c in current['changes']] == [(staged['change']['id'], status)]

    check_pending('draft')
    sent = send(h, pub, staged)
    check_pending('submitted')
    h.lifecycle(sent['workspace'], 'approve', 'approver')
    check_pending('approved')


def test_locked_started_and_ended_are_not_future_cover(h, monkeypatch):
    saved = fast_shift(h, fast_workspace(h))
    locked = h.command('coordinator', 'shift.action', {'workspace_id': saved['workspace']['id'],
        'shift_ids': [saved['shift_id']], 'action': 'lock', 'reason': 'Keep this duty'},
        revision=saved['workspace']['revision'])
    w = fast_shift(h, locked['workspace'], '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    pub = fast_publish(h, w)['publication_id']
    first, second = h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts']
    person = h.seed['people'][2]
    with pytest.raises(Problem) as exc:
        stage(h, pub, [cover(second, person, 'add'), cover(first, person, 'add')])
    assert exc.value.code == 'ASSIGNMENT_LOCKED'
    for instant, code in [('start', 'INVALID_CHANGE'), ('end', 'NOT_FOUND')]:
        freeze_clock(monkeypatch, aware(second[instant]))
        with pytest.raises(Problem) as exc:
            stage(h, pub, [cover(second, person, 'add')])
        assert exc.value.code == code


def test_named_handover_and_roles_apply_to_the_right_people(h):
    pub, (first, second) = paired_publication(h)

    def replacement(session, other, *, handover=True):
        person = assignment(other, 'supervisor')['person_id']
        return PublicationChangeInput(kind='replace', shift_id=session['id'], person_id=person,
            assignment_id=assignment(session, 'supervisor')['id'], reason=PRIVATE, absence_reason='',
            **(handing(session, person) if handover else {}))

    with pytest.raises(Problem) as exc:
        stage(h, pub, [replacement(first, second), replacement(second, first, handover=False)])
    assert exc.value.code == 'HANDOVER_REQUIRED'
    with patch.object(planning, 'require_pairing_authority', wraps=planning.require_pairing_authority) as authority:
        result = stage(h, pub, [replacement(first, second), replacement(second, first)])
    authority.assert_called_once()
    with transaction(h.app.state.engine) as db:
        assert authority.call_args.args[3] == workspace_shifts(db, result['workspace']['id'])
    for people, other in zip(own_places(h, result['workspace']), (second, first), strict=True):
        coming = assignment(other, 'supervisor')['person_id']
        trainee = assignment(other, 'trainee')['person_id']
        assert people[trainee]['supervisor_person_id'] == coming
        assert people[coming]['participation'] == 'supervisor'


def test_batch_cost_is_not_per_proposal(h):
    pub, shifts = _seed_published_rota(h, n_days=6)
    proposals = [cover(sh, h.seed['people'][2], absence_reason='other') for sh in shifts]

    def measure(values):
        statements = []

        def counted(conn, cursor, sql, params, context, many):
            statements.append(sql)

        with transaction(h.app.state.engine, write=True) as db:
            actor = actor_for(h, db)
            trial = db.begin_nested()
            event.listen(db.connection(), 'before_cursor_execute', counted)
            with patch.object(changes, 'domain_snapshot', wraps=changes.domain_snapshot) as snapshot, \
                    patch.object(planning, 'changed', wraps=planning.changed) as changed:
                result = changes.stage_cover_batch(db, actor, pub, values, expected_revision=None)
                assert len(result['changes']) == len(values)
                assert snapshot.call_count == changed.call_count == 1
            event.remove(db.connection(), 'before_cursor_execute', counted)
            trial.rollback()
        return statements

    single, many = measure(proposals[:1]), measure(proposals)
    assert len(many) == len(single)
    assert sum(sql.startswith('DELETE FROM assignments') for sql in many) == 1

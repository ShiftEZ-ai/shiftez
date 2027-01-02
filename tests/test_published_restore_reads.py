"""Published edits reuse the flushed shifts, but never historical service or closure links."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import published_changes as changes
from packages.domain.time import aware

from .test_published_change_single_edit_perf import _seed_published_rota, both
from .test_published_sessions_unchanged import statements
from .unit_seed import fast_shift, fast_workspace


@pytest.mark.parametrize('count', [1, 2])
def test_undo_reads_shifts_once_for_the_snapshot_and_once_for_the_write(monkeypatch, count):
    workspace = m.Workspace(id='draft')
    shifts = [m.Shift(id=sid, workspace_id=workspace.id, revision=7, cancelled=True,
                      auto_closed=False, series_modified=False, start=aware('2026-10-04T08:00:00+02:00')) for sid in ('a', 'b')[:count]]
    restored = [{'id': sh.id, 'participants': [], 'cancelled': False, 'service_ids': ['old']}
                for sh in reversed(shifts)]
    change = dict(id=m.uid(), status='draft', before=restored,
                  after=[{'id': sh.id, 'cancelled': True} for sh in shifts], availability_ids=[])
    row = SimpleNamespace(id='list', changes=[change], revision=2)
    command = SimpleNamespace(payload={'change_id': change['id'], 'reason': 'Restore cancelled sessions'})
    db = Mock(info={}, identity_map={}, autoflush=True)
    db.get_bind.return_value.dialect.name = 'postgresql'
    db.get.side_effect = lambda model, sid: next(sh for sh in shifts if sh.id == sid)
    db.scalars.return_value = shifts
    db.execute.return_value = shifts
    links = Mock(return_value=[(sh.id, 'current', None) for sh in shifts])
    monkeypatch.setattr(snapshots, 'shift_link_rows', links)
    monkeypatch.setattr(changes, 'history', Mock())
    checked = Mock(side_effect=StopIteration)
    monkeypatch.setattr(changes.planning, 'changed', checked)

    with pytest.raises(StopIteration):
        changes.undo(db, None, row, workspace, command, {})

    before = checked.call_args.args[3]['shifts']
    saved = checked.call_args.kwargs['known_own_shifts']
    assert saved == [{**sh, 'revision': 8, 'cancelled': False} for sh in before]
    assert [sh['service_ids'] for sh in saved] == [['current']] * count
    assert links.call_count == 2
    selects = sum(call.args[0].is_select for call in db.execute.call_args_list)
    assert db.get.call_count + db.scalars.call_count + selects == 2


@pytest.mark.parametrize('extra', [True, False])
def test_read_back_all_affected_ids_if_undo_has_extra_ids_or_a_prior_instance(monkeypatch, extra):
    workspace = m.Workspace(id='draft')
    shift = m.Shift(id='a', workspace_id=workspace.id, revision=2)
    db = Mock(info={}, identity_map={})
    db.scalars.return_value = [shift]
    ids = {'a', 'b'} if extra else {'a'}
    if not extra:
        db.identity_map[db.identity_key(m.Shift, shift.id)] = shift
    live = [{'id': sid, 'attributes': {'current': True}} for sid in sorted(ids)]
    reread = Mock(return_value=live)
    monkeypatch.setattr(changes, 'workspace_shifts', reread)
    saved = changes.restore_rows(db, None, workspace, [{'id': 'a', 'cancelled': False, 'participants': []}],
                                 read_ids=ids)
    assert shift.revision == 3
    reread.assert_called_once_with(db, workspace.id, shift_ids=sorted(ids))
    assert saved == live


def test_missing_owned_shift_refuses_the_batch_before_deleting_assignments():
    db = Mock(info={}, identity_map={})
    db.scalars.return_value = [m.Shift(id='a', workspace_id='draft')]
    with pytest.raises(Problem) as error:
        changes.restore_rows(db, None, m.Workspace(id='draft'), [{'id': 'a'}, {'id': 'b'}], read_ids={'a', 'b'})
    assert (error.value.status, error.value.code) == (404, 'NOT_FOUND')
    db.execute.assert_not_called()


@both
def test_restored_sessions_equal_a_fresh_read_with_changed_links_and_new_participants(h):
    draft = fast_shift(h, fast_workspace(h))['workspace']
    draft = fast_shift(h, draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        first, second = snapshots.workspace_shifts(db, draft['id'])
        db.add(m.ShiftService(shift_id=first['id'], service_id=h.seed['services'][1]))
        db.add(m.CapacitySlotAbsenceClosure(
            organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'], workspace_id=draft['id'],
            shift_id=first['id'], person_id=h.seed['people'][0], closure_scope='person_capacity',
            reason='Synthetic private reason', effective_start=aware(first['start']), effective_end=aware(first['end'])))
        db.get(m.Shift, first['id']).attributes = {'newer': True}

    first['participants'].append({
        'shift_id': first['id'], 'person_id': h.seed['people'][1], 'created_at': '2026-10-01T03:00:00-04:00',
        'start': '2026-10-04T08:00:00+02:00', 'end': first['end'], 'source': 'manual',
        'source_at': '2026-10-01T10:00:00.123456+03:00', 'role_on_duty': 'staff'})
    second.update(cancelled=True, cancellation_reason='Cancelled duty', participants=[],
                  capacity_slot_closures=[{'id': 'obsolete'}])
    with transaction(engine, write=True) as db:
        workspace = db.get(m.Workspace, draft['id'])
        with statements(engine) as sql:
            saved = changes.restore_rows(db, None, workspace, [second, first], read_ids={first['id'], second['id']})
        assert len([q for q in sql if q.startswith('SELECT shifts.')]) == 1
        assert saved == snapshots.workspace_shifts(db, workspace.id)
        one, two = saved
        assert one['id'] == first['id'] and one['revision'] == first['revision'] + 1
        assert one['attributes'] == {'newer': True}
        assert one['service_ids'] == sorted(h.seed['services'][:2])
        closure, = one['capacity_slot_closures']
        assert closure['updated_at'] and 'reason' not in closure
        assert [p['person_id'] for p in one['participants']] == sorted(h.seed['people'][:2])
        added = next(p for p in one['participants'] if p['person_id'] == h.seed['people'][1])
        assert added['id'] and added['revision'] == 1 and added['segments'] == []
        assert added['source_at'] == '2026-10-01T07:00:00.123456+00:00'
        assert added['created_at'] == '2026-10-01T07:00:00+00:00' and added['start'] == one['start']
        assert 'role_on_duty' not in added and 'capacity_slot_closures' not in two
        assert two['cancelled'] and two['cancellation_reason'] == 'Cancelled duty' and two['participants'] == []


@both
def test_published_cancellation_and_undo_use_the_flushed_records(h, monkeypatch):
    pub, shifts = _seed_published_rota(h, n_days=1)
    restore = changes.restore_rows
    cancellations = []

    def checked(db, actor, workspace, rows, *, read_ids):
        saved = restore(db, actor, workspace, rows, read_ids=read_ids)
        assert saved == snapshots.workspace_shifts(db, workspace.id, shift_ids=read_ids)
        session, = saved
        cancellations.append(session['cancelled'])
        return saved

    monkeypatch.setattr(changes, 'restore_rows', checked)
    changed = h.command('coordinator', 'publication.change', {
        'kind': 'cancel', 'shift_id': shifts[0]['id'], 'reason': 'Cancel the duty',
    }, target=pub, hydrate_validation=False)
    assert cancellations and all(cancellations)
    cancellations.clear()
    h.command('coordinator', 'publication.change.undo', {
        'change_id': changed['change']['id'], 'reason': 'Restore the duty',
    }, target=pub, revision=changed['workspace']['revision'], hydrate_validation=False)
    assert cancellations and not any(cancellations)

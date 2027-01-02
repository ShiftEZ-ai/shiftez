"""A changed duty interval rules out a deferred assignment check, never the complete check."""
from datetime import date
from types import SimpleNamespace

import pytest

from apps.api import snapshots
from apps.api.errors import Problem
from apps.api.services import planning, planning_groups
from packages.domain import validation_scope
from packages.domain.time import aware


class FullValidation(Exception):
    """Stop once the save hands the edited rota to synchronous revalidation."""


@pytest.fixture
def save(monkeypatch):
    workspace_id, shift_id, location, other, duty_type = (f'00000000-0000-0000-0000-{i:012}' for i in range(5))
    original = {'id': shift_id, 'start': '2026-10-04T06:00:00+00:00', 'end': '2026-10-04T10:00:00+00:00',
                'location_id': location, 'participants': []}
    events = []
    inputs = {}

    def run(*, replay=False, worker=True, mixed=False, move=False, saved_end=None, **times):
        prior = {**original, 'participants': [{'person_id': 'p'}] if mixed else []}
        payload = {'workspace_id': workspace_id, 'shift_id': shift_id, 'assignment_type_id': duty_type,
                   'location_id': other if move else location, 'service_ids': [], 'participants': [],
                   'start': prior['start'], 'end': prior['end'], **times}
        workspace = SimpleNamespace(id=workspace_id, revision=1, content_revision=1, validation={},
                                    starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11), base_publication_id=None)
        before = {'workspace': {'revision': 1, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, 'shifts': [prior]}
        row = SimpleNamespace(id=shift_id, workspace_id=workspace_id)
        state = {'kind': 'shift.update', 'replay': replay, 'inputs': inputs, 'validation_baselines': {}}
        db = SimpleNamespace(info={'_planning_preparation': state}, get=lambda *_: row)

        def write(db, actor, workspace, value, existing, **kwargs):
            existing.start, existing.end = value.start, saved_end or value.end
            return existing

        def snapshot(*args, **kwargs):
            events.append('snapshot')
            current = {**original, 'start': aware(row.start).isoformat(), 'end': aware(row.end).isoformat(),
                       'location_id': payload['location_id']}
            return {'focus_ids': [shift_id], 'shifts': [current]}

        def heartbeat(db):
            events.append(('worker', worker))
            return worker

        def full(db, workspace, *args, **kwargs):
            assert not kwargs['defer_full_validation'] and kwargs['final_compute']
            events.append('full')
            raise FullValidation

        monkeypatch.setattr(planning, 'draft', lambda *_: workspace)
        monkeypatch.setattr(snapshots, 'take_precondition', lambda *_: {'content': before})
        monkeypatch.setattr(planning, 'require_change_authority', lambda *a, **kw: None)
        monkeypatch.setattr(planning, 'write_shift', write)
        monkeypatch.setattr(planning, '_retain_edited_shift', lambda *_: None)
        monkeypatch.setattr(planning, 'admit_assignment_change', lambda *a, **kw: events.append('admission'))
        monkeypatch.setattr(planning_groups, 'guard_changes', lambda *a, **kw: None)
        monkeypatch.setattr(planning, 'observation_neutral_edit', lambda *_: False)
        monkeypatch.setattr(planning, 'background_checks_available', heartbeat)
        monkeypatch.setattr(planning, 'domain_snapshot', snapshot)
        monkeypatch.setattr(planning, 'revalidate', full)
        events.clear()
        with pytest.raises(FullValidation):
            planning.save_shift(db, SimpleNamespace(identity_id='a'), SimpleNamespace(payload=payload, expected_revision=1), update=True)
        return list(events)

    return run


@pytest.mark.parametrize('worker', [True, False])
@pytest.mark.parametrize('changes', [
    {'start': '2026-10-04T05:55:00Z'},
    {'end': '2026-10-04T10:05:00Z', 'mixed': True},
])
def test_changed_times_go_directly_from_admission_to_full_validation(save, worker, changes):
    for replay in (False, True):
        assert save(worker=worker, replay=replay, **changes) == ['admission', ('worker', worker), 'full']


def test_equivalent_instants_keep_the_existing_scope_check_for_a_location_edit(save):
    for replay in (False, True):
        assert save(replay=replay, move=True, start='2026-10-04T08:00:00+02:00',
                    saved_end='2026-10-04T12:00:00+02:00') == [
            'admission', ('worker', True), 'snapshot', 'full']


def test_participant_only_removal_still_reaches_bounded_assignment_scope(save, monkeypatch):
    reached = []

    def unbounded(data, old, new, **kwargs):
        reached.append((old[0]['participants'], new[0]['participants']))
        return None

    monkeypatch.setattr(planning, 'rule_masks', lambda *_: None)
    monkeypatch.setattr(validation_scope, 'bounded_assignment_scope', unbounded)
    for replay in (False, True):
        assert save(replay=replay, mixed=True) == ['admission', ('worker', True), 'snapshot', 'full']
    assert reached == [([{'person_id': 'p'}], [])] * 2


@pytest.mark.parametrize('worker', [True, False])
def test_worker_change_still_rejects_the_time_edit_at_replay(save, worker):
    end = '2026-10-04T10:05:00Z'
    save(worker=worker, end=end)
    with pytest.raises(Problem) as exc:
        save(worker=not worker, replay=True, end=end)
    assert (exc.value.status, exc.value.code) == (409, 'STALE_INPUTS')


@pytest.mark.parametrize('saved_end', ['2026-10-04T10:00:00Z', '2026-10-04T10:06:00Z'])
def test_replay_requires_the_same_written_interval_even_without_a_worker(save, saved_end):
    end = '2026-10-04T10:05:00Z'
    save(worker=False, end=end)
    with pytest.raises(Problem) as exc:
        save(worker=False, replay=True, end=end, saved_end=saved_end)
    assert (exc.value.status, exc.value.code) == (409, 'STALE_INPUTS')

"""A one-sided absence must never acquire an unrelated cancellation target."""
from copy import deepcopy
from types import SimpleNamespace
import uuid

import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services.series_conflicts import cancel_actions, session_actions
from .test_alpha_calendar import programme
from .test_series_overlap_schedule import DAY


@pytest.mark.parametrize('kind', ['unavailable', 'external_rotation'])
def test_one_sided_conflict_cancels_only_its_duty_and_undo_preserves_other(h, kind):
    own, other = h.seed['people'][:2]
    first = h.shift(h.workspace(), *DAY, people=[own])
    made = h.shift(first['workspace'], *DAY, people=[other], service=1, location=1)
    w = made['workspace']
    if kind == 'unavailable':
        h.command('coordinator', 'availability.record', {'person_id': own, 'kind': 'recorded_leave',
            'start': '2026-10-05T09:00:00+02:00', 'end': '2026-10-05T10:00:00+02:00',
            'private_reason': 'Private fictional absence'})
    else:
        _, _, cohort = programme(h)
        h.configure('rotations', {'person_id': own, 'cohort_id': cohort['id'],
            'service_id': h.seed['services'][0], 'department_available': False,
            'starts_on': '2026-10-05', 'ends_on': '2026-10-06'}, role='coordinator')
    h.command('coordinator', 'workspace.validate', {'reason': 'Check fictional absence'}, w['id'], w['revision'])
    before = h.detail(w)
    shifts = {s['id']: s for s in before['shifts']}
    code = 'UNAVAILABLE' if kind == 'unavailable' else 'EXTERNAL_ROTATION'
    conflicts = [c for c in shifts[first['shift_id']]['double_booking_conflicts'] if c['code'] == code]
    assert len(conflicts) == 1
    assert any(f['code'] == code and f['shift_id'] == first['shift_id']
               for f in before['workspace']['validation']['findings'])
    for conflict in conflicts:
        assert conflict['other_shift_id'] is None and conflict['other_series_id'] is None
        [action] = conflict['cancel_actions']
        assert action['side'] == 'this' and action['kind'] == 'shift.action'
        assert action['payload']['workspace_id'] == w['id']
        assert action['payload']['shift_ids'] == [first['shift_id']]
    cancelled = h.command('coordinator', action['kind'], action['payload'], action.get('target_id'), w['revision'])
    current = {s['id']: s for s in h.detail(w)['shifts']}
    assert current[first['shift_id']]['cancelled']
    assert current[made['shift_id']] == shifts[made['shift_id']]
    h.command('coordinator', 'workspace.undo', {'reason': 'Restore fictional own-duty cancellation'},
              w['id'], cancelled['workspace']['revision'])
    restored = {s['id']: s for s in h.detail(w)['shifts']}
    assert not restored[first['shift_id']]['cancelled']
    assert restored[first['shift_id']]['participants'] == shifts[first['shift_id']]['participants']
    assert restored[made['shift_id']] == shifts[made['shift_id']]


@pytest.mark.parametrize('other', [{}, {'other_shift_id': None}, {'other_shift_id': str(uuid.uuid4())},
    {'other_occurrence_on': '2026-10-05'}, {'other_series_id': str(uuid.uuid4())}])
def test_incomplete_other_identity_never_resolves_manual_duties(h, other):
    first = h.shift(h.workspace(), *DAY, people=[])
    made = h.shift(first['workspace'], *DAY, people=[], service=1, location=1)
    conflict = {'code': 'UNAVAILABLE', 'shift_id': first['shift_id'], **other}
    actor = SimpleNamespace(department_id=h.seed['department_id'], permits=lambda role: role == 'coordinator')
    with transaction(h.app.state.engine) as db:
        result = cancel_actions(db, actor, [conflict, conflict])
    for row in result:
        [action] = row['cancel_actions']
        assert action['side'] == 'this' and action['payload']['shift_ids'] == [first['shift_id']]
    result[0]['cancel_actions'][0]['payload']['shift_ids'].append(made['shift_id'])
    assert result[1]['cancel_actions'][0]['payload']['shift_ids'] == [first['shift_id']]


@pytest.mark.parametrize('code', ['UNAVAILABLE', 'EXTERNAL_ROTATION'])
def test_absence_conflict_in_a_published_change_offers_no_cancellation(h, code):
    """A published-change draft has its own approval path (c821853af); the ordinary-draft cancel above stays."""
    from apps.api.auth import authenticate
    published = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
    w = h.workspace(base=published)
    sh = h.detail(w)['shifts'][0]
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, h.client('coordinator').cookies['rota_session'])
        conflict = {'code': code, 'shift_id': sh['id'], 'person_id': h.seed['people'][0]}
        assert cancel_actions(db, actor, [conflict]) == [{**conflict, 'cancel_actions': []}]


def test_saved_conflicts_read_no_templates_and_keep_each_readers_ordered_actions():
    day = '2026-10-05'
    first = {'code': 'TIME_OVERLAP', 'shift_id': 'a', 'series_id': 'r', 'occurrence_on': day,
             'other_shift_id': 'b', 'availability_id': None, 'detail': {'leave': {'note': 'Synthetic note'}}}
    absence = {**first, 'code': 'UNAVAILABLE', 'availability_id': 'away', 'other_shift_id': 'amendment'}
    foreign = {**first, 'shift_id': 'outside', 'other_shift_id': 'locked'}
    shifts = [{'id': 'a', 'double_booking_conflicts': [first, absence, first]}, {'id': 'plain'},
              {'id': 'outside', 'double_booking_conflicts': [foreign]}]
    before = deepcopy(shifts)
    rows = {
        m.Shift: [SimpleNamespace(id=sid, workspace_id=wid, locked=sid == 'locked', cancelled=False,
                                  series_id='r', occurrence_on=day)
                  for sid, wid in [('a', 'draft'), ('b', 'draft'), ('outside', 'peer'), ('locked', 'draft'),
                                   ('amendment', 'change')]],
        m.Workspace: [SimpleNamespace(id=wid, status='draft', department_id='other' if wid == 'peer' else 'dept',
                                      archived_at=None, base_publication_id='published' if wid == 'change' else None)
                      for wid in ('draft', 'peer', 'change')],
        m.RecurringSeries: [SimpleNamespace(id='r', revision=4)],
    }
    reads = []

    def execute(query):
        model = query.column_descriptions[0]['entity']
        reads.append(model)
        return rows[model]

    db = SimpleNamespace(info={}, execute=execute, get=lambda *_: SimpleNamespace(leave_reason_display='none'))
    actions = [{'side': side, 'label': label, 'kind': 'shift.action', 'target_id': None,
                'payload': {'workspace_id': 'draft', 'shift_ids': [sid], 'action': 'cancel',
                            'reason': 'Resolve double-booked occurrence'}}
               for side, label, sid in [('this', 'Cancel this occurrence', 'a'), ('other', 'Cancel the other occurrence', 'b')]]
    for roles, allowed in [(('coordinator', 'admin'), actions), (('admin',), []), (('staff',), [])]:
        actor = Actor('user', 'dept', 'org', 'Synthetic', frozenset(roles), None, '')
        reads.clear()
        result = session_actions(db, actor, shifts, disclose=False)
        clash = {**first, 'detail': {}, 'cancel_actions': allowed}
        away = {**absence, 'detail': {}, 'label': 'Unavailable', 'cancel_actions': []}
        assert result == [{'id': 'a', 'double_booking_conflicts': [clash, away, clash]}, {'id': 'plain'},
                          {'id': 'outside', 'double_booking_conflicts': [{**foreign, 'detail': {}, 'cancel_actions': []}]}]
        assert reads == [m.Shift, m.Workspace]
        if allowed:
            repeated = result[0]['double_booking_conflicts']
            repeated[0]['cancel_actions'][0]['payload']['shift_ids'].append('edited')
            assert repeated[2] == clash
        assert shifts == before


def test_trial_and_stale_ids_still_resolve_saved_occurrences_before_current_template_revision():
    day = '2026-10-05'
    actor = Actor('user', 'dept', 'org', 'Synthetic', frozenset({'coordinator', 'admin'}), None, '')
    template = SimpleNamespace(id='s', revision=7)
    saved = dict(id='saved', series_id='r', workspace_id='draft', occurrence_on=day, start=day, locked=False, cancelled=False)
    draft = SimpleNamespace(id='draft', status='draft', department_id='dept', archived_at=None, base_publication_id=None)
    rows = {m.Shift: [SimpleNamespace(**saved)], m.Workspace: [draft], m.Publication: [], m.RecurringSeries: [template]}
    db = SimpleNamespace(execute=lambda query: rows[query.column_descriptions[0]['entity']])
    conflict = {'code': 'TIME_OVERLAP', 'shift_id': 'saved', 'series_id': 'r', 'occurrence_on': day,
                'other_shift_id': 'series:s:2026-10-12', 'other_series_id': 's', 'other_occurrence_on': '2026-10-12'}
    trial = ('draft', [{**saved, 'id': 'replacement'}])
    for revision in (7, 8):
        template.revision = revision
        assert cancel_actions(db, actor, [conflict], trial=trial) == [{**conflict, 'cancel_actions': [
            {'side': 'this', 'label': 'Cancel this occurrence', 'kind': 'shift.action', 'target_id': None,
             'payload': {'workspace_id': 'draft', 'shift_ids': ['replacement'], 'action': 'cancel',
                         'reason': 'Resolve double-booked occurrence'}},
            {'side': 'other', 'label': 'Cancel the other occurrence', 'kind': 'series.occurrence.cancel',
             'target_id': 's', 'expected_revision': revision,
             'payload': {'occurrence_on': '2026-10-12', 'reason': 'Resolve double-booked occurrence'}},
        ]}]

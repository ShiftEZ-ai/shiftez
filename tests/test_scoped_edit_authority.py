"""Assignment authority over detached, JSON-shaped drafts with synthetic persistence."""
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from apps.api import snapshots
from apps.api.errors import Problem
from apps.api.services import planner_tools, planning_groups as groups


def _shift(index):
    times = {'start': '2026-10-04T06:00:00+00:00', 'end': '2026-10-04T10:00:00+00:00'}
    return {
        'id': f's{index}', 'revision': 1, 'assignment_type_id': 'type', 'type_revision': 1,
        'type_snapshot': {'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]}},
        'location_id': 'room', 'service_ids': ['clinic'], 'series_id': None,
        'attributes': {}, 'cancelled': False, 'locked': False, **times,
        'participants': [{'person_id': 'other', 'fixed': True, 'participation': 'staff',
                          'overtime': False, 'team_lead': False, 'supervisor_person_id': None,
                          'segments': [], **times}],
    }


def _edit(monkeypatch, size):
    db = SimpleNamespace(info={}, reads=[])
    actor = SimpleNamespace(identity_id='editor', department_id='dept', permits=lambda *roles: True)
    workspace = SimpleNamespace(id='rota', starts_on='2026-10-04', ends_on='2026-10-11', content_revision=1)
    before = {'workspace': {}, 'shifts': [_shift(i) for i in range(size)]}
    after = deepcopy(before)
    target = after['shifts'][-1]
    target['participants'].append({'person_id': 'own', 'start': target['start'], 'end': target['end']})
    db.saved = deepcopy(after)
    db.saved['shifts'][-1]['revision'] += 1
    data = {'organisation': {'timezone': 'UTC'}, 'people': {key: {'id': key} for key in ('own', 'other')},
            'shifts': before['shifts']}
    version = {'group_id': 'group', 'id': 'version', 'revision': 1, 'definition': {
        'membership': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': ['own']}]},
        'owner_identity_ids': ['editor'], 'primary_priority': 1, 'starts_on': workspace.starts_on}}

    def access(db, actor, workspace):
        db.reads.append(actor.identity_id)
        return {'purpose': 'integrated'}

    monkeypatch.setattr(groups, 'require_edit', access)
    monkeypatch.setattr(groups, 'settings_definition', lambda *_: {'coordinator_identity_ids': []})
    monkeypatch.setattr(groups, 'load_groups', lambda *args, **kwargs: [version])
    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *args, **kwargs: data)
    monkeypatch.setattr(snapshots, 'workspace_content', lambda db, workspace: db.saved)
    return db, actor, workspace, before, after


def _save(db, actor, workspace, before, after):
    proposal = groups.require_change_authority(db, actor, workspace, before, after=after)
    admission = groups.guard_changes(db, actor, workspace, before)
    groups.retain_assignment_authority(db, workspace, before, actor, admission)
    final = groups.guard_changes(db, actor, workspace, before)
    assert proposal is admission is final
    assert workspace.id not in db.info['_planning_group_authority_contexts']
    return final


@pytest.mark.parametrize('size', [1, 1500])
def test_only_edited_session_needs_normalising_in_all_three_checks(monkeypatch, size):
    db, actor, workspace, before, after = _edit(monkeypatch, size)
    calls = []
    original = planner_tools.normalise_shift

    def count(row):
        calls.append(row['id'])
        return original(row)

    monkeypatch.setattr(planner_tools, 'normalise_shift', count)
    _, proposed, deltas = _save(db, actor, workspace, before, after)
    sid = after['shifts'][-1]['id']
    assert len(calls) == 6 and set(calls) == {sid}
    assert db.reads == ['editor'] * 3
    assert [(pid, row['id'], person['fixed']) for pid, row, person in deltas] == [('own', sid, False)]
    assert list(proposed.values()) == after['shifts']
    after['shifts'][0]['participants'][0]['fixed'] = False
    assert proposed['s0']['participants'][0]['fixed'] is True


@pytest.mark.parametrize(('change', 'code'), [
    ('fixed', 'SESSION_DEFINITION_AUTHORITY'),
    ('definition', 'SESSION_DEFINITION_AUTHORITY'),
    ('other group', 'GROUP_EDIT_AUTHORITY'),
    ('missing supervisor', 'GROUP_DEPENDENCY_PROTECTED'),
    ('actor', 'GROUP_EDIT_AUTHORITY'),
    ('before', 'SESSION_DEFINITION_AUTHORITY'),
    ('workspace', 'ROTA_COORDINATOR_ONLY'),
])
def test_retained_authority_never_admits_a_different_edit(monkeypatch, change, code):
    db, actor, workspace, before, after = _edit(monkeypatch, 3)
    groups.require_change_authority(db, actor, workspace, before, after=after)
    first = db.saved['shifts'][0]
    if change == 'fixed':
        first['participants'][0]['fixed'] = False
    elif change == 'definition':
        first['locked'] = True
    elif change == 'other group':
        first['participants'][0]['overtime'] = True
    elif change == 'missing supervisor':
        db.saved['shifts'][-1]['participants'][-1]['supervisor_person_id'] = 'absent'
    elif change == 'actor':
        actor.identity_id = 'another'
    elif change == 'before':
        before['shifts'][0]['type_snapshot']['definition']['requirements'][0]['minimum'] = 2
    elif change == 'workspace':
        db.saved['workspace']['series_selection'] = ['another']
    with pytest.raises(Problem) as denied:
        groups.guard_changes(db, actor, workspace, before)
    assert denied.value.code == code
    assert db.reads == ['editor', actor.identity_id]
    assert workspace.id not in db.info['_planning_group_authority_contexts']


@pytest.mark.parametrize(('fixed', 'original', 'changed', 'code'), [
    (False, None, 'Approved exception', 'GROUP_EDIT_AUTHORITY'),
    (False, 'Approved exception', None, 'GROUP_EDIT_AUTHORITY'),
    (True, 'Approved exception', 'Another exception', 'SESSION_DEFINITION_AUTHORITY'),
])
def test_retained_edit_cannot_grant_undo_or_replace_a_reason_outside_its_scope(
        monkeypatch, fixed, original, changed, code):
    db, actor, workspace, before, after = _edit(monkeypatch, 2)
    for content in (before, after, db.saved):
        content['shifts'][0]['participants'][0].update(fixed=fixed, override_reason=original)
    groups.require_change_authority(db, actor, workspace, before, after=after)
    db.saved['shifts'][0]['participants'][0]['override_reason'] = changed
    with pytest.raises(Problem) as denied:
        groups.guard_changes(db, actor, workspace, before)
    assert denied.value.code == code
    assert workspace.id not in db.info['_planning_group_authority_contexts']


def test_revision_change_rechecks_membership_even_on_identical_rows(monkeypatch):
    db, actor, workspace, before, _ = _edit(monkeypatch, 2)
    groups.require_change_authority(db, actor, workspace, before, after=before)
    workspace.content_revision += 1
    monkeypatch.setattr(groups, 'load_groups', lambda *args, **kwargs: [])
    with pytest.raises(Problem) as denied:
        groups.require_change_authority(db, actor, workspace, before, after=before)
    assert denied.value.code == 'GROUP_EDIT_AUTHORITY'
    assert db.reads == ['editor'] * 2


@pytest.mark.parametrize(('where', 'code'), [
    ('session', 'SESSION_DEFINITION_AUTHORITY'),
    ('person', 'GROUP_EDIT_AUTHORITY'),
    ('segment', 'GROUP_EDIT_AUTHORITY'),
])
def test_equal_wall_times_can_be_different_instants(monkeypatch, where, code):
    db, actor, workspace, before, _ = _edit(monkeypatch, 1)
    workspace.starts_on, workspace.ends_on = '2026-11-01', '2026-11-02'
    shift = before['shifts'][0]
    shift.update(start='2026-11-01T04:00:00+00:00', end='2026-11-01T10:00:00+00:00')
    shift['participants'][0].update(start='2026-11-01T07:00:00+00:00', end=shift['end'])
    after = deepcopy(before)
    for fold, content in enumerate((before, after)):
        row = content['shifts'][0]
        if where != 'session':
            row = row['participants'][0]
        if where == 'segment':
            row['start'] = shift['start']
            row['segments'] = [{'start': row['start'], 'end': '2026-11-01T05:00:00+00:00'}, {'end': row['end']}]
            row = row['segments'][1]
        row['start'] = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo('America/New_York'), fold=fold)
    assert before == after
    with pytest.raises(Problem) as denied:
        groups.guard_change_authority(db, actor, workspace, before, after=after)
    assert denied.value.code == code


@pytest.mark.parametrize('malformed', ['missing field', 'bad instant', 'mixed services', 'missing person', 'bad segment'])
def test_identical_malformed_rows_still_raise_the_normaliser_error(monkeypatch, malformed):
    db, actor, workspace, before, _ = _edit(monkeypatch, 1)
    row = before['shifts'][0]
    person = row['participants'][0]
    if malformed == 'missing field':
        del row['type_snapshot']
    elif malformed == 'bad instant':
        person['start'] = 'invalid'
    elif malformed == 'mixed services':
        row['service_ids'].append(None)
    elif malformed == 'missing person':
        del person['person_id']
    elif malformed == 'bad segment':
        person['segments'] = [{'start': person['start']}]
    with pytest.raises((KeyError, TypeError, ValueError)) as expected:
        planner_tools.normalise_shift(row)
    with pytest.raises(type(expected.value)) as raised:
        groups.guard_change_authority(db, actor, workspace, before, after=before)
    assert raised.value.args == expected.value.args


@pytest.mark.parametrize(('old', 'new'), [(True, 1), (1, 1.0), (0.0, -0.0)])
def test_python_equal_values_still_go_through_participant_hash_ordering(monkeypatch, old, new):
    db, actor, workspace, before, after = _edit(monkeypatch, 2)
    before['shifts'][0]['participants'][0]['fixed'] = old
    db.saved['shifts'][0]['participants'][0]['fixed'] = old
    after['shifts'][0]['participants'][0]['fixed'] = new
    assert before['shifts'][0] == after['shifts'][0]
    normalised = []
    original = planner_tools.normalise_shift

    def observe(row):
        if row['id'] == 's0':
            normalised.append(row)
        return original(row)

    monkeypatch.setattr(planner_tools, 'normalise_shift', observe)
    _save(db, actor, workspace, before, after)
    assert len(normalised) == 6


def test_unchanged_mixed_sessions_preserve_the_full_normaliser_evidence(monkeypatch):
    args = _edit(monkeypatch, 4)
    db, _, _, before, after = args
    for content in (before, after, db.saved):
        empty, mixed, locked, _ = content['shifts']
        empty['participants'].clear()
        mixed['participants'].append({'person_id': 'own', 'start': mixed['start'], 'end': mixed['end'],
                                      'segments': [{'start': mixed['start'], 'end': mixed['end']}]})
        locked.update(locked=True, series_id='weekly', series_snapshot={'weight': 0.5})
    db.saved['shifts'][1]['participants'].reverse()
    db.saved['shifts'][-1]['participants'][-1]['start'] = '2026-10-04T08:00:00+02:00'
    result = _save(*args)
    monkeypatch.setattr(planner_tools, 'identical_stored_shift', lambda *_: False)
    assert result == _save(*args)

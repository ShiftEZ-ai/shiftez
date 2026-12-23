"""Recurring sessions, Resolve issues and their Undo do each piece of work once and give back exactly what was there.

Counts and exact equality only, so a busy machine cannot change the outcome (#4189, #4190)."""
import json
import uuid
from datetime import date

import pytest
from sqlalchemy import event, select

from apps.api import errors, models as m, snapshots
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services import planning, workspace_reads
from apps.api.services.issues import issue_key
from apps.api.services.read_projections import CANONICAL_AUDIENCE
from packages.contracts.schemas import RANKED_TURNS, SeriesDefinition
from packages.domain import input_manifest, validation
from tests.test_draft_edit_scale import department_draft, same_check, stored, whole_check
from tests.test_resolve_issues import preview as preview_issues

DATABASES = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def rota_rows(h, w):
    """Every stored field of the rota's sessions, clinics and people: ids, creation times and revisions included."""
    with transaction(h.app.state.engine) as db:
        shifts = list(db.scalars(select(m.Shift).where(m.Shift.workspace_id == w['id'])))
        ids = [row.id for row in shifts]
        return {'shifts': {row.id: record(row) for row in shifts},
                'people': {row.id: record(row) for row in db.scalars(select(m.Assignment).where(m.Assignment.shift_id.in_(ids)))},
                'clinics': sorted((row.shift_id, row.service_id) for row in db.scalars(
                    select(m.ShiftService).where(m.ShiftService.shift_id.in_(ids))))}


def assert_projection_current(h, w):
    """The compact check that lists read is the one of the rota as saved, with its stamp."""
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        kept = db.get(m.WorkspaceReadProjection, (w['id'], CANONICAL_AUDIENCE, 'stored_check'))
        assert kept.stamp == workspace_reads.check_stamp(db, row)
        assert kept.value == json.loads(json.dumps(workspace_reads.check_projection(row, row.validation)))


@pytest.fixture
def work(h, monkeypatch):
    """Counts of the whole-rota steps, and every statement, since the last `clear()`."""
    seen = {'snapshots': 0, 'projections': 0, 'statements': []}

    def counted(module, name, key):
        real = getattr(module, name)

        def call(*args, **kwargs):
            seen[key] += 1
            return real(*args, **kwargs)
        monkeypatch.setattr(module, name, call)
    counted(snapshots, '_domain_snapshot', 'snapshots')
    counted(workspace_reads, 'check_projection', 'projections')

    def statement(_connection, _cursor, text, *_):
        seen['statements'].append(' '.join(text.split()))
    event.listen(h.app.state.engine, 'before_cursor_execute', statement)

    def clear():
        seen.update(snapshots=0, projections=0, statements=[])
    seen['clear'] = clear
    yield seen
    event.remove(h.app.state.engine, 'before_cursor_execute', statement)


def recurring(h, count=3):
    """`count` weekly templates with a person each, on different days of the October rota."""
    ids = []
    with transaction(h.app.state.engine, write=True) as db:
        for n in range(count):
            row = m.RecurringSeries(id=m.uid(), department_id=h.seed['department_id'], name=f'Synthetic template {n}',
                assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], starts_on=date(2026, 10, 1),
                definition=SeriesDefinition(timezone='Etc/GMT-2', anchor=date(2026, 10, 1), service_ids=[h.seed['services'][0]],
                    days=[{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in (n, n + 3)],
                    default_person_ids=[h.seed['people'][n % 3]]).model_dump(mode='json'))
            db.add(row)
            ids.append(row.id)
    return ids


def command(h, kind, payload, w, *, target=None, fingerprint=None):
    response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
        json={'kind': kind, 'payload': payload, 'target_id': target, 'expected_revision': w['revision'],
              'expected_fingerprint': fingerprint})
    assert response.status_code == 200, response.text
    return response.json()


@DATABASES
def test_recurring_sessions_preview_add_and_undo_are_exact_and_store_one_check(h, work):
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4, leave_rate=0.15)
    payload = {'workspace_id': w['id'], 'series_ids': recurring(h)}
    before, check = rota_rows(h, w), stored(h, w)
    h.client('coordinator')

    work['clear']()
    response = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'series.expand', 'payload': payload, 'expected_revision': w['revision']})
    assert response.status_code == 200, response.text
    previewed = response.json()
    assert not work['projections'], 'A preview is rolled back, so it projects no check for lists to read'
    assert not any('validation=' in text for text in work['statements'] if text.startswith('UPDATE workspaces')), \
        'A preview never writes the check it is about to roll back'
    assert rota_rows(h, w) == before and stored(h, w) == check

    work['clear']()
    added = command(h, 'series.expand', payload, w, fingerprint=previewed['source_fingerprint'])
    assert work['projections'] == 1, 'Only the saved check is projected, not each flush or the rolled-back preparation'
    assert added['created_count'] == previewed['counts']['created_count'] > 0
    assert added['validation']['error_count'] == previewed['validation']['error_count']
    assert same_check(stored(h, w), whole_check(h, w))
    assert_projection_current(h, w)

    work['clear']()
    undone = command(h, 'workspace.undo', {'reason': 'Undo the recurring sessions'}, added['workspace'], target=w['id'])
    assert work['projections'] == 1
    assert rota_rows(h, w) == before
    assert same_check(stored(h, w), check) and same_check(stored(h, w), whole_check(h, w))
    assert_projection_current(h, w)
    assert set(undone['removed_shift_ids']) == {row['id'] for row in added['shifts']} - before['shifts'].keys()


@DATABASES
def test_a_replace_batch_reads_the_rota_once_and_its_undo_gives_back_every_field(h, work):
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4, leave_rate=0.15)
    before, check = rota_rows(h, w), stored(h, w)
    keys = [issue_key(f) for f in check['findings'] if f['code'] == 'UNAVAILABLE'][:10]
    h.client('coordinator')

    work['clear']()
    plan = preview_issues(h, w, keys)
    assert plan['replaceable']
    assert work['snapshots'] == 1, "One snapshot answers both the check's currency and the plan"

    work['clear']()
    done = command(h, 'issues.resolve', {'workspace_id': w['id'], 'action': 'replace', 'keys': keys,
        'reason': 'Resolve leave', 'plan_hash': plan['plan_hash']}, w)
    assert work['snapshots'] == 2, 'The rota before the batch and after it'
    assert work['projections'] == 1
    assert rota_rows(h, w) != before
    assert_projection_current(h, w)

    work['clear']()
    command(h, 'workspace.undo', {'reason': 'Undo the batch'}, done['workspace'], target=w['id'])
    assert work['projections'] == 1
    assert rota_rows(h, w) == before
    after = stored(h, w)
    assert same_check(after, check) and after['score'] == check['score'] and same_check(after, whole_check(h, w))
    assert_projection_current(h, w)


def test_a_replace_preview_still_refuses_a_check_that_is_out_of_date(h):
    """The one snapshot is this request's own: leave recorded after the check changes the issues, so the plan stops."""
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4, leave_rate=0.15)
    keys = [issue_key(f) for f in stored(h, w)['findings'] if f['code'] == 'UNAVAILABLE'][:3]
    with transaction(h.app.state.engine, write=True) as db:
        taken = {f['person_id'] for f in stored(h, w)['findings'] if f['code'] == 'UNAVAILABLE'}
        seat = db.scalar(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(
            m.Shift.workspace_id == w['id'], m.Assignment.person_id.not_in(taken)))
        if seat is None:
            seat = db.scalar(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(
                m.Shift.workspace_id == w['id'], m.Assignment.id.not_in(select(m.Assignment.id).join(
                    m.Availability, m.Availability.person_id == m.Assignment.person_id).where(
                    m.Availability.start < m.Assignment.end, m.Availability.end > m.Assignment.start))))
        db.add(m.Availability(person_id=seat.person_id, department_id=h.seed['department_id'], kind='recorded_leave',
            private_reason='Leave', recorded_by=h.seed['identities']['coordinator'], start=seat.start, end=seat.end))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    refused = preview_issues(h, w, keys, status=409)
    assert refused['error']['code'] == 'STALE_CHECK'


def test_a_preview_refuses_a_check_that_its_save_could_not_store(h, monkeypatch):
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4, leave_rate=0.15)
    payload, evaluate = {'workspace_id': w['id'], 'series_ids': recurring(h)}, planning.evaluate
    monkeypatch.setattr(planning, 'evaluate', lambda data, **options: {**evaluate(data, **options), '_rounds_pending': True})
    refused = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'series.expand', 'payload': payload, 'expected_revision': w['revision']})
    assert refused.status_code == 409 and refused.json()['error']['code'] == 'SUPERVISION_READ_ONLY'
    saved = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={
        'kind': 'series.expand', 'payload': payload, 'expected_revision': w['revision']})
    assert saved.status_code == 409 and saved.json()['error']['code'] == 'SUPERVISION_READ_ONLY'


def test_an_undo_that_finds_the_same_check_still_stamps_its_new_revision(h, monkeypatch):
    """With the clock standing still the check before and after can be equal: lists still get the rota's new stamp."""
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4, leave_rate=0.15)
    moment = m.now()
    monkeypatch.setattr(m, 'clock_now', lambda: moment)
    w = h.lifecycle(w, 'validate')['workspace']
    key = next(issue_key(f) for f in stored(h, w)['findings'] if f['severity'] == 'warning')
    done = command(h, 'issues.resolve', {'workspace_id': w['id'], 'action': 'accept', 'keys': [key], 'reason': 'Accept it'}, w)
    assert_projection_current(h, w)
    command(h, 'workspace.undo', {'reason': 'Undo it'}, done['workspace'], target=w['id'])
    assert_projection_current(h, w)


def test_a_metadata_flush_that_changes_no_check_input_projects_nothing(h, work):
    w = h.shift(h.workspace())['workspace']
    work['clear']()
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        assert row.validation
        row.name = 'Synthetic renamed rota'
    assert not work['projections']
    assert_projection_current(h, w)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        assert row.validation
        row.revision += 1
    assert work['projections'] == 2, 'One stored for the new revision, one computed by the comparison above'
    assert_projection_current(h, w)


def test_the_manifest_reads_each_different_duty_definition_once(h, monkeypatch):
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4)
    data = h.snapshot(w)
    skill = {'capability_id': 'skill-used', 'minimum': 1}
    data['grants'] = [{'id': f'grant-{name}', 'department_id': data['department']['id'], 'person_id': h.seed['people'][0],
        'capability_id': f'skill-{name}', 'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False} for name in ('used', 'unused')]
    data['capabilities'] = {f'skill-{name}': {'id': f'skill-{name}', 'department_id': data['department']['id'], 'active': True}
                            for name in ('used', 'unused')}
    # One session holds a newer copy of its type: a different definition of the same type is never skipped.
    last = data['shifts'][-1]
    last['type_snapshot'] = json.loads(json.dumps(last['type_snapshot']))
    last['type_snapshot']['definition']['requirements'] = [{'minimum': 1, 'capabilities': [skill]}]
    shifts = data['shifts']
    different = list(input_manifest.distinct_definitions(data, shifts))
    every = [validation.effective_type_definition(data, shift) for shift in shifts]
    assert len(shifts) == 30 and len(different) == 2
    assert all(definition in different for definition in every)
    granted = {'skill-used', 'skill-unused'}
    assert input_manifest.skill_dependencies(different, granted) == input_manifest.skill_dependencies(every, granted) == {'skill-used'}
    found = input_manifest.manifest(data)
    monkeypatch.setattr(input_manifest, 'distinct_definitions',
                        lambda data, shifts: (validation.effective_type_definition(data, shift) for shift in shifts))
    assert input_manifest.manifest(data) == found


@pytest.mark.parametrize('change', [
    {}, {'series_snapshot': None}, {'type_snapshot': {}}, {'type_snapshot': None},
    {'attributes': {'type_snapshot': 'series_snapshot', 'series_snapshot': {'id': 'x'}, 'name': '“é” "quoted" \\ \u2028'}},
    {'series_snapshot': {'id': 'series', 'name': '"type_snapshot":', 'definition': {'points': 1.0, 'days': []}}}])
def test_a_session_digest_from_kept_fragments_is_the_digest_of_its_whole_input(change):
    snapshot = {'id': 'type', 'department_id': 'd', 'name': 'left out', 'revision': 3, 'active': True, 'starts_on': '2020-01-01',
                'definition': {'requirements': [{'minimum': 1, 'maximum': None}], 'colour': '#fff', 'credit': 0.5}}
    row = {'id': 'session', 'revision': 1, 'workspace_id': 'w', 'start': '2026-10-01T06:00:00+00:00', 'attributes': {},
           'type_snapshot': snapshot, 'series_snapshot': {'id': 'series', 'definition': {'points': 1}}, 'service_ids': ['b', 'a'],
           'participants': [{'id': 'p2', 'person_id': 'y', 'segments': []}, {'id': 'p1', 'person_id': 'x', 'team_lead': True}], **change}
    fragments = {}
    for shift in (row, {**row, 'id': 'other'}, {**row, 'type_snapshot': {**snapshot, 'definition': {}}}):
        value = input_manifest.shift_input(shift)
        assert input_manifest.shift_digest(value, shift, fragments) == input_manifest.digest(value)


def test_identical_snapshot_texts_share_one_value_only_where_a_command_asks():
    texts = ['{"points": 1}', '{"points": 1}', '{"points": 1.0}', '{"points": true}', 'null', None]
    for held in (None, {}):
        rows = [{'type_snapshot': text, 'series_snapshot': text} for text in texts]
        for row in rows:
            snapshots._decode_definitions(row, held)
        assert json.dumps([row['type_snapshot'] for row in rows]) == '[{"points": 1}, {"points": 1}, {"points": 1.0}, {"points": true}, null, null]'
        assert (rows[0]['type_snapshot'] is rows[1]['type_snapshot']) is (held is not None)
        assert rows[0]['type_snapshot'] is not rows[2]['type_snapshot']


@DATABASES
def test_sessions_read_the_same_from_every_kind_of_row(h):
    w = h.shift(h.workspace())['workspace']
    with transaction(h.app.state.engine) as db:
        rows = select(m.Shift).where(m.Shift.workspace_id == w['id'])
        columns = [getattr(m.Shift, key) for key in m.Shift.__mapper__.column_attrs.keys()]
        expected = snapshots.shift_records(db, db.scalars(rows))
        assert expected[0]['type_snapshot']['definition'] and expected[0]['series_snapshot'] is None
        assert snapshots.shift_records(db, db.execute(rows.with_only_columns(*columns))) == expected
        assert snapshots.shift_records(db, db.execute(rows.with_only_columns(*columns)).mappings()) == expected
        assert snapshots.workspace_shifts(db, w['id']) == snapshots.full_shifts(db, w['id']) == expected


def test_json_ready_branches_are_kept_and_shared_dates_converted_everywhere():
    from datetime import datetime, timezone
    from packages.domain.serialization import json_value
    ready, dated = {'a': [1, {'b': None}]}, {'at': datetime(2026, 10, 1, tzinfo=timezone.utc), 'days': (date(2026, 10, 2),)}
    value = {'x': ready, 'y': [ready, dated, dated], 'z': {'deep': dated}}
    found = json_value(value, copy_containers=False)
    assert found == json_value(value) and json.dumps(found)
    assert found['x'] is ready and found['y'][0] is ready and isinstance(dated['at'], datetime)
    assert json_value(ready, copy_containers=False) is ready


@pytest.mark.parametrize('evidence', [[], [{'b': 1, 'a': 'é, "x"'}], [{'n': 2.0, 'd': {'z': None, 'y': [1, True]}}, {'n': 10}, {'n': 10}, {'a': ''}]])
def test_an_acknowledged_cause_keeps_its_evidence_hash(evidence):
    import hashlib
    from packages.domain.rota_summary import _evidence_hash
    recorded = json.dumps(sorted(evidence, key=lambda row: json.dumps(row, sort_keys=True)), sort_keys=True)
    assert _evidence_hash(evidence) == _evidence_hash(evidence[::-1]) == hashlib.sha256(recorded.encode()).hexdigest()


def copied_labels(node, flags):
    """The labels as they were worked out before: a full copy of the reply."""
    if isinstance(node, list):
        return [copied_labels(child, flags) for child in node]
    if not isinstance(node, dict):
        return node
    flagged = 'availability_id' in node and node.get('code') in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}
    result = {key: copied_labels(value, flags) for key, value in node.items() if not (flagged and key == 'leave')}
    if flagged:
        result['label'] = 'Unavailable'
        flags.append(result)
    return result


@pytest.mark.parametrize('mode', ['none', 'type', 'details'])
@pytest.mark.parametrize('own_only', [False, True])
def test_leave_labels_copy_only_what_can_carry_leave_and_never_change_the_source(monkeypatch, mode, own_only):
    from random import Random
    from types import SimpleNamespace
    from apps.api.services import leave_disclosure
    monkeypatch.setattr(leave_disclosure, 'current_request_parent', lambda *_: SimpleNamespace(leave_reason_display=mode))
    rng, actor = Random(4189), SimpleNamespace(department_id='d', person_id='p', permits=lambda *_: True)
    shared = {'name': 'One session shown many times', 'services': ['a', {'b': 1}]}
    leave = {'type': 'Annual', 'starts_on': '2026-10-01', 'ends_on': '2026-10-02', 'note': 'Private'}

    def node(depth):
        kind = rng.random()
        if depth == 0 or kind < .2:
            return rng.choice([None, 1, 'text', shared, [], {}])
        if kind < .45:
            return [node(depth - 1) for _ in range(rng.randint(0, 3))]
        value = {key: node(depth - 1) for key in rng.sample(['detail', 'items', 'overlap', 'person', 'x'], rng.randint(1, 4))}
        if rng.random() < .5:
            value['code'] = rng.choice(['UNAVAILABLE', 'EXTERNAL_ROTATION', 'TIME_OVERLAP', 'REST'])
        if rng.random() < .4:
            value['availability_id'] = rng.choice([None, 'absence'])
        if rng.random() < .5:
            value['leave'] = rng.choice([dict(leave), None, 'text', {}])
        return value
    copies = 0
    for _ in range(400):
        body = {'reply': node(5), 'session': shared, 'again': [shared, shared]}
        source = json.dumps(body)
        flags = []
        expected = leave_disclosure.sanitize_leave_details(copied_labels(body, flags), mode, mode != 'none' and not own_only)
        found = leave_disclosure.overlap_labels(None, actor, body, disclose=False, own_only=own_only)
        for flag in flags:
            if own_only:
                flag.pop('leave', None)
        assert json.dumps(found, sort_keys=True) == json.dumps(expected, sort_keys=True)
        assert json.dumps(body) == source, 'Stored evidence never changes with a reply'
        assert found['session'] is shared
        copies += found is not body
    assert copies > 200


NEWER_FORMATS = [
    {'strict_weekly_group': None}, {'strict_weekly_rounds': []}, {'weekly_rounds': {}}, {'rejected_rounds': 0},
    {'_rounds_pending': False}, {'name': 'weekly_staffing', 'proven_optimal': True}, {'settings': {'holder': None}},
    {'settings': {'within': 2}}, {'settings': {'mode': 'levelled'}}, {'settings': {'mode': 'maximum_gap'}},
    {'overtime_pins': ['pin']}, {'per_person': [{'settings': {'required_policy_ids': []}}]},
    {'kind': 'balance_goal', 'aim': RANKED_TURNS}, {'balance_goal': {'aim': RANKED_TURNS}},
    {'ranked_turns': {'decision': 1, 'pools': []}}, {'rejected_turns': {'decision': None, 'pools': {}}},
    {'_ranked_pending': True, 'engine_version': '1', 'findings': []}]


@pytest.mark.parametrize('value', NEWER_FORMATS)
@pytest.mark.parametrize('wrap', [lambda v: v, lambda v: [{'rows': ({'deep': [v]},)}], lambda v: {'a': 1, 'b': {'c': [None, v, 'x']}}])
def test_the_quick_format_walk_never_misses_what_the_guards_refuse(value, wrap):
    wrapped = wrap(value)
    assert (errors.incompatible_supervision(wrapped) or errors.ranked_turn_format(wrapped)
            or errors.incompatible_overtime_lines(wrapped))
    assert errors._may_be_newer_format(wrapped)
    with pytest.raises(errors.Problem) as refused:
        errors.require_compatible_formats(wrapped)
    assert refused.value.code in {'SUPERVISION_READ_ONLY', 'RANKED_TURNS_READ_ONLY', 'OVERTIME_LINE_LIMITS_READ_ONLY'}


@pytest.mark.parametrize('value', [
    None, 'weekly_rounds', {}, [], {'settings': None, 'per_person': None}, {'settings': {'mode': 'even'}}, {'overtime_pins': []},
    {'name': 'other', 'proven_optimal': True}, {'aim': 'even'}, {'ranked_turns': []}, {'_ranked_pending': True},
    {'status': 'retired', 'definition': {'kind': 'balance_goal', 'aim': RANKED_TURNS}}, {'per_person': [{'settings': {'required_policy_ids': None}}, 'text']},
    {'family': 'x', 'numbers': {}, 'setting_labels': {'settings': 'Settings', 'weekly_rounds': 'Rounds'}}])
def test_the_format_guards_still_accept_what_they_accepted(value):
    assert not (errors.incompatible_supervision(value) or errors.ranked_turn_format(value)
                or errors.incompatible_overtime_lines(value))
    errors.require_compatible_formats(value)


def test_the_quick_format_walk_knows_every_key_the_guards_read():
    """A guard that starts to read another key must be reflected in the quick walk, or that format would be stored."""
    import ast
    import inspect
    import textwrap
    read = set()
    for guard in (errors.incompatible_supervision, errors.ranked_turn_format, errors.incompatible_overtime_lines):
        body = ast.parse(textwrap.dedent(inspect.getsource(guard))).body[0].body[1:]
        read |= {node.value for part in body for node in ast.walk(part) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    beside = {'name', 'requested_work_at_source', 'requested_cover_at_source', 'weekly_staffing',  # with proven_optimal
              'holder', 'within', 'mode', 'levelled', 'maximum_gap', 'required_policy_ids',  # inside settings
              'balance_goal', 'kind', 'decision', 'pools', 'engine_version', 'findings',  # with aim or a report
              'family', 'numbers', 'setting_labels', 'setting_help', 'status', 'retired', 'definition'}  # only narrow a match
    assert read == errors._NEWER_FORMAT_HOLDERS | beside


def test_prepared_edits_restore_their_check_without_copying_it_under_the_writer(h, monkeypatch):
    from apps.api.services import planning_preparation
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4, leave_rate=0.15)
    copies = []
    monkeypatch.setattr(planning_preparation, 'deepcopy', lambda value: copies.append(value) or pytest.fail('copied a check'))
    added = command(h, 'series.expand', {'workspace_id': w['id'], 'series_ids': recurring(h)}, w)
    undone = command(h, 'workspace.undo', {'reason': 'Undo it'}, added['workspace'], target=w['id'])
    command(h, 'workspace.redo', {'reason': 'Redo it'}, undone['workspace'], target=w['id'])
    assert not copies and same_check(stored(h, w), whole_check(h, w))
    assert planning.command_compute is planning_preparation.command_compute


def test_an_edit_reuses_the_summary_of_the_check_the_last_edit_stored(h, monkeypatch):
    from packages.domain import rota_summary
    w, _ = department_draft(h, people_count=14, per_day=3, days=10, person_rules=4, leave_rate=0.15)
    monkeypatch.setattr(rota_summary, '_RECENT_SUMMARIES', type(rota_summary._RECENT_SUMMARIES)())
    calls, real = [], rota_summary.fix_list
    monkeypatch.setattr(rota_summary, 'fix_list', lambda check, *args, **kwargs: calls.append(check) or real(check, *args, **kwargs))
    key = next(issue_key(f) for f in stored(h, w)['findings'] if f.get('shift_id') and f.get('person_id'))
    done = command(h, 'issues.resolve', {'workspace_id': w['id'], 'action': 'unassign', 'keys': [key], 'reason': 'Free the place'}, w)
    assert len(calls) == 2, 'The check before the batch and the one after it, each once'
    calls.clear()
    command(h, 'workspace.undo', {'reason': 'Undo it'}, done['workspace'], target=w['id'])
    assert len(calls) == 1, 'Only the check that the Undo stores is new'
    assert_projection_current(h, w)
    assert len(rota_summary._RECENT_SUMMARIES) <= rota_summary._RECENT_LIMIT


def test_a_read_only_summary_equals_the_detached_one_and_never_changes_the_kept_one():
    from packages.domain.rota_summary import SummaryCache, rota_summary
    finding = {'code': 'REST', 'severity': 'warning', 'rule_id': 'rule', 'shift_id': 'session', 'person_id': 'person',
               'start': '2026-10-04T00:00:00Z'}
    check = {'fingerprint': 'same', 'valid': True, 'findings': [finding], 'evaluated_at': '2026-10-04T09:00:00+00:00',
             'coverage': [{'shift_id': 'session', 'required': 1, 'available_eligible': 1, 'status': 'covered'}]}
    cache, fresh = SummaryCache(), rota_summary(check, compact=True)
    cause = fresh['fix_list']['causes'][0]['id']
    states = [None, {'previous_ids': [], 'since': None},
              {'previous_ids': [cause], 'since': {'at': '2026-10-04T08:00:00+00:00', 'day': '2026-10-04', 'ids': ['earlier']}}]
    for state in [*states, *reversed(states)]:
        stamped = {**check, **({'fix_list_state': state} if state else {})}
        expected = rota_summary(stamped, compact=True)
        assert rota_summary(stamped, compact=True, cache=cache, read_only=True) == expected
        assert rota_summary(stamped, compact=True, cache=cache) == expected
    assert len(cache) == 1
    changed = {**check, 'findings': [{**finding, 'person_id': 'other'}]}
    assert rota_summary(changed, compact=True, cache=cache, read_only=True) == rota_summary(changed, compact=True)

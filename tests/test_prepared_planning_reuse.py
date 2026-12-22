"""Preparation reuses detached evidence; the writer still checks currency and authority."""
from collections import Counter
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from apps.api import snapshots
from apps.api.services import planning
from packages.contracts.schemas import ParticipantInput
from tests.test_backend_scale import post, scale_department
from tests.test_generation_apply_scale import completed_proposal
from tests.test_writer_preparation import writer_evaluations as writer_evaluations


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def harness(request):
    return request.getfixturevalue(request.param)


def edit_payload(workspace, shift, minutes=5):
    def moved(value):
        return (datetime.fromisoformat(value) + timedelta(minutes=minutes)).isoformat()
    return {'workspace_id': workspace['id'], 'shift_id': shift['id'],
            **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'attributes')},
            'end': moved(shift['end']), 'participants': [
                {key: moved(value) if key == 'end' else value for key, value in participant.items()
                 if key in ParticipantInput.model_fields} for participant in shift['participants']],
            'override_reason': 'Synthetic reviewed edit'}


@pytest.mark.parametrize('action', ['edit', 'undo', 'apply'])
def test_scale_preparation_acquires_inputs_outside_writer_once(harness, monkeypatch, writer_evaluations, action, request):
    h = harness
    workspace, data, additions, _ = scale_department(h, assigned=action != 'apply')
    shift = next(row for row in data['shifts'] if row['id'] in data['focus_ids'])
    if action == 'undo':
        workspace = post(h, 'shift.update', edit_payload(workspace, shift), shift['id'], workspace['revision'])['workspace']
    if action == 'apply':
        job = completed_proposal(h, workspace, additions)
    h.client('coordinator')
    writer_evaluations.clear()
    acquired, evaluations, sql, writer_dml = [], [], Counter(), Counter()
    original_snapshot, original_evaluate = snapshots._domain_snapshot, planning.evaluate

    def snapshot(db, *args, **kwargs):
        acquired.append(bool(db.connection().info.get('rota_write')))
        return original_snapshot(db, *args, **kwargs)

    def evaluate(data, **options):
        evaluations.append(1)
        return original_evaluate(data, **options)

    def statement(connection, _cursor, statement, *_):
        verb = statement.split()[0].upper()
        sql[verb] += 1
        if connection.info.get('rota_write') and verb in {'INSERT', 'UPDATE', 'DELETE'}:
            writer_dml[verb, statement.split()[2 if verb == 'INSERT' else 1]] += 1

    monkeypatch.setattr(snapshots, '_domain_snapshot', snapshot)
    monkeypatch.setattr(planning, 'evaluate', evaluate)
    event.listen(h.app.state.engine, 'before_cursor_execute', statement)
    try:
        if action == 'edit':
            result = post(h, 'shift.update', edit_payload(workspace, shift), shift['id'], workspace['revision'])
        elif action == 'undo':
            result = post(h, 'workspace.undo', {'reason': 'Restore the prior assignments'}, workspace['id'], workspace['revision'])
        else:
            result = post(h, 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                          'reason': 'Apply the reviewed proposal'}, revision=workspace['revision'])
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', statement)
    request.node.user_properties.append(('work', str({'snapshots': acquired, 'sql': dict(sql),
        'writer_dml': dict(writer_dml), 'writer_evaluations': writer_evaluations})))
    assert result['validation']['valid']
    assert not any(acquired), 'Snapshot acquisition must finish before the global writer'
    assert len(acquired) <= (3 if action == 'edit' else 1), acquired
    assert writer_dml['INSERT', 'assignments'] <= (3 if action == 'apply' else 1), writer_dml
    assert evaluations
    assert writer_evaluations and not any(writer_evaluations), 'Evaluation must finish before the global writer'
    if action == 'undo':
        restored = h.snapshot(result['workspace'])
        assert restored['shifts'] == data['shifts']
    # PostgreSQL adds per-transaction RLS set_config (4), writer lock (1), and live pg_notify (5 undo / 2 apply).
    pg_overhead = {'edit': 0, 'undo': 10, 'apply': 7}[action] if h.app.state.engine.dialect.name == 'postgresql' else 0
    # shortcut: target <=60 SELECTs (three preparation stages remain in edit); tighten when the follow-up lands
    assert sql['SELECT'] <= {'edit': 135, 'undo': 93, 'apply': 82}[action] + pg_overhead, dict(sql)


def test_replayed_snapshots_are_detached_and_equal_to_canonical_inputs(harness):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services.planning_preparation import bind, restore_replay
    h = harness
    workspace = h.shift(h.workspace())['workspace']
    plan = {'seed': m.uid(), 'at': m.now(), 'kind': 'shift.update', 'checks': []}
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        bind(db, plan)
        prepared = snapshots.domain_snapshot(db, row)
        assert prepared == snapshots._domain_snapshot(db, row)
    restore_replay(plan)
    assert plan['restored_snapshots']
    for _ in range(2):
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Workspace, workspace['id'])
            bind(db, plan, replay=True)
            replayed = snapshots.domain_snapshot(db, row)
            assert replayed == snapshots._domain_snapshot(db, row) == prepared
            replayed['people'].clear()
            replayed['shifts'].clear()
            assert not plan['restored_snapshots']


@pytest.mark.parametrize('step', ['restore_consumed', 'serialize'])
def test_a_snapshot_graph_is_never_restored_or_serialized_after_the_deadline(harness, monkeypatch, step):
    import pickle
    from apps.api import db as database, models as m
    from apps.api.db import transaction
    from apps.api.services.planning_preparation import bind
    from tests.test_bounded_checkout import _controlled_clock
    from tests.test_planner_preview_writer import PICKLE_EVENTS, _Recorded
    h = harness
    workspace = h.shift(h.workspace())['workspace']
    plan = {'seed': m.uid(), 'at': m.now(), 'kind': 'shift.update', 'checks': []}
    clock = _controlled_clock(monkeypatch)
    if step == 'restore_consumed':
        with transaction(h.app.state.engine) as db:
            bind(db, plan)
            snapshots.domain_snapshot(db, db.get(m.Workspace, workspace['id']))
        key, _, currency = plan['prepared_snapshots'][0]
        plan['prepared_snapshots'][0] = (key, pickle.dumps(_Recorded('snapshot')), currency)
        # A retried replay: the attempt before it consumed the restored graph, so this one would deserialize it.
        plan['restored_snapshots'] = {}
        matches = snapshots.prepared_event_currency_matches

        def currency_check_uses_up_the_time(*args, **kwargs):
            matched = matches(*args, **kwargs)
            clock.offset += 60
            return matched

        monkeypatch.setattr(snapshots, 'prepared_event_currency_matches', currency_check_uses_up_the_time)
    else:
        acquire = snapshots._domain_snapshot

        def acquisition_uses_up_the_time(*args, **kwargs):
            acquire(*args, **kwargs)
            clock.offset += 60
            return _Recorded('snapshot')

        monkeypatch.setattr(snapshots, '_domain_snapshot', acquisition_uses_up_the_time)
    PICKLE_EVENTS.clear()
    with pytest.raises(database.DatabaseWriteTimeout):
        with transaction(h.app.state.engine, deadline=clock.monotonic() + 30) as db:
            bind(db, plan, replay=step == 'restore_consumed')
            snapshots.domain_snapshot(db, db.get(m.Workspace, workspace['id']))
    # Nothing was deserialized or serialized once the time was gone, and no late graph was kept.
    assert PICKLE_EVENTS == []
    if step == 'serialize':
        assert plan['prepared_snapshots'] == {}


def test_writer_reuses_each_opening_basis_without_reusing_the_other(harness, monkeypatch):
    from apps.api import models as m
    from apps.api.db import transaction

    h = harness
    draft = h.shift(h.workspace())['workspace']
    acquired = []
    original = snapshots._domain_snapshot

    def acquire(db, workspace, **kwargs):
        acquired.append(kwargs['current_openings'])
        return original(db, workspace, **kwargs)

    monkeypatch.setattr(snapshots, '_domain_snapshot', acquire)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, draft['id'])
        shared = snapshots._fingerprint_shared_inputs(db, row)
        for check_live in (False, True, False, True):
            data = snapshots.domain_snapshot(db, row, shared_inputs=shared, current_openings=check_live)
            assert ('_current_openings' in data) is check_live
    assert acquired == [False, True]


def test_preconditioned_edit_replays_the_same_snapshot_sequence(harness, monkeypatch):
    from uuid import uuid4
    h = harness
    workspace = h.shift(h.workspace())['workspace']
    shift = h.detail(workspace)['shifts'][0]
    command = {'kind': 'shift.update', 'target_id': shift['id'], 'expected_revision': workspace['revision'],
               'payload': edit_payload(workspace, shift)}
    client = h.client('coordinator')
    preview = client.post('/api/planner/preview', json=command)
    assert preview.status_code == 200, preview.text
    acquired, original_snapshot = [], snapshots._domain_snapshot
    def snapshot(db, *args, **kwargs):
        acquired.append(bool(db.connection().info.get('rota_write')))
        return original_snapshot(db, *args, **kwargs)
    monkeypatch.setattr(snapshots, '_domain_snapshot', snapshot)

    reads = []

    def counted(reader):
        def read_shifts(db, workspace_id):
            if workspace_id == workspace['id']:
                reads.append(bool(db.connection().info.get('rota_write')))
            return reader(db, workspace_id)
        return read_shifts

    # Session content is read through the typed projection, or the ORM view when autoflush is off.
    monkeypatch.setattr(snapshots, 'full_shifts', counted(snapshots.full_shifts))
    monkeypatch.setattr(snapshots, 'workspace_shifts', counted(snapshots.workspace_shifts))
    monkeypatch.setattr(planning, 'workspace_shifts', counted(planning.workspace_shifts))
    applied = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        **command, 'expected_fingerprint': preview.json()['source_fingerprint']})
    assert applied.status_code == 200, applied.text
    assert acquired and not any(acquired)
    assert 0 < len(reads) <= 2, reads


@pytest.mark.parametrize('source', ['organisation', 'availability', 'department', 'workspace', 'baseline'])
def test_prepared_snapshot_rejects_changed_source_currency(harness, source):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.errors import Problem
    from apps.api.services.planning_preparation import bind
    h = harness
    workspace = h.shift(h.workspace())['workspace']
    plan = {'seed': m.uid(), 'at': m.now(), 'kind': 'shift.update', 'checks': []}
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        bind(db, plan)
        snapshots.domain_snapshot(db, row)
    if source == 'baseline':
        workspace = h.refresh_draft_baseline(workspace)
    else:
        with transaction(h.app.state.engine, write=True) as db:
            if source in {'organisation', 'availability'}:
                row = db.get(m.Organisation, h.seed['organisation_id'])
                field = 'input_revision' if source == 'organisation' else 'availability_revision'
            elif source == 'department':
                row, field = db.get(m.Department, h.seed['department_id']), 'catalogue_revision'
            else:
                row, field = db.get(m.Workspace, workspace['id']), 'content_revision'
            setattr(row, field, getattr(row, field) + 1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        bind(db, plan, replay=True)
        with pytest.raises(Problem) as error:
            snapshots.domain_snapshot(db, row)
        assert error.value.code == 'STALE_INPUTS'


def test_summary_cache_checks_actual_findings_and_acceptances_and_returns_detached_values():
    from copy import deepcopy
    from packages.domain.rota_summary import rota_summary
    check = {'fingerprint': 'same', 'valid': True, 'findings': [], 'coverage': [
        {'shift_id': 'session', 'required': 2, 'available_eligible': 2, 'status': 'covered'}]}
    cache = {}
    first = rota_summary(check, cache=cache)
    first['fix_list']['causes'].clear()
    assert rota_summary(check, cache=cache) == rota_summary(check)
    updated = {**check, 'findings': [{'code': 'REST', 'severity': 'warning', 'rule_id': 'rule',
                                    'shift_id': 'session', 'person_id': 'person', 'start': '2026-10-04T00:00:00Z'}]}
    accepted = {'REST|rule|session|person|2026-10-04T00:00:00Z'}
    assert rota_summary(updated, cache=cache) == rota_summary(updated)
    assert rota_summary(updated, accepted_issues=accepted, cache=cache) == rota_summary(updated, accepted_issues=accepted)
    assert rota_summary(updated, compact=True, cache=cache) == rota_summary(updated, compact=True)
    scoped = {**updated, 'scope': 'command_changes', '_command_scope': {'shifts': {'session'}, 'people': {'person'}}}
    assert rota_summary(scoped, cache=cache) == rota_summary(scoped)
    frozen = deepcopy(rota_summary(updated, cache=cache))
    rota_summary(updated, cache=cache)['findings'].clear()
    assert rota_summary(updated, cache=cache) == frozen


def test_summary_cache_reuses_a_restamped_check_and_reports_its_own_times():
    from packages.domain.rota_summary import rota_summary
    finding = {'code': 'REST', 'severity': 'warning', 'rule_id': 'rule', 'shift_id': 'session', 'person_id': 'person',
               'start': '2026-10-04T00:00:00Z'}
    def stamped(at, baseline_id='base-1', state=...):
        check = {'fingerprint': 'same', 'valid': True, 'findings': [finding], 'evaluated_at': at,
                 'input_manifest': {'token': 'same', 'dirty_hint': {'baseline': [baseline_id, 'hash']}},
                 'coverage': [{'shift_id': 'session', 'required': 1, 'available_eligible': 1, 'status': 'covered'}]}
        if state is ...:
            check['fix_list_state'] = {'previous_ids': [], 'since': {'at': at, 'day': '2026-10-04', 'ids': []}}
        elif state is not None:
            check['fix_list_state'] = state
        return check
    initial = stamped('2026-10-04T09:00:00+00:00', 'base-prep', state=None)
    prepared = stamped('2026-10-04T09:00:00+00:00', 'base-prep')
    final = stamped('2026-10-04T09:01:00+00:00', 'base-writer')
    cache = {}
    assert rota_summary(initial, compact=True, cache=cache) == rota_summary(initial, compact=True)
    assert rota_summary(prepared, compact=True, cache=cache) == rota_summary(prepared, compact=True)
    reused = rota_summary(final, compact=True, cache=cache)
    assert len(cache) == 1, 'Only check times, delta receipts and baseline hint differ, so Fix list is reused'
    assert reused == rota_summary(final, compact=True)
    assert reused['fix_list']['summary']['checked_at'] == '2026-10-04T09:01:00Z'
    assert reused['fix_list']['summary']['since']['at'] == final['fix_list_state']['since']['at']
    assert reused['fix_list']['causes'][0]['new'] is True
    cause_id = reused['fix_list']['causes'][0]['id']
    other_day = stamped('2026-10-05T09:01:00+00:00', 'base-writer', state={
        'previous_ids': [cause_id], 'since': {'at': '2026-10-05T08:00:00+00:00', 'day': '2026-10-05', 'ids': ['earlier']}})
    projected = rota_summary(other_day, compact=True, cache=cache)
    assert projected == rota_summary(other_day, compact=True)
    assert projected['fix_list']['causes'][0]['new'] is False
    assert projected['fix_list']['summary']['since'] == {'at': '2026-10-05T08:00:00+00:00', 'cleared': 1, 'new': 1}
    assert len(cache) == 1
    with_limits = {**final, 'fix_list_state': {**final['fix_list_state'], 'assignment_limits': {'rule|person': 'chg-1'}}}
    assert rota_summary(with_limits, compact=True, cache=cache) == rota_summary(with_limits, compact=True)
    assert len(cache) == 2


def test_create_summarises_its_check_once_outside_the_writer(harness, monkeypatch):
    """The writer re-stamps the prepared check; its Fix list, context and stored list projection reuse preparation."""
    from sqlalchemy import select
    from apps.api import commands, models as m
    from apps.api.db import transaction
    from packages.domain import rota_summary
    from tests.clock_support import freeze_clock
    h = harness
    h.client('coordinator')
    at = freeze_clock(monkeypatch)
    clock = [at]
    freeze_clock(monkeypatch, lambda: clock[0])
    writing, summaries, contexts = [False], [], []
    retry_write, fix_list, fix_context = commands.retry_write, rota_summary.fix_list, rota_summary.fix_list_context

    def writer(*args, **kwargs):
        clock[0], writing[0] = at + timedelta(minutes=1), True
        try:
            return retry_write(*args, **kwargs)
        finally:
            writing[0] = False

    def counted_fix_list(*args, **kwargs):
        summaries.append(writing[0])
        return fix_list(*args, **kwargs)

    def counted_context(*args, **kwargs):
        contexts.append(writing[0])
        return fix_context(*args, **kwargs)

    monkeypatch.setattr(commands, 'retry_write', writer)
    monkeypatch.setattr(rota_summary, 'fix_list', counted_fix_list)
    monkeypatch.setattr(rota_summary, 'fix_list_context', counted_context)
    reply = post(h, 'workspace.create', {'name': 'Summary reuse', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})
    assert summaries == [False], summaries
    assert contexts == [False], contexts
    with transaction(h.app.state.engine) as db:
        evaluated_at = db.get(m.Workspace, reply['workspace']['id']).validation['evaluated_at']
        stored = db.scalar(select(m.WorkspaceReadProjection.value).where(
            m.WorkspaceReadProjection.workspace_id == reply['workspace']['id'],
            m.WorkspaceReadProjection.kind == 'stored_check'))
    assert evaluated_at == clock[0].isoformat()
    summary = stored['health']['summary']['fix_list']['summary']
    assert summary['checked_at'] == rota_summary.checked_at({'evaluated_at': evaluated_at})
    assert summary['since']['at'] == evaluated_at


def test_create_with_series_skips_template_manifest_and_writer_deepcopy(harness, monkeypatch):
    """Recurring draft creation skips throwaway template manifests and restores its prepared check before the writer."""
    from datetime import date
    from apps.api import commands, models as m
    from apps.api.db import transaction
    from apps.api.services import planning_preparation
    from packages.contracts.schemas import SeriesDefinition
    from packages.domain import input_manifest, rota_summary
    h = harness
    with transaction(h.app.state.engine, write=True) as db:
        series = m.RecurringSeries(department_id=h.seed['department_id'], name='Synthetic create reuse series',
            assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], starts_on=date(2026, 10, 4),
            definition=SeriesDefinition(timezone='Etc/GMT-2', anchor=date(2026, 10, 4), service_ids=[h.seed['services'][0]],
                days=[{'weekday': 6, 'start_time': '08:00', 'end_time': '12:00'}],
                default_person_ids=[h.seed['people'][0]]).model_dump(mode='json'))
        db.add(series)
        db.flush()
        series_id = series.id
    h.client('coordinator')
    writing, manifests, summaries, writer_deepcopies = [False], [], [], []
    retry_write, real_manifest, real_fix_list, real_deepcopy = (
        commands.retry_write, input_manifest.manifest, rota_summary.fix_list, planning_preparation.deepcopy)

    def writer(*args, **kwargs):
        writing[0] = True
        try:
            return retry_write(*args, **kwargs)
        finally:
            writing[0] = False

    def counted_manifest(*args, **kwargs):
        manifests.append(writing[0])
        return real_manifest(*args, **kwargs)

    def counted_fix_list(*args, **kwargs):
        summaries.append(writing[0])
        return real_fix_list(*args, **kwargs)

    def counted_deepcopy(*args, **kwargs):
        if writing[0]:
            writer_deepcopies.append(True)
        return real_deepcopy(*args, **kwargs)

    monkeypatch.setattr(commands, 'retry_write', writer)
    monkeypatch.setattr(input_manifest, 'manifest', counted_manifest)
    monkeypatch.setattr(rota_summary, 'fix_list', counted_fix_list)
    monkeypatch.setattr(planning_preparation, 'deepcopy', counted_deepcopy)
    reply = post(h, 'workspace.create', {'name': 'Series reuse', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                                         'series_ids': [series_id]})
    assert reply['setup']['created'] == 1
    assert summaries == [False], summaries
    # Once in preparation and once under the writer; never for template_data or external-schedule reuse.
    assert manifests == [False, True], manifests
    assert writer_deepcopies == [], writer_deepcopies


def test_pure_person_quota_scope_cache_matches_uncached_across_date_boundaries(monkeypatch):
    """Per-evaluation scope, type-definition and series caches match uncached results across dated transitions."""
    from packages.domain import conditions, recurrence, validation
    from packages.domain.time import aware
    base = {
        'organisation': {'timezone': 'UTC'},
        'categories': {'cat-a': {'id': 'cat-a', 'active': True}, 'cat-b': {'id': 'cat-b', 'active': True}},
        'capabilities': {}, 'programmes': {}, 'cohorts': {}, 'rotation_types': {}, 'policies': [],
        'people': {'p1': {'id': 'p1', 'tags': ['day']}},
        'memberships': [
            {'person_id': 'p1', 'category_id': 'cat-a', 'starts_on': '2026-10-01', 'ends_on': '2026-10-10', 'active': True},
            {'person_id': 'p1', 'category_id': 'cat-b', 'starts_on': '2026-10-10', 'ends_on': '2026-10-31', 'active': True},
        ],
        'grants': [], 'programme_memberships': [], 'rotations': [], 'eligibilities': [],
        'types': {'t1': {'id': 't1', 'department_id': 'd1', 'definition': {'requirements': [{'minimum': 1}]}}},
    }
    cached = {**base, '_person_rows': validation.index_person_rows(base), '_scope_matches_cache': {},
              '_line_index_cache': {}, '_person_dates_cache': {}, '_categories_cache': {},
              '_series_candidate_cache': {}, '_participation_cache': {}}
    dated_scope = {'conditions': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['cat-a']}]}}
    static_scope = {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': ['p1']}]}}
    windows = [
        ('s1', '2026-10-04T08:00:00Z', '2026-10-04T16:00:00Z', True),
        ('s2', '2026-10-05T08:00:00Z', '2026-10-05T16:00:00Z', True),
        ('s3', '2026-10-09T20:00:00Z', '2026-10-10T04:00:00Z', False),  # straddles membership change midnight
        ('s4', '2026-10-10T08:00:00Z', '2026-10-10T16:00:00Z', False),
        ('s5', '2026-10-11T08:00:00Z', '2026-10-11T16:00:00Z', False),
    ]
    segment_calls = []
    real_segments = conditions.scope_segments
    def counted_segments(*args, **kwargs):
        segment_calls.append((args[1], args[4], args[5]))
        return real_segments(*args, **kwargs)
    monkeypatch.setattr(conditions, 'scope_segments', counted_segments)
    for sid, lo, hi, expected in windows:
        shift = {'id': sid, 'assignment_type_id': 't1', 'service_ids': [], 'location_id': None, 'start': lo, 'end': hi,
                 'type_snapshot': base['types']['t1'], 'series_snapshot': {'definition': {'usual_assignees_fixed': False}}}
        a, b = aware(lo), aware(hi)
        assert conditions.scope_matches_throughout(cached, dated_scope, 'p1', shift, a, b, rotation_at=a) is expected
        assert conditions.scope_matches_throughout(base, dated_scope, 'p1', shift, a, b, rotation_at=a) is expected
        assert conditions.scope_matches_throughout(cached, static_scope, 'p1', shift, a, b, rotation_at=a) is True
        assert recurrence.series_candidate_allowed(cached, shift, 'p1') is True
        assert recurrence.series_candidate_allowed(base, shift, 'p1') is True
    # s2 reuses s1's interval and s5 reuses s4's interval; static_scope runs once across all 5 shifts.
    cached_dated = [c for c in segment_calls if c[0] is dated_scope]
    cached_static = [c for c in segment_calls if c[0] is static_scope]
    assert len(cached_dated) == 3 + len(windows), len(cached_dated)
    assert len(cached_static) == 1, len(cached_static)
    # Read-only view returns the cached dict while effective_type_definition keeps its 3-tuple memo and stays detached.
    shift = {'id': 's1', 'assignment_type_id': 't1', 'type_snapshot': base['types']['t1']}
    detached = validation.effective_type_definition(cached, shift)
    detached['requirements'].append({'minimum': 99})
    assert validation._effective_type_definition_view(cached, shift)['requirements'] == [{'minimum': 1}]
    assert validation.effective_type_definition(cached, shift)['requirements'] == [{'minimum': 1}]
    assert all(len(entry) == 3 for entry in cached['_line_index_cache']['effective_type_definitions'].values())


def test_create_recomputes_fix_list_context_after_concurrent_person_rename(harness, monkeypatch):
    """A concurrent person rename between preparation and writer invalidates fix_list_context reuse."""
    from sqlalchemy import select
    from apps.api import commands, models as m
    from apps.api.db import transaction
    from packages.domain import rota_summary
    h = harness
    pid = h.seed['people'][0]
    h.client('coordinator')
    writing, contexts, renamed = [False], [], [False]
    retry_write, fix_context = commands.retry_write, rota_summary.fix_list_context

    def writer(*args, **kwargs):
        if not renamed[0]:
            renamed[0] = True
            current = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == pid)
            h.command('admin', 'catalogue.update', {
                'catalogue': 'people', 'reason': 'Concurrent synthetic person rename',
                'value': {**{k: v for k, v in current.items() if k in ('active', 'colour', 'short_code', 'title', 'tags')},
                          'display_name': 'Renamed Clinician'}}, pid, current['revision'])
        writing[0] = True
        try:
            return retry_write(*args, **kwargs)
        finally:
            writing[0] = False

    def counted_context(*args, **kwargs):
        contexts.append(writing[0])
        return fix_context(*args, **kwargs)

    monkeypatch.setattr(commands, 'retry_write', writer)
    monkeypatch.setattr(rota_summary, 'fix_list_context', counted_context)
    reply = post(h, 'workspace.create', {'name': 'Concurrent rename', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})
    assert True in contexts, contexts
    # Command replies never carry the private Fix list context; the stored check must hold the renamed person.
    assert 'fix_list_context' not in reply['validation']
    with transaction(h.app.state.engine) as db:
        stored_validation = db.get(m.Workspace, reply['workspace']['id']).validation
        stored_proj = db.scalar(select(m.WorkspaceReadProjection.value).where(
            m.WorkspaceReadProjection.workspace_id == reply['workspace']['id'],
            m.WorkspaceReadProjection.kind == 'stored_check'))
    assert stored_validation['fix_list_context']['people'][pid] == 'Renamed Clinician'
    assert stored_proj['checked'] is True
    assert stored_proj['evaluated_at'] == stored_validation['evaluated_at']


def test_condition_memo_bounds_transient_wrappers_across_repeated_trials():
    """Repeated trials creating fresh scope and tree wrappers stay bounded inside _line_index_cache."""
    from packages.domain import conditions, validation
    from packages.domain.time import aware
    base = {
        'organisation': {'timezone': 'UTC'}, 'categories': {}, 'capabilities': {},
        'programmes': {}, 'cohorts': {}, 'rotation_types': {}, 'policies': [],
        'people': {'p1': {'id': 'p1', 'tags': []}}, 'memberships': [],
        'grants': [], 'programme_memberships': [], 'rotations': [], 'eligibilities': [],
    }
    line_cache = {}
    cached = {**base, '_person_rows': validation.index_person_rows(base),
              '_line_index_cache': line_cache, '_scope_matches_cache': {}, '_person_dates_cache': {}}
    a, b = aware('2026-10-04T08:00:00Z'), aware('2026-10-04T12:00:00Z')
    shift = {'id': 's1', 'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z'}
    for n in range(conditions.MAX_CONDITION_MEMO + 250):
        tree = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': ['p1']}]}
        scope = {'conditions': tree}
        assert conditions.selector_dependencies(cached['policies'], tree, line_cache) == ([], [])
        assert conditions.scope_matches_throughout(cached, scope, 'p1', shift, a, b, rotation_at=a) is True
    assert len(line_cache['no_selector_trees']) <= conditions.MAX_CONDITION_MEMO
    assert len(line_cache['scope_meta']) <= conditions.MAX_CONDITION_MEMO


def test_cached_domain_scope_and_series_checks_match_uncached_edge_cases():
    """Cached scope and series checks match uncached across rotations, parent dates, eligibility, safety tags and trainees."""
    from packages.domain import conditions, recurrence, validation
    from packages.domain.time import aware
    base = {
        'organisation': {'timezone': 'UTC'},
        'categories': {
            'cat-staff': {'id': 'cat-staff', 'active': True},
            'cat-trainee': {'id': 'cat-trainee', 'active': True},
        },
        'capabilities': {},
        'programmes': {'prog-1': {'id': 'prog-1', 'active': True, 'starts_on': '2026-10-01', 'ends_on': '2026-10-14'}},
        'cohorts': {'coh-1': {'id': 'coh-1', 'programme_id': 'prog-1', 'active': True, 'starts_on': '2026-10-01', 'ends_on': '2026-10-12'}},
        'rotation_types': {'rt-1': {'id': 'rt-1', 'active': True, 'starts_on': '2026-10-01', 'ends_on': '2026-10-11'}},
        'policies': [],
        'people': {
            'usual': {'id': 'usual', 'tags': ['draft-tag']},
            'staff': {'id': 'staff', 'tags': ['other']},
            'trainee': {'id': 'trainee', 'tags': []},
        },
        'memberships': [
            {'person_id': 'usual', 'category_id': 'cat-staff', 'starts_on': '2026-10-01', 'ends_on': '2026-10-31', 'active': True},
            {'person_id': 'staff', 'category_id': 'cat-staff', 'starts_on': '2026-10-01', 'ends_on': '2026-10-31', 'active': True},
            {'person_id': 'trainee', 'category_id': 'cat-trainee', 'starts_on': '2026-10-01', 'ends_on': '2026-10-31', 'active': True},
        ],
        'grants': [],
        'programme_memberships': [
            {'person_id': 'usual', 'programme_id': 'prog-1', 'starts_on': '2026-10-01', 'ends_on': '2026-10-20', 'active': True},
        ],
        'rotations': [
            {'person_id': 'usual', 'cohort_id': 'coh-1', 'rotation_type_id': 'rt-1',
             'starts_on': '2026-10-05', 'ends_on': '2026-10-15', 'active': True},
        ],
        'eligibilities': [
            {'person_id': 'usual', 'service_id': 'svc-1', 'starts_on': '2026-10-08', 'ends_on': '2026-10-13', 'active': True},
        ],
        'types': {
            't-sup': {'id': 't-sup', 'department_id': 'd1', 'definition': {
                'requirements': [{'minimum': 1}],
                'supervision': {'trainee_category_ids': ['cat-trainee'], 'capability_id': 'sup-cap',
                                'trainees_per_supervisor': 1, 'require_pairing': False},
            }},
        },
        '_current_safety_scope_inputs': {
            '_safety_person_tags': {'usual': {'tags': ['live-safety-tag']}, 'staff': {'tags': []}, 'trainee': {'tags': []}},
            'categories': {'cat-staff': {'id': 'cat-staff', 'active': True}},
        },
    }
    cached = {**base, '_person_rows': validation.index_person_rows(base), '_scope_matches_cache': {},
              '_line_index_cache': {}, '_person_dates_cache': {}, '_categories_cache': {},
              '_series_candidate_cache': {}, '_participation_cache': {}}
    scopes = [
        {'conditions': {'match': 'all', 'conditions': [{'field': 'cohort_ids', 'op': 'any', 'values': ['coh-1']}]}},
        {'conditions': {'match': 'all', 'conditions': [{'field': 'rotation_type_ids', 'op': 'any', 'values': ['rt-1']}]}},
        {'conditions': {'match': 'all', 'conditions': [{'field': 'programme_ids', 'op': 'any', 'values': ['prog-1']}]}},
        {'conditions': {'match': 'all', 'conditions': [{'field': 'eligible_service_ids', 'op': 'any', 'values': ['svc-1']}]}},
        {'conditions': {'match': 'all', 'conditions': [{'field': 'tags', 'op': 'any', 'values': ['draft-tag']}]}},
        {'_current_safety_scope': True, 'conditions': {'match': 'all', 'conditions': [{'field': 'tags', 'op': 'any', 'values': ['live-safety-tag']}]}},
        {'_current_safety_scope': True, 'conditions': {'match': 'all', 'conditions': [{'field': 'tags', 'op': 'any', 'values': ['draft-tag']}]}},
    ]
    windows = [
        ('s1', '2026-10-04T08:00:00Z', '2026-10-04T12:00:00Z'),
        ('s2', '2026-10-05T08:00:00Z', '2026-10-05T12:00:00Z'),
        ('s3', '2026-10-07T22:00:00Z', '2026-10-08T02:00:00Z'),
        ('s4', '2026-10-09T08:00:00Z', '2026-10-09T12:00:00Z'),
        ('s5', '2026-10-10T22:00:00Z', '2026-10-11T02:00:00Z'),
        ('s6', '2026-10-11T08:00:00Z', '2026-10-11T12:00:00Z'),
        ('s7', '2026-10-11T22:00:00Z', '2026-10-12T02:00:00Z'),
        ('s8', '2026-10-12T08:00:00Z', '2026-10-12T12:00:00Z'),
        ('s9', '2026-10-12T22:00:00Z', '2026-10-13T02:00:00Z'),
        ('s10', '2026-10-13T22:00:00Z', '2026-10-14T02:00:00Z'),
        ('s11', '2026-10-14T08:00:00Z', '2026-10-14T12:00:00Z'),
    ]
    for sid, lo, hi in windows:
        shift = {'id': sid, 'assignment_type_id': 't-sup', 'service_ids': ['svc-1'], 'location_id': None,
                 'start': lo, 'end': hi, 'type_snapshot': base['types']['t-sup'],
                 'series_snapshot': {'definition': {'usual_assignees_fixed': True, 'default_person_ids': ['usual']}}}
        a, b = aware(lo), aware(hi)
        for scope in scopes:
            expected = conditions.scope_matches_throughout(base, scope, 'usual', shift, a, b, rotation_at=a)
            assert conditions.scope_matches_throughout(cached, scope, 'usual', shift, a, b, rotation_at=a) is expected
            assert conditions.scope_matches_throughout(cached, scope, 'usual', shift, a, b, rotation_at=a) is expected
        for pid, expected_allowed in (('usual', True), ('staff', False), ('trainee', True)):
            assert recurrence.series_candidate_allowed(base, shift, pid) is expected_allowed
            assert recurrence.series_candidate_allowed(cached, shift, pid) is expected_allowed
            assert recurrence.series_candidate_allowed(cached, shift, pid) is expected_allowed


def test_create_with_series_preserves_external_bookings_fairness_history_and_writer_retry(harness, monkeypatch):
    """Recurring creation keeps external overlap checks, fairness history and writer retry replay fallback."""
    from datetime import date
    from sqlalchemy.exc import OperationalError
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services import planning_preparation
    from packages.contracts.schemas import SeriesDefinition
    from packages.domain.score import schedule_score
    from packages.domain.validation import evaluate
    h = harness
    p0, p1 = h.seed['people'][0], h.seed['people'][1]
    # Publish an overlapping period with booked duties for p0 to supply external bookings and fairness history.
    prior = h.workspace(name='Published prior', start='2026-09-27', end='2026-10-05')
    prior = h.shift(prior, people=[{'person_id': p0, 'start': '2026-10-01T08:00:00+02:00',
                                    'end': '2026-10-01T12:00:00+02:00'}],
                    start='2026-10-01T08:00:00+02:00', end='2026-10-01T12:00:00+02:00')['workspace']
    prior = h.shift(prior, people=[{'person_id': p0, 'start': '2026-10-04T08:00:00+02:00',
                                    'end': '2026-10-04T12:00:00+02:00'}],
                    start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00')['workspace']
    h.publish(prior)
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'period': 'month'},
             {}, severity='advisory')
    with transaction(h.app.state.engine, write=True) as db:
        series = m.RecurringSeries(department_id=h.seed['department_id'], name='Synthetic overlap fairness series',
            assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], starts_on=date(2026, 10, 4),
            definition=SeriesDefinition(timezone='Etc/GMT-2', anchor=date(2026, 10, 4), service_ids=[h.seed['services'][0]],
                days=[{'weekday': 6, 'start_time': '08:00', 'end_time': '12:00'}],
                # Flexible usual assignees take the booking check; fixed ones are always placed.
                default_person_ids=[p0, p1], usual_assignees_fixed=False).model_dump(mode='json'))
        db.add(series)
        db.flush()
        series_id = series.id
    h.client('coordinator')
    attempts, real_compute = [0], planning_preparation.command_compute

    def fail_once_after_consuming_restored(db, *args, **kwargs):
        result = real_compute(db, *args, **kwargs)
        state = db.info.get('_planning_preparation')
        if state is not None and state.get('replay'):
            attempts[0] += 1
            if attempts[0] == 1:
                raise OperationalError('simulated transient write retry', {}, Exception('database is locked'))
        return result

    monkeypatch.setattr(planning_preparation, 'command_compute', fail_once_after_consuming_restored)
    monkeypatch.setattr(planning, 'command_compute', fail_once_after_consuming_restored)
    reply = post(h, 'workspace.create', {'name': 'Series overlap retry', 'starts_on': '2026-10-04',
                                         'ends_on': '2026-10-18', 'series_ids': [series_id]})
    assert attempts[0] == 2, attempts
    assert reply['setup']['created'] == 2
    assert any(row['person_id'] == p0 and row['code'] == 'TIME_OVERLAP' for row in reply['template_skipped'])
    canonical = h.snapshot(reply['workspace'])
    assert canonical.get('fairness_history')
    checked = evaluate(canonical)
    validation_stored = h.detail(reply['workspace'])['workspace']['validation']
    for key in ('valid', 'findings', 'goals', 'coverage'):
        assert validation_stored[key] == checked[key]
    assert validation_stored['score'] == schedule_score(canonical, checked)


@pytest.mark.parametrize('change_proposal', [False, True])
def test_apply_keeps_the_complete_proposal_guard(harness, monkeypatch, change_proposal):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services import generation_reconciliation, jobs

    h = harness
    workspace = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    job = completed_proposal(h, workspace, [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}])
    original_prepare = generation_reconciliation.solve_selection
    original_hash = generation_reconciliation.snapshot_hash
    original_copy = generation_reconciliation.deepcopy
    proposal_hashes = []
    proposal_copies = []

    def track_hash(value):
        if isinstance(value, dict) and 'additions' in value and 'status' in value:
            proposal_hashes.append(value)
        return original_hash(value)

    def track_copy(value):
        if isinstance(value, dict) and 'additions' in value and 'status' in value:
            proposal_copies.append(1)
        return original_copy(value)

    def prepared(**inputs):
        plan = original_prepare(**inputs)
        if change_proposal:
            with transaction(h.app.state.engine, write=True) as write:
                row = write.get(m.Job, job['id'])
                # Change retained evidence alone, leaving the revision and selected placements intact.
                row.result = {**row.result, 'candidate_evidence': [{'shift_id': shift['id']}]}
        return plan

    monkeypatch.setattr(generation_reconciliation, 'solve_selection', prepared)
    monkeypatch.setattr(generation_reconciliation, 'snapshot_hash', track_hash)
    monkeypatch.setattr(generation_reconciliation, 'deepcopy', track_copy)
    monkeypatch.setattr(jobs, 'snapshot_hash', track_hash)
    result = post(h, 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                  'reason': 'Apply with current proposal evidence'}, revision=workspace['revision'])
    if change_proposal:
        assert result['proposal_retained'] and result['reconciliation']['status'] == 'revalidation_required'
        assert not h.detail(workspace)['shifts'][0]['participants']
        assert proposal_hashes
    else:
        assert result['reconciliation']['status'] == 'applied'
        if h.app.state.engine.dialect.name == 'postgresql':
            assert not proposal_hashes
    assert not proposal_copies


def test_apply_reacquires_stale_inputs_outside_writer_and_retains_proposal(harness, monkeypatch):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services import generation_reconciliation
    h = harness
    workspace = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    job = completed_proposal(h, workspace, [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}])
    prepare = generation_reconciliation.solve_selection
    acquired, original_snapshot = [], snapshots._domain_snapshot

    def snapshot(db, *args, **kwargs):
        acquired.append(bool(db.connection().info.get('rota_write')))
        return original_snapshot(db, *args, **kwargs)

    def prepared(**inputs):
        result = prepare(**inputs)
        with transaction(h.app.state.engine, write=True) as current:
            current.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        return result

    monkeypatch.setattr(snapshots, '_domain_snapshot', snapshot)
    monkeypatch.setattr(generation_reconciliation, 'solve_selection', prepared)
    result = post(h, 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                  'reason': 'Retain stale proposal'}, revision=workspace['revision'])
    assert acquired and not any(acquired)
    assert result['proposal_retained'] and result['reconciliation']['status'] == 'revalidation_required'
    assert not h.detail(workspace)['shifts'][0]['participants']


def test_repeated_apply_input_changes_keep_the_existing_retained_reply(harness, monkeypatch):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services import generation_reconciliation
    h = harness
    workspace = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    job = completed_proposal(h, workspace, [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}])
    calls = []
    def changed_after(function):
        def wrapped(*args, **kwargs):
            result = function(*args, **kwargs)
            calls.append(function.__name__)
            with transaction(h.app.state.engine, write=True) as current:
                current.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
            return result
        return wrapped
    monkeypatch.setattr(generation_reconciliation, 'solve_selection', changed_after(generation_reconciliation.solve_selection))
    monkeypatch.setattr(generation_reconciliation, 'refresh_inputs', changed_after(generation_reconciliation.refresh_inputs))
    result = post(h, 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                  'reason': 'Retain a changing proposal'}, revision=workspace['revision'])
    assert calls == ['solve_selection', 'refresh_inputs', 'refresh_inputs']
    assert result['proposal_retained'] and result['reconciliation']['status'] == 'revalidation_required'
    assert result['proposal_action'] == 'reconcile_and_apply' and result['proposal_reviewable']
    assert not h.detail(workspace)['shifts'][0]['participants']


@pytest.mark.parametrize('action', ['edit', 'apply'])
def test_retained_check_time_uses_the_final_writer_clock(harness, monkeypatch, action):
    from apps.api.services import jobs
    from tests.clock_support import freeze_clock
    h = harness
    at = freeze_clock(monkeypatch)
    clock = [at]
    freeze_clock(monkeypatch, lambda: clock[0])
    workspace = h.shift(h.workspace(), people=[] if action == 'apply' else None)['workspace']
    shift = h.detail(workspace)['shifts'][0]
    if action == 'apply':
        job = completed_proposal(h, workspace, [{'shift_id': shift['id'], 'participant': {
            'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}])
    changed = planning.changed
    def final_clock(db, *args, **kwargs):
        if db.connection().info.get('rota_write'):
            clock[0] = at + timedelta(minutes=1)
        return changed(db, *args, **kwargs)
    monkeypatch.setattr(planning, 'changed', final_clock)
    monkeypatch.setattr(jobs, 'changed', final_clock)
    if action == 'edit':
        result = post(h, 'shift.update', edit_payload(workspace, shift), shift['id'], workspace['revision'])
    else:
        result = post(h, 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                      'reason': 'Keep the existing check time'}, revision=workspace['revision'])
    assert result['validation']['evaluated_at'] == clock[0].isoformat()
    assert clock[0] == at + timedelta(minutes=1)

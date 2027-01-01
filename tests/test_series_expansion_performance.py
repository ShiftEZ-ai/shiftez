"""Regression coverage for recurring expansion's bounded per-occurrence work."""
from collections import Counter
from datetime import UTC, date, datetime
from sqlite3 import SQLITE_LIMIT_VARIABLE_NUMBER
import time
import uuid

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import SeriesDefinition
from packages.domain.recurrence import occurrence_participants
from tests import once_a_minute
from tests.test_backend_scale import scale_department


def test_occurrence_participants_uses_bookings_without_full_overlap_rebuild():
    """A candidate checks the indexed bookings directly, including both free and busy people."""
    free, busy = str(uuid.uuid4()), str(uuid.uuid4())
    definition = SeriesDefinition(
        timezone='Etc/GMT-2', anchor=date(2026, 10, 1),
        days=[{'weekday': 3, 'start_time': '08:00', 'end_time': '12:00'}],
        default_person_ids=[free, busy], usual_assignees_fixed=False)
    snapshot = {
        'organisation': {'timezone': 'Etc/GMT-2'}, 'availability': [], 'rotations': [],
        '_person_rows': {'availability': {}, 'rotations': {}},
    }
    participants, skipped = occurrence_participants(
        definition,
        {'start': datetime(2026, 10, 8, 8, tzinfo=UTC), 'end': datetime(2026, 10, 8, 12, tzinfo=UTC)},
        snapshot,
        {busy: [('existing', datetime(2026, 10, 8, 9, tzinfo=UTC), datetime(2026, 10, 8, 10, tzinfo=UTC))]},
    )
    assert [row.person_id for row in participants] == [free]
    assert skipped[0]['person_id'] == busy and skipped[0]['code'] == 'TIME_OVERLAP'


def series_ids(h, number, *, typ=None, daily=False, fixed=False):
    definition = SeriesDefinition(
        timezone='Etc/GMT-2', anchor=date(2026, 10, 1),
        days=[{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in (range(7) if daily else [0])],
        service_ids=[h.seed['services'][0]], default_person_ids=h.seed['people'][:1] if fixed else [],
        usual_assignees_fixed=fixed)
    with transaction(h.app.state.engine, write=True) as db:
        rows = [m.RecurringSeries(id=m.uid(), department_id=h.seed['department_id'], name=f'Synthetic {typ} {fixed} {n}',
            assignment_type_id=typ or h.seed['type'], location_id=h.seed['locations'][0], starts_on=date(2026, 10, 1),
            definition=definition.model_dump(mode='json')) for n in range(number)]
        db.add_all(rows)
        return [row.id for row in rows]


def create(h, ids, end='2026-10-18'):
    return h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic series draft', 'starts_on': '2026-10-04', 'ends_on': end, 'series_ids': ids,
    }, hydrate_validation=False)


def expand(h, workspace, ids):
    return h.command('coordinator', 'series.expand', {'workspace_id': workspace['id'], 'series_ids': ids},
                     revision=workspace['revision'], hydrate_validation=False)


def measure(h, operation):
    statements = Counter()

    def counted(_connection, _cursor, statement, *_):
        statements[statement.split()[0].upper()] += 1

    once_a_minute.listen(h.app.state.engine, counted)
    try:
        began = time.process_time()
        start = time.perf_counter()
        result = operation()
        elapsed = time.process_time() - began
        print(f'Command CPU {elapsed:.3f}s, wall {time.perf_counter() - start:.3f}s')
    finally:
        once_a_minute.remove(h.app.state.engine, counted)
    return result, statements, elapsed


@pytest.fixture
def daily_expansion(h):
    series = h.configure('recurring_series', {
        'name': 'Synthetic daily series', 'starts_on': '2026-10-01', 'ends_on': '2027-01-01',
        'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
        'definition': {
            'timezone': 'Etc/GMT-2', 'anchor': '2026-10-01',
            'days': [{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in range(7)],
            'service_ids': [h.seed['services'][0]], 'default_person_ids': [h.seed['people'][0]],
            'usual_assignees_fixed': False,
        },
    })['record']
    workspace = h.workspace('Synthetic recurring scale', '2026-10-01', '2027-01-01')
    return measure(h, lambda: h.command('coordinator', 'series.expand', {
        'workspace_id': workspace['id'], 'series_id': series['id']}, revision=workspace['revision']))


def test_large_series_expansion_has_bounded_sql(daily_expansion):
    result, statements, _ = daily_expansion
    assert result['created_count'] == 92
    assert result['validation']['valid'] and not result['validation'].get('scope')
    assert statements['SELECT'] <= 110, statements


@pytest.mark.cpu_budget
def test_large_series_expansion_cpu_budget(daily_expansion):
    assert daily_expansion[2] < 10


@pytest.fixture
def large_creation(h):
    ids = series_ids(h, 171)
    h.client('coordinator')
    return measure(h, lambda: create(h, ids, '2026-11-01'))


def test_workspace_creation_with_171_series_has_bounded_sql(large_creation):
    result, statements, _ = large_creation
    assert result['setup']['created'] == 684
    assert statements['SELECT'] <= 100, statements


@pytest.mark.cpu_budget
def test_workspace_creation_cpu_budget(large_creation):
    assert large_creation[2] < 5


@pytest.mark.cpu_budget
def test_incremental_expansion_cpu_budget(h):
    ids = series_ids(h, 151)
    created = create(h, ids[:-1], '2026-11-01')
    assert created['setup']['created'] == 600
    workspace = created['workspace']
    assert h.process_jobs()
    result, _, elapsed = measure(h, lambda: expand(h, workspace, ids[-1:]))
    assert result['created_count'] == 4
    assert elapsed < 3


def settle(h, workspace):
    with transaction(h.app.state.engine) as db:
        job, = db.scalars(select(m.Job).where(m.Job.workspace_id == workspace['id'], m.Job.kind == 'validation',
                                             m.Job.status == 'queued'))
        source = job.input_snapshot['workspace']
        assert (source['revision'], source['content_revision']) == (workspace['revision'], workspace['content_revision'])
        assert job.input_snapshot['validation_basis'] == 'current'
        job_id = job.id
    assert h.process_jobs()
    checked = h.detail(workspace)
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code) == ('succeeded', None)
        assert job.input_fingerprint == checked['current_fingerprint']
        assert not db.scalar(select(m.Job.id).where(m.Job.workspace_id == workspace['id'],
                                                     m.Job.error_code == 'STALE_INPUTS'))
    assert checked['workspace']['validation_current'] is True
    return checked


def test_large_existing_draft_expansion_returns_pending_validation(h):
    workspace, *_ = scale_department(h, assigned=False)
    ids = series_ids(h, 1)
    result, _, _ = measure(h, lambda: expand(h, workspace, ids))
    assert result['created_count'] == 4
    assert result['validation']['scope'] == 'command_changes'
    assert result['health']['checked'] is False
    assert h.detail(workspace)['workspace']['validation_current'] is False
    checked = settle(h, result['workspace'])
    assert result['delta']['current_fingerprint'] == checked['current_fingerprint']


@pytest.fixture
def large_draft(h):
    typ = h.configure('assignment_types', {'name': 'Optional cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 1}]}})['record']['id']
    ids = series_ids(h, 101, typ=typ)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, h.seed['locations'][0]).capacity = 1000
    result = create(h, ids)
    assert result['setup']['created'] == 202
    return result['workspace']


def test_large_expansion_preview_checks_uncovered_sessions(h, large_draft):
    response = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'series.expand', 'expected_revision': large_draft['revision'],
        'payload': {'workspace_id': large_draft['id'], 'series_ids': series_ids(h, 1)}})
    assert response.status_code == 200, response.text
    preview = response.json()
    check = preview['validation']
    assert not check['valid'] and check['error_count'] == 2
    assert [row['code'] for row in check['findings'] if row['severity'] == 'error'] == ['COVERAGE_GAP'] * 2
    assert len(check['coverage']) == 204
    assert len(h.detail(large_draft)['shifts']) == 202


def assert_review_blocked(h, workspace):
    assert h.detail(workspace)['workspace']['validation_current'] is False
    for action, role in [('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')]:
        assert h.lifecycle(workspace, action, role, status=409)['error']['code'] == 'CHECK_NOT_CURRENT'


def test_large_create_and_fixed_expansion_wait_for_matching_worker_before_review(h, large_draft):
    assert_review_blocked(h, large_draft)
    assert settle(h, large_draft)['workspace']['validation']['valid']
    result = expand(h, large_draft, series_ids(h, 1, fixed=True))
    assert result['created_count'] == 2
    assert [row['participants'][0]['person_id'] for row in result['shifts']] == [h.seed['people'][0]] * 2
    edited = result['workspace']
    assert_review_blocked(h, edited)
    assert settle(h, edited)['workspace']['validation']['valid']
    submitted = h.lifecycle(edited, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    assert h.lifecycle(approved, 'publish')['publication_id']


@pytest.mark.parametrize('operation', ['workspace.create', 'series.expand'])
def test_failed_deferred_check_blocks_review_until_successful_retry(h, large_draft, monkeypatch, operation):
    workspace = large_draft
    if operation == 'series.expand':
        settle(h, workspace)
        workspace = expand(h, workspace, series_ids(h, 1, fixed=True))['workspace']

    def fail_check(*args, **kwargs):
        raise RuntimeError('Synthetic worker failure')

    with monkeypatch.context() as patch:
        patch.setattr('apps.api.services.planning.revalidate', fail_check)
        assert h.process_jobs()
    with transaction(h.app.state.engine) as db:
        failed, = db.scalars(select(m.Job).where(m.Job.workspace_id == workspace['id'],
                                                 m.Job.kind == 'validation', m.Job.status == 'failed'))
        assert failed.error_code == 'RuntimeError'
        assert failed.input_snapshot['workspace']['content_revision'] == workspace['content_revision']
    assert_review_blocked(h, workspace)
    h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'validation'},
              revision=workspace['revision'])
    assert settle(h, workspace)['workspace']['validation']['valid']
    assert h.publish(workspace)['publication_id']


def test_publication_rechecks_an_approved_rota_with_missing_check(h):
    draft = h.shift(h.workspace())['workspace']
    submitted = h.lifecycle(draft, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, approved['id']).validation = None
    assert not h.detail(approved)['workspace']['validation_current']
    assert h.lifecycle(approved, 'publish')['publication_id']


def test_expansion_over_a_thousand_sessions_with_sqlite_variable_limit(h):
    workspace = h.shift(h.workspace(end='2026-10-18'))['workspace']
    ids = series_ids(h, 73, daily=True)
    engine = h.app.state.engine
    limits = {}

    def limit(connection, *_):
        limits.setdefault(connection, connection.getlimit(SQLITE_LIMIT_VARIABLE_NUMBER))
        connection.setlimit(SQLITE_LIMIT_VARIABLE_NUMBER, 999)

    event.listen(engine, 'checkout', limit)
    try:
        result = expand(h, workspace, ids)
        assert limits and result['created_count'] == 1022
    finally:
        event.remove(engine, 'checkout', limit)
        for connection, previous in limits.items():
            connection.setlimit(SQLITE_LIMIT_VARIABLE_NUMBER, previous)


def test_linked_draft_closures_and_generation_check_the_saved_revision(cp_sat_engine, monkeypatch):
    from apps.api.services import planning
    from tests.test_absence_closure_automation import _absence_policy, _zero_min_type

    h = cp_sat_engine
    optional = _zero_min_type(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, h.seed['locations'][0]).capacity = 1000
    october = create(h, series_ids(h, 49, typ=optional), '2026-11-01')
    h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][0], 'kind': 'recorded_leave',
        'start': '2026-11-01T00:00:00+02:00', 'end': '2026-11-08T00:00:00+02:00',
        'leave_type': 'Annual leave', 'private_reason': 'Synthetic absence'})
    november = h.command('coordinator', 'workspace.create', {
        'name': 'Second draft', 'starts_on': '2026-11-01', 'ends_on': '2026-11-29',
        'series_ids': series_ids(h, 1, typ=optional, fixed=True) + series_ids(h, 1)})
    # Only the combined size crosses the threshold. The second series needs mandatory cover.
    assert (october['setup']['created'], november['setup']['created']) == (196, 8)
    original = november['workspace']
    policy = _absence_policy(h, auto_close=True)

    def deferred_command(workspace, kind, payload, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(planning, 'evaluate_complete', lambda *a, **kw: pytest.fail('Full check in writer'))
            return h.command('coordinator', kind, payload, revision=workspace['revision'],
                             hydrate_validation=False, **kwargs)

    linked = deferred_command(original, 'workspace.context', {
        'context_draft_id': october['workspace']['id'], 'reason': 'Count prior duties'}, target=original['id'])
    assert linked['validation']['scope'] == 'command_changes'
    checked = settle(h, linked['workspace'])
    assert checked['workspace']['context_draft_id'] == october['workspace']['id']
    assert any(f['code'] == 'COVERAGE_GAP' for f in checked['workspace']['validation']['findings'])

    key = str(uuid.uuid4())
    closed = deferred_command(linked['workspace'], 'workspace.reconcile_closures',
                              {'workspace_id': original['id']}, target=original['id'], key=key)
    shift_id, = closed['closed_shift_ids']
    assert closed['closure_policy_ids'] == [policy['id']]
    edited = closed['workspace']
    assert h.committed('coordinator', key)['workspace']['undo_change_id'] == edited['undo_change_id']
    assert_review_blocked(h, edited)
    checked = settle(h, edited)
    assert closed['delta']['current_fingerprint'] == checked['current_fingerprint']
    assert h.lifecycle(edited, 'submit', status=409)['error']['code'] == 'CONTEXT_DRAFT_UNPUBLISHED'
    assert [row['id'] for row in checked['shifts'] if row['auto_closed']] == [shift_id]
    reopened = h.command('coordinator', 'workspace.undo', {
        'reason': 'Reopen before scheduling', 'undo_of': edited['undo_change_id']},
        edited['id'], edited['revision'])['workspace']
    before = h.detail(reopened)
    assert not any(row['cancelled'] for row in before['shifts'])

    queued = deferred_command(reopened, 'job.create', {'workspace_id': reopened['id'], 'kind': 'generation'})
    assert queued['auto_closed_shift_ids'] == [shift_id]
    saved = h.detail(reopened)['workspace']
    assert saved['revision'] == reopened['revision'] + 1
    assert saved['content_revision'] == reopened['content_revision'] + 1
    assert not saved['validation_current']
    with transaction(h.app.state.engine) as db:
        request = db.get(m.Job, queued['job']['id']).input_snapshot
        assert request['generation_engine'] == 'cp_sat'
        assert request['baseline']['hash'] == november['snapshot_hash']
        for field in ('revision', 'content_revision', 'context_draft_id'):
            assert request['workspace'][field] == saved[field]
        audits = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.target_id == saved['id'], m.AuditEvent.action == 'workspace.reconcile_closures'))
        automatic, = [row.detail for row in audits if row.detail.get('trigger') == 'pre_generation']
        assert automatic['closed_shift_ids'] == [shift_id]
        assert automatic['closure_policy_ids'] == [policy['id']]
    checked = settle(h, saved)
    assert checked['current_fingerprint'] != before['current_fingerprint']
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, queued['job']['id'])
        assert (job.status, job.error_code) == ('succeeded', None)
        assert job.input_snapshot['baseline'] == request['baseline']
        assert job.input_fingerprint == checked['current_fingerprint']
        assert job.result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
        assert job.result['validation']['valid'] and job.result['additions']


def test_small_draft_context_and_closures_stay_synchronous(h):
    from tests.test_absence_closure_automation import _absence_policy, _zero_min_type
    from tests.test_closure_proposal import away_all_week

    away_all_week(h, h.seed['people'][0])
    draft = create(h, series_ids(h, 1, typ=_zero_min_type(h), fixed=True), '2026-10-11')['workspace']
    _absence_policy(h, auto_close=True)
    closed = h.command('coordinator', 'workspace.reconcile_closures', {'workspace_id': draft['id']},
                       draft['id'], draft['revision'])
    assert closed['applied_count'] == 1
    assert h.detail(draft)['workspace']['validation_current']
    prior = h.workspace('Prior draft', '2026-09-01', '2026-10-01')
    linked = h.command('coordinator', 'workspace.context', {
        'context_draft_id': prior['id'], 'reason': 'Count prior duties'}, draft['id'], closed['workspace']['revision'])
    assert linked['validation']['valid'] and h.detail(draft)['workspace']['validation_current']
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.Job.id).where(m.Job.workspace_id == draft['id']))


def test_large_overlap_resolution_and_series_reconciliation_defer(h):
    from tests.test_absence_closure_automation import _zero_min_type
    from tests.test_schedule_overlaps import published_rota

    published_rota(h)
    ids = series_ids(h, 101, typ=_zero_min_type(h))
    created = h.command('coordinator', 'workspace.create', {
        'name': 'Overlapping draft', 'starts_on': '2026-10-08', 'ends_on': '2026-10-26', 'series_ids': ids})
    assert created['setup']['created'] == 202
    workspace = created['workspace']
    settle(h, workspace)
    after = h.command('coordinator', 'workspace.resolve_overlap', {
        'choice': 'start_after', 'reason': 'Begin after publication'}, workspace['id'], workspace['revision'])
    assert after['workspace']['starts_on'] == '2026-10-11'
    assert after['validation']['scope'] == 'command_changes'
    settle(h, after['workspace'])
    reconciled = h.command('coordinator', 'series.reconcile', {
        'workspace_id': workspace['id'], 'series_id': ids[0], 'expected_series_revision': 1,
        'from_on': '2026-10-11', 'participant_policy': 'preserve_offsets', 'reason': 'Refresh future occurrences'},
        revision=after['workspace']['revision'])
    assert reconciled['updated_count'] == 2
    assert reconciled['validation']['scope'] == 'command_changes'
    settle(h, reconciled['workspace'])


def test_linked_creation_and_initial_expansion_cross_the_combined_limit(h):
    from tests.test_absence_closure_automation import _zero_min_type

    ids = series_ids(h, 50, typ=_zero_min_type(h))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, h.seed['locations'][0]).capacity = 1000
    prior = create(h, ids, '2026-11-01')
    assert prior['setup']['created'] == 200
    payload = {'name': 'Linked draft', 'starts_on': '2026-11-01', 'ends_on': '2026-11-08',
               'context_draft_id': prior['workspace']['id']}
    empty = h.command('coordinator', 'workspace.create', payload)
    assert empty['validation']['valid'] and not empty['validation'].get('scope')
    expanded = expand(h, empty['workspace'], ids[:1])
    assert expanded['created_count'] == 1 and expanded['validation']['scope'] == 'command_changes'
    settle(h, expanded['workspace'])
    created = h.command('coordinator', 'workspace.create', {**payload, 'name': 'With series', 'series_ids': ids[:1]})
    assert created['setup']['created'] == 1 and created['validation'] is None
    settle(h, created['workspace'])

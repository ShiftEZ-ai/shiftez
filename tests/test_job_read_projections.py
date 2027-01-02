"""Large retained results never cross the read boundary before projection/paging."""
import copy
from datetime import timedelta
import json
import re
from uuid import uuid4

import pytest
from sqlalchemy import Text, cast, event, insert, null, select, update
from sqlalchemy.orm import defer

from apps.api import models as m
from tests.test_approval_completeness import JOB_BLOB_LOAD, assert_projection_cost
from apps.api.db import transaction
from apps.api.serialization import (JOB_RESULT_VISIBILITY, effective_input_fingerprint, job_detail_result, job_read_metadata,
                                    job_result_metadata, job_result_projection, job_result_summary, public_generation_result)
from apps.api.services.generation_resume import damaged_generation_result
from apps.api.services.job_reads import full_job_result
from apps.worker import main as worker
from packages.contracts.schemas import ROLE_NAMES
from packages.domain import feasibility
from tests.governance_support import identity
from . import once_a_minute


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def both(request):
    return request.getfixturevalue(request.param)


def test_job_metadata_preserves_explicit_null_engine_without_null_rule_bindings():
    # run_context is always recorded (None when it cannot be recovered), so a detail read never reloads the frozen input.
    assert job_read_metadata({'generation_engine': None, 'bindings': None, 'compiler_version': None}, None) == {
        'input_snapshot': {'generation_engine': None, 'run_context': None}, 'result': None}


def test_effective_fingerprint_does_not_touch_unloaded_fallback(h):
    workspace = h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), {'id': 'unloaded-fingerprint', 'department_id': h.seed['department_id'],
            'workspace_id': workspace['id'], 'requested_by': h.seed['identities']['coordinator'],
            'kind': 'generation', 'status': 'succeeded', 'input_fingerprint': 'frozen',
            'input_snapshot': {'generation_engine': 'cp_sat'}, 'result': None})
    with transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.Job).where(m.Job.id == 'unloaded-fingerprint').options(
            defer(m.Job.input_fingerprint, raiseload=True)))
        assert effective_input_fingerprint(row, projection={
            'input_snapshot': {'generation_engine': 'cp_sat'}, 'result': None}) is None


def test_job_projections_preserve_inputs_results_and_full_detail(both):
    h = both
    workspace = h.workspace()
    candidates = [{'person_id': str(index), 'shift_id': 'clinic', 'exclusions': []} for index in range(2000)]
    check = {'status': 'candidate_feasible', 'candidate_evidence': candidates,
             'summary': {'required_places': 2, 'detail': 'retained score detail' * 1000},
             'findings': [{'message': 'duplicate finding'}],
             'validation': {'valid': True, 'findings': []}, 'diagnostics': []}
    raw = {'status': 'feasible', 'checks': {'baseline': check, 'proposed': copy.deepcopy(check)}}
    snapshot = {'compiler_version': 'test-version', 'bindings': [], 'unused': ['frozen source'] * 2000}
    original = copy.deepcopy(raw)
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='feasibility', status='succeeded',
                    input_fingerprint='test-fingerprint', input_snapshot=snapshot, result=raw)
        db.add(job)
        db.flush()
        job_id = job.id
        assert job.read_metadata == job_read_metadata(snapshot, raw)
        assert job.result_summary == job_result_projection('feasibility', raw)

    statements = []
    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
    once_a_minute.listen(h.app.state.engine, capture)
    try:
        history = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
        detail = h.get('approver', '/api/jobs/' + job_id)['job']
    finally:
        once_a_minute.remove(h.app.state.engine, capture)
    assert history[0]['id'] == job_id
    assert detail['result'] == job_detail_result('feasibility', raw)
    # A deterministic I/O budget applies equally to covered/slower CI hosts: zero raw JSON projections.
    job_reads = [sql for sql in statements if 'FROM jobs' in sql]
    assert_projection_cost(job_reads)
    assert job_reads and not any((JOB_BLOB_LOAD.search(sql) or re.search(r'jobs\.input_snapshot\b', sql)) for sql in job_reads)
    assert not {'read_metadata', 'result_summary'}.intersection(detail)
    full = h.get('approver', '/api/jobs/' + job_id + '?full=true')['job']
    assert full['result'] == job_result_summary(raw)
    assert len(json.dumps(detail)) < len(json.dumps(full)) / 2
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.result == original and job.input_snapshot == snapshot
        job.result = {**job.result, 'status': 'inconclusive'}
        job.input_snapshot = {**job.input_snapshot, 'compiler_version': 'new-version'}
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, job_id)
        assert job.read_metadata == job_read_metadata(job.input_snapshot, job.result)
        assert job.result_summary == job_result_projection(job.kind, job.result)
    assert h.get('approver', '/api/jobs/' + job_id)['job']['result']['status'] == 'inconclusive'


@pytest.mark.parametrize('shape', ['current', 'legacy_public', 'legacy_stop', 'legacy_conflict', 'legacy_private',
                                  'legacy_number', 'bad_visibility', 'null_stop', 'stale_missing',
                                  'stale_invalid', 'stale_number', 'stale_valid', 'stale_false', 'explicit_false',
                                  'array', 'scalar', 'json_null', 'sql_null', 'empty', 'changed_status', 'changed_validation',
                                  'changed_edits', 'changed_checkpoint_edits'])
def test_generation_visibility_uses_bounded_projections_and_hides_legacy_checkpoint_edits(both, shape):
    h = both
    workspace = h.shift(h.workspace(), people=[])['workspace']
    snapshot = h.snapshot(workspace)
    snapshot['generation_engine'] = 'legacy'
    canary = 'private staged placement'
    raw = {'status': 'candidate_feasible', 'validation': {'valid': True},
           'additions': [{'shift_id': canary}] * 600, 'removals': [],
           'candidate_evidence': [{'person_id': canary, 'exclusions': []}] * 600,
           'reconciliation': {'id': 'staged', 'status': 'ready', 'changed_fact_count': 600,
                              'changed_facts': [{'kind': 'wishes', 'id': canary, 'change': 'removed'}] * 600}}
    indexed = job_read_metadata(snapshot, raw)
    detail_index = job_result_projection('generation', raw)
    absent = shape in {'array', 'scalar', 'json_null', 'sql_null', 'empty', 'changed_status', 'changed_validation',
                       'changed_edits', 'changed_checkpoint_edits'}
    if shape == 'changed_checkpoint_edits':
        raw['checkpointed'] = True
        indexed = job_read_metadata(snapshot, raw)
        detail_index = job_result_projection('generation', raw)
    private = shape not in {'current', 'legacy_public', 'stale_valid', 'stale_false'}
    if shape in {'legacy_stop', 'legacy_conflict', 'null_stop'}:
        reason = 'operator_stop' if shape != 'legacy_conflict' else 'conflict'
        raw.update(stop_reason=reason, search_stop={'reason': reason, 'search_seconds': 42, 'detail': canary})
    if shape == 'legacy_conflict':
        raw.update(status='requirements_conflict', conflict={'strict_status': 'INFEASIBLE',
                   'implementation_error': False, 'message': 'Rules conflict',
                   'causes': [{'message': 'Required cover is unavailable'}]})
    if shape.startswith('stale_'):
        assert indexed[JOB_RESULT_VISIBILITY] is True
        raw['checkpointed'] = 1 if shape == 'stale_number' else True
        if shape == 'stale_false':
            raw['validation'] = {'valid': False}
        elif shape == 'stale_invalid':
            raw['validation'] = {'valid': 1}
        elif shape == 'stale_missing':
            raw.pop('validation')
    elif shape == 'explicit_false':
        indexed[JOB_RESULT_VISIBILITY] = False
    elif private and not absent:
        raw['checkpointed'] = 1 if shape == 'legacy_number' else True
        raw.pop('validation')
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint=snapshot['fingerprint'], input_snapshot=snapshot, result=raw)
        db.add(job)
        db.flush()
        job_id = job.id
        if absent:
            from sqlalchemy import JSON
            assert indexed[JOB_RESULT_VISIBILITY] is True
            indexed['result']['generation_manifest'] = {
                'job': {'id': job_id, 'run_id': job_id}, 'result': {'rollback': {'detail': canary}}}
            replacement = {'array': [canary], 'scalar': canary, 'json_null': JSON.NULL, 'sql_null': null(),
                           'empty': {}, 'changed_status': {'status': 'needs_more_time', 'solver_status': 'UNKNOWN',
                                                          'additions': [], 'removals': []},
                           'changed_validation': {**raw, 'validation': {'valid': False}},
                           'changed_edits': {**raw, 'additions': [{'shift_id': 'other'}] * 600},
                           'changed_checkpoint_edits': {**raw, 'additions': [{'shift_id': 'other'}] * 600}}[shape]
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(
                result=replacement, read_metadata=indexed, result_summary=detail_index))
        elif shape != 'current':
            if not shape.startswith('stale_') and shape != 'explicit_false':
                indexed.pop(JOB_RESULT_VISIBILITY)
            if shape == 'bad_visibility':
                indexed[JOB_RESULT_VISIBILITY] = {'visible': True}
            db.execute(update(m.Job).where(m.Job.id == job_id).values(
                read_metadata=null() if shape == 'null_stop' else indexed, result_summary=detail_index))

    statements = []
    def capture(_conn, _cursor, sql, *_args):
        if 'FROM jobs' in sql:
            statements.append(sql)
    h.client('coordinator')
    once_a_minute.listen(h.app.state.engine, capture)
    try:
        path = f'/api/jobs/{job_id}'
        history = h.get('coordinator', f"/api/jobs?workspace_id={workspace['id']}")['jobs'][0]
        detail = h.get('coordinator', path)['job']
        status = h.get('coordinator', path + '/status')['job']
        home = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')['workspaces']
    finally:
        once_a_minute.remove(h.app.state.engine, capture)
    full = h.get('coordinator', path + '?full=true')['job']
    rota = next(row for row in home if row['id'] == workspace['id'])
    assert statements and not any((JOB_BLOB_LOAD.search(sql) or re.search(r'jobs\.input_snapshot\b', sql))
                                  for sql in statements)
    if not private or absent:
        assert_projection_cost(statements)
    source_reads = [sql for sql in statements if re.search(r'jobs\.result\b', sql)]
    # Each reader projects the same source discriminator. Only private rows
    # need a second, version-bound stop/proof read.
    # Valid receipts come from the very same read. Status never requests the receipt.
    assert len(source_reads) == (8 if private and not absent else 4)
    if not private:
        checkpoint = shape in {'stale_valid', 'stale_false'}
        expected = 'partial' if checkpoint else 'complete'
        for view in (history, detail, status, full):
            assert view['outcome'] == expected
            assert view['result']['generation_outcome']['candidate'] == ('with_gaps' if checkpoint else 'valid')
            assert view['result']['validation']['valid'] is raw['validation']['valid']
        assert rota['proposal']['job_id'] == job_id and rota['proposal']['outcome'] == expected
        assert detail['result']['additions'] == full['result']['additions'] == raw['additions']
        assert detail['result']['removals'] == full['result']['removals'] == []
        for view in (history, detail, full):
            assert view['result']['reconciliation']['id'] == 'staged'
        assert rota['proposal']['reconciliation']['id'] == 'staged'
        evidence = h.get('coordinator', path + '/evidence?offset=599&limit=1')
        assert evidence['total'] == 600 and evidence['candidates'] == raw['candidate_evidence'][-1:]
        receipt = h.get('coordinator', path + '/reconciliation?offset=599&limit=1')
        assert receipt['receipt_id'] == 'staged' and receipt['total'] == 600
        assert receipt['changed_facts'] == raw['reconciliation']['changed_facts'][-1:]
        return

    assert 'proposal' not in rota
    assert h.get('coordinator', path + '/reconciliation')['total'] == 0
    for view in (history, detail, status, full):
        result = view['result']
        if shape not in {'legacy_stop', 'legacy_conflict', 'null_stop'}:
            assert result is None and view['outcome'] is None
        else:
            assert result['search_stop']['reason'] == raw['stop_reason']
            assert result['search_stop']['search_seconds'] == 42
            assert view['outcome'] == ('infeasible' if shape == 'legacy_conflict' else 'needs_more_time')
            assert (result.get('generation_outcome') or {}).get('candidate', 'none') == 'none'
            assert 'resume_available' not in result
            assert not {'change_count', 'additions', 'removals', 'reconciliation', 'validation'} & result.keys()
        assert canary not in json.dumps(view)
    if shape == 'legacy_conflict':
        assert detail['result']['conflict'] == full['result']['conflict'] == raw['conflict']
    evidence = h.get('coordinator', path + '/evidence')
    assert evidence['total'] == 0 and not evidence['candidates']


@pytest.mark.parametrize('indexed', [False, True])
def test_checkpoint_marker_requires_json_booleans_even_with_retained_validation(both, indexed):
    h = both
    workspace = h.workspace()
    row = {'person_id': 'staged', 'exclusions': []}
    fact = {'id': 'staged', 'kind': 'wishes', 'change': 'added'}
    result = {'status': 'candidate_feasible', 'validation': {'valid': True}, 'candidate_evidence': [row],
              'reconciliation': {'id': 'receipt', 'status': 'ready', 'changed_facts': [fact], 'changed_fact_count': 1}}
    retained = job_read_metadata({}, result)
    if not indexed:
        retained.pop(JOB_RESULT_VISIBILITY)
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=result, read_metadata=retained)
        db.add(job)
        db.flush()
        job_id = job.id
    path = '/api/jobs/' + job_id
    retained['result']['generation_manifest'] = {
        'job': {'id': job_id, 'run_id': job_id}, 'result': {'rollback': {'detail': 'private rollback'}}}
    history_path = '/api/jobs?workspace_id=' + workspace['id']
    previous_tag = None
    for marker in (False, True, 1, 0, None, 'false', {}, []):
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(
                result={**result, 'checkpointed': marker}, read_metadata=retained))
        public = type(marker) is bool
        page = h.get('coordinator', path + '/evidence')
        receipt = h.get('coordinator', path + '/reconciliation')
        assert page['candidates'] == ([row] if public else []) and page['total'] == int(public)
        assert receipt['changed_facts'] == ([fact] if public else []) and receipt['total'] == int(public)
        for suffix in ('', '?full=true', '/status'):
            view = h.get('coordinator', path + suffix)['job']
            assert (view['result'] is not None) == public
            if public:
                assert view['outcome'] == ('partial' if marker else 'complete')
        client = h.client('coordinator')
        headers = {'If-None-Match': previous_tag} if previous_tag else {}
        response = client.get(history_path, headers=headers)
        if public or type(marker) is int and marker == 1:
            assert response.status_code == 200
            assert response.headers['etag'] != previous_tag
        if response.status_code == 304:
            response = client.get(history_path)
        assert response.status_code == 200
        previous_tag = response.headers['etag']
        cached = client.get(history_path, headers={'If-None-Match': previous_tag})
        assert cached.status_code == 304 and cached.headers['etag'] == previous_tag
        history = response.json()['jobs'][0]
        assert ('private rollback' in json.dumps(history)) == public
        if public:
            assert history['outcome'] == ('partial' if marker else 'complete')
        else:
            assert history['outcome'] not in ('complete', 'partial')


def _mixed_job_history(h, live_status, supersedes):
    workspace = h.workspace()
    now = m.now()
    common = {'department_id': h.seed['department_id'], 'workspace_id': workspace['id'],
              'requested_by': h.seed['identities']['coordinator'], 'input_snapshot': {},
              'input_fingerprint': 'frozen', 'kind': 'generation', 'status': 'succeeded',
              'created_at': now, 'supersedes': []}
    older = now - timedelta(minutes=1)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), [
            {**common, 'id': 'old', 'created_at': older},
            {**common, 'id': 'peer', 'created_at': older},
            {**common, 'id': 'check', 'kind': 'validation'},
            {**common, 'id': 'failed', 'status': 'failed', 'supersedes': ['peer']},
            {**common, 'id': 'cancelled', 'status': 'cancelled'},
            {**common, 'id': 'applied', 'status': 'applied'},
            {**common, 'id': 'new', 'status': live_status, 'supersedes': supersedes},
        ])
    return '/api/jobs?workspace_id=' + workspace['id']


def test_history_checks_supersession_only_for_succeeded_generations(h, monkeypatch):
    from sqlalchemy import func
    from apps.api.services import jobs

    path = _mixed_job_history(h, 'running', ['old'])
    evaluated = set()
    original = jobs.superseded_flag

    def observe(job_id, flag):
        evaluated.add(job_id)
        return flag

    def measured(db, outer):
        # Observe actual SQLite evaluations, independent of the query plan or SQL spelling.
        db.connection().connection.driver_connection.create_function('observe_supersession', 2, observe)
        return func.observe_supersession(outer.id, original(db, outer))

    monkeypatch.setattr(jobs, 'superseded_flag', measured)
    rows = h.get('coordinator', path)['jobs']
    assert [row['id'] for row in rows] == ['new', 'applied', 'cancelled', 'failed', 'check', 'peer', 'old']
    assert evaluated == {'old', 'peer'}


@pytest.mark.parametrize(('live_status', 'supersedes', 'peer_currency'), [
    ('queued', None, 'superseded'), ('running', ['old'], 'unknown'),
])
def test_history_checks_newer_runs_outside_the_filtered_page(both, live_status, supersedes, peer_currency):
    path = _mixed_job_history(both, live_status, supersedes) + '&status=succeeded&limit=1&offset='
    client = both.client('coordinator')
    first = client.get(path + '1')
    assert first.status_code == 200
    peer, = first.json()['jobs']
    assert (peer['id'], peer['currency'], first.json()['has_more']) == ('peer', peer_currency, True)
    headers = {'If-None-Match': first.headers['etag']}
    assert client.get(path + '1', headers=headers).status_code == 304
    last = client.get(path + '2', headers=headers)
    assert last.status_code == 200
    old, = last.json()['jobs']
    assert (old['id'], old['currency'], last.json()['has_more']) == ('old', 'superseded', False)
    assert last.json() == client.get(path + '2').json()


def test_history_revalidates_equal_size_edits_at_the_same_revision(both):
    h = both
    workspace = h.workspace()
    path = '/api/jobs?workspace_id=' + workspace['id']
    raw = {'status': 'candidate_feasible', 'validation': {'valid': True},
           'additions': [{'shift_id': 'first'}], 'removals': []}
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=raw)
        db.add(job)
        db.flush()
        job_id = job.id
    client = h.client('coordinator')
    initial = client.get(path)
    assert initial.json()['jobs'][0]['outcome'] == 'complete'
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(
            result={**raw, 'additions': [{'shift_id': 'other'}]}))
    changed = client.get(path, headers={'If-None-Match': initial.headers['etag']})
    assert changed.status_code == 200 and changed.headers['etag'] != initial.headers['etag']
    assert changed.json()['jobs'][0]['result'] is None
    assert client.get(path, headers={'If-None-Match': changed.headers['etag']}).status_code == 304


@pytest.mark.parametrize('valid', [True, False])
def test_checkpoint_does_not_reconstitute_a_rejected_projection(both, valid):
    h = both
    workspace = h.workspace()
    result = {'status': 'candidate_with_gaps', 'checkpointed': True, 'validation': {'valid': valid},
              'score_completed': False}
    retained = job_read_metadata({}, result)
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=result)
        db.add(job)
        db.flush()
        job_id = job.id
    path = f'/api/jobs/{job_id}/status'
    assert h.get('coordinator', path)['job']['outcome'] == 'partial'
    for damaged in ({**retained['result'], 'score_completed': 'false'}, {}, ['bad'], None):
        indexed = {**retained, 'result': damaged}
        if damaged is None:
            indexed.pop('result')
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(read_metadata=indexed))
        for view in (h.get('coordinator', path)['job'],
                     h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs'][0]):
            assert view['result'] is None and view['outcome'] is None


def test_status_never_coerces_damaged_projection_booleans(both):
    h = both
    workspace = h.workspace()
    result = {'status': 'candidate_with_gaps', 'validation': {'valid': False}, 'score_completed': False}
    retained = job_read_metadata({}, result)
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=result)
        db.add(job)
        db.flush()
        job_id = job.id
    path = f'/api/jobs/{job_id}/status'
    saved = h.get('coordinator', path)['job']['result']
    assert saved['validation']['valid'] is saved['score_completed'] is False
    for fields in ({'validation': {'valid': 'false'}}, {'validation': {'valid': 1}}, {'score_completed': 'false'}):
        projection = {**retained, 'result': {**retained['result'], **fields}}
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(read_metadata=projection))
        assert h.get('coordinator', path)['job']['result'] is None


@pytest.mark.parametrize('legacy', [False, True], ids=['retained', 'legacy-stop'])
@pytest.mark.parametrize(('stored_seconds', 'expected_seconds'), [
    ('12.5', 0), (True, 0), (42, 42), (0.003368696000052296, 0.003368696000052296),
], ids=['text', 'boolean', 'integer', 'fraction'])
def test_generation_status_reads_only_numeric_search_time(both, legacy, stored_seconds, expected_seconds):
    h = both
    workspace = h.workspace()
    link = {'from_job_id': 'previous-run', 'previous_search_seconds': 12}
    snapshot = {'generation_engine': 'legacy', 'continuation': link}
    result = {'status': 'needs_more_time', 'search_elapsed_seconds': stored_seconds}
    if legacy:
        result = {'status': 'candidate_with_gaps', 'checkpointed': True,
                  'search_stop': {'reason': 'operator_stop', 'search_seconds': stored_seconds}}
    projection = job_read_metadata(snapshot, result)
    if legacy:
        projection.pop(JOB_RESULT_VISIBILITY)
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot=snapshot, result=result, read_metadata=projection)
        db.add(job)
        db.flush()
        job_id = job.id

    view = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert view['result']['search_elapsed_seconds'] == expected_seconds
    assert view['continuation'] == {**link, 'search_seconds': expected_seconds,
                                    'total_search_seconds': link['previous_search_seconds'] + expected_seconds}
    if legacy:
        assert view['result']['search_stop']['search_seconds'] == expected_seconds


@pytest.mark.parametrize('change', ['valid', 'malformed-off-page', 'replace-first', 'replace-last',
                                    'same-id-first', 'same-id-last'])
def test_generation_reconciliation_validity_across_reads(both, change):
    invalid = change == 'malformed-off-page'
    h = both
    workspace = h.workspace()
    facts = [{'id': f'fact-{index}', 'kind': 'wishes', 'change': 'added'} for index in range(101)]
    conflict = {'bundle_id': 'bundle', 'shift_id': str(uuid4()), 'addition_indexes': [0],
                'removal_indexes': [], 'code': 'UNAVAILABLE'}
    receipt = {'id': 'receipt', 'status': 'ready', 'changed_facts': facts, 'changed_fact_count': len(facts),
               'conflicting_placements': [conflict], 'conflicting_placement_count': 1}
    raw = {'status': 'candidate_feasible', 'reconciliation': receipt}
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=raw)
        db.add(job)
        db.flush()
        job_id = job.id
    history_path = f"/api/jobs?workspace_id={workspace['id']}"
    client = h.client('coordinator')
    initial = client.get(history_path)
    assert initial.json()['jobs'][0]['result']['reconciliation']['id'] == 'receipt'
    if change != 'valid':
        facts = list(facts)
        index = 0 if change.endswith('first') else -1
        facts[index] = {'id': 'incomplete'} if invalid else {**facts[index], 'id': 'substitute'}
        receipt = {**receipt, 'changed_facts': facts, 'id': 'receipt-2' if change.startswith('replace') else 'receipt'}
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(result={**raw, 'reconciliation': receipt}))

    path = f'/api/jobs/{job_id}'
    conditional = client.get(history_path, headers={'If-None-Match': initial.headers['etag']})
    assert conditional.status_code == (304 if change == 'valid' else 200)
    if change != 'valid':
        assert conditional.headers['etag'] != initial.headers['etag']
        assert client.get(history_path, headers={'If-None-Match': conditional.headers['etag']}).status_code == 304
        retained = conditional.json()['jobs'][0]['result']
        if invalid:
            assert 'reconciliation' not in retained
        else:
            assert retained['reconciliation']['id'] == receipt['id']
    first = h.get('coordinator', path + '/reconciliation?limit=1')
    last = h.get('coordinator', path + '/reconciliation?offset=100&limit=1')
    conflicts = h.get('coordinator', path + '/reconciliation?section=conflicting_placements')
    compact = h.get('coordinator', path)['job']
    full = h.get('coordinator', path + '?full=true')['job']
    status = h.get('coordinator', path + '/status')['job']
    history, = h.get('coordinator', f"/api/jobs?workspace_id={workspace['id']}")['jobs']
    home = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')['workspaces']
    proposal = next(row['proposal'] for row in home if row['id'] == workspace['id'])
    assert 'reconciliation' not in status['result']
    assert all(view['result']['status'] == 'candidate_feasible' for view in (compact, full, history, status))
    if invalid:
        assert first == {'receipt_id': None, 'changed_facts': [], 'total': 0, 'offset': 0, 'limit': 1,
                         'has_more': False}
        assert last == {**first, 'offset': 100}
        assert conflicts == {'receipt_id': None, 'conflicting_placements': [], 'total': 0, 'offset': 0, 'limit': 100,
                             'has_more': False}
        assert all('reconciliation' not in view['result'] for view in (compact, full, history))
        assert compact['reconciliation'] is full['reconciliation'] is proposal['reconciliation'] is None
    else:
        assert first == {'receipt_id': receipt['id'], 'changed_facts': facts[:1], 'total': len(facts), 'offset': 0,
                         'limit': 1, 'has_more': True}
        assert last == {**first, 'changed_facts': facts[-1:], 'offset': 100, 'has_more': False}
        assert conflicts['receipt_id'] == receipt['id'] and conflicts['total'] == 1
        assert conflicts['conflicting_placements'] == [conflict]
        assert all(view['result']['reconciliation']['id'] == receipt['id'] for view in (compact, full, history))
        assert compact['reconciliation']['id'] == full['reconciliation']['id'] == proposal['reconciliation']['id'] == receipt['id']
        assert full['reconciliation']['changed_facts'] == facts
        assert full['result']['reconciliation']['changed_facts'] == facts[:100]
        assert compact['result']['reconciliation']['changed_facts'] == facts[:100]


@pytest.mark.parametrize('damage', [
    {'candidate_evidence': 1}, {'candidate_evidence': [None]}, {'candidate_evidence': [{'shift_id': []}]},
    {'candidate_evidence': [{'shift_id': 'x' * (m.JobCandidateEvidence.__table__.c.shift_id.type.length + 1)}]},
    {'candidate_evidence': [{'exclusions': [None]}]}, {'candidate_evidence': [{'exclusions': [{'code': []}]}]},
    {'candidate_evidence_ref': {'version': [], 'count': 1}}, {'checkpointed': []},
    {'diagnostics': [{'shift_id': [], 'candidates': [{}]}]}, {'diagnostics': [{'candidates': [None]}]},
    {'checks': {'baseline': None}}, {'checks': {'proposed': {'candidate_evidence': [False]}}},
    {'validation': {'findings': [None]}}, {'validation': {'score': 1}}, {'summary': {'score_saved': 'bad'}},
    {'validation': {'quota_report': {'complete': True, '_allocation_quality_measurements': [{}]}}},
    {'generation_outcome': {'status': []}}, {'search_stop': {'reason': []}}, {'stop_reason': {}},
    {'additions': 1}, {'removals': [None]}, {'additions': [{'shift_id': 'shift', 'participant': []}]},
])
def test_malformed_generation_evidence_is_never_projected(damage):
    result = {'status': 'unknown_time_limit', 'stop_reason': 'operator_stop', 'additions': [], 'removals': [], **damage}
    original = copy.deepcopy(result)
    assert damaged_generation_result(result)
    assert public_generation_result(result) is None
    assert job_result_metadata(result) is None
    assert job_result_summary(result) is None
    assert job_result_projection('generation', result) is None
    assert job_result_projection('feasibility', {'checks': {'proposed': result}}) is None
    assert result == original


def test_damaged_evidence_page_refuses_the_whole_page_with_retained_counts(both):
    h = both
    workspace = h.workspace()
    valid = {'person_id': 'available', 'exclusions': []}
    raw = {'status': 'unknown_time_limit', 'stop_reason': 'operator_stop', 'candidate_evidence': [valid, valid]}
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Job(id='damaged-page', department_id=h.seed['department_id'], workspace_id=workspace['id'],
                     requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                     input_fingerprint='frozen', input_snapshot={}, result=raw))
    path = '/api/jobs/damaged-page'
    assert h.get('coordinator', path + '/evidence')['total'] == 2
    for rows in ([valid, None], [valid, 'damaged'], [valid, {'exclusions': [None]}], 1):
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == 'damaged-page').values(
                result={**raw, 'candidate_evidence': rows}))
        assert h.get('coordinator', path + '/evidence', status=404)['error']['code'] == 'EVIDENCE_NOT_FOUND'
        assert h.get('coordinator', path + '?full=true')['job']['result'] is None


def test_evidence_sql_page_matches_python_filters_counts_and_reason_deduplication(both):
    h = both
    workspace = h.workspace()
    rows = [{'person_id': str(index), 'shift_id': 'other' if index % 3 == 0 else 'clinic',
             'exclusions': [{'code': 'RESTRICTION'}, {'code': 'RESTRICTION'}, {'code': 'UNAVAILABLE'}]
                           if index % 2 else []} for index in range(2000)]
    diagnostics = [{'shift_id': 'clinic', 'candidates': [
        {'person_id': 'implicit', 'exclusions': []},
        {'person_id': 'explicit', 'shift_id': 'clinic', 'exclusions': [{'code': 'RESTRICTION'}]},
        {'person_id': 'null-shift', 'shift_id': None, 'exclusions': []},
        {'person_id': 'other', 'shift_id': 'other', 'exclusions': []}]}]
    raw = {'checks': {'proposed': {'candidate_evidence': rows, 'diagnostics': diagnostics}}}
    # Bulk insert uses the same projections as worker/API ORM writers.
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), [{'id': 'paged-evidence', 'department_id': h.seed['department_id'],
            'workspace_id': workspace['id'], 'requested_by': h.seed['identities']['coordinator'],
            'kind': 'feasibility', 'status': 'succeeded', 'input_fingerprint': 'frozen',
            'input_snapshot': {}, 'result': raw}])
    selected = [row for row in rows if row['shift_id'] == 'clinic']
    statements = []
    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
    once_a_minute.listen(h.app.state.engine, capture)
    try:
        page = h.get('approver', '/api/jobs/paged-evidence/evidence?phase=proposed&shift_id=clinic&offset=100&limit=10')
    finally:
        once_a_minute.remove(h.app.state.engine, capture)
    # SQLite and PG may scan stored arrays, but the API never decodes full inputs/results before slicing.
    assert not any(re.search(r'(?:SELECT|,)\s*jobs\.(?:input_snapshot|result)\s*(?:,|\nFROM)', sql) for sql in statements)
    assert page['candidates'] == selected[100:110] and len(page['candidates']) == 10
    assert page['total'] == len(selected) and page['eligible'] == sum(not row['exclusions'] for row in selected)
    assert page['reasons'] == {code: sum(bool(row['exclusions']) for row in selected)
                               for code in ('RESTRICTION', 'UNAVAILABLE')}
    diagnostic = h.get('approver', '/api/jobs/paged-evidence/evidence?phase=proposed&diagnostic_index=0&shift_id=clinic')
    assert [row['person_id'] for row in diagnostic['candidates']] == ['implicit', 'explicit']
    assert diagnostic['reasons'] == {'RESTRICTION': 1} and diagnostic['eligible'] == 1
    missing = h.get('approver', '/api/jobs/paged-evidence/evidence?phase=proposed&diagnostic_index=1', status=404)
    assert missing['error']['code'] == 'EVIDENCE_NOT_FOUND'
    empty = h.get('approver', '/api/jobs/paged-evidence/evidence?phase=baseline&offset=2000')
    assert empty['candidates'] == [] and empty['total'] == 0 and empty['reasons'] == {}
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Job, 'paged-evidence')
        assert stored.result == raw
        assert stored.read_metadata == job_read_metadata({}, raw)


def test_projection_backfill_only_adds_read_fields_and_preserves_raw_evidence(both):
    import importlib
    h = both
    workspace = h.workspace()
    snapshot = {'bindings': [], 'compiler_version': 'frozen', 'unprojected': ['original input']}
    raw = {'checks': {'proposed': {'candidate_evidence': [{'person_id': 'synthetic', 'exclusions': []}],
                                  'summary': {'required_places': 1}, 'findings': []}}}
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), [{'id': 'backfill-source', 'department_id': h.seed['department_id'],
            'workspace_id': workspace['id'], 'requested_by': h.seed['identities']['coordinator'],
            'kind': 'feasibility', 'status': 'succeeded', 'input_fingerprint': 'frozen',
            'input_snapshot': snapshot, 'result': raw}])
        db.execute(update(m.Job).where(m.Job.id == 'backfill-source').values(read_metadata=null(), result_summary=null()))
    projection = select(cast(m.Job.input_snapshot, Text), cast(m.Job.result, Text)).where(m.Job.id == 'backfill-source')
    with h.app.state.engine.begin() as connection:
        before = tuple(connection.execute(projection).one())
        migration = importlib.import_module('migrations.versions.0117_backend_read_indexes')
        migration.backfill(connection)
        assert tuple(connection.execute(projection).one()) == before
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Job, 'backfill-source')
        assert stored.read_metadata == job_read_metadata(snapshot, raw)
        assert stored.result_summary == job_result_projection('feasibility', raw)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Job).where(m.Job.id == 'backfill-source').values(read_metadata=null(), result_summary=null()))
    page = h.get('approver', '/api/jobs/backfill-source/evidence?phase=proposed')
    assert page['total'] == page['eligible'] == 1 and page['candidates'] == raw['checks']['proposed']['candidate_evidence']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, 'backfill-source').progress = {'stage': 'ready'}
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Job, 'backfill-source')
        assert stored.read_metadata == job_read_metadata(snapshot, raw)
        assert stored.result_summary == job_result_projection('feasibility', raw)
        assert stored.input_snapshot == snapshot and stored.result == raw


@pytest.mark.parametrize('retained', ['read_metadata', 'result_summary'])
def test_projection_backfill_preserves_populated_fields_and_is_repeatable(both, retained):
    import importlib
    h = both
    workspace = h.workspace()
    snapshot, raw = {'compiler_version': 'retained-input'}, {'status': 'candidate_feasible', 'candidate_evidence': []}
    sentinel = {'retained': 'Existing projection must not be recomputed'}
    missing = 'result_summary' if retained == 'read_metadata' else 'read_metadata'
    with h.app.state.engine.begin() as connection:
        connection.execute(insert(m.Job), {'id': 'partial-backfill', 'department_id': h.seed['department_id'],
            'workspace_id': workspace['id'], 'requested_by': h.seed['identities']['coordinator'],
            'kind': 'generation', 'status': 'succeeded', 'input_fingerprint': 'retained',
            'input_snapshot': snapshot, 'result': raw})
        connection.execute(update(m.Job).where(m.Job.id == 'partial-backfill').values({retained: sentinel, missing: null()}))
        preserved = select(cast(m.Job.input_snapshot, Text), cast(m.Job.result, Text),
                           cast(getattr(m.Job, retained), Text)).where(m.Job.id == 'partial-backfill')
        before = tuple(connection.execute(preserved).one())
        migration = importlib.import_module('migrations.versions.0117_backend_read_indexes')
        migration.backfill(connection)
        migration.backfill(connection)
        assert tuple(connection.execute(preserved).one()) == before
        expected = job_result_projection('generation', raw) if missing == 'result_summary' else job_read_metadata(snapshot, raw)
        assert connection.scalar(select(getattr(m.Job, missing)).where(m.Job.id == 'partial-backfill')) == expected


@pytest.mark.postgres
@pytest.mark.parametrize('pending', [False, True])
def test_evidence_counts_and_page_share_one_read_committed_snapshot(pg, pending):
    h = pg
    workspace = h.workspace()
    old = [] if pending else [{'person_id': 'old-' + str(index), 'exclusions': []} for index in range(3)]
    new = [{'person_id': 'new-' + str(index), 'exclusions': [{'code': 'RESTRICTION'}]} for index in range(7)]
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Job(id='concurrent-evidence', department_id=h.seed['department_id'], workspace_id=workspace['id'],
            requested_by=h.seed['identities']['coordinator'], kind='generation', status='running',
            input_fingerprint='frozen', input_snapshot={}, result=None if pending else {'candidate_evidence': old}))
    with h.app.state.engine.connect() as connection:
        assert connection.get_isolation_level() == 'READ COMMITTED'
    h.client('coordinator')
    updated = []
    def checkpoint_after_select(_connection, _cursor, statement, _parameters, _context, _many):
        if not updated and 'jobs.result_summary' in statement and statement.lstrip().startswith(('SELECT', 'WITH')):
            updated.append(True)
            with transaction(h.app.state.engine, write=True) as db:
                db.get(m.Job, 'concurrent-evidence').result = {'candidate_evidence': new}
    event.listen(h.app.state.engine, 'after_cursor_execute', checkpoint_after_select)
    try:
        page = h.get('coordinator', '/api/jobs/concurrent-evidence/evidence?limit=2')
    finally:
        event.remove(h.app.state.engine, 'after_cursor_execute', checkpoint_after_select)
    assert updated
    assert page['total'] == page['eligible'] == len(old) and page['reasons'] == {}
    assert page['candidates'] == old[:2]
    latest = h.get('coordinator', '/api/jobs/concurrent-evidence/evidence?limit=2')
    assert latest['candidates'] == new[:2] and latest['total'] == 7 and latest['eligible'] == 0
    assert latest['reasons'] == {'RESTRICTION': 7}


@pytest.mark.parametrize('change', ['none', 'inputs', 'cancel', 'lost', 'access'])
def test_feasibility_staging_keeps_evidence_private_and_fences_the_attempt(both, monkeypatch, change):
    h = both
    workspace = h.workspace()
    engine = h.app.state.engine
    original_write = worker.retry_write
    with transaction(engine, write=True) as db:
        for row in db.scalars(select(m.Job).where(m.Job.status == 'queued')):
            row.status = 'cancelled'
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility'},
                    revision=workspace['revision'])['job']
    path = '/api/jobs/' + job['id']
    row = {'person_id': h.seed['people'][0], 'shift_id': 'candidate-duty', 'exclusions': []}
    phase = {'status': 'candidate_feasible', 'candidate_evidence': [row],
             'diagnostics': [{'shift_id': row['shift_id'], 'candidates': [row]}]}
    result = {'status': 'feasible', 'checks': {'baseline': phase, 'proposed': phase},
              'full_feasibility_established': True, 'bindings': []}
    monkeypatch.setattr(feasibility, 'check', lambda *args, **kwargs: result)

    def before_finish(engine, operation, **options):
        if (options.get('context') or {}).get('job_phase') == 'finish':
            with transaction(engine) as db:
                stored = db.get(m.Job, job['id'])
                assert stored.status == 'running' and stored.result is None and stored.result_summary is None
                assert db.get(m.JobFeasibilityResult, (job['id'], 1)).payload == result
            for endpoint in (path, path + '?full=true', path + '/status?events=true'):
                running = h.get('coordinator', endpoint)['job']
                assert running['status'] == 'running' and running['result'] is None
            evidence = h.get('coordinator', path + '/evidence?phase=baseline')
            assert evidence['total'] == 0 and evidence['candidates'] == []
            h.get('coordinator', path + '/evidence?phase=baseline&diagnostic_index=0', status=404)
            if change == 'inputs':
                h.shift(workspace, people=[])
            elif change == 'lost':
                raise SystemExit('Worker stopped after staging')
            elif change == 'cancel':
                cancelled = h.command('coordinator', 'job.cancel', {'reason': 'Cancel the synthetic run'},
                                      target=job['id'])['job']
                assert cancelled['status'] == 'cancelled' and cancelled['result'] is None
            elif change == 'access':
                with transaction(engine, write=True) as db:
                    db.get(m.Identity, h.seed['identities']['coordinator']).disabled = True
        return original_write(engine, operation, **options)

    monkeypatch.setattr(worker, 'retry_write', before_finish)
    if change == 'lost':
        with pytest.raises(SystemExit, match='after staging'):
            worker.process_one(engine, settings=h.settings)
        with transaction(engine, write=True) as db:
            stored = db.get(m.Job, job['id'])
            stored.heartbeat_at = stored.started_at - timedelta(seconds=worker.JOB_LEASE_SECONDS + 1)
        fresh = {**result, 'status': 'inconclusive'}

        def after_reclaim(engine, operation, **options):
            if (options.get('context') or {}).get('job_phase') == 'finish':
                assert not original_write(engine, lambda db: worker.finish_job(db,
                    {'id': job['id'], 'attempt': 1}, result, None))
                assert h.get('coordinator', path + '?full=true')['job']['result'] is None
                assert h.get('coordinator', path + '/evidence?phase=baseline')['candidates'] == []
            return original_write(engine, operation, **options)

        monkeypatch.setattr(worker, 'retry_write', after_reclaim)
        monkeypatch.setattr(feasibility, 'check', lambda *args, **kwargs: fresh)
        assert worker.process_one(engine, settings=h.settings)
        with transaction(engine) as db:
            stored = db.get(m.Job, job['id'])
            assert stored.attempts == 2 and full_job_result(db, stored) == fresh
        assert h.get('coordinator', path)['job']['result']['status'] == 'inconclusive'
    else:
        assert worker.process_one(engine, settings=h.settings)

    published = change in {'none', 'inputs', 'lost'}
    with transaction(engine, write=True) as db:
        stored = db.get(m.Job, job['id'])
        assert stored.status == ('succeeded' if published else 'cancelled' if change == 'cancel' else 'failed')
        assert stored.error_code == ('ACCESS_REVOKED' if change == 'access' else None)
        worker.prune_abandoned_feasibility_results(db, limit=10)
        assert (db.get(m.JobFeasibilityResult, (job['id'], 1)) is not None) == (change in {'none', 'inputs'})
        assert (full_job_result(db, stored) is not None) == published
    if change in {'none', 'inputs'}:
        detail = h.get('coordinator', path)['job']
        assert detail['check_stale'] is (change == 'inputs')
        assert detail['result']['full_feasibility_established']
        assert h.get('coordinator', path + '/evidence?phase=baseline')['candidates'] == [row]
    if change == 'none':
        endpoints = (path, path + '?full=true', path + '/status?events=true',
                     path + '/evidence?phase=baseline', path + '/evidence?phase=proposed&diagnostic_index=0',
                     '/api/jobs?workspace_id=' + workspace['id'])
        for role in ROLE_NAMES:
            if role not in h.seed['identities']:
                identity(h, role, [role])

        def read_responses():
            responses = {}
            for role in ROLE_NAMES:
                for endpoint in endpoints:
                    response = h.client(role).get(endpoint)
                    payload = response.content if response.is_success else {
                        key: value for key, value in response.json().items() if key != 'correlation_id'}
                    responses[role, endpoint] = response.status_code, payload, response.headers.get('etag')
            return responses

        staged_responses = read_responses()
        with transaction(engine, write=True) as db:
            stored = db.get(m.Job, job['id'])
            db.delete(db.get(m.JobFeasibilityResult, (job['id'], 1)))
            stored.result = result
        assert read_responses() == staged_responses


def test_history_and_home_source_work_is_page_scoped(both):
    """Large unrelated evidence stays out of history, and a PostgreSQL tag hit never opens JSON."""
    from time import perf_counter
    h = both
    workspace = h.workspace()
    engine = h.app.state.engine
    facts = [{'id': str(index), 'kind': 'wishes', 'change': 'added', 'facts': {'note': 'x' * 512}}
             for index in range(2048)]
    receipt = {'id': 'large-receipt', 'status': 'ready', 'changed_facts': facts, 'changed_fact_count': len(facts)}
    raw = {'status': 'candidate_feasible', 'validation': {'valid': True}, 'additions': [], 'removals': [],
           'reconciliation': receipt,
           'candidate_evidence': [{'person_id': 'synthetic', 'exclusions': [], 'context': 'x' * 2048}] * 1024}
    with transaction(engine, write=True) as db:
        db.execute(insert(m.Job), [
            {'id': str(uuid4()), 'department_id': h.seed['department_id'], 'workspace_id': workspace['id'],
             'requested_by': h.seed['identities']['coordinator'], 'kind': 'generation', 'status': 'succeeded',
             'input_fingerprint': 'frozen', 'input_snapshot': {}, 'result': raw} for _ in range(4)])
    client = h.client('coordinator')
    history = '/api/jobs?limit=1&workspace_id=' + workspace['id']
    statements = []

    def capture(_conn, _cursor, sql, *_args):
        if 'FROM jobs' in sql:
            statements.append(sql)

    def read(path, *, tag=None, hit=False):
        statements.clear()
        start = perf_counter()
        reply = client.get(path, headers={'If-None-Match': tag} if tag else {})
        print('History or Home', path.split('?')[0], reply.status_code, perf_counter() - start, len(statements))
        assert reply.status_code == (304 if hit else 200)
        assert len(statements) <= (1 if hit else 3)
        assert not any(JOB_BLOB_LOAD.search(sql) or 'jobs.input_snapshot' in sql for sql in statements)
        assert len(reply.content) < 65536
        if engine.dialect.name == 'postgresql':
            accesses = [sql for sql in statements if re.search(r'jobs\.result\b', sql)]
            assert len(accesses) == int(not hit)
            assert all(sql.count('json_to_record(jobs.result)') == 1 for sql in accesses)
            assert not any('sha256(' in sql for sql in statements)
            if hit:
                assert 'jobs.xmin' in statements[0] and 'jobs.ctid' in statements[0]
                assert not re.search(r'jobs\.(?:result_summary|read_metadata)\b', statements[0])
        else:
            assert sum(sql.count('sha256_hex(') for sql in statements) == (3 if path == history else 0)
        return reply

    once_a_minute.listen(engine, capture)
    try:
        first = read(history)
        job, = first.json()['jobs']
        assert job['result']['status'] == 'candidate_feasible'
        assert job['result']['reconciliation']['changed_fact_count'] == len(facts)
        read(history, tag=first.headers['etag'], hit=True)
        with transaction(engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job['id']).values(result={**raw, 'status': 'needs_more_time'}))
        changed = read(history, tag=first.headers['etag'])
        assert changed.json()['jobs'][0]['result'] is None
        read(history, tag=changed.headers['etag'], hit=True)
        with transaction(engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job['id']).values(result=raw))
        path = '/api/home/rotas?start=2026-10-01&end=2026-11-01'
        home = read(path)
        proposal = next(row for row in home.json()['workspaces'] if row['id'] == workspace['id'])['proposal']
        assert proposal['job_id'] == job['id']
        assert proposal['reconciliation']['id'] == receipt['id']
        broken = {**receipt, 'changed_facts': [*facts[:-1], {'id': 'incomplete'}]}
        with transaction(engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job['id']).values(result={**raw, 'reconciliation': broken}))
        hidden = read(history, tag=first.headers['etag'])
        assert 'reconciliation' not in hidden.json()['jobs'][0]['result']
        read(history, tag=hidden.headers['etag'], hit=True)
        home = read(path)
        proposal = next(row for row in home.json()['workspaces'] if row['id'] == workspace['id'])['proposal']
        assert proposal['job_id'] == job['id'] and proposal['reconciliation'] is None
    finally:
        once_a_minute.remove(engine, capture)


def test_repair_peers_are_checked_in_one_batch(both):
    """Several rotas and repeated matching checks need one authority read, even for a late contradiction."""
    from time import perf_counter
    from apps.api.services.rule_effects import CHECK_RECEIPT, disputed_receipts
    from packages.domain.solver_rules import COMPILER_VERSION
    h = both
    engine = h.app.state.engine
    workspaces = [h.workspace('Check batch ' + str(index))['id'] for index in range(3)]
    bindings = [{'policy_id': str(uuid4()), 'revision': 1, 'source_hash': 'a' * 64, 'checked_hash': 'b' * 64,
                 'temporary_change': False}]
    conflict = {'status': 'requirements_conflict', 'solver_status': 'INFEASIBLE'}
    result = {'status': 'requirements_conflict', 'input_fingerprint': 'frozen', 'bindings': bindings,
              'compiler_version': COMPILER_VERSION, 'checks': {'baseline': conflict, 'proposed': conflict},
              'pre_existing_conflict': True, 'conflict_resolved': False, 'full_feasibility_established': False,
              'comparison_complete': True, 'no_new_problems': True, 'new_or_worse_findings': [],
              'newly_introduced_contradiction': False, 'effect': {'status': 'ready'}}
    rows = [{'id': str(uuid4()), 'department_id': h.seed['department_id'], 'workspace_id': workspace,
             'requested_by': h.seed['identities']['coordinator'], 'kind': 'feasibility', 'status': 'succeeded',
             'input_fingerprint': 'frozen', 'input_snapshot': {'bindings': bindings,
                 'compiler_version': COMPILER_VERSION, 'fingerprint': 'frozen', 'currency_hint': {'input_revision': index}}, 'result': result,
             'attempts': 1} for index in range(32) for workspace in workspaces]
    with transaction(engine, write=True) as db:
        db.execute(insert(m.Job), rows)
        db.execute(insert(m.JobFeasibilityResult), [{'job_id': row['id'], 'attempt': 1, 'payload': result} for row in rows])
    ids = [row['id'] for row in rows[:len(workspaces)]]
    statements = []

    def capture(_conn, _cursor, sql, *_args):
        statements.append(sql)

    for damaged in (False, True):
        with transaction(engine, write=True) as db:
            if damaged:
                db.execute(update(m.JobFeasibilityResult).where(m.JobFeasibilityResult.job_id == rows[-1]['id'])
                           .values(payload={**result, 'full_feasibility_established': True}))
            jobs = db.scalars(select(m.Job).where(m.Job.id.in_(ids)).options(*CHECK_RECEIPT)).all()
            statements.clear()
            once_a_minute.listen(engine, capture)
            try:
                start = perf_counter()
                disputed = disputed_receipts(db, jobs, {workspace: {} for workspace in workspaces})
                print('Peer comparison', len(rows), perf_counter() - start, len(statements))
            finally:
                once_a_minute.remove(engine, capture)
            assert disputed == ({ids[-1]} if damaged else set())
            assert len(statements) == 1 and 'SELECT DISTINCT' in statements[0]
            assert 'NULLS LAST' in statements[0] and ' LIMIT ' not in statements[0]
            assert not JOB_BLOB_LOAD.search(statements[0])


@pytest.mark.parametrize('field', ['algorithm_version', 'error_count', 'optimality_proven', 'generation_outcome', 'private'])
def test_generation_source_disagreement_hides_all_candidate_reads(both, field):
    from packages.domain.generation_outcome import generation_outcome
    from packages.domain.solver_rules import COMPILER_VERSION

    h = both
    workspace = h.workspace()
    raw = {'status': 'candidate_feasible', 'solver_status': 'FEASIBLE', 'algorithm_version': COMPILER_VERSION,
           'validation': {'valid': True, 'error_count': 0}, 'optimality_proven': False,
           'candidate_evidence': [{'person_id': 'candidate', 'exclusions': []}],
           'reconciliation': {'id': 'retained', 'status': 'ready'}}
    raw['generation_outcome'] = generation_outcome(raw)
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=raw)
        db.add(job)
        db.flush()
        path = '/api/jobs/' + job.id
    client = h.client('coordinator')
    history = '/api/jobs?workspace_id=' + workspace['id']
    def proposal():
        rows = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')['workspaces']
        return next(row for row in rows if row['id'] == workspace['id']).get('proposal')

    initial = client.get(history)
    assert initial.json()['jobs'][0]['result']['solver_status'] == 'FEASIBLE'
    assert proposal()['reconciliation']['id'] == 'retained'
    assert h.get('coordinator', path + '/evidence')['total'] == 1
    change = {'algorithm_version': {'algorithm_version': 'obsolete'},
              'error_count': {'validation': {'valid': True, 'error_count': 1}},
              'optimality_proven': {'optimality_proven': True},
              'generation_outcome': {'generation_outcome': {**raw['generation_outcome'], 'candidate': 'none'}},
              'private': {'checkpointed': 1}}[field]
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Job.__table__).where(m.Job.id == job.id).values(result={**raw, **change}))
    changed = client.get(history, headers={'If-None-Match': initial.headers['etag']})
    assert changed.status_code == 200 and changed.headers['etag'] != initial.headers['etag']
    assert client.get(history, headers={'If-None-Match': changed.headers['etag']}).status_code == 304
    assert changed.json()['jobs'][0]['result'] is None
    assert proposal() is None
    for suffix in ('', '?full=true', '/status'):
        assert h.get('coordinator', path + suffix)['job']['result'] is None
    assert h.get('coordinator', path + '/evidence')['total'] == 0
    assert h.get('coordinator', path + '/reconciliation')['receipt_id'] is None


def test_status_and_evidence_parse_each_stored_document_a_bounded_number_of_times(pg):
    """PostgreSQL parses a JSON document again for every path into it, and a run's documents can be megabytes long."""
    h = pg
    workspace, result = h.workspace(), {'status': 'candidate_with_gaps', 'validation': {'valid': True}, 'score_completed': False}
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=result)
        db.add(job)
        db.flush()
        job_id = job.id
    h.client('coordinator')
    seen = []

    def capture(connection, cursor, statement, *_):
        if 'json_to_record' in statement:
            seen.append((len(re.findall(r'jobs\.read_metadata #>', statement)), len(re.findall(r'jobs\.result_summary (?:#>|->)', statement))))

    once_a_minute.listen(h.app.state.engine, capture)
    try:
        status = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']['result']
        (paths, summaries), = seen
        # The run's state compares about a dozen stored facts with the metadata; the reply's fields add two documents.
        assert status['score_completed'] is False and paths <= 25 and summaries == 0
        seen.clear()
        assert h.get('coordinator', f'/api/jobs/{job_id}/evidence')['candidates'] == []
        (_, summaries), = seen
        # The run's state, the evidence counts and the identity each come from one record of the summary.
        assert summaries == 0
    finally:
        once_a_minute.remove(h.app.state.engine, capture)

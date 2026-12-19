"""Issue 3851: the reviewed proposal identity binds a run's whole stored result as shown, never a later receipt.

A detail read returns the identity of the projection it loaded with the result it shows (one statement, even when the
result is replaced while the read runs). The identity digests the whole reviewed result (validation, status, proofs,
history and links), not only the changes; Apply recomputes it from the stored result and refuses a stale or missing
projection. Evidence pages refuse rows from another artifact even at equal count, and a page belongs to one shift filter.
"""
from uuid import uuid4

import pytest
from sqlalchemy import null, update

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.serialization import (CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, PROPOSAL_DIGEST,
                                    job_read_metadata, job_result_projection, proposal_content_digest)
from apps.api.services.job_reads import page_identity, proposal_identity, require_reviewed, row_proposal_identity
from packages.domain.input_manifest import digest
from .unit_seed import fast_workspace

RANKED = {'decision': 'proven', 'reason': 'OPTIMAL',
          'rows': [{'person_id': 'a', 'tier': 1, 'prior': 2, 'earlier': 0, 'turns': 1,
                    'links': [{'shift_id': 's1', 'tier': 1, 'reason': None}]}]}
RESULT = {'status': 'candidate_feasible', 'input_fingerprint': 'frozen',
          'additions': [{'shift_id': 's1', 'participant': {'person_id': 'a', 'supervisor_person_id': 'lead'}}],
          'removals': [], 'validation': {'valid': True, 'ranked_turns': RANKED}}


def seed_run(h, result=RESULT, *, metadata=True):
    run = str(uuid4())
    workspace = fast_workspace(h)
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(id=run, department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={'fingerprint': 'frozen'}, result=result,
                    completed_at=m.now())
        db.add(job)
        db.flush()
        job.result_summary = job_result_projection('generation', result)
        job.read_metadata = job_read_metadata(job.input_snapshot, job.result)
    if not metadata:
        # A legacy row: written before read projections, so it has no retained metadata.
        store(h, run, read_metadata=null())
    return run, workspace


def store(h, run, **values):
    """Write columns as they are, past the ORM's projection refresh (a stale or legacy row)."""
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Job.__table__).where(m.Job.__table__.c.id == run).values(**values))


def identity_of(run, completed_at, result):
    return proposal_identity(run, 'frozen', completed_at, proposal_content_digest(result))


@pytest.mark.parametrize('change', ['history', 'links', 'tier', 'proof', 'validation', 'status'])
def test_the_identity_covers_the_whole_reviewed_result(change):
    """Changing only ranked history, links, tiers or proof (edits, evidence, fingerprint and time unchanged) is a new
    identity; a later receipt, application state or resume marker is not."""
    row = RANKED['rows'][0]
    changed = {'history': {**row, 'prior': 3}, 'links': {**row, 'links': [{**row['links'][0], 'reason': 'repeat'}]},
               'tier': {**row, 'tier': 2}}
    validation = dict(RESULT['validation'])
    if change in changed:
        validation['ranked_turns'] = {**RANKED, 'rows': [changed[change]]}
    elif change == 'proof':
        validation['ranked_turns'] = {**RANKED, 'decision': 'avoidable'}
    elif change == 'validation':
        validation['valid'] = False
    result = {**RESULT, 'validation': validation, **({'status': 'candidate_with_gaps'} if change == 'status' else {})}
    when = m.now()
    assert identity_of('run', when, result) != identity_of('run', when, RESULT)
    receipts = {**RESULT, 'reconciliation': {'id': 'r', 'status': 'applied'}, 'applied_content_revision': 4,
                'applied': {'addition_indexes': [0], 'removal_indexes': []}, 'resume_available': True}
    assert identity_of('run', when, receipts) == identity_of('run', when, RESULT)
    # Stored rows are bound by their reference's own digest: the projection written with the rows in hand and Apply
    # reading only the stored result agree.
    reference = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': 1, 'digest': digest([{'person_id': 'a'}])}
    stored = {**RESULT, CANDIDATE_EVIDENCE_REF: reference}
    assert proposal_content_digest({**stored, 'candidate_evidence': [{'person_id': 'a'}]}) == proposal_content_digest(stored)
    # Missing or older projections identify nothing (never only job, inputs and time).
    assert proposal_identity('run', 'frozen', when, None) is None
    assert proposal_identity('run', 'frozen', when, {'version': 1, 'digest': 'x'}) is None


def test_apply_validates_the_stored_result_and_fails_closed_on_stale_or_missing_projections(h):
    run, workspace = seed_run(h)
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, run)
        reviewed = row_proposal_identity(job)
        assert reviewed == identity_of(run, job.completed_at, RESULT)
        require_reviewed(db, job, reviewed)
        # A stale projection (another result's digest), the identity a reviewer read from it included: refused.
        other = {**RESULT, 'validation': {**RESULT['validation'], 'ranked_turns': {**RANKED, 'decision': 'avoidable'}}}
        job.result_summary = job_result_projection('generation', other)
        db.flush()
        stale = row_proposal_identity(job)
        for identity in (stale, reviewed):
            with pytest.raises(Problem) as refused:
                require_reviewed(db, job, identity)
            assert refused.value.code == 'PROPOSAL_CHANGED'
        # A projection with no digest (a legacy row): nothing to bind; the strict result is never applied unreviewed.
        job.result_summary = {key: value for key, value in job.result_summary.items() if key != PROPOSAL_DIGEST}
        db.flush()
        assert row_proposal_identity(job) is None
        with pytest.raises(Problem) as refused:
            require_reviewed(db, job, None)
        assert refused.value.code == 'PROPOSAL_REVIEW_REQUIRED'
        with pytest.raises(Problem) as refused:
            require_reviewed(db, job, reviewed)
        assert refused.value.code == 'PROPOSAL_CHANGED'
    detail = h.get('coordinator', f'/api/jobs/{run}')['job']
    assert detail['proposal_identity'] is None


def test_legacy_inline_pages_read_payload_and_identity_together_and_refuse_a_stale_projection(h):
    rows = [{'person_id': str(index), 'shift_id': 'clinic' if index % 2 else 'other', 'exclusions': []}
            for index in range(6)]
    result = {**RESULT, 'candidate_evidence': rows}
    run, _ = seed_run(h, result, metadata=False)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, run).read_metadata is None
    page = h.get('coordinator', f'/api/jobs/{run}/evidence?limit=2')
    detail = h.get('coordinator', f'/api/jobs/{run}')['job']
    assert page['proposal_identity'] == detail['proposal_identity'] is not None
    # A page belongs to one shift filter: its identity differs, so it cannot continue an unfiltered review.
    clinic = h.get('coordinator', f'/api/jobs/{run}/evidence?limit=2&shift_id=clinic')
    assert clinic['identity'] != page['identity'] and clinic['proposal_identity'] == page['proposal_identity']
    assert page_identity(page['proposal_identity'], None, None, 'clinic') == clinic['identity']
    h.get('coordinator', f'/api/jobs/{run}/evidence?limit=2&offset=2&shift_id=clinic&identity=' + page['identity'],
          status=409)
    # The inline payload is replaced without its projection: pages identify nothing, so a bound review is refused.
    store(h, run, result={**result, 'candidate_evidence': [{**rows[0], 'person_id': 'other'}, *rows[1:]]})
    stale = h.get('coordinator', f'/api/jobs/{run}/evidence?limit=2')
    assert stale['proposal_identity'] is None and stale['identity'] is None
    h.get('coordinator', f'/api/jobs/{run}/evidence?limit=2&identity=' + page['identity'], status=409)


def test_stored_rows_from_another_artifact_are_refused_even_at_equal_count(h):
    rows = [{'person_id': str(index), 'shift_id': 'clinic', 'exclusions': []} for index in range(4)]
    run, _ = seed_run(h)
    reference = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': 4, 'digest': digest(rows)}
    replacement = [{**row, 'person_id': 'x' + row['person_id']} for row in rows]
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, run)
        job.result = {**RESULT, CANDIDATE_EVIDENCE_REF: reference}
        job.result_summary = job_result_projection('generation', {**job.result, 'candidate_evidence': rows})
        db.add_all(m.JobCandidateEvidence(job_id=run, ordinal=index, shift_id='clinic', payload=row)
                   for index, row in enumerate(rows))
    assert h.get('coordinator', f'/api/jobs/{run}/evidence?limit=2')['candidates'] == rows[:2]
    # The result now names a replacement artifact of the same count; the projection still describes the first one.
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(m.JobCandidateEvidence.__table__.delete().where(m.JobCandidateEvidence.job_id == run))
        db.add_all(m.JobCandidateEvidence(job_id=run, ordinal=index, shift_id='clinic', payload=row)
                   for index, row in enumerate(replacement))
    store(h, run, result={**RESULT, CANDIDATE_EVIDENCE_REF: {**reference, 'digest': digest(replacement)}})
    refused = h.get('coordinator', f'/api/jobs/{run}/evidence?limit=2', status=404)
    assert refused['error']['code'] == 'EVIDENCE_NOT_FOUND'


def test_ranked_rows_are_read_a_page_at_a_time_from_the_result_reviewed(h):
    """A long ranked report is never sent whole: the detail carries the first page and the count, later pages come
    from the server bound to the reviewed identity, and a receipt keeps only the bounded report."""
    from apps.api.serialization import RANKED_PAGE, bounded_ranked
    rows = [{'pool': {'goal_id': 'synthetic-goal', 'supervisor_person_id': None}, 'person_id': str(uuid4()), 'tier': 1,
             'rank_category_id': None, 'prior': 0, 'earlier': 0, 'turns': n % 3,
             'links': [{'shift_id': str(uuid4()), 'tier': 1, 'rank_category_id': None, 'reason': None}]}
            for n in range(120)]
    report = {**RANKED, 'rows': rows}
    bounded = bounded_ranked(report)
    assert bounded['rows'] == rows[:RANKED_PAGE] and bounded['row_count'] == 120
    assert bounded_ranked(bounded) == bounded  # an already bounded report keeps its count
    result = {**RESULT, 'validation': {**RESULT['validation'], 'ranked_turns': report}}
    run, _ = seed_run(h, result)
    detail = h.get('coordinator', f'/api/jobs/{run}')['job']
    shown = detail['result']['validation']['ranked_turns']
    assert shown['rows'] == rows[:RANKED_PAGE] and shown['row_count'] == 120
    path = f'/api/jobs/{run}/ranked-turns?identity=' + detail['proposal_identity'] + '&offset='
    page = h.get('coordinator', path + '100')
    assert page['rows'] == rows[100:] and page['total'] == 120
    assert page['proposal_identity'] == detail['proposal_identity']
    h.get('staff', f'/api/jobs/{run}/ranked-turns', status=403)
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, run)
        job.result = {**result, 'validation': {**result['validation'], 'ranked_turns': {**report, 'rows': rows[::-1]}}}
    stale = h.get('coordinator', path + '50', status=409)
    assert stale['error']['code'] == 'EVIDENCE_STALE'


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_the_database_extracts_one_ranked_page_with_its_count_and_identity(request, backend):
    """Issue 3851: a ranked page is cut out by the database in the statement that reads its count and identity, in
    report order, on each backend: the whole row list is never loaded to slice one page."""
    from sqlalchemy import event
    from apps.api.services.job_reads import ranked_turn_page
    h = request.getfixturevalue(backend)
    engine = h.app.state.engine
    rows = [{**RANKED['rows'][0], 'person_id': f'synthetic-{n:03d}', 'turns': n % 3} for n in range(120)]
    result = {**RESULT, 'validation': {**RESULT['validation'], 'ranked_turns': {**RANKED, 'rows': rows}}}
    run, _ = seed_run(h, result)
    statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    def page(offset, limit):
        with transaction(engine) as db:
            job = db.get(m.Job, run)
            expected = row_proposal_identity(job)
            statements.clear()
            event.listen(engine, 'before_cursor_execute', record)
            try:
                value = ranked_turn_page(db, job, offset=offset, limit=limit)
            finally:
                event.remove(engine, 'before_cursor_execute', record)
        [statement] = statements  # rows, count and identity in one statement
        assert ('json_each' if engine.dialect.name == 'sqlite' else 'json_array_elements') in statement
        assert value['proposal_identity'] == expected is not None
        return value

    for offset, limit in ((0, 50), (50, 50), (100, 50), (7, 3), (119, 100), (120, 1), (500, 100)):
        shown = page(offset, limit)
        assert shown['rows'] == rows[offset:offset + limit] and shown['total'] == 120
        assert (shown['offset'], shown['limit']) == (offset, limit)
    # A report without a row list has no rows; a row list of another shape is refused (the next test).
    report = {key: value for key, value in RANKED.items() if key != 'rows'}
    store(h, run, result={**result, 'validation': {**result['validation'], 'ranked_turns': report}})
    assert {k: page(0, 50)[k] for k in ('rows', 'total')} == {'rows': [], 'total': 0}


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_a_ranked_page_past_every_row_or_holding_an_unreadable_row_never_fails_in_the_database(request, backend):
    """Issue 3851: a position past the largest signed 64-bit parameter is an empty page with the count and identity,
    read without binding it, never a database error. A stored row or row list that is not the stored shape is refused
    by its own code: never decoded, shown or read as missing, while pages without it still read in report order from
    the top-level ORDER BY of one statement."""
    from sqlalchemy import event
    from apps.api.services.job_reads import SIGNED_BIGINT_MAX, ranked_turn_page
    h = request.getfixturevalue(backend)
    engine = h.app.state.engine
    rows = [{**RANKED['rows'][0], 'person_id': f'synthetic-{n:03d}', 'turns': n % 3} for n in range(120)]

    def with_rows(value):
        return {**RESULT, 'validation': {**RESULT['validation'], 'ranked_turns': {**RANKED, 'rows': value}}}

    run, _ = seed_run(h, with_rows(rows))
    with transaction(engine) as db:
        identity = row_proposal_identity(db.get(m.Job, run))
    assert identity is not None
    statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    def page(offset, limit):
        statements.clear()
        event.listen(engine, 'before_cursor_execute', record)
        try:
            with transaction(engine) as db:
                return ranked_turn_page(db, db.get(m.Job, run), offset=offset, limit=limit)
        finally:
            event.remove(engine, 'before_cursor_execute', record)

    # Each side of the bound on each backend (SQLite ordinals start at 0, PostgreSQL ordinals at 1), then far past it.
    for offset in (SIGNED_BIGINT_MAX - 101, SIGNED_BIGINT_MAX - 100, SIGNED_BIGINT_MAX, SIGNED_BIGINT_MAX + 1):
        shown = h.get('coordinator', f'/api/jobs/{run}/ranked-turns?offset={offset}&limit=100&identity={identity}')
        assert shown == {'rows': [], 'total': 120, 'offset': offset, 'limit': 100, 'proposal_identity': identity}
    far = page(10 ** 30, 100)
    assert (far['rows'], far['total'], far['proposal_identity']) == ([], 120, identity)
    shown = page(7, 3)
    assert shown['rows'] == rows[7:10]
    [statement] = [s for s in statements if 'ranked_page' in s]
    assert statement.rstrip().endswith('ORDER BY ranked_page.ordinal')
    assert 'json_group_array' not in statement and 'json_agg' not in statement
    # SQLite reads a JSON string row as bare text that json() refuses; no backend may decode or show it.
    broken = [*rows[:3], 'synthetic-text', *rows[4:60], 7, *rows[61:90], None, *rows[91:]]
    store(h, run, result=with_rows(broken))
    for offset, limit in ((0, 50), (3, 1), (55, 10), (60, 1), (85, 10)):
        with pytest.raises(Problem) as refused:
            page(offset, limit)
        assert (refused.value.status, refused.value.code) == (500, 'RANKED_TURNS_UNREADABLE')
    for offset, limit in ((4, 50), (61, 29), (91, 100)):
        shown = page(offset, limit)
        assert shown['rows'] == broken[offset:offset + limit] and shown['total'] == 120
    body = h.get('coordinator', f'/api/jobs/{run}/ranked-turns?offset=0', status=500)
    assert body['error']['code'] == 'RANKED_TURNS_UNREADABLE' and 'synthetic-text' not in str(body)
    for malformed in ({'x': 1}, 'rows', None):
        store(h, run, result=with_rows(malformed))
        with pytest.raises(Problem) as refused:
            page(0, 50)
        assert refused.value.code == 'RANKED_TURNS_UNREADABLE'

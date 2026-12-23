"""Retain the exact generated candidate evidence with its completed job."""
import csv
import io
import json

from sqlalchemy import delete, insert
from sqlalchemy.exc import DBAPIError

from apps.api.db import _write_timeouts
from apps.api.models import JobCandidateEvidence
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, job_result_projection
from apps.api.services.generation_resume import clear_candidate_evidence
from apps.api.workspace_baselines import generation_manifest
from packages.domain.input_manifest import digest_rows

PORTION = 1000  # rows of one insert, and of one early write


def evidence_batches(dialect, job_id, evidence):
    for start in range(0, len(evidence), PORTION):
        rows = enumerate(evidence[start:start + PORTION], start)
        if dialect.name == 'postgresql':
            buffer = io.StringIO()
            # PostgreSQL CSV distinguishes an unquoted NULL from a quoted empty string.
            writer = csv.writer(buffer, quoting=csv.QUOTE_NOTNULL)
            writer.writerows((job_id, ordinal, row.get('shift_id'), json.dumps(row)) for ordinal, row in rows)
            yield buffer.getvalue()
        else:
            yield [{'job_id': job_id, 'ordinal': ordinal, 'shift_id': row.get('shift_id'), 'payload': row}
                   for ordinal, row in rows]


def prepare_evidence_rows(db, job_id, evidence):
    return list(evidence_batches(db.get_bind().dialect, job_id, evidence)) if evidence else []


def reference_evidence(result):
    """The result with a reference in place of its candidate rows, and the counts only the rows can give."""
    evidence = result['candidate_evidence']
    external = {key: value for key, value in result.items() if key != 'candidate_evidence'}
    external[CANDIDATE_EVIDENCE_REF] = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(evidence),
                                        'digest': digest_rows(evidence)}
    return external, job_result_projection('generation', {**external, 'candidate_evidence': evidence})['evidence']


def store_evidence_portion(db, job_id, batch, *, first):
    """Write one portion ahead of its reference. Until the job's row holds that reference, nobody reads these rows.

    The caller holds the lock on that row which the insert takes anyway. A renewal of the lease waits for it, so each
    portion is its own short transaction. On PostgreSQL it does not take the writer lock that all saves share; SQLite has
    a single writer, which each portion holds for its short time."""
    if first:  # whatever an attempt that ended early left behind
        db.connection().execute(delete(JobCandidateEvidence.__table__).where(JobCandidateEvidence.job_id == job_id))
    _insert_evidence(db.connection(), [batch])


def _copy_evidence(connection, batches):
    statement = 'COPY job_candidate_evidence (job_id, ordinal, shift_id, payload) FROM STDIN (FORMAT CSV)'
    driver = connection.dialect.loaded_dbapi
    try:
        with connection.connection.driver_connection.cursor() as cursor:
            if state := connection.info.get('rota_write'):
                _write_timeouts(connection, cursor, state)
            with cursor.copy(statement) as stream:
                for batch in batches:
                    stream.write(batch)
    except driver.Error as error:
        raise DBAPIError.instance(statement, None, error, driver.Error, hide_parameters=True) from error


def prepare_completed_candidate_evidence(db, job, baseline, result):
    evidence = (result or {}).get('candidate_evidence')
    has_evidence = isinstance(evidence, list)
    if has_evidence:
        result = {key: value for key, value in result.items() if key != 'candidate_evidence'}
        result[CANDIDATE_EVIDENCE_REF] = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(evidence),
                                          'digest': digest_rows(evidence)}
    manifest = generation_manifest(baseline, job.input_snapshot, job=job,
                                   requester_id=job.requested_by, result=result, status=job.status)
    if has_evidence:
        job.result_summary = job_result_projection(job.kind, {**result, 'candidate_evidence': evidence})
    return result, manifest, prepare_evidence_rows(db, job.id, evidence if has_evidence else None)


def persist_completed_candidate_evidence(db, job, batches):
    if not batches and ((job.result or {}).get(CANDIDATE_EVIDENCE_REF) or {}).get('count'):
        return  # stored ahead of this result (store_evidence_portion)
    # Replace earlier rows in the same transaction as the new result and reference.
    clear_candidate_evidence(db, job, replacing=True)
    if batches:
        _insert_evidence(db.connection(), batches)


def _insert_evidence(connection, batches):
    if connection.dialect.name == 'postgresql':
        _copy_evidence(connection, batches)
    else:
        statement = insert(JobCandidateEvidence.__table__)
        for batch in batches:
            connection.execute(statement, batch)

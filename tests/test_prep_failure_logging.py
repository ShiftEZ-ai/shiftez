"""Structured prep failure logging on filled and partial snapshots with zero PII leakage."""
import json
import re

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.logging_setup import JsonFormatter
from apps.worker import main as worker
from apps.worker.failure_logging import exception_chain, job_exception_fields, preparation_input_fields
from tests.test_worker_write_timeouts import generation_job


_APP_FRAME_RE = re.compile(r'^(apps|packages)/.+:\d+:.+$')

PII_SENTINELS = (
    'Synthetic Person Alice Secret',
    'alice.secret@example.invalid',
    'SYNTH_PREP_TOKEN_9981',
    'PRIVATE_TENANT_NOTE_XYZ',
)


def test_preparation_input_fields_handles_filled_partial_and_hostile_snapshots():
    filled_fp = 'a' * 64
    filled = {
        'input_fingerprint': filled_fp,
        'input': {
            'input_manifest': {'dirty_hint': {'input_revision': 42}},
            'workspace': {'revision': 7},
            'fingerprint': filled_fp,
            'people': {'p1': {'display_name': PII_SENTINELS[0], 'email': PII_SENTINELS[1]}},
        },
    }
    assert preparation_input_fields(filled) == {'input_revision': 42, 'input_fingerprint': filled_fp}

    partial = {
        'input': {
            '_deferred_generation': True,
            'workspace': {'revision': 11},
        },
    }
    assert preparation_input_fields(partial) == {'input_revision': 11, 'input_fingerprint': None}

    hostile = {
        'input_fingerprint': f'not-hex-{PII_SENTINELS[1]}',
        'input': {
            'input_manifest': {'dirty_hint': {'input_revision': PII_SENTINELS[0]}},
            'workspace': {'revision': True},
            'fingerprint': PII_SENTINELS[2],
        },
    }
    assert preparation_input_fields(hostile) == {'input_revision': None, 'input_fingerprint': None}
    assert preparation_input_fields({}) == {'input_revision': None, 'input_fingerprint': None}
    assert preparation_input_fields({'input': None}) == {'input_revision': None, 'input_fingerprint': None}


def test_job_exception_fields_records_redacted_chain_and_first_app_frame():
    from packages.domain.time import aware

    class _BadTimestamp(str):
        def replace(self, *_args):
            try:
                raise ValueError(f'{PII_SENTINELS[0]} {PII_SENTINELS[1]}')
            except ValueError as cause:
                raise RuntimeError(f'{PII_SENTINELS[2]} {PII_SENTINELS[3]}') from cause

    with pytest.raises(RuntimeError) as exc_info:
        aware(_BadTimestamp(PII_SENTINELS[0]))

    fields = job_exception_fields(exc_info.value)
    assert fields['exception_type'] == 'RuntimeError'
    assert fields['exception_chain'] == ['RuntimeError', 'ValueError']
    assert exception_chain(exc_info.value) == ['RuntimeError', 'ValueError']
    assert fields['first_app_frame'] is not None
    assert _APP_FRAME_RE.fullmatch(fields['first_app_frame'])
    assert fields['first_app_frame'].startswith('packages/domain/time.py:')
    serialised = json.dumps(fields)
    for sentinel in PII_SENTINELS:
        assert sentinel not in serialised


@pytest.mark.parametrize('snapshot_kind', ['filled', 'partial_deferred', 'partial_truncated'])
def test_generation_preparation_failure_logs_redacted_metadata_on_filled_and_partial_snapshots(
    h, monkeypatch, caplog, snapshot_kind,
):
    job_id = generation_job(h)
    valid_fp = 'b' * 64
    expected_revision = 19 if snapshot_kind == 'filled' else 5 if snapshot_kind == 'partial_deferred' else None
    expected_phase = 'deferred_preparation' if snapshot_kind == 'partial_deferred' else 'generation_preparation'

    filled_snapshot = None
    if snapshot_kind == 'filled':
        from packages.domain.solver_rules import COMPILER_VERSION

        with transaction(h.app.state.engine) as db:
            ws_id = db.get(m.Job, job_id).workspace_id
        filled_snapshot = h.snapshot({'id': ws_id})
        filled_snapshot['generation_engine'] = 'cp_sat'
        filled_snapshot['compiler_version'] = COMPILER_VERSION
        filled_snapshot['input_manifest'] = {
            **(filled_snapshot.get('input_manifest') or {}),
            'dirty_hint': {'input_revision': expected_revision},
        }
        first_pid = next(iter(filled_snapshot['people']))
        filled_snapshot['people'][first_pid] = {
            **filled_snapshot['people'][first_pid],
            'display_name': PII_SENTINELS[0],
            'email': PII_SENTINELS[1],
        }

    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, job_id)
        if snapshot_kind == 'filled':
            job.input_fingerprint = valid_fp
            job.input_snapshot = filled_snapshot
        elif snapshot_kind == 'partial_deferred':
            job.input_fingerprint = valid_fp
            job.input_snapshot = {
                '_deferred_generation': True,
                'workspace': {'id': job.workspace_id, 'revision': expected_revision},
                'requester_note': PII_SENTINELS[3],
            }
        else:
            job.input_fingerprint = valid_fp
            job.input_snapshot = {
                'partial_note': PII_SENTINELS[0],
                'contact': PII_SENTINELS[1],
            }

    def _fail_prepare(*_args, **_kwargs):
        from packages.domain.time import aware

        class _BoomStamp(str):
            def replace(self, *_a):
                try:
                    raise ValueError(f'bad person {PII_SENTINELS[0]} <{PII_SENTINELS[1]}>')
                except ValueError as cause:
                    raise RuntimeError(f'prep crash token={PII_SENTINELS[2]} note={PII_SENTINELS[3]}') from cause

        aware(_BoomStamp(PII_SENTINELS[0]))

    monkeypatch.setattr(worker, 'prepare_deferred_generation', _fail_prepare)

    with caplog.at_level('WARNING', logger='rota.worker'):
        for _ in range(5):
            if not worker.process_one(h.app.state.engine, solver_workers=1):
                break
            if any(record.getMessage() == 'generation_preparation_failed' for record in caplog.records):
                break

    records = [record for record in caplog.records if record.getMessage() == 'generation_preparation_failed']
    assert len(records) == 1
    record = records[0]
    logged = json.loads(JsonFormatter().format(record))

    assert logged['job_id'] == job_id
    assert logged['phase'] == expected_phase
    assert logged['input_revision'] == expected_revision
    assert logged['input_fingerprint'] == valid_fp
    assert logged['error_code'] == 'RuntimeError'
    assert logged['exception_type'] == 'RuntimeError'
    assert logged['exception_chain'] == ['RuntimeError', 'ValueError']
    assert isinstance(logged['first_app_frame'], str) and _APP_FRAME_RE.fullmatch(logged['first_app_frame'])
    assert logged['first_app_frame'].startswith('packages/domain/time.py:')
    assert record.exc_info is None and 'stack' not in logged

    # Zero PII/names in ANY emitted log record or in public job status.
    for item in caplog.records:
        formatted = JsonFormatter().format(item)
        for sentinel in PII_SENTINELS:
            assert sentinel not in formatted

    public_job = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert public_job['status'] == 'failed' and public_job['error_code'] == 'RuntimeError'
    public_serialised = json.dumps(public_job)
    for sentinel in PII_SENTINELS:
        assert sentinel not in public_serialised
    assert 'first_app_frame' not in public_serialised and 'exception_chain' not in public_serialised

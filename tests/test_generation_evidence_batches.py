"""PostgreSQL COPY input for completed candidate evidence, before any database work."""
import csv
import io
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from apps.worker import generation_evidence

POSTGRES = SimpleNamespace(name='postgresql')
PORTION = generation_evidence.PORTION


@pytest.mark.parametrize('count', [0, 1, PORTION - 1, PORTION, PORTION + 1, 2 * PORTION + 1])
def test_copy_batches_match_full_csv_writer_and_round_trip(count):
    job_id = 'job,"雪"\r\n'
    shifts = [{}, {'shift_id': None}, {'shift_id': ''}, {'shift_id': 'a,"b\r\nc\td\\🔎'}]
    rows = [{**shifts[i % len(shifts)], 'person_id': str(i), 'eligible_and_available': False,
             'exclusions': [{'code': 'UNAVAILABLE', 'detail': '"\r\n\t\\☃', 'ids': [None, '', i]}]}
            for i in range(count)]
    original = deepcopy(rows)
    batches = list(generation_evidence.evidence_batches(POSTGRES, job_id, rows))
    assert rows == original
    for start, batch in zip(range(0, count, PORTION), batches, strict=True):
        portion = original[start:start + PORTION]
        reference = io.StringIO()
        writer = csv.writer(reference, quoting=csv.QUOTE_NOTNULL)
        writer.writerows((job_id, i, row.get('shift_id'), json.dumps(row)) for i, row in enumerate(portion, start))
        assert batch.encode() == reference.getvalue().encode()

        # The default reader collapses NULL and empty strings. The byte comparison distinguishes them.
        records = csv.reader(io.StringIO(batch, newline=''))
        for i, (record, row) in enumerate(zip(records, portion, strict=True), start):
            job, ordinal, shift, payload = record
            assert (job, ordinal, shift) == (job_id, str(i), row.get('shift_id') or '')
            assert json.loads(payload) == row


def test_csv_writer_work_does_not_grow_with_exclusions(monkeypatch):
    writer = csv.writer
    lengths = []

    def measure(buffer, **kwargs):
        def write(text):
            lengths.append(len(text))
            return buffer.write(text)

        return writer(SimpleNamespace(write=write), **kwargs)

    monkeypatch.setattr(csv, 'writer', measure)
    exclusions = [{'code': 'RESTRICTION', 'rule_id': str(i), 'rule_revision': 3} for i in range(256)]
    rows = [{'shift_id': 'same', 'exclusions': reasons} for reasons in ([], exclusions)]
    batch, = generation_evidence.evidence_batches(POSTGRES, 'job', rows)
    assert [json.loads(record[3]) for record in csv.reader(io.StringIO(batch))] == rows
    small, large = lengths
    assert large == small

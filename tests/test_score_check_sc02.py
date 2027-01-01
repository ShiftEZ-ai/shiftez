"""Score Check keeps a completed AI extraction when its period is edited."""
import copy

import pytest

pytestmark = pytest.mark.usefixtures('score_check_enabled')

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import score_check
from apps.worker import score_check as worker

from .test_score_check_ai import queued_file


def test_period_edit_preserves_completed_ai_extraction_and_filters_effective_assignments(h, monkeypatch):
    content = (
        b'person,date,duty\n'
        b'Fictional Private Staff,2026-10-04,AM\n'
        b'Fictional Private Staff,2026-10-08,AM\n'
    )
    _profile, batch_id, source_id, job_id = queued_file(h, content=content)

    def extract(profile, prompt, files, schema, *, settings, audit, validate):
        from apps.api.services.score_check_parser import parse_score_check_file

        extraction = parse_score_check_file(files[0], group='Synthetic group')
        extraction['warnings'] = [{'file_ref': extraction['files'][0]['file_ref'],
                                   'message': 'Synthetic AI reading note'}]
        return validate(extraction), {}

    monkeypatch.setattr('apps.api.services.score_check_provider.extract', extract)
    assert worker.process_one(h.app.state.engine, h.settings)

    with transaction(h.app.state.engine) as db:
        source = db.get(m.ImportSource, source_id)
        ai_extraction = copy.deepcopy(source.extraction)
        assert source.extraction_job_id == job_id
        assert len(ai_extraction['assignments']) == 2
        assert ai_extraction['warnings'][0]['message'] == 'Synthetic AI reading note'

    batch = h.get('coordinator', f'/api/score-checks/{batch_id}')['batch']

    def reparsing_is_a_bug(*args, **kwargs):
        pytest.fail('Editing a period must not replace a completed AI extraction with local parsing')

    monkeypatch.setattr(score_check, 'parse_score_check_file', reparsing_is_a_bug)
    updated = h.command('coordinator', 'score_check.update', {
        'batch_id': batch_id,
        'name': 'Reviewed synthetic import',
        'files': [{'source_id': source_id, 'starts_on': '2026-10-04', 'ends_on': '2026-10-06'}],
    }, revision=batch['revision'])['batch']

    assert updated['files'][0]['result']['assignment_count'] == 1
    assert updated['files'][0]['result']['warnings'] == ['Synthetic AI reading note']
    with transaction(h.app.state.engine) as db:
        source = db.get(m.ImportSource, source_id)
        assert source.extraction == ai_extraction


def ai_reading(h, monkeypatch, content, *, inferred, **period):
    """A file the provider has read: the reading carries a meaning and a note that no local parse gives."""
    _profile, batch_id, source_id, _job = queued_file(h, content=content)
    with transaction(h.app.state.engine, write=True) as db:
        batch = db.get(m.ScoreCheckImportBatch, batch_id)
        if inferred:
            batch.starts_on, batch.ends_on, batch.period_inferred = None, None, True

    def extract(profile, prompt, files, schema, *, settings, audit, validate):
        from apps.api.services.score_check_parser import parse_score_check_file

        extraction = parse_score_check_file(files[0], group='Synthetic group', **period)
        extraction['unparsed'] = []
        extraction['duty_codes'][0].update(meaning_as_written='Morning session as the provider read it', kind='duty')
        extraction['warnings'] = [{'file_ref': extraction['files'][0]['file_ref'], 'message': 'Synthetic AI reading note'}]
        return validate(extraction), {}

    monkeypatch.setattr('apps.api.services.score_check_provider.extract', extract)
    assert worker.process_one(h.app.state.engine, h.settings)
    return batch_id, source_id, stored_reading(h, source_id)


def stored_reading(h, source_id):
    with transaction(h.app.state.engine) as db:
        return copy.deepcopy(db.get(m.ImportSource, source_id).extraction)


def edit_period(h, batch_id, source_id, starts_on, ends_on, batch_period=()):
    batch = h.get('coordinator', f'/api/score-checks/{batch_id}')['batch']
    batch = h.command('coordinator', 'score_check.update', {'batch_id': batch_id, 'name': 'Synthetic import', **dict(batch_period),
        'files': [{'source_id': source_id, 'starts_on': starts_on, 'ends_on': ends_on}]},
        revision=batch['revision'])['batch']
    return batch['files'][0]['result'], [g for g in batch['gaps'] if g['kind'] == 'unreadable']


def test_another_month_dates_the_ai_reading_again_and_keeps_what_it_read(h, monkeypatch):
    batch_id, source_id, reading = ai_reading(h, monkeypatch, b'person,4,5\nFictional Private Staff,AM,AM\n',
        inferred=True, period_start='2025-10-01', period_end='2025-11-01')
    assert [a['date'] for a in reading['assignments']] == ['2025-10-04', '2025-10-05']

    result, unreadable = edit_period(h, batch_id, source_id, '2026-10-01', '2026-11-01')

    assert (result['assignment_count'], unreadable) == (2, [])
    assert stored_reading(h, source_id) == {**reading, 'assignments': [
        {**a, 'date': a['date'].replace('2025', '2026')} for a in reading['assignments']]}
    edit_period(h, batch_id, source_id, '2025-10-01', '2025-11-01')
    assert stored_reading(h, source_id) == reading


def test_a_longer_period_adds_its_new_days_to_the_ai_reading(h, monkeypatch):
    batch_id, source_id, reading = ai_reading(h, monkeypatch, (
        b'person,date,duty\n'
        b'Fictional Private Staff,2026-10-04,AM\n'
        b'Second Fictional Staff,2026-10-12,AM\n'
        b'Second Fictional Staff,2026-10-20,AM\n'
    ), inferred=False, period_start='2026-10-04', period_end='2026-10-11')
    assert len(reading['assignments']) == 1

    result, _ = edit_period(h, batch_id, source_id, '2026-10-04', '2026-10-18',
                            {'starts_on': '2026-10-04', 'ends_on': '2026-10-18'})

    assert result['assignment_count'] == 2
    stored = stored_reading(h, source_id)
    assert [a['date'] for a in stored['assignments']] == ['2026-10-04', '2026-10-12']
    assert stored['assignments'][0] == reading['assignments'][0]
    assert stored['people'][0] == reading['people'][0]
    assert [p['as_written'] for p in stored['people']] == ['Fictional Private Staff', 'Second Fictional Staff']
    assert (stored['duty_codes'], stored['warnings']) == (reading['duty_codes'], reading['warnings'])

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

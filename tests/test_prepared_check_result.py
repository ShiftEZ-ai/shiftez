"""A check result is walked and encoded before the writer is taken, and stored as the same bytes as before."""
import json
from copy import copy, deepcopy

import pytest
from sqlalchemy import text

from apps.api import db as database, models as m
from apps.api.db import PreparedJson, encode_json, transaction
from apps.api.errors import Problem
from apps.worker import main as worker


def queue_check(h):
    draft = h.shift(h.workspace())['workspace']
    return h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'validation'},
                     revision=draft['revision'])['job']


def stored(h, job):
    with transaction(h.app.state.engine) as db:
        result, metadata, summary, workspace_id, status = db.execute(text(
            'SELECT result, read_metadata, result_summary, workspace_id, status FROM jobs WHERE id = :id'),
            {'id': job['id']}).one()
        validation = db.scalar(text('SELECT validation FROM workspaces WHERE id = :id'), {'id': workspace_id})
    return [value if isinstance(value, str) else json.dumps(value) for value in (validation, result, metadata, summary)], status


def test_prepared_text_is_what_the_plain_value_would_store():
    value = {'findings': [{'title': 'Zoë “quoted”', 'n': 1.5}], 'coverage': {}, 'none': None}
    prepared = PreparedJson(value)
    longer = prepared.adding('checked_revision', 7)
    assert prepared == value and encode_json(prepared) == json.dumps(value)
    assert encode_json(longer) == json.dumps({**value, 'checked_revision': 7}) and type(longer) is PreparedJson
    assert type({**prepared, 'coverage': 1}) is dict  # a changed copy is checked and encoded again
    assert encode_json(longer.adding('coverage', 1)) == json.dumps({**value, 'checked_revision': 7, 'coverage': 1})
    assert encode_json(PreparedJson({}).adding('a', 1)) == '{"a": 1}'
    for changed in (copy(prepared), deepcopy(prepared)):  # a copy may be changed, so it keeps no text
        changed['coverage'] = 2
        assert type(changed) is dict and encode_json(changed) == json.dumps({**value, 'coverage': 2})
    with pytest.raises(Problem):
        PreparedJson({'definition': {'strict_weekly_group': 'x'}})


def test_finished_check_is_walked_once_and_outside_the_writer(h, monkeypatch):
    job, seen, finishing = queue_check(h), [], []
    walk, finish = database.require_compatible_formats, worker.finish_job

    def walked(value):
        if isinstance(value, dict) and 'findings' in value and 'coverage' in value:
            seen.append(bool(finishing))
        return walk(value)

    def finished(*args, **options):
        finishing.append(True)
        try:
            return finish(*args, **options)
        finally:
            finishing.pop()
    monkeypatch.setattr(database, 'require_compatible_formats', walked)
    monkeypatch.setattr(worker, 'finish_job', finished)
    assert worker.process_one(h.app.state.engine, settings=h.settings)
    (validation, result, *_), status = stored(h, job)
    assert status == 'succeeded' and seen == [False]
    validation, result = json.loads(validation), json.loads(result)
    assert list(result) == [*validation, 'checked_revision'] and {**validation, 'checked_revision': result['checked_revision']} == result


def test_a_refused_format_still_fails_the_check_with_its_own_code(h, monkeypatch):
    from apps.api.services import planning
    revalidate = planning.revalidate

    def refused(*args, **options):
        return {**revalidate(*args, **options), 'strict_weekly_group': 'synthetic'}
    job = queue_check(h)
    monkeypatch.setattr(planning, 'revalidate', refused)
    assert worker.process_one(h.app.state.engine, settings=h.settings) is True
    (validation, result, *_), status = stored(h, job)
    with transaction(h.app.state.engine) as db:
        attempts, error_code = db.execute(text(
            'SELECT attempts, error_code FROM jobs WHERE id = :id'), {'id': job['id']}).one()
    assert status == 'failed' and error_code == 'SUPERVISION_READ_ONLY' and attempts == 1
    assert result == 'null' and json.loads(validation).get('strict_weekly_group') != 'synthetic'

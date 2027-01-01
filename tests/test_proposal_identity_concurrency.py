"""Issue 3851: a run's detail returns the identity of the result it shows, read in the same statement.

The result is replaced (same run, inputs and completion time; only one proposed link differs) right after the detail
read loads the row. Under PostgreSQL READ COMMITTED a second statement would see the replacement, so an identity read
separately would name a result the reviewer never saw. Putting back exactly the result shown must give back exactly
the identity shown. Only the public API and the ORM are used, so the same test runs against any version of the reader.
"""
from uuid import uuid4

import pytest
from sqlalchemy import event

from apps.api import models as m
from apps.api.db import transaction
from .unit_seed import fast_workspace

RESULT = {'status': 'candidate_feasible', 'input_fingerprint': 'frozen', 'removals': [],
          'additions': [{'shift_id': 's1', 'participant': {'person_id': 'a', 'supervisor_person_id': 'first-lead'}}],
          'validation': {'valid': True}}
REPLACED = {**RESULT, 'additions': [{'shift_id': 's1', 'participant': {'person_id': 'a',
                                                                     'supervisor_person_id': 'other-lead'}}]}


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_detail_identity_is_the_identity_of_the_result_it_shows(request, backend):
    h = request.getfixturevalue(backend)
    engine = h.app.state.engine
    run = str(uuid4())
    workspace = fast_workspace(h)
    with transaction(engine, write=True) as db:
        db.add(m.Job(id=run, department_id=h.seed['department_id'], workspace_id=workspace['id'],
                     requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                     input_fingerprint='frozen', input_snapshot={'fingerprint': 'frozen'}, result=RESULT,
                     completed_at=m.now()))
    state = {'armed': True}

    def replace_after_load(connection, cursor, statement, parameters, context, executemany):
        # Disarm first: the replacement's own statements pass through this listener too.
        if not state['armed'] or 'result_summary' not in statement or 'FROM jobs' not in statement:
            return
        state['armed'] = False
        with transaction(engine, write=True) as db:
            db.get(m.Job, run).result = REPLACED
        state['replaced'] = True

    path = f'/api/jobs/{run}'
    event.listen(engine, 'after_cursor_execute', replace_after_load)
    try:
        shown = h.get('coordinator', path)['job']
    finally:
        event.remove(engine, 'after_cursor_execute', replace_after_load)
    assert state.get('replaced') and shown['proposal_identity']
    with transaction(engine) as db:
        assert db.get(m.Job, run).result == REPLACED
    # Put back exactly what was shown and read again with nothing in between.
    with transaction(engine, write=True) as db:
        db.get(m.Job, run).result = RESULT if shown['result']['additions'] == RESULT['additions'] else REPLACED
    again = h.get('coordinator', path)['job']
    assert again['result']['additions'] == shown['result']['additions']
    assert again['proposal_identity'] == shown['proposal_identity']

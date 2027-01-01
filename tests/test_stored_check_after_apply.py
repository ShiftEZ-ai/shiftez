"""Apply that checks the whole rota itself stores a check every reader counts as current: nobody has to check it again."""
import json

import pytest
from sqlalchemy import delete, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from apps.worker.main import process_one
from packages.contracts.schemas import INTERNAL_CHECK_KEYS
from .test_generation_population import apply, create, scope

BACKENDS = ['h', pytest.param('pg', marks=pytest.mark.postgres)]


def assert_check_current(h, workspace, *, selection_proof=None):
    """What the next reader gets (a reload, a live update, another planner), with no check left for a worker to do.

    `selection_proof`: the report of a strict order. Apply proves the order only within what its run could change, so that
    is not stored as the rota's own proof, and Submit proves the order again."""
    read = h.detail(workspace)['workspace']
    with transaction(h.app.state.engine) as db:
        waiting = db.scalars(select(m.Job.id).where(m.Job.workspace_id == workspace['id'], m.Job.kind == 'validation',
                                                    m.Job.status.in_(('queued', 'running')))).all()
        row = db.get(m.Workspace, workspace['id'])
        stored = row.validation
        acquired = []
        fresh = planning.revalidate(db, row, store=False, include_internal=True, data_out=acquired)
        reused = planning.complete_check(stored, acquired[0], acquired[0]['department'].get('generation_defaults'))
    assert read['validation_current'] is True and not waiting
    # Submit and the next edit reuse it, so it says exactly what a check made now says.
    assert reused is (selection_proof is None)
    changing = {'evaluated_at', 'fix_list_delta', 'fix_list_state'}  # when, and what changed since the check before
    if selection_proof:
        assert selection_proof not in stored and fresh[selection_proof]['decision'] == 'proven'
        changing.add(selection_proof)
    assert stored.keys() - changing == fresh.keys() - changing
    for key in fresh.keys() - changing:
        was, now = (json.loads(json.dumps(check[key], default=str)) for check in (stored, fresh))
        if key == 'input_manifest':  # its hint counts every write of the organisation; the token names the inputs
            was, now = ({part: value for part, value in side.items() if part != 'dirty_hint'} for side in (was, now))
        assert was == now, key
    assert not INTERNAL_CHECK_KEYS & read['validation'].keys()
    return read


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('way', ['a run for chosen people', 'no worker reports'])
def test_the_check_stored_by_apply_counts_as_current(request, backend, way):
    h = request.getfixturevalue(backend)
    workspace = h.shift(h.workspace(), people=[])['workspace']
    chosen = scope('person_ids', h.seed['people'][0]) if way == 'a run for chosen people' else None
    job = create(h, workspace, chosen)
    process_one(h.app.state.engine)
    if chosen is None:
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(delete(m.WorkerHeartbeat))
    reply = apply(h, workspace, job)
    assert reply['reconciliation']['status'] == 'applied'
    assert not INTERNAL_CHECK_KEYS & reply['validation'].keys()
    read = assert_check_current(h, reply['workspace'])
    # Its Undo, and the way to review.
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Undo the applied run'}, target=workspace['id'],
                       revision=read['revision'])['workspace']
    assert not h.detail(undone)['shifts'][0]['participants']


@pytest.mark.parametrize('backend', BACKENDS)
def test_a_check_stored_without_its_parts_is_cleared_by_one_check(request, backend):
    """Rotas applied before this was repaired: not current until someone checks once, and current from then on."""
    h = request.getfixturevalue(backend)
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job = create(h, workspace, scope('person_ids', h.seed['people'][0]))
    process_one(h.app.state.engine)
    applied = apply(h, workspace, job)['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        row.validation = {key: value for key, value in row.validation.items() if key not in INTERNAL_CHECK_KEYS}
    assert h.detail(applied)['workspace']['validation_current'] is False
    h.command('coordinator', 'workspace.validate', {'reason': 'Check it again'}, target=workspace['id'], revision=applied['revision'])
    assert_check_current(h, applied)

"""A session edit is prepared before its save takes the writer (#4356). PostgreSQL runs that read as the API's own role,
which owns no table and cannot pass row-level security; every other test of it runs as the owner."""
import pytest
from sqlalchemy import text

from apps.api import snapshots
from apps.api.services import planning
from .api_command_cases import CASES
from .api_command_sweep import request_body
from .api_refusal_sweep import headers, prepared  # noqa: F401
from .command_freshness import worlds  # noqa: F401
from .test_be18_command_latency import worker_up


@pytest.mark.postgres
@pytest.mark.parametrize('worlds', ['postgres'], indirect=True)
@pytest.mark.parametrize('people', ['nobody', 'one person'])
def test_the_prepared_save_runs_as_the_api_role(prepared, monkeypatch, people):  # noqa: F811
    def with_a_worker(h, *args):
        worker_up(h)  # without one the save takes the staged path, which prepares nothing
        return CASES['shift.update'](h, *args)

    world, change = prepared(with_a_worker, 'shift.update')
    client = world.client(change.role)
    preparations, under_writer, prepare, gather = [], [], planning.prepare_assignment_edit, snapshots._gather_snapshot

    def preparing(db, *args):
        role = db.execute(text('SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user')).one()
        result = prepare(db, *args)
        preparations.append((tuple(role), result is not None and 'verdict' in result.sources))
        return result

    def gathering(db, *args, **kwargs):
        if db.connection().info.get('rota_write'):
            under_writer.append(kwargs.get('own_shifts'))
        return gather(db, *args, **kwargs)

    monkeypatch.setattr(planning, 'prepare_assignment_edit', preparing)
    monkeypatch.setattr(snapshots, '_gather_snapshot', gathering)
    body = request_body('shift.update', change)
    if people == 'nobody':
        body['payload'] = {**body['payload'], 'participants': []}
    reply = client.post('/api/commands', headers=headers(world, client), json=body)
    assert reply.status_code == 200, reply.text
    assert reply.json()['validation']['scope'] == 'command_changes'
    assert preparations == [((False, False), True)]
    # Under the writer only the placement gate of a new person assembles inputs, without a session of the rota.
    assert under_writer == ([[]] if people == 'one person' else [])

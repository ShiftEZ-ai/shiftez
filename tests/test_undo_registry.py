"""Every entry of the client's Undo registry (api.ts UNDO) puts back what its command changed.

The registry is read from the compiled client. Each command is saved through that client against the API, the Undo it
offers is run, and the stored records are compared with those before the change."""
import re
from collections import Counter

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .undo_cases import CASES
from .undo_client import UndoClient, undo_registry
from .unit_seed import SqliteScenarioPool

# What happened stays recorded, a run or an uploaded file keeps what became of it, and sign-ins and requests are counted:
# an Undo adds to these, it is not measured by them.
EVIDENCE = {'record_insertions', 'audit_events', 'command_receipts', 'definition_history', 'change_sets', 'swap_events',
            'rule_source_bindings', 'outbox', 'jobs', 'import_batches', 'staff_import_batches', 'reference_imports', 'source_mappings',
            'sessions', 'rate_limits', 'login_attempts', 'auth_login_events'}
DERIVED = {'workspace_read_projections', 'read_projection_warm_cursors', 'branding_icon_artifacts'}  # rebuilt from the records
# A draft's baselines are append-only: this Undo appends a copy of the earlier baseline with its own evidence, and what the
# command captured stays as history. test_draft_config_items.py compares the copy's evidence with the earlier baseline's.
APPENDED = {'workspace.input.use_all_defaults': {'workspace_baseline_manifests', 'workspace_baseline_dependencies'}}
# Undo adds these again as a new row (a swap or a delegation closes and continues in its successor): they are the same when
# what names them, and all they hold, is the same.
ADDED_AGAIN = {'tag_members': ('tag_id', 'kind', 'member_id'), 'table_views': ('department_id', 'owner_id', 'table_key', 'name'),
               'swap_requests': ('publication_id', 'first_assignment_id'),
               'review_delegations': ('route_id', 'step_key', 'delegator_id', 'delegate_id')}
# Who wrote a version, when and why: an Undo of versioned settings appends the earlier content as a new version.
VERSION_EVIDENCE = {'id', 'actor_id', 'reason', 'created_at', 'previous_id', 'version', 'effective_from'}
VERSIONED_BY = ('department_id', 'identity_id', 'group_id', 'workspace_id')
# Entries that end something. Their Undo brings a record back, so a record it leaves ended is not its history but a fault.
ENDS = re.compile(r'\.(archive|cancel|decline|delete|delete_draft|disable|discard|end|reject|remove|remove_source|retire|retract|'
                  r'revoke|withdraw)$')
APPROVED = {'policies', 'catalogue_conversions', 'scheduling_facts'}


def moves_on(name):
    """What every change moves, the reverse one included: counters, times, a rota's check and what the last change replaced."""
    return name in {'updated_at', 'validation', 'previous', 'previous_definition'} or name.endswith('revision')


def settled(key, old, new):
    """Undoing an approval retires what was approved instead of proposing it again: it is out of force, as before."""
    # A declined proposal is stored as retired too, but nobody approved it.
    retired = key[0] in APPROVED and (old['status'], new['status']) == ('proposed', 'retired') and new['approved_by']
    return {'status', 'active', 'approved_by', 'approved_at'} if retired else set()


def ended(row):
    """A record the change added, which Undo keeps for its history but takes out of force."""
    definition = row.get('definition')
    return (row.get('active') is False or isinstance(definition, dict) and definition.get('active') is False
            or any(row.get(key) for key in ('withdrawn', 'retracted', 'revoked', 'deleted_at', 'archived_at'))
            or row.get('status') in {'withdrawn', 'declined', 'retired', 'undone', 'rejected'})


def stored(h):
    records = {}
    with transaction(h.app.state.engine) as db:
        for table in m.Base.metadata.tables.values():
            if table.name in EVIDENCE | DERIVED:
                continue
            rows = [{name: None if value in ({}, []) else value for name, value in row.items()}  # nothing, stored either way
                    for row in db.execute(select(table)).mappings()]
            if names := ADDED_AGAIN.get(table.name):
                rows.sort(key=ended, reverse=True)  # the row in force stands for the closed ones before it
                named = lambda row: (table.name, *(row[name] for name in names))  # noqa: B023, E731
                in_force = Counter(named(row) for row in rows if not ended(row))
                records |= {named(row): {'in_force': in_force[named(row)], **{name: value for name, value in row.items()
                                         if name not in {'id', 'created_at', 'reopened_from_id'}}} for row in rows}
            elif table.name == 'workspace_baselines':
                for row in sorted(rows, key=lambda row: row['workspace_revision']):  # the latest is the rota's own
                    records[table.name, row['workspace_id']] = {'payload_hash': row['payload_hash']}
            elif table.name.endswith('_versions'):
                for row in sorted(rows, key=lambda row: row['revision']):  # the latest version is the one in force
                    records[table.name, *(row.get(name) for name in VERSIONED_BY)] = {
                        name: value for name, value in row.items() if name not in VERSION_EVIDENCE}
            else:
                records |= {(table.name, *(row[column.name] for column in table.primary_key)): row for row in rows}
    return records


def differences(before, after, *, history=True):
    """Records changed, gone or added, by table, record and field. `history`: an added record may stay if it is ended."""
    found = {}
    for key in before.keys() | after.keys():
        old, new = before.get(key), after.get(key)
        if new is None or old is None:
            if new is None or not (history and ended(new)):
                found[key] = 'gone' if new is None else new
        elif changed := {name: (old[name], new[name]) for name in old.keys() - settled(key, old, new)
                         if not moves_on(name) and old[name] != new[name]
                         # Ended again, a record says when it was ended again.
                         and not (name == 'decided_at' and old[name] and new[name])}:
            found[key] = changed
    return found


@pytest.fixture(scope='module')
def pool(tmp_path_factory, database_template):
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('undo-registry'), *database_template)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(pool):
    return pool.prepare_test()


def test_every_registry_entry_has_a_case(client_modules):
    assert undo_registry(client_modules) == set(CASES)


@pytest.mark.parametrize('kind', CASES)
def test_undo_restores_the_records_before_the_change(h, client_modules, kind):
    change = CASES[kind](h, kind)
    with UndoClient(client_modules, h, change.role) as client:
        before = stored(h)
        client.command(kind, change.payload, change.target, change.revision, change.fingerprint)
        assert differences(before, stored(h)), 'the command changed nothing, so its Undo proves nothing'
        undone = client.undo()
        assert undone and undone['done'], 'the client offers no Undo'
        left = {key: change for key, change in differences(before, stored(h), history=not ENDS.search(kind)).items()
                if key in before or key[0] not in APPENDED.get(kind, ())}
    assert not left, f'Undo ({undone["done"]}) left {left}'

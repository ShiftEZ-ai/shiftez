"""Database-free checks of the actual purge projections and FK graph."""
from collections import Counter
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.services import closure_protection as protection, organisation_closure as closure


def _plan(monkeypatch, records, *, linked=(), denied=()):
    reads = Counter()

    def project(query):
        table, = query.get_final_froms()
        reads[table.name] += 1
        rows = [{c.name: row.get(c.name) for c in query.selected_columns} for row in records.get(table.name, ())]
        return SimpleNamespace(mappings=lambda: rows)

    db = SimpleNamespace(info={'rota_organisation_id': 'org'}, execute=project, scalars=lambda _: linked)
    monkeypatch.setattr(protection, '_check_guards', lambda *_: set(denied))
    monkeypatch.setattr(protection, '_check_incoming', lambda *_: None)
    tables = {t.name: t for t in m.Base.metadata.tables.values()
              if protection.TABLES[t.name].owner.kind == 'organisation' and t.name not in protection.EVIDENCE_TABLES}
    plan = protection.purge_plan(db, 'org', tables.values(), closure._predicate)
    assert reads == Counter(tables.keys())
    return plan


def _department(key='dept'):
    return {'id': key, 'organisation_id': 'org'}


def _rota(status):
    return {
        'departments': [_department()],
        'workspaces': [{'id': 'w', 'department_id': 'dept', 'status': status}],
        'assignment_types': [{'id': 'duty', 'department_id': 'dept'}],
        'locations': [{'id': 'site', 'location_type_id': 'type', 'department_id': 'dept'}],
        'location_types': [{'id': 'type', 'department_id': 'dept'}],
        'shifts': [{'id': 's', 'workspace_id': 'w', 'location_id': 'site', 'assignment_type_id': 'duty'}],
        'services': [{'id': 'clinic', 'department_id': 'dept'}],
        'shift_services': [{'shift_id': 's', 'service_id': 'clinic'}],
        'people': [{'id': 'person', 'organisation_id': 'org'}],
        'assignments': [{'id': 'a', 'shift_id': 's', 'person_id': 'person'}],
    }


@pytest.mark.parametrize('status', ['published', 'superseded'])
def test_published_duties_include_only_referenced_parents_and_composite_children(monkeypatch, status):
    records = _rota(status)
    records['workspaces'].append({'id': 'draft', 'department_id': 'dept', 'status': 'draft'})
    records['shifts'].append(dict(records['shifts'][0], id='other-shift', workspace_id='draft'))
    records['shift_services'].append({'shift_id': 'other-shift', 'service_id': 'clinic'})
    records['assignments'].append({'id': 'other-assignment', 'shift_id': 'other-shift', 'person_id': 'person'})
    records['people'].append({'id': 'unused', 'organisation_id': 'org'})
    records['locations'].append(dict(records['locations'][0], id='nearby'))
    records['departments'].append(_department('other'))
    plan = _plan(monkeypatch, records)
    assert plan.owned['shift_services'] == {('s', 'clinic'), ('other-shift', 'clinic')}
    assert plan.protected == {
        'departments': {('dept',)}, 'workspaces': {('w',)}, 'assignment_types': {('duty',)},
        'locations': {('site',)}, 'location_types': {('type',)}, 'shifts': {('s',)},
        'services': {('clinic',)}, 'shift_services': {('s', 'clinic')},
        'people': {('person',)}, 'assignments': {('a',)},
    }


@pytest.mark.parametrize('status', ['draft', 'submitted', 'approved'])
def test_retaining_a_workspace_does_not_retain_unpublished_children(monkeypatch, status):
    records = _rota(status)
    records['workspaces'][0]['access_version_id'] = 'access'
    records['workspace_access_versions'] = [{'id': 'access', 'workspace_id': 'w'}]
    records['approvals'] = [{'id': 'approval', 'workspace_id': 'w'}]
    assert _plan(monkeypatch, records).protected == {
        'workspaces': {('w',)}, 'workspace_access_versions': {('access',)},
        'approvals': {('approval',)}, 'departments': {('dept',)},
    }


def test_retirement_only_rows_are_roots_even_without_decisions_or_events(monkeypatch):
    records = _rota('published')
    records.update(
        publications=[{'id': 'pub', 'department_id': 'dept', 'workspace_id': 'w'}],
        publication_rules=[{'publication_id': 'pub', 'department_id': 'dept'}],
        review_routes=[{'id': 'route', 'department_id': 'dept'}, {'id': 'unused', 'department_id': 'dept'}],
        review_delegations=[{'id': 'delegation', 'department_id': 'dept', 'route_id': 'route'}],
        swap_requests=[{'id': 'swap', 'department_id': 'dept', 'publication_id': 'pub',
                        'proposer_person_id': 'person', 'first_assignment_id': 'a'}],
    )
    plan = _plan(monkeypatch, records, denied={'review_routes', 'review_delegations', 'swap_requests'})
    assert plan.protected == plan.owned
    assert plan.protected['review_routes'] == {('route',), ('unused',)}
    assert plan.protected['publication_rules'] == {('pub',)}
    records['departments'].append(_department('other'))
    records['publication_rules'][0]['department_id'] = 'other'
    with pytest.raises(closure.PurgeIncomplete):
        _plan(monkeypatch, records)


def test_evidence_includes_legacy_audit_and_exact_policy_but_no_historical_target_or_shared_principal(monkeypatch):
    records = {
        'departments': [_department()],
        'people': [{'id': key, 'organisation_id': 'org'} for key in ('linked', 'history-only')],
        'policies': [{'id': key, 'department_id': 'dept'} for key in ('seeded', 'unrelated')],
        'policy_seed_lines': [{'id': 'seed', 'department_id': 'dept', 'policy_id': 'seeded'}],
        'billing_invoices': [{'id': 'invoice', 'organisation_id': 'org'}],
        'billing_payments': [{'id': 'payment', 'organisation_id': 'org'}],
    }
    evidence = ('audit_events', 'definition_history', 'command_receipts', 'reference_imports', 'source_mappings')
    for name in evidence:
        records[name] = [{'id': name, 'department_id': 'dept', 'target_id': 'history-only', 'object_id': 'history-only'}]
    assert _plan(monkeypatch, records, linked=['linked']).protected == {
        **{name: {(name,)} for name in evidence},
        'departments': {('dept',)}, 'people': {('linked',)}, 'policies': {('seeded',)},
        'policy_seed_lines': {('seed',)}, 'billing_invoices': {('invoice',)}, 'billing_payments': {('payment',)},
    }


def test_activity_uses_its_declared_session_and_reads_do_not_scale_with_rows(monkeypatch):
    records = {'departments': [_department()],
               'sessions': [{'id': str(i), 'department_id': 'dept'} for i in range(1001)],
               'session_activity': [{'session_id': str(i)} for i in range(1001)]}
    plan = _plan(monkeypatch, records)
    assert plan.protected == {}
    assert plan.owned['session_activity'] == plan.owned['sessions'] == {(str(i),) for i in range(1001)}
    records['session_activity'].append({'session_id': 'outside'})
    with pytest.raises(closure.PurgeIncomplete):
        _plan(monkeypatch, records)


@pytest.mark.parametrize('name,change', [
    ('workspaces', {'status': 'unknown'}), ('departments', {'organisation_id': 'outside'}),
    ('assignments', {'person_id': 'outside'}), ('shift_services', {'shift_id': None}),
    ('audit_events', {'organisation_id': 'outside'}),
])
def test_unknown_or_inconsistent_scope_is_never_a_partial_plan(monkeypatch, name, change):
    records = _rota('published')
    records['audit_events'] = [{'id': 'log', 'department_id': 'dept'}]
    records[name][0].update(change)
    with pytest.raises(closure.PurgeIncomplete):
        _plan(monkeypatch, records)


def test_unexpected_delete_denial_or_wrong_context_blocks_preflight(monkeypatch):
    with pytest.raises(closure.PurgeIncomplete):
        _plan(monkeypatch, {'departments': [_department()]}, denied={'departments'})
    with pytest.raises(closure.PurgeIncomplete):
        protection.purge_plan(SimpleNamespace(info={'rota_organisation_id': 'elsewhere'}), 'org', None, None)


def test_unpublished_workspace_cannot_explain_an_issued_publication(monkeypatch):
    records = _rota('draft')
    records['publications'] = [{'id': 'pub', 'department_id': 'dept', 'workspace_id': 'w'}]
    with pytest.raises(closure.PurgeIncomplete):
        _plan(monkeypatch, records)


@pytest.mark.parametrize('child,local,parent', [
    ('assignments', 'person_id', 'people'), ('test_classifications', 'person_id', 'people'),
    ('capacity_slot_absence_closures', 'shift_id', 'shifts'), ('assignments', 'shift_id', 'shifts'),
])
def test_hidden_incoming_reference_is_unprovable_even_for_an_ownership_cascade(child, local, parent):
    db = SimpleNamespace(connection=lambda: SimpleNamespace(dialect=SimpleNamespace(name='postgresql')),
                         execute=lambda _: [(child, 1, parent, local, 'id', False)])
    with pytest.raises(protection.InaccessibleScope):
        list(protection._installed_links(db, {parent}))


@pytest.mark.parametrize('change', ['missing', 'unknown', 'implicit', 'snapshot', 'partial_pin', 'outside', 'safe'])
def test_installed_keys_and_fresh_visibility_required_before_probing(change):
    from sqlalchemy.dialects.postgresql import dialect

    fk = [(name, i, 'people', 'person_id', 'id', True)
          for i, name in enumerate(('identities', 'test_classifications', 'assignments'))]
    if change == 'missing':
        del fk[1]
    if change in ('unknown', 'implicit'):
        fk.append(('assignments', 4, 'people', 'surprise', None if change == 'implicit' else 'id', True))
    statements = []

    def execute(query):
        sql = str(query.compile(dialect=dialect()))
        statements.append(sql)
        if 'pg_constraint' in sql:
            return fk
        if 'transaction_isolation' in sql:
            return 'repeatable read' if change == 'snapshot' else 'read committed'
        if 'FOR UPDATE NOWAIT' in sql:
            assert 'ORDER BY people.id' in sql
            return [] if change == 'partial_pin' else [('target',)]
        assert 'test_classifications.person_id' in sql and 'assignments.person_id' in sql
        return change == 'outside'

    db = SimpleNamespace(connection=lambda: SimpleNamespace(dialect=dialect()), execute=execute, scalar=execute)
    tables = {t.name: t for t in (m.Person.__table__, m.Assignment.__table__)}
    args = db, tables, {n: closure._predicate(t, 'org') for n, t in tables.items()}, {'people': {('target',)}}, {}
    if change == 'safe':
        protection._check_incoming(*args)
        assert len(statements) == 4 and 'FOR UPDATE NOWAIT' in statements[-2]
    else:
        with pytest.raises(closure.PurgeIncomplete):
            protection._check_incoming(*args)


def test_unknown_installed_table_cannot_be_silently_excluded(monkeypatch):
    tables = m.Base.metadata.tables
    inspector = SimpleNamespace(get_table_names=lambda: [*tables, 'alembic_version', 'unexpected'])
    monkeypatch.setattr(protection, 'inspect', lambda _: inspector)
    db = SimpleNamespace(connection=lambda: SimpleNamespace(dialect=SimpleNamespace(name='sqlite')))
    scoped = {name: t for name, t in tables.items()
              if protection.TABLES[name].owner.kind == 'organisation' and name not in protection.EVIDENCE_TABLES}
    with pytest.raises(closure.PurgeIncomplete):
        protection._check_guards(db, scoped)


def _catalog(privileges):
    from sqlalchemy.dialects.postgresql import dialect

    statements = []
    connection = SimpleNamespace(dialect=dialect(), exec_driver_sql=statements.append)

    def execute(query):
        statements.append(str(query))
        assert 'has_table_privilege' in statements[-1]
        return [(name, *rights) for name, rights in privileges.items()]

    return SimpleNamespace(info={'rota_organisation_id': 'org'}, connection=lambda: connection,
                           execute=execute), statements


@pytest.mark.parametrize('change', ['unreadable', 'unknown', 'missing', 'extra', 'unknown_delete'])
def test_unproven_scope_stops_before_lock_or_key_read_even_for_ownership_cascade(change):
    child = m.ShiftService.__table__
    assert protection.TABLES[child.name].owner.parents == (('shift_id', 'shifts'),)
    assert any(fk.ondelete == 'CASCADE' and fk.referred_table.name == 'shifts' for fk in child.foreign_key_constraints)
    rights = dict.fromkeys(protection.TABLES, (True, True))
    if change == 'extra':
        rights['unexpected'] = (True, True)
    elif change == 'missing':
        del rights[child.name]
    else:
        rights[child.name] = {'unreadable': (False, True), 'unknown': (None, False),
                              'unknown_delete': (True, None)}[change]
    db, statements = _catalog(rights)
    with pytest.raises(closure.PurgeIncomplete) as failure:
        closure._fence(db)
    assert closure._reason(failure.value) == 'privilege_denied'
    assert len(statements) == 1
    with pytest.raises(closure.PurgeIncomplete) as failure:
        protection.purge_plan(db, 'org', closure._tenant_tables(db), closure._predicate)
    assert closure._reason(failure.value) == 'privilege_denied'
    assert len(statements) == 2


def test_readable_evidence_stays_in_the_complete_postgres_fence():
    rights = dict.fromkeys(protection.TABLES, (True, True))
    rights['audit_events'] = (True, False)
    db, statements = _catalog(rights)
    closure._fence(db)
    _, lock = statements
    names = sorted(name for name, policy in protection.TABLES.items() if policy.owner.kind == 'organisation')
    assert lock == 'LOCK TABLE ' + ', '.join(names) + ' IN SHARE ROW EXCLUSIVE MODE NOWAIT'

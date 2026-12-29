"""Regression coverage for new-table RLS and migration preflight diagnostics."""
from pathlib import Path

import pytest

from migrations import safety
from migrations.sql_safety import analyze_sql


NEW_SCHEMA = {
    'tables': {
        'fresh': {'columns': ['id', 'organisation_id'], 'primary_key': ['id'], 'new': True},
        'retained': {'columns': ['id', 'organisation_id'], 'primary_key': ['id'], 'new': False},
    }
}


def classify(sql, table='fresh'):
    schema = {'tables': {name: dict(fact) for name, fact in NEW_SCHEMA['tables'].items()}}
    result = analyze_sql(sql.format(table=table), schema=schema)
    return result['class']


@pytest.mark.parametrize('sql', [
    'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE {table} FORCE ROW LEVEL SECURITY',
    "CREATE POLICY owner ON {table} AS PERMISSIVE FOR ALL USING "
    "(organisation_id = current_setting('rota.organisation_id', true)) WITH CHECK "
    "(organisation_id = current_setting('rota.organisation_id', true))",
    "CREATE TRIGGER immutable BEFORE UPDATE ON {table} "
    "BEGIN SELECT RAISE(ABORT, 'immutable'); END",
])
def test_new_table_rls_policy_and_immutability_are_additive(sql):
    assert classify(sql) == 'additive'


@pytest.mark.parametrize('sql', [
    'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE {table} FORCE ROW LEVEL SECURITY',
    "CREATE POLICY owner ON {table} AS PERMISSIVE FOR ALL USING "
    "(organisation_id = current_setting('rota.organisation_id', true)) WITH CHECK "
    "(organisation_id = current_setting('rota.organisation_id', true))",
])
def test_inherited_table_rls_policy_and_immutability_are_destructive(sql):
    assert classify(sql, table='retained') == 'destructive'


@pytest.mark.parametrize('sql', [
    "CREATE POLICY owner ON fresh AS PERMISSIVE FOR ALL USING (organisation_id = evil())",
    "CREATE TRIGGER immutable BEFORE UPDATE ON fresh BEGIN SELECT RAISE(ABORT, evil()); END",
])
def test_dynamic_policy_or_trigger_is_destructive_even_for_new_table(sql):
    assert analyze_sql(sql, schema={'tables': {name: dict(fact) for name, fact in NEW_SCHEMA['tables'].items()}})['class'] == 'destructive'


@pytest.mark.parametrize('table', ['public.retained', 'main.retained', '"Retained"', 'organisations'])
def test_write_blocking_trigger_never_uses_qualified_or_unrecorded_table_names(table):
    schema = {'tables': {name: dict(fact) for name, fact in NEW_SCHEMA['tables'].items()}}
    sql = f"CREATE TRIGGER immutable BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, 'immutable'); END"
    assert analyze_sql(sql, schema=schema)['class'] == 'destructive'


def test_raw_sql_ancestor_table_is_not_new_in_a_later_revision(tmp_path):
    prior = tmp_path / 'prior.py'
    prior.write_text(
        "from alembic import op\nrevision = 'prior_raw'\ndown_revision = None\n"
        "SAFETY_CLASS = 'additive'\ndef upgrade():\n"
        "    op.execute('CREATE TABLE sql_retained (id INTEGER)')\n",
        encoding='utf-8',
    )
    current = tmp_path / 'current.py'
    current.write_text(
        "from alembic import op\nrevision = 'current_raw'\ndown_revision = 'prior_raw'\n"
        "SAFETY_CLASS = 'destructive'\ndef upgrade():\n"
        "    op.execute(\"CREATE TRIGGER immutable BEFORE UPDATE ON sql_retained "
        "BEGIN SELECT RAISE(ABORT, 'immutable'); END\")\n",
        encoding='utf-8',
    )
    assert safety.analyze(current)['class'] == 'destructive'


def test_append_insert_cannot_whitelist_a_blocking_trigger_on_retained_table():
    schema = {'tables': {name: dict(fact) for name, fact in NEW_SCHEMA['tables'].items()}}
    schema['tables']['fresh']['unique_keys'] = [['id']]
    sql = (
        "CREATE TRIGGER immutable BEFORE UPDATE ON retained BEGIN "
        "INSERT INTO fresh (id) VALUES (1) ON CONFLICT (id) DO NOTHING; "
        "SELECT RAISE(ABORT, 'blocked'); END"
    )
    assert analyze_sql(sql, schema=schema)['class'] == 'destructive'


def test_direct_immutability_analysis_without_schema_fails_closed():
    sql = "CREATE TRIGGER immutable BEFORE UPDATE ON fresh BEGIN SELECT RAISE(ABORT, 'immutable'); END"
    assert analyze_sql(sql)['class'] == 'destructive'


def test_catalogue_cannot_downgrade_a_destructive_proof(tmp_path, monkeypatch):
    path = tmp_path / 'catalogued.py'
    path.write_text(
        "from alembic import op\nrevision = 'catalogued'\ndown_revision = None\n"
        "SAFETY_CLASS = 'additive'\ndef upgrade():\n    op.execute('DELETE FROM retained')\n",
        encoding='utf-8',
    )
    monkeypatch.setattr(safety, 'declaration', lambda ignored: ('additive', {'class': 'additive'}))
    assert safety.declaration_errors(path)
    assert safety.classification(path) == 'destructive'
    assert safety.needs_confirmation(path)
    assert safety.analyze(path)['class'] == 'destructive'
    assert safety.analyze(path)['findings']


def _dual_dialect_source(table, *, create):
    create_table = (
        f"    op.create_table('{table}', sa.Column('id', sa.Integer(), primary_key=True))\n"
        if create else ''
    )
    return (
        "from alembic import op\nimport sqlalchemy as sa\n"
        "revision = 'dual_rls'\ndown_revision = None\nSAFETY_CLASS = 'additive'\n"
        "def upgrade():\n"
        f"{create_table}"
        "    if op.get_bind().dialect.name == 'postgresql':\n"
        f"        op.execute(\"CREATE POLICY owner ON {table} AS PERMISSIVE FOR ALL USING (id = current_setting('rota.organisation_id', true))\")\n"
        f"        op.execute('ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')\n"
        f"        op.execute('ALTER TABLE {table} FORCE ROW LEVEL SECURITY')\n"
    )


def test_dual_dialect_new_table_policy_and_rls_are_additive(tmp_path):
    path = tmp_path / 'dual_rls.py'
    path.write_text(_dual_dialect_source('new_tenant_items', create=True), encoding='utf-8')
    assert safety.analyze(path)['class'] == 'additive'


def test_dual_dialect_preexisting_table_policy_and_rls_are_destructive(tmp_path):
    prior = tmp_path / 'prior.py'
    prior.write_text(
        "from alembic import op\nimport sqlalchemy as sa\nrevision = 'prior_rls'\ndown_revision = None\n"
        "SAFETY_CLASS = 'additive'\ndef upgrade():\n"
        "    op.create_table('new_tenant_items', sa.Column('id', sa.Integer(), primary_key=True))\n",
        encoding='utf-8',
    )
    path = tmp_path / 'dual_rls.py'
    path.write_text(_dual_dialect_source('new_tenant_items', create=False).replace(
        "down_revision = None", "down_revision = 'prior_rls'", 1).replace(
        "SAFETY_CLASS = 'additive'", "SAFETY_CLASS = 'destructive'", 1), encoding='utf-8')
    assert safety.analyze(path)['class'] == 'destructive'


def test_preflight_reason_codes_are_prefixed_and_redacted():
    source = Path('scripts/manage.py').read_text(encoding='utf-8')
    for code in (
        'MIGRATION_CONFIRMATION_MISSING', 'MIGRATION_MULTI_HEAD',
        'MIGRATION_DECLARATION_INVALID', 'MIGRATION_COMPATIBILITY_FAILED',
        'MIGRATION_UNREVIEWED_DESTRUCTIVE', 'MIGRATION_DATABASE_HEAD_UNSUPPORTED',
    ):
        assert code in source
    reason_code_lines = [line for line in source.splitlines() if 'MIGRATION_' in line]
    for secret in ('database_url', 'password', 'email'):
        assert all(secret not in line.lower() for line in reason_code_lines)


def test_immutability_trigger_on_inherited_table_is_destructive(tmp_path):
    (tmp_path / 'prior.py').write_text(
        "from alembic import op\nrevision = 'prior'\ndown_revision = None\n"
        "SAFETY_CLASS = 'additive'\ndef upgrade():\n    op.create_table('retained')\n",
        encoding='utf-8',
    )
    path = tmp_path / 'current.py'
    path.write_text(
        "from alembic import op\nrevision = 'current'\ndown_revision = 'prior'\n"
        "SAFETY_CLASS = 'destructive'\ndef upgrade():\n"
        "    op.execute(\"CREATE TRIGGER immutable BEFORE UPDATE ON retained "
        "BEGIN SELECT RAISE(ABORT, 'immutable'); END\")\n",
        encoding='utf-8',
    )
    assert safety.analyze(path)['class'] == 'destructive'


def test_complete_new_table_rls_sequence_is_additive(tmp_path):
    path = tmp_path / 'new_rls.py'
    path.write_text(
        "from alembic import op\nimport sqlalchemy as sa\nrevision = 'new_rls'\n"
        "down_revision = None\nSAFETY_CLASS = 'additive'\ndef upgrade():\n"
        "    op.create_table('fresh', sa.Column('id', sa.String(), primary_key=True), "
        "sa.Column('organisation_id', sa.String(), nullable=False))\n"
        "    op.execute(\"CREATE POLICY owner ON fresh AS PERMISSIVE FOR ALL USING "
        "(organisation_id = current_setting('rota.organisation_id', true)) WITH CHECK "
        "(organisation_id = current_setting('rota.organisation_id', true))\")\n"
        "    op.execute('ALTER TABLE fresh ENABLE ROW LEVEL SECURITY')\n"
        "    op.execute('ALTER TABLE fresh FORCE ROW LEVEL SECURITY')\n"
        "    op.execute(\"CREATE TRIGGER immutable BEFORE UPDATE ON fresh "
        "BEGIN SELECT RAISE(ABORT, 'immutable'); END\")\n",
        encoding='utf-8',
    )
    assert safety.analyze(path)['class'] == 'additive'
    assert safety.declaration_errors(path) == []


def test_all_landed_migrations_have_valid_declarations():
    errors = {
        path.name: safety.declaration_errors(path)
        for path in safety.VERSIONS.glob('*.py')
        if safety.declaration_errors(path)
    }
    assert errors == {}


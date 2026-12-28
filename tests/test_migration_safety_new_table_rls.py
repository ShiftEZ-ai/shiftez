"""Regression coverage for new-table RLS and migration preflight diagnostics."""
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


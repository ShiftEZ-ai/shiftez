"""Keep the rules and exceptions each publication was checked with.

The table is new and only ever added to: one row for each publication, written with it. A publication without a row
(issued before this table, or by an earlier release during an update) gets none later: its readers say that some of its
rules are not known, and use what was in force at that moment. An earlier release does not read or write the table, so
going back one version needs no change here.
"""
from alembic import op
import sqlalchemy as sa


revision = '0178_publication_rules'
down_revision = '0177_workspace_baseline_manifest'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'

OWNER = ("department_id IN (SELECT id FROM departments "
         "WHERE organisation_id = current_setting('rota.organisation_id', true))")


def upgrade():
    bind = op.get_bind()
    # The pair lets the new table's key prove that a row and its publication belong to one department.
    op.create_index('uq_publications_department_id_id', 'publications', ['department_id', 'id'], unique=True)
    op.create_table('publication_rules',
        sa.Column('publication_id', sa.String(36), primary_key=True),
        sa.Column('department_id', sa.String(36), sa.ForeignKey('departments.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('format', sa.Integer(), nullable=False),
        sa.Column('rules', sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(['department_id', 'publication_id'], ['publications.department_id', 'publications.id'],
                                name='fk_publication_rules_publication'),
        sa.CheckConstraint('format >= 1', name='ck_publication_rules_format'))
    op.create_index('ix_publication_rules_department_id', 'publication_rules', ['department_id'])
    if bind.dialect.name == 'sqlite':
        for action in ('UPDATE', 'DELETE'):
            op.execute(f"CREATE TRIGGER publication_rules_no_{action.lower()} BEFORE {action} ON publication_rules "
                       "BEGIN SELECT RAISE(ABORT, 'immutable publication_rules'); END")
        return
    schema = bind.execute(sa.text('SELECT current_schema()')).scalar_one()
    if '$' in schema:
        raise RuntimeError('Schema dollar delimiters are unsupported')
    q = bind.dialect.identifier_preparer.quote_identifier(schema)
    op.execute(f"""CREATE FUNCTION {q}.publication_rules_immutable_guard() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN RAISE EXCEPTION 'immutable publication_rules'; END $$""")
    op.execute(f"CREATE TRIGGER publication_rules_guard BEFORE UPDATE OR DELETE ON {q}.publication_rules "
               f"FOR EACH ROW EXECUTE FUNCTION {q}.publication_rules_immutable_guard()")
    op.execute(f"CREATE POLICY organisation_owner ON publication_rules AS PERMISSIVE FOR ALL USING ({OWNER}) WITH CHECK ({OWNER})")
    op.execute("ALTER TABLE publication_rules ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE publication_rules FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain the rules of issued publications')

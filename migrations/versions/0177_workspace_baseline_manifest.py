"""Add immutable row-level evidence for workspace baselines.

The existing canonical baseline remains the scheduling authority. These tables are an additive index that records
which source rows and revisions contributed to each baseline, so later reviews and worker evidence can explain drift
without copying the full payload again.
"""
from alembic import op
import sqlalchemy as sa


revision = '0177_workspace_baseline_manifest'
down_revision = '0176_organisation_feature_flags'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def _immutable_trigger(table, function):
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite':
        op.execute(
            f"CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, 'immutable {table}'); END"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, 'immutable {table}'); END"
        )
        return
    schema = bind.execute(sa.text('SELECT current_schema()')).scalar_one()
    if '$' in schema:
        raise RuntimeError('Schema dollar delimiters are unsupported')
    q = bind.dialect.identifier_preparer.quote_identifier(schema)
    op.execute(f"""CREATE FUNCTION {q}.{function}() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
          IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'immutable {table}'; END IF;
          RETURN NEW;
        END $$""")
    op.execute(
        f"CREATE TRIGGER {table}_guard BEFORE INSERT OR UPDATE OR DELETE ON {q}.{table} "
        f"FOR EACH ROW EXECUTE FUNCTION {q}.{function}()"
    )


def _rls(table):
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(
            f"CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL "
            f"USING (department_id IN (SELECT id FROM departments "
            f"WHERE organisation_id = current_setting('rota.organisation_id', true))) "
            f"WITH CHECK (department_id IN (SELECT id FROM departments "
            f"WHERE organisation_id = current_setting('rota.organisation_id', true)))"
        )
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade():
    op.create_table(
        'workspace_baseline_manifests',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('department_id', sa.String(36), sa.ForeignKey('departments.id'), nullable=False),
        sa.Column('baseline_id', sa.String(36), sa.ForeignKey('workspace_baselines.id'), nullable=False),
        sa.Column('workspace_id', sa.String(36), sa.ForeignKey('workspaces.id'), nullable=False, index=True),
        sa.Column('schema_version', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('dependency_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('source_counts', sa.JSON(), nullable=False, server_default='{}'),
        sa.Column('manifest_hash', sa.String(64), nullable=False),
        sa.Column('completeness', sa.String(24), nullable=False, server_default='complete'),
        sa.UniqueConstraint('baseline_id'),
        sa.CheckConstraint('schema_version >= 1'),
        sa.CheckConstraint('dependency_count >= 0'),
        sa.CheckConstraint("completeness IN ('complete','legacy_aggregate','unavailable')"),
    )
    op.create_index('ix_workspace_baseline_manifests_department_created', 'workspace_baseline_manifests',
                    ['department_id', 'created_at'])
    op.create_table(
        'workspace_baseline_dependencies',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('department_id', sa.String(36), sa.ForeignKey('departments.id'), nullable=False),
        sa.Column('manifest_id', sa.String(36), sa.ForeignKey('workspace_baseline_manifests.id', ondelete='CASCADE'), nullable=False),
        sa.Column('source', sa.String(24), nullable=False),
        sa.Column('entity_kind', sa.String(48), nullable=False),
        sa.Column('entity_id', sa.String(36), nullable=False),
        sa.Column('entity_revision', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('row_hash', sa.String(64), nullable=False),
        sa.Column('mode', sa.String(24), nullable=False),
        sa.Column('field_scope', sa.JSON(), nullable=True),
        sa.Column('history_id', sa.String(36), sa.ForeignKey('definition_history.id'), nullable=True),
        sa.CheckConstraint('entity_revision >= 1'),
        sa.CheckConstraint("mode IN ('captured','captured_safety','live','safety_overlay','derived')"),
        sa.UniqueConstraint('manifest_id', 'source', 'entity_kind', 'entity_id', name='uq_workspace_baseline_dependency_row'),
    )
    op.create_index('ix_workspace_baseline_dependencies_manifest', 'workspace_baseline_dependencies', ['manifest_id'])
    op.create_index('ix_workspace_baseline_dependencies_manifest_source', 'workspace_baseline_dependencies',
                    ['manifest_id', 'source', 'entity_kind'])
    _immutable_trigger('workspace_baseline_manifests', 'workspace_baseline_manifests_immutable_guard')
    _immutable_trigger('workspace_baseline_dependencies', 'workspace_baseline_dependencies_immutable_guard')
    _rls('workspace_baseline_manifests')
    _rls('workspace_baseline_dependencies')


def downgrade():
    raise RuntimeError('Forward-only migration: retain workspace baseline evidence')

"""Add customer initiated organisation closure state and retained audit evidence."""
from alembic import op
import sqlalchemy as sa

revision = '0210_organisation_closure'
down_revision = '0199_hierarchical_settings'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.add_column('organisations', sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('organisations', sa.Column('closed_reason', sa.String(500), nullable=True))
    op.create_table(
        'organisation_closures',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('organisation_id', sa.String(36), nullable=False, unique=True),
        sa.Column('requested_by', sa.String(36), nullable=False),
        sa.Column('reason', sa.String(500), nullable=False),
        sa.Column('state', sa.String(16), nullable=False, server_default='pending'),
        sa.Column('purge_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('retention_until', sa.DateTime(timezone=True), nullable=False),
        sa.Column('exported_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('export_sha256', sa.String(64), nullable=True),
        sa.Column('export_artifact', sa.LargeBinary(), nullable=True),
        sa.Column('purged_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('deleted_counts', sa.JSON(), nullable=True),
        sa.Column('revision', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('pending','cancelled','purging','purged','blocked')"),
    )
    op.create_index('ix_organisation_closures_organisation_id', 'organisation_closures', ['organisation_id'])
    op.create_table(
        'organisation_closure_events',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('organisation_id', sa.String(36), nullable=False),
        sa.Column('action', sa.String(24), nullable=False),
        sa.Column('actor_id', sa.String(36), nullable=True),
        sa.Column('detail', sa.JSON(), nullable=False, server_default='{}'),
        sa.Column('revision', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_organisation_closure_events_organisation_id', 'organisation_closure_events', ['organisation_id'])
    if op.get_bind().dialect.name == 'postgresql':
        for table in ('organisation_closures', 'organisation_closure_events'):
            op.execute(f"""
                CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL
                USING (organisation_id = current_setting('rota.organisation_id', true))
                WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
            """)
            op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
            op.execute(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')
        op.execute("""
            CREATE FUNCTION organisation_closure_event_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'organisation closure events are immutable'; END $$
        """)
        op.execute("""
            CREATE TRIGGER organisation_closure_events_immutable
            BEFORE UPDATE OR DELETE ON organisation_closure_events
            FOR EACH ROW EXECUTE FUNCTION organisation_closure_event_immutable()
        """)
    else:
        op.execute("""
            CREATE TRIGGER organisation_closure_events_immutable
            BEFORE UPDATE ON organisation_closure_events
            BEGIN SELECT RAISE(ABORT, 'organisation closure events are immutable'); END
        """)
        op.execute("""
            CREATE TRIGGER organisation_closure_events_immutable_delete
            BEFORE DELETE ON organisation_closure_events
            BEGIN SELECT RAISE(ABORT, 'organisation closure events are immutable'); END
        """)


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation closure evidence')

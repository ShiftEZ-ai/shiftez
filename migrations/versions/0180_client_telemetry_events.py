"""Store browser errors and measured waits, owned and row-secured per organisation.

The table is new, so no earlier release reads it and row security can be enforced from the start. It names no person
or sign-in; the worker deletes rows after 30 days.
"""
from alembic import op
import sqlalchemy as sa


revision = '0180_client_telemetry_events'
down_revision = '0179_feedback_breadcrumbs'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.create_table('client_telemetry_events',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), nullable=False),
        sa.Column('department_id', sa.String(36), nullable=False),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('route', sa.String(200), nullable=False),
        sa.Column('release', sa.String(80), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=True),
        sa.Column('message', sa.String(400), nullable=True),
        sa.Column('frames', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('count', sa.Integer(), server_default='1', nullable=False),
        sa.Column('correlation_ids', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('breadcrumbs', sa.JSON(), server_default='[]', nullable=False),
        sa.Column('metric_name', sa.String(16), nullable=True),
        sa.Column('value_ms', sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(['organisation_id', 'department_id'], ['departments.organisation_id', 'departments.id']),
        sa.CheckConstraint("(kind = 'vital' AND fingerprint IS NULL AND metric_name IS NOT NULL"
                           " AND metric_name IN ('LCP','INP','route_render') AND value_ms IS NOT NULL AND value_ms >= 0)"
                           " OR (kind IN ('uncaught_error','unhandled_rejection','stale_bundle')"
                           " AND fingerprint IS NOT NULL AND metric_name IS NULL AND value_ms IS NULL)",
                           name='ck_client_telemetry_events_shape'),
        sa.CheckConstraint('count >= 1', name='ck_client_telemetry_events_count'))
    op.create_index('ix_client_telemetry_events_department_created', 'client_telemetry_events', ['department_id', 'created_at'])
    op.create_index('ix_client_telemetry_events_organisation_created', 'client_telemetry_events', ['organisation_id', 'created_at'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON client_telemetry_events AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE client_telemetry_events ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE client_telemetry_events FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain client telemetry events')

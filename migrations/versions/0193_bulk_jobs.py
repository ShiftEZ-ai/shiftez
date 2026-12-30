"""Add durable department-scoped async bulk execution jobs."""
from alembic import op
import sqlalchemy as sa

revision = '0193_bulk_jobs'
down_revision = '0192_eligibility_composite_scope'
branch_labels = depends_on = None
# The source scanner cannot prove expression indexes and PostgreSQL RLS statements from SQLAlchemy's
# portable helpers. This migration only creates a new empty table and its indexes and policies.
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = 'New empty durable job table only; no existing rows, columns, or retained data are modified.'


def upgrade():
    op.create_table(
        'bulk_jobs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), nullable=False),
        sa.Column('department_id', sa.String(36), nullable=False),
        sa.Column('requested_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('idempotency_key', sa.String(128), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='queued'),
        sa.Column('total_items', sa.Integer(), nullable=False),
        sa.Column('processed_items', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('changed_items', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('unchanged_items', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('failed_items', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('chunk_size', sa.Integer(), nullable=False),
        sa.Column('current_chunk', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('total_chunks', sa.Integer(), nullable=False),
        sa.Column('request_payload', sa.JSON(), nullable=False),
        sa.Column('result_summary', sa.JSON(), nullable=True),
        sa.Column('error_code', sa.String(80), nullable=True),
        sa.Column('cancel_requested', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('worker_id', sa.String(120), nullable=True),
        sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('queued','running','completed','partial','failed','cancelled')", name='ck_bulk_jobs_status'),
        sa.CheckConstraint('total_items >= 1 AND processed_items >= 0 AND changed_items >= 0 AND unchanged_items >= 0 AND failed_items >= 0', name='ck_bulk_jobs_counts'),
        sa.UniqueConstraint('department_id', 'idempotency_key', name='uq_bulk_jobs_department_idempotency'),
        sa.ForeignKeyConstraint(['organisation_id', 'department_id'],
                                ['departments.organisation_id', 'departments.id'],
                                name='fk_bulk_jobs_department'),
    )
    op.create_index('ix_bulk_jobs_department_status_created', 'bulk_jobs', ['department_id', 'status', 'created_at'])
    op.create_index('ix_bulk_jobs_status_lease', 'bulk_jobs', ['status', sa.text('coalesce(heartbeat_at, started_at)')])
    if op.get_bind().dialect.name == 'sqlite':
        op.execute("CREATE TRIGGER bulk_jobs_insertion_order AFTER INSERT ON bulk_jobs BEGIN INSERT INTO record_insertions (table_name, record_id) VALUES ('bulk_jobs', NEW.id) ON CONFLICT (table_name, record_id) DO NOTHING; END")
    else:
        op.execute("CREATE TRIGGER bulk_jobs_insertion_order AFTER INSERT ON bulk_jobs FOR EACH ROW EXECUTE FUNCTION record_insertion_order()")
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON bulk_jobs AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true)
                   AND department_id IN (SELECT id FROM departments
                                         WHERE organisation_id = current_setting('rota.organisation_id', true)))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true)
                        AND department_id IN (SELECT id FROM departments
                                              WHERE organisation_id = current_setting('rota.organisation_id', true)))
        """)
        op.execute('ALTER TABLE bulk_jobs ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE bulk_jobs FORCE ROW LEVEL SECURITY')


def downgrade():
    raise RuntimeError('Forward-only migration: retain durable bulk jobs')

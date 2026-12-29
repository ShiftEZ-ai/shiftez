"""Add immutable organisation compliance floor proposals and lifecycle state."""
from alembic import op
import sqlalchemy as sa

revision = '0188_organisation_compliance_floors'
down_revision = '0187_agent_consent_scope'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.create_table(
        'organisation_compliance_floors',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('name', sa.String(160), nullable=False),
        sa.Column('kind', sa.String(40), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='proposed'),
        sa.Column('revision', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('definition', sa.JSON(), nullable=False),
        sa.Column('starts_on', sa.Date(), nullable=False),
        sa.Column('ends_on', sa.Date()),
        sa.Column('proposed_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('approved_by', sa.String(36), sa.ForeignKey('identities.id')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('retired_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('proposed','active','retired')", name='ck_org_compliance_floors_status'),
        sa.CheckConstraint('ends_on IS NULL OR ends_on > starts_on', name='ck_org_compliance_floors_dates'),
    )
    op.create_index('ix_org_compliance_floors_active', 'organisation_compliance_floors',
                    ['organisation_id', 'status', 'starts_on'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON organisation_compliance_floors AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute('ALTER TABLE organisation_compliance_floors ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE organisation_compliance_floors FORCE ROW LEVEL SECURITY')


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation compliance floors')

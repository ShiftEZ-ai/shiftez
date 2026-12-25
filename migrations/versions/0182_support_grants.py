"""Store the support access an organisation approves for a platform operator, and which sessions use it.

The table is new, so row security is enforced from the start. An earlier release ignores the new session column: before
going back one version, end the open support sessions, which it would refuse (their holder has no role there).
"""
from alembic import op
import sqlalchemy as sa


revision = '0182_support_grants'
down_revision = '0181_organisation_settings'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'

OWNER = ("department_id IN (SELECT id FROM departments "
         "WHERE organisation_id = current_setting('rota.organisation_id', true))")


def upgrade():
    op.create_table('support_grants',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('department_id', sa.String(36), sa.ForeignKey('departments.id'), nullable=False),
        sa.Column('requested_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('reason', sa.String(500), nullable=False),
        sa.Column('hours', sa.Integer(), nullable=False),
        sa.Column('decided_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('ended_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint('expires_at IS NULL OR decided_at IS NOT NULL', name='ck_support_grants_decided'))
    op.create_index('ix_support_grants_department_id', 'support_grants', ['department_id'])
    op.add_column('sessions', sa.Column('support_grant_id', sa.String(36), nullable=True))
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(f"CREATE POLICY organisation_owner ON support_grants AS PERMISSIVE FOR ALL USING ({OWNER}) WITH CHECK ({OWNER})")
        op.execute("ALTER TABLE support_grants ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE support_grants FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain who was given support access')

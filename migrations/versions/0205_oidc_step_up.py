"""Retain verified authentication evidence through department selection and session issuance."""
from alembic import op
import sqlalchemy as sa


revision = '0205_oidc_step_up'
down_revision = '0199_hierarchical_settings'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    # Existing sessions and pending flows have no verified authentication evidence.
    op.add_column('sessions', sa.Column('auth_assurance', sa.String(32), nullable=True))
    op.add_column('sessions', sa.Column('auth_assurance_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('oidc_flows', sa.Column('auth_assurance', sa.String(32), nullable=True))
    op.add_column('oidc_flows', sa.Column('auth_assurance_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain authentication assurance')

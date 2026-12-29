"""Persist the server-derived authentication assurance used by privileged platform writes."""
from alembic import op
import sqlalchemy as sa


revision = '0191_session_auth_assurance'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    # Nullable columns preserve existing sessions as unassured. They must sign in again with a phishing-resistant
    # factor before a platform write, so this expand-only change cannot silently elevate an old session.
    op.add_column('sessions', sa.Column('auth_assurance', sa.String(32), nullable=True))
    op.add_column('sessions', sa.Column('auth_assurance_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain session authentication assurance')

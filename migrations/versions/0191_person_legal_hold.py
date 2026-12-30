"""Add server-managed legal-hold state for person erasure decisions."""
from alembic import op
import sqlalchemy as sa


revision = '0191_person_legal_hold'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    # Existing people have no active hold.  The nullable shape still lets the erasure gate fail closed if a
    # provider cannot supply a verified state for a particular person.
    op.add_column('people', sa.Column('legal_hold', sa.Boolean(), nullable=True, server_default=sa.false()))


def downgrade():
    raise RuntimeError('Forward-only migration: retain server-managed person legal-hold state')

"""Retain the verified organisation closure snapshot until its expiry."""
import sqlalchemy as sa
from alembic import op

revision = '0192_organisation_closure_export_artifact'
down_revision = '0191_organisation_closure'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('organisation_closures', sa.Column('export_artifact', sa.LargeBinary(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation closure evidence')

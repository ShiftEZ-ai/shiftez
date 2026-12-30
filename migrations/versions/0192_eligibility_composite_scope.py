"""Add exact composite-service and duty-mode scope to clinical eligibility grants."""
from alembic import op
import sqlalchemy as sa

revision = "0192_eligibility_composite_scope"
down_revision = "0191_rotation_service_scope"
branch_labels = depends_on = None
# SQLite's batch table recreation requires the reviewed destructive class even
# though this migration only adds defaulted columns and a check.
SAFETY_CLASS = "destructive"


def upgrade():
    op.add_column("eligibilities", sa.Column("scope_service_ids", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("eligibilities", sa.Column("duty_mode", sa.String(length=16), nullable=False, server_default="any"))
    # SQLite recreates the table for a new CHECK. Preserve the original
    # interval check explicitly while adding the new duty-mode invariant.
    with op.batch_alter_table("eligibilities", table_args=(
            sa.CheckConstraint("ends_on IS NULL OR ends_on > starts_on"),)) as batch:
        batch.create_check_constraint("ck_eligibilities_duty_mode",
                                      "duty_mode IN ('any', 'regular', 'overtime')")


def downgrade():
    raise RuntimeError("Forward-only: retain eligibility scope columns")

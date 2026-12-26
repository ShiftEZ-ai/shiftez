"""Add non-security indexes for service and workspace shift hot paths.

This is a post-v0.1.6 migration slot. The separate 0183 claimants must be
coordinated before landing so this revision follows the selected 0183 head.
"""
from alembic import op


revision = "0184_post_v016_hot_path_indexes"
down_revision = "0182_billing_plans"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_index("ix_shift_services_service_id", "shift_services", ["service_id"])
    op.create_index("ix_shifts_workspace_start_end", "shifts", ["workspace_id", "start", "end"])


def downgrade():
    raise RuntimeError("Forward-only: retain hot-path indexes")

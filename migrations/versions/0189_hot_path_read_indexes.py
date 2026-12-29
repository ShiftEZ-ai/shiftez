"""Add verified expand-only composite indexes for hot multi-tenant read paths.

Expand-only: these B-tree indexes accelerate bounded Home, Requests, Swap,
Workload, Availability, and Audit reads without altering any table, column,
retained row, or tenant security boundary.
"""
from alembic import op

revision = "0189_hot_path_read_indexes"
down_revision = "0188_org_compliance_floors"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_index(
        "ix_requests_department_status_start",
        "requests",
        ["department_id", "status", "start", "id"],
    )
    op.create_index(
        "ix_requests_department_person_status_end",
        "requests",
        ["department_id", "person_id", "status", "end"],
    )
    op.create_index(
        "ix_role_bindings_department_role_live",
        "role_bindings",
        ["department_id", "role", "revoked", "starts_on", "ends_on", "identity_id"],
    )
    op.create_index(
        "ix_swap_requests_department_status_expires",
        "swap_requests",
        ["department_id", "status", "expires_at", "id"],
    )
    op.create_index(
        "ix_scheduling_facts_department_person_status",
        "scheduling_facts",
        ["department_id", "person_id", "status"],
    )
    op.create_index(
        "ix_staff_wishes_department_status_days",
        "staff_wishes",
        ["department_id", "status", "first_day", "id"],
    )
    op.create_index(
        "ix_staff_wishes_department_person_status_days",
        "staff_wishes",
        ["department_id", "person_id", "status", "first_day", "outcome", "id"],
    )
    op.create_index(
        "ix_availability_patterns_department_status_starts",
        "availability_patterns",
        ["department_id", "status", "starts_on", "id"],
    )
    op.create_index(
        "ix_audit_events_department_action_at",
        "audit_events",
        ["department_id", "action", "created_at", "target_id"],
    )


def downgrade():
    raise RuntimeError("Forward-only migration: retain hot-path read indexes")

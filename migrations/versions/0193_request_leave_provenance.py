"""Add durable provenance and dated lifecycle state to request/leave records."""
from alembic import op
import sqlalchemy as sa

revision = "0193_request_leave_provenance"
down_revision = "0192_eligibility_composite_scope"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = "Append-only nullable/defaulted columns and indexes preserve all retained request and availability rows; no data is dropped or rewritten."


def _columns(table):
    return (
        sa.Column("source_kind", sa.String(32), nullable=False, server_default="manual"),
        sa.Column("source_ref", sa.String(500), nullable=True),
        # The nullable reference is added without a SQLite ALTER constraint. The ORM
        # still carries the FK for PostgreSQL deployments and legacy SQLite remains
        # migratable without table recreation.
        sa.Column("import_batch_id", sa.String(36), nullable=True),
        sa.Column("import_row_no", sa.Integer, nullable=True),
        sa.Column("category", sa.String(32), nullable=False,
                  server_default="request" if table == "requests" else "leave"),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("unresolved", sa.Boolean, nullable=False, server_default=sa.false()),
    )


def upgrade():
    for table in ("requests", "availability"):
        for column in _columns(table):
            op.add_column(table, column)
    op.add_column("availability", sa.Column("status", sa.String(24), nullable=False, server_default="approved"))
    op.create_index("ix_requests_department_person_effective_until", "requests",
                    ["department_id", "person_id", "effective_until"])
    op.create_index("ix_availability_department_person_effective_until", "availability",
                    ["department_id", "person_id", "effective_until", "status"])


def downgrade():
    raise RuntimeError("Forward-only: retain request and leave provenance")

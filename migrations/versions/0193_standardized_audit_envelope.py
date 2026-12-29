"""Add the standardized append-only audit envelope alongside legacy fields."""
from alembic import op
import sqlalchemy as sa

revision = "0193_standardized_audit_envelope"
down_revision = "0192_eligibility_composite_scope"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("audit_events", sa.Column("organisation_id", sa.String(36), nullable=True))
    op.add_column("audit_events", sa.Column("impersonator_id", sa.String(36), nullable=True))
    op.add_column("audit_events", sa.Column("support_grant_id", sa.String(36), nullable=True))
    op.add_column("audit_events", sa.Column("target_type", sa.String(80), nullable=True))
    op.add_column("audit_events", sa.Column("outcome", sa.String(16), nullable=True, server_default="success"))
    op.add_column("audit_events", sa.Column("ip_address", sa.String(45), nullable=True))
    op.add_column("audit_events", sa.Column("user_agent", sa.String(300), nullable=True))
    op.add_column("audit_events", sa.Column("request_id", sa.String(64), nullable=True))
    op.add_column("audit_events", sa.Column("trace_id", sa.String(64), nullable=True))
    op.add_column("audit_events", sa.Column("schema_version", sa.Integer(), nullable=True, server_default="1"))
    op.add_column("audit_events", sa.Column("before_summary", sa.JSON(), nullable=True))
    op.add_column("audit_events", sa.Column("after_summary", sa.JSON(), nullable=True))
    # Historical rows keep their legacy fields. New canonical writers dual-write the envelope, and a later
    # contract migration can require the nullable fields after all legacy writers are retired.
    op.create_index("ix_audit_events_organisation_request", "audit_events", ["organisation_id", "request_id"])
    op.create_index("ix_audit_events_support_grant", "audit_events", ["support_grant_id", "created_at"])


def downgrade():
    raise RuntimeError("Forward-only migration: retain standardized audit evidence")

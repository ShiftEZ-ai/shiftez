"""Add platform-owned public organisation signup state and audit."""
import sqlalchemy as sa
from alembic import op

revision = "0202_organisation_signups"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "organisation_signups",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("email_normalized", sa.String(762), nullable=False),
        sa.Column("organisation_name", sa.String(160), nullable=False),
        sa.Column("department_name", sa.String(160), nullable=False),
        sa.Column("display_name", sa.String(160), nullable=False),
        sa.Column("timezone", sa.String(80), nullable=False),
        sa.Column("week_start", sa.Integer(), nullable=False),
        sa.Column("terms_version", sa.String(80), nullable=False),
        sa.Column("privacy_version", sa.String(80), nullable=False),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trial_plan_id", sa.String(36), nullable=False),
        sa.Column("trial_terms", sa.JSON(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("token_used_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("organisation_id", sa.String(36), unique=True),
        sa.CheckConstraint("status IN ('pending','expired','promoted')", name="ck_organisation_signups_status"),
        sa.CheckConstraint("week_start BETWEEN 0 AND 6", name="ck_organisation_signups_week_start"),
    )
    op.create_index("ix_organisation_signups_email_normalized", "organisation_signups", ["email_normalized"])
    op.create_index("ix_organisation_signups_token_expires_at", "organisation_signups", ["token_expires_at"])
    op.create_index("ix_organisation_signups_email_status", "organisation_signups", ["email_normalized", "status"])
    signups = sa.table("organisation_signups", sa.column("status", sa.String()))
    op.create_index(
        "uq_organisation_signups_pending_email",
        "organisation_signups",
        ["email_normalized"],
        unique=True,
        sqlite_where=signups.c.status == "pending",
        postgresql_where=signups.c.status == "pending",
    )
    op.create_table(
        "organisation_signup_audits",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signup_id", sa.String(36), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("email_hash", sa.String(64), nullable=False),
        sa.Column("organisation_id", sa.String(36)),
        sa.Column("correlation_id", sa.String(64)),
        sa.Column("detail", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.create_index("ix_organisation_signup_audits_signup_id", "organisation_signup_audits", ["signup_id"])


def downgrade():
    raise RuntimeError("Forward-only migration: retain organisation signup state and audit")

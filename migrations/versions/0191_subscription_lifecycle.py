"""Persist subscription lifecycle, transition history and dunning work.

All additions are expand-only. Existing subscriptions leave lifecycle_state NULL
and derive trialing/active from activated_on until a lifecycle transition is
recorded. The three new tables are empty and row-secured from the start.
"""
import sqlalchemy as sa
from alembic import op

revision = "0191_subscription_lifecycle"
down_revision = "0190_org_policy_blueprints"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column(
        "organisation_subscriptions",
        sa.Column(
            "lifecycle_state",
            sa.String(16),
            sa.CheckConstraint(
                "lifecycle_state IS NULL OR lifecycle_state IN "
                "('trialing','active','past_due','restricted','read_only','suspended','closed')",
                name="ck_organisation_subscriptions_lifecycle_state",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "organisation_subscriptions",
        sa.Column(
            "lifecycle_sequence",
            sa.Integer(),
            sa.CheckConstraint("lifecycle_sequence >= 0", name="ck_organisation_subscriptions_lifecycle_sequence"),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "organisation_subscriptions",
        sa.Column("lifecycle_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "subscription_transitions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("subscription_id", sa.String(36), sa.ForeignKey("organisation_subscriptions.id"), nullable=False),
        sa.Column("transition_key", sa.String(180), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("from_state", sa.String(16), nullable=False),
        sa.Column("to_state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(500), server_default="", nullable=False),
        sa.Column("actor_id", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organisation_id", "transition_key", name="uq_subscription_transitions_org_key"),
        sa.UniqueConstraint("subscription_id", "sequence", name="uq_subscription_transitions_sequence"),
    )
    op.create_index("ix_subscription_transitions_organisation_id", "subscription_transitions", ["organisation_id"])
    op.create_index("ix_subscription_transitions_subscription_at", "subscription_transitions", ["subscription_id", "occurred_at"])
    op.create_table(
        "subscription_dunning_schedules",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("delay_seconds", sa.Integer(), nullable=False),
        sa.Column("target_state", sa.String(16), server_default="past_due", nullable=False),
        sa.Column("channel", sa.String(16), server_default="in_app", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.UniqueConstraint("organisation_id", "name", name="uq_subscription_dunning_schedules_org_name"),
        sa.CheckConstraint("delay_seconds >= 0", name="ck_subscription_dunning_schedules_delay"),
        sa.CheckConstraint(
            "target_state IN ('past_due','restricted','read_only','suspended')",
            name="ck_subscription_dunning_schedules_target",
        ),
        sa.CheckConstraint("channel IN ('in_app','email')", name="ck_subscription_dunning_schedules_channel"),
    )
    op.create_index("ix_subscription_dunning_schedules_organisation_id", "subscription_dunning_schedules", ["organisation_id"])
    op.create_table(
        "subscription_dunning_outbox",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("subscription_id", sa.String(36), sa.ForeignKey("organisation_subscriptions.id"), nullable=False),
        sa.Column("schedule_id", sa.String(36), sa.ForeignKey("subscription_dunning_schedules.id"), nullable=False),
        sa.Column("dedupe_key", sa.String(220), nullable=False),
        sa.Column("kind", sa.String(24), server_default="reminder", nullable=False),
        sa.Column("state", sa.String(16), server_default="queued", nullable=False),
        sa.Column("payload", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.String(500)),
        sa.UniqueConstraint("organisation_id", "dedupe_key", name="uq_subscription_dunning_outbox_org_key"),
        sa.CheckConstraint("state IN ('queued','processing','sent','failed')", name="ck_subscription_dunning_outbox_state"),
    )
    op.create_index("ix_subscription_dunning_outbox_organisation_id", "subscription_dunning_outbox", ["organisation_id"])
    op.create_index("ix_subscription_dunning_outbox_due", "subscription_dunning_outbox", ["state", "next_attempt_at"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON subscription_transitions AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE subscription_transitions ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE subscription_transitions FORCE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY organisation_owner ON subscription_dunning_schedules AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE subscription_dunning_schedules ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE subscription_dunning_schedules FORCE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY organisation_owner ON subscription_dunning_outbox AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE subscription_dunning_outbox ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE subscription_dunning_outbox FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain subscription lifecycle records")

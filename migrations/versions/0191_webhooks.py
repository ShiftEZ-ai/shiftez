"""Add tenant-owned public event webhook subscriptions and durable deliveries."""
from alembic import op
import sqlalchemy as sa

revision = "0191_webhooks"
down_revision = "0190_org_policy_blueprints"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"


def _rls(table):
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"""CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade():
    def common():
        return [sa.Column("id", sa.String(36), primary_key=True),
              sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
              sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
              sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
              sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)]
    op.create_table("webhook_endpoints", *common(),
        sa.Column("name", sa.String(160), nullable=False), sa.Column("url", sa.String(2000), nullable=False),
        sa.Column("secret_ciphertext", sa.Text(), nullable=False), sa.Column("previous_secret_ciphertext", sa.Text()),
        sa.Column("previous_secret_expires_at", sa.DateTime(timezone=True)),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.UniqueConstraint("organisation_id", "id", name="uq_webhook_endpoints_org_id"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"], name="fk_webhook_endpoints_department"))
    op.create_index("ix_webhook_endpoints_department_active", "webhook_endpoints", ["department_id", "active"])
    _rls("webhook_endpoints")

    op.create_table("webhook_subscriptions", *common(),
        sa.Column("endpoint_id", sa.String(36), nullable=False), sa.Column("event_type", sa.String(120), nullable=False),
        sa.Column("event_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.UniqueConstraint("organisation_id", "id", name="uq_webhook_subscriptions_org_id"),
        sa.UniqueConstraint("organisation_id", "endpoint_id", "event_type", "event_version", name="uq_webhook_subscriptions_target"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"], name="fk_webhook_subscriptions_department"),
        sa.ForeignKeyConstraint(["organisation_id", "endpoint_id"], ["webhook_endpoints.organisation_id", "webhook_endpoints.id"], name="fk_webhook_subscriptions_endpoint"),
        sa.CheckConstraint("event_version >= 1"))
    _rls("webhook_subscriptions")

    op.create_table("webhook_deliveries", *common(),
        sa.Column("endpoint_id", sa.String(36), nullable=False), sa.Column("subscription_id", sa.String(36), nullable=False),
        sa.Column("event_id", sa.String(180), nullable=False), sa.Column("event_type", sa.String(120), nullable=False),
        sa.Column("event_version", sa.Integer(), nullable=False, server_default="1"), sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False), sa.Column("state", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"), sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.String(120)),
        sa.UniqueConstraint("organisation_id", "id", name="uq_webhook_deliveries_org_id"),
        sa.UniqueConstraint("organisation_id", "subscription_id", "event_id", name="uq_webhook_deliveries_idempotency"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"], name="fk_webhook_deliveries_department"),
        sa.ForeignKeyConstraint(["organisation_id", "endpoint_id"], ["webhook_endpoints.organisation_id", "webhook_endpoints.id"], name="fk_webhook_deliveries_endpoint"),
        sa.ForeignKeyConstraint(["organisation_id", "subscription_id"], ["webhook_subscriptions.organisation_id", "webhook_subscriptions.id"], name="fk_webhook_deliveries_subscription"),
        sa.CheckConstraint("event_version >= 1"), sa.CheckConstraint("state IN ('queued','sending','succeeded','retry','dead')"))
    op.create_index("ix_webhook_deliveries_due", "webhook_deliveries", ["state", "next_attempt_at"])
    _rls("webhook_deliveries")

    op.create_table("webhook_delivery_attempts", *common(),
        sa.Column("delivery_id", sa.String(36), nullable=False), sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False), sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False), sa.Column("status_code", sa.Integer()), sa.Column("error_code", sa.String(120)),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"], name="fk_webhook_attempts_department"),
        sa.ForeignKeyConstraint(["organisation_id", "delivery_id"], ["webhook_deliveries.organisation_id", "webhook_deliveries.id"], name="fk_webhook_attempts_delivery"),
        sa.UniqueConstraint("organisation_id", "delivery_id", "attempt", name="uq_webhook_attempts_number"))
    _rls("webhook_delivery_attempts")


def downgrade():
    raise RuntimeError("Forward-only migration: retain webhook delivery evidence")

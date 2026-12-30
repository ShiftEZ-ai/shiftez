"""Tenant-scoped outbound webhooks and versioned public event contracts.

All rows are additive. Secret versions are retained so a rotation can honour a short grace window.
"""
from alembic import op
import sqlalchemy as sa

revision = "0191_outbound_webhooks"
down_revision = "0191_rotation_service_scope"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = ("Creates the new tenant-scoped webhook relations, adds one composite uniqueness index to outbox for a tenant-safe foreign key, "
                        "and seeds only the new public event catalog with explicit versioned event kinds. No existing customer row is changed.")


def upgrade():
    common = [sa.Column("id", sa.String(36), primary_key=True),
              sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
              sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)]
    tenant = [sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
              sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False)]
    op.create_table("public_event_catalog", sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("schema_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.UniqueConstraint("event_type", "version"), sa.CheckConstraint("status IN ('active','retired')"))
    op.create_index("ix_public_event_catalog_type_status", "public_event_catalog", ["event_type", "status"])
    op.execute("""INSERT INTO public_event_catalog
        (id, revision, created_at, event_type, version, schema_json, status) VALUES
        ('public-event-publication-v1', 1, CURRENT_TIMESTAMP, 'publication', 1, '{"type":"object"}', 'active'),
        ('public-event-event-v1', 1, CURRENT_TIMESTAMP, 'event', 1, '{"type":"object"}', 'active'),
        ('public-event-availability-v1', 1, CURRENT_TIMESTAMP, 'availability', 1, '{"type":"object"}', 'active'),
        ('public-event-swap-v1', 1, CURRENT_TIMESTAMP, 'swap', 1, '{"type":"object"}', 'active'),
        ('public-event-request-v1', 1, CURRENT_TIMESTAMP, 'request', 1, '{"type":"object"}', 'active')""")
    op.create_index("uq_outbox_department_id_id", "outbox", ["department_id", "id"], unique=True)
    op.create_table("webhook_endpoints", sa.Column("id", sa.String(36), primary_key=True), sa.Column("revision", sa.Integer(), nullable=False, server_default="1"), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False), sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False), sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
        sa.Column("last_ping_at", sa.DateTime(timezone=True)), sa.Column("last_ping_ok", sa.Boolean()),
        sa.UniqueConstraint("department_id", "name"),
        sa.UniqueConstraint("organisation_id", "department_id", "id", name="uq_webhook_endpoints_org_department_id"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.CheckConstraint("state IN ('active','disabled')"))
    op.create_table("webhook_secret_versions", sa.Column("id", sa.String(36), primary_key=True), sa.Column("revision", sa.Integer(), nullable=False, server_default="1"), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False), sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("endpoint_id", sa.String(36), sa.ForeignKey("webhook_endpoints.id"), nullable=False),
        sa.Column("secret_digest", sa.String(64), nullable=False), sa.Column("secret_ciphertext", sa.Text(), nullable=False),
        sa.Column("active_from", sa.DateTime(timezone=True), nullable=False), sa.Column("grace_until", sa.DateTime(timezone=True)),
        sa.Column("retired_at", sa.DateTime(timezone=True)), sa.UniqueConstraint("endpoint_id", "revision"),
        sa.UniqueConstraint("organisation_id", "department_id", "id", name="uq_webhook_secret_versions_org_department_id"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "endpoint_id"],
                                ["webhook_endpoints.organisation_id", "webhook_endpoints.department_id", "webhook_endpoints.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]))
    op.create_index("ix_webhook_secret_versions_endpoint", "webhook_secret_versions", ["endpoint_id", "revision"])
    op.create_table("webhook_subscriptions", sa.Column("id", sa.String(36), primary_key=True), sa.Column("revision", sa.Integer(), nullable=False, server_default="1"), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False), sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("endpoint_id", sa.String(36), sa.ForeignKey("webhook_endpoints.id"), nullable=False),
        sa.Column("event_type", sa.String(100), nullable=False), sa.Column("catalog_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state", sa.String(16), nullable=False, server_default="active"), sa.UniqueConstraint("endpoint_id", "event_type"),
        sa.UniqueConstraint("organisation_id", "department_id", "id", name="uq_webhook_subscriptions_org_department_id"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "endpoint_id"],
                                ["webhook_endpoints.organisation_id", "webhook_endpoints.department_id", "webhook_endpoints.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.CheckConstraint("state IN ('active','disabled')"))
    op.create_table("webhook_deliveries", sa.Column("id", sa.String(36), primary_key=True), sa.Column("revision", sa.Integer(), nullable=False, server_default="1"), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False), sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("endpoint_id", sa.String(36), sa.ForeignKey("webhook_endpoints.id"), nullable=False),
        sa.Column("subscription_id", sa.String(36), sa.ForeignKey("webhook_subscriptions.id"), nullable=False),
        sa.Column("event_id", sa.String(36), sa.ForeignKey("outbox.id"), nullable=False), sa.Column("delivery_key", sa.String(220), nullable=False, unique=True),
        sa.Column("payload", sa.JSON(), nullable=False), sa.Column("state", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"), sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_status", sa.Integer()), sa.Column("last_error", sa.String(80)), sa.Column("delivered_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("event_id", "subscription_id"),
        sa.UniqueConstraint("organisation_id", "department_id", "id", name="uq_webhook_deliveries_org_department_id"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "endpoint_id"],
                                ["webhook_endpoints.organisation_id", "webhook_endpoints.department_id", "webhook_endpoints.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "subscription_id"],
                                ["webhook_subscriptions.organisation_id", "webhook_subscriptions.department_id", "webhook_subscriptions.id"]),
        sa.ForeignKeyConstraint(["department_id", "event_id"], ["outbox.department_id", "outbox.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.CheckConstraint("state IN ('queued','retry','delivered','dlq')"))
    op.create_index("ix_webhook_deliveries_due", "webhook_deliveries", ["state", "next_attempt_at"])
    op.create_table("webhook_attempts", sa.Column("id", sa.String(36), primary_key=True), sa.Column("revision", sa.Integer(), nullable=False, server_default="1"), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False), sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("delivery_id", sa.String(36), sa.ForeignKey("webhook_deliveries.id"), nullable=False), sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("status", sa.Integer()), sa.Column("outcome", sa.String(40), nullable=False), sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("delivery_id", "attempt"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "delivery_id"],
                                ["webhook_deliveries.organisation_id", "webhook_deliveries.department_id", "webhook_deliveries.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"])
    )
    op.create_index("ix_webhook_attempts_delivery", "webhook_attempts", ["delivery_id", "attempt"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""CREATE POLICY organisation_owner ON webhook_endpoints AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
        op.execute("ALTER TABLE webhook_endpoints ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE webhook_endpoints FORCE ROW LEVEL SECURITY")
        op.execute("""CREATE POLICY organisation_owner ON webhook_secret_versions AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
        op.execute("ALTER TABLE webhook_secret_versions ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE webhook_secret_versions FORCE ROW LEVEL SECURITY")
        op.execute("""CREATE POLICY organisation_owner ON webhook_subscriptions AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
        op.execute("ALTER TABLE webhook_subscriptions ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE webhook_subscriptions FORCE ROW LEVEL SECURITY")
        op.execute("""CREATE POLICY organisation_owner ON webhook_deliveries AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
        op.execute("ALTER TABLE webhook_deliveries ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE webhook_deliveries FORCE ROW LEVEL SECURITY")
        op.execute("""CREATE POLICY organisation_owner ON webhook_attempts AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
        op.execute("ALTER TABLE webhook_attempts ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE webhook_attempts FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain outbound webhook history")

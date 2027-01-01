"""Add the tenant-scoped payment webhook ledger and webhook secret storage."""
import sqlalchemy as sa
from alembic import op

revision = '0203_payment_webhook_events'
down_revision = '0197_accounting_calendars'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = (
    'Adds an empty tenant-scoped webhook evidence table, an encrypted nullable secret column, and identity guards. '
    'No existing billing rows are changed or deleted. Confirm this revision after a verified backup and recover with '
    'a forward repair or the compatible backup image if the guard needs correction.'
)


def upgrade():
    op.add_column('payment_provider_settings', sa.Column('webhook_secret_ciphertext', sa.Text(), nullable=True))
    op.create_table(
        'payment_webhook_events',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('provider', sa.String(32), nullable=False),
        sa.Column('provider_event_id', sa.String(160), nullable=False),
        sa.Column('event_type', sa.String(80), nullable=False),
        sa.Column('payload_hash', sa.String(64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('signature_result', sa.String(16), nullable=False),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('processed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('processing_status', sa.String(16), nullable=False, server_default='received'),
        sa.Column('processing_error', sa.String(300), nullable=True),
        sa.Column('customer_id', sa.String(160), nullable=True),
        sa.Column('subscription_id', sa.String(160), nullable=True),
        sa.UniqueConstraint('organisation_id', 'provider', 'provider_event_id',
                            name='uq_payment_webhook_events_org_provider_event'),
        sa.CheckConstraint("signature_result IN ('valid','invalid','unconfigured')",
                           name='ck_payment_webhook_events_signature'),
        sa.CheckConstraint("processing_status IN ('received','processing','applied','ignored','rejected','failed')",
                           name='ck_payment_webhook_events_status'),
    )
    op.create_index('ix_payment_webhook_events_org_received', 'payment_webhook_events',
                    ['organisation_id', 'received_at'])
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON payment_webhook_events AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute('ALTER TABLE payment_webhook_events ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE payment_webhook_events FORCE ROW LEVEL SECURITY')
        # PostgreSQL json has no equality operator. Compare the stored text exactly.
        # Event identity and evidence are append-only. Processing fields remain mutable so a
        # retried worker can finish the event. Signature result is mutable only to let an
        # event recorded while the webhook secret was unavailable recover after configuration.
        op.execute("""
            CREATE FUNCTION payment_webhook_events_identity_guard() RETURNS trigger
            LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
            BEGIN
                IF OLD.organisation_id IS DISTINCT FROM NEW.organisation_id
                   OR OLD.provider IS DISTINCT FROM NEW.provider
                   OR OLD.provider_event_id IS DISTINCT FROM NEW.provider_event_id
                   OR OLD.event_type IS DISTINCT FROM NEW.event_type
                   OR OLD.payload_hash IS DISTINCT FROM NEW.payload_hash
                   OR OLD.payload::text IS DISTINCT FROM NEW.payload::text
                   OR OLD.received_at IS DISTINCT FROM NEW.received_at THEN
                    RAISE EXCEPTION 'immutable payment webhook identity';
                END IF;
                RETURN NEW;
            END $$
        """)
        op.execute("""
            CREATE TRIGGER payment_webhook_events_identity_guard
            BEFORE UPDATE OR DELETE ON payment_webhook_events
            FOR EACH ROW EXECUTE FUNCTION payment_webhook_events_identity_guard()
        """)
    else:
        op.execute("""
            CREATE TRIGGER payment_webhook_events_identity_guard
            BEFORE UPDATE ON payment_webhook_events
            WHEN OLD.organisation_id <> NEW.organisation_id
              OR OLD.provider <> NEW.provider
              OR OLD.provider_event_id <> NEW.provider_event_id
              OR OLD.event_type <> NEW.event_type
              OR OLD.payload_hash <> NEW.payload_hash
              OR OLD.payload <> NEW.payload
              OR OLD.received_at <> NEW.received_at
            BEGIN SELECT RAISE(ABORT, 'immutable payment webhook identity'); END;
        """)
        op.execute("""
            CREATE TRIGGER payment_webhook_events_no_delete
            BEFORE DELETE ON payment_webhook_events
            BEGIN SELECT RAISE(ABORT, 'immutable payment webhook event'); END;
        """)


def downgrade():
    raise RuntimeError('Forward-only migration: retain payment webhook evidence')

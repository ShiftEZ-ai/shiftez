"""Add the tenant-scoped payment webhook ledger and webhook secret storage."""
import sqlalchemy as sa
from alembic import op

revision = '0203_payment_webhook_events'
down_revision = '0199_hierarchical_settings'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.add_column('payment_provider_settings', sa.Column('webhook_secret_ciphertext', sa.Text(), nullable=True))
    op.create_table(
        'payment_webhook_events',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('provider', sa.String(32), nullable=False),
        sa.Column('provider_event_id', sa.String(36), nullable=False),
        sa.Column('event_type', sa.String(32), nullable=False),
        sa.Column('payment_reference', sa.String(36), nullable=False),
        sa.Column('checkout_reference', sa.String(36), nullable=False),
        sa.Column('processed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('processing_status', sa.String(16), nullable=False, server_default='received'),
        sa.Column('processing_error', sa.String(64), nullable=True),
        sa.UniqueConstraint('organisation_id', 'provider', 'provider_event_id',
                            name='uq_payment_webhook_events_org_provider_event'),
        sa.CheckConstraint("processing_status IN ('received','applied','ignored','failed')",
                           name='ck_payment_webhook_events_status'),
    )
    op.create_index('ix_payment_webhook_events_organisation_id', 'payment_webhook_events', ['organisation_id'])
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON payment_webhook_events AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute('ALTER TABLE payment_webhook_events ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE payment_webhook_events FORCE ROW LEVEL SECURITY')
        op.execute("""
            CREATE FUNCTION payment_webhook_events_identity_guard() RETURNS trigger
            LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
            BEGIN
                IF TG_OP = 'DELETE' OR OLD.id IS DISTINCT FROM NEW.id
                   OR OLD.created_at IS DISTINCT FROM NEW.created_at
                   OR OLD.organisation_id IS DISTINCT FROM NEW.organisation_id
                   OR OLD.provider IS DISTINCT FROM NEW.provider
                   OR OLD.provider_event_id IS DISTINCT FROM NEW.provider_event_id
                   OR OLD.event_type IS DISTINCT FROM NEW.event_type
                   OR OLD.payment_reference IS DISTINCT FROM NEW.payment_reference
                   OR OLD.checkout_reference IS DISTINCT FROM NEW.checkout_reference THEN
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
            WHEN OLD.id <> NEW.id OR OLD.created_at <> NEW.created_at
              OR OLD.organisation_id <> NEW.organisation_id
              OR OLD.provider <> NEW.provider
              OR OLD.provider_event_id <> NEW.provider_event_id
              OR OLD.event_type <> NEW.event_type
              OR OLD.payment_reference <> NEW.payment_reference
              OR OLD.checkout_reference <> NEW.checkout_reference
            BEGIN SELECT RAISE(ABORT, 'immutable payment webhook identity'); END;
        """)
        op.execute("""
            CREATE TRIGGER payment_webhook_events_no_delete
            BEFORE DELETE ON payment_webhook_events
            BEGIN SELECT RAISE(ABORT, 'immutable payment webhook event'); END;
        """)


def downgrade():
    raise RuntimeError('Forward-only migration: retain payment webhook evidence')

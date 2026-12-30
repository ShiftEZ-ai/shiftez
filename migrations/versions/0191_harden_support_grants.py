"""Harden support grants with short-lived scope and immutable lifecycle evidence.

All additions are nullable or defaulted so an older application can still read existing pending rows. The new service
refuses incomplete legacy grants before opening them and writes complete evidence for every new transition.
"""
from alembic import op
import sqlalchemy as sa


revision = '0191_harden_support_grants'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.add_column('support_grants', sa.Column('duration_minutes', sa.Integer(), nullable=True))
    op.add_column('support_grants', sa.Column('ticket', sa.String(160), nullable=True))
    op.add_column('support_grants', sa.Column('scope', sa.String(16), nullable=False, server_default='read_only'))
    op.add_column('support_grants', sa.Column('scoped_actions', sa.JSON(), nullable=False, server_default='[]'))
    op.add_column('support_grants', sa.Column('write_enabled', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('support_grants', sa.Column('opened_by', sa.String(36), nullable=True))
    with op.batch_alter_table('support_grants') as batch:
        batch.create_check_constraint('ck_support_grants_scope', "scope = 'read_only'")
        batch.create_check_constraint('ck_support_grants_write_disabled', 'NOT write_enabled')
    op.create_table(
        'support_audit_events',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('department_id', sa.String(36), sa.ForeignKey('departments.id'), nullable=False),
        sa.Column('support_grant_id', sa.String(36), sa.ForeignKey('support_grants.id'), nullable=False),
        sa.Column('action', sa.String(24), nullable=False),
        sa.Column('operator_id', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('target_org_id', sa.String(36), nullable=False),
        sa.Column('requester', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('approver', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('opener', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('ticket', sa.String(160), nullable=False),
        sa.Column('scope', sa.String(16), nullable=False),
        sa.Column('expiry', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoker', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('justification', sa.String(500), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Index('ix_support_audit_events_grant_created', 'support_grant_id', 'created_at'),
    )
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.execute("""CREATE FUNCTION support_audit_events_immutable_guard() RETURNS trigger
            LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
            BEGIN RAISE EXCEPTION 'immutable support audit evidence'; END $$""")
        op.execute("""CREATE TRIGGER support_audit_events_guard BEFORE UPDATE OR DELETE ON support_audit_events
            FOR EACH ROW EXECUTE FUNCTION support_audit_events_immutable_guard()""")
        owner = "department_id IN (SELECT id FROM departments WHERE organisation_id = current_setting('rota.organisation_id', true))"
        op.execute(f"CREATE POLICY organisation_owner ON support_audit_events AS PERMISSIVE FOR ALL USING ({owner}) WITH CHECK ({owner})")
        op.execute("ALTER TABLE support_audit_events ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE support_audit_events FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain support access evidence')

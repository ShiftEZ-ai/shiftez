"""Allow opaque credentials to discover only their own tenant boundary.

Forced RLS must remain fail-closed before authentication. These SELECT-only policies expose a single
credential-matched row and the minimum parent rows needed to bind its organisation. The application
clears the discovery setting immediately after binding the normal organisation context.
"""
from alembic import op


revision = '0193_preauth_tenant_discovery'
down_revision = '0192_force_organisation_rls'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = (
    'Adds SELECT-only token-bound discovery policies for forced RLS authentication. No rows, columns, or existing '
    'policies are changed. The policies expose only a row identified by a presented SHA-256 credential digest.'
)


PREAUTH_POLICIES = {
    'sessions': "token_hash = current_setting('rota.session_token_hash', true)",
    'session_activity': "session_id IN (SELECT id FROM sessions WHERE token_hash = current_setting('rota.session_token_hash', true))",
    'calendar_feeds': "token_hash = current_setting('rota.calendar_token_hash', true)",
    'monitor_integrations': "token_hash = current_setting('rota.monitor_token_hash', true)",
    'account_links': "token_hash = current_setting('rota.account_link_token_hash', true)",
    'agent_tokens': "token_hash = current_setting('rota.agent_token_hash', true)",
    'agent_grants': "(organisation_id, id) IN (SELECT organisation_id, grant_id FROM agent_tokens WHERE token_hash = current_setting('rota.agent_token_hash', true))",
    'departments': """id IN (
        SELECT department_id FROM sessions WHERE token_hash = current_setting('rota.session_token_hash', true)
        UNION SELECT department_id FROM calendar_feeds WHERE token_hash = current_setting('rota.calendar_token_hash', true)
        UNION SELECT department_id FROM monitor_integrations WHERE token_hash = current_setting('rota.monitor_token_hash', true)
        UNION SELECT department_id FROM account_links WHERE token_hash = current_setting('rota.account_link_token_hash', true)
        UNION SELECT department_id FROM agent_grants WHERE (organisation_id, id) IN (
            SELECT organisation_id, grant_id FROM agent_tokens
            WHERE token_hash = current_setting('rota.agent_token_hash', true))
    )""",
    'organisations': """id IN (
        SELECT organisation_id FROM departments WHERE id IN (
            SELECT department_id FROM sessions WHERE token_hash = current_setting('rota.session_token_hash', true)
            UNION SELECT department_id FROM calendar_feeds WHERE token_hash = current_setting('rota.calendar_token_hash', true)
            UNION SELECT department_id FROM monitor_integrations WHERE token_hash = current_setting('rota.monitor_token_hash', true)
            UNION SELECT department_id FROM account_links WHERE token_hash = current_setting('rota.account_link_token_hash', true)
            UNION SELECT department_id FROM agent_grants WHERE (organisation_id, id) IN (
                SELECT organisation_id, grant_id FROM agent_tokens
                WHERE token_hash = current_setting('rota.agent_token_hash', true))
        )
    )""",
}


def upgrade():
    if op.get_bind().dialect.name != 'postgresql':
        return
    for table, predicate in PREAUTH_POLICIES.items():
        op.execute(
            f"CREATE POLICY organisation_preauth ON {table} AS PERMISSIVE FOR SELECT USING ({predicate})"
        )


def downgrade():
    raise RuntimeError('Forward-only migration: retain pre-authentication tenant discovery policies')

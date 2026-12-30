"""Add explicit, transaction-local discovery scopes for trusted application flows.

The runtime role remains a normal ``NOSUPERUSER NOBYPASSRLS`` role. Platform metadata reads and worker queue
discovery use separate settings that application code sets only after authorization. They are SELECT-only policies, and
the worker scope is limited to queue/discovery relations. A selected queue row is immediately re-read in a transaction
bound to its organisation before its job or delivery payload is loaded.
"""
from alembic import op

revision = '0194_scoped_platform_and_worker_reads'
down_revision = '0193_preauth_tenant_discovery'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = (
    'Adds SELECT-only RLS policies for explicit platform metadata and worker queue discovery scopes. No rows, columns, '
    'constraints or runtime role attributes change. The application still binds a selected tenant before reading payloads.'
)


PLATFORM_SCOPE = "current_setting('rota.platform_scope', true) = 'platform.organisations'"
WORKER_SCOPE = "current_setting('rota.worker_queue_scope', true) = 'worker.queue'"

# Platform routes expose installation metadata and audited platform actions. They never need a platform-wide read of
# scheduling content. Worker discovery is limited to queue indexes and the small set of organisation-owned rows used to
# find pending notices, offers, and score checks. Every claim/recovery transaction binds its organisation first.
PLATFORM_TABLES = (
    'organisations', 'departments', 'role_bindings', 'audit_events',
)
WORKER_TABLES = (
    'organisations', 'departments', 'department_content', 'announcement_receipts', 'events', 'jobs', 'outbox',
    'push_deliveries', 'push_transport_leases', 'score_check_extraction_jobs', 'swap_requests', 'publications',
    # Startup warmup primes the session SQL and catalogue policy shapes before a tenant is selected.
    'policies',
)


def upgrade():
    if op.get_bind().dialect.name != 'postgresql':
        return
    for table in PLATFORM_TABLES:
        op.execute(
            f"CREATE POLICY organisation_platform_scope ON {table} "
            f"FOR SELECT USING ({PLATFORM_SCOPE})"
        )
    for table in WORKER_TABLES:
        op.execute(
            f"CREATE POLICY worker_queue_discovery ON {table} "
            f"FOR SELECT USING ({WORKER_SCOPE})"
        )


def downgrade():
    raise RuntimeError('Forward-only migration: retain scoped RLS discovery policies')

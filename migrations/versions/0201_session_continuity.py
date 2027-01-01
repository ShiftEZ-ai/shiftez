"""Add sign-in lifetime and continuation records."""
from alembic import op
import sqlalchemy as sa

revision = "0201_session_continuity"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = (
    "Only empty dependent tables, owner functions and nullable or defaulted session columns are added. "
    "The PostgreSQL permission changes require review. Verify a backup before deployment, retain the records "
    "on forward repair or restore a compatible database and image together."
)


def upgrade():
    op.add_column("sessions", sa.Column("authentication_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sessions", sa.Column("context_changed", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "session_continuations",
        sa.Column("active_token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("session_id", sa.String(36), sa.ForeignKey("sessions.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
    )
    op.create_table(
        "session_logout_proofs",
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("csrf_hash", sa.String(64), nullable=False),
        sa.Column("presented_session_id", sa.String(36), nullable=False),
        sa.Column("continuation_id", sa.String(36), sa.ForeignKey("session_continuations.id", ondelete="CASCADE"),
                  nullable=False),
    )
    op.create_index("ix_session_logout_binding", "session_logout_proofs", ["continuation_id", "presented_session_id"])

    if op.get_bind().dialect.name == "postgresql":
        _protect_continuations()


def _protect_continuations():
    connection = op.get_bind()
    schema_name = connection.scalar(sa.text("SELECT current_schema()"))
    schema = connection.dialect.identifier_preparer.quote_identifier(schema_name)
    # One sign-in can change organisations. Only the owner functions can follow it across that boundary.
    for table in ("session_continuations", "session_logout_proofs"):
        op.execute(f"ALTER TABLE {schema}.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {schema}.{table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY continuity_owner ON {schema}.{table} TO CURRENT_USER USING (true) WITH CHECK (true)")

    def owner_function(signature, body):
        from psycopg import sql
        namespace = sql.Identifier(schema_name)
        definition = sql.SQL(body).format(schema=namespace).as_string()
        op.execute(sql.SQL("CREATE FUNCTION {schema}.{signature} LANGUAGE plpgsql SECURITY DEFINER "
                           "SET search_path = pg_catalog, pg_temp AS {body}").format(
            schema=namespace, signature=sql.SQL(signature), body=sql.Literal(definition)).as_string())

    owner_function("rota_lock_continuation(source_id text, credential text) RETURNS void", """
        BEGIN
            PERFORM 1 FROM {schema}.session_continuations WHERE session_id = source_id AND active_token_hash = credential
                FOR UPDATE;
        END""")
    owner_function("rota_continue_session(source_id text, target_id text, credential text, next_key text) "
                   "RETURNS void", """
        DECLARE chain text; step bigint; csrf text;
        BEGIN
            SELECT s.csrf_hash INTO STRICT csrf FROM {schema}.sessions s JOIN {schema}.sessions t
                ON t.identity_id = s.identity_id AND t.created_at = s.created_at
                WHERE s.id = source_id AND t.id = target_id AND NOT t.revoked
                  AND (s.id = t.id OR (s.revoked AND t.context_changed))
                  AND EXISTS (SELECT FROM {schema}.departments d WHERE d.id IN (s.department_id, t.department_id)
                              AND d.organisation_id = current_setting('rota.organisation_id', true));
            UPDATE {schema}.session_continuations SET session_id = target_id,
                active_token_hash = next_key, generation = generation + 1
                WHERE session_id = source_id AND active_token_hash = credential RETURNING id, generation INTO chain, step;
            IF NOT FOUND THEN
                IF EXISTS (SELECT FROM {schema}.session_continuations WHERE session_id = source_id) THEN
                    RAISE EXCEPTION 'Invalid continuation';
                END IF;
                INSERT INTO {schema}.session_continuations(id, session_id, active_token_hash, generation)
                    VALUES (source_id, target_id, next_key, 1) RETURNING id, generation INTO chain, step;
            END IF;
            INSERT INTO {schema}.session_logout_proofs(token_hash, csrf_hash, presented_session_id,
                                                       continuation_id, generation)
                VALUES (credential, csrf, source_id, chain, step);
        END""")
    owner_function("rota_logout_target(credential text, csrf text, expected text) RETURNS text", """
        DECLARE chain text; step bigint; required_csrf text; target text;
        BEGIN
            SELECT continuation_id, generation, csrf_hash INTO chain, step, required_csrf
                FROM {schema}.session_logout_proofs WHERE token_hash = credential;
            IF FOUND THEN
                IF csrf IS DISTINCT FROM required_csrf THEN RETURN ''; END IF;
                SELECT session_id INTO target FROM {schema}.session_continuations WHERE id = chain FOR UPDATE;
            ELSE
                -- The live pair was already locked by the route. Never invert the continuation/session lock order.
                SELECT c.id, c.generation, c.session_id, s.csrf_hash INTO chain, step, target, required_csrf
                    FROM {schema}.session_continuations c JOIN {schema}.sessions s ON s.id = c.session_id
                    WHERE c.active_token_hash = credential AND c.session_id <> expected;
                IF NOT FOUND THEN RETURN NULL; END IF;
                IF csrf IS DISTINCT FROM required_csrf THEN RETURN ''; END IF;
            END IF;
            IF expected IS NOT NULL AND NOT EXISTS (
                SELECT FROM {schema}.session_logout_proofs WHERE continuation_id = chain
                    AND presented_session_id = expected AND generation <= step
            ) THEN RETURN NULL; END IF;
            IF NULLIF(current_setting('rota.organisation_id', true), '') IS NOT NULL AND NOT EXISTS (
                SELECT FROM {schema}.sessions s JOIN {schema}.departments d ON d.id = s.department_id
                WHERE s.id = target AND d.organisation_id = current_setting('rota.organisation_id', true)
            ) THEN RETURN NULL; END IF;
            RETURN target;
        END""")

    tables = f"{schema}.session_continuations, {schema}.session_logout_proofs"
    functions = (f"{schema}.rota_lock_continuation(text,text), {schema}.rota_continue_session(text,text,text,text), "
                 f"{schema}.rota_logout_target(text,text,text)")
    # Remove inherited default grants even on installations with locally named service roles.
    roles = connection.scalars(sa.text("""
        SELECT DISTINCT r.rolname FROM (
            SELECT a.grantee FROM pg_class c, aclexplode(c.relacl) a
            WHERE c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema()) AND a.grantee <> c.relowner
              AND c.relname IN ('session_continuations', 'session_logout_proofs')
            UNION
            SELECT a.grantee FROM pg_proc p, aclexplode(p.proacl) a
            WHERE p.pronamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema()) AND a.grantee <> p.proowner
              AND p.proname IN ('rota_lock_continuation', 'rota_continue_session', 'rota_logout_target')
        ) grants JOIN pg_roles r ON r.oid = grants.grantee
    """)).all()
    for role in ["PUBLIC", *(connection.dialect.identifier_preparer.quote_identifier(name) for name in roles)]:
        op.execute(f"REVOKE ALL ON {tables} FROM {role}")
        op.execute(f"REVOKE ALL ON FUNCTION {functions} FROM {role}")
    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'rota_app') THEN
            GRANT EXECUTE ON FUNCTION {functions} TO rota_app;
        END IF;
    END $$""")


def downgrade():
    raise RuntimeError("Forward-only migration: retain session continuity records")

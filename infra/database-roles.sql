-- REVIEWED OPERATOR TEMPLATE. NOT EXECUTED IN THE DELIVERY ENVIRONMENT.
-- Apply only in a dedicated rota database, under institutional change control.
-- Provision rota_migrator (schema owner), rota_app (API) and rota_worker (worker) separately
-- using approved credentials/IAM. No passwords are stored in this file.
-- Migrations run as rota_migrator. API connects as rota_app; provision the worker's
-- separate rota_worker login before applying these grants, never superuser.
BEGIN;
-- Runtime logins are deliberately weaker than the migration owner.  Fail closed if
-- provisioning omitted either login instead of silently applying partial grants.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rota_app') THEN
        RAISE EXCEPTION 'missing runtime role rota_app';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rota_worker') THEN
        RAISE EXCEPTION 'missing runtime role rota_worker';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rota_migrator') THEN
        RAISE EXCEPTION 'missing migration owner role rota_migrator';
    END IF;
END $$;
ALTER ROLE rota_app NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
ALTER ROLE rota_worker NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
-- Runtime roles must never inherit a grant from another login.  The migration
-- owner is the only role allowed to own schema objects or run DDL.
REVOKE rota_migrator FROM rota_app, rota_worker;
REVOKE rota_app, rota_worker FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO rota_app, rota_worker;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO rota_app, rota_worker;
REVOKE TRUNCATE ON ALL TABLES IN SCHEMA public FROM rota_app, rota_worker;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO rota_app, rota_worker;
-- New objects receive read access only by default.  The release step reapplies
-- explicit DML grants after each migration, so a newly-created audit or evidence
-- table cannot accidentally become mutable by a runtime login.
ALTER DEFAULT PRIVILEGES FOR ROLE rota_migrator IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE rota_migrator IN SCHEMA public REVOKE ALL ON TABLES FROM rota_app, rota_worker;
ALTER DEFAULT PRIVILEGES FOR ROLE rota_migrator IN SCHEMA public GRANT SELECT ON TABLES TO rota_app, rota_worker;
ALTER DEFAULT PRIVILEGES FOR ROLE rota_migrator IN SCHEMA public REVOKE ALL ON SEQUENCES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE rota_migrator IN SCHEMA public REVOKE ALL ON SEQUENCES FROM rota_app, rota_worker;
ALTER DEFAULT PRIVILEGES FOR ROLE rota_migrator IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO rota_app, rota_worker;
REVOKE UPDATE, DELETE ON audit_events, definition_history, approvals, command_receipts, review_decisions, swap_events FROM rota_app, rota_worker;
-- Upgrade rehearsals also apply these grants to the previous release's schema.
DO $$ BEGIN
    -- Only the owner-defined, person-scoped private-history redaction is callable.
    IF to_regprocedure('rota_redact_person_history(text)') IS NOT NULL THEN
        REVOKE ALL ON FUNCTION rota_redact_person_history(text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION rota_redact_person_history(text) TO rota_app, rota_worker;
    END IF;
    IF to_regclass('auth_login_events') IS NOT NULL THEN
        REVOKE UPDATE, DELETE ON auth_login_events FROM rota_app, rota_worker;
    END IF;
    IF to_regclass('agent_calls') IS NOT NULL THEN
        REVOKE ALL ON agent_calls FROM PUBLIC, rota_app, rota_worker;
        GRANT SELECT, INSERT ON agent_calls TO rota_app;
        GRANT SELECT, DELETE ON agent_calls TO rota_worker;
    END IF;
    IF to_regclass('session_activity') IS NOT NULL THEN
        REVOKE ALL ON session_activity FROM PUBLIC, rota_app, rota_worker;
        GRANT SELECT, INSERT, UPDATE ON session_activity TO rota_app;
        GRANT SELECT, DELETE ON session_activity TO rota_worker;
    END IF;
    IF to_regclass('record_insertions') IS NOT NULL THEN
        REVOKE UPDATE, DELETE ON record_insertions FROM rota_app, rota_worker;
    END IF;
    IF to_regprocedure('prune_auth_login_events(integer,integer)') IS NOT NULL THEN
        REVOKE ALL ON FUNCTION prune_auth_login_events(integer, integer) FROM PUBLIC;
        REVOKE ALL ON FUNCTION prune_auth_login_events(integer, integer) FROM rota_app, rota_worker;
        GRANT EXECUTE ON FUNCTION prune_auth_login_events(integer, integer) TO rota_worker;
    END IF;
END $$;
REVOKE UPDATE, DELETE ON publications FROM rota_app, rota_worker;
REVOKE UPDATE, DELETE ON reference_imports, source_mappings FROM rota_app, rota_worker;
DO $$ BEGIN
    IF to_regclass('public.policy_seed_lines') IS NOT NULL THEN
        REVOKE UPDATE, DELETE ON policy_seed_lines FROM rota_app, rota_worker;
    END IF;
END $$;
GRANT UPDATE (current, effective_until) ON publications TO rota_app, rota_worker;
REVOKE ALL ON alembic_version FROM rota_app, rota_worker;
GRANT SELECT ON alembic_version TO rota_app, rota_worker;
-- Reapply reviewed grants after future migrations; do not automatically grant
-- mutation rights on new evidence tables through blanket default privileges.
-- Authority/consent rows are retired, revoked or closed, never deleted by the runtime.
REVOKE DELETE ON review_routes, review_delegations, swap_requests FROM rota_app, rota_worker;
COMMIT;

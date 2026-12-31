"""Expand PostgreSQL rota ownership without activating 0170's policies.

These are database-maintained integrity keys, deliberately absent from the
application's shift, assignment and publication payloads. SQLite remains the
single-organisation development analogue. Old writers can omit every new key.

Budget a maintenance window: ADD COLUMN holds ACCESS EXCLUSIVE through the
set-based fill, NOT NULL scan and unique index builds. Install foreign keys
NOT VALID for new writes. Validate historic links in a separate release after
this transaction commits and before activating row security.
"""
from alembic import op
import sqlalchemy as sa


revision = "0197_rota_tenant_keys"
down_revision = "0196_capacity_slot_closures"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = (
    "PostgreSQL only. Fill new ownership keys under exclusive locks, suspending only each affected "
    "immutability trigger for the fill in the same transaction. Keep existing foreign keys and policies. "
    "Rehearse with a verified backup and roll forward on failure."
)

# Parent before child. The first link supplies ownership for legacy inserts.
OWNERS = (
    ("workspaces", "department_id", "departments"),
    ("publications", "department_id", "departments"),
    ("shifts", "workspace_id", "workspaces"),
    ("assignments", "shift_id", "shifts"),
    ("publication_people", "publication_id", "publications"),
)
LINKS = (
    *OWNERS,
    ("workspaces", "context_draft_id", "workspaces"),
    ("workspaces", "base_publication_id", "publications"),
    ("workspaces", "replaces_publication_id", "publications"),
    ("publications", "workspace_id", "workspaces"),
    ("publications", "supersedes_id", "publications"),
    ("assignments", "person_id", "people"),
    ("assignments", "supervisor_person_id", "people"),
    ("publication_people", "person_id", "people"),
)


def _expand(table, key, parent, schema):
    from psycopg import sql

    op.add_column(table, sa.Column("organisation_id", sa.String(36)))
    # Published evidence rejects even a change to a previously nonexistent
    # field. ADD COLUMN already excludes concurrent access. No other trigger
    # or FK is suspended; a failure rolls back the entire PostgreSQL revision.
    guarded = table in ("publications", "shifts", "assignments")
    if guarded:
        op.execute(f"ALTER TABLE {table} DISABLE TRIGGER {table}_guard")
    child = sa.table(table, sa.column(key), sa.column("organisation_id"))
    source = sa.table(parent, sa.column("id"), sa.column("organisation_id"))
    op.execute(child.update().where(child.c[key] == source.c.id).values(organisation_id=source.c.organisation_id))
    if guarded:
        op.execute(f"ALTER TABLE {table} ENABLE TRIGGER {table}_guard")
    op.alter_column(table, "organisation_id", nullable=False,
                    server_default=sa.text("NULLIF(current_setting('rota.organisation_id', true), '')"))
    # A bound writer gets a constant-time default. Only an old unbound
    # writer needs the indexed lookup, with the caller's permissions and RLS.
    function = sql.Identifier(schema, table + "_fill_owner")
    op.execute(sql.SQL("""CREATE FUNCTION {}() RETURNS trigger
                   LANGUAGE plpgsql SET search_path = pg_catalog AS $$
                   BEGIN
                       SELECT organisation_id INTO NEW.organisation_id
                       FROM {} WHERE id = NEW.{};
                       RETURN NEW;
                   END $$""").format(function, sql.Identifier(schema, parent), sql.Identifier(key)).as_string())
    op.execute(sql.SQL("""CREATE TRIGGER {} BEFORE INSERT ON {}
                   FOR EACH ROW WHEN (NEW.organisation_id IS NULL)
                   EXECUTE FUNCTION {}()""").format(
                       sql.Identifier(table + "_fill_owner"), sql.Identifier(schema, table), function).as_string())


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    schema = bind.scalar(sa.text("SELECT current_schema()"))
    for table, key, parent in OWNERS:
        _expand(table, key, parent, schema)
    for table in ("workspaces", "publications", "shifts"):
        op.create_index(f"uq_{table}_organisation_id_id", table, ["organisation_id", "id"], unique=True)
    for table, key, parent in LINKS:
        cascade = " ON DELETE CASCADE" if (table, key) == ("assignments", "shift_id") else ""
        op.execute(f"""ALTER TABLE {table} ADD CONSTRAINT fk_{table}_org_{key}
                       FOREIGN KEY (organisation_id, {key})
                       REFERENCES {parent} (organisation_id, id){cascade} NOT VALID""")
    # 0196 supplies the unique workspace pair. Organisation equality alone
    # would still permit a publication to name a sibling department's rota.
    op.execute("""ALTER TABLE publications ADD CONSTRAINT fk_publications_department_workspace
                  FOREIGN KEY (department_id, workspace_id)
                  REFERENCES workspaces (department_id, id) NOT VALID""")


def downgrade():
    raise RuntimeError("Forward-only migration: retain published rota ownership")

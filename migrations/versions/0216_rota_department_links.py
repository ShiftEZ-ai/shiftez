"""Keep a rota and its publication chain in one department on PostgreSQL.

0178 and 0196 already index both (department_id, id) pairs. Reuse them so
even an old writer referencing an old row is checked, with no nullable key,
backfill or change to immutable evidence. Adding each FK briefly excludes
writers on both tables. Validate existing links in a later transaction.
The other 0170 tables still need their own ownership keys before activation.
"""
from alembic import op


revision = "0216_rota_department_links"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"
COMPATIBLE_RELEASE = "0199_hierarchical_settings"


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.create_foreign_key("fk_workspaces_department_context", "workspaces", "workspaces",
                              ["department_id", "context_draft_id"], ["department_id", "id"],
                              postgresql_not_valid=True)
        op.create_foreign_key("fk_workspaces_department_base", "workspaces", "publications",
                              ["department_id", "base_publication_id"], ["department_id", "id"],
                              postgresql_not_valid=True)
        op.create_foreign_key("fk_workspaces_department_replaces", "workspaces", "publications",
                              ["department_id", "replaces_publication_id"], ["department_id", "id"],
                              postgresql_not_valid=True)
        op.create_foreign_key("fk_publications_department_supersedes", "publications", "publications",
                              ["department_id", "supersedes_id"], ["department_id", "id"],
                              postgresql_not_valid=True)
        # 0170 documents units of work that insert a publication before moving
        # its workspace. Require the correct department at transaction commit.
        op.create_foreign_key("fk_publications_department_workspace", "publications", "workspaces",
                              ["department_id", "workspace_id"], ["department_id", "id"],
                              deferrable=True, initially="DEFERRED", postgresql_not_valid=True)


def downgrade():
    raise RuntimeError("Forward-only migration: retain department ownership of published rotas")

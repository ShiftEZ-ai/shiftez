"""Join the rotation-service and forced-RLS scope migration branches."""

revision = "0195_merge_scope_heads"
down_revision = ("0191_rotation_service_scope", "0194_platform_worker_scope")
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    pass


def downgrade():
    raise RuntimeError("Forward-only: retain both integrated scope migration branches")

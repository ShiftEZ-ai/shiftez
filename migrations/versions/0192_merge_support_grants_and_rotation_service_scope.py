"""Join the support-grant and rotation-service-scope migration branches."""

revision = "0192_merge_support_grants_and_rotation_service_scope"
down_revision = ("0191_harden_support_grants", "0191_rotation_service_scope")
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    pass


def downgrade():
    raise RuntimeError("Forward-only: retain support grant and rotation service scope changes")

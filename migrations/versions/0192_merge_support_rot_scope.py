"""Join the support-grant and rotation-service-scope migration branches."""

revision = "0192_merge_support_rot_scope"
down_revision = ("0191_harden_support_grants", "0192_eligibility_composite_scope")
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    pass


def downgrade():
    raise RuntimeError("Forward-only: retain support grant and rotation service scope changes")

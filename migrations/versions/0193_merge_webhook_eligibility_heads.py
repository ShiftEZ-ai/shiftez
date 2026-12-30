"""Join the outbound webhook and eligibility scope migration branches."""

revision = "0193_merge_webhook_eligibility_heads"
down_revision = ("0191_outbound_webhooks", "0192_eligibility_composite_scope")
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    pass


def downgrade():
    raise RuntimeError("Forward-only: retain both integrated migration branches")

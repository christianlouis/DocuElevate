"""Join the two branches that #1834 and #1836 left behind. Changes no table."""

revision = "152_merge_digest_and_subscriptions"
down_revision = ("151_notification_plans", "153_tribe_subscriptions")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Nothing to do: both branches change different tables."""


def downgrade() -> None:
    """Nothing to do."""

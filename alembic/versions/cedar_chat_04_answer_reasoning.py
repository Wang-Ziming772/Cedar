"""Store DeepSeek answer reasoning alongside the assistant message."""

import sqlalchemy as sa

from alembic import op

revision = "cedar_chat_04"
down_revision = "cedar_policy_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("reasoning_content", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "reasoning_content")

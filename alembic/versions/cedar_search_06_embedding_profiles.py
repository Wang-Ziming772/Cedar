"""Record which physical vector space a source generation was built in."""

import sqlalchemy as sa

from alembic import op

revision = "cedar_search_06"
down_revision = "cedar_chat_05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("source_index_generations", sa.Column("embedding_profile", sa.String(20)))


def downgrade() -> None:
    op.drop_column("source_index_generations", "embedding_profile")

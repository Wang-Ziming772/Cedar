"""Partition outbound processing policy."""

import sqlalchemy as sa

from alembic import op

revision = "cedar_policy_03"
down_revision = "cedar_runs_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "partition_egress_policies",
        sa.Column(
            "partition_id",
            sa.String(36),
            sa.ForeignKey("partitions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("policy", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("partition_egress_policies")

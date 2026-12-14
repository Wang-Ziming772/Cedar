"""Name existing conversations that still use the original placeholder."""

import sqlalchemy as sa

from alembic import op
from app.core.conversation_title import DEFAULT_CONVERSATION_TITLE, title_from_message

revision = "cedar_chat_05"
down_revision = "cedar_chat_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("title_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    connection = op.get_bind()
    select_legacy_titles = sa.text("""
        SELECT c.id, c.title, (
            SELECT m.content
            FROM messages m
            WHERE m.conversation_id = c.id AND m.partition_id = c.partition_id
              AND m.role = 'user' AND trim(m.content, :whitespace) <> ''
            ORDER BY m.created_at, m.id
            LIMIT 1
        ) AS first_question
        FROM conversations c
        WHERE c.id > :after AND (c.title = :placeholder OR trim(c.title) = '')
        ORDER BY c.id
        LIMIT 128
    """)
    save_title = sa.text("""
        UPDATE conversations SET title = :title, title_pending = :pending WHERE id = :id
    """)

    after = ""
    while rows := connection.execute(select_legacy_titles, {
        "after": after,
        "placeholder": DEFAULT_CONVERSATION_TITLE,
        "whitespace": " \t\r\n\v\f\u00a0\u3000",
    }).all():
        updates = []
        for row in rows:
            title = title_from_message(row.first_question or "")
            updates.append({"id": row.id, "title": title or row.title, "pending": not title})
        connection.execute(save_title, updates)
        after = rows[-1].id


def downgrade() -> None:
    op.drop_column("conversations", "title_pending")

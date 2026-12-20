"""store message sender name snapshots and per-account name history"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'c1d2e3f4a5b6'
down_revision: Union[str, Sequence[str], None] = 'b9c8d7e6f5a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("sender_name", sa.String(length=50), nullable=True))
    op.execute("""
        UPDATE messages
        SET sender_name = COALESCE(
            (SELECT u.display_name FROM users AS u WHERE u.id = messages.sender_user_id),
            (SELECT u.username FROM users AS u WHERE u.id = messages.sender_user_id),
            '未知发送人'
        )
        WHERE sender_name IS NULL
    """)
    op.create_table(
        "message_sender_names",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "name", name="uq_message_sender_name_user_name"),
    )
    op.create_index("ix_message_sender_names_user_last", "message_sender_names", ["user_id", "last_used_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_message_sender_names_user_last", table_name="message_sender_names")
    op.drop_table("message_sender_names")
    op.drop_column("messages", "sender_name")

"""enforce one active device per classroom"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'b9c8d7e6f5a4'
down_revision: Union[str, Sequence[str], None] = 'e8f9a0b1c2d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing duplicate active bindings: keep the earliest device, unbind the rest.
    op.execute("""
        UPDATE device_bindings AS current
        SET unbound_at = GREATEST(CURRENT_TIMESTAMP, current.bound_at)
        WHERE current.unbound_at IS NULL
          AND EXISTS (
              SELECT 1 FROM device_bindings AS earlier
              WHERE earlier.classroom_id = current.classroom_id
                AND earlier.unbound_at IS NULL
                AND (
                    earlier.bound_at < current.bound_at
                    OR (earlier.bound_at = current.bound_at AND earlier.id < current.id)
                )
          )
    """)
    op.create_index(
        "uq_device_one_active_classroom_binding",
        "device_bindings",
        ["classroom_id"],
        unique=True,
        sqlite_where=sa.text("unbound_at IS NULL"),
        postgresql_where=sa.text("unbound_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_device_one_active_classroom_binding", table_name="device_bindings")

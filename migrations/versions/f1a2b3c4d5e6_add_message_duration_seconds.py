"""add message duration seconds"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
revision: str = 'f1a2b3c4d5e6'
down_revision: Union[str, Sequence[str], None] = 'b8d1c3e5f7a9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
def upgrade() -> None:
    op.add_column('messages', sa.Column('duration_seconds', sa.Integer(), server_default='5', nullable=False))
def downgrade() -> None:
    op.drop_column('messages', 'duration_seconds')

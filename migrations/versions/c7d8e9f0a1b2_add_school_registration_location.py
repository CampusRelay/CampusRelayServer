"""store structured school registration location"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
revision: str = 'c7d8e9f0a1b2'
down_revision: Union[str, Sequence[str], None] = 'f1a2b3c4d5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None
def upgrade() -> None:
    op.add_column('school_registration_requests', sa.Column('district_code', sa.String(length=6), nullable=True))
    op.add_column('school_registration_requests', sa.Column('postcode', sa.String(length=6), nullable=True))
def downgrade() -> None:
    op.drop_column('school_registration_requests', 'postcode')
    op.drop_column('school_registration_requests', 'district_code')

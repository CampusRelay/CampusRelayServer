"""device enrollment codes and device secrets

Revision ID: a1c2e3f4b5d6
Revises: f4a5b6c7d8e9
Create Date: 2026-12-26 12:30:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a1c2e3f4b5d6'
down_revision: Union[str, None] = 'f4a5b6c7d8e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('devices', sa.Column('secret_hash', sa.String(length=64), nullable=True))
    op.add_column('devices', sa.Column('enrollment_school_id', sa.Integer(), nullable=True))
    op.create_unique_constraint('uq_devices_secret_hash', 'devices', ['secret_hash'])
    op.create_foreign_key(
        'fk_devices_enrollment_school_id_schools',
        'devices',
        'schools',
        ['enrollment_school_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.create_table(
        'device_enrollment_codes',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=False),
        sa.Column('code_hash', sa.String(length=64), nullable=False),
        sa.Column('created_by_user_id', sa.Integer(), nullable=True),
        sa.Column('used_by_device_id', sa.Integer(), nullable=True),
        sa.Column('used_ip_hash', sa.String(length=64), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['created_by_user_id'], ['users.id'], name='fk_device_enrollment_codes_created_by_user_id', ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_device_enrollment_codes_school_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['used_by_device_id'], ['devices.id'], name='fk_device_enrollment_codes_used_by_device_id', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code_hash', name='uq_device_enrollment_codes_code_hash'),
    )
    op.create_index('ix_device_enrollment_codes_school_id', 'device_enrollment_codes', ['school_id'])
    op.create_index('ix_device_enrollment_codes_expires_at', 'device_enrollment_codes', ['expires_at'])


def downgrade() -> None:
    op.drop_index('ix_device_enrollment_codes_expires_at', table_name='device_enrollment_codes')
    op.drop_index('ix_device_enrollment_codes_school_id', table_name='device_enrollment_codes')
    op.drop_table('device_enrollment_codes')
    op.drop_constraint('fk_devices_enrollment_school_id_schools', 'devices', type_='foreignkey')
    op.drop_constraint('uq_devices_secret_hash', 'devices', type_='unique')
    op.drop_column('devices', 'enrollment_school_id')
    op.drop_column('devices', 'secret_hash')

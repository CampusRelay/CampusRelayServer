"""device platform: client type, telemetry, policies and auto enrollment tokens

Revision ID: c3d4e5f6a7b8
Revises: a1c2e3f4b5d6
Create Date: 2027-01-02 15:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c3d4e5f6a7b8'
down_revision: Union[str, None] = 'a1c2e3f4b5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'school_auto_enrollment_tokens',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=100), server_default='', nullable=False),
        sa.Column('daily_limit', sa.Integer(), server_default='10', nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_by_user_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_school_auto_enrollment_tokens_school_id_schools', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by_user_id'], ['users.id'], name='fk_school_auto_enrollment_tokens_created_by_user_id_users', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token_hash', name='uq_school_auto_enrollment_tokens_token_hash'),
    )
    op.create_index('ix_school_auto_enrollment_tokens_school_id', 'school_auto_enrollment_tokens', ['school_id'])
    op.create_index('ix_school_auto_enrollment_tokens_expires_at', 'school_auto_enrollment_tokens', ['expires_at'])

    op.create_table(
        'device_policies',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('device_id', sa.Integer(), nullable=False),
        sa.Column('revision', sa.Integer(), server_default='0', nullable=False),
        sa.Column('policy', sa.JSON(), nullable=False),
        sa.Column('updated_by_user_id', sa.Integer(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['device_id'], ['devices.id'], name='fk_device_policies_device_id_devices', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['updated_by_user_id'], ['users.id'], name='fk_device_policies_updated_by_user_id_users', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('device_id', name='uq_device_policies_device_id'),
    )

    op.create_table(
        'device_telemetry',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('device_id', sa.Integer(), nullable=False),
        sa.Column('app_version', sa.String(length=30), server_default='', nullable=False),
        sa.Column('os_version', sa.String(length=50), server_default='', nullable=False),
        sa.Column('uptime_seconds', sa.Integer(), server_default='0', nullable=False),
        sa.Column('ws_connected', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('notifications_received', sa.Integer(), server_default='0', nullable=False),
        sa.Column('notifications_failed', sa.Integer(), server_default='0', nullable=False),
        sa.Column('update_status', sa.String(length=30), server_default='', nullable=False),
        sa.Column('pending_version', sa.String(length=30), nullable=True),
        sa.Column('policy_revision', sa.Integer(), server_default='0', nullable=False),
        sa.Column('reported_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['device_id'], ['devices.id'], name='fk_device_telemetry_device_id_devices', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint('uptime_seconds >= 0', name='ck_device_telemetry_uptime'),
        sa.CheckConstraint('notifications_received >= 0', name='ck_device_telemetry_received'),
        sa.CheckConstraint('notifications_failed >= 0', name='ck_device_telemetry_failed'),
        sa.CheckConstraint('policy_revision >= 0', name='ck_device_telemetry_policy_revision'),
    )
    op.create_index('ix_device_telemetry_device_reported', 'device_telemetry', ['device_id', 'reported_at'])
    op.create_index('ix_device_telemetry_reported_at', 'device_telemetry', ['reported_at'])

    op.add_column(
        'devices',
        sa.Column('client_type', sa.String(length=30), server_default='campusrelay_client', nullable=False),
    )
    op.add_column(
        'devices',
        sa.Column('registration_source', sa.String(length=20), server_default='enrollment_code', nullable=False),
    )
    op.add_column('devices', sa.Column('auto_enrollment_token_id', sa.Integer(), nullable=True))
    op.add_column('devices', sa.Column('reported_name', sa.String(length=100), nullable=True))
    op.add_column('devices', sa.Column('claimed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('devices', sa.Column('claimed_by_user_id', sa.Integer(), nullable=True))

    # Backfill: every device that existed before this migration came from an
    # enrollment code and was a CampusRelay display client.
    op.execute("UPDATE devices SET client_type = 'campusrelay_client' WHERE client_type IS NULL OR client_type = ''")
    op.execute("UPDATE devices SET registration_source = 'enrollment_code' WHERE registration_source IS NULL OR registration_source = ''")

    op.create_foreign_key(
        'fk_devices_auto_enrollment_token_id',
        'devices',
        'school_auto_enrollment_tokens',
        ['auto_enrollment_token_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_devices_claimed_by_user_id_users',
        'devices',
        'users',
        ['claimed_by_user_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.create_check_constraint(
        'ck_devices_client_type',
        'devices',
        "client_type IN ('campusrelay_client', 'classwidgets_plugin')",
    )
    op.create_check_constraint(
        'ck_devices_registration_source',
        'devices',
        "registration_source IN ('enrollment_code', 'auto')",
    )
    op.create_index('ix_devices_enrollment_school_id', 'devices', ['enrollment_school_id'])


def downgrade() -> None:
    op.drop_index('ix_devices_enrollment_school_id', table_name='devices')
    op.drop_constraint('ck_devices_registration_source', 'devices', type_='check')
    op.drop_constraint('ck_devices_client_type', 'devices', type_='check')
    op.drop_constraint('fk_devices_claimed_by_user_id_users', 'devices', type_='foreignkey')
    op.drop_constraint('fk_devices_auto_enrollment_token_id', 'devices', type_='foreignkey')
    op.drop_column('devices', 'claimed_by_user_id')
    op.drop_column('devices', 'claimed_at')
    op.drop_column('devices', 'reported_name')
    op.drop_column('devices', 'auto_enrollment_token_id')
    op.drop_column('devices', 'registration_source')
    op.drop_column('devices', 'client_type')

    op.drop_index('ix_device_telemetry_reported_at', table_name='device_telemetry')
    op.drop_index('ix_device_telemetry_device_reported', table_name='device_telemetry')
    op.drop_table('device_telemetry')
    op.drop_table('device_policies')
    op.drop_index('ix_school_auto_enrollment_tokens_expires_at', table_name='school_auto_enrollment_tokens')
    op.drop_index('ix_school_auto_enrollment_tokens_school_id', table_name='school_auto_enrollment_tokens')
    op.drop_table('school_auto_enrollment_tokens')

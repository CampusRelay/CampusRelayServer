"""plugin registry, bindings and heartbeat

Revision ID: b7e2c4d9a1f0
Revises: a1c2e3f4b5d6
Create Date: 2027-01-01 09:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7e2c4d9a1f0'
down_revision: Union[str, None] = 'a1c2e3f4b5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'plugins',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('slug', sa.String(length=50), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('description', sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column('homepage_url', sa.String(length=255), server_default=sa.text("''"), nullable=False),
        sa.Column('status', sa.String(length=20), server_default='active', nullable=False),
        sa.Column('created_by_user_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['created_by_user_id'], ['users.id'], name='fk_plugins_created_by_user_id', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('slug', name='uq_plugins_slug'),
    )

    op.create_table(
        'plugin_bindings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('plugin_id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=False),
        sa.Column('instance_id', sa.String(length=64), nullable=False),
        sa.Column('device_id', sa.Integer(), nullable=True),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('token_hint', sa.String(length=16), server_default=sa.text("''"), nullable=False),
        sa.Column('version', sa.String(length=32), server_default=sa.text("''"), nullable=False),
        sa.Column('status', sa.String(length=20), server_default='active', nullable=False),
        sa.Column('bound_by_user_id', sa.Integer(), nullable=True),
        sa.Column('bound_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_heartbeat_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_ip_hash', sa.String(length=64), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_by_user_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('active', 'revoked')", name='ck_plugin_bindings_status'),
        sa.ForeignKeyConstraint(['bound_by_user_id'], ['users.id'], name='fk_plugin_bindings_bound_by_user_id', ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['device_id'], ['devices.id'], name='fk_plugin_bindings_device_id', ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['plugin_id'], ['plugins.id'], name='fk_plugin_bindings_plugin_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['revoked_by_user_id'], ['users.id'], name='fk_plugin_bindings_revoked_by_user_id', ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_plugin_bindings_school_id', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('plugin_id', 'instance_id', name='uq_plugin_bindings_plugin_instance'),
        sa.UniqueConstraint('token_hash', name='uq_plugin_bindings_token_hash'),
        sa.UniqueConstraint('device_id', name='uq_plugin_bindings_device_id'),
    )
    op.create_index('ix_plugin_bindings_school_id', 'plugin_bindings', ['school_id'])
    op.create_index('ix_plugin_bindings_last_heartbeat', 'plugin_bindings', ['last_heartbeat_at'])

    op.create_table(
        'plugin_binding_codes',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('plugin_id', sa.Integer(), nullable=False),
        sa.Column('school_id', sa.Integer(), nullable=False),
        sa.Column('code_hash', sa.String(length=64), nullable=False),
        sa.Column('created_by_user_id', sa.Integer(), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('used_by_binding_id', sa.Integer(), nullable=True),
        sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['created_by_user_id'], ['users.id'], name='fk_plugin_binding_codes_created_by_user_id', ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['plugin_id'], ['plugins.id'], name='fk_plugin_binding_codes_plugin_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], name='fk_plugin_binding_codes_school_id', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['used_by_binding_id'], ['plugin_bindings.id'], name='fk_plugin_binding_codes_used_by_binding_id', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code_hash', name='uq_plugin_binding_codes_code_hash'),
    )
    op.create_index('ix_plugin_binding_codes_school_id', 'plugin_binding_codes', ['school_id'])
    op.create_index('ix_plugin_binding_codes_expires_at', 'plugin_binding_codes', ['expires_at'])


def downgrade() -> None:
    op.drop_index('ix_plugin_binding_codes_expires_at', table_name='plugin_binding_codes')
    op.drop_index('ix_plugin_binding_codes_school_id', table_name='plugin_binding_codes')
    op.drop_table('plugin_binding_codes')
    op.drop_index('ix_plugin_bindings_last_heartbeat', table_name='plugin_bindings')
    op.drop_index('ix_plugin_bindings_school_id', table_name='plugin_bindings')
    op.drop_table('plugin_bindings')
    op.drop_table('plugins')

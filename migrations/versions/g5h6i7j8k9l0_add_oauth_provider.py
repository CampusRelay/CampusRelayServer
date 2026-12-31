"""oauth authorization server tables

Revision ID: g5h6i7j8k9l0
Revises: a1c2e3f4b5d6
Create Date: 2026-12-30 22:10:00.000000

CampusRelay 作为 OAuth 授权中心所需的 5 张表：
客户端登记、授权码、刷新令牌、同意记录、已撤销令牌黑名单。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'g5h6i7j8k9l0'
down_revision: Union[str, None] = 'a1c2e3f4b5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'oauth_clients',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('client_id', sa.String(length=40), nullable=False),
        sa.Column('client_secret_hash', sa.String(length=128), nullable=True),
        sa.Column('previous_secret_hash', sa.String(length=128), nullable=True),
        sa.Column('previous_secret_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('name', sa.String(length=80), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('homepage_url', sa.String(length=300), nullable=True),
        sa.Column('logo_url', sa.String(length=300), nullable=True),
        sa.Column('client_type', sa.String(length=20), nullable=False),
        sa.Column('redirect_uris', sa.JSON(), nullable=False),
        sa.Column('allowed_scopes', sa.JSON(), nullable=False),
        sa.Column('allowed_origins', sa.JSON(), nullable=False),
        sa.Column('verified_domains', sa.JSON(), nullable=False),
        sa.Column('owner_user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='active'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('secret_rotated_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('client_id', name='uq_oauth_clients_client_id'),
        sa.CheckConstraint("client_type IN ('confidential', 'public', 'first_party')", name='ck_oauth_clients_type'),
        sa.CheckConstraint("status IN ('active', 'suspended', 'revoked')", name='ck_oauth_clients_status'),
    )

    op.create_table(
        'oauth_authorization_codes',
        sa.Column('code_hash', sa.String(length=64), primary_key=True),
        sa.Column('client_id', sa.String(length=40), sa.ForeignKey('oauth_clients.client_id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('school_id', sa.Integer(), sa.ForeignKey('schools.id', ondelete='CASCADE'), nullable=True),
        sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('redirect_uri', sa.String(length=300), nullable=False),
        sa.Column('code_challenge', sa.String(length=128), nullable=False),
        sa.Column('code_challenge_method', sa.String(length=10), nullable=False, server_default='S256'),
        sa.Column('nonce', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_oauth_codes_expires_at', 'oauth_authorization_codes', ['expires_at'])

    op.create_table(
        'oauth_refresh_tokens',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('family_id', sa.String(length=36), nullable=False),
        sa.Column('client_id', sa.String(length=40), sa.ForeignKey('oauth_clients.client_id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('school_id', sa.Integer(), sa.ForeignKey('schools.id', ondelete='CASCADE'), nullable=True),
        sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('rotated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('token_hash', name='uq_oauth_refresh_token_hash'),
    )
    op.create_index('ix_oauth_refresh_user_id', 'oauth_refresh_tokens', ['user_id'])
    op.create_index('ix_oauth_refresh_family_id', 'oauth_refresh_tokens', ['family_id'])

    op.create_table(
        'oauth_consents',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('client_id', sa.String(length=40), sa.ForeignKey('oauth_clients.client_id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('school_id', sa.Integer(), sa.ForeignKey('schools.id', ondelete='CASCADE'), nullable=True),
        sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('granted_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('client_id', 'user_id', 'school_id', name='uq_oauth_consent_scope'),
    )

    op.create_table(
        'oauth_revoked_tokens',
        sa.Column('jti', sa.String(length=64), primary_key=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_oauth_revoked_tokens_expires_at', 'oauth_revoked_tokens', ['expires_at'])


def downgrade() -> None:
    op.drop_index('ix_oauth_revoked_tokens_expires_at', table_name='oauth_revoked_tokens')
    op.drop_table('oauth_revoked_tokens')
    op.drop_table('oauth_consents')
    op.drop_index('ix_oauth_refresh_family_id', table_name='oauth_refresh_tokens')
    op.drop_index('ix_oauth_refresh_user_id', table_name='oauth_refresh_tokens')
    op.drop_table('oauth_refresh_tokens')
    op.drop_index('ix_oauth_codes_expires_at', table_name='oauth_authorization_codes')
    op.drop_table('oauth_authorization_codes')
    op.drop_table('oauth_clients')

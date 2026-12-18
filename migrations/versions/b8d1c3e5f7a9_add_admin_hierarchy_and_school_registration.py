"""add admin hierarchy and school registration

Revision ID: b8d1c3e5f7a9
Revises: 09fc59ee1afe
Create Date: 2026-12-18 22:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b8d1c3e5f7a9"
down_revision: Union[str, Sequence[str], None] = "09fc59ee1afe"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "platform_admins",
        sa.Column(
            "is_super_admin",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_index(
        "uq_platform_admins_active_super",
        "platform_admins",
        ["is_super_admin"],
        unique=True,
        postgresql_where=sa.text(
            "is_super_admin = true AND is_active = true"
        ),
    )

    op.create_table(
        "school_registration_requests",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("school_name", sa.String(length=150), nullable=False),
        sa.Column("address", sa.String(length=100), nullable=False),
        sa.Column("contact", sa.String(length=30), nullable=False),
        sa.Column("phone", sa.String(length=30), nullable=False),
        sa.Column("username", sa.String(length=32), nullable=False),
        sa.Column("display_name", sa.String(length=60), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by_user_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("school_id", sa.Integer(), nullable=True),
        sa.Column("review_note", sa.String(length=200), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name="ck_school_registration_requests_status",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["school_id"], ["schools.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("request_id"),
    )
    op.create_index(
        op.f("ix_school_registration_requests_username"),
        "school_registration_requests",
        ["username"],
        unique=False,
    )

    # 旧的独立“教师注册码”退出使用，学校注册码统一为 schools.code。
    op.drop_table("school_join_codes")


def downgrade() -> None:
    op.create_table(
        "school_join_codes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("school_id", sa.Integer(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["school_id"], ["schools.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code_hash"),
    )
    op.create_index(
        "uq_school_join_codes_active_school",
        "school_join_codes",
        ["school_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )

    op.drop_index(
        op.f("ix_school_registration_requests_username"),
        table_name="school_registration_requests",
    )
    op.drop_table("school_registration_requests")
    op.drop_index(
        "uq_platform_admins_active_super",
        table_name="platform_admins",
        postgresql_where=sa.text(
            "is_super_admin = true AND is_active = true"
        ),
    )
    op.drop_column("platform_admins", "is_super_admin")

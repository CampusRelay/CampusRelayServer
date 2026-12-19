"""remove parent role from memberships and join requests"""
from typing import Sequence, Union

from alembic import op

revision: str = 'e8f9a0b1c2d3'
down_revision: Union[str, Sequence[str], None] = 'c7d8e9f0a1b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DELETE FROM classroom_join_requests WHERE requested_role = 'parent'")
    op.execute("DELETE FROM classroom_memberships WHERE role = 'parent'")
    op.execute("DELETE FROM school_memberships WHERE role = 'parent'")
    op.drop_constraint("ck_school_membership_role", "school_memberships", type_="check")
    op.create_check_constraint(
        "ck_school_membership_role",
        "school_memberships",
        "role IN ('owner', 'admin', 'teacher', 'student')",
    )
    op.drop_constraint("ck_classroom_membership_role", "classroom_memberships", type_="check")
    op.create_check_constraint(
        "ck_classroom_membership_role",
        "classroom_memberships",
        "role IN ('teacher', 'student')",
    )
    op.drop_constraint("ck_classroom_join_requests_role", "classroom_join_requests", type_="check")
    op.create_check_constraint(
        "ck_classroom_join_requests_role",
        "classroom_join_requests",
        "requested_role IN ('student')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_classroom_join_requests_role", "classroom_join_requests", type_="check")
    op.create_check_constraint(
        "ck_classroom_join_requests_role",
        "classroom_join_requests",
        "requested_role IN ('student', 'parent')",
    )
    op.drop_constraint("ck_classroom_membership_role", "classroom_memberships", type_="check")
    op.create_check_constraint(
        "ck_classroom_membership_role",
        "classroom_memberships",
        "role IN ('teacher', 'student', 'parent')",
    )
    op.drop_constraint("ck_school_membership_role", "school_memberships", type_="check")
    op.create_check_constraint(
        "ck_school_membership_role",
        "school_memberships",
        "role IN ('owner', 'admin', 'teacher', 'student', 'parent')",
    )

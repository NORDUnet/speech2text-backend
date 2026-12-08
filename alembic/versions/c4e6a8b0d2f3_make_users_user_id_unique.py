"""Make users.user_id unique.

Users are found by user_id (Keycloak's sub) only, so two rows with the same
user_id must never exist. The upgrade stops with a list of duplicates if any
are found; they have to be resolved by hand first.

Revision ID: c4e6a8b0d2f3
Revises: 7451a87d47cb
"""

from alembic import op
import sqlalchemy as sa

revision = "c4e6a8b0d2f3"
down_revision = "7451a87d47cb"
branch_labels = None
depends_on = None


def upgrade():
    duplicates = op.get_bind().execute(
        sa.text(
            "SELECT user_id, count(*) FROM users "
            "WHERE user_id IS NOT NULL GROUP BY user_id HAVING count(*) > 1"
        )
    ).all()

    if duplicates:
        listed = ", ".join(f"{user_id!r} ({n} rows)" for user_id, n in duplicates)
        raise RuntimeError(
            f"users.user_id has duplicates, resolve them before upgrading: {listed}"
        )

    op.drop_index("ix_users_user_id", table_name="users", if_exists=True)
    op.create_index("ix_users_user_id", "users", ["user_id"], unique=True)


def downgrade():
    op.drop_index("ix_users_user_id", table_name="users")
    op.create_index("ix_users_user_id", "users", ["user_id"], unique=False)

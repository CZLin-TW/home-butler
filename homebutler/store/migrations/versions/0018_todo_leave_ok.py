"""A to-do the member said needs no leave.

Revision ID: 0018
Revises: 0017
"""
from alembic import op
import sqlalchemy as sa

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("todos") as table:
        table.add_column(sa.Column("leave_ok", sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade():
    with op.batch_alter_table("todos") as table:
        table.drop_column("leave_ok")

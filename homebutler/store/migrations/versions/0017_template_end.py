"""An optional end time for recurring to-dos.

Revision ID: 0017
Revises: 0016
"""
from alembic import op
import sqlalchemy as sa

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("todo_templates") as table:
        table.add_column(sa.Column("end_time", sa.Time))


def downgrade():
    with op.batch_alter_table("todo_templates") as table:
        table.drop_column("end_time")

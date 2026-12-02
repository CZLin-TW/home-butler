"""An optional end for to-dos (a time span, or several days), and the calendar links' copy of it.

Revision ID: 0016
Revises: 0015
"""
from alembic import op
import sqlalchemy as sa

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("todos") as table:
        table.add_column(sa.Column("end_date", sa.Date))
        table.add_column(sa.Column("end_time", sa.Time))
    with op.batch_alter_table("calendar_links") as table:
        table.add_column(sa.Column("synced_end_date", sa.Date))
        table.add_column(sa.Column("synced_end_time", sa.Time))


def downgrade():
    with op.batch_alter_table("calendar_links") as table:
        table.drop_column("synced_end_time")
        table.drop_column("synced_end_date")
    with op.batch_alter_table("todos") as table:
        table.drop_column("end_time")
        table.drop_column("end_date")

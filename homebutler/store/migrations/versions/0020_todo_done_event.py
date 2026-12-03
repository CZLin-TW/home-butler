"""The calendar event a done to-do had, so reopening it brings that event back.

Revision ID: 0020
Revises: 0019
"""
from alembic import op
import sqlalchemy as sa

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("todos") as table:
        table.add_column(sa.Column("done_event_id", sa.Text))


def downgrade():
    with op.batch_alter_table("todos") as table:
        table.drop_column("done_event_id")

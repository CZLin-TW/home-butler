"""What the tool-based butler ran for each reply, kept with the conversation.

Revision ID: 0014
Revises: 0013
"""
from alembic import op
import sqlalchemy as sa

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("conversation_messages") as table:
        table.add_column(sa.Column("tool_log", sa.Text))


def downgrade():
    with op.batch_alter_table("conversation_messages") as table:
        table.drop_column("tool_log")

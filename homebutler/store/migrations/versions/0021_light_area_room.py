"""Which room of the Dashboard a light is shown in (the family's own choice, not Home Assistant's area).

Revision ID: 0021
Revises: 0020
"""
from alembic import op
import sqlalchemy as sa

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("light_areas") as table:
        table.add_column(sa.Column("room", sa.String(100), nullable=False, server_default=""))


def downgrade():
    with op.batch_alter_table("light_areas") as table:
        table.drop_column("room")

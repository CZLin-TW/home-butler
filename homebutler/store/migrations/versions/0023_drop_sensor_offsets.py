"""Sensor readings are Home Assistant's as they are; the offsets from the 智能居家 tab are gone.

Revision ID: 0023
Revises: 0022
"""
from alembic import op
import sqlalchemy as sa

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

COLUMNS = ("temperature_offset", "humidity_offset")


def upgrade():
    with op.batch_alter_table("device_settings") as table:
        for name in COLUMNS:
            table.drop_column(name)


def downgrade():
    with op.batch_alter_table("device_settings") as table:
        for name in COLUMNS:
            table.add_column(sa.Column(name, sa.Float, nullable=False, server_default="0"))

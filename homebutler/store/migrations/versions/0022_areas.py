"""The state of each area, as Home Assistant's groups work it out, and its history.

Revision ID: 0022
Revises: 0021
"""
from alembic import op
import sqlalchemy as sa

from homebutler.store.models import UTCDateTime

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

TABLES = ("areas", "area_readings", "area_occupancy")


def upgrade():
    op.create_table(
        "areas",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("household_id", sa.Integer, sa.ForeignKey("households.id"), nullable=False),
        sa.Column("ha_id", sa.String(100), nullable=False, unique=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("ha_floor_id", sa.String(80), nullable=False),
        sa.Column("kinds", sa.JSON, nullable=False),
        sa.Column("last_seen_at", UTCDateTime(), nullable=False),
        sa.Column("removed_at", UTCDateTime()),
    )
    op.create_table(
        "area_readings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("area_id", sa.Integer, sa.ForeignKey("areas.id"), nullable=False),
        sa.Column("t", UTCDateTime(), nullable=False),
        sa.Column("temperature", sa.Float),
        sa.Column("humidity", sa.Float),
        sa.Column("co2", sa.Float),
    )
    op.create_index("ix_area_readings", "area_readings", ["area_id", "t"])
    op.create_table(
        "area_occupancy",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("area_id", sa.Integer, sa.ForeignKey("areas.id"), nullable=False),
        sa.Column("t", UTCDateTime(), nullable=False),
        sa.Column("occupied", sa.Boolean),
    )
    op.create_index("ix_area_occupancy", "area_occupancy", ["area_id", "t"])
    if op.get_bind().dialect.name == "postgresql":
        for table in TABLES:
            op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')


def downgrade():
    for table in reversed(TABLES):
        op.drop_table(table)

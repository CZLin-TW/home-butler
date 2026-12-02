"""Linked outside accounts (Google Calendar), sign-in links, to-do ↔ event links, and when a to-do last changed.

Revision ID: 0015
Revises: 0014
"""
from alembic import op
import sqlalchemy as sa

from homebutler.store.models import UTCDateTime

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("todos") as table:
        table.add_column(sa.Column("updated_at", UTCDateTime()))
    op.execute("UPDATE todos SET updated_at = created_at")
    with op.batch_alter_table("todos") as table:
        table.alter_column("updated_at", existing_type=UTCDateTime(), nullable=False)
    op.create_table(
        "external_accounts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("member_id", sa.Integer, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("access_token", sa.Text, nullable=False),
        sa.Column("refresh_token", sa.Text, nullable=False),
        sa.Column("expires_at", UTCDateTime()),
        sa.Column("data", sa.JSON, nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.UniqueConstraint("member_id", "provider", name="uq_external_accounts_member_provider"),
    )
    op.create_table(
        "oauth_states",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("state_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("member_id", sa.Integer, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
    )
    op.create_table(
        "calendar_links",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("member_id", sa.Integer, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("todo_id", sa.Integer, sa.ForeignKey("todos.id"), nullable=False, unique=True),
        sa.Column("event_id", sa.Text, nullable=False),
        sa.Column("series_id", sa.Text),
        sa.Column("synced_title", sa.Text, nullable=False),
        sa.Column("synced_date", sa.Date),
        sa.Column("synced_time", sa.Time),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.UniqueConstraint("member_id", "event_id", name="uq_calendar_links_event"),
    )
    if op.get_bind().dialect.name == "postgresql":
        for table in ("external_accounts", "oauth_states", "calendar_links"):
            op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')


def downgrade():
    for table in ("calendar_links", "oauth_states", "external_accounts"):
        op.drop_table(table)
    with op.batch_alter_table("todos") as table:
        table.drop_column("updated_at")

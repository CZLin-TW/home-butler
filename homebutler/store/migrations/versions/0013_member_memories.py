"""What the butler remembers about each member.

Revision ID: 0013
Revises: 0012
"""
from alembic import op
import sqlalchemy as sa

from homebutler.store.models import UTCDateTime

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "member_memories",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("member_id", sa.Integer, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
    )
    op.create_index("ix_member_memories_member", "member_memories", ["member_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute('ALTER TABLE "member_memories" ENABLE ROW LEVEL SECURITY')


def downgrade():
    op.drop_index("ix_member_memories_member", "member_memories")
    op.drop_table("member_memories")

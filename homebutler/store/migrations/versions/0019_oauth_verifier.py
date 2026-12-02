"""The PKCE verifier kept with a sign-in link (Notion's sign-in needs it).

Revision ID: 0019
Revises: 0018
"""
from alembic import op
import sqlalchemy as sa

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("oauth_states") as table:
        table.add_column(sa.Column("verifier", sa.Text))


def downgrade():
    with op.batch_alter_table("oauth_states") as table:
        table.drop_column("verifier")

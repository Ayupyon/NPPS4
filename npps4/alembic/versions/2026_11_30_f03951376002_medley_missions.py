"""Keep WW17 mission draws and next-show arrangements separate from historical progress."""

from alembic import op
import sqlalchemy as sa

revision = "f03951376002"
down_revision = "f03951376001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mf_mission_ww17",
        sa.Column("event_id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("highest", sa.Integer(), nullable=False),
        sa.Column("current", sa.JSON(), nullable=False),
        sa.Column("pending", sa.JSON(), nullable=True),
    )


def downgrade():
    raise RuntimeError("Retain mission progress when rolling back the event package.")

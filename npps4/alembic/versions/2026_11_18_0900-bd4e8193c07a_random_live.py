"""Persist daily random live draws and their start and reward receipts."""

from alembic import op
import sqlalchemy as sa

revision = "bd4e8193c07a"
down_revision = "f03951376002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "destiny_random_live",
        sa.Column(
            "user_id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("game_day", sa.Integer(), nullable=False),
        sa.Column("difficulty", sa.Integer(), nullable=False),
        sa.Column("attribute", sa.Integer(), nullable=False),
        sa.Column("lp_factor", sa.Integer(), nullable=False),
        sa.Column("chart_id", sa.Integer(), nullable=False),
        sa.Column("play_response", sa.Text()),
        sa.Column("reward_response", sa.Text()),
    )
    op.add_column("live_in_progress", sa.Column("random_live_token", sa.Text()))


def downgrade():
    op.drop_column("live_in_progress", "random_live_token")
    op.drop_table("destiny_random_live")

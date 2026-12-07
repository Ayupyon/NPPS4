"""Persist individual accessories, material quantities and retry receipts."""

import alembic.op as op
import sqlalchemy as sa

revision = "ace019120301"
down_revision = "bd4e8193c07a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    key = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "owned_accessory",
        sa.Column("id", key, primary_key=True),
        sa.Column("user_id", key, sa.ForeignKey("user.id"), nullable=False, index=True),
        sa.Column("accessory_id", sa.Integer(), nullable=False),
        sa.Column("max_level", sa.Integer(), nullable=False),
        sa.Column("level", sa.Integer(), nullable=False),
        sa.Column("exp", sa.Integer(), nullable=False),
        sa.Column("rank_up_count", sa.Integer(), nullable=False),
        sa.Column("favorite_flag", sa.Boolean(), nullable=False),
        sa.Column("insert_date", key, nullable=False),
        sa.Column("unit_id", key, sa.ForeignKey("unit.id", ondelete="SET NULL"), unique=True),
        sqlite_autoincrement=True,
    )
    op.create_table(
        "accessory_material",
        sa.Column("user_id", key, sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("accessory_id", sa.Integer(), primary_key=True),
        sa.Column("amount", sa.Integer(), nullable=False),
    )
    op.create_table(
        "accessory_receipt",
        sa.Column("user_id", key, sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("request_key", sa.String(96), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError("Preserve player accessories and crafting receipts when reverting the candidate.")

"""Add isolated cooperative-event test rooms and progress.
Revision ID: a050d017c001
Revises: 9ed2163905f1
"""

revision = "a050d017c001"
down_revision = "9ed2163905f1"
branch_labels = None
depends_on = None

import sqlalchemy

import alembic.op

metadata = sqlalchemy.MetaData()
ID = sqlalchemy.BigInteger().with_variant(sqlalchemy.INTEGER(), "sqlite")

mutex = sqlalchemy.Table(
    "team_duty_mutex",
    metadata,
    sqlalchemy.Column("id", ID, primary_key=True),
    sqlalchemy.Column("revision", ID, nullable=False),
)
event = sqlalchemy.Table(
    "team_duty_event",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(128), primary_key=True),
    sqlalchemy.Column("rule_hash", sqlalchemy.String(64), nullable=False),
    sqlalchemy.Column("rules", sqlalchemy.Text, nullable=False),
)
room = sqlalchemy.Table(
    "team_duty_room",
    metadata,
    sqlalchemy.Column("id", ID, primary_key=True),
    sqlalchemy.Column("instance", sqlalchemy.String(128), nullable=False),
    sqlalchemy.Column("host_id", ID, nullable=False),
    sqlalchemy.Column("difficulty", ID, nullable=False),
    sqlalchemy.Column("private", sqlalchemy.Boolean, nullable=False),
    sqlalchemy.Column("token", sqlalchemy.String(8), unique=True, nullable=True),
    sqlalchemy.Column("state", sqlalchemy.String(16), nullable=False),
    sqlalchemy.Column("created_at", ID, nullable=False),
    sqlalchemy.Column("deadline", ID, nullable=False),
    sqlalchemy.Column("ready_at", ID, nullable=True),
    sqlalchemy.Column("snapshot", sqlalchemy.Text, nullable=False),
    sqlalchemy.Column("result", sqlalchemy.Text, nullable=True),
    sqlite_autoincrement=True,
)
seat = sqlalchemy.Table(
    "team_duty_seat",
    metadata,
    sqlalchemy.Column("room_id", ID, primary_key=True),
    sqlalchemy.Column("position", ID, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=True),
    sqlalchemy.Column("factor", ID, nullable=False),
    sqlalchemy.Column("deck", sqlalchemy.Text, nullable=True),
    sqlalchemy.Column("started_at", ID, nullable=True),
    sqlalchemy.Column("submission", sqlalchemy.Text, nullable=True),
    sqlalchemy.Column("receipt", sqlalchemy.Text, nullable=True),
    sqlalchemy.UniqueConstraint("room_id", "user_id"),
    sqlalchemy.CheckConstraint("position BETWEEN 1 AND 4"),
    sqlalchemy.CheckConstraint("factor BETWEEN 1 AND 4"),
)
active = sqlalchemy.Table(
    "team_duty_active",
    metadata,
    sqlalchemy.Column("user_id", ID, primary_key=True),
    sqlalchemy.Column("room_id", ID, nullable=False),
)
request = sqlalchemy.Table(
    "team_duty_request",
    metadata,
    sqlalchemy.Column("user_id", ID, primary_key=True),
    sqlalchemy.Column("key", sqlalchemy.String(128), primary_key=True),
    sqlalchemy.Column("payload_hash", sqlalchemy.String(64), nullable=False),
    sqlalchemy.Column("room_id", ID, nullable=False),
)
progress = sqlalchemy.Table(
    "team_duty_progress",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(128), primary_key=True),
    sqlalchemy.Column("user_id", ID, primary_key=True),
    sqlalchemy.Column("points", ID, nullable=False),
    sqlalchemy.Column("played", ID, nullable=False),
    sqlalchemy.Column("best_score", ID, nullable=False),
)
payload = sqlalchemy.Table(
    "team_duty_payload",
    metadata,
    sqlalchemy.Column("room_id", ID, primary_key=True),
    sqlalchemy.Column("user_id", ID, primary_key=True),
    sqlalchemy.Column("kind", sqlalchemy.String(32), primary_key=True),
    sqlalchemy.Column("data", sqlalchemy.Text, nullable=False),
)
sqlalchemy.Index("team_duty_waiting", room.c.instance, room.c.difficulty, room.c.state, room.c.deadline)


def upgrade() -> None:
    bind = alembic.op.get_bind()
    metadata.create_all(bind, checkfirst=False)
    bind.execute(mutex.insert().values(id=1, revision=0))


def downgrade() -> None:
    metadata.drop_all(alembic.op.get_bind(), checkfirst=False)

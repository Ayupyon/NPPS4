import sqlalchemy

from . import common

metadata = common.Base.metadata
ID = common.IDInteger

mutex = sqlalchemy.Table(
    "sif006_mutex",
    metadata,
    sqlalchemy.Column("id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("revision", ID, nullable=False),
)

room = sqlalchemy.Table(
    "sif006_room",
    metadata,
    sqlalchemy.Column("id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False),
    sqlalchemy.Column("rule_hash", sqlalchemy.String(192), nullable=False),
    sqlalchemy.Column("difficulty", ID, nullable=False),
    sqlalchemy.Column("phase", ID, nullable=False),
    sqlalchemy.Column("state", sqlalchemy.String(192), nullable=False),
    sqlalchemy.Column("created_at", ID, nullable=False),
    sqlalchemy.Column("ready_deadline", ID, nullable=False),
    sqlalchemy.Column("end_deadline", ID, nullable=False),
    sqlalchemy.Column("snapshot", sqlalchemy.Text, nullable=False),
    sqlalchemy.Column("final_json", sqlalchemy.Text, nullable=True),
    sqlite_autoincrement=True,
)

seat = sqlalchemy.Table(
    "sif006_seat",
    metadata,
    sqlalchemy.Column("room_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("position", ID, nullable=False),
    sqlalchemy.Column("factor", ID, nullable=False),
    sqlalchemy.Column("cost", ID, nullable=False),
    sqlalchemy.Column("ready", ID, nullable=False, server_default="0"),
    sqlalchemy.Column("started_at", ID, nullable=True),
    sqlalchemy.Column("chat_id", sqlalchemy.String(20), nullable=False, server_default="0"),
    sqlalchemy.Column("profile", sqlalchemy.Text, nullable=False),
    sqlalchemy.Column("cheer_percent", ID, nullable=False),
    sqlalchemy.Column("cheer_json", sqlalchemy.Text, nullable=False),
    sqlalchemy.Column("deck_json", sqlalchemy.Text, nullable=True),
    sqlalchemy.Column("play_json", sqlalchemy.Text, nullable=True),
    sqlalchemy.Column("submission", sqlalchemy.Text, nullable=True),
    sqlalchemy.Column("receipt", sqlalchemy.Text, nullable=True),
    sqlalchemy.UniqueConstraint("room_id", "position"),
    sqlalchemy.CheckConstraint("position BETWEEN 1 AND 4"),
)

active = sqlalchemy.Table(
    "sif006_active",
    metadata,
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("room_id", ID, nullable=False),
)

progress = sqlalchemy.Table(
    "sif006_progress",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("points", ID, nullable=False, server_default="0"),
    sqlalchemy.Column("rating", ID, nullable=False),
    sqlalchemy.Column("played", ID, nullable=False, server_default="0"),
    sqlalchemy.Column("updated_at", ID, nullable=False, server_default="0"),
)

cheer = sqlalchemy.Table(
    "sif006_cheer",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("position", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("owning_id", ID, nullable=False),
    sqlalchemy.UniqueConstraint("instance", "user_id", "owning_id"),
)

award = sqlalchemy.Table(
    "sif006_award",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("threshold", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("items", sqlalchemy.Text, nullable=False),
)

request = sqlalchemy.Table(
    "sif006_request",
    metadata,
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("request_key", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("payload_hash", sqlalchemy.String(192), nullable=False),
    sqlalchemy.Column("response", sqlalchemy.Text, nullable=False),
)

event = sqlalchemy.Table(
    "sif006_event",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("event_id", ID, nullable=False),
    sqlalchemy.Column("rule_hash", sqlalchemy.String(192), nullable=False),
    sqlalchemy.Column("rules", sqlalchemy.Text, nullable=False),
    sqlalchemy.Column("freeze_at", ID, nullable=False),
    sqlalchemy.Column("frozen_at", ID, nullable=True),
)

metric_time = sqlalchemy.Table(
    "sif006_metric_time",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("kind", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("at", ID, nullable=False),
)

ranking_snapshot = sqlalchemy.Table(
    "sif006_ranking_snapshot",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("kind", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("rank", ID, nullable=False),
    sqlalchemy.Column("score", ID, nullable=False),
    sqlalchemy.Column("profile", sqlalchemy.Text, nullable=False),
    sqlalchemy.UniqueConstraint("instance", "kind", "rank"),
)

rank_award = sqlalchemy.Table(
    "sif006_rank_award",
    metadata,
    sqlalchemy.Column("instance", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("kind", sqlalchemy.String(192), nullable=False, primary_key=True),
    sqlalchemy.Column("user_id", ID, nullable=False, primary_key=True),
    sqlalchemy.Column("rank", ID, nullable=False),
    sqlalchemy.Column("items", sqlalchemy.Text, nullable=False),
    sqlalchemy.Column("created_at", ID, nullable=False),
)

sqlalchemy.Index(
    "sif006_open_rooms", room.c.instance, room.c.difficulty, room.c.phase, room.c.state, room.c.ready_deadline
)
tables = (
    mutex,
    room,
    seat,
    active,
    progress,
    cheer,
    award,
    request,
    event,
    metric_time,
    ranking_snapshot,
    rank_award,
)

import sqlalchemy
import sqlalchemy.orm


class Base(sqlalchemy.orm.DeclarativeBase):
    pass


class Actor(Base):
    __tablename__ = "mf_actor"
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    revision: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    active_session: sqlalchemy.orm.Mapped[str | None]


class EventState(Base):
    __tablename__ = "mf_event_state"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    package_sha256: sqlalchemy.orm.Mapped[str]
    snapshot: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)
    frozen: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)
    revision: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)


class Progress(Base):
    __tablename__ = "mf_progress"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    pt: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    best_score: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    plays: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    mission_index: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    mission_attempts: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    mission_started: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    mission_generation: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    yell: sqlalchemy.orm.Mapped[list] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON, default=list)


class MissionState(Base):
    __tablename__ = "mf_mission_ww17"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    highest: sqlalchemy.orm.Mapped[int]
    current: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)
    pending: sqlalchemy.orm.Mapped[dict | None] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class Session(Base):
    __tablename__ = "mf_session"
    id: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    state: sqlalchemy.orm.Mapped[str]
    snapshot: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)
    main_results: sqlalchemy.orm.Mapped[list] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON, default=list)
    encore_result: sqlalchemy.orm.Mapped[dict | None] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)
    encore_state: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(default="pending")
    encore_roll: sqlalchemy.orm.Mapped[int]
    rerolls: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    started_at: sqlalchemy.orm.Mapped[int | None]
    response: sqlalchemy.orm.Mapped[dict | None] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class Receipt(Base):
    __tablename__ = "mf_receipt"
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    action: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    request_id: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    request_sha256: sqlalchemy.orm.Mapped[str]
    response: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class Ledger(Base):
    __tablename__ = "mf_reward_ledger"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    reward_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    session_id: sqlalchemy.orm.Mapped[str]
    delivery: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class Ranking(Base):
    __tablename__ = "mf_ranking_snapshot"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    pt: sqlalchemy.orm.Mapped[int]
    score: sqlalchemy.orm.Mapped[int]
    pt_rank: sqlalchemy.orm.Mapped[int]
    score_rank: sqlalchemy.orm.Mapped[int]

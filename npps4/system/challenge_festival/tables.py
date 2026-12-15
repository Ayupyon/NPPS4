"""CF owns separate tables; no reuse of MF instances, progress or receipts."""

import sqlalchemy
import sqlalchemy.orm


class Base(sqlalchemy.orm.DeclarativeBase):
    pass


class Actor(Base):
    __tablename__ = "cf_actor"
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    revision: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    active_session: sqlalchemy.orm.Mapped[str | None]


class Instance(Base):
    __tablename__ = "cf_instance"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    digest: sqlalchemy.orm.Mapped[str]
    snapshot: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)
    revision: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    ranking_frozen: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)


class Progress(Base):
    __tablename__ = "cf_progress"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    pt: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    best_score: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    plays: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)


class Session(Base):
    __tablename__ = "cf_session"
    id: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    state: sqlalchemy.orm.Mapped[str]
    course_id: sqlalchemy.orm.Mapped[int]
    round: sqlalchemy.orm.Mapped[int]
    snapshot: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)
    rounds: sqlalchemy.orm.Mapped[list] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON, default=list)
    response: sqlalchemy.orm.Mapped[dict | None] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class Receipt(Base):
    __tablename__ = "cf_receipt"
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    action: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    operation_id: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    digest: sqlalchemy.orm.Mapped[str]
    response: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class Ledger(Base):
    __tablename__ = "cf_reward_ledger"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)
    delivery: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class Ranking(Base):
    __tablename__ = "cf_ranking"
    event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    pt: sqlalchemy.orm.Mapped[int]
    score: sqlalchemy.orm.Mapped[int]
    pt_rank: sqlalchemy.orm.Mapped[int]
    score_rank: sqlalchemy.orm.Mapped[int]

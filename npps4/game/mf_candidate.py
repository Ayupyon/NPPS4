"""Authenticated QA checkpoints for explicitly enabled MF packages."""

import pydantic
import sqlalchemy

from .. import idol
from .. import util
from ..system.medley import catalog
from ..system.medley import engine
from ..system.medley import gateway
from ..system.medley import tables

from typing import Any, Literal


class MFContext(idol.SchoolIdolUserParams):
    async def __aenter__(self):
        await super().__aenter__()
        if not catalog.packages():
            return self
        # NPPS4 enables sqlite autocommit=False. Reserve the writer BEFORE its
        # response-cache SELECT, otherwise two requests can hold read snapshots
        # and both fail upgrading to a write lock. No commit/rollback here.
        try:
            if self.db.main.bind.dialect.name != "sqlite":
                raise engine.MFError("candidate supports SQLite only")
            await self.db.main.execute(
                sqlalchemy.update(tables.Actor).where(tables.Actor.user_id == -1).values(revision=tables.Actor.revision)
            )
        except BaseException:
            await self.db.cleanup()
            raise
        return self


class Operation(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    event_id: int = pydantic.Field(ge=1)
    action: Literal[
        "select", "configure", "reroll", "yell", "start", "song", "encore", "finish", "abort", "freeze", "claim"
    ]
    operation_id: str = pydantic.Field(min_length=1, max_length=120)
    payload: dict[str, Any]


class EventRequest(pydantic.BaseModel):
    event_id: int = pydantic.Field(ge=1)


class ResumeRequest(EventRequest):
    session_id: str


class RankingRequest(EventRequest):
    page: int = pydantic.Field(default=0, ge=0, le=10000)
    metric: Literal["pt", "score"] = "pt"


class Response(pydantic.RootModel[dict[str, Any]]):
    pass


def service(context: MFContext) -> engine.Engine:
    assert context.token is not None
    return engine.Engine(
        context.db.main, gateway.NPPSGateway(context), catalog.packages(), context.token.user_id, util.time()
    )


@idol.register("mfCandidate", "operation", batchable=False)
async def operation(context: MFContext, request: Operation) -> Response:
    catalog.require(request.event_id, util.time())
    # Let failures leave the context so NPPS4 owns rollback. Never convert errors
    # into a successful response inside a running transaction.
    return Response(
        await service(context).execute(request.event_id, request.action, request.operation_id, request.payload)
    )


@idol.register("mfCandidate", "top", batchable=False)
async def top(context: MFContext, request: EventRequest) -> Response:
    catalog.require(request.event_id, util.time())
    return Response(await service(context).top(request.event_id))


@idol.register("mfCandidate", "resume", batchable=False)
async def resume(context: MFContext, request: ResumeRequest) -> Response:
    catalog.require(request.event_id, util.time())
    return Response(await service(context).resume(request.event_id, request.session_id))


@idol.register("mfCandidate", "list", batchable=False)
async def events(context: MFContext) -> Response:
    now = util.time()
    return Response(
        {
            "events": [
                {"event_id": p.event.instance_id, "name": p.event.name, "phase": p.phase(now)}
                for p in sorted(catalog.packages().values(), key=lambda p: p.event.start_at)
                if p.phase(now) != "hidden"
            ],
            "native_client_supported": False,
        }
    )


@idol.register("mfCandidate", "ranking", batchable=False)
async def ranking(context: MFContext, request: RankingRequest) -> Response:
    package = catalog.require(request.event_id, util.time())
    state = await context.db.main.get(tables.EventState, request.event_id)
    if state is None:
        raise engine.MFError("no activity progress")
    if state.frozen:
        table = tables.Ranking
        column = table.pt if request.metric == "pt" else table.score
    else:
        table = tables.Progress
        column = table.pt if request.metric == "pt" else table.best_score
    eligible = sqlalchemy.true() if state.frozen else table.plays > 0
    rows = (
        await context.db.main.scalars(
            sqlalchemy.select(table)
            .where(table.event_id == request.event_id, eligible)
            .order_by(column.desc(), table.user_id)
            .offset(request.page * 20)
            .limit(20)
        )
    ).all()
    values = []
    for row in rows:
        value = row.pt if request.metric == "pt" else row.score if state.frozen else row.best_score
        above = await context.db.main.scalar(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(table)
            .where(table.event_id == request.event_id, eligible, column > value)
        )
        values.append({"user_id": row.user_id, "value": value, "rank": above + 1})
    return Response(
        {
            "event_id": request.event_id,
            "metric": request.metric,
            "frozen": state.frozen,
            "rows": values,
            "rank_rewards_supported": bool(package.event.rank_rewards),
        }
    )

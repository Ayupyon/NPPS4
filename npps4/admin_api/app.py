"""HTTP routes and collector lifecycle for the standalone Admin API."""

import asyncio
import collections.abc
import contextlib
import dataclasses
import datetime
import pathlib
import sqlite3
import threading
import time

import fastapi
import fastapi.middleware.cors
import fastapi.responses

from . import auth, catalog_routes, custom_members, events, items, members, overlays, songs
from ..config import data
from ..system import online_monitor

from typing import Annotated

UnixTime = Annotated[int, fastapi.Query(ge=-(2**63), le=2**63 - 1)]
ISODate = Annotated[str, fastapi.Query(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


@dataclasses.dataclass
class OnlineQuery:
    range: online_monitor.OnlineRange = "24h"
    start: UnixTime | None = None
    end: UnixTime | None = None

    def bounds(self, conn: sqlite3.Connection, now: int) -> tuple[int, int]:
        try:
            return online_monitor.online_bounds(conn, self.range, self.start, self.end, now)
        except ValueError as exc:
            raise fastapi.HTTPException(422, str(exc)) from exc


@dataclasses.dataclass
class DailyQuery:
    days: Annotated[int, fastapi.Query(ge=1, le=365)] = 30
    start_day: ISODate | None = None
    end_day: ISODate | None = None

    def bounds(self, now: int, offset: int) -> tuple[datetime.date, datetime.date]:
        try:
            start = datetime.date.fromisoformat(self.start_day) if self.start_day is not None else None
            end = datetime.date.fromisoformat(self.end_day) if self.end_day is not None else None
            return online_monitor.dau_bounds(self.days, start, end, now, offset)
        except ValueError as exc:
            raise fastapi.HTTPException(422, str(exc)) from exc


def _csv_response(rows: collections.abc.Iterator[str], filename: str) -> fastapi.responses.StreamingResponse:
    return fastapi.responses.StreamingResponse(
        rows, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@contextlib.contextmanager
def _history(path: pathlib.Path) -> collections.abc.Iterator[sqlite3.Connection]:
    with contextlib.closing(online_monitor.open_history(path)) as conn:
        conn.execute("BEGIN")
        yield conn


def create_app(
    settings: data._AdminAPI,
    *,
    database_url: str = "sqlite+aiosqlite:///data/main.sqlite3",
    history_path: pathlib.Path = online_monitor.HISTORY,
) -> fastapi.FastAPI:
    """Build an API instance with its own authentication and collector lifecycle."""
    admin = auth.AdminAuth(settings)
    offset = settings.dau_tz_offset_minutes
    sample_lock = threading.Lock()
    source_error = None
    try:
        source = online_monitor.source_database(database_url)
    except ValueError as exc:
        source, source_error = None, str(exc)

    def sample() -> online_monitor.Sample:
        with sample_lock:
            return online_monitor.sample_history(history_path, source, offset, source_error)

    @contextlib.asynccontextmanager
    async def lifespan(application: fastapi.FastAPI) -> collections.abc.AsyncIterator[None]:
        stop = asyncio.Event()
        collector = None
        if settings.auto_start_collector:
            collector = asyncio.create_task(online_monitor.collect_periodically(history_path, sample, stop))
        try:
            yield
        finally:
            if collector is not None:
                stop.set()
                await collector

    application = fastapi.FastAPI(title="NPPS4 Admin API", lifespan=lifespan)
    application.add_middleware(
        fastapi.middleware.cors.CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Requested-With"],
        expose_headers=["Content-Disposition", "ETag", "Retry-After", "X-Asset-Source"],
    )
    public = fastapi.APIRouter(prefix="/api/v1")
    protected = fastapi.APIRouter(prefix="/api/v1", dependencies=[fastapi.Depends(admin.authenticate)])

    @public.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    public.add_api_route("/auth/login", admin.login, methods=["POST"])
    protected.add_api_route("/auth/logout", admin.logout, methods=["POST"])

    @protected.get("/auth/me")
    def me(expires_at: Annotated[int, fastapi.Depends(admin.authenticate)]) -> dict:
        return {"authenticated": True, "expires_at": expires_at}

    @protected.get("/monitor/overview")
    def overview() -> dict:
        with _history(history_path) as conn:
            return online_monitor.overview_report(conn, offset)

    @protected.get("/monitor/online")
    def online(
        query: Annotated[OnlineQuery, fastapi.Depends()],
        max_points: Annotated[int, fastapi.Query(ge=60, le=2000)] = 360,
    ) -> dict:
        now = int(time.time())
        with _history(history_path) as conn:
            start, end = query.bounds(conn, now)
            return online_monitor.online_report(conn, start, end, max_points, now)

    @protected.get("/monitor/dau")
    def dau(query: Annotated[DailyQuery, fastapi.Depends()]) -> online_monitor.DailyHistory:
        now = int(time.time())
        start, end = query.bounds(now, offset)
        with _history(history_path) as conn:
            return online_monitor.dau_report(conn, start, end, offset, now)

    @protected.get("/monitor/export/online.csv")
    def export_online(query: Annotated[OnlineQuery, fastapi.Depends()]) -> fastapi.responses.StreamingResponse:
        with _history(history_path) as conn:
            start, end = query.bounds(conn, int(time.time()))
        return _csv_response(
            online_monitor.export_online(history_path, start, end, offset), f"online-{start}-{end}.csv"
        )

    @protected.get("/monitor/export/dau.csv")
    def export_dau(query: Annotated[DailyQuery, fastapi.Depends()]) -> fastapi.responses.StreamingResponse:
        now = int(time.time())
        start, end = query.bounds(now, offset)
        return _csv_response(online_monitor.export_dau(history_path, start, end, offset, now), f"dau-{start}-{end}.csv")

    @protected.get("/monitor/status")
    def status() -> dict:
        with _history(history_path) as conn:
            return online_monitor.status_report(conn, history_path, offset, settings.auto_start_collector)

    @protected.post("/monitor/collect-now")
    def collect_now() -> online_monitor.Sample:
        return sample()

    protected.include_router(songs.create_router(source))
    protected.include_router(items.create_router(source))
    protected.include_router(catalog_routes.create_router())
    protected.include_router(members.create_router())
    protected.include_router(events.create_router())
    protected.include_router(custom_members.create_router(source))
    protected.include_router(overlays.create_router())
    application.include_router(public)
    application.include_router(protected)
    return application


config = data.ConfigData()
app = create_app(config.admin_api, database_url=config.database.url)

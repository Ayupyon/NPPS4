"""Collect and report NPPS4 activity using a separate SQLite history database."""

import asyncio
import collections.abc
import contextlib
import csv
import datetime
import hmac
import itertools
import json
import logging
import os
import pathlib
import secrets
import sqlite3
import time
import tomllib
import urllib.request

from typing import BinaryIO, Literal, TypedDict, overload

ROOT = pathlib.Path(__file__).resolve().parents[2]
STATE = ROOT / "data" / "online-monitor"
HISTORY = STATE / "history-60s.sqlite3"
INTERVAL = 5
WINDOW = 60
SERVER = "http://127.0.0.1:51376/"
DEFAULT_TZ_OFFSET = 480
COVERAGE_TOLERANCE = INTERVAL * 3
SECONDS_PER_DAY = 86400
EPOCH_DAY = datetime.date(1970, 1, 1)
ONLINE_DURATIONS = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}
LOGGER = logging.getLogger(__name__)

type OnlineRange = Literal["1h", "24h", "7d", "30d", "all", "custom"]


class Sample(TypedDict):
    at: int
    count: int | None
    error: str | None


class OnlinePoint(Sample):
    min: int | None
    max: int | None


class OnlinePeak(TypedDict):
    at: int
    count: int


class OnlineHistory(TypedDict):
    current: int | None
    latest: Sample | None
    first: int | None
    peak: OnlinePeak | None
    period_peak: OnlinePeak | None
    partial: bool
    failed_samples: int
    gaps: int
    rows: list[Sample]


class DailyRow(TypedDict):
    day: str
    dau: int | None
    peak_online: int | None
    peak_at: int | None
    sample_count: int
    failed_samples: int
    partial: bool


class DailyPeak(TypedDict):
    day: str
    dau: int


class DailyHistory(TypedDict):
    start_day: str
    end_day: str
    tz_offset_minutes: int
    dau_first_day: str | None
    peak_dau: DailyPeak | None
    days: list[DailyRow]


def _tool_config() -> dict:
    config_path = pathlib.Path(os.environ.get("NPPS4_CONFIG", ROOT / "config.toml"))
    try:
        with config_path.open("rb") as stream:
            return tomllib.load(stream)
    except FileNotFoundError:
        return {}


def source_database(url: str | None = None) -> pathlib.Path:
    if url is None:
        url = os.environ.get("NPPS4_CONFIG_DATABASE_URL")
        if url is None:
            url = _tool_config().get("database", {}).get("url", "sqlite+aiosqlite:///data/main.sqlite3")
    if not isinstance(url, str):
        raise TypeError("The database URL must be a string.")
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if url.startswith(prefix) and url[len(prefix) :] not in ("", ":memory:") and "?" not in url:
            return (ROOT / url[len(prefix) :]).resolve()
    raise ValueError("The online monitor requires a local SQLite database file.")


def open_history(
    path: pathlib.Path = HISTORY,
    source: pathlib.Path | None = None,
    *,
    window: int | None = None,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=3, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS samples (at INTEGER PRIMARY KEY, count INTEGER, error TEXT);"
            "CREATE TABLE IF NOT EXISTS daily_active_visitors ("
            "day TEXT NOT NULL, user_hash TEXT NOT NULL, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,"
            "PRIMARY KEY (day, user_hash));"
        )
        if source is not None:
            identity = json.dumps([str(source.resolve()), WINDOW if window is None else window, INTERVAL, SERVER])
            with conn:
                conn.execute("INSERT OR IGNORE INTO metadata VALUES ('source', ?)", (identity,))
                if _metadata(conn, "source") != identity:
                    raise ValueError("The monitor history belongs to a different data source or sampling window.")
    except (sqlite3.Error, ValueError):
        conn.close()
        raise
    return conn


def _metadata(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def read_active_users(source: pathlib.Path, now: int) -> list[int]:
    with contextlib.closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        return [
            row[0]
            for row in conn.execute(
                'SELECT DISTINCT user_id FROM "session" WHERE user_id > 0 AND last_accessed > ? AND last_accessed <= ?',
                (now - WINDOW, now),
            )
        ]


@overload
def read_count(source: pathlib.Path, now: int, *, include_users: Literal[False] = False) -> int: ...


@overload
def read_count(source: pathlib.Path, now: int, *, include_users: Literal[True]) -> list[int]: ...


def read_count(source: pathlib.Path, now: int, *, include_users: bool = False) -> list[int] | int:
    users = read_active_users(source, now)
    return users if include_users else len(users)


def probe_server() -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(SERVER, timeout=2) as response:
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")


def _local_day(at: int, offset: int) -> datetime.date:
    return EPOCH_DAY + datetime.timedelta(days=(at + offset * 60) // SECONDS_PER_DAY)


def _midnight(day: datetime.date, offset: int) -> int:
    return (day - EPOCH_DAY).days * SECONDS_PER_DAY - offset * 60


def _record_visitors(conn: sqlite3.Connection, users: list[int], at: int, offset: int) -> None:
    day = _local_day(at, offset).isoformat()
    salt_hex = _metadata(conn, "dau_salt")
    if salt_hex is None:
        salt_hex = secrets.token_hex(32)
        conn.execute("INSERT INTO metadata VALUES ('dau_salt', ?)", (salt_hex,))
    salt = bytes.fromhex(salt_hex)
    conn.executemany(
        "INSERT INTO metadata VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
        (("dau_first_day", day), ("dau_first_at", str(at))),
    )
    conn.executemany(
        "INSERT INTO daily_active_visitors VALUES (?, ?, ?, ?) "
        "ON CONFLICT(day, user_hash) DO UPDATE SET first_seen = MIN(first_seen, excluded.first_seen), "
        "last_seen = MAX(last_seen, excluded.last_seen)",
        ((day, hmac.digest(salt, str(user).encode("ascii"), "sha256").hex(), at, at) for user in users),
    )


def collect_sample(
    conn: sqlite3.Connection,
    source: pathlib.Path | None,
    dau_tz_offset_minutes: int = DEFAULT_TZ_OFFSET,
    *,
    now: int | None = None,
    source_error: str | None = None,
    probe: collections.abc.Callable[[], None] | None = None,
    read_users: collections.abc.Callable[[pathlib.Path, int], list[int] | int] | None = None,
) -> Sample:
    now = int(time.time()) if now is None else now
    sample = Sample(at=now, count=None, error=None)
    users = None
    try:
        if source is None:
            raise ValueError(source_error or "Game database is unavailable")
        (probe or probe_server)()
        result = (read_users or read_active_users)(source, now)
        if isinstance(result, int):
            sample["count"] = result
        else:
            users = result
            sample["count"] = len(users)
    except (OSError, sqlite3.Error, ValueError) as exc:
        sample["error"] = f"{type(exc).__name__}: {exc}"
    with conn:
        conn.execute(
            "INSERT INTO samples VALUES (?, ?, ?) ON CONFLICT(at) DO UPDATE SET count = excluded.count, error = NULL "
            "WHERE samples.count IS NULL AND excluded.count IS NOT NULL",
            (now, sample["count"], sample["error"]),
        )
        if users is not None:
            _record_visitors(conn, users, now, dau_tz_offset_minutes)
    return sample


def sample_history(
    path: pathlib.Path, source: pathlib.Path | None, offset: int, source_error: str | None = None
) -> Sample:
    try:
        with contextlib.closing(open_history(path, source)) as conn:
            return collect_sample(conn, source, offset, source_error=source_error)
    except (OSError, sqlite3.Error, ValueError) as exc:
        LOGGER.error("Monitor history unavailable: %s", exc)
        return Sample(at=int(time.time()), count=None, error=f"{type(exc).__name__}: {exc}")


def _latest(conn: sqlite3.Connection) -> Sample | None:
    row = conn.execute("SELECT * FROM samples ORDER BY at DESC LIMIT 1").fetchone()
    return Sample(at=row["at"], count=row["count"], error=row["error"]) if row else None


def _current(latest: Sample | None, now: int) -> int | None:
    if latest and 0 <= now - latest["at"] <= COVERAGE_TOLERANCE:
        return latest["count"]
    return None


def _first(conn: sqlite3.Connection) -> int | None:
    return conn.execute("SELECT MIN(at) FROM samples").fetchone()[0]


def _peak(conn: sqlite3.Connection) -> OnlinePeak | None:
    row = conn.execute(
        "SELECT at, count FROM samples WHERE count IS NOT NULL ORDER BY count DESC, at LIMIT 1"
    ).fetchone()
    return OnlinePeak(at=row["at"], count=row["count"]) if row else None


def _samples(conn: sqlite3.Connection, start: int, end: int) -> collections.abc.Iterator[Sample]:
    for row in conn.execute("SELECT * FROM samples WHERE at BETWEEN ? AND ? ORDER BY at", (start, end)):
        yield Sample(at=row["at"], count=row["count"], error=row["error"])


class PeriodStats(TypedDict):
    first_at: int | None
    last_at: int | None
    total_rows: int
    period_peak: OnlinePeak | None
    failed_samples: int
    gaps: int
    partial: bool


def _period_stats(conn: sqlite3.Connection, start: int, end: int) -> PeriodStats:
    if end < start:
        raise ValueError("The end time must be at or after the start time.")
    stats = conn.execute(
        """
        SELECT MIN(at) AS first_at, MAX(at) AS last_at, COUNT(*) AS total_rows,
               COUNT(*) - COUNT(count) AS failed_samples, COALESCE(SUM(gap > ?), 0) AS gaps
        FROM (
            SELECT at, count, at - LAG(at) OVER (ORDER BY at) AS gap
            FROM samples WHERE at BETWEEN ? AND ?
        )
        """,
        (COVERAGE_TOLERANCE, start, end),
    ).fetchone()
    peak = conn.execute(
        "SELECT at, count FROM samples WHERE at BETWEEN ? AND ? AND count IS NOT NULL ORDER BY count DESC, at LIMIT 1",
        (start, end),
    ).fetchone()
    first, last = stats["first_at"], stats["last_at"]
    partial = (
        first is None
        or last is None
        or first > start + COVERAGE_TOLERANCE
        or last < end - COVERAGE_TOLERANCE
        or bool(stats["failed_samples"] or stats["gaps"])
    )
    return PeriodStats(
        first_at=first,
        last_at=last,
        total_rows=stats["total_rows"],
        period_peak=OnlinePeak(at=peak["at"], count=peak["count"]) if peak else None,
        partial=partial,
        failed_samples=stats["failed_samples"],
        gaps=stats["gaps"],
    )


def report(conn: sqlite3.Connection, start: int, end: int, now: int | None = None) -> OnlineHistory:
    now = int(time.time()) if now is None else now
    latest = _latest(conn)
    stats = _period_stats(conn, start, end)
    return OnlineHistory(
        current=_current(latest, now),
        latest=latest,
        first=_first(conn),
        peak=_peak(conn),
        period_peak=stats["period_peak"],
        partial=stats["partial"],
        failed_samples=stats["failed_samples"],
        gaps=stats["gaps"],
        rows=list(_samples(conn, start, end)),
    )


def online_bounds(
    conn: sqlite3.Connection, period: OnlineRange, start: int | None, end: int | None, now: int
) -> tuple[int, int]:
    if period == "custom":
        if start is None or end is None or end < start:
            raise ValueError("Custom ranges require start and end with start at or before end.")
        return start, end
    if period == "all":
        first = _first(conn)
        return (now if first is None else min(first, now)), now
    return now - ONLINE_DURATIONS[period], now


def _summarize_bucket(bucket: collections.abc.Iterator[Sample]) -> OnlinePoint:
    first = next(bucket)
    low = high = first["count"]
    error = first["error"]
    for sample in bucket:
        count = sample["count"]
        if count is not None:
            low = count if low is None else min(count, low)
            high = count if high is None else max(count, high)
        if error is None:
            error = sample["error"]
    return OnlinePoint(at=first["at"], count=high, min=low, max=high, error=error)


def _online_points(
    rows: collections.abc.Iterator[Sample], stats: PeriodStats, max_points: int
) -> collections.abc.Iterator[OnlinePoint]:
    first, last = stats["first_at"], stats["last_at"]
    if stats["total_rows"] <= max_points or first is None or last is None:
        for row in rows:
            yield OnlinePoint(**row, min=row["count"], max=row["count"])
        return

    span = last - first + 1
    for _, bucket in itertools.groupby(rows, key=lambda row: (row["at"] - first) * max_points // span):
        yield _summarize_bucket(bucket)


def online_report(conn: sqlite3.Connection, start: int, end: int, max_points: int, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    stats = _period_stats(conn, start, end)
    return {
        "start": start,
        "end": end,
        "current": _current(_latest(conn), now),
        "peak": _peak(conn),
        "period_peak": stats["period_peak"],
        "partial": stats["partial"],
        "failed_samples": stats["failed_samples"],
        "gaps": stats["gaps"],
        "total_rows": stats["total_rows"],
        "downsampled": stats["total_rows"] > max_points,
        "points": list(_online_points(_samples(conn, start, end), stats, max_points)),
    }


def _set_collector_lock(lock: BinaryIO, *, acquire: bool) -> None:
    lock.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB if acquire else fcntl.LOCK_UN)


@contextlib.contextmanager
def collector_lock(state: pathlib.Path = STATE) -> collections.abc.Iterator[bool]:
    state.mkdir(parents=True, exist_ok=True)
    with (state / "collector.lock").open("a+b") as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        try:
            _set_collector_lock(lock, acquire=True)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            _set_collector_lock(lock, acquire=False)


def dau_bounds(
    days: int, start: datetime.date | None, end: datetime.date | None, now: int, offset: int
) -> tuple[datetime.date, datetime.date]:
    if start is not None or end is not None:
        if start is None or end is None or end < start:
            raise ValueError("Custom DAU ranges require start_day and end_day with start_day at or before end_day.")
        if (end - start).days >= 366:
            raise ValueError("Date range cannot exceed 366 days")
        return start, end
    today = _local_day(now, offset)
    return today - datetime.timedelta(days=days - 1), today


def _daily_rows(
    conn: sqlite3.Connection, start: datetime.date, end: datetime.date, now: int, offset: int, first_day: str | None
) -> collections.abc.Iterator[DailyRow]:
    first_at = _metadata(conn, "dau_first_at")
    coverage_start = None
    if first_at is not None:
        coverage_start = int(first_at)
    elif first_day is not None:
        coverage_start = _midnight(datetime.date.fromisoformat(first_day), offset)
    aggregates = {
        row["day"]: row
        for row in conn.execute(
            """
            WITH daily AS (
                SELECT date(at + :shift, 'unixepoch') AS day, at, count
                FROM samples WHERE at BETWEEN :start AND :end
            ), ranked AS (
                SELECT *, LAG(at) OVER (PARTITION BY day ORDER BY at) AS previous_at,
                       ROW_NUMBER() OVER (PARTITION BY day ORDER BY count DESC, at) AS rank
                FROM daily
            )
            SELECT day, COUNT(*) AS sample_count, COUNT(*) - COUNT(count) AS failed_samples,
                   MIN(at) AS first_at, MAX(at) AS last_at, MAX(count) AS peak_online,
                   MAX(CASE WHEN rank = 1 AND count IS NOT NULL THEN at END) AS peak_at,
                   MAX(at - previous_at > :tolerance) AS has_gap,
                   COUNT(CASE WHEN count IS NOT NULL AND at >= :coverage_start THEN 1 END) AS dau_samples
            FROM ranked GROUP BY day
            """,
            {
                "shift": offset * 60,
                "start": _midnight(start, offset),
                "end": _midnight(end, offset) + SECONDS_PER_DAY - 1,
                "tolerance": COVERAGE_TOLERANCE,
                "coverage_start": coverage_start,
            },
        )
    }
    counts = dict(
        conn.execute(
            "SELECT day, COUNT(*) FROM daily_active_visitors WHERE day BETWEEN ? AND ? GROUP BY day",
            (start.isoformat(), end.isoformat()),
        )
    )
    for ordinal in range(start.toordinal(), end.toordinal() + 1):
        day = datetime.date.fromordinal(ordinal)
        label = day.isoformat()
        daily = aggregates.get(label)
        midnight = _midnight(day, offset)
        count = counts.get(label)
        if count is None and daily and daily["dau_samples"]:
            count = 0
        partial = (
            count is None
            or daily is None
            or (coverage_start is not None and coverage_start > midnight + COVERAGE_TOLERANCE)
            or daily["first_at"] > midnight + COVERAGE_TOLERANCE
            or daily["last_at"] < min(now, midnight + SECONDS_PER_DAY - 1) - COVERAGE_TOLERANCE
            or bool(daily["failed_samples"] or daily["has_gap"])
        )
        yield DailyRow(
            day=label,
            dau=count,
            peak_online=daily["peak_online"] if daily else None,
            peak_at=daily["peak_at"] if daily else None,
            sample_count=daily["sample_count"] if daily else 0,
            failed_samples=daily["failed_samples"] if daily else 0,
            partial=partial,
        )


def _dau_first_day(conn: sqlite3.Connection) -> str | None:
    return _metadata(conn, "dau_first_day") or conn.execute("SELECT MIN(day) FROM daily_active_visitors").fetchone()[0]


def _peak_dau(conn: sqlite3.Connection, first_day: str | None) -> DailyPeak | None:
    row = conn.execute(
        "SELECT day, COUNT(*) AS dau FROM daily_active_visitors GROUP BY day ORDER BY dau DESC, day LIMIT 1"
    ).fetchone()
    if row:
        return DailyPeak(day=row["day"], dau=row["dau"])
    return DailyPeak(day=first_day, dau=0) if first_day else None


def dau_report(
    conn: sqlite3.Connection, start: datetime.date, end: datetime.date, offset: int, now: int | None = None
) -> DailyHistory:
    now = int(time.time()) if now is None else now
    first_day = _dau_first_day(conn)
    return DailyHistory(
        start_day=start.isoformat(),
        end_day=end.isoformat(),
        tz_offset_minutes=offset,
        dau_first_day=first_day,
        peak_dau=_peak_dau(conn, first_day),
        days=list(_daily_rows(conn, start, end, now, offset, first_day)),
    )


def overview_report(conn: sqlite3.Connection, offset: int, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    latest = _latest(conn)
    current = _current(latest, now)
    today = _local_day(now, offset)
    yesterday = today - datetime.timedelta(days=1)
    first_day = _dau_first_day(conn)
    previous, recent = _daily_rows(conn, yesterday, today, now, offset, first_day)
    today_count, yesterday_count = recent["dau"], previous["dau"]
    delta = today_count - yesterday_count if today_count is not None and yesterday_count is not None else None
    return {
        "current_online": current,
        "latest_sample_at": latest["at"] if latest else None,
        "latest_error": latest["error"] if latest else None,
        "collector_healthy": current is not None,
        "first_sample_at": _first(conn),
        "peak_online": _peak(conn),
        "today_day": recent["day"],
        "today_dau": today_count,
        "today_partial": recent["partial"],
        "yesterday_day": previous["day"],
        "yesterday_dau": yesterday_count,
        "dau_delta": delta,
        "dau_delta_percent": round(delta / yesterday_count * 100, 2) if delta is not None and yesterday_count else None,
        "peak_dau": _peak_dau(conn, first_day),
        "dau_first_day": first_day,
        "dau_tz_offset_minutes": offset,
        "sample_interval_seconds": INTERVAL,
        "active_window_seconds": WINDOW,
    }


def status_report(
    conn: sqlite3.Connection, path: pathlib.Path, offset: int, auto_start: bool, now: int | None = None
) -> dict:
    now = int(time.time()) if now is None else now
    latest = _latest(conn)
    with collector_lock(path.parent) as acquired:
        running = not acquired
    return {
        "collector_running": running,
        "collector_healthy": _current(latest, now) is not None,
        "latest_sample_at": latest["at"] if latest else None,
        "latest_error": latest["error"] if latest else None,
        "history_db_bytes": path.stat().st_size,
        "sample_interval_seconds": INTERVAL,
        "active_window_seconds": WINDOW,
        "dau_tz_offset_minutes": offset,
        "auto_start_collector": auto_start,
    }


def _csv_rows(
    header: collections.abc.Sequence[str], rows: collections.abc.Iterable[collections.abc.Sequence[object]]
) -> collections.abc.Iterator[str]:
    # csv.writer returns the result of its stream's write method.
    class RowBuffer:
        def write(self, row: str) -> str:
            return row

    writer = csv.writer(RowBuffer())
    yield writer.writerow(header)
    for row in rows:
        yield writer.writerow(row)


def online_csv(
    samples: collections.abc.Iterable[Sample], offset: int = DEFAULT_TZ_OFFSET, *, legacy: bool = False
) -> collections.abc.Iterator[str]:
    zone = None if legacy else datetime.timezone(datetime.timedelta(minutes=offset))
    header = (
        ("unix_seconds", "local_time", "active_accounts_1min", "error")
        if legacy
        else ("unix_time", "local_time", "active_accounts", "error")
    )
    return _csv_rows(
        header,
        (
            (
                sample["at"],
                datetime.datetime.fromtimestamp(sample["at"], zone).strftime("%Y-%m-%d %H:%M:%S"),
                sample["count"],
                sample["error"],
            )
            for sample in samples
        ),
    )


def export_online(path: pathlib.Path, start: int, end: int, offset: int) -> collections.abc.Iterator[str]:
    with contextlib.closing(open_history(path, check_same_thread=False)) as conn:
        yield from online_csv(_samples(conn, start, end), offset)


def export_dau(
    path: pathlib.Path, start: datetime.date, end: datetime.date, offset: int, now: int
) -> collections.abc.Iterator[str]:
    with contextlib.closing(open_history(path, check_same_thread=False)) as conn:
        conn.execute("BEGIN")
        rows = _daily_rows(conn, start, end, now, offset, _dau_first_day(conn))
        yield from _csv_rows(
            ("day", "dau", "peak_online", "peak_at", "sample_count", "failed_samples", "partial"),
            (
                (
                    row["day"],
                    row["dau"],
                    row["peak_online"],
                    row["peak_at"],
                    row["sample_count"],
                    row["failed_samples"],
                    str(row["partial"]).lower(),
                )
                for row in rows
            ),
        )


async def collect_periodically(
    path: pathlib.Path,
    sample: collections.abc.Callable[[], Sample],
    stop: asyncio.Event,
    *,
    retry_lock: bool = True,
) -> None:
    while not stop.is_set():
        with collector_lock(path.parent) as acquired:
            if acquired:
                while not stop.is_set():
                    tick = time.monotonic()
                    await asyncio.to_thread(sample)
                    await _wait_for_stop(stop, max(0.1, INTERVAL - (time.monotonic() - tick)))
                return
        if not retry_lock:
            return
        await _wait_for_stop(stop, INTERVAL)


async def _wait_for_stop(stop: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), delay)
    except TimeoutError:
        pass


def collect_forever() -> None:
    offset = _tool_config().get("admin_api", {}).get("dau_tz_offset_minutes", DEFAULT_TZ_OFFSET)
    if type(offset) is not int or not -720 <= offset <= 840:
        raise ValueError("dau_tz_offset_minutes must be an integer between -720 and 840.")
    source = source_database()
    asyncio.run(
        collect_periodically(
            HISTORY, lambda: sample_history(HISTORY, source, offset), asyncio.Event(), retry_lock=False
        )
    )

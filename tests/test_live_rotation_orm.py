"""The daily special-live rotation must read one row per (rotation_group_id, base_date).

Importing the game database modules needs a loadable configuration, e.g.
`NPPS4_CONFIG=config.sample.toml python -m unittest tests.test_live_rotation_orm`.
"""

import pathlib
import tempfile
import types
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

import npps4.system.advanced  # noqa: F401  (imported first to resolve the system.live import cycle)
import npps4.system.live as live
from npps4.db import live as live_db


class SpecialLiveRotationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            "sqlite+aiosqlite:///" + (directory / "live.sqlite3").as_posix()
        )
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            # Same DDL as the client's live.db_: PRIMARY KEY (rotation_group_id, base_date).
            await connection.execute(
                sqlalchemy.text(
                    "CREATE TABLE special_live_rotation_m (rotation_group_id INTEGER NOT NULL, "
                    "live_difficulty_id INTEGER NOT NULL, base_date TEXT NOT NULL, "
                    "PRIMARY KEY (rotation_group_id, base_date))"
                )
            )
            await connection.execute(
                sqlalchemy.text(
                    "INSERT INTO special_live_rotation_m VALUES "
                    "(1, 100, '2020/01/01 0:00:00'), (1, 100, '2020/01/02 0:00:00'), "
                    "(1, 200, '2020/01/03 0:00:00'), (2, 300, '2020/01/01 0:00:00')"
                )
            )
        sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.session = await sessions().__aenter__()
        self.addAsyncCleanup(self.session.close)
        self.context = types.SimpleNamespace(db=types.SimpleNamespace(live=self.session))

    def test_orm_primary_key_matches_table(self) -> None:
        columns = [column.name for column in live_db.SpecialLiveRotation.__table__.primary_key.columns]
        self.assertEqual(sorted(columns), ["base_date", "rotation_group_id"])

    async def test_same_difficulty_on_consecutive_days_is_read_independently(self) -> None:
        modulo = await live.get_special_live_rotation_time_modulo(self.context)  # type: ignore[arg-type]
        self.assertEqual([difficulty for difficulty, _ in modulo[1]], [100, 100, 200])
        days = [day for _, day in modulo[1]]
        self.assertEqual(days[1] - days[0], 1)
        self.assertEqual(days[2] - days[1], 1)

    async def test_every_day_of_the_cycle_resolves_to_its_own_entry(self) -> None:
        modulo = await live.get_special_live_rotation_time_modulo(self.context)  # type: ignore[arg-type]
        first_day = modulo[1][0][1]
        expected = [100, 100, 200, 100, 100, 200]
        for offset, difficulty in enumerate(expected):
            with unittest.mock.patch.object(live.util, "get_days_since_unix", return_value=first_day + offset):
                result = await live.get_special_live_rotation_difficulty_id(self.context)  # type: ignore[arg-type]
            self.assertEqual(result[1], difficulty, offset)
            self.assertEqual(result[2], 300)

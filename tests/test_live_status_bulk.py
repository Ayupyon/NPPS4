import collections.abc
import tempfile
import pathlib
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

import npps4.db.main as main
import npps4.idol.session as session
import npps4.system.advanced
import npps4.system.live as live

from typing import Any


class LiveStatusBulkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            "sqlite+aiosqlite:///" + (directory / "main.sqlite3").as_posix(),
            connect_args={"autocommit": False},
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", self.sessions))
        async with self.engine.begin() as connection:
            await connection.run_sync(main.User.metadata.create_all)
        async with self.sessions.begin() as database:
            first, second = main.User(name="First"), main.User(name="Second")
            database.add_all([first, second])
            await database.flush()
            self.user_id = first.id
            database.add_all(
                [
                    main.NormalLiveUnlock(user_id=first.id, live_track_id=1),
                    main.NormalLiveUnlock(user_id=first.id, live_track_id=2),
                    main.LiveClear(
                        user_id=first.id, live_difficulty_id=10, difficulty=1, hi_score=100, hi_combo_cnt=2, clear_cnt=1
                    ),
                    main.LiveClear(user_id=second.id, live_difficulty_id=11, difficulty=1, hi_score=999, clear_cnt=1),
                    main.LiveClear(
                        user_id=first.id,
                        live_difficulty_id=-200010,
                        difficulty=1,
                        hi_score=300,
                        hi_combo_cnt=3,
                        clear_cnt=2,
                    ),
                ]
            )
        self.context = session.BasicSchoolIdolContext()
        self.player = await self.context.db.main.get(main.User, self.user_id)
        self.addAsyncCleanup(self.context.db.cleanup)
        self.addAsyncCleanup(self.context.db.rollback)
        self.queries: list[str] = []
        sqlalchemy.event.listen(self.engine.sync_engine, "before_cursor_execute", self.record_query)
        self.enterContext(
            unittest.mock.patch.object(live, "get_achieved_goal_id_list", new=unittest.mock.AsyncMock(return_value=[7]))
        )
        self.enterContext(unittest.mock.patch.object(live.marathon, "enabled", return_value=False))

    def record_query(
        self, connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        self.queries.append(statement)

    async def test_bulk_preserves_order_missing_songs_and_user_isolation(self) -> None:
        result = await live._live_clear_status_many(self.context, self.player, [12, 10, 11, 10])
        self.assertEqual([row.live_difficulty_id for row in result], [12, 10, 11, 10])
        self.assertEqual([row.hi_score for row in result], [0, 100, 0, 100])
        self.assertEqual([row.status for row in result], [1, 2, 1, 2])
        self.assertEqual(result[1].achieved_goal_id_list, [7])
        self.assertEqual(len(self.queries), 1)

    async def test_profile_counts_only_target_players_completed_charts(self) -> None:
        pending = main.LiveClear(user_id=self.user_id, live_difficulty_id=12, difficulty=6, clear_cnt=0)
        self.context.db.main.add(pending)
        await self.context.db.main.flush()
        self.assertEqual(await live.get_cleared_live_count(self.context, self.player), {1: 2})

        pending.clear_cnt = 3
        await self.context.db.main.flush()
        self.assertEqual(await live.get_cleared_live_count(self.context, self.player), {1: 2, 6: 1})

    async def test_event_record_remains_separate(self) -> None:
        self.context.set_cache("marathon", "period", ({"id": 2}, {"songs": [{"id": 10}]}))
        with unittest.mock.patch.object(
            live.marathon, "song_for", side_effect=lambda rule, identifier: {} if identifier == 10 else None
        ):
            result = await live._live_clear_status_many(self.context, self.player, [10, 11])
            single = await live.get_live_clear_data(self.context, self.player, 10)
        self.assertEqual(result[0].hi_score, 300)
        self.assertEqual(result[0].clear_cnt, 2)
        self.assertEqual(single.live_difficulty_id, -200010)
        self.assertEqual(result[1].hi_score, 0)

    async def test_training_queries_do_not_grow_per_song(self) -> None:
        async def difficulties(context: session.BasicSchoolIdolContext, track: int) -> list[int]:
            return list(range(track * 1000, (track + 1) * 1000))

        with unittest.mock.patch.object(
            live, "get_training_live_difficulty_id_from_live_track_id", side_effect=difficulties
        ):
            result = await live.get_training_live_status(self.context, self.player)
        self.assertEqual(len(result), 2000)
        self.assertEqual([result[0].live_difficulty_id, result[-1].live_difficulty_id], [1000, 2999])
        self.assertEqual(len(self.queries), 2)

    async def test_no_cross_request_stale_results(self) -> None:
        before = await live._live_clear_status_many(self.context, self.player, [10])
        row = await live.get_live_clear_data(self.context, self.player, 10)
        row.hi_score = 200
        await self.context.db.main.flush()
        after = await live._live_clear_status_many(self.context, self.player, [10])
        self.assertEqual(before[0].hi_score, 100)
        self.assertEqual(after[0].hi_score, 200)

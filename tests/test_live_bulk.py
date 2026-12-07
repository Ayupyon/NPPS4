import pathlib
import tempfile
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

import npps4.db.main as main
import npps4.idol.session as session
import npps4.system.advanced
import npps4.system.album as album
import npps4.system.unit as unit


class LiveBulkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            "sqlite+aiosqlite:///" + (folder / "main.sqlite3").as_posix(), connect_args={"autocommit": False}
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", self.sessions))
        async with self.engine.begin() as conn:
            await conn.run_sync(main.User.metadata.create_all)
        async with self.sessions.begin() as db:
            first, second = main.User(), main.User()
            db.add_all([first, second])
            await db.flush()
            self.player_id = first.id
            a, b, c = (
                main.Unit(
                    user_id=owner,
                    unit_id=identifier,
                    active=True,
                    max_level=80,
                    rank=2,
                    display_rank=2,
                    unit_removable_skill_capacity=8,
                )
                for owner, identifier in [(first.id, 1), (first.id, 2), (second.id, 3)]
            )
            db.add_all([a, b, c])
            await db.flush()
            self.ids = (a.id, b.id, c.id)
            db.add(
                main.Album(user_id=first.id, unit_id=1, rank_max_flag=True, highest_love_per_unit=123, favorite_point=7)
            )

    async def test_order_duplicate_positions_missing_and_owner_filter(self):
        async with session.BasicSchoolIdolContext() as context:
            player = await context.db.main.get_one(main.User, self.player_id)
            a, b, foreign = self.ids
            rows = await unit.get_units(context, player, [b, a, b, foreign, 9999])
            self.assertEqual([row.id if row else None for row in rows], [b, a, b, None, None])
            self.assertIs(rows[0], rows[2])
            rows[0].love = 10
            self.assertEqual((await unit.get_unit(context, b)).love, 10)

    async def test_bond_bulk_preserves_all_fields_and_repeated_card_behavior(self):
        updates = [(1, False, 5), (2, True, 8), (1, True, 5)]
        async with session.BasicSchoolIdolContext() as context:
            player = await context.db.main.get_one(main.User, self.player_id)
            await album.update_live_bond(context, player, updates)
        async with self.sessions() as db:
            rows = {row.unit_id: row for row in (await db.scalars(sqlalchemy.select(main.Album))).all()}
            self.assertEqual(rows[1].favorite_point, 17)
            self.assertEqual(rows[2].favorite_point, 8)
            self.assertTrue(rows[1].rank_max_flag)
            self.assertTrue(rows[1].love_max_flag)
            self.assertTrue(rows[2].love_max_flag)
            self.assertEqual(rows[1].highest_love_per_unit, 123)

    async def test_batch_count_and_rollback(self):
        queries = []

        def record(conn, cursor, statement, parameters, ctx, many):
            queries.append(statement)

        sqlalchemy.event.listen(self.engine.sync_engine, "before_cursor_execute", record)
        with self.assertRaisesRegex(ValueError, "rollback"):
            async with session.BasicSchoolIdolContext() as context:
                player = await context.db.main.get_one(main.User, self.player_id)
                queries.clear()
                await unit.get_units(context, player, list(self.ids) * 3)
                self.assertEqual(sum(s.startswith("SELECT") for s in queries), 1)
                queries.clear()
                await album.update_live_bond(context, player, [(1, True, 5)] * 9)
                self.assertEqual(sum(s.startswith("SELECT") for s in queries), 1)
                raise ValueError("rollback")
        async with self.sessions() as db:
            row = await db.scalar(sqlalchemy.select(main.Album).where(main.Album.unit_id == 1))
            self.assertEqual(row.favorite_point, 7)
            self.assertFalse(row.love_max_flag)

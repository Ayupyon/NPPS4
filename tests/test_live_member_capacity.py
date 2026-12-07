"""Verify song rewards against a temporary account database and the configured unit master."""

import pathlib
import tempfile
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

from npps4 import idol
from npps4.db import main
from npps4.system import effort
from npps4.system import team_duty_rewards
from npps4.system import unit
from npps4.system.medley import engine, gateway, tables


class LiveMemberCapacityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "account.sqlite"
        db = sqlalchemy.ext.asyncio.create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
        self.addAsyncCleanup(db.dispose)
        sessions = sqlalchemy.ext.asyncio.async_sessionmaker(db, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", sessions))
        async with db.begin() as connection:
            await connection.run_sync(main.User.metadata.create_all)
            await connection.run_sync(tables.Base.metadata.create_all)
        async with sessions.begin() as session:
            player = main.User(name="test", unit_max=2)
            session.add(player)
            await session.flush()
            self.uid = player.id

    async def test_medley_receipt_splits_overflow_and_replays_the_same_owned_ids(self):
        data = dict(kind="unit", item_id=1, amount=3)
        async with idol.BasicSchoolIdolContext() as c:
            service = engine.Engine(c.db.main, gateway.NPPSGateway(c), {}, self.uid, 1)
            grant = await service._deliver(1, "s", "drop:s:0", data, "MF", live_drop=True)
            self.assertEqual(grant["destination"], "mixed")
            rows = grant["unit_rewards"]
            self.assertEqual([r["reward_box_flag"] for r in rows], [False, False, True])
            self.assertEqual(len({r["unit_owning_user_id"] for r in rows[:2]}), 2)
            for r in rows[:2]:
                card = await c.db.main.get(main.Unit, r["unit_owning_user_id"])
                self.assertTrue(card.active)
                self.assertEqual(card.user_id, self.uid)
        async with idol.BasicSchoolIdolContext() as c:
            service = engine.Engine(c.db.main, gateway.NPPSGateway(c), {}, self.uid, 2)
            self.assertEqual(await service._deliver(1, "s", "drop:s:0", data, "MF", live_drop=True), grant)
            gift = await c.db.main.get(main.Incentive, grant["incentive_id"])
            self.assertEqual((gift.user_id, gift.item_id, gift.amount), (self.uid, 1, 1))
            self.assertEqual(await c.db.main.scalar(sqlalchemy.select(sqlalchemy.func.count(main.Unit.id))), 2)
            self.assertEqual(await c.db.main.scalar(sqlalchemy.select(sqlalchemy.func.count(main.Incentive.id))), 1)

    async def test_song_box_and_mission_share_last_slot_but_support_stacks(self):
        async with idol.BasicSchoolIdolContext() as c:
            player = await c.db.main.get(main.User, self.uid)
            player.unit_max = 1
            bench = await unit.create_unit(c, player, 1, False)
            await unit.add_unit_by_object(c, player, bench)
            prize = await unit.create_unit_item(c, 1, 3)
            supporter = await unit.create_unit_item(c, 28, 2)
            box = effort.EffortPointInfo(
                before=0, after=1, capacity=1, live_effort_point_box_spec_id=1, rewards=[prize, supporter]
            )
            await effort.grant_box_rewards(c, player, [box], "test", "test")
            self.assertEqual([(r.amount, r.reward_box_flag) for r in box.rewards], [(1, False), (2, True), (2, False)])
            stack = await unit.get_supporter_unit(c, player, 28)
            self.assertEqual(stack.amount, 2)
            player.unit_max = 2
            state = {"awards": {}}
            condition = dict(id="mission:1", items=[dict(type="UNIT", id=2, amount=1)])
            rows = await team_duty_rewards.grant(c, None, self.uid, state, condition, "mission", live_drop=True)
            self.assertFalse(rows[0]["reward_box_flag"])
            self.assertGreater(rows[0]["unit_owning_user_id"], 0)
            self.assertEqual(await unit.count_units(c, player, True), 2)
            self.assertEqual(await unit.count_units(c, player, False), 1)

    async def test_ordinary_and_score_match_drop_sequence(self):
        async with idol.BasicSchoolIdolContext() as c:
            player = await c.db.main.get(main.User, self.uid)
            count = await unit.count_units(c, player, True)
            flags = []
            for card in (1, 2, 1, 28):
                drop = await unit.quick_create_by_unit_add(c, player, card)
                count = await unit.process_quick_add(c, player, drop, current_unit_count=count)
                flags.append(drop.as_item_reward.reward_box_flag)
            self.assertEqual(flags, [False, False, True, False])
            self.assertEqual(count, 2)

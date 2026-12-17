from tests import event_fixtures

"""PT milestone members use real account capacity and transactional reward receipts."""

import copy
import pathlib
import tempfile
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

from npps4 import idol
from npps4.db import main
from npps4.db import team_duty as db
from npps4.system import team_duty_rewards as rewards
from npps4.system import unit
from tests import test_team_duty as fixtures


class PointMemberTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "account.sqlite3"
        engine = sqlalchemy.ext.asyncio.create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
        self.addAsyncCleanup(engine.dispose)
        sessions = sqlalchemy.ext.asyncio.async_sessionmaker(engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", sessions))
        async with engine.begin() as connection:
            await connection.run_sync(main.User.metadata.create_all)
            await connection.run_sync(db.metadata.create_all)
        async with sessions.begin() as session:
            player = main.User(name="pt reward check", unit_max=2)
            session.add(player)
            await session.flush()
            self.uid = player.id
        self.policy = fixtures.policy()
        self.config = copy.deepcopy(event_fixtures.duty_rewards())
        self.enterContext(unittest.mock.patch.object(rewards, "reward_config", return_value=self.config))

    async def gifts(self, c):
        return list(
            await c.db.main.scalars(
                sqlalchemy.select(main.Incentive).where(main.Incentive.user_id == self.uid).order_by(main.Incentive.id)
            )
        )

    async def test_current_event_sr_enters_members_despite_full_warehouse(self):
        milestone = next(row for row in self.config["point_rewards"] if row["points"] == 12500)
        self.config["point_rewards"] = [milestone]
        self.assertEqual(milestone["items"][0]["id"], 1268)
        async with idol.BasicSchoolIdolContext() as c:
            player = await c.db.main.get(main.User, self.uid)
            for _ in range(3):
                await unit.add_unit_simple(c, player, 1, active=False)
            self.assertEqual(await rewards.point_awards(c, self.policy, self.uid, 12499), [])
            rows = await rewards.point_awards(c, self.policy, self.uid, 12500)
            self.assertEqual(len(rows), 1)
            self.assertFalse(rows[0]["reward_box_flag"])
            self.assertEqual(rows[0]["required_event_point"], 12500)
            card = await c.db.main.get(main.Unit, rows[0]["unit_owning_user_id"])
            self.assertEqual((card.unit_id, card.user_id, card.active), (1268, self.uid, True))
            self.assertEqual(await unit.count_units(c, player, True), 1)
            self.assertEqual(await unit.count_units(c, player, False), 3)
            self.assertEqual(await self.gifts(c), [])

    async def test_lowered_threshold_keeps_old_receipts_and_grants_only_newly_eligible_sr(self):
        self.config["point_rewards"] = [
            row for row in self.config["point_rewards"] if row["id"] in ("pt:25000", "pt:60000")
        ]
        old_receipt = dict(at=1, items=[dict(item_id=1268, amount=1, required_event_point=25000)])
        async with idol.BasicSchoolIdolContext() as c:
            await rewards.save_ledger(c, self.policy, self.uid, {"awards": {"pt:25000": old_receipt}})
        async with idol.BasicSchoolIdolContext() as c:
            rows = await rewards.point_awards(c, self.policy, self.uid, 30000)
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["unit_id"], rows[0]["required_event_point"]), (1268, 30000))
            state = await rewards.ledger(c, self.policy, self.uid)
            self.assertEqual(state["awards"]["pt:25000"], old_receipt)
            self.assertEqual(state["awards"]["pt:60000"]["items"], rows)
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual(await rewards.point_awards(c, self.policy, self.uid, 60000), [])
            player = await c.db.main.get(main.User, self.uid)
            self.assertEqual(await unit.count_units(c, player, True), 1)

    async def test_multiple_milestones_fill_last_slot_and_retry_does_not_duplicate(self):
        self.config["point_rewards"] = [
            dict(id="pt:20", points=20, items=[dict(type="UNIT", id=1, amount=2)]),
            dict(id="pt:50", points=50, items=[dict(type="UNIT", id=2, amount=1)]),
        ]
        async with idol.BasicSchoolIdolContext() as c:
            player = await c.db.main.get(main.User, self.uid)
            await unit.add_unit_simple(c, player, 1, active=True)
            rows = await rewards.point_awards(c, self.policy, self.uid, 50)
            self.assertEqual([r["reward_box_flag"] for r in rows], [False, True, True])
            self.assertEqual([r["required_event_point"] for r in rows], [20, 20, 50])
            self.assertEqual([r["amount"] for r in rows], [1, 1, 1])
            self.assertGreater(rows[0]["unit_owning_user_id"], 0)
            self.assertEqual(await unit.count_units(c, player, True), 2)
            gifts = await self.gifts(c)
            self.assertEqual([(g.item_id, g.amount) for g in gifts], [(1, 1), (2, 1)])
            state = await rewards.ledger(c, self.policy, self.uid)
            self.assertEqual(state["awards"]["pt:20"]["items"], rows[:2])
            self.assertEqual(state["awards"]["pt:50"]["items"], rows[2:])
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual(await rewards.point_awards(c, self.policy, self.uid, 50), [])
            player = await c.db.main.get(main.User, self.uid)
            self.assertEqual(await unit.count_units(c, player, True), 2)
            self.assertEqual(len(await self.gifts(c)), 2)

    async def test_support_members_stack_with_full_roster_and_currency_keeps_gift_policy(self):
        self.config["point_rewards"] = [
            dict(id="pt:20", points=20, items=[dict(type="UNIT", id=28, amount=2)]),
            dict(id="pt:50", points=50, items=[dict(type="LOVECA", id=4, amount=1)]),
        ]
        async with idol.BasicSchoolIdolContext() as c:
            player = await c.db.main.get(main.User, self.uid)
            for _ in range(2):
                await unit.add_unit_simple(c, player, 1, active=True)
            rows = await rewards.point_awards(c, self.policy, self.uid, 50)
            self.assertEqual([r["reward_box_flag"] for r in rows], [False, True])
            self.assertEqual([r["required_event_point"] for r in rows], [20, 50])
            self.assertEqual((await unit.get_supporter_unit(c, player, 28)).amount, 2)
            self.assertEqual(await unit.count_units(c, player, True), 2)
            self.assertEqual([(g.item_id, g.amount) for g in await self.gifts(c)], [(4, 1)])

    async def test_direct_members_and_overflow_rollback_together_with_receipt(self):
        self.config["point_rewards"] = [dict(id="pt:20", points=20, items=[dict(type="UNIT", id=1, amount=3)])]
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            async with idol.BasicSchoolIdolContext() as c:
                rows = await rewards.point_awards(c, self.policy, self.uid, 20)
                self.assertEqual([r["reward_box_flag"] for r in rows], [False, False, True])
                raise RuntimeError("rollback")
        async with idol.BasicSchoolIdolContext() as c:
            player = await c.db.main.get(main.User, self.uid)
            self.assertEqual(await unit.count_units(c, player, True), 0)
            self.assertEqual(await self.gifts(c), [])
            self.assertEqual((await rewards.ledger(c, self.policy, self.uid))["awards"], {})
            rows = await rewards.point_awards(c, self.policy, self.uid, 20)
            self.assertEqual([r["reward_box_flag"] for r in rows], [False, False, True])

    async def test_non_live_member_grants_keep_gift_policy(self):
        async with idol.BasicSchoolIdolContext() as c:
            rows = await rewards.grant(
                c,
                self.policy,
                self.uid,
                {"awards": {}},
                dict(id="point:1", items=[dict(type="UNIT", id=1267, amount=1)]),
                "ranking",
            )
            self.assertTrue(rows[0]["reward_box_flag"])
            player = await c.db.main.get(main.User, self.uid)
            self.assertEqual(await unit.count_units(c, player, True), 0)
            self.assertEqual(len(await self.gifts(c)), 1)

from tests import event_fixtures

"""Reward receipts and shared-goal eligibility against transactional SQLite tables."""

import copy
import json
import pathlib
import tempfile
import types
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

from npps4 import idol
from npps4 import util
from npps4.db import main
from npps4.db import team_duty as db
from npps4.system import team_duty as duty
from npps4.system import team_duty_rewards as rewards
from tests import test_team_duty as fixtures


class RewardsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            f"sqlite+aiosqlite:///{pathlib.Path(directory) / 'rewards.sqlite3'}", connect_args={"autocommit": False}
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", self.sessions))
        self.policy = fixtures.policy()
        self.now = self.policy.start + 20
        self.enterContext(unittest.mock.patch.object(util, "time", lambda: self.now))
        self.config = copy.deepcopy(event_fixtures.duty_rewards())
        self.config["common_goal_mode"] = "per_stage"
        self.config["point_rewards"] = [
            dict(id="pt:20", points=20, items=[dict(type="LOVECA", id=4, amount=1)]),
            dict(id="pt:50", points=50, items=[dict(type="ITEM", id=8, amount=4)]),
        ]
        self.config["point_rank_rewards"] = [
            dict(id="point:1", **{"from": 1, "to": 1}, items=[dict(type="ITEM", id=8, amount=11)])
        ]
        self.config["score_rank_rewards"] = [
            dict(id="score:1", **{"from": 1, "to": 1}, items=[dict(type="LOVECA", id=4, amount=2)])
        ]
        self.config["common_goals"] = [
            dict(
                id=1,
                goals=[
                    dict(id="goal:1:1", value=10, items=[dict(type="LOVECA", id=4, amount=1)]),
                    dict(id="goal:1:2", value=20, items=[dict(type="ITEM", id=8, amount=1)]),
                ],
            ),
            dict(id=2, goals=[dict(id="goal:2:1", value=30, items=[dict(type="LOVECA", id=4, amount=3)])]),
        ]
        self.enterContext(unittest.mock.patch.object(rewards, "reward_config", return_value=self.config))
        async with self.engine.begin() as c:
            await c.run_sync(db.metadata.create_all)
            await c.run_sync(main.User.__table__.create)
            await c.run_sync(main.Incentive.__table__.create)
        async with self.sessions.begin() as s:
            s.add_all([main.User(name=f"test{i}") for i in range(3)])

    async def count(self):
        async with self.sessions() as s:
            return (
                await s.execute(sqlalchemy.select(sqlalchemy.func.count()).select_from(main.Incentive))
            ).scalar_one()

    async def test_room_ranks_match_point_board_after_progress_changes(self):
        async with self.sessions.begin() as session:
            await session.execute(
                db.progress.insert(),
                [
                    dict(instance=self.policy.instance, user_id=1, points=7515, best_score=999999, played=1),
                    dict(instance=self.policy.instance, user_id=2, points=8000, best_score=1, played=1),
                    dict(instance=self.policy.instance, user_id=3, points=0, best_score=0, played=0),
                ],
            )
        seats = [dict(user_id=uid, position=pos, deck=None) for pos, uid in enumerate((1, 2, 3, None), 1)]
        engine = types.SimpleNamespace(_seats=unittest.mock.AsyncMock(return_value=seats))

        async def profile(context, room_id, user_id, kind):
            return dict(user_info=dict(user_id=user_id), setting_award_id=1, is_npc=False)

        with (
            unittest.mock.patch.object(duty, "policy", return_value=self.policy),
            unittest.mock.patch.object(
                duty, "configuration", return_value=event_fixtures.published_duty().options | {"rewards_enabled": True}
            ),
            unittest.mock.patch.object(duty, "get_payload", side_effect=profile),
        ):
            async with idol.BasicSchoolIdolContext() as context:
                rows = await duty.players(context, engine, dict(room_id=1, result=None))
                self.assertEqual([r["event_status"]["event_rank"] for r in rows[:3]], [2, 1, 0])
                self.assertEqual(rows[0]["event_status"]["total_event_point"], 7515)
                self.assertNotIn("event_status", rows[3])
                for row in rows[:3]:
                    self.assertEqual(
                        row["event_status"]["event_rank"],
                        await rewards.rank_of(context, self.policy, row["user_info"]["user_id"]),
                    )
                # Same-transaction progress changes must already be visible to the result response.
                await context.db.main.execute(
                    db.progress.update().where(db.progress.c.user_id == 1).values(points=9000)
                )
                changed = await duty.players(context, engine, dict(room_id=1, result=None))
                self.assertEqual([r["event_status"]["event_rank"] for r in changed[:3]], [1, 2, 0])
                await context.db.main.execute(
                    db.progress.update().where(db.progress.c.user_id == 2).values(points=9000)
                )
                tied = await duty.players(context, engine, dict(room_id=1, result=None))
                self.assertEqual([r["event_status"]["event_rank"] for r in tied[:3]], [1, 2, 0])
            with unittest.mock.patch.dict(duty.configuration(), rewards_enabled=False):
                async with idol.BasicSchoolIdolContext() as context:
                    rows = await duty.players(context, engine, dict(room_id=1, result=None))
                    self.assertEqual([r["event_status"]["event_rank"] for r in rows[:3]], [0, 0, 0])
        self.assertEqual(await self.count(), 0)

    async def room(self, ident, players, state="settled"):
        async with self.sessions.begin() as s:
            await s.execute(
                db.room.insert().values(
                    id=ident,
                    instance=self.policy.instance,
                    host_id=1,
                    difficulty=1,
                    private=False,
                    state=state,
                    created_at=self.now,
                    deadline=self.now,
                    snapshot="{}",
                    result=(
                        json.dumps(
                            dict(
                                settled_at=self.now + ident,
                                players=[
                                    dict(user_id=uid, paid=paid, result=dict(score=score, failed=failed))
                                    for uid, score, paid, failed in players
                                ],
                            )
                        )
                        if state == "settled"
                        else None
                    ),
                )
            )

    async def test_thresholds_retries_and_atomic_rollback(self):
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual(await rewards.point_awards(c, self.policy, 1, 19), [])
            self.assertEqual(len(await rewards.point_awards(c, self.policy, 1, 20)), 1)
            self.assertEqual(await rewards.point_awards(c, self.policy, 1, 20), [])
        self.assertEqual(await self.count(), 1)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            async with idol.BasicSchoolIdolContext() as c:
                self.assertEqual(len(await rewards.point_awards(c, self.policy, 1, 50)), 1)
                raise RuntimeError("rollback")
        self.assertEqual(await self.count(), 1)
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual(len(await rewards.point_awards(c, self.policy, 1, 50)), 1)
        self.assertEqual(await self.count(), 2)

    async def test_goal_order_participation_failure_npcs_and_stage_transition(self):
        await self.room(
            1, [(1, 20, True, False), (2, 100, True, True), (3, 100, False, False), (None, 999, False, False)]
        )
        async with idol.BasicSchoolIdolContext() as c:
            out = await rewards.common_mission(c, self.policy, 1)
            self.assertEqual(out["all_user_mission_total"], 20)
            self.assertEqual([m["all_user_mission_id"] for m in out["all_user_mission_list"]], [2, 1])
            self.assertFalse(out["all_user_mission_list"][0]["has_played"])
            self.assertEqual([g["goal_value"] for g in out["all_user_mission_list"][1]["goal_list"]], [20, 10])
            for uid in (2, 3):
                await rewards.common_mission(c, self.policy, uid)
                self.assertEqual((await rewards.ledger(c, self.policy, uid))["awards"], {})
            shown = await rewards.common_mission(c, self.policy, 1, acknowledge=True)
            self.assertTrue(shown["all_user_mission_list"][1]["now_achieved"])
            shown = await rewards.common_mission(c, self.policy, 1, acknowledge=True)
            self.assertFalse(shown["all_user_mission_list"][1]["now_achieved"])
        self.assertEqual(await self.count(), 2)
        await self.room(2, [(2, 35, True, False)])
        async with idol.BasicSchoolIdolContext() as c:
            await rewards.common_mission(c, self.policy, 1)
            await rewards.common_mission(c, self.policy, 2)
            self.assertEqual(set((await rewards.ledger(c, self.policy, 2))["awards"]), {"goal:2:1"})
        self.assertEqual(await self.count(), 3)

    async def test_finalization_waits_for_rooms_and_freezes_once(self):
        async with self.sessions.begin() as s:
            await s.execute(
                db.progress.insert(),
                [
                    dict(instance=self.policy.instance, user_id=i, points=100 - i, best_score=i * 100, played=1)
                    for i in (1, 2)
                ],
            )
        await self.room(1, [], "playing")
        self.now = self.policy.end + self.policy.finish_grace
        async with idol.BasicSchoolIdolContext() as c:
            await rewards.finalize(c, self.policy)
        self.assertEqual(await self.count(), 0)
        async with self.sessions.begin() as s:
            await s.execute(db.room.update().values(state="cancelled"))
        async with idol.BasicSchoolIdolContext() as c:
            await rewards.finalize(c, self.policy)
            await rewards.finalize(c, self.policy)
            self.assertIn("point:1", (await rewards.ledger(c, self.policy, 1))["awards"])
            self.assertIn("score:1", (await rewards.ledger(c, self.policy, 2))["awards"])
        self.assertEqual(await self.count(), 2)
        async with self.sessions.begin() as s:
            await s.execute(db.progress.update().where(db.progress.c.user_id == 2).values(points=999))
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual((await rewards.rank_rows(c, self.policy, "point"))[0]["user_id"], 1)

from tests import event_fixtures

"""Cumulative shared goals, native wire values, eligibility and durable receipts."""

import copy
import unittest

from npps4 import idol
from npps4.system import team_duty_rewards as rewards
from tests import test_team_duty_rewards as fixture

CONFIG = copy.deepcopy(event_fixtures.duty_rewards())
NATIVE_CASES = []


class CumulativeGoalsTest(unittest.IsolatedAsyncioTestCase):
    room = fixture.RewardsTest.room
    count = fixture.RewardsTest.count

    async def asyncSetUp(self):
        await fixture.RewardsTest.asyncSetUp(self)
        self.config["common_goal_mode"] = "cumulative"
        self.config["common_goals"] = copy.deepcopy(CONFIG["common_goals"])

    async def test_all_ten_boundaries_and_no_duplicate_awards(self):
        self.assertEqual(CONFIG["common_goal_mode"], "cumulative")
        self.assertEqual(len(self.config["common_goals"]), 10)
        for i, stage in enumerate(self.config["common_goals"], 1):
            target = i * 100_000_000
            self.assertEqual(
                [g["value"] for g in stage["goals"]],
                [(i - 1) * 100_000_000 + j * 20_000_000 for j in range(1, 6)],
            )
            await self.room(
                i * 2 - 1,
                [(1, 99_999_999, True, False), (2, 99_999_999_999, True, True), (None, 99_999_999_999, True, False)],
            )
            async with idol.BasicSchoolIdolContext() as c:
                before = await rewards.common_mission(c, self.policy, 1)
                mission = before["all_user_mission"]
                self.assertEqual(mission["all_user_mission_id"], i)
                self.assertEqual((mission["goal_value"], mission["current_value"]), (target, target - 1))
                self.assertEqual([g["achieved"] for g in mission["goal_list"]], [False, True, True, True, True])
                self.assertEqual(len((await rewards.ledger(c, self.policy, 1))["awards"]), i * 5 - 1)
                await rewards.common_mission(c, self.policy, 2)
                self.assertEqual((await rewards.ledger(c, self.policy, 2))["awards"], {})
            await self.room(i * 2, [(1, 1, True, False)])
            async with idol.BasicSchoolIdolContext() as c:
                after = await rewards.common_mission(c, self.policy, 1, acknowledge=True)
                current = after["all_user_mission"]
                self.assertEqual(current["all_user_mission_id"], min(i + 1, 10))
                self.assertEqual(current["current_value"], target)
                if i < 10:
                    self.assertFalse(current["has_played"])
                    self.assertFalse(any(g["achieved"] for g in current["goal_list"]))
                completed = next(m for m in after["all_user_mission_list"] if m["all_user_mission_id"] == i)
                self.assertTrue(completed["achieved"])
                self.assertTrue(all(g["achieved"] for g in completed["goal_list"]))
                repeat = await rewards.common_mission(c, self.policy, 1, acknowledge=True)
                self.assertFalse(any(m["now_achieved"] for m in repeat["all_user_mission_list"]))
                NATIVE_CASES.append(dict(stage=i, target=target, before=mission, after=completed))
            self.assertEqual(await self.count(), i * 5)
        self.assertEqual(after["all_user_mission_total"], 1_000_000_000)

    async def test_crossing_multiple_stages_keeps_overflow_and_stage_participants(self):
        await self.room(1, [(1, 100_000_000, True, False)])
        await self.room(2, [(2, 201_000_000, True, False), (3, 999_999_999, False, False)])
        async with idol.BasicSchoolIdolContext() as c:
            state = await rewards.common_state(c, self.policy)
            self.assertEqual(state["total"], 301_000_000)
            self.assertEqual(state["current"], 3)
            self.assertEqual(
                [s["value"] for s in state["stages"][:4]], [100_000_000, 200_000_000, 300_000_000, 301_000_000]
            )
            self.assertEqual([s["participants"] for s in state["stages"][:4]], [{1}, {2}, {2}, {2}])
            for uid in (1, 2, 3):
                await rewards.common_mission(c, self.policy, uid)
            self.assertEqual(len((await rewards.ledger(c, self.policy, 1))["awards"]), 5)
            self.assertEqual(len((await rewards.ledger(c, self.policy, 2))["awards"]), 10)
            self.assertEqual((await rewards.ledger(c, self.policy, 3))["awards"], {})

    async def test_screenshot_history_migrates_without_reset_or_regrant(self):
        # Original per-stage calculation yields stage 3 with only 13,151,705.
        for i, value in enumerate((101_000_000, 204_612_066, 13_151_705), 1):
            await self.room(i, [(1, value, True, False)])
        self.config["common_goal_mode"] = "per_stage"
        for i, stage in enumerate(self.config["common_goals"], 1):
            for j, goal in enumerate(stage["goals"], 1):
                goal["value"] = i * 100_000_000 * j // 5
        async with idol.BasicSchoolIdolContext() as c:
            old = await rewards.common_mission(c, self.policy, 1, acknowledge=True)
            self.assertEqual(old["all_user_mission"]["current_value"], 13_151_705)
            old_awards = copy.deepcopy((await rewards.ledger(c, self.policy, 1))["awards"])
        self.assertEqual(await self.count(), 10)
        self.config["common_goal_mode"] = "cumulative"
        self.config["common_goals"] = copy.deepcopy(CONFIG["common_goals"])
        async with idol.BasicSchoolIdolContext() as c:
            new = await rewards.common_mission(c, self.policy, 1)
            mission = new["all_user_mission"]
            self.assertEqual(new["all_user_mission_total"], 318_763_771)
            self.assertEqual(mission["all_user_mission_id"], 4)
            self.assertEqual(mission["current_value"], 318_763_771)
            self.assertEqual(
                [g["goal_value"] for g in mission["goal_list"]],
                [400_000_000, 380_000_000, 360_000_000, 340_000_000, 320_000_000],
            )
            self.assertFalse(any(g["achieved"] for g in mission["goal_list"]))
            new_awards = (await rewards.ledger(c, self.policy, 1))["awards"]
            self.assertEqual({k: new_awards[k] for k in old_awards}, old_awards)
            await rewards.common_mission(c, self.policy, 1, acknowledge=True)
            repeated = await rewards.common_mission(c, self.policy, 1, acknowledge=True)
            self.assertFalse(any(m["now_achieved"] for m in repeated["all_user_mission_list"]))
            NATIVE_CASES.append(dict(stage=4, target=400_000_000, before=mission))
        self.assertEqual(await self.count(), 15)

    async def test_partial_reward_boundary_and_transaction_rollback(self):
        await self.room(1, [(1, 319_999_999, True, False)])
        async with idol.BasicSchoolIdolContext() as c:
            await rewards.common_mission(c, self.policy, 1)
        self.assertEqual(await self.count(), 15)
        await self.room(2, [(1, 1, True, False)])
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            async with idol.BasicSchoolIdolContext() as c:
                out = await rewards.common_mission(c, self.policy, 1)
                self.assertTrue(out["all_user_mission"]["goal_list"][-1]["achieved"])
                raise RuntimeError("rollback")
        self.assertEqual(await self.count(), 15)
        async with idol.BasicSchoolIdolContext() as c:
            await rewards.common_mission(c, self.policy, 1)
            await rewards.common_mission(c, self.policy, 1)
        self.assertEqual(await self.count(), 16)

    async def test_final_stage_and_later_scores_do_not_create_stage_eleven(self):
        await self.room(1, [(1, 1_000_000_001, True, False)])
        await self.room(2, [(2, 200_000_000, True, False)])
        async with idol.BasicSchoolIdolContext() as c:
            out = await rewards.common_mission(c, self.policy, 1)
            self.assertEqual(out["all_user_mission_total"], 1_200_000_001)
            self.assertEqual(len(out["all_user_mission_list"]), 10)
            self.assertEqual(out["all_user_mission"]["current_value"], 1_000_000_000)
            self.assertTrue(all(m["achieved"] for m in out["all_user_mission_list"]))
            await rewards.common_mission(c, self.policy, 2)
            self.assertEqual((await rewards.ledger(c, self.policy, 2))["awards"], {})
        self.assertEqual(await self.count(), 50)

    async def test_empty_zero_score_and_unsettled_rooms(self):
        await self.room(1, [], "playing")
        async with idol.BasicSchoolIdolContext() as c:
            out = await rewards.common_mission(c, self.policy, 1)
            self.assertEqual(out["all_user_mission_total"], 0)
            self.assertFalse(out["all_user_mission"]["has_played"])
        await self.room(2, [(1, 0, True, False)])
        async with idol.BasicSchoolIdolContext() as c:
            out = await rewards.common_mission(c, self.policy, 1)
            self.assertEqual(out["all_user_mission"]["current_value"], 0)
            self.assertTrue(out["all_user_mission"]["has_played"])
        self.assertEqual(await self.count(), 0)

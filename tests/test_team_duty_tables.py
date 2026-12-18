import copy
import decimal
import itertools
import json
import pathlib
import unittest
import unittest.mock

from npps4 import idol
from npps4.db import main
from npps4.system import team_duty_drops as drops
from npps4.system import team_duty_rewards as rewards
from npps4.system import team_duty_rules as rules
from tests import test_team_duty as fixtures
from tests import test_team_duty_rewards as reward_fixtures


def table_policy():
    old = fixtures.policy().model_dump(mode="json")
    old.update(point_formula="tables-v1", mission_drop_table="eis-20201014-v1", contribution_rates=[108, 105, 102, 100])
    for song in old["songs"]:
        song.update(base_points=390, score_thresholds=[100, 200, 300, 400], combo_thresholds=[2, 5, 8, 10])
    return rules.Rules.model_validate_json(json.dumps(old))


class TableTest(unittest.TestCase):
    def test_all_ranks_factors_and_single_rounding(self):
        p = table_policy()
        song = p.songs[0]
        for score_i, combo_i, rank, rate, factor in itertools.product(
            range(5), range(5), range(1, 5), [100, 105, 110, 115, 125, 135, 145], range(1, 5)
        ):
            result = dict(score=[0, 100, 200, 300, 400][score_i], max_combo=[0, 2, 5, 8, 10][combo_i], failed=False)
            score = [100, 105, 110, 115, 120][score_i]
            combo = [100, 102, 104, 106, 108][combo_i]
            expected = 390 * factor * score * combo * [108, 105, 102, 100][rank - 1] * rate // 100**4
            self.assertEqual(rules.point_breakdown(p, song, result, factor, rank, rate)["points"], expected)
        for key, thresholds in [("score", song.score_thresholds), ("max_combo", song.combo_thresholds)]:
            for value in thresholds:
                before = dict(score=0, max_combo=0, failed=False)
                before[key] = value - 1
                after = before | {key: value}
                self.assertGreater(
                    rules.point_breakdown(p, song, after, 4, 1, 145)["points"],
                    rules.point_breakdown(p, song, before, 4, 1, 145)["points"],
                )
        for factor in range(1, 5):
            result = fixtures.submission(failed=True).model_dump()
            breakdown = rules.point_breakdown(p, song, result, factor, 1, 145)
            self.assertEqual(breakdown["points"], p.failure_points * factor)
            self.assertEqual([breakdown[k] for k in ("score", "combo", "team", "mission")], [100] * 4)

    def test_every_category_interval_and_published_rounding(self):
        for difficulty, rows in drops.TABLE["rows"].items():
            for grade, row in rows.items():
                self.assertEqual(sum(row["weights"]), 1000000)
                start = 0
                for category, weight, shown in zip(drops.TABLE["categories"], row["weights"], row["display_percent"]):
                    self.assertGreater(weight, 0)
                    self.assertEqual(f"{decimal.Decimal(weight)/10000:.2f}", shown)
                    self.assertEqual(drops.select_category(int(difficulty), grade, start), category)
                    self.assertEqual(drops.select_category(int(difficulty), grade, start + weight - 1), category)
                    start += weight
        self.assertIsNone(drops.draw(6, "D", "eis-20201014-v1"))
        self.assertIsNone(drops.draw(6, "SSS", "none"))


class DropTransactionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reward_fixtures.RewardsTest.asyncSetUp(self)
        async with self.engine.begin() as connection:
            await connection.run_sync(main.User.metadata.create_all)

    count = reward_fixtures.RewardsTest.count

    async def test_all_categories_delivery_retry_and_rollback(self):
        view = dict(
            receipt=dict(paid=True, result=dict(failed=False), mission_drop_table="eis-20201014-v1"),
            song=dict(difficulty=6),
            result=dict(grade="SSS"),
        )
        expected_gifts = 0
        start = 0
        for i, weight in enumerate(drops.TABLE["rows"]["6"]["SSS"]["weights"]):
            with unittest.mock.patch.object(drops.secrets, "randbelow", return_value=start) as roll:
                async with idol.BasicSchoolIdolContext() as c:
                    first = await rewards.mission_award(c, self.policy, 1, i + 1, view)
                    self.assertEqual(len(first), 1)
                    boxed = drops.TABLE["categories"][i] not in drops.TABLE["pools"]
                    self.assertEqual(first[0]["reward_box_flag"], boxed)
                    expected_gifts += int(boxed)
                async with idol.BasicSchoolIdolContext() as c:
                    self.assertEqual(first, await rewards.mission_award(c, self.policy, 1, i + 1, view))
                self.assertEqual(roll.call_count, 1)
                self.assertEqual(await self.count(), expected_gifts)
            start += weight
        self.enterContext(unittest.mock.patch.object(drops.secrets, "randbelow", return_value=start - 1))
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            async with idol.BasicSchoolIdolContext() as c:
                await rewards.mission_award(c, self.policy, 1, 100, view)
                raise RuntimeError("rollback")
        self.assertEqual(await self.count(), expected_gifts)
        async with idol.BasicSchoolIdolContext() as c:
            await rewards.mission_award(c, self.policy, 1, 100, view)
        self.assertEqual(await self.count(), expected_gifts + 1)
        for paid, failed, grade in [(False, False, "SSS"), (True, True, "SSS"), (True, False, "D")]:
            case = copy.deepcopy(view)
            case["receipt"].update(paid=paid, result=dict(failed=failed))
            case["result"]["grade"] = grade
            async with idol.BasicSchoolIdolContext() as c:
                self.assertEqual(await rewards.mission_award(c, self.policy, 1, 200, case), [])
        self.assertEqual(await self.count(), expected_gifts + 1)


class FrozenFormulaTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.RoomTest.asyncSetUp
    invoke = fixtures.RoomTest.invoke
    enter = fixtures.RoomTest.enter
    solo = fixtures.RoomTest.solo
    charge = fixtures.RoomTest.charge

    async def test_table_receipt_retry_and_legacy_snapshot(self):
        self.rule = table_policy()
        rid, _ = await self.solo(factor=4)
        await self.invoke("start", rid, 1, 1130, self.charge)
        result = await self.invoke("submit", rid, 1, fixtures.submission(400), 1230)
        receipt = result["receipt"]
        self.assertEqual(receipt["point_breakdown"]["points"], receipt["points"])
        self.assertEqual(receipt["point_breakdown"]["score"], 120)
        self.assertEqual(receipt["point_breakdown"]["combo"], 108)
        self.assertEqual(result, await self.invoke("submit", rid, 1, fixtures.submission(400), 1231))


def setUpModule():
    from tests import event_fixtures

    event_fixtures.install_resources()

from tests import event_fixtures

"""Featured event cards must not be displaced by support-unit rewards."""

import copy
import unittest
import unittest.mock

from npps4.system import team_duty_rewards as rewards


class RewardPreviewTest(unittest.IsolatedAsyncioTestCase):
    async def test_first_round_features_only_original_sr_rows(self):
        source = event_fixtures.duty_rewards()
        self.enterContext(unittest.mock.patch.object(rewards, "reward_config", return_value=source))
        before = copy.deepcopy(source)

        async def items(context, definitions):
            # Reproduce the shared helper's all-unit display default. The
            # cooperative preview must override it without changing the items.
            return [
                dict(
                    add_type=1001 if item["type"] == "UNIT" else 1000,
                    item_id=item["id"],
                    amount=item["amount"],
                    image_display_flag=int(item["type"] == "UNIT"),
                )
                for item in definitions
            ]

        with unittest.mock.patch.object(rewards.marathon, "preview_items", side_effect=items):
            result = await rewards.preview(None)
        self.assertEqual(source, before)
        self.assertEqual([len(result[key]) for key in result], [57, 7, 9])
        self.assertEqual(
            [
                (row["point_count"], item["item_id"])
                for row in result["event_point"]
                for item in row["reward_list"]
                if item["image_display_flag"]
            ],
            [(12500, 1268)],
        )
        self.assertEqual(
            [
                (row["rank_from"], item["item_id"])
                for row in result["event_ranking"]
                for item in row["reward_list"]
                if item["image_display_flag"]
            ],
            [(1, 1267)],
        )
        self.assertFalse(
            any(item["image_display_flag"] for row in result["live_ranking"] for item in row["reward_list"])
        )
        for group, native in (
            ("point_rewards", "event_point"),
            ("point_rank_rewards", "event_ranking"),
            ("score_rank_rewards", "live_ranking"),
        ):
            for definition, preview in zip(before[group], result[native], strict=True):
                self.assertEqual(
                    [(item["id"], item["amount"]) for item in definition["items"]],
                    [(item["item_id"], item["amount"]) for item in preview["reward_list"]],
                )

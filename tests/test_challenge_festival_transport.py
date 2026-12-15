"""Boundary validation; these checks do not simulate phone rendering."""

import unittest

from npps4.system.challenge_festival import native
from npps4.system.challenge_festival import transport


class TransportTests(unittest.TestCase):
    def test_native_score_names_and_explicit_binding(self):
        request = dict(
            event_id=67,
            cf_operation_id="checkpoint",
            cf_session_id="a" * 32,
            cf_round=2,
            live_difficulty_id=400001,
            score_smile=100,
            score_cute=200,
            score_cool=300,
            max_combo=10,
            perfect_cnt=10,
            great_cnt=0,
            good_cnt=0,
            bad_cnt=0,
            miss_cnt=0,
            last_hp=9,
            skill_count=2,
        )
        _, _, payload = transport.decode("checkpoint", request)
        self.assertEqual(payload["result"]["score"], 600)
        self.assertEqual(payload["result"]["remain_hp"], 9)
        self.assertEqual(payload["round"], 2)
        for missing in ("cf_session_id", "cf_round", "cf_operation_id", "last_hp"):
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                transport.decode("checkpoint", {k: v for k, v in request.items() if k != missing})

    def test_no_coercion_or_unbound_start(self):
        request = dict(
            event_id=67,
            cf_operation_id="start",
            cf_session_id="a" * 32,
            cf_round=1,
            unit_deck_id=1,
            event_challenge_item_ids=[1, 2],
            lp_factor=1,
        )
        self.assertEqual(transport.decode("proceed", request)[2]["arrangement_ids"], [1, 2])
        for change in (dict(event_id=True), dict(lp_factor="1"), dict(cf_session_id="../x")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                transport.decode("proceed", request | change)

    def test_empty_pool_native_shape_and_mission_codes(self):
        self.assertEqual(
            native.accumulated([]),
            dict(
                player_exp=0,
                game_coin=0,
                event_point=0,
                reward_rarity_list=[dict(rarity=i, amount=0) for i in (1, 2, 3)],
            ),
        )
        wire = native.mission(dict(condition="full_hp", effect="lp", value=20, asset_name="test", achieved=True))
        self.assertEqual((wire["type"], wire["param"], wire["bonus_type"], wire["bonus_param"]), (4000, 100, 3050, 20))

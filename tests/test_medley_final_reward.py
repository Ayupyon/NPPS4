import copy
import types
import unittest
from unittest.mock import AsyncMock, patch

from npps4.game import festival


class FinalMedleyRewardTests(unittest.IsolatedAsyncioTestCase):
    def test_final_tier_and_later_songs(self):
        for earned in ([{"required_event_point": 80000, "amount": 3}], []):
            for end in ({}, {"event_point": 0, "rewards": []}):
                original = {"event_info": {"event_reward_info": earned, "next_event_reward_info": end}}
                saved = copy.deepcopy(original)
                wire = festival.settlement_wire(original).root
                self.assertEqual(wire["event_info"], {"event_reward_info": earned, "next_event_reward_info": {}})
                self.assertEqual(original, saved)
                self.assertEqual(festival.settlement_wire(wire).root, wire)

    def test_real_next_reward_and_absent_event_are_preserved(self):
        nxt = {"event_point": 80000, "rewards": [{"add_type": 3001, "amount": 3}]}
        for data in ({"event_info": {"next_event_reward_info": nxt}}, {"state": "aborted"}):
            self.assertEqual(festival.settlement_wire(data).root, data)

    async def test_old_settlement_retry_does_not_issue_rewards_again(self):
        req = festival.Clear(event_id=39, mf_session_id="a" * 32)
        info = {
            "event_reward_info": [{"required_event_point": 80000, "amount": 3, "reward_box_flag": True}],
            "next_event_reward_info": {"event_point": 0, "rewards": []},
        }
        receipt = types.SimpleNamespace(
            request_sha256=festival.engine.config.digest(req.model_dump()),
            response={"state": "settled", "unit_list": [], "event_info": info, "after_pt": 82211},
        )
        db = types.SimpleNamespace(get=AsyncMock(return_value=receipt))
        with patch.object(festival, "service", return_value=types.SimpleNamespace(db=db, user_id=1)):
            for _ in range(2):
                wire = (await festival.settle_native(None, req, abort=False)).root
                self.assertEqual(wire["event_info"]["next_event_reward_info"], {})
                self.assertEqual(wire["event_info"]["event_reward_info"], info["event_reward_info"])
                self.assertEqual(wire["after_pt"], 82211)
        self.assertEqual(db.get.await_count, 2)
        self.assertEqual(info["next_event_reward_info"], {"event_point": 0, "rewards": []})

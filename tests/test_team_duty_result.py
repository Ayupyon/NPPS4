import copy
import types
import unittest
import unittest.mock

from npps4.system import team_duty as duty
from npps4.system import team_duty_protocol as protocol
from tests import event_fixtures
from tests import test_team_duty as fixtures


class ResultContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_zero_rank_repair_preserves_receipt_and_rewards(self):
        cached = dict(
            live_info=[dict(live_difficulty_id=690860)],
            event_team_duty=dict(mission_reward=[]),
            matching_user=[
                dict(user_info=dict(user_id=1), event_status=dict(total_event_point=7515, event_rank=0)),
                dict(user_info=dict(user_id=2), event_status=dict(total_event_point=8000, event_rank=1)),
                dict(user_info=dict(user_id=3), event_status=dict(total_event_point=0, event_rank=0)),
                dict(is_npc=True, npc_info=dict(npc_id=-4)),
            ],
        )
        before = copy.deepcopy(cached)
        with (
            duty.using(event_fixtures.published_duty()),
            unittest.mock.patch.object(
                duty, "configuration", return_value=event_fixtures.published_duty().options | {"rewards_enabled": True}
            ),
            unittest.mock.patch.object(duty, "get_payload", unittest.mock.AsyncMock(return_value=cached)),
            unittest.mock.patch.object(duty, "put_payload", unittest.mock.AsyncMock()) as save,
            unittest.mock.patch.object(duty.sm, "basic_reward", unittest.mock.AsyncMock()) as grant,
            unittest.mock.patch.object(
                duty.rewards, "rank_rows", unittest.mock.AsyncMock(return_value=[dict(user_id=1, rank=2)])
            ),
        ):
            wire = await duty.reward_wire(None, None, 7, 1, {})
            self.assertEqual(wire, await duty.reward_wire(None, None, 7, 1, {}))
            self.assertEqual(wire["matching_user"][0]["event_status"]["event_rank"], 2)
            self.assertEqual(wire["matching_user"][0]["event_status"]["total_event_point"], 7515)
            self.assertEqual(wire["matching_user"][1:], before["matching_user"][1:])
            self.assertEqual(cached, before)
            save.assert_not_awaited()
            grant.assert_not_awaited()

    async def test_history_list_and_detail_gauge_uses_saved_mission_total(self):
        for mission, total in (("score", 12000), ("perfect", 36), ("score", 0)):
            with self.subTest(mission=mission, total=total):
                view = dict(
                    room_id=7,
                    state="settled",
                    song=fixtures.policy().songs[0].model_dump(),
                    mission=mission,
                    support=dict(score_percent=20, perfect_support=20),
                    result=dict(mission_rank=1, total=total, settled_at=1100),
                )
                with unittest.mock.patch.object(duty, "players", unittest.mock.AsyncMock(return_value=[])):
                    row = await duty.history_row(None, None, view)
                self.assertEqual(row["mission"]["mission_result_value"], total)
                self.assertEqual(row["mission"]["mission_value"], total)
                self.assertGreater(row["mission"]["mission_goal"], 0)

    async def test_cached_result_repair_never_repeats_settlement(self):
        cached = {
            "live_info": [{"live_difficulty_id": 690860}],
            "matching_user": [{"user_info": {"user_id": 1}}, {"npc_info": {}}],
            "event_team_duty": {"mission_type": 4, "mission_rank": 6, "reward_list": []},
            "event_info": {"event_point_info": {"gained_event_point": 626}},
        }
        before = copy.deepcopy(cached)
        with (
            unittest.mock.patch.object(duty, "get_payload", unittest.mock.AsyncMock(return_value=cached)) as read,
            unittest.mock.patch.object(duty, "put_payload", unittest.mock.AsyncMock()) as write,
            unittest.mock.patch.object(duty.sm, "basic_reward", unittest.mock.AsyncMock()) as grant,
        ):
            result = await duty.reward_wire(None, None, 2, 1, {})
            self.assertEqual(result["player_num"], 2)
            self.assertEqual(result["live_list"], cached["live_info"])
            self.assertEqual(result["event_team_duty"]["mission_reward"], [])
            self.assertEqual(result["event_info"], cached["event_info"])
            self.assertEqual(result, await duty.reward_wire(None, None, 2, 1, {}))
            self.assertEqual(read.await_count, 2)
            write.assert_not_awaited()
            grant.assert_not_awaited()
        self.assertEqual(cached, before)

    def test_existing_mission_reward_and_player_count_preserved(self):
        wire = {
            "live_list": [{"live_difficulty_id": 123}],
            "matching_user": [{}],
            "player_num": 4,
            "event_team_duty": {"mission_reward": [{"item_id": 8, "amount": 1}]},
        }
        self.assertEqual(protocol.result_response(wire), wire)

    async def test_replayed_mission_drop_only_uses_event_reward_display(self) -> None:
        points = [{"add_type": 3002, "item_id": 2, "amount": 500, "reward_box_flag": True}]
        cached = {
            "live_info": [{"live_difficulty_id": 690716}],
            "matching_user": [{}],
            "event_team_duty": {"mission_reward": points, "reward_list": points},
            "task_reward_list": points,
            "special_reward_info": copy.deepcopy(points),
        }
        before = copy.deepcopy(cached)
        with (
            unittest.mock.patch.object(duty, "get_payload", new=unittest.mock.AsyncMock(return_value=cached)),
            unittest.mock.patch.object(duty, "put_payload", new=unittest.mock.AsyncMock()) as write,
            unittest.mock.patch.object(duty.rewards, "mission_award", new=unittest.mock.AsyncMock()) as grant,
        ):
            for _ in range(2):
                result = await duty.reward_wire(None, None, 15, 1, {})
                self.assertEqual(result["special_reward_info"], [])
                self.assertEqual(result["event_team_duty"], before["event_team_duty"])
                self.assertEqual(result["task_reward_list"], points)
            grant.assert_not_awaited()
            write.assert_not_awaited()
        self.assertEqual(cached, before)
        other_reward = [{"item_id": 4, "amount": 1}]
        distinct = protocol.result_response(cached | {"special_reward_info": other_reward})
        self.assertEqual(distinct["special_reward_info"], other_reward)

    async def test_gameover_has_zero_pt_result_without_repeating_rewards(self):
        info = dict(level=675, energy_max=300)
        cache = {}

        async def read(c, rid, uid, kind):
            return cache.get(kind)

        async def write(c, rid, uid, kind, value):
            cache[kind] = value

        with (
            duty.using(event_fixtures.published_duty()),
            unittest.mock.patch.object(duty, "get_payload", side_effect=read),
            unittest.mock.patch.object(duty, "put_payload", side_effect=write),
            unittest.mock.patch.object(duty.sm.user, "get", unittest.mock.AsyncMock(return_value=object())),
            unittest.mock.patch.object(
                duty.sm.user,
                "get_user_info",
                unittest.mock.AsyncMock(return_value=types.SimpleNamespace(model_dump=lambda **kw: info)),
            ),
            unittest.mock.patch.object(duty, "progress", unittest.mock.AsyncMock(return_value={"points": 1234})),
            unittest.mock.patch.object(duty.rewards, "next_reward", unittest.mock.AsyncMock(return_value={})),
            unittest.mock.patch.object(duty.sm, "basic_reward", unittest.mock.AsyncMock()) as grant,
        ):
            view = dict(room_id=3, song=dict(live_difficulty_id=690860))
            response = await duty.gameover_wire(None, 1, view)
            self.assertEqual(response, await duty.gameover_wire(None, 1, view))
            pt = response["event_info"]["event_point_info"]
            self.assertEqual(pt["before_total_event_point"], 1234)
            self.assertEqual(pt["after_total_event_point"], 1234)
            self.assertEqual(pt["added_event_point"], 0)
            self.assertEqual(response["base_reward_info"]["player_exp"], 0)
            self.assertEqual(response["base_reward_info"]["game_coin"], 0)
            self.assertEqual(response["event_info"]["event_reward_info"], [])
            self.assertEqual(response["before_user_info"], response["after_user_info"])
            grant.assert_not_awaited()

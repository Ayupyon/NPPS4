import copy
import json
import random
import types
import unittest
import unittest.mock

import npps4.db.main as main
import npps4.game.ranking as endpoints
import npps4.idol as idol
import npps4.system.score_match as sm
import npps4.system.score_match_delivery as delivery
import npps4.system.score_match_ranking as ranking
import npps4.system.score_match_scoring as scoring
import tests.test_score_match as existing
import tests.test_score_match_scoring as fixtures

from typing import Any


class BugRegressionTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = existing.ScoreMatchTest.asyncSetUp
    make_room = fixtures.ScoringRoomTest.make_room

    async def test_acknowledged_session_keeps_all_entries_across_array_polling(self) -> None:
        self.enterContext(unittest.mock.patch.dict(delivery.sessions, clear=True))
        self.enterContext(unittest.mock.patch.dict(delivery.pending, clear=True))
        c = types.SimpleNamespace(raw_request_data={"score_match_protocol": 1}, token_text="test-login-only")
        b = delivery.home_binding(self.rule)
        delivery.remember(c, b)
        batch = [{"module": "live", "action": "schedule"}, {"module": "banner", "action": "bannerList"}]
        c.raw_request_data = json.dumps(batch).encode()
        self.assertIsNotNone(delivery.active(c))
        for endpoint, original in [
            (("live", "schedule"), dict(event_list=[], live_list=[])),
            (("event", "eventList"), dict(target_list=[])),
            (("banner", "bannerList"), dict(banner_list=[], time_limit="2037-01-01 00:00:00")),
        ]:

            async def original_handler(context: Any) -> sm.Wire:
                return sm.Wire(copy.deepcopy(original))

            handler = delivery.wrap(original_handler, *endpoint)
            for _ in range(3):
                out = (await handler(c)).root
                if endpoint[0] == "live":
                    self.assertEqual(out["event_list"][0]["event_id"], self.rule["event_id"])
                elif endpoint[0] == "event":
                    self.assertEqual(out["target_list"][0]["event_list"][0]["target_id"], self.rule["event_id"])
                else:
                    self.assertEqual(out["banner_list"][0]["target_id"], self.rule["event_id"])
        # Same account on another client/session must not inherit capability.
        stranger = types.SimpleNamespace(raw_request_data=c.raw_request_data, token_text="old-client")
        self.assertIsNone(delivery.active(stranger))
        for marker in (0, True, "1"):
            c.raw_request_data = {"score_match_protocol": marker}
            self.assertIsNone(delivery.active(c))
        c.raw_request_data = batch
        with unittest.mock.patch.object(
            delivery.time, "monotonic", return_value=delivery.sessions[delivery.key(c)][1] + 21601
        ):
            self.assertIsNone(delivery.active(c))
        with unittest.mock.patch.dict(self.rule, dict(enabled=False)):
            c.raw_request_data = {"score_match_protocol": 1}
            self.assertIsNone(delivery.active(c))

    async def test_best_score_uses_only_settled_success_in_this_event_and_frozen_deck(self) -> None:
        async with idol.BasicSchoolIdolContext() as c:
            for index, (score, failed, settled, other_event) in enumerate(
                [
                    (900, False, True, False),
                    (1000, False, True, False),
                    (1000, False, True, False),
                    (9000, True, True, False),
                    (8000, False, False, False),
                    (7000, False, True, True),
                ],
                1,
            ):
                result = dict(
                    score_smile=score,
                    score_cute=10,
                    score_cool=20,
                    max_combo=9,
                    perfect_cnt=9,
                    great_cnt=0,
                    good_cnt=0,
                    bad_cnt=0,
                    miss_cnt=1,
                    is_suspended=failed,
                )
                room = await self.make_room(c, [result])
                deck = dict(
                    unit_list=[
                        dict(
                            position=5,
                            unit_id=1,
                            level=80,
                            total_status=dict(hp=4, smile=100 + index, cute=200, cool=300),
                        )
                    ],
                    marker=index,
                )
                await sm.sql(
                    c,
                    "UPDATE sif006_seat SET deck_json=:d,receipt=:receipt WHERE room_id=:r",
                    d=sm.dump(dict(stats=deck)),
                    receipt="{}" if settled else None,
                    r=room["id"],
                )
                await sm.sql(c, "DELETE FROM sif006_active WHERE room_id=:r", r=room["id"])
                if other_event:
                    await sm.sql(c, "UPDATE sif006_room SET instance='different-period' WHERE id=:r", r=room["id"])
            statements = []
            execute = c.db.main.execute

            async def tracked(statement: Any, *args: Any, **kwargs: Any):
                statements.append(str(statement))
                return await execute(statement, *args, **kwargs)

            request = sm.marathon.DetailRequest(event_id=self.rule["event_id"], user_id=1)
            with (
                unittest.mock.patch.object(c.db.main, "execute", tracked),
                unittest.mock.patch.object(sm.unit, "get_unit", new=unittest.mock.AsyncMock()) as current_card,
            ):
                result = (await endpoints.ranking_rank_detail(c, request)).root
                self.assertEqual((await endpoints.ranking_rank_detail(c, request)).root, result)
            current_card.assert_not_awaited()
            self.assertTrue(all(s.startswith("SELECT") for s in statements))
            self.assertEqual(result["score_info"]["score"], 1030)
            self.assertEqual(result["score_info"]["max_combo"], 9)
            entry = result["live_list"][0]
            self.assertEqual(entry["deck_info"]["marker"], 2)  # Earliest tie, original deck.
            self.assertEqual(entry["deck_info"]["unit_list"][0]["total_status"]["smile"], 102)
            self.assertEqual(entry["deck_info"]["live_difficulty_id"], entry["live_info"]["live_difficulty_id"])
            with self.assertRaises(idol.error.IdolError) as err:
                await ranking.detail(c, request.model_copy(update=dict(user_id=99)))
            self.assertEqual(err.exception.error_code, idol.error.ERROR_CODE_INVISIBLE_LIVE_INFO)

    async def test_clear_credits_effort_and_daily_goals_once_per_successful_player(self) -> None:
        info = types.SimpleNamespace(unit_max=100, friend_max=100, energy_max=100, model_dump=lambda **kw: {})
        card = types.SimpleNamespace(user_id=1, unit_id=31, love=0, rank=1)
        box = types.SimpleNamespace(rewards=[], model_dump=lambda **kw: dict(before=50, after=450, capacity=1000))
        drop = types.SimpleNamespace(as_item_reward=sm.Wire({}))
        for module, method, value in [
            (sm.user, "get_user_info", info),
            (sm.user, "add_exp", []),
            (sm.unit, "count_units", 0),
            (sm.unit, "quick_create_by_unit_add", drop),
            (sm.unit, "process_quick_add", 0),
            (sm.unit, "get_unit", card),
            (sm.unit, "get_unit_data_full_info", ({},)),
            (sm.album, "update", None),
            (
                sm.reward_egg,
                "offer_info",
                {"limited_effort_event_id": 2, "live_effort_point_box_spec_id": 1, "capacity": 200000},
            ),
            (sm.live, "get_live_track_info", types.SimpleNamespace(member_category=2)),
            (sm.reward, "count_presentbox", 0),
            (sm.museum, "get_museum_info_data", sm.Wire({})),
        ]:
            self.enterContext(
                unittest.mock.patch.object(module, method, new=unittest.mock.AsyncMock(return_value=value))
            )
        from npps4.game import live as live_models

        self.enterContext(unittest.mock.patch.object(sm.reward_egg, "get_policy", return_value=object()))
        self.enterContext(
            unittest.mock.patch.object(
                live_models.LiveRewardResponseUnitList, "from_unit_data", return_value=sm.Wire({})
            )
        )
        self.enterContext(
            unittest.mock.patch.object(
                sm.config,
                "get_live_unit_drop_protocol",
                return_value=types.SimpleNamespace(get_live_drop_unit=unittest.mock.AsyncMock(return_value=1)),
            )
        )
        add = self.enterContext(
            unittest.mock.patch.object(sm.effort, "add_effort", new=unittest.mock.AsyncMock(return_value=([box], None)))
        )
        self.rule["point_rewards"] = []
        song = next(song for song in self.rule["songs"] if song["difficulty"] == 4)
        for rank, threshold in zip(("c", "b", "a", "s"), (2, 4, 6, 10)):
            song[rank + "_rank_combo"] = threshold
        async with self.engine.begin() as connection:
            await connection.run_sync(main.User.metadata.create_all)
        async with idol.BasicSchoolIdolContext() as c:
            player, opponent = main.User(), main.User()
            c.db.main.add_all([player, opponent])
            await c.db.main.flush()
            rows = {}
            for participant in (player, opponent):
                for goal_id in (20010005, 20010012, 20010015, 20010016, 20010017, 20010018):
                    goal = await sm.achievement.get_achievement_info(c, goal_id)
                    rows[participant.id, goal_id] = await sm.achievement.add_achievement(c, participant, goal)
            submission = dict(score_smile=100, score_cute=0, score_cool=0, max_combo=10, is_suspended=False)
            room = await self.make_room(c, [submission, dict(submission, is_suspended=True)])
            await sm.sql(
                c,
                "UPDATE sif006_seat SET factor=4, deck_json=:d WHERE room_id=:r AND user_id=:u",
                d=sm.dump(dict(owning_ids=[1] * 9)),
                r=room["id"],
                u=player.id,
            )
            c.token = types.SimpleNamespace(user_id=opponent.id)
            await sm.advance(c, room)
            c.token = types.SimpleNamespace(user_id=player.id)
            request = sm.RoomRequest(event_id=self.rule["event_id"], event_battle_room_id=room["id"])
            result = (await sm.end_room(c, request)).root
            replay = (await sm.end_room(c, request)).root
            self.assertEqual(result["accomplished_achievement_list"], replay["accomplished_achievement_list"])
            self.assertCountEqual(
                [a["achievement_id"] for a in result["accomplished_achievement_list"]], [20010015, 20010017]
            )
            self.assertEqual(rows[player.id, 20010005].count, 1)
            self.assertEqual(rows[player.id, 20010012].count, 0)
            self.assertFalse(rows[player.id, 20010015].is_reward_claimed)
            self.assertEqual(rows[player.id, 20010016].count, 0)
            self.assertEqual(rows[player.id, 20010018].count, 2)
            self.assertTrue(all(row.count == 0 for (uid, _), row in rows.items() if uid == opponent.id))
            add.assert_awaited_once_with(c, player, 400, offer_after_live=True, song_category=2)
            self.assertEqual(result["limited_effort_box"]["limited_effort_event_id"], 2)
            self.assertEqual(replay["limited_effort_box"], result["limited_effort_box"])
            self.assertTrue(result["is_effort_point_visible"])
            self.assertEqual(result["effort_point"], [box.model_dump()])


class ComboRegressionTest(unittest.TestCase):
    def test_frozen_and_legacy_combos_are_stable_and_do_not_change_scores(self) -> None:
        npcs = scoring.sample_npcs(sm.SCORING, 25000, random.Random(573), note_count=500)
        self.assertTrue(all(0 < n["max_combo"] <= 500 for n in npcs))
        snapshot = dict(chart=dict(notes_list=[{}] * 500), npc=npcs)
        seat = dict(
            position=1,
            user_id=1,
            submission=json.dumps(
                dict(score_smile=1000000, score_cute=0, score_cool=0, max_combo=499, is_suspended=False)
            ),
        )
        frozen = copy.deepcopy(snapshot)
        for legacy in (False, True):
            if legacy:
                for npc in snapshot["npc"]:
                    npc.pop("max_combo")
            first = scoring.result_players(snapshot, [seat])
            self.assertEqual(first, scoring.result_players(snapshot, [seat]))
            for p in first:
                if p["user_id"] is None:
                    result = p["result"]
                    self.assertTrue(0 < result["max_combo"] <= 500)
                    self.assertEqual(result["is_full_combo"], result["max_combo"] == 500)
                    self.assertEqual(
                        result["score_smile"], int(1000000 * frozen["npc"][p["position"] - 1]["score_ratio"] + 0.5)
                    )
        snapshot["npc"][1]["max_combo"] = 500
        self.assertTrue(
            next(p for p in scoring.result_players(snapshot, [seat]) if p["position"] == 2)["result"]["is_full_combo"]
        )

import copy
import json
import pathlib
import tempfile
import types
import unittest
import unittest.mock

import pydantic
import sqlalchemy
import sqlalchemy.ext.asyncio

import npps4.db.main as main
import npps4.db.score_match as schema
import npps4.idol as idol
import npps4.system.score_match as score_match
import npps4.system.score_match_delivery as delivery
import npps4.system.score_match_ranking as ranking

from npps4.db import team_duty as team_duty_db
from tests import event_fixtures

from typing import Any


class ScoreMatchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = pathlib.Path(directory) / "score-match.sqlite3"
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            f"sqlite+aiosqlite:///{path}", connect_args={"autocommit": False}
        )
        self.addAsyncCleanup(self.engine.dispose)
        sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", sessions))
        async with self.engine.begin() as connection:
            await connection.run_sync(
                main.User.metadata.create_all,
                tables=[*schema.tables, main.DestinyFriendMutex.__table__],
            )
            await connection.run_sync(team_duty_db.metadata.create_all, tables=[team_duty_db.payload])
        async with sessions.begin() as session:
            session.add(main.DestinyFriendMutex(id=1, revision=0))
        self.rule = event_fixtures.score_match_rules()
        self.rule["enabled"] = True
        self.instance = event_fixtures.score_match_event(self.rule)
        self.enterContext(
            unittest.mock.patch.object(
                score_match.schedule,
                "current",
                side_effect=lambda: score_match.schedule.EventScheduler([event_fixtures.score_match_event(self.rule)]),
            )
        )
        self.enterContext(unittest.mock.patch.object(score_match.util, "time", return_value=self.rule["start"] + 100))
        self.enterContext(unittest.mock.patch.object(score_match, "now", return_value=self.rule["start"] + 100))

    async def test_rules_are_immutable_but_enable_flag_is_not_part_of_identity(self) -> None:
        async with idol.BasicSchoolIdolContext() as context:
            await score_match.lock(context)
            original = await ranking.register_event(context, self.rule)
            disabled = self.rule | {"enabled": False}
            self.assertEqual((await ranking.register_event(context, disabled))["rule_hash"], original["rule_hash"])
        async with idol.BasicSchoolIdolContext() as context:
            await score_match.lock(context)
            with self.assertRaises(idol.error.IdolError):
                await ranking.register_event(context, self.rule | {"end": self.rule["end"] + 1})

    async def test_score_match_progress_does_not_write_when_already_present(self) -> None:
        async with idol.BasicSchoolIdolContext() as context:
            await score_match.lock(context)
            first = await score_match.progress(context, 17, self.rule)
        async with idol.BasicSchoolIdolContext() as context:
            statements = []
            original = context.db.main.execute

            async def tracked(statement: Any, *args: Any, **kwargs: Any):
                statements.append(str(statement))
                return await original(statement, *args, **kwargs)

            with unittest.mock.patch.object(context.db.main, "execute", tracked):
                self.assertEqual(await score_match.progress(context, 17, self.rule), first)
            self.assertTrue(statements)
            self.assertTrue(all(statement.startswith("SELECT ") for statement in statements))

    async def test_point_and_rating_ties_use_independent_metric_times(self) -> None:
        async with idol.BasicSchoolIdolContext() as context:
            await score_match.lock(context)
            await ranking.register_event(context, self.rule)
            for uid in (1, 2, 3):
                await score_match.progress(context, uid, self.rule)
                await score_match.sql(
                    context,
                    "UPDATE sif006_progress SET points=100, rating=1000, played=1 WHERE user_id=:u",
                    u=uid,
                )
                for kind, when in (("point", uid), ("rating", 4 - uid)):
                    await score_match.sql(
                        context,
                        "INSERT INTO sif006_metric_time VALUES(:k,:u,:kind,:at)",
                        k=self.rule["instance"],
                        u=uid,
                        kind=kind,
                        at=when,
                    )
            self.assertEqual([r["user_id"] for r in await ranking.rows(context, self.rule, "point")], [1, 2, 3])
            self.assertEqual([r["user_id"] for r in await ranking.rows(context, self.rule, "rating")], [3, 2, 1])

    async def test_old_batches_and_boolean_capabilities_do_not_enable_entry(self) -> None:
        for body in ([], b"[]", {"score_match_protocol": True}, {"score_match_protocol": 0}):
            with self.subTest(body=body):
                self.assertIsNot(delivery.marker(types.SimpleNamespace(raw_request_data=body)), True)
        self.assertIs(
            delivery.marker(types.SimpleNamespace(raw_request_data=b'{"score_match_protocol":1,"1":{}}')),
            True,
        )

    async def test_five_difficulties_match_real_pool_and_reserve_lp_once(self) -> None:
        for difficulty in (4, 6):
            for factor in (1, 4):
                with self.subTest(difficulty=difficulty, factor=factor):
                    uid = difficulty * 100 + factor
                    player = types.SimpleNamespace(id=uid, energy=200)
                    with (
                        unittest.mock.patch.object(
                            score_match.user, "get_current", new=unittest.mock.AsyncMock(return_value=player)
                        ),
                        unittest.mock.patch.object(
                            score_match.user, "has_energy", side_effect=lambda u, cost: u.energy >= cost
                        ),
                        unittest.mock.patch.object(
                            score_match.user,
                            "sub_energy",
                            side_effect=lambda u, cost: setattr(u, "energy", u.energy - cost),
                        ),
                        unittest.mock.patch.object(
                            score_match.live, "get_live_in_progress", new=unittest.mock.AsyncMock(return_value=None)
                        ),
                        unittest.mock.patch.object(
                            score_match.live, "get_live_setting", new=unittest.mock.AsyncMock(return_value=None)
                        ),
                        unittest.mock.patch.object(
                            score_match.live,
                            "get_live_info",
                            new=unittest.mock.AsyncMock(
                                return_value=score_match.Wire({"notes_list": [{"timing_sec": 1}]})
                            ),
                        ),
                        unittest.mock.patch.object(
                            score_match, "cheer", new=unittest.mock.AsyncMock(return_value=(0, []))
                        ),
                        unittest.mock.patch.object(
                            score_match, "profile", new=unittest.mock.AsyncMock(return_value={"user_id": uid})
                        ),
                    ):
                        async with idol.BasicSchoolIdolContext() as context:
                            context.token = types.SimpleNamespace(user_id=uid)
                            context.raw_request_data = {"commandNum": str(uid), "timeStamp": 1}
                            info = (await score_match.battle_info(context)).root[0]
                            self.assertEqual(
                                [row["difficulty"] for row in info["event_battle_difficulty_m"]], [1, 2, 3, 4, 6]
                            )
                            request = score_match.MatchRequest(
                                event_id=self.rule["event_id"], difficulty=difficulty, lp_factor=factor
                            )
                            reply = await score_match.matching(context, request)
                            self.assertEqual(player.energy, 200 - 25 * factor)
                            self.assertEqual((await score_match.matching(context, request)).root, reply.root)
                            self.assertEqual(player.energy, 200 - 25 * factor)
                            # A restarted client uses a new command number, so recovery must
                            # find the active room rather than only replay the HTTP ledger.
                            context.raw_request_data = {"commandNum": str(uid + 10000), "timeStamp": 2}
                            self.assertEqual((await score_match.matching(context, request)).root, reply.root)
                            self.assertEqual(player.energy, 200 - 25 * factor)
                            context.raw_request_data = {"commandNum": str(uid + 20000), "timeStamp": 3}
                            with self.assertRaises(idol.error.IdolError):
                                await score_match.matching(
                                    context,
                                    request.model_copy(update={"difficulty": 4 if difficulty == 6 else 6}),
                                )
                            self.assertEqual(player.energy, 200 - 25 * factor)
                            room = await score_match.getroom(context, reply.root["event_battle_room_id"])
                            snapshot = json.loads(room["snapshot"])
                            self.assertEqual(snapshot["song"]["difficulty"], difficulty)
                            self.assertIn(snapshot["song"], self.rule["songs"])
                            self.assertEqual(snapshot["scoring"], score_match.SCORING)
                            self.assertTrue(all("score_ratio" in npc for npc in snapshot["npc"]))
                            with unittest.mock.patch.dict(score_match.SCORING, dict(revision="future-test")):
                                self.assertEqual(json.loads(room["snapshot"])["scoring"], snapshot["scoring"])
                            seat = (await score_match.seats(context, room["id"]))[-1]
                            self.assertEqual(seat["cost"], 25 * factor)
                            self.assertEqual(
                                json.loads(seat["profile"])["_score_match_entry_rating"], self.rule["initial_rating"]
                            )
                            poll = score_match.RoomRequest(
                                event_id=self.rule["event_id"], event_battle_room_id=room["id"]
                            )
                            with unittest.mock.patch.object(
                                score_match, "now", return_value=room["ready_deadline"] - 6
                            ):
                                waiting = (await score_match.start_wait(context, poll)).root
                                self.assertFalse(waiting["start_flag"])
                                self.assertEqual(len(waiting["matching_user"]), 1)
                            with unittest.mock.patch.object(
                                score_match, "now", return_value=room["ready_deadline"] - 5
                            ):
                                await score_match.sweep(context)
                                ready = (await score_match.start_wait(context, poll)).root
                                self.assertTrue(ready["start_flag"])
                                self.assertEqual(ready["start_wait_time"], 5)
                                self.assertEqual(ready["battle_player_num"], 4)
                                self.assertEqual(len(ready["matching_user"]), 4)
                                self.assertEqual(sum(p.get("is_npc", False) for p in ready["matching_user"]), 3)
                                self.assertEqual((await score_match.start_wait(context, poll)).root, ready)
                            self.assertEqual(player.energy, 200 - 25 * factor)

    async def test_master_basic_reward_uses_supported_tier(self) -> None:
        class ReachedDropProcessing(Exception):
            pass

        for difficulty in (4, 6):
            for factor in (1, 4):
                song = next(s for s in self.rule["songs"] if s["difficulty"] == difficulty)
                player = types.SimpleNamespace(game_coin=0)
                exp = unittest.mock.AsyncMock(return_value=[])
                with (
                    unittest.mock.patch.object(
                        score_match.user, "get_user_info", new=unittest.mock.AsyncMock(return_value=None)
                    ),
                    unittest.mock.patch.object(score_match.user, "add_exp", new=exp),
                    unittest.mock.patch.object(
                        score_match.unit, "count_units", new=unittest.mock.AsyncMock(side_effect=ReachedDropProcessing)
                    ),
                ):
                    result = dict(
                        score_smile=song["s_rank_score"], score_cute=0, score_cool=0, max_combo=song["s_rank_combo"]
                    )
                    with self.assertRaises(ReachedDropProcessing):
                        await score_match.basic_reward(None, player, {"factor": factor}, {"song": song}, result)
                    self.assertEqual(exp.call_args.args[2], 83 * factor)
                    self.assertEqual(player.game_coin, 4500 * factor)

    async def test_invalid_difficulty_ids_are_rejected_before_matching(self) -> None:
        for difficulty in (0, 7, True, "6"):
            with self.assertRaises(pydantic.ValidationError):
                score_match.MatchRequest(event_id=self.rule["event_id"], difficulty=difficulty, lp_factor=1)

    async def test_npc_fill_has_native_room_icons_and_stable_chinese_names(self) -> None:
        expected_names = ("认真的同学", "开朗的同学", "温柔的同学", "充满期待的同学")
        for count in range(1, 5):
            members = [
                dict(user_id=i + 1, chat_id="0-0", profile=json.dumps(dict(user_info=dict(user_id=i + 1))))
                for i in range(count)
            ]
            room = dict(id=42, state="waiting", snapshot=json.dumps(dict(rules=self.rule)))
            with (
                unittest.mock.patch.object(score_match, "seats", new=unittest.mock.AsyncMock(return_value=members)),
                unittest.mock.patch.object(
                    score_match, "progress", new=unittest.mock.AsyncMock(return_value=dict(rating=1000, points=0))
                ),
                unittest.mock.patch.object(ranking, "rows", new=unittest.mock.AsyncMock(return_value=[])),
            ):
                self.assertEqual(len(await score_match.wire_players(None, room)), count)
                for state in ("playing", "final"):
                    room["state"] = state
                    players = await score_match.wire_players(None, room)
                    self.assertEqual(len(players), 4)
                    for position, npc in enumerate(players[count:], count + 1):
                        self.assertEqual(npc, score_match.npc_profile(position, self.rule["initial_rating"]))
                        self.assertEqual(npc["npc_info"]["name"], expected_names[position - 1])
                        self.assertLess(npc["npc_info"]["npc_id"], 0)
                        self.assertEqual(npc["center_unit_info"]["unit_id"], position)
                        self.assertEqual(npc["center_unit_info"]["display_rank"], 1)
                        self.assertNotIn("chat_id", npc)  # Native chat IDs require a human user_info record.
                    self.assertEqual(players, await score_match.wire_players(None, room))

    async def test_npc_result_profiles_keep_the_same_icon_and_name(self) -> None:
        result = dict(score_smile=100, score_cute=0, score_cool=0, max_combo=1, is_suspended=False)
        room = dict(
            id=42,
            snapshot=json.dumps(dict(rules=self.rule, chart=dict(notes_list=[{}]), npc=[result] * 4)),
        )
        execute = unittest.mock.AsyncMock()
        with unittest.mock.patch.object(score_match, "sql", new=execute):
            await score_match.finalize(None, room, [])
        final = json.loads(execute.call_args_list[0].kwargs["j"])
        for position, npc in enumerate(final, 1):
            self.assertEqual(npc.pop("result")["battle_rank"], position)
            self.assertEqual(npc, score_match.npc_profile(position, self.rule["initial_rating"]))

    async def test_final_room_supplies_native_timer_without_recrediting_rewards(self) -> None:
        receipt = dict(
            event_info={"event_point_info": {"event_point": 300}},
            unit_list=[],
            rank=1,
            effort_point=[dict(before=100, after=500, capacity=1000)],
        )
        players = [dict(result=dict(battle_rank=rank)) for rank in range(1, 5)]
        room = dict(id=42, state="final", final_json=json.dumps(players))
        seat = dict(receipt=json.dumps(receipt))
        snapshot = dict(rules=self.rule)
        owned = unittest.mock.AsyncMock(return_value=(room, seat, snapshot))
        with (
            unittest.mock.patch.object(score_match, "lock", new=unittest.mock.AsyncMock()),
            unittest.mock.patch.object(score_match, "owned", new=owned),
            unittest.mock.patch.object(score_match, "sql", new=unittest.mock.AsyncMock()) as execute,
            unittest.mock.patch.object(score_match, "finalize", new=unittest.mock.AsyncMock()) as finalize,
        ):
            request = score_match.RoomRequest(event_id=self.rule["event_id"], event_battle_room_id=42)
            context = types.SimpleNamespace(token=types.SimpleNamespace(user_id=7))
            first = (await score_match.end_room(context, request)).root
            self.assertEqual((await score_match.end_room(context, request)).root, first)
            self.assertEqual(first["matching_user"], players)
            self.assertIs(first["is_effort_point_visible"], True)
            self.assertEqual(first["battle_player_num"], 4)
            self.assertEqual(type(first["end_wait_time"]), int)
            self.assertEqual(first["end_wait_time"], 0)  # Native fallback to the normal result-view duration.
            self.assertGreater(first["polling_interval"], 0)
            self.assertEqual(first["polling_interval"], self.rule["poll_seconds"])
            self.assertEqual({key: first[key] for key in receipt}, receipt)
            self.assertEqual(json.loads(seat["receipt"]), receipt)
            finalize.assert_not_awaited()
            self.assertEqual(execute.await_count, 2)
            for call in execute.await_args_list:
                self.assertEqual(
                    call.args[1], "DELETE FROM sif006_request WHERE user_id=:u AND request_key=:k AND response=:j"
                )
                self.assertEqual(
                    call.kwargs, dict(u=7, k=score_match.RECOVERY_KEY, j=score_match.dump(dict(room_id=42)))
                )

    async def test_finalized_pt_receipt_retains_each_reward_threshold_and_delivery(self) -> None:
        rule = copy.deepcopy(self.rule)
        rule["point_rewards"] = [
            dict(points=100, items=[dict(marker="coin"), dict(marker="stone")]),
            dict(points=200, items=[dict(marker="ticket")]),
        ]
        song = next(s for s in rule["songs"] if s["difficulty"] == 4)
        human = dict(score_smile=song["s_rank_score"], score_cute=0, score_cool=0, max_combo=1, is_suspended=False)
        npc = dict(score_smile=0, score_cute=0, score_cool=0, max_combo=0, is_suspended=False)
        seat = dict(
            user_id=7,
            position=1,
            submission=json.dumps(human),
            profile="{}",
            factor=1,
            cheer_percent=100,
            chat_id="0-0",
        )
        room = dict(
            id=42,
            difficulty=4,
            snapshot=json.dumps(dict(rules=rule, song=song, chart=dict(notes_list=[{}]), npc=[npc] * 4)),
        )

        async def preview(context: Any, definitions: Any):
            return [dict(marker=item["marker"], reward_box_flag=False) for item in definitions]

        for before, already_claimed, expected in ((0, False, [100, 100, 200]), (500, True, [])):
            with (
                self.subTest(before=before),
                unittest.mock.patch.object(
                    score_match, "progress", new=unittest.mock.AsyncMock(return_value=dict(points=before, rating=1000))
                ),
                unittest.mock.patch.object(
                    score_match.user, "get", new=unittest.mock.AsyncMock(return_value=types.SimpleNamespace(id=7))
                ),
                unittest.mock.patch.object(score_match, "basic_reward", new=unittest.mock.AsyncMock(return_value={})),
                unittest.mock.patch.object(score_match.ranking, "metric", new=unittest.mock.AsyncMock()),
                unittest.mock.patch.object(score_match.marathon, "preview_items", side_effect=preview),
                unittest.mock.patch.object(score_match.marathon, "make_item", new=unittest.mock.AsyncMock()),
                unittest.mock.patch.object(score_match.reward, "add_item", new=unittest.mock.AsyncMock()) as grant,
                unittest.mock.patch.object(
                    score_match,
                    "sql",
                    new=unittest.mock.AsyncMock(return_value=types.SimpleNamespace(scalar=lambda: already_claimed)),
                ) as execute,
            ):
                await score_match.finalize(None, room, [seat])
                call = next(call for call in execute.call_args_list if "SET receipt=" in call.args[1])
                wire = json.loads(call.kwargs["j"])
                info = wire["event_info"]
                self.assertEqual([r["required_event_point"] for r in info["event_reward_info"]], expected)
                self.assertTrue(all(r["reward_box_flag"] for r in info["event_reward_info"]))
                self.assertEqual(grant.await_count, len(expected))
                self.assertEqual(info["next_event_reward_info"], {})  # No next item: native complete-rewards branch.
                points = info["event_point_info"]
                self.assertEqual(points["after_total_event_point"] - before, points["event_point"])
                self.assertEqual(points["score_rank_rate"], rule["score_percent"][0] / 100)
                self.assertEqual(points["battle_rank_rate"], rule["rank_percent"][0] / 100)

    async def test_room_uses_current_event_points_and_both_rankings(self) -> None:
        async with idol.BasicSchoolIdolContext() as context:
            await ranking.register_event(context, self.rule)
            for uid, points, rating in ((1, 1224, 970), (2, 100, 1200), (3, 0, 1000)):
                await score_match.progress(context, uid, self.rule)
                await score_match.sql(
                    context,
                    "UPDATE sif006_progress SET points=:p,rating=:r,played=1 WHERE user_id=:u",
                    p=points,
                    r=rating,
                    u=uid,
                )
            members = [
                dict(user_id=i, chat_id="0-0", profile=json.dumps(dict(user_info=dict(user_id=i)))) for i in (1, 2, 3)
            ]
            room = dict(id=42, state="waiting", snapshot=json.dumps(dict(rules=self.rule)))
            with unittest.mock.patch.object(score_match, "seats", new=unittest.mock.AsyncMock(return_value=members)):
                players = await score_match.wire_players(context, room)
                self.assertEqual(players[0]["event_status"], dict(total_event_point=1224, event_rank=1))
                self.assertEqual(players[0]["event_battle_rating_status"]["rating_rank"], 2)
                self.assertEqual(players[1]["event_status"]["event_rank"], 2)
                self.assertEqual(players[1]["event_battle_rating_status"]["rating_rank"], 1)
                self.assertEqual(players[2]["event_status"], dict(total_event_point=0, event_rank=0))
                await score_match.sql(context, "UPDATE sif006_progress SET points=2000 WHERE user_id=2")
                self.assertEqual((await score_match.wire_players(context, room))[0]["event_status"]["event_rank"], 2)

    async def test_failed_receipt_has_pt_page_data_without_clear_rewards(self) -> None:
        song = next(s for s in self.rule["songs"] if s["difficulty"] == 4)
        result = dict(score_smile=0, score_cute=0, score_cool=0, max_combo=0, is_suspended=True)
        npc = result | dict(is_suspended=False)
        seat = dict(
            user_id=7,
            position=1,
            submission=json.dumps(result),
            profile="{}",
            factor=4,
            cheer_percent=100,
            chat_id="0-0",
            started_at=1,
        )
        room = dict(
            id=42,
            difficulty=4,
            snapshot=json.dumps(dict(rules=self.rule, song=song, chart=dict(notes_list=[{}]), npc=[npc] * 4)),
        )
        with (
            unittest.mock.patch.object(
                score_match, "progress", new=unittest.mock.AsyncMock(return_value=dict(points=1224, rating=970))
            ),
            unittest.mock.patch.object(
                score_match.user, "get", new=unittest.mock.AsyncMock(return_value=types.SimpleNamespace(id=7))
            ),
            unittest.mock.patch.object(
                score_match.user,
                "get_user_info",
                new=unittest.mock.AsyncMock(return_value=score_match.Wire(dict(user_id=7, level=100))),
            ),
            unittest.mock.patch.object(score_match, "basic_reward", new=unittest.mock.AsyncMock()) as basic,
            unittest.mock.patch.object(ranking, "metric", new=unittest.mock.AsyncMock()),
            unittest.mock.patch.object(
                score_match.marathon, "preview_items", new=unittest.mock.AsyncMock(return_value=[])
            ),
            unittest.mock.patch.object(
                score_match, "sql", new=unittest.mock.AsyncMock(return_value=types.SimpleNamespace(scalar=lambda: True))
            ) as execute,
        ):
            await score_match.finalize(None, room, [seat])
            call = next(call for call in execute.call_args_list if "SET receipt=" in call.args[1])
            wire = json.loads(call.kwargs["j"])
            basic.assert_not_awaited()
            self.assertTrue(wire["is_suspended"])
            self.assertEqual(wire["after_user_info"], dict(user_id=7, level=100))
            self.assertEqual(wire["base_reward_info"], dict(player_exp=0, game_coin=0, social_point=0))
            pt = wire["event_info"]["event_point_info"]
            self.assertEqual(pt["clear_event_point"], self.rule.get("pt_failed", {}).get("4", 0) * 4)
            self.assertEqual(pt["added_event_point"], pt["clear_event_point"])
            self.assertEqual(pt["base_event_point"], pt["clear_event_point"])
            self.assertEqual(pt["after_total_event_point"] - pt["before_total_event_point"], pt["clear_event_point"])

    async def test_gameover_ack_survives_native_observers_and_retry_does_not_resubmit(self) -> None:
        context = types.SimpleNamespace(token=types.SimpleNamespace(user_id=7))
        request = score_match.EndRequest(
            event_id=self.rule["event_id"],
            event_battle_room_id=42,
            miss_cnt=1,
            score_smile=0,
            score_cute=0,
            score_cool=0,
            max_combo=0,
            perfect_cnt=0,
            great_cnt=0,
            good_cnt=0,
            bad_cnt=0,
            remain_hp=0,
        )
        room = dict(id=42, state="playing", end_deadline=score_match.now() + 100)
        seat = dict(user_id=7, started_at=score_match.now() - 10, submission=None)
        snapshot = dict(chart=dict(notes_list=[{}] * 10), song=dict(id=199))
        info = dict(user_id=7, level=100, game_coin=1234)

        async def execute(context: Any, statement: str, **values: Any):
            self.assertIn("SET submission=", statement)
            seat["submission"] = values["j"]

        with (
            unittest.mock.patch.object(score_match, "lock", new=unittest.mock.AsyncMock()),
            unittest.mock.patch.object(
                score_match, "owned", new=unittest.mock.AsyncMock(return_value=(room, seat, snapshot))
            ),
            unittest.mock.patch.object(score_match, "sql", side_effect=execute) as write,
            unittest.mock.patch.object(score_match, "advance", new=unittest.mock.AsyncMock()) as advance,
            unittest.mock.patch.object(score_match.user, "get", new=unittest.mock.AsyncMock(return_value=object())),
            unittest.mock.patch.object(
                score_match.user, "get_user_info", new=unittest.mock.AsyncMock(return_value=score_match.Wire(info))
            ),
        ):
            first = (await score_match.gameover(context, request)).root
            self.assertEqual(first["after_user_info"], info)
            self.assertEqual(first["event_info"]["event_reward_info"], [])
            self.assertEqual(first["event_info"]["event_point_info"], {})
            self.assertTrue(first["is_suspended"])
            for state in ("playing", "final"):
                room["state"] = state
                self.assertEqual((await score_match.gameover(context, request)).root, first)
            write.assert_awaited_once()
            advance.assert_awaited_once()
            with self.assertRaises(idol.error.IdolError):
                await score_match.gameover(context, request.model_copy(update=dict(miss_cnt=2)))

    async def test_old_failed_end_room_enriches_user_info_without_recrediting(self) -> None:
        context = types.SimpleNamespace(token=types.SimpleNamespace(user_id=7))
        receipt = dict(is_suspended=True, event_info=dict(event_id=self.rule["event_id"]))
        seat = dict(receipt=json.dumps(receipt))
        room = dict(id=42, state="final", final_json="[]")
        snapshot = dict(rules=self.rule)
        info = dict(user_id=7, level=100)
        with (
            unittest.mock.patch.object(score_match, "lock", new=unittest.mock.AsyncMock()),
            unittest.mock.patch.object(
                score_match, "owned", new=unittest.mock.AsyncMock(return_value=(room, seat, snapshot))
            ),
            unittest.mock.patch.object(score_match, "advance", new=unittest.mock.AsyncMock(return_value=room)),
            unittest.mock.patch.object(score_match.user, "get", new=unittest.mock.AsyncMock(return_value=object())),
            unittest.mock.patch.object(
                score_match.user, "get_user_info", new=unittest.mock.AsyncMock(return_value=score_match.Wire(info))
            ),
            unittest.mock.patch.object(score_match, "sql", new=unittest.mock.AsyncMock()) as write,
        ):
            request = score_match.RoomRequest(event_id=self.rule["event_id"], event_battle_room_id=42)
            first = (await score_match.end_room(context, request)).root
            self.assertEqual(first["after_user_info"], info)
            self.assertEqual((await score_match.end_room(context, request)).root, first)
            self.assertEqual(json.loads(seat["receipt"]), receipt)
            self.assertEqual(write.await_count, 2)
            for call in write.await_args_list:
                self.assertEqual(
                    call.args[1], "DELETE FROM sif006_request WHERE user_id=:u AND request_key=:k AND response=:j"
                )
                self.assertEqual(
                    call.kwargs, dict(u=7, k=score_match.RECOVERY_KEY, j=score_match.dump(dict(room_id=42)))
                )


def setUpModule():
    from tests import event_fixtures

    event_fixtures.install_resources()

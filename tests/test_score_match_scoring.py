import copy
import json
import random
import statistics
import types
import unittest
import unittest.mock

import npps4.idol as idol
import npps4.system.score_match as sm
import npps4.system.score_match_scoring as scoring
import tests.test_score_match as existing

from typing import Any


class ScoringFormulaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = copy.deepcopy(sm.SCORING)

    def test_article_worked_example(self) -> None:
        # Article section 1: own=20369, room sum=80000, two humans.
        ratings = [20369, 19000, 20000, 20631]
        self.assertEqual(
            [scoring.rating_delta(self.rules, 4, 20369, ratings, 2, rank) for rank in range(1, 5)],
            [150, 106, 5, -18],
        )
        self.assertEqual(scoring.truncate_div(-1476, 160), -9)

    def test_every_band_boundary_and_all_supported_high_difficulties(self) -> None:
        for index, boundary in enumerate(self.rules["rating_thresholds"]):
            for value, row in ((boundary - 1, index), (boundary, index + 1)):
                for difficulty in (4, 5, 6):
                    with self.subTest(rating=value, difficulty=difficulty):
                        self.assertEqual(
                            [
                                scoring.rating_delta(self.rules, difficulty, value, [value] * 4, 4, rank)
                                for rank in range(1, 5)
                            ],
                            self.rules["rating_bases"][row],
                        )
        self.assertEqual(self.rules["rating_bases"][-2:], [[80, 60, -60, -80], [40, 20, -20, -40]])

    def test_npc_discount_then_first_place_floor_and_signed_rounding(self) -> None:
        for humans in range(1, 5):
            self.assertEqual(scoring.rating_delta(self.rules, 6, 25000, [25000] * 4, humans, 1), 20 * humans)
            self.assertEqual(scoring.rating_delta(self.rules, 6, 90000, [90000, 60000, 60000, 60000], humans, 1), 3)
        self.assertEqual([scoring.round_div(x, 2) for x in (-3, -1, 1, 3)], [-2, -1, 1, 2])
        self.assertEqual(scoring.rating_delta(self.rules, 4, 25000, [25000] * 4, 1, 4, submitted=False), 0)

    def test_event_points_and_lp_cheer_are_separate_from_smpt(self) -> None:
        self.assertEqual(
            [scoring.event_points(self.rules, d, 1, 1, 1, 100)[1] for d in (1, 2, 3, 4, 6)], [63, 150, 266, 536, 696]
        )
        self.assertEqual(scoring.event_points(self.rules, 6, 1, 1, 4, 200), (1856, 5568))
        self.assertEqual(scoring.event_points(self.rules, 4, 3, 4, 1, 100), (357, 393))

    def test_npc_empirical_distribution_and_nonnegative_zero_rating(self) -> None:
        rng = random.Random(1947)
        npcs = [npc for _ in range(3000) for npc in scoring.sample_npcs(self.rules, 30000, rng)]
        ur = [n for n in npcs if n["rarity"] == 4]
        ssr = [n for n in npcs if n["rarity"] == 5]
        self.assertAlmostEqual(len(ur) / len(npcs), 0.3, delta=0.02)
        for rows, mean, sigma in ((ur, 0.9941, 0.064), (ssr, 0.9364, 0.0719)):
            samples = [n["rating"] / 30000 for n in rows]
            self.assertAlmostEqual(statistics.mean(samples), mean, delta=0.004)
            self.assertAlmostEqual(statistics.stdev(samples), sigma, delta=0.004)
        self.assertAlmostEqual(statistics.mean(n["score_ratio"] for n in ur), 0.971, delta=0.004)
        residuals = [n["score_ratio"] - 0.242 * n["rating"] / 30000 for n in ssr]
        self.assertAlmostEqual(statistics.mean(residuals), 0.70, delta=0.004)
        self.assertAlmostEqual(statistics.stdev(residuals), 0.046, delta=0.004)
        self.assertTrue(
            all(n["rating"] == 0 and n["score_ratio"] >= 0 for n in scoring.sample_npcs(self.rules, 0, rng))
        )

    def test_competition_ranks_zero_score_and_failed_players(self) -> None:
        def seat(position: int, score: int, failed: bool = False):
            return dict(
                position=position,
                user_id=position,
                submission=json.dumps(
                    dict(
                        score_smile=score,
                        score_cute=0,
                        score_cool=0,
                        max_combo=0,
                        is_suspended=failed,
                    )
                ),
            )

        snapshot = dict(chart=dict(notes_list=[{}]), npc=[dict(score_ratio=1.1)] * 4)
        for scores, expected in (
            ([0, 0, 0, 0], [1, 1, 1, 1]),
            ([300, 200, 200, 100], [1, 2, 2, 4]),
            ([300, 200, 100, 100], [1, 2, 3, 3]),
        ):
            players = scoring.result_players(snapshot, [seat(i + 1, score) for i, score in enumerate(scores)])
            self.assertEqual([p["result"]["battle_rank"] for p in players], expected)
        solo = scoring.result_players(snapshot, [seat(1, 0)])
        self.assertEqual([p["result"]["battle_rank"] for p in solo], [1] * 4)
        mixed = scoring.result_players(snapshot, [seat(1, 100), seat(2, 999)])
        self.assertEqual([p["result"]["score_smile"] for p in mixed if p["user_id"] is None], [110, 110])
        failed = scoring.result_players(snapshot, [seat(1, 5000, True), seat(2, 0, True)])
        self.assertEqual([p["result"]["battle_rank"] for p in failed if p["user_id"]], [4, 4])

    def test_failed_host_does_not_zero_npc_scores_or_combos(self) -> None:
        snapshot = dict(
            song=dict(s_rank_score=100000),
            chart=dict(notes_list=[{}] * 100),
            npc=[dict(score_ratio=r, max_combo=95, rating=1000) for r in (0.7, 0.8, 0.9, 1.0)],
        )
        original = copy.deepcopy(snapshot)
        for submitted in (None, dict(score_smile=0, score_cute=0, score_cool=0, max_combo=0, is_suspended=True)):
            seat = dict(position=1, user_id=1, submission=json.dumps(submitted) if submitted else None)
            first = scoring.result_players(snapshot, [seat])
            self.assertEqual(first, scoring.result_players(snapshot, [seat]))
            npcs = [p for p in first if p["user_id"] is None]
            self.assertEqual([p["result"]["score_smile"] for p in npcs], [100000, 90000, 80000])
            self.assertEqual([p["result"]["battle_rank"] for p in npcs], [1, 2, 3])
            self.assertTrue(all(p["result"]["max_combo"] == 95 for p in npcs))
            self.assertEqual(first[-1]["user_id"], 1)
            self.assertEqual(first[-1]["result"]["battle_rank"], 4)
        self.assertEqual(snapshot, original)
        snapshot["npc_failure_score_base"] = 200000
        failed = dict(score_smile=50000, score_cute=0, score_cool=0, max_combo=50, is_suspended=True)
        seat = dict(position=1, user_id=1, submission=json.dumps(failed))
        self.assertEqual(scoring.result_players(snapshot, [seat])[0]["result"]["score_smile"], 200000)
        # Successful games, including zero-score clears, retain the researched
        # host-relative score formula instead of applying the failure fallback.
        for score in (0, 50000):
            seat["submission"] = json.dumps(dict(failed, score_smile=score, is_suspended=False))
            for p in scoring.result_players(snapshot, [seat]):
                if p["user_id"] is None:
                    self.assertEqual(
                        p["result"]["score_smile"], int(score * snapshot["npc"][p["position"] - 1]["score_ratio"] + 0.5)
                    )


class ScoringRoomTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = existing.ScoreMatchTest.asyncSetUp

    async def make_room(self, c: Any, submissions: list[dict | None], *, deadline: int | None = None):
        await sm.ranking.register_event(c, self.rule)
        song = next(s for s in self.rule["songs"] if s["difficulty"] == 4)
        npc = [dict(rating=25000, score_ratio=0.9, rarity=5, unit_id=939)] * 4
        snap = dict(
            rules=self.rule,
            scoring=copy.deepcopy(sm.SCORING),
            song=song,
            chart=dict(notes_list=[dict(timing_sec=1)] * 10),
            npc=npc,
        )
        end = deadline if deadline is not None else sm.now() + 100
        result = await sm.sql(
            c,
            """INSERT INTO sif006_room
            (instance,rule_hash,difficulty,phase,state,created_at,ready_deadline,end_deadline,snapshot)
            VALUES(:k,'test',4,0,'playing',:t,:t,:end,:snap) RETURNING id""",
            k=self.rule["instance"],
            t=sm.now() - 100,
            end=end,
            snap=sm.dump(snap),
        )
        rid = result.scalar_one()
        for i, submitted in enumerate(submissions, 1):
            await sm.progress(c, i, self.rule)
            await sm.sql(c, "UPDATE sif006_progress SET points=0,rating=25000 WHERE user_id=:u", u=i)
            await sm.sql(
                c,
                """INSERT INTO sif006_seat
                (room_id,user_id,position,factor,cost,ready,profile,cheer_percent,cheer_json,started_at,submission)
                VALUES(:r,:u,:u,1,25,1,:profile,100,'[]',:t,:submission)""",
                r=rid,
                u=i,
                t=sm.now() - 50,
                profile=sm.dump(dict(user_info=dict(user_id=i), _score_match_entry_rating=25000)),
                submission=sm.dump(submitted) if submitted is not None else None,
            )
            await sm.sql(c, "INSERT INTO sif006_active VALUES(:u,:r)", u=i, r=rid)
        return await sm.getroom(c, rid)

    def mock_rewards(self):
        self.enterContext(
            unittest.mock.patch.object(
                sm.user, "get", new=unittest.mock.AsyncMock(side_effect=lambda c, uid: types.SimpleNamespace(id=uid))
            )
        )
        self.enterContext(
            unittest.mock.patch.object(
                sm.user, "get_user_info", new=unittest.mock.AsyncMock(return_value=sm.Wire(dict(level=100)))
            )
        )
        self.basic = self.enterContext(
            unittest.mock.patch.object(sm, "basic_reward", new=unittest.mock.AsyncMock(return_value={}))
        )
        self.enterContext(
            unittest.mock.patch.object(sm.marathon, "preview_items", new=unittest.mock.AsyncMock(return_value=[]))
        )
        self.enterContext(unittest.mock.patch.object(sm.marathon, "make_item", new=unittest.mock.AsyncMock()))
        self.grant = self.enterContext(unittest.mock.patch.object(sm.reward, "add_item", new=unittest.mock.AsyncMock()))

    def request(self, rid: int, *, failed: bool = False):
        return sm.EndRequest(
            event_id=self.rule["event_id"],
            event_battle_room_id=rid,
            score_smile=0,
            score_cute=0,
            score_cool=0,
            max_combo=0,
            perfect_cnt=0,
            great_cnt=0,
            good_cnt=0,
            bad_cnt=0,
            miss_cnt=1 if failed else 10,
            remain_hp=0 if failed else 10,
        )

    async def test_silent_disconnect_then_late_submission_only_updates_that_player_once(self) -> None:
        self.mock_rewards()
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            done = self.request(1).model_dump(exclude={"chat_id", "seed", "key"}) | dict(is_suspended=False)
            room = await self.make_room(c, [done, None], deadline=sm.now() - 1)
            room = await sm.advance(c, room)
            players = json.loads(room["final_json"])
            absent = next(p for p in players if p.get("user_info", {}).get("user_id") == 2)
            self.assertEqual(absent["result"]["battle_rank"], 4)
            self.assertEqual(absent["event_battle_rating_status"]["evaluation"], 0)
            first_before = copy.deepcopy(next(p for p in players if p.get("user_info", {}).get("user_id") == 1))
            first_progress = await sm.progress(c, 1, self.rule)
            count = self.grant.await_count
            c.token = types.SimpleNamespace(user_id=2)
            request = self.request(room["id"])
            await sm.live_end(c, request)
            late = (await sm.end_room(c, request)).root
            self.assertEqual(late["event_battle_rating_status"]["evaluation"], -40)
            self.assertEqual(late["event_info"]["event_point_info"]["event_point"], 357)
            final = await sm.getroom(c, room["id"])
            self.assertEqual(
                next(p for p in json.loads(final["final_json"]) if p.get("user_info", {}).get("user_id") == 1),
                first_before,
            )
            self.assertEqual(await sm.progress(c, 1, self.rule), first_progress)
            second_progress = await sm.progress(c, 2, self.rule)
            self.assertEqual(second_progress["played"], 1)
            after = self.grant.await_count
            await sm.live_end(c, request)
            self.assertEqual(await sm.progress(c, 2, self.rule), second_progress)
            self.assertEqual(self.grant.await_count, after)
            self.assertGreaterEqual(after, count)

    async def test_wait_thirty_seconds_and_failure_keeps_others_live(self) -> None:
        self.mock_rewards()
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            room = await self.make_room(c, [None, None])
            await sm.gameover(c, self.request(room["id"], failed=True))
            waiting = await sm.getroom(c, room["id"])
            self.assertEqual(waiting["state"], "playing")
            self.assertEqual(waiting["end_deadline"], room["end_deadline"])
            c.token = types.SimpleNamespace(user_id=2)
            await sm.live_end(c, self.request(room["id"]))
            final = await sm.getroom(c, room["id"])
            self.assertEqual(final["state"], "final")
            failed = next(p for p in json.loads(final["final_json"]) if p.get("user_info", {}).get("user_id") == 1)
            self.assertEqual(failed["result"]["battle_rank"], 4)
            self.assertEqual(failed["event_battle_rating_status"]["evaluation"], -40)
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            room = await self.make_room(c, [None, None])
            await sm.live_end(c, self.request(room["id"]))
            waiting = await sm.getroom(c, room["id"])
            self.assertEqual(waiting["end_deadline"], sm.now() + 30)
            with unittest.mock.patch.object(sm, "now", return_value=waiting["end_deadline"]):
                final = await sm.advance(c, waiting)
            self.assertEqual(final["state"], "final")
            absent = next(p for p in json.loads(final["final_json"]) if p.get("user_info", {}).get("user_id") == 2)
            self.assertEqual(absent["event_battle_rating_status"]["evaluation"], 0)

    async def test_new_scoring_does_not_change_registered_event_or_recalculate_old_rooms(self) -> None:
        async with idol.BasicSchoolIdolContext() as c:
            before = await sm.ranking.register_event(c, self.rule)
            with unittest.mock.patch.dict(sm.SCORING, dict(revision="future-scoring-test")):
                after = await sm.ranking.register_event(c, self.rule)
            self.assertEqual(before, after)
            self.assertNotIn("scoring", json.loads(before["rules"]))

    async def test_four_zero_scores_share_first_and_use_frozen_entry_ratings(self) -> None:
        self.mock_rewards()
        async with idol.BasicSchoolIdolContext() as c:
            done = self.request(1).model_dump(exclude={"chat_id", "seed", "key"}) | dict(is_suspended=False)
            room = await self.make_room(c, [done] * 4)
            await sm.sql(c, "UPDATE sif006_progress SET rating=40000 WHERE user_id=1")
            final = await sm.advance(c, room)
            players = json.loads(final["final_json"])
            self.assertEqual([p["result"]["battle_rank"] for p in players], [1] * 4)
            self.assertEqual([p["event_battle_rating_status"]["evaluation"] for p in players], [80] * 4)
            self.assertEqual((await sm.progress(c, 1, self.rule))["rating"], 40080)
            again = await sm.advance(c, final)
            self.assertEqual(again, final)
            self.basic.assert_has_awaits(
                [unittest.mock.call(c, unittest.mock.ANY, unittest.mock.ANY, unittest.mock.ANY, unittest.mock.ANY)] * 4
            )
            self.assertEqual(self.basic.await_count, 4)

    async def test_disconnect_before_live_does_not_delay_remaining_player(self) -> None:
        self.mock_rewards()
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            room = await self.make_room(c, [None, None])
            await sm.sql(c, "UPDATE sif006_seat SET started_at=NULL WHERE room_id=:r AND user_id=2", r=room["id"])
            await sm.live_end(c, self.request(room["id"]))
            final = await sm.getroom(c, room["id"])
            self.assertEqual(final["state"], "final")
            self.assertEqual((await sm.progress(c, 2, self.rule))["rating"], 25000)

    async def test_confirmed_low_difficulty_fallback(self) -> None:
        for difficulty in (1, 2, 3):
            self.assertEqual(
                [
                    scoring.rating_delta(sm.SCORING, difficulty, 40000, [40000, 1000, 1000, 1000], 1, rank)
                    for rank in range(1, 5)
                ],
                [30, 10, -10, -30],
            )


def setUpModule():
    from tests import event_fixtures

    event_fixtures.install_resources()

from tests import event_fixtures
import copy
import hashlib
import json
import pathlib
import types
import unittest
import unittest.mock

import npps4.idol as idol
import npps4.system.score_match as sm
import npps4.system.score_match_play as play
import tests.test_score_match as base
import tests.test_score_match_scoring as fixtures


def note(t: float, position: int = 1, effect: int = 1, duration: float = 0) -> dict:
    return dict(timing_sec=t, position=position, effect=effect, effect_value=duration, notes_attribute=1, notes_level=1)


class RandomChartTest(unittest.TestCase):
    def test_release_guard_includes_20ms_and_survives_intervening_notes(self):
        for effect in (1, 3):
            for gap in (0, 4_000, 6_000, 20_000, 20_001):
                source = [note(1, effect=3, duration=(500_000 - gap) / 1_000_000), note(1.3)]
                if 6_000 <= gap <= 20_000:
                    source.append(note(1.497))
                source.append(note(1.5, effect=effect, duration=0.5 if effect == 3 else 0))
                sides = set()
                for seed in range(100):
                    out = play.randomize(source, seed)
                    sides.add((out[0]["position"] - 5) * (out[-1]["position"] - 5) < 0)
                self.assertEqual(sides, {True} if gap <= 20_000 else {True, False}, (effect, gap))

    def test_dual_hold_release_and_client_millisecond_chords(self):
        source = [note(1.0001, effect=3, duration=0.5), note(1.0008, effect=3, duration=1), note(1.505)]
        for seed in range(30):
            a, b, tap = [n["position"] for n in play.randomize(source, seed)]
            self.assertLess((a - 5) * (b - 5), 0)
            self.assertGreater((a - 5) * (tap - 5), 0)
            self.assertNotEqual(a, tap)
            released_pair = [source[0], dict(source[1], effect_value=0.5), note(1.505), note(1.505)]
            a, b, c, d = [n["position"] for n in play.randomize(released_pair, seed)]
            self.assertLess((c - 5) * (d - 5), 0)
            self.assertTrue({a, b}.isdisjoint({c, d}))
        with self.assertRaisesRegex(ValueError, "two hands at 1200 ms"):
            play.randomize(source[:2] + [note(1.2)], 0)

    def test_v1_seed_still_reproduces_original_positions(self):
        source = [note(1), note(2, effect=3, duration=0.5), note(2.2), note(2.506), note(3), note(3)]
        out = play.randomize(source, 42, "sm-new-random-v1")
        self.assertEqual([n["position"] for n in out], [2, 1, 8, 4, 4, 7])

    def test_dense_taps_alternate_and_hold_double_positions_are_randomized(self):
        source = [note(1), note(1.1), note(1.2), note(2, 1, 3, 1), note(2.3, 9), note(4, 1), note(4, 9)]
        original = copy.deepcopy(source)
        holds, doubles = set(), set()
        for seed in range(100):
            out = play.randomize(source, seed)
            self.assertEqual(out, play.randomize(source, seed))
            self.assertEqual(source, original)
            self.assertTrue((out[0]["position"] - 5) * (out[1]["position"] - 5) <= 0)
            self.assertLess((out[1]["position"] - 5) * (out[2]["position"] - 5), 0)
            self.assertNotEqual(out[3]["position"], 5)
            self.assertLess((out[3]["position"] - 5) * (out[4]["position"] - 5), 0)
            self.assertLess((out[5]["position"] - 5) * (out[6]["position"] - 5), 0)
            holds.add(out[3]["position"])
            doubles.add((out[5]["position"], out[6]["position"]))
            for before, after in zip(source, out):
                self.assertEqual(
                    {k: v for k, v in before.items() if k != "position"},
                    {k: v for k, v in after.items() if k != "position"},
                )
        self.assertGreater(len(holds), 4)
        self.assertGreater(len(doubles), 10)

    def test_merge_from_start_deduplicates_phases_and_does_not_mutate_registered_policy(self):
        original = json.loads(
            (pathlib.Path(sm.ROOT) / "tests/fixtures/events/score_match_rules.json").read_text("utf8")
        )
        unchanged = copy.deepcopy(original)
        policy = play.policy(original, sm.PLAY_OPTIONS, True)
        for d in range(1, 7):
            self.assertEqual(len(play.pool(policy, d, original["start"])), 12)
            self.assertEqual(play.pool(policy, d, original["start"]), play.pool(policy, d, original["phase2"]))
        repeated = copy.deepcopy(original)
        repeated["songs"] += [dict(s, phase=1) for s in original["songs"] if s["difficulty"] == 4]
        self.assertEqual(len(play.pool(play.policy(repeated, sm.PLAY_OPTIONS, True), 5, original["start"])), 12)
        self.assertEqual(original, unchanged)
        old = play.policy(original, sm.PLAY_OPTIONS, False)
        self.assertNotIn("5", old["lp"])

    def test_all_real_expert_charts_preserve_notes_and_avoid_collisions(self):
        for song in event_fixtures.score_match_rules()["songs"]:
            if song["difficulty"] != 4:
                continue
            source = json.loads(
                (pathlib.Path(sm.ROOT) / "resources/beatmaps" / song["notes_setting_asset"]).read_text("utf8")
            )
            for seed in range(30):
                out = play.randomize(source, seed)
                self.assertEqual(len(out), len(source))
                self.assertNotEqual([n["position"] for n in out], [n["position"] for n in source])
                active = []
                for before, after in zip(source, out):
                    self.assertTrue(1 <= after["position"] <= 9)
                    self.assertEqual(
                        {k: v for k, v in before.items() if k != "position"},
                        {k: v for k, v in after.items() if k != "position"},
                    )
                    t = after["timing_sec"]
                    active = [
                        n
                        for n in active
                        if n["timing_sec"] == t or n["effect"] == 3 and n["timing_sec"] + n["effect_value"] >= t
                    ]
                    self.assertNotIn(after["position"], [n["position"] for n in active], (song["name"], seed, t))
                    active.append(after)

    def test_unsupported_swing_never_silently_falls_back(self):
        with self.assertRaises(ValueError):
            play.randomize([note(1, effect=11)], 1)


class TechnicalRoomTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await base.ScoreMatchTest.asyncSetUp(self)
        # These star/TECHNICAL assertions describe the historical 12-song fixture,
        # not whichever event is selected by a deployment's config.toml.
        self.rule.clear()
        self.rule.update(
            json.loads((pathlib.Path(sm.ROOT) / "tests/fixtures/events/score_match_rules.json").read_text("utf8"))
        )
        self.rule["enabled"] = True
        self.enterContext(unittest.mock.patch.object(sm, "now", return_value=self.rule["start"] + 100))
        scoring = copy.deepcopy(sm.SCORING)
        scoring["event_instance"] = self.rule["instance"]
        self.enterContext(unittest.mock.patch.object(sm, "SCORING", scoring))

    async def test_technical_stars_use_native_chart_or_exact_expert_fallback(self):
        async with idol.BasicSchoolIdolContext() as c:
            c.raw_request_data = {"score_match_technical": 1}
            policy = await sm.play_policy(c, self.rule)
            charts = play.pool(policy, 5, self.rule["start"])
            expert = next(s for s in self.rule["songs"] if s["live_setting_id"] == 103 and s["difficulty"] == 4)
            self.assertEqual(expert["stage_level"], 10)
            self.assertEqual(next(s for s in charts if s["live_setting_id"] == 103)["stage_level"], 11)
            self.assertCountEqual([s["stage_level"] for s in charts], [9] * 7 + [10] * 4 + [11])
            # Future events may use another beatmap for the same track.
            variant = dict(expert, notes_setting_asset="custom-expert.json")
            other = await sm.play_policy(c, self.rule | {"songs": [variant]})
            self.assertEqual(play.pool(other, 5, self.rule["start"])[0]["stage_level"], 10)

    async def test_shared_chart_retry_gate_and_expert_cost(self):
        self.enterContext(unittest.mock.patch.dict(sm.technical_sessions, clear=True))
        players = {i: types.SimpleNamespace(id=i, energy=200, energy_full_time=0, over_max_energy=0) for i in (1, 2)}
        source = [note(1), note(1.1), note(1.2), note(3, 1, 3, 1), note(3.2, 9)]
        with (
            unittest.mock.patch.object(
                sm.user, "get_current", new=unittest.mock.AsyncMock(side_effect=lambda c: players[c.token.user_id])
            ),
            unittest.mock.patch.object(sm.user, "has_energy", side_effect=lambda u, cost: u.energy >= cost),
            unittest.mock.patch.object(
                sm.user, "sub_energy", side_effect=lambda u, cost: setattr(u, "energy", u.energy - cost)
            ),
            unittest.mock.patch.object(sm.live, "get_live_in_progress", new=unittest.mock.AsyncMock(return_value=None)),
            unittest.mock.patch.object(sm.live, "get_live_setting", new=unittest.mock.AsyncMock(return_value=None)),
            unittest.mock.patch.object(
                sm.live, "get_live_info", new=unittest.mock.AsyncMock(return_value=sm.Wire({"notes_list": source}))
            ),
            unittest.mock.patch.object(sm, "cheer", new=unittest.mock.AsyncMock(return_value=(100, []))),
            unittest.mock.patch.object(sm, "profile", new=unittest.mock.AsyncMock(return_value={})),
        ):
            async with idol.BasicSchoolIdolContext() as c:
                c.token = types.SimpleNamespace(user_id=1)
                c.token_text = "technical-login-one"
                c.raw_request_data = {"commandNum": "old", "timeStamp": 1}
                req = sm.MatchRequest(event_id=self.rule["event_id"], difficulty=5, lp_factor=1)
                self.assertNotIn(
                    5, [r["difficulty"] for r in (await sm.battle_info(c)).root[0]["event_battle_difficulty_m"]]
                )
                with self.assertRaises(idol.error.IdolError):
                    await sm.matching(c, req)
                c.raw_request_data = {"commandNum": "new1", "timeStamp": 1, "score_match_technical": 1}
                self.assertEqual(
                    [r["difficulty"] for r in (await sm.battle_info(c)).root[0]["event_battle_difficulty_m"]],
                    list(range(1, 7)),
                )
                policy = await sm.play_policy(c, self.rule)
                target = next(song["id"] for song in play.pool(policy, 5, sm.now()) if song["live_setting_id"] == 103)
                with unittest.mock.patch.object(
                    sm.secrets, "choice", side_effect=lambda ids: target if target in ids else ids[0]
                ):
                    first = await sm.matching(c, req)
                self.assertEqual(first.root["live_info"][0]["score_match_chart"]["stage_level"], 11)
                self.assertEqual((await sm.matching(c, req)).root, first.root)
                self.assertEqual(players[1].energy, 175)
                c.token = types.SimpleNamespace(user_id=2)
                c.token_text = "technical-login-two"
                c.raw_request_data = {"commandNum": "new2", "timeStamp": 1, "score_match_technical": 1}
                second = await sm.matching(c, req)
                self.assertEqual(first.root, second.root)
                self.assertEqual(players[2].energy, 175)
                room = await sm.getroom(c, first.root["event_battle_room_id"])
                snap = json.loads(room["snapshot"])
                self.assertEqual(snap["chart"]["notes_list"], play.randomize(source, snap["randomization"]["seed"]))
                self.assertEqual(
                    snap["randomization"]["chart_sha256"],
                    hashlib.sha256(sm.dump(snap["chart"]["notes_list"]).encode()).hexdigest(),
                )
                self.assertEqual(snap["scoring"]["pt_base"]["5"], 357)
                self.assertEqual(first.root["live_info"][0]["score_match_chart"]["random_flag"], 1)
                self.assertEqual(snap["rules"]["pt_failed"]["5"], 91)
                self.assertTrue(snap["chart"]["is_random"])
                self.assertEqual(source[0]["position"], 1)
                poll = sm.RoomRequest(event_id=req.event_id, event_battle_room_id=room["id"])
                for uid in (1, 2):
                    c.token = types.SimpleNamespace(user_id=uid)
                    await sm.start_wait(c, poll)
                with (
                    unittest.mock.patch.object(sm, "now", return_value=room["ready_deadline"]),
                    unittest.mock.patch.object(
                        sm.unit, "load_unit_deck", new=unittest.mock.AsyncMock(return_value=(None, list(range(1, 10))))
                    ),
                    unittest.mock.patch.object(
                        sm.unit,
                        "get_unit",
                        new=unittest.mock.AsyncMock(
                            side_effect=lambda ctx, uid: types.SimpleNamespace(user_id=ctx.token.user_id, active=True)
                        ),
                    ),
                    unittest.mock.patch.object(
                        sm.museum,
                        "get_museum_info_data",
                        new=unittest.mock.AsyncMock(return_value=types.SimpleNamespace(parameter=[])),
                    ),
                    unittest.mock.patch.object(
                        sm.NoGuestCalculator, "get_live_stats", new=unittest.mock.AsyncMock(return_value=sm.Wire({}))
                    ),
                ):
                    start = sm.StartRequest(
                        event_id=req.event_id, event_battle_room_id=room["id"], unit_deck_id=1, lp_factor=1
                    )
                    charts = []
                    for uid in (1, 2):
                        c.token = types.SimpleNamespace(user_id=uid)
                        response = await sm.live_start(c, start)
                        charts.append(response.root["live_list"][0]["live_info"])
                        self.assertEqual(response.root, (await sm.live_start(c, start)).root)
                    self.assertEqual(charts, [snap["chart"], snap["chart"]])
                # Finish the first room, remain on the event page, and enter
                # again without the per-request extension marker.
                fixtures.ScoringRoomTest.mock_rewards(self)
                for uid in (1, 2):
                    c.token = types.SimpleNamespace(user_id=uid)
                    failed = sm.EndRequest(
                        event_id=req.event_id,
                        event_battle_room_id=room["id"],
                        score_smile=0,
                        score_cute=0,
                        score_cool=0,
                        max_combo=0,
                        perfect_cnt=0,
                        great_cnt=0,
                        good_cnt=0,
                        bad_cnt=0,
                        miss_cnt=1,
                        remain_hp=0,
                    )
                    await sm.gameover(c, failed)
                receipt = (await sm.end_room(c, failed)).root
                classmates = [p for p in receipt["matching_user"] if p.get("is_npc")]
                self.assertEqual(len(classmates), 2)
                self.assertTrue(all(p["result"]["score_smile"] > 0 for p in classmates))
                c.token = types.SimpleNamespace(user_id=1)
                c.token_text = "technical-login-one"
                c.raw_request_data = {"commandNum": "second-song", "timeStamp": 2}
                self.assertIn(
                    5, [r["difficulty"] for r in (await sm.battle_info(c)).root[0]["event_battle_difficulty_m"]]
                )
                next_match = await sm.matching(c, req)
                self.assertNotEqual(first.root["event_battle_room_id"], next_match.root["event_battle_room_id"])
                self.assertEqual(players[1].energy, 150)
                self.assertEqual(next_match.root, (await sm.matching(c, req)).root)
                self.assertEqual(players[1].energy, 150)
                second_room = await sm.getroom(c, next_match.root["event_battle_room_id"])
                second_snap = json.loads(second_room["snapshot"])
                self.assertEqual(second_snap["randomization"]["algorithm"], play.VERSION)
                self.assertEqual(second_snap["npc_failure_score_base"], second_snap["song"]["s_rank_score"])


class TechnicalCapabilityTest(unittest.TestCase):
    def test_session_retains_support_but_never_transfers_to_another_login(self):
        with unittest.mock.patch.dict(sm.technical_sessions, clear=True):
            c = types.SimpleNamespace(token_text="login-one", raw_request_data={"score_match_technical": 1})
            self.assertTrue(sm.technical_capable(c))
            for body in ({}, b"{}", [], [{"module": "battle", "action": "battleInfo"}]):
                c.raw_request_data = body
                self.assertTrue(sm.technical_capable(c))
            c.token_text = "login-two"
            self.assertFalse(sm.technical_capable(c))
            c.raw_request_data = {"score_match_protocol": 1}
            self.assertFalse(sm.technical_capable(c))
            c.token_text = "login-one"
            for invalid in (0, True, "1", None):
                c.raw_request_data = {"score_match_technical": 1}
                self.assertTrue(sm.technical_capable(c))
                c.raw_request_data = {"score_match_technical": invalid}
                self.assertFalse(sm.technical_capable(c))
                c.raw_request_data = {}
                self.assertFalse(sm.technical_capable(c))

    def test_expiry_and_missing_token_do_not_keep_capability(self):
        with unittest.mock.patch.dict(sm.technical_sessions, clear=True):
            c = types.SimpleNamespace(token_text="login", raw_request_data={"score_match_technical": 1})
            with unittest.mock.patch.object(sm.time, "monotonic", return_value=10):
                self.assertTrue(sm.technical_capable(c))
            c.raw_request_data = {}
            with unittest.mock.patch.object(sm.time, "monotonic", return_value=10 + sm.TECHNICAL_SESSION_TTL):
                self.assertFalse(sm.technical_capable(c))
            c.token_text = None
            c.raw_request_data = {"score_match_technical": 1}
            self.assertTrue(sm.technical_capable(c))
            c.raw_request_data = {}
            self.assertFalse(sm.technical_capable(c))


def setUpModule():
    from tests import event_fixtures

    event_fixtures.install_resources()

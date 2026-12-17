"""Offline checks for the public-test pool, native metadata and fixed daily TECHNICAL."""

import ast
import contextlib
import copy
import json
import pathlib
import sqlite3
import types
import unittest

from npps4.system import score_match_play as play

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANDIDATE = ROOT / "tests/fixtures/events/score_match_public_test"


class PublicTestPoolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = json.loads((CANDIDATE / "score_match_rules.json").read_text("utf8"))
        cls.options = json.loads((ROOT / "tests/fixtures/events/score_match_play_options.json").read_text("utf8"))
        with contextlib.closing(
            sqlite3.connect((ROOT / "data/db/59.4/live.db_").as_uri() + "?mode=ro", uri=True)
        ) as db:
            cls.metadata = {
                (track, asset): (level, background)
                for track, asset, level, background in db.execute(
                    "SELECT live_track_id,notes_setting_asset,stage_level,asset_background_id "
                    "FROM live_setting_m WHERE difficulty=5"
                )
            }

    def effective(self) -> dict:
        effective = play.policy(self.rules, self.options, True)
        play.apply_technical_metadata(effective, self.metadata)
        return effective

    def test_final_table_difficulties_and_merged_phases(self) -> None:
        expected = {1, 13, 55, 214, 477, 476, 473, 655, 541, 442, 242, 286, 446, 509, 516, 3, 26, 19, 725}
        effective = self.effective()
        self.assertEqual({s["live_track_id"] for s in effective["songs"]}, expected)
        for difficulty in range(1, 7):
            pool = play.pool(effective, difficulty, self.rules["start"])
            tracks = {s["live_track_id"] for s in pool}
            wanted = expected - ({655, 19} if difficulty < 5 else {655} if difficulty == 5 else {725})
            self.assertEqual(tracks, wanted)
            self.assertEqual(len(pool), len(wanted))
            self.assertEqual(pool, play.pool(effective, difficulty, self.rules["phase2"]))

    def test_native_star_increases_also_switch_stage_background(self) -> None:
        effective = self.effective()
        experts = {s["live_track_id"]: s for s in effective["songs"] if s["difficulty"] == 4}
        raised = {}
        for song in play.pool(effective, 5, self.rules["start"]):
            if song.get("technical_fixed"):
                continue
            expert = experts[song["live_track_id"]]
            if song["stage_level"] > expert["stage_level"]:
                raised[song["live_track_id"]] = (
                    expert["stage_level"],
                    song["stage_level"],
                    song["asset_background_id"],
                )
        self.assertEqual(
            raised, {476: (10, 11, 32), 442: (10, 11, 32), 242: (10, 11, 32), 286: (10, 11, 32), 446: (9, 10, 10)}
        )

    def test_metadata_fallback_preserves_both_values_for_unmatched_source(self) -> None:
        song = copy.deepcopy(
            next(s for s in self.effective()["songs"] if s["live_track_id"] == 476 and s["difficulty"] == 5)
        )
        song.update(notes_setting_asset="different-chart.json", stage_level=10, asset_background_id=10)
        original = copy.deepcopy(song)
        play.apply_technical_metadata({"songs": [song]}, self.metadata)
        self.assertEqual(song, original)

    def test_soldier_is_fixed_and_not_rewritten_as_random(self) -> None:
        pool = play.pool(self.effective(), 5, self.rules["start"])
        song = next(s for s in pool if s["live_track_id"] == 19)
        self.assertEqual((song["stage_level"], song["asset_background_id"], song["random_flag"]), (11, 32, 0))
        self.assertEqual(song["notes_setting_asset"], "Live_0459.json")
        self.assertNotIn("random_algorithm", song)
        self.assertTrue(song["technical_fixed"])
        original = copy.deepcopy(song)
        play.apply_technical_metadata({"songs": [song]}, {(19, "Live_0459.json"): (12, 125)})
        self.assertEqual(song, original)

    def test_disabled_technical_filters_fixed_and_random_charts(self) -> None:
        for capability, options in [(False, self.options), (True, self.options | {"technical_enabled": False})]:
            effective = play.policy(self.rules, options, capability)
            self.assertFalse(any(s["difficulty"] == 5 for s in effective["songs"]))
            self.assertNotIn("5", effective["lp"])

    def test_fixed_chart_rejects_random_flags_and_alias_collisions(self) -> None:
        for patch in [{"random_flag": 1}, {"random_algorithm": play.VERSION}, {"id": self.rules["songs"][0]["id"]}]:
            rules = copy.deepcopy(self.rules)
            next(s for s in rules["songs"] if s.get("technical_fixed")).update(patch)
            with self.assertRaises(ValueError):
                play.policy(rules, self.options, True)

    def test_original_rule_and_cheer_roster_are_preserved(self) -> None:
        original = copy.deepcopy(self.rules)
        self.effective()
        self.assertEqual(self.rules, original)
        self.assertFalse(self.rules["enabled"])
        self.assertEqual(
            self.rules["cheer_units"],
            [
                {"unit_id": 2227, "amount": 20, "rank_max_amount": 20},
                {"unit_id": 2228, "amount": 20, "rank_max_amount": 20},
            ],
        )

    def test_all_source_beatmaps_and_randomized_notes_are_valid(self) -> None:
        for song in self.effective()["songs"]:
            notes = json.loads((ROOT / "resources/beatmaps" / song["notes_setting_asset"]).read_text("utf8"))
            self.assertEqual(len(notes), song["s_rank_combo"])
            self.assertTrue(all(1 <= n["position"] <= 9 for n in notes))
            if not song.get("random_algorithm"):
                continue
            for seed in range(30):
                result = play.randomize(notes, seed)
                self.assertEqual(len(notes), len(result))
                active = []
                for before, after in zip(notes, result):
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

    def test_matching_payload_includes_fixed_and_new_chart_metadata(self) -> None:
        # Run the production serializer without initializing the database service.
        tree = ast.parse((ROOT / "npps4/system/score_match.py").read_text("utf8"))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "match_wire")
        scope = {"json": json, "Any": object, "Wire": lambda root: types.SimpleNamespace(root=root)}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "match_wire", "exec"), scope)
        for song in self.effective()["songs"]:
            row = {"id": "test-room", "snapshot": json.dumps({"song": song})}
            chart = scope["match_wire"](row).root["live_info"][0]["score_match_chart"]
            self.assertEqual(chart["live_setting_id"], song["live_setting_id"])
            self.assertEqual(chart["stage_level"], song["stage_level"])
            self.assertEqual(chart["asset_background_id"], song["asset_background_id"])
            self.assertEqual(chart["random_flag"], song["random_flag"])


if __name__ == "__main__":
    unittest.main()

import collections
import copy
import itertools
import pathlib
import random
import unittest

from npps4.system.medley import archive
from npps4.system.medley import config
from npps4.system.medley import engine
from npps4.system.medley import song_guest


class FirstMedleyPointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = pathlib.Path(__file__).resolve().parents[1]
        cls.package, _ = archive.import_package(root / "tests/fixtures/events/medley_51376/jp-037.mfpack")

    def points(self, difficulties, arrangements=0, guest=0, yell=100, lp_factor=1):
        songs = []
        for i, difficulty in enumerate(difficulties):
            pool = [song for song in self.package.event.songs if song.difficulty == difficulty]
            songs.append(pool[i].model_dump())
        snapshot = {
            "package": self.package.snapshot(),
            "songs": songs,
            "arrangements": [{"effect": "pt", "value": arrangements}],
            "guest": {"pt_percent": guest},
            "yell_percent": yell,
            "lp_factor": lp_factor,
        }
        results = [{"score": song["score_s"], "max_combo": song["notes"]} for song in songs]
        return snapshot, results, engine.calculate_pt(snapshot, results)

    def test_expert_three_songs_round_once_with_independent_bonuses(self):
        # Only snapshotted per-song PT effects count in this version.
        for arrangement, guest, expected in [(0, 0, 1007), (10, 0, 1108), (10, 10, 1108)]:
            with self.subTest(arrangement=arrangement, guest=guest):
                _, _, result = self.points([4, 4, 4], arrangements=arrangement, guest=guest)
                self.assertEqual((result["base"], result["main_pt"]), (777, expected))
        for mode, expected in [([4], 241), ([4, 4], 500), ([4, 6], 641), ([6, 6, 6], 1200)]:
            self.assertEqual(self.points(mode)[2]["base"], expected)

    def test_mixed_difficulty_master_boundaries(self):
        snapshot, _, _ = self.points([1, 4, 6])
        for i in range(4):
            results = [{"score": s["score_limits"][i], "max_combo": s["combo_limits"][i]} for s in snapshot["songs"]]
            at = engine.calculate_pt(snapshot, results)
            self.assertEqual((at["score_rank"], at["combo_rank"]), (4 - i, 4 - i))
            below = copy.deepcopy(results)
            below[0]["score"] -= 1
            below[0]["max_combo"] -= 1
            before = engine.calculate_pt(snapshot, below)
            self.assertEqual((before["score_rank"], before["combo_rank"]), (5 - i, 5 - i))

    def test_pt_reward_cheer_roster_and_upgrade(self):
        event = self.package.event
        rewards = {r.threshold: r.item_id for r in event.rewards if r.kind == "unit"}
        self.assertEqual(
            {y.unit_id: (y.amount, y.rank_max_amount) for y in event.yell},
            {rewards[25000]: (10, 20), rewards[4500]: (5, 10)},
        )
        old = config.Package(event.model_copy(update={"yell": []}), self.package.rules)
        self.assertTrue(self.package.can_replace_guest_template(old))
        changed = config.Package(event.model_copy(update={"name": "different event"}), self.package.rules)
        self.assertFalse(changed.can_replace_guest_template(old))

    def test_position_pt_table(self):
        expected = {1: (31, 33, 35), 2: (72, 78, 84), 3: (126, 136, 146), 4: (241, 259, 277), 6: (382, 400, 418)}
        for count in (1, 2, 3):
            for order in itertools.product(expected, repeat=count):
                with self.subTest(order=order):
                    base = sum(expected[d][i] for i, d in enumerate(order))
                    result = self.points(order)[2]
                    self.assertEqual(result["base"], base)
                    self.assertEqual(result["main_pt"], (base * 120 * 108 + 5000) // 10000)

    def test_position_pt_frozen_previous_template(self):
        snapshot, results, fresh = self.points([1, 4, 6], lp_factor=4)
        self.assertEqual((fresh["base"], fresh["main_pt"]), (708, 3670))
        rules = self.package.rules.model_copy(update=dict(version=config.DISCOUNT_VERSION, position_base_pt={}))
        event = self.package.event.model_copy(
            update=dict(template_version=rules.version, template_sha256=config.digest(rules))
        )
        previous = config.Package(event, rules)
        self.assertTrue(self.package.can_replace_guest_template(previous))
        self.assertTrue(previous.can_replace_guest_template(self.package))
        snapshot["package"] = previous.snapshot()
        frozen = engine.calculate_pt(snapshot, results)
        self.assertEqual((frozen["base"], frozen["main_pt"]), (692, 3587))

    def test_lp_and_yell_precede_final_rounding(self):
        _, _, result = self.points([4, 4, 4], arrangements=10, yell=160, lp_factor=2)
        self.assertEqual(result["main_pt"], 3545)

    def test_encore_promotes_only_the_reached_main_chart_ranks(self):
        snap, _, _ = self.points([4, 4, 4])
        for index in (2, 3):
            results = [
                {"score": s["score_limits"][index] - 1, "max_combo": s["combo_limits"][index] - 1}
                for s in snap["songs"]
            ]
            base = engine.calculate_pt(snap, results)
            for score, combo in ((2, 2), (3, 2), (2, 3), (3, 3)):
                value = engine.calculate_pt(snap, results, {"score": score, "max_combo": combo})
                self.assertEqual(value["main_score"], base["main_score"])
                self.assertEqual(value["base"], base["base"])
                self.assertEqual(value["score_rank"], base["score_rank"] - int(score == 3))
                self.assertEqual(value["combo_rank"], base["combo_rank"] - int(combo == 3))
                self.assertEqual(value["main_pt"] > base["main_pt"], score == 3 or combo == 3)
        legacy = copy.deepcopy(snap)
        del legacy["package"]["rules"]["encore_counts_for_pt_rank"]
        rules = config.Rules.model_validate(legacy["package"]["rules"])
        legacy["package"]["event"]["template_sha256"] = config.digest(rules)
        self.assertEqual(engine.calculate_pt(legacy, results, {"score": 3, "max_combo": 3}), base)

    def test_pt_support_multiplies_only_main_pt(self):
        snapshot, results, _ = self.points([4, 4, 4], arrangements=10, yell=160, lp_factor=2)
        for bonus in (5, 10):
            snapshot["song_guests"] = [None, {"effect": "pt", "value": bonus}, {"effect": "coin", "value": 50}]
            result = engine.calculate_pt(snapshot, results)
            self.assertEqual(result["guest_percent"], 100 + bonus)
            self.assertEqual(result["main_pt"], round(777 * 2 * 1.2 * 1.08 * 1.1 * (1 + bonus / 100) * 1.6))

    def test_three_expert_grade_intervals(self):
        class Midpoint(random.Random):
            def random(self):
                return self.point

        rng = Midpoint(39)
        for upgraded, clear, other in [
            (False, [256, 498, 46], [617, 172, 11]),
            (True, [230, 518, 52], [595, 191, 14]),
        ]:
            counts = collections.defaultdict(collections.Counter)
            for i in range(800):
                rng.point = (i + 0.5) / 800
                for drop in engine.draw_expert_three_boxes(self.package.rules.drops, upgraded, rng):
                    counts[drop["source"]][drop["grade"]] += 1
            for source, expected in (("live_clear", clear), ("live_combo", other), ("live_rank", other)):
                self.assertEqual([counts[source][g] for g in ("bronze", "silver", "gold")], expected)

    def test_weighted_guest_intervals_and_no_repeats(self):
        class GuestRoll(random.Random):
            def random(self):
                return self.point

            def randrange(self, n):
                return self.ally if n == 3 else self.roll

        rng = GuestRoll(39)
        rng.ally = rng.roll = 0
        friends = [{"name": "test", "center_unit_info": {"unit_id": 1}}]
        counts = collections.Counter()
        for i in range(400):
            rng.point = (i + 0.5) / 400
            slots = song_guest.draw(3, self.package.rules.guest_rate, friends, 27, rng, weighted=True)
            counts[slots[0]["effect"]] += 1
            self.assertEqual(len({s["effect"] for s in slots}), 3)
        self.assertEqual(dict(counts), {"coin": 102, "box": 95, "score": 73, "skill": 73, "perfect": 30, "pt": 27})

        class BoxRoll(GuestRoll):
            def choices(self, population, weights, k):
                if "box" in population:
                    return ["box"]
                return super().choices(population, weights, k=k)

        boxes = BoxRoll(39)
        boxes.roll = 0
        grades = collections.Counter()
        for i in range(95):
            boxes.point = (i + 0.5) / 95
            (slot,) = song_guest.draw(1, 100, [], 27, boxes, weighted=True)
            grades[slot["grade"]] += 1
        self.assertEqual(dict(grades), {"bronze": 72, "silver": 18, "gold": 5})
        for rng.roll in range(100):
            (slot,) = song_guest.draw(1, self.package.rules.guest_rate, [], 27, rng, weighted=True)
            self.assertEqual(slot is not None, rng.roll < 50)
            for rng.ally in range(3):
                (slot,) = song_guest.draw(1, 100, friends, 27, rng, weighted=True)
                self.assertEqual(slot["bonus"]["friend_status"], int(rng.ally < 2))

    def test_guaranteed_support_removes_the_entire_box_category(self):
        rng = random.Random(39)
        effects, grades = set(), set()
        for _ in range(100):
            slots = song_guest.draw(3, 100, [], 27, rng)
            drawn = {slot["effect"] for slot in slots}
            self.assertEqual(len(drawn), 3)
            effects.update(drawn)
            grades.update(slot["grade"] for slot in slots if slot["effect"] == "box")
            self.assertTrue(all(slot["bonus"]["friend_status"] == 0 for slot in slots))
        self.assertEqual(effects, {"box", "coin", "score", "skill", "heal", "perfect"})
        self.assertEqual(grades, {"gold", "silver", "bronze"})
        self.assertEqual(song_guest.draw(3, 0, [], 27, rng), [None, None, None])

    def test_box_contents_keep_grade_and_category_odds(self):
        drops = self.package.rules.drops
        categories = {
            "gold": (5, [101, 13, 99, 98, 89]),
            "silver": (15, [2, 35, 79, 7, 9, 110, 158]),
            "bronze": (80, [4, 20, 376]),
        }
        rng = random.Random(51376)
        for grade, (factor, odds) in categories.items():
            pool = [d for d in drops if d.grade == grade]
            self.assertEqual([d.weight for d in pool], [v * factor for v in odds])
            self.assertEqual(sum(d.weight for d in pool), 400 * factor)
            for drop in pool:
                if drop.unit_pool:
                    self.assertEqual(len(drop.unit_pool), len(set(drop.unit_pool)))
                    actual = engine.draw_drop([drop], rng)
                    self.assertIn(actual["reward"]["item_id"], drop.unit_pool)
                    self.assertNotIn("unit_pool", actual)
        by_key = {d.reward.key: d for d in drops}
        self.assertEqual(by_key["silver.exp_material"].unit_pool, [89, 1024, 1072])
        self.assertEqual(by_key["gold.sr_support"].unit_pool, [383, 384, 385, 386])
        for grade in ("silver", "gold"):
            self.assertEqual(by_key[f"{grade}.r_training"].unit_pool, [28, 29, 30])
            self.assertEqual(by_key[f"{grade}.r_support"].unit_pool, [379, 380, 381, 382])
        for d in drops:
            if d.grade == "bronze":
                self.assertFalse({89, 382}.intersection(d.unit_pool))

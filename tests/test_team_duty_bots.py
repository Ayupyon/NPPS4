import copy
import unittest

from npps4.system import team_duty_bots as bots
from npps4.system import team_duty_rules as rules
from tests import test_team_duty as fixtures


class BotTest(unittest.TestCase):
    def setUp(self):
        self.song = fixtures.policy().songs[0].model_copy(update={"notes": 600})
        self.humans = [dict(microphones=10, score_per_note=1500, level=675)]

    def test_variation_legal_judgements_and_no_shared_input_mutation(self):
        original = copy.deepcopy(self.humans)
        profiles, scores, combos, mics = set(), set(), set(), set()
        for seed in range(50):
            result = bots.generate(self.song, self.humans, [2, 3, 4], seed=seed)
            self.assertEqual(result, bots.generate(self.song, self.humans, [2, 3, 4], seed=seed))
            self.assertEqual(len({r["bot_profile"]["center_unit_info"]["unit_id"] for r in result.values()}), 3)
            self.assertEqual(len({r["bot_profile"]["npc_info"]["name"] for r in result.values()}), 3)
            self.assertEqual({r["microphones"] for r in result.values()}, {8, 9, 10})
            for r in result.values():
                submission = rules.Submission.model_validate(r["bot_result"])
                submission.check_chart(self.song)
                self.assertFalse(submission.failed)
                self.assertLessEqual(submission.max_combo, submission.perfect + submission.great)
                profiles.add(r["bot_profile"]["center_unit_info"]["unit_id"])
                scores.add(submission.score)
                combos.add(submission.max_combo)
                mics.add(r["microphones"])
        self.assertEqual(self.humans, original)
        self.assertGreater(len(profiles), 9)
        self.assertGreater(len(scores), 50)
        self.assertIn(600, combos)
        self.assertGreater(len(combos), 3)

    def test_score_tracks_human_deck_strength_and_chart_length(self):
        normal = bots.generate(self.song, self.humans, [2], seed=1)[2]["bot_result"]["score"]
        stronger = copy.deepcopy(self.humans)
        stronger[0]["score_per_note"] *= 2
        doubled = bots.generate(self.song, stronger, [2], seed=1)[2]["bot_result"]["score"]
        self.assertAlmostEqual(doubled / normal, 2, places=5)
        short = self.song.model_copy(update={"notes": 300})
        scores = [bots.generate(short, self.humans, [2], seed=s)[2]["bot_result"]["score"] for s in range(50)]
        self.assertTrue(all(0.35 * normal < score < 0.7 * normal for score in scores))

    def test_public_and_private_missing_seats_and_extreme_microphones(self):
        for count in (1, 2, 3):
            for power in (1, 5, 10):
                humans = [dict(microphones=power, score_per_note=100, level=1)] * count
                result = bots.generate(self.song, humans, list(range(count + 1, 5)), seed=20)
                self.assertEqual(len(result), 4 - count)
                self.assertTrue(all(1 <= r["microphones"] <= 10 for r in result.values()))
        self.assertEqual(bots.generate(self.song, [], [], seed=0), {})

    def test_tiny_chart_and_score_ceiling(self):
        for notes in (1, 2, 3, 10):
            song = self.song.model_copy(update={"notes": notes})
            for seed in range(10):
                result = bots.generate(
                    song, [dict(microphones=10, score_per_note=10**12, level=2000)], [2], seed=seed
                )[2]
                rules.Submission.model_validate(result["bot_result"]).check_chart(song)
                self.assertEqual(result["bot_result"]["score"], 100000000)
                self.assertEqual(result["bot_profile"]["npc_info"]["level"], 1000)

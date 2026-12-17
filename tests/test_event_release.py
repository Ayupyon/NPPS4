import pathlib
import sqlite3
import tempfile
import unittest

from npps4.admin_api import event_release, events
from tools import reset_event_progress


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.schedule = dict(next_event_id=103, entries={})
        self.event = events.StoredEvent(
            k=0,
            team=1,
            name="Spring",
            focus=[50],
            multi=False,
            songs=[1],
            art=["a", "b"],
            revision=1,
            times=["2027-01-01T08:00", "2027-01-02T08:00", "2027-01-02T08:05", "2027-01-03T08:00"],
            rows=[[0, "10", "0", "general:3", "1"]],
        )
        self.entry = event_release.reserve(self.schedule, "a", self.event, 1)

    def test_utc_and_termination(self):
        self.assertEqual(self.entry["start_at"], 1798761600)
        now = self.entry["start_at"] + 60
        event_release.transitions(self.entry, "terminate", now)
        self.assertEqual(self.entry["settle_until"], now + 300)
        with self.assertRaises(ValueError):
            event_release.reserve(self.schedule, "a", self.event, now)

    def test_withdraw_and_republish(self):
        event_release.transitions(self.entry, "withdraw", 10)
        second = event_release.reserve(self.schedule, "a", self.event, 11)
        self.assertEqual((second["event_id"], second["revision"]), (103, 2))
        self.assertEqual(self.schedule["next_event_id"], 104)

    def test_overlap_and_unsupported(self):
        for k in (0, 5):
            with self.assertRaises(ValueError):
                event_release.reserve(self.schedule, "b", self.event.model_copy(update=dict(k=k)), 1)
        event_release.reserve(self.schedule, "c", self.event.model_copy(update=dict(k=2)), 1)

    def test_lock_and_extension(self):
        now = self.entry["start_at"]
        self.event.name = "Updated"
        event_release.reserve(self.schedule, "a", self.event, now)
        self.event.songs = [2]
        with self.assertRaises(ValueError):
            event_release.reserve(self.schedule, "a", self.event, now)

    def test_score_match_pool_and_reward_mapping(self):
        self.event.k = 1
        self.event.songs = [["0", "t1"], ["1", "t2"]]
        self.event.song_pool_mode = "phased"
        tracks = [
            dict(
                live_track_id=i, daily=False, charts=[dict(ac_flag=0, swing_flag=0, difficulty=1, live_difficulty_id=i)]
            )
            for i in (1, 2)
        ]
        self.assertEqual([s["phase"] for s in event_release.charts(self.event, tracks)], [0, 1])
        self.assertEqual(event_release.reward_tables(self.event)["point_rewards"][0]["items"][0]["type"], "GAME_COIN")


class CutoverTest(unittest.TestCase):
    def test_preview_reset_and_repeat(self):
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / "main.sqlite"
        backup = directory / "backup.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript(
                "CREATE TABLE mf_progress(id); INSERT INTO mf_progress VALUES(1); CREATE TABLE inventory(id); INSERT INTO inventory VALUES(2);"
            )
        self.assertEqual(reset_event_progress.reset(path), {"mf_progress": 1})
        reset_event_progress.reset(path, backup)
        with sqlite3.connect(backup) as copy:
            self.assertEqual(copy.execute("SELECT * FROM mf_progress").fetchall(), [(1,)])
        self.assertFalse(db.execute("SELECT * FROM mf_progress").fetchall())
        self.assertEqual(db.execute("SELECT * FROM inventory").fetchall(), [(2,)])
        with self.assertRaises(ValueError):
            reset_event_progress.reset(path, directory / "again")
        db.close()
        copy.close()

    def test_shared_receipts_and_non_event_lives_are_protected(self):
        directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / "main.sqlite"
        backup = directory / "backup.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript("""CREATE TABLE sif005_live(period_id);
            INSERT INTO sif005_live VALUES(NULL);
            CREATE TABLE sif005_receipt(response TEXT);
            INSERT INTO sif005_receipt VALUES('{"marathon_event_id":null}'),('{"marathon_event_id":2}'),('{"event_info":{}}');
            CREATE TABLE live_clear(live_difficulty_id INTEGER);
            INSERT INTO live_clear VALUES(123),(-100005),(-999999);
            CREATE TABLE sif005_period(id INTEGER);
            INSERT INTO sif005_period VALUES(1);""")
        with self.assertRaisesRegex(ValueError, "active lives"):
            reset_event_progress.reset(path, backup)
        self.assertFalse(backup.exists())
        with db:
            db.execute("DELETE FROM sif005_live")
        reset_event_progress.reset(path, backup)
        self.assertEqual(db.execute("SELECT * FROM sif005_receipt").fetchall(), [('{"marathon_event_id":null}',)])
        self.assertEqual(db.execute("SELECT * FROM live_clear").fetchall(), [(123,), (-999999,)])
        alias = directory / "alias"
        alias.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "already completed"):
            reset_event_progress.reset(alias)
        db.close()

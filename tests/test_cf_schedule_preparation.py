import contextlib
import csv
import datetime
import hashlib
import json
import pathlib
import sqlite3
import tempfile
import unittest
import unittest.mock
import zipfile

from npps4.system.events import resources
from npps4.system.events import schedule
from scripts import prepare_cf_0521_schedule as prepare

ROOT = pathlib.Path(__file__).resolve().parents[1]


class PreparationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = self.root / "resources/events"
        events.mkdir(parents=True)
        self.base = events / "schedule.json"
        self.base.write_text('{"schema_version":1,"events":[{"path":"disabled.json"}]}', encoding="utf-8")
        definition = pathlib.Path("resources/events/challenge_first_0521.json")
        (self.root / definition).write_bytes((ROOT / "tests/fixtures/events" / definition.name).read_bytes())
        self.start = datetime.datetime.fromisoformat("2026-12-10T12:38:48-08:00")

    def test_calendar_and_first_edition_agree(self) -> None:
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.executescript(
                "CREATE TABLE event_m(event_id, event_category_id, open_date, start_date, end_date, close_date);"
                "INSERT INTO event_m VALUES (69,4,'a','b','c','d'), (39,3,'a','b','c','d');"
            )
            raw = db.serialize()
        source = self.root / "common-assets.zip"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr(prepare.DB_NAME, prepare.encrypt(prepare.DB_NAME, raw))
        original = self.base.read_bytes()
        with unittest.mock.patch.object(prepare, "BASE_SHA256", hashlib.sha256(raw).hexdigest()):
            target = prepare.prepare(self.base, source, self.start, True)
        self.assertEqual(self.base.read_bytes(), original)
        [event] = schedule.load(target).events
        self.assertEqual(event.event_id, 69)
        self.assertEqual(event.window.start_at, int(self.start.timestamp()))
        with unittest.mock.patch.object(resources.config, "ROOT_DIR", str(self.root)):
            download = resources.challenge_download(event, [])
        assert download is not None
        filename, size = download
        path = self.root / "static" / filename
        self.assertEqual(size, path.stat().st_size)
        with zipfile.ZipFile(path) as archive, contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(prepare.decrypt(prepare.DB_NAME, archive.read(prepare.DB_NAME)))
            dates = db.execute("SELECT * FROM event_m WHERE event_id=69").fetchone()
            self.assertEqual(
                dates[2:], ("2026-12-11 05:38:48", "2026-12-11 05:38:48", "2026-12-21 05:38:48", "2026-12-26 05:38:48")
            )
            self.assertEqual(db.execute("SELECT start_date FROM event_m WHERE event_id=39").fetchone(), ("b",))
            package_id = event.options["entry_download"]["package_id"]
            name = f"config/pkg_005_{package_id}_info.json"
            self.assertEqual(json.loads(prepare.decrypt(name, archive.read(name)))["package_id"], package_id)
        songs = [song for course in event.rules.courses for pool in course.rounds for song in pool]
        with (ROOT / "docs/challenge-festival-charts.csv").open(encoding="utf-8-sig", newline="") as source_file:
            rows = list(csv.DictReader(source_file))
        self.assertEqual(len(songs), 160)
        self.assertEqual(
            [(song.live_difficulty_id, song.live_setting_id, song.chart_sha256) for song in songs],
            [(int(row["客户端谱面ID"]), int(row["设置ID"]), row["谱面SHA256"]) for row in rows],
        )
        with self.assertRaises(FileExistsError):
            prepare.prepare(self.base, source, self.start, True)

    def test_wrong_database_is_rejected_before_writing(self) -> None:
        source = self.root / "event_common.db_"
        source.write_bytes(prepare.encrypt(prepare.DB_NAME, b"wrong DB"))
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            prepare.prepare(self.base, source, self.start, False)
        self.assertEqual(list(self.base.parent.glob("cf-69-*")), [])

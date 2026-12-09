"""Deployment regression for the shared 51376 schedule; requires the 59.4 live master DB."""

import hashlib
import json
import pathlib
import tomllib
import unittest
import zipfile

from npps4.config import config
from npps4.system.events import schedule
from npps4.system.medley import archive
from npps4.system.medley import catalog

ROOT = pathlib.Path(config.ROOT_DIR)
EVENTS = ROOT / "resources/events"


class CurrentEventScheduleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.scheduler = schedule.load(EVENTS / "schedule.51376.json")

    def test_shared_sample_resolves_the_current_active_instances(self) -> None:
        sample = tomllib.loads((ROOT / "config.local-test.sample.toml").read_text("utf-8"))
        self.assertEqual(sample["gameplay"]["event_schedule"], "resources/events/schedule.51376.json")
        at_handoff = schedule.timestamp("2026-12-09T00:00:00-08:00")
        active = [event.event_id for event in self.scheduler.events if event.phase(at_handoff) == "active"]
        self.assertEqual(active, [39, 102])
        self.assertEqual(self.scheduler.get(102).instance_key, "team-duty-v050-test-r1")
        self.assertEqual(self.scheduler.get(11).phase(at_handoff), schedule.EventPhase.HIDDEN)

    def test_current_mf_v2_preserves_legacy_package_and_artwork(self) -> None:
        compiled = self.scheduler.get(39).rules
        legacy = catalog.load_package(EVENTS / "medley_51376/jp-037.json")
        packed, artwork = archive.import_package(EVENTS / "medley_51376/jp-037.mfpack")
        self.assertEqual(compiled.sha256, legacy.sha256)
        self.assertEqual(compiled.sha256, packed.sha256)
        self.assertEqual(self.scheduler.get(39).instance_key, packed.event.historical_period)
        self.assertEqual(set(artwork), set(compiled.event.assets.files))
        self.assertEqual(len(compiled.event.songs), 140)

    def test_current_team_duty_download_archive_matches_manifest(self) -> None:
        manifest = json.loads((EVENTS / "team_duty_content.json").read_text("utf-8"))
        path = ROOT / "static" / manifest["zip_path"]
        self.assertEqual(path.stat().st_size, manifest["zip_size"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), manifest["zip_sha256"])
        with zipfile.ZipFile(path) as bundle:
            for name, digest in manifest["files"].items():
                with self.subTest(asset=name):
                    self.assertEqual(hashlib.sha256(bundle.read(name)).hexdigest(), digest)

"""Exercise Medley artwork through preview, publication, and compiled releases."""

import base64
import contextlib
import datetime
import hashlib
import io
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import unittest
import unittest.mock

import fastapi
import fastapi.testclient
import PIL.Image

import npps4.admin_api.catalog_store
import npps4.admin_api.event_release
import npps4.admin_api.events
import npps4.admin_api.song_store
import npps4.config.config
import npps4.static_assets.compile_events
import npps4.static_assets.compiler
import npps4.static_assets.overlay_store
import npps4.static_assets.previews
import npps4.system.events.schedule
import npps4.system.events.simplified
import npps4.system.medley.config
import tests.test_event_scheduler

IDENTITY = "a" * 32
CSRF = {"X-Requested-With": "XMLHttpRequest"}
ROOT = pathlib.Path(__file__).resolve().parents[1]


def image(color: str) -> bytes:
    output = io.BytesIO()
    PIL.Image.new("RGBA", (1380, 640), color).save(output, format="PNG")
    return output.getvalue()


class MedleySnapshotArtworkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.base = self.root / "base"
        self.compiled = self.root / "compiled"
        events_dir = self.base / "events"
        songs_dir = self.base / "songs"
        (events_dir / "presets/medley_festival").mkdir(parents=True)
        (songs_dir / "beatmaps").mkdir(parents=True)
        self.live = songs_dir / "live.db_"
        tests.test_event_scheduler._create_live_db(self.live)
        shutil.copyfile(ROOT / "resources/beatmaps/Live_0001.json", songs_dir / "beatmaps/Live_0001.json")
        preset_path = ROOT / "tests/fixtures/events/presets/medley_default.json"
        self.preset = json.loads(preset_path.read_bytes())
        (events_dir / "presets/medley_festival/default.json").write_bytes(preset_path.read_bytes())
        for name, data in (
            ("installed.json", {"entries": {}, "next_event_id": 103}),
            ("schedule.json", {"schema_version": 1, "events": []}),
            ("event_home.json", {"bindings": {}}),
            ("event_presentation.json", {"schema_version": 1, "bindings": {}, "releases": {}}),
        ):
            (events_dir / name).write_text(json.dumps(data), encoding="utf-8")
        with contextlib.closing(sqlite3.connect(events_dir / "event_catalog.sqlite")) as db, db:
            db.executescript("""
                CREATE TABLE events (event_id TEXT, c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, c12, c13, c14, c15, c16);
                CREATE TABLE event_details (event_id TEXT, c1, c2, c3, c4, c5);
                CREATE TABLE event_assets (event_id TEXT, c1, c2, c3, c4, c5, c6);
                CREATE TABLE templates (template_id TEXT PRIMARY KEY, kind, revision, source, template_json, builtin_json);
            """)
        with contextlib.closing(sqlite3.connect(self.live)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""
                SELECT s.*, n.live_difficulty_id FROM live_setting_m AS s
                JOIN normal_live_m AS n USING (live_setting_id) WHERE s.live_track_id BETWEEN 10 AND 32
                ORDER BY s.live_setting_id
            """).fetchall()
        tracks = {}
        for row in rows:
            track = tracks.setdefault(row["live_track_id"], {"live_track_id": row["live_track_id"], "charts": []})
            track["charts"].append(dict(row))
        self.tracks = list(tracks.values())
        start = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))) + datetime.timedelta(days=3)
        self.event = {
            "k": 2,
            "team": 1,
            "multi": False,
            "focus": [1004],
            "name": "Medley artwork test",
            "songs": list(tracks),
            "times": [(start + datetime.timedelta(days=n)).strftime("%Y-%m-%dT%H:%M") for n in (0, 7, 8, 9)],
            "rows": [[0, "100", "0", "u1004", "1"], [1, "1", "100", "general:3", "1"]],
            "rules": {"encore_enabled": False},
        }
        self.art = {"banner": image("red"), "background": image("blue")}
        self.digests = {role: hashlib.sha256(content).hexdigest() for role, content in self.art.items()}
        self.assertNotEqual(self.digests["banner"], self.digests["background"])
        settings = npps4.config.config
        for name, value in (
            ("get_base_assets_directory", self.base),
            ("get_compiled_assets_directory", self.compiled),
            ("get_overlay_db_path", self.root / "overlays.sqlite"),
            ("get_restart_token_file", None),
            ("get_npps4_health_url", ""),
        ):
            self.enterContext(unittest.mock.patch.object(settings, name, return_value=value))
        local = {"templates": {}, "presets": {"medley_festival": self.preset}, "reward_references": {"prizes": []}}
        self.enterContext(
            unittest.mock.patch.object(npps4.admin_api.catalog_store, "event_summaries", return_value=local)
        )
        self.enterContext(
            unittest.mock.patch.object(npps4.admin_api.events, "active_items", return_value={"general:3"})
        )
        self.enterContext(
            unittest.mock.patch.object(npps4.admin_api.events, "selected_units", return_value={"1004": [0, "SR"]})
        )
        self.enterContext(
            unittest.mock.patch.object(npps4.admin_api.song_store, "event_tracks", return_value=self.tracks)
        )
        self.enterContext(unittest.mock.patch.object(npps4.static_assets.previews, "rebuild_staged_previews"))
        references = ({"1004": [0, "SR"]}, {"general:3"}, [], {"jpRewards": {}, "prizes": []}, {})
        self.enterContext(
            unittest.mock.patch.object(npps4.static_assets.compile_events, "_references", return_value=references)
        )
        self.enterContext(
            unittest.mock.patch.object(
                npps4.static_assets.compile_events,
                "_tracks",
                return_value=(self.live, songs_dir / "beatmaps", self.tracks),
            )
        )
        app = fastapi.FastAPI()
        app.include_router(npps4.admin_api.events.create_router(), prefix="/api/v1")
        self.client = self.enterContext(fastapi.testclient.TestClient(app))
        self.store = npps4.static_assets.overlay_store.OverlayStore()

    def publish(self) -> dict:
        saved = self.client.put(
            "/api/v1/events",
            headers=CSRF,
            json={
                "expected_revision": 0,
                "id": IDENTITY,
                "event": self.event,
                "images": [base64.b64encode(self.art[role]).decode() for role in ("banner", "background")],
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        preview = self.client.post(f"/api/v1/events/{IDENTITY}/preview", headers=CSRF, json={"expected_revision": 1})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(self.store.get_meta("staged_revision"), 1)
        presentation = preview.json()["runtime"]["presentation"]
        self.assertEqual(presentation["banner"], "assets/banner.png")
        self.assertEqual(presentation["background"], "assets/background.png")
        self.assertEqual(presentation["title"], presentation["banner"])
        self.assertEqual(presentation["files"], {f"assets/{role}.png": digest for role, digest in self.digests.items()})
        published = self.client.post(f"/api/v1/events/{IDENTITY}/publish", headers=CSRF, json={"expected_revision": 1})
        self.assertEqual(published.status_code, 200, published.text)
        return preview.json()

    def check_release(self, release: pathlib.Path) -> None:
        event_dir = release / f"definitions/{IDENTITY}"
        schedule = json.loads((release / "schedule.json").read_bytes())
        self.assertEqual(schedule["events"][0]["path"], f"definitions/{IDENTITY}/runtime.json")
        runtime = json.loads((event_dir / "runtime.json").read_bytes())
        presentation = runtime["presentation"]
        self.assertEqual(presentation["title"], presentation["banner"])
        self.assertEqual(
            presentation["files"], {presentation[role]: self.digests[role] for role in ("banner", "background")}
        )
        for role, expected in self.art.items():
            self.assertEqual((event_dir / f"assets/{role}.png").read_bytes(), expected)
        compiled = npps4.system.events.simplified.compile_event(
            runtime, event_dir, live_database=self.live, beatmaps_dir=self.base / "songs/beatmaps"
        )
        self.assertEqual(compiled.rules.event.assets.files, presentation["files"])

    def test_preview_and_published_compilation_use_distinct_images(self) -> None:
        self.publish()
        output = npps4.static_assets.compile_events.compile_events(
            self.base,
            self.root / "output/events",
            self.store.list_entries("events"),
            self.store.get_blob,
            "generation",
            next_event_id=self.store.get_meta("next_event_id"),
        )
        self.check_release(output)

    @unittest.skipIf(os.name == "nt", "Global Apply needs directory symlinks")
    def test_global_apply_activates_published_medley(self) -> None:
        self.publish()
        result = npps4.static_assets.compiler.apply_overlays(self.store, 2, health_url="")
        self.assertEqual(result["modules"], ["events"])
        self.assertFalse(self.store.get_status()["pending_apply"])
        self.check_release(self.compiled / "current/events")
        with unittest.mock.patch.object(
            npps4.system.events.simplified, "_live_database", side_effect=lambda path: sqlite3.connect(self.live)
        ), unittest.mock.patch.object(
            npps4.system.events.simplified,
            "chart_bytes",
            side_effect=lambda setting, beatmaps_dir=None: (
                self.base / "songs/beatmaps" / setting["notes_setting_asset"]
            ).read_bytes(),
        ):
            schedule = npps4.system.events.schedule.load(self.compiled / "current/events/schedule.json")
        self.assertEqual(
            schedule.by_key[IDENTITY].rules.event.assets.title, schedule.by_key[IDENTITY].rules.event.assets.banner
        )

    def test_apply_rejects_missing_pinned_artwork_before_activation(self) -> None:
        self.publish()
        publication = self.store.get_entry("events", "publication", IDENTITY)
        del publication["payload"]["snapshot"]["document"]["art"]["background"]
        self.store.apply_mutations(2, upserts=[publication])
        with self.assertRaisesRegex(npps4.static_assets.compiler.ApplyError, "Overlay compilation failed"):
            npps4.static_assets.compiler.apply_overlays(self.store, 3, health_url="")
        self.assertFalse((self.compiled / "current").exists())
        self.assertTrue(self.store.get_status()["pending_apply"])

    def test_invalid_artwork_roles_and_package_paths_are_rejected(self) -> None:
        self.publish()
        stored = self.store.get_entry("events", "event", IDENTITY)["payload"]
        event = npps4.admin_api.catalog_store._staged_event(IDENTITY, stored)
        publication = self.store.get_entry("events", "publication", IDENTITY)["payload"]
        compile_snapshot = npps4.admin_api.event_release.compile_snapshot
        for art in (
            {"banner": self.art["banner"]},
            {"background": self.art["background"]},
            self.art | {"../escape.png": self.art["banner"]},
            {"assets/../banner.png": self.art["banner"], "background": self.art["background"]},
        ):
            with self.subTest(art=list(art)), self.assertRaises(ValueError):
                compile_snapshot(IDENTITY, event, publication, self.preset, self.tracks, art, live_database=self.live)
        assets = npps4.system.medley.config.Assets
        for bad in ("assets/../escape.png", "/assets/escape.png", "assets\\escape.png", "assets/escape:1.png"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                assets.model_validate(
                    {"background": bad, "banner": bad, "title": bad, "bgm_id": 0, "files": {bad: "0" * 64}}
                )
        with self.assertRaises(ValueError):
            assets.model_validate(
                {
                    "background": "assets/missing.png",
                    "banner": "assets/banner.png",
                    "title": "assets/banner.png",
                    "bgm_id": 0,
                    "files": {"assets/banner.png": "0" * 64},
                }
            )

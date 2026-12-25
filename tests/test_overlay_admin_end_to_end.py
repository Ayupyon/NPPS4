"""Exercise all staged domains through HTTP, activation, gameplay reads, and rollback."""

import base64
import contextlib
import datetime
import io
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import fastapi.testclient
import PIL.Image

import npps4.admin_api.app
import npps4.admin_api.auth
import npps4.config.config
import npps4.config.data
import npps4.download.event_presentation
import npps4.system.item_catalog
import npps4.system.song_catalog
import npps4.system.unit_catalog
import tests.song_overlay_fixtures

RELEASE = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources"
CSRF = {"X-Requested-With": "XMLHttpRequest"}


@unittest.skipUnless((RELEASE / "SHA256SUMS").is_file(), "real v59.4.0 resources release is unavailable")
class OverlayAdminEndToEndTest(unittest.TestCase):
    def test_http_staging_apply_gameplay_export_and_rollback(self) -> None:
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cache, compiled = root / "cache", root / "compiled"
        command = [
            sys.executable,
            "-m",
            "npps4.static_assets.fetch",
            "resources",
            "--tag",
            "v59.4.0-resources",
            "--from-dir",
            str(RELEASE),
            "--dest",
            str(cache),
        ]
        installed = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        base = cache / "current"
        self.assertTrue(base.is_symlink())
        database = root / "overlays.sqlite"
        main = root / "main.sqlite"
        with contextlib.closing(sqlite3.connect(main)) as connection, connection:
            connection.executescript("""
                CREATE TABLE unit (user_id INTEGER, unit_id INTEGER);
                CREATE TABLE item (user_id INTEGER, item_id INTEGER, amount INTEGER);
                CREATE TABLE recovery_item (user_id INTEGER, item_id INTEGER, amount INTEGER);
                CREATE TABLE live_clear (live_difficulty_id INTEGER);
                CREATE TABLE normal_live_unlock (live_track_id INTEGER);
                CREATE TABLE live_replay (live_difficulty_id INTEGER);
            """)
        config = npps4.config.config
        for name, value in (
            ("get_base_assets_directory", base),
            ("get_compiled_assets_directory", compiled),
            ("get_overlay_db_path", database),
            ("get_restart_token_file", None),
            ("get_npps4_health_url", ""),
        ):
            self.enterContext(unittest.mock.patch.object(config, name, return_value=value))
        password = npps4.admin_api.auth.hash_password("e2e-admin")
        settings = npps4.config.data._AdminAPI(
            admin_password_hash=password, cookie_secure=False, auto_start_collector=False
        )
        client = self.enterContext(
            fastapi.testclient.TestClient(
                npps4.admin_api.app.create_app(settings, database_url=f"sqlite+aiosqlite:///{main}")
            )
        )
        self.assertEqual(client.post("/api/v1/auth/login", json={"password": "e2e-admin"}).status_code, 200)
        initial = client.post("/api/v1/overlays/apply", json={"expected_revision": 0}, headers=CSRF)
        self.assertEqual(initial.status_code, 200, initial.text)
        baseline_snapshot = initial.json()["snapshot_id"]
        rules = json.loads((base / "units/editor-rules.json").read_bytes())["units"]
        identity = next(int(key) for key, value in rules.items() if value[3] == 500 and int(key) != 3989)
        original = client.get(f"/api/v1/members/{identity}/overrides").json()["original"]
        override = client.put(
            f"/api/v1/members/{identity}/overrides",
            headers=CSRF,
            json={
                "expected_revision": 0,
                "document": {"unitId": identity, "changes": {"stat.1": rules[str(identity)][4][1] + 10}},
            },
        )
        self.assertEqual(override.status_code, 200, override.text)
        options = json.loads((base / "units/custom-rules.json").read_bytes())
        base_id = options["bases"]["R.Pure"]
        cap = rules[str(base_id)][3]
        artwork = io.BytesIO()
        PIL.Image.new("RGBA", (512, 720), (20, 40, 60, 255)).save(artwork, format="PNG")
        encoded_artwork = base64.b64encode(artwork.getvalue()).decode()
        member = {
            "name": "HTTP custom member",
            "title": "",
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "baseId": base_id,
            "growth": {"mode": "original", "curve": 1, "levels": [1, cap], "edits": {}},
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "changes": {},
            "art": {"main": encoded_artwork},
        }
        custom = client.post("/api/v1/members/custom", json={"expected_revision": 1, "document": member}, headers=CSRF)
        self.assertEqual(custom.status_code, 200, custom.text)
        custom_id = custom.json()["id"]
        raw = client.get(f"/api/v1/members/custom/{custom_id}/art/main")
        self.assertEqual(raw.content, artwork.getvalue())
        preview = client.get(f"/api/v1/previews/units/custom/{custom_id}/assets/main.png")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.headers["x-asset-source"], "staged-previews")
        item = client.post(
            "/api/v1/items/recovery",
            headers=CSRF,
            json={
                "expected_revision": 2,
                "document": {
                    "item": {
                        "name": "HTTP candy",
                        "recovery_type": 1,
                        "recovery_value": 50,
                        "description": "Restore LP",
                    }
                },
            },
        )
        self.assertEqual(item.status_code, 201, item.text)
        item_id = item.json()["item_id"]
        track = tests.song_overlay_fixtures.track(10001, 50001, 50001, "special")
        chart_name = track["settings"][0]["notes_setting_asset"]
        song = client.post(
            "/api/v1/songs",
            headers=CSRF,
            json={
                "expected_revision": 3,
                "track": track,
                "chart_uploads": {chart_name: [tests.song_overlay_fixtures.NOTE]},
            },
        )
        self.assertEqual(song.status_code, 201, song.text)
        event_artwork = io.BytesIO()
        PIL.Image.new("RGB", (1380, 640), "purple").save(event_artwork, format="PNG")
        event_image = base64.b64encode(event_artwork.getvalue()).decode()
        start = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))) + datetime.timedelta(days=3)
        times = [(start + datetime.timedelta(days=offset)).strftime("%Y-%m-%dT%H:%M") for offset in (0, 7, 8, 9)]
        event_id = "e" * 32
        event = {
            "k": 1,
            "team": 1,
            "multi": False,
            "focus": [custom_id],
            "name": "HTTP private draft",
            "songs": [["0", "t10001"]],
            "song_pool_mode": "merged",
            "times": times,
            "rows": [[0, "100", "0", f"u{custom_id}", "1"], [1, "1", "100", f"recovery:{item_id}", "1"]],
        }
        saved = client.put(
            "/api/v1/events",
            headers=CSRF,
            json={"expected_revision": 4, "id": event_id, "event": event, "images": [event_image, event_image]},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        status = client.get("/api/v1/overlays/status").json()
        self.assertTrue(status["pending_apply"])
        self.assertEqual(status["dirty_domains"], ["events", "items", "songs", "units"])
        expected_schedule = (base / "events/schedule.json").read_bytes()
        applied = client.post("/api/v1/overlays/apply", json={"expected_revision": 5}, headers=CSRF)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["modules"], ["events", "items", "songs", "units"])
        release = (compiled / "current").resolve()
        self.assertFalse(any(path.is_symlink() for path in release.rglob("*")))
        self.assertEqual((release / "events/schedule.json").read_bytes(), expected_schedule)
        presentations = npps4.download.event_presentation.get_store(base)
        self.assertEqual(presentations.catalog.resolve(), release / "events/event_presentation.json")
        self.assertNotIn(event_id, presentations.read_catalog()["bindings"])
        unit_db = npps4.system.unit_catalog.get_unit_db_path()
        item_db = npps4.system.item_catalog.get_item_db_path()
        song_db = npps4.system.song_catalog.get_live_db_path()
        self.assertEqual(unit_db, release / "units/unit.db_")
        self.assertEqual(item_db, release / "items/item.db_")
        self.assertEqual(song_db, release / "songs/live.db_")
        chart = npps4.system.song_catalog.get_beatmap_path(chart_name)
        self.assertEqual(chart, release / "songs/beatmaps" / chart_name)
        self.assertEqual(json.loads(chart.read_bytes()), [tests.song_overlay_fixtures.NOTE])
        self.assertEqual(
            npps4.system.item_catalog.get_metadata().documents["recovery"][str(item_id)]["item"]["name"], "HTTP candy"
        )
        with contextlib.closing(sqlite3.connect(unit_db)) as connection:
            changed = connection.execute("SELECT smile_max FROM unit_m WHERE unit_id=?", (identity,)).fetchone()[0]
            self.assertNotEqual(changed, original["native"]["smile_max"])
            self.assertIsNotNone(connection.execute("SELECT 1 FROM unit_m WHERE unit_id=?", (custom_id,)).fetchone())
        with contextlib.closing(sqlite3.connect(item_db)) as connection:
            self.assertEqual(
                connection.execute("SELECT name FROM recovery_item_m WHERE recovery_item_id=?", (item_id,)).fetchone(),
                ("HTTP candy",),
            )
        with contextlib.closing(sqlite3.connect(song_db)) as connection:
            self.assertIsNotNone(connection.execute("SELECT 1 FROM live_track_m WHERE live_track_id=10001").fetchone())
        with contextlib.closing(sqlite3.connect(release / "events/event_catalog.sqlite")) as connection:
            self.assertEqual(
                connection.execute("SELECT state FROM events WHERE event_id=?", (event_id,)).fetchone(),
                ("unpublished",),
            )
        backup = client.get("/api/v1/overlays/export")
        self.assertEqual(backup.status_code, 200)
        backup_path = root / "backup.sqlite"
        backup_path.write_bytes(backup.content)
        with contextlib.closing(sqlite3.connect(backup_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM overlay_entries").fetchone(), (5,))
        rolled_back = client.post(
            "/api/v1/overlays/rollback", json={"expected_revision": 5, "snapshot_id": baseline_snapshot}, headers=CSRF
        )
        self.assertEqual(rolled_back.status_code, 200, rolled_back.text)
        self.assertEqual(rolled_back.json()["modules"], [])
        self.assertEqual(npps4.system.unit_catalog.get_unit_db_path(), (base / "units/unit.db_").resolve())
        self.assertEqual(npps4.system.item_catalog.get_item_db_path(), (base / "items/item.db_").resolve())
        self.assertEqual(npps4.system.song_catalog.get_live_db_path(), (base / "songs/live.db_").resolve())
        self.assertIsNone(npps4.system.song_catalog.get_beatmap_path(chart_name))
        self.assertNotIn(str(item_id), npps4.system.item_catalog.get_metadata().documents["recovery"])
        self.assertEqual(presentations.catalog.resolve(), (base / "events/event_presentation.json").resolve())
        self.assertFalse(client.get("/api/v1/overlays/status").json()["pending_apply"])
        with contextlib.closing(sqlite3.connect(npps4.system.unit_catalog.get_unit_db_path())) as connection:
            self.assertEqual(
                connection.execute("SELECT smile_max FROM unit_m WHERE unit_id=?", (identity,)).fetchone()[0],
                original["native"]["smile_max"],
            )
            self.assertIsNone(connection.execute("SELECT 1 FROM unit_m WHERE unit_id=?", (custom_id,)).fetchone())
        with contextlib.closing(sqlite3.connect(npps4.system.item_catalog.get_item_db_path())) as connection:
            self.assertIsNone(
                connection.execute("SELECT 1 FROM recovery_item_m WHERE recovery_item_id=?", (item_id,)).fetchone()
            )
        with contextlib.closing(sqlite3.connect(npps4.system.song_catalog.get_live_db_path())) as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM live_track_m WHERE live_track_id=10001").fetchone())

"""Shared isolated local Admin API fixtures backed by a real base release."""

import base64
import contextlib
import datetime
import io
import json
import pathlib
import sqlite3
import tempfile
import unittest
import unittest.mock
import zipfile

import fastapi.testclient
import PIL.Image

import npps4.admin_api.app
import npps4.admin_api.auth
import npps4.admin_api.item_store
import npps4.config.config
import npps4.config.data
import npps4.static_assets.overlay_store
import tests.song_overlay_fixtures

RELEASE = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
PASSWORD = "local-overlay-tests"


def png(width: int, height: int, color: str = "red") -> str:
    stream = io.BytesIO()
    PIL.Image.new("RGBA", (width, height), color).save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


class LocalAdminCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if not all((RELEASE / f"{module}-bundle.zip").is_file() for module in ("units", "items", "songs", "events")):
            raise unittest.SkipTest("real base resource bundles are unavailable")
        cls.base_temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.base_temporary.cleanup)
        cls.base = pathlib.Path(cls.base_temporary.name).resolve() / "base"
        for module in ("units", "items", "songs", "events"):
            with zipfile.ZipFile(RELEASE / f"{module}-bundle.zip") as archive:
                archive.extractall(cls.base / module)
        cls.rules = json.loads((cls.base / "units/editor-rules.json").read_bytes())
        cls.custom_rules = json.loads((cls.base / "units/custom-rules.json").read_bytes())
        cls.password = npps4.admin_api.auth.hash_password(PASSWORD)

    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.main = self.root / "main.sqlite"
        self.database = self.root / "overlays.sqlite"
        self.compiled = self.root / "compiled"
        self.stop_path = self.root / "event-stops.json"
        with contextlib.closing(sqlite3.connect(self.main)) as connection, connection:
            connection.executescript("""
                CREATE TABLE unit (user_id INTEGER, unit_id INTEGER);
                CREATE TABLE item (user_id INTEGER, item_id INTEGER, amount INTEGER);
                CREATE TABLE recovery_item (user_id INTEGER, item_id INTEGER, amount INTEGER);
                CREATE TABLE live_clear (live_difficulty_id INTEGER);
                CREATE TABLE normal_live_unlock (live_track_id INTEGER);
                CREATE TABLE live_replay (live_difficulty_id INTEGER);
            """)
        for name, value in (
            ("get_base_assets_directory", self.base),
            ("get_compiled_assets_directory", self.compiled),
            ("get_overlay_db_path", self.database),
            ("get_restart_token_file", None),
            ("get_npps4_health_url", ""),
            ("event_stops", self.stop_path),
        ):
            self.enterContext(unittest.mock.patch.object(npps4.config.config, name, return_value=value))
        self.enterContext(
            unittest.mock.patch.object(npps4.admin_api.item_store, "server_data", return_value={"secretbox_data": []})
        )
        self.store = npps4.static_assets.overlay_store.OverlayStore()
        settings = npps4.config.data._AdminAPI(
            admin_password_hash=self.password, cookie_secure=False, auto_start_collector=False
        )
        self.client = self.enterContext(
            fastapi.testclient.TestClient(
                npps4.admin_api.app.create_app(settings, database_url=f"sqlite+aiosqlite:///{self.main}")
            )
        )
        login = self.client.post("/api/v1/auth/login", json={"password": PASSWORD})
        self.assertEqual(login.status_code, 200, login.text)

    def revision(self) -> int:
        return self.store.get_meta("staged_revision")

    def member(self, *, artwork: str | None = None) -> dict:
        identity = self.custom_rules["bases"]["R.Pure"]
        cap = self.rules["units"][str(identity)][3]
        return {
            "name": "Custom member",
            "title": "",
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "baseId": identity,
            "growth": {"mode": "original", "curve": 1, "levels": [1, cap], "edits": {}},
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "changes": {},
            "art": {"main": artwork or png(512, 720)},
        }

    def create_member(self, document: dict | None = None):
        return self.client.post(
            "/api/v1/members/custom",
            headers=CSRF,
            json={"expected_revision": self.revision(), "document": document or self.member()},
        )

    def create_song(self, *, track: dict | None = None, note: dict | None = None):
        track = track or tests.song_overlay_fixtures.track(10001, 50001, 50001, "special")
        name = track["settings"][0]["notes_setting_asset"]
        return self.client.post(
            "/api/v1/songs",
            headers=CSRF,
            json={
                "expected_revision": self.revision(),
                "track": track,
                "chart_uploads": {name: [note or tests.song_overlay_fixtures.NOTE]},
            },
        )

    def event(self, *, focus: int = 1004, track_id: int = 1) -> dict:
        start = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))) + datetime.timedelta(days=3)
        return {
            "k": 1,
            "team": 1,
            "multi": False,
            "focus": [focus],
            "name": "Local event",
            "songs": [["0", f"t{track_id}"]],
            "song_pool_mode": "merged",
            "times": [(start + datetime.timedelta(days=offset)).strftime("%Y-%m-%dT%H:%M") for offset in (0, 7, 8, 9)],
            "rows": [[0, "100", "0", f"u{focus}", "1"], [1, "1", "100", "general:3", "1"]],
        }

    def save_event(self, event: dict | None = None, identity: str = "a" * 32, images: list | None = None):
        return self.client.put(
            "/api/v1/events",
            headers=CSRF,
            json={
                "expected_revision": self.revision(),
                "id": identity,
                "event": event or self.event(),
                "images": images or [png(1380, 640), png(1380, 640)],
            },
        )

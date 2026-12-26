"""Exercise overlay activation and preview HTTP contracts with isolated files."""

import base64
import contextlib
import datetime
import hashlib
import io
import json
import pathlib
import sqlite3
import tempfile
import time
import unittest
import unittest.mock
import zipfile

import fastapi.testclient
import httpx
import PIL.Image

import npps4.admin_api.app
import npps4.admin_api.auth
import npps4.config.config
import npps4.config.data
import npps4.static_assets.compiler
import npps4.static_assets.compile_items
import npps4.static_assets.overlay_store
import npps4.static_assets.previews
import tests.item_bundle_fixtures
import tests.song_overlay_fixtures

CSRF = {"X-Requested-With": "XMLHttpRequest"}
PREFIX = "/api/v1/overlays"


class OverlayAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.password = npps4.admin_api.auth.hash_password("overlay-test")

    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = self.root / "base"
        self.base.mkdir()
        self.compiled = self.root / "compiled"
        self.database = self.root / "overlays.sqlite"
        self.main_database = self.root / "main.sqlite"
        config = npps4.config.config
        for name, value in (
            ("get_base_assets_directory", self.base),
            ("get_compiled_assets_directory", self.compiled),
            ("get_overlay_db_path", self.database),
            ("get_restart_token_file", None),
            ("get_npps4_health_url", ""),
        ):
            self.enterContext(unittest.mock.patch.object(config, name, return_value=value))
        self.store = npps4.static_assets.overlay_store.OverlayStore()
        settings = npps4.config.data._AdminAPI(
            admin_password_hash=self.password, cookie_secure=False, auto_start_collector=False
        )
        self.client = self.enterContext(
            fastapi.testclient.TestClient(
                npps4.admin_api.app.create_app(settings, database_url=f"sqlite+aiosqlite:///{self.main_database}")
            )
        )

    def login(self) -> None:
        response = self.client.post("/api/v1/auth/login", json={"password": "overlay-test"})
        self.assertEqual(response.status_code, 200)

    def test_auth_and_csrf(self) -> None:
        for suffix in ("status", "export"):
            self.assertEqual(self.client.get(f"{PREFIX}/{suffix}").status_code, 401)
        for suffix in ("apply", "discard", "rollback"):
            self.assertEqual(self.client.post(f"{PREFIX}/{suffix}", json={"expected_revision": 0}).status_code, 401)
        self.login()
        for suffix in ("apply", "discard", "rollback"):
            self.assertEqual(self.client.post(f"{PREFIX}/{suffix}", json={"expected_revision": 0}).status_code, 403)
        token = self.client.cookies.get(npps4.admin_api.auth.COOKIE_NAME)
        response = self.client.post(
            f"{PREFIX}/apply", json={"expected_revision": 0}, headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(response.status_code, 403)
        removed = "/api/v1/assets/" + "sync-"
        self.assertEqual(self.client.get(removed + "status").status_code, 404)
        self.assertEqual(self.client.post(removed + "now", headers=CSRF).status_code, 404)

    def test_status_apply_discard_rollback_and_export(self) -> None:
        (self.base / "manifest.json").write_text(json.dumps({"release_tag": "v59.4.0-resources"}))
        self.login()
        status = self.client.get(f"{PREFIX}/status").json()
        self.assertEqual((status["revision"], status["base_release_tag"]), (0, "v59.4.0-resources"))
        self.assertFalse(status["pending_apply"])
        initial = self.client.post(f"{PREFIX}/apply", json={"expected_revision": 0}, headers=CSRF)
        self.assertEqual(initial.status_code, 200, initial.text)
        initial_snapshot = initial.json()["snapshot_id"]
        self.store.apply_mutations(
            0,
            upserts=[{"domain": "units", "kind": "override", "entry_key": "1", "payload": {"metadata": {"note": "a"}}}],
        )
        status = self.client.get(f"{PREFIX}/status").json()
        self.assertEqual(status["dirty_domains"], ["units"])
        stale = self.client.post(f"{PREFIX}/discard", json={"expected_revision": 0}, headers=CSRF)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["current_revision"], 1)
        stale_apply = self.client.post(f"{PREFIX}/apply", json={"expected_revision": 0}, headers=CSRF)
        self.assertEqual(stale_apply.status_code, 409, stale_apply.text)
        self.assertEqual(stale_apply.json()["current_revision"], 1)
        exported = self.client.get(f"{PREFIX}/export")
        self.assertEqual(exported.headers["content-type"], "application/vnd.sqlite3")
        self.assertEqual(exported.headers["content-disposition"], 'attachment; filename="overlays-rev-1.sqlite"')
        backup = self.root / "backup.sqlite"
        backup.write_bytes(exported.content)
        with contextlib.closing(sqlite3.connect(backup)) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(connection.execute("SELECT count(*) FROM overlay_entries").fetchone(), (1,))
        discarded = self.client.post(f"{PREFIX}/discard", json={"expected_revision": 1}, headers=CSRF)
        self.assertEqual(discarded.json(), {"revision": 2, "pending_apply": False})
        applied = self.client.post(f"{PREFIX}/apply", json={"expected_revision": 2}, headers=CSRF)
        self.assertEqual(applied.status_code, 200, applied.text)
        missing = self.client.post(
            f"{PREFIX}/rollback", json={"expected_revision": 2, "snapshot_id": 999}, headers=CSRF
        )
        self.assertEqual(missing.status_code, 404, missing.text)
        stale = self.client.post(f"{PREFIX}/rollback", json={"expected_revision": 1}, headers=CSRF)
        self.assertEqual(stale.status_code, 409, stale.text)
        rollback = self.client.post(
            f"{PREFIX}/rollback", json={"expected_revision": 2, "snapshot_id": initial_snapshot}, headers=CSRF
        )
        self.assertEqual(rollback.status_code, 200, rollback.text)
        self.assertEqual(rollback.json()["revision"], 3)
        self.assertFalse(self.store.get_status()["pending_apply"])

    def test_export_cleans_up_temp_file_on_unsatisfiable_range(self) -> None:
        self.login()
        export_tmp = self.root / "export-tmp"
        export_tmp.mkdir()
        with unittest.mock.patch.object(tempfile, "tempdir", str(export_tmp)):
            response = self.client.get(f"{PREFIX}/export", headers={"Range": "bytes=999999999-"})
        self.assertEqual(response.status_code, 416, response.text)
        self.assertEqual(list(export_tmp.iterdir()), [])

    def test_health_failure_rolls_back_active_release(self) -> None:
        self.login()
        applied = self.client.post(f"{PREFIX}/apply", json={"expected_revision": 0}, headers=CSRF)
        self.assertEqual(applied.status_code, 200, applied.text)
        current = (self.compiled / "current").resolve()
        compiler = npps4.static_assets.compiler
        original_wait = compiler._wait_for_health

        def short_health_check(url: str, generation: str, timeout: float, interval: float) -> None:
            original_wait(url, generation, 0.01, 0.005)

        with (
            unittest.mock.patch.object(npps4.config.config, "get_npps4_health_url", return_value="http://health.test"),
            unittest.mock.patch.object(compiler, "_gameplay_delta", return_value=True),
            unittest.mock.patch.object(compiler, "_wait_for_health", side_effect=short_health_check),
            unittest.mock.patch.object(compiler.httpx, "get", return_value=httpx.Response(503)) as health,
        ):
            response = self.client.post(f"{PREFIX}/apply", json={"expected_revision": 0}, headers=CSRF)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("Health check failed", response.json()["detail"])
        self.assertEqual(health.call_args.args[0], "http://health.test")
        self.assertEqual((self.compiled / "current").resolve(), current)
        self.assertEqual(self.client.get(f"{PREFIX}/status").json()["apply_status"]["state"], "rolled_back")

    def test_preview_layers_and_conditional_etags(self) -> None:
        self.login()
        virtual = "assets/image/item/example.png"
        writer = npps4.static_assets.previews.PreviewWriter(self.base / "previews")
        image = io.BytesIO()
        PIL.Image.new("RGB", (16, 16), "red").save(image, format="PNG")
        entry = writer.image(image.getvalue())
        (self.base / "previews/manifest.json").write_text(json.dumps({"schema_version": 1, "items": {virtual: entry}}))
        base = self.client.get(f"/api/v1/previews/{virtual}")
        self.assertEqual(base.status_code, 200, base.text)
        self.assertEqual(base.headers["x-asset-source"], "base-previews")
        self.assertEqual(base.headers["cache-control"], "private, max-age=300")
        image = io.BytesIO()
        PIL.Image.new("RGB", (16, 16), "blue").save(image, format="PNG")
        content = image.getvalue()
        digest = hashlib.sha256(content).hexdigest()
        self.store.apply_mutations(
            0,
            upserts=[
                {
                    "domain": "items",
                    "kind": "general",
                    "entry_key": "1000001",
                    "payload": {"asset_overrides": {virtual: digest}},
                    "blob_refs": [digest],
                }
            ],
            blobs={digest: content},
        )
        npps4.static_assets.previews.rebuild_staged_previews(self.store, self.base, self.compiled)
        staged = self.client.get(f"/api/v1/previews/{virtual}", params={"variant": "card"})
        self.assertEqual(staged.status_code, 200, staged.text)
        self.assertEqual(staged.headers["x-asset-source"], "staged-previews")
        self.assertNotEqual(staged.headers["etag"], base.headers["etag"])
        conditional = self.client.get(
            f"/api/v1/previews/{virtual}",
            params={"variant": "card"},
            headers={"If-None-Match": f'"other", W/{staged.headers["etag"]}'},
        )
        self.assertEqual(conditional.status_code, 304)
        for name in ("etag", "cache-control", "x-asset-source"):
            self.assertEqual(conditional.headers[name], staged.headers[name])

    def test_custom_member_deletion_checks_ownership_and_events(self) -> None:
        self.login()
        image = io.BytesIO()
        PIL.Image.new("RGB", (4, 4), "red").save(image, format="PNG")
        content = image.getvalue()
        digest = hashlib.sha256(content).hexdigest()
        self.store.apply_mutations(
            0,
            upserts=[
                {
                    "domain": "units",
                    "kind": "custom",
                    "entry_key": "1000001",
                    "payload": {"art": {"main": digest}},
                    "blob_refs": [digest],
                }
            ],
            blobs={digest: content},
        )
        with contextlib.closing(sqlite3.connect(self.main_database)) as connection, connection:
            connection.execute("CREATE TABLE unit (user_id INTEGER, unit_id INTEGER)")
            connection.executemany("INSERT INTO unit VALUES (?, ?)", [(1, 1000001), (1, 1000001), (2, 1000001)])
        endpoint = "/api/v1/members/custom/1000001"
        owned = self.client.delete(endpoint, params={"expected_revision": 1}, headers=CSRF)
        self.assertEqual(owned.status_code, 409, owned.text)
        self.assertEqual((owned.json()["owner_count"], owned.json()["unit_count"]), (2, 3))
        self.assertEqual(self.store.get_meta("staged_revision"), 1)
        with contextlib.closing(sqlite3.connect(self.main_database)) as connection, connection:
            connection.execute("DELETE FROM unit")
        self.store.apply_mutations(
            1,
            upserts=[{"domain": "events", "kind": "event", "entry_key": "event-1", "payload": {"focus": [1000001]}}],
        )
        referenced = self.client.delete(endpoint, params={"expected_revision": 2}, headers=CSRF)
        self.assertEqual(referenced.status_code, 409, referenced.text)
        self.assertEqual(referenced.json()["event_references"], ["event-1"])
        self.store.apply_mutations(2, deletes=[("events", "event", "event-1")])
        deleted = self.client.delete(endpoint, params={"expected_revision": 3}, headers=CSRF)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {"deleted": True, "id": 1000001, "revision": 4})
        self.assertIsNone(self.store.get_blob(digest))
        self.assertEqual(self.client.delete(endpoint, params={"expected_revision": 4}, headers=CSRF).status_code, 404)

    def unit_fixtures(self) -> None:
        units = self.base / "units"
        units.mkdir()
        rules = {
            "schema_version": 1,
            "base_client_version": "59.4",
            "units": {
                "50": [1, "R", 1, 60, [2, 100, 100, 100], 0],
                "52": [1, "R", 2, 60, [2, 100, 100, 100], 0],
                "3989": [0, "N", 1, 1, [1, 1, 1, 1], -1],
            },
            "skills": {"1": [11, 1, 9, "012"]},
        }
        custom_rules = {
            "schema_version": 1,
            "base_client_version": "59.4",
            "bases": {"R.Pure": 50},
            "tags": [],
            "leaders": [],
        }
        (units / "editor-rules.json").write_text(json.dumps(rules))
        (units / "custom-rules.json").write_text(json.dumps(custom_rules))
        with contextlib.closing(sqlite3.connect(units / "unit_catalog.sqlite")) as connection, connection:
            connection.executescript("""
                CREATE TABLE units (
                    unit_id INTEGER PRIMARY KEY, is_custom INTEGER, unit_level_limit_id INTEGER,
                    card_json TEXT, native_json TEXT, override_json TEXT
                );
                CREATE TABLE catalog_documents (name TEXT PRIMARY KEY, document_json TEXT);
            """)
            for identity in (50, 52, 3989):
                card = {"id": identity, "sid": 1, "rarity": "R", "kind": 1, "pattern": 1}
                connection.execute(
                    "INSERT INTO units VALUES (?, 0, NULL, ?, ?, '{}')",
                    (identity, json.dumps(card), json.dumps({"unit_id": identity})),
                )
            connection.execute("INSERT INTO catalog_documents VALUES ('editor-rules', ?)", (json.dumps(rules),))

    def test_member_override_peers_and_base_original(self) -> None:
        self.unit_fixtures()
        self.login()
        body = {
            "expected_revision": 0,
            "document": {"unitId": 50, "changes": {"skill.1.0": 5}},
            "sync_unit_ids": [50, 52],
        }
        response = self.client.put("/api/v1/members/50/overrides", json=body, headers=CSRF)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["revision"], 1)
        records = self.store.list_entries("units", "override")
        self.assertEqual([entry["entry_key"] for entry in records], ["50", "52"])
        detail = self.client.get("/api/v1/members/50/overrides")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["original"]["native"]["unit_id"], 50)
        self.assertEqual(detail.json()["original_peer_ids"], [50, 52])
        stale = self.client.put("/api/v1/members/50/overrides", json=body, headers=CSRF)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["current_revision"], 1)
        restore = self.client.put(
            "/api/v1/members/50/overrides",
            json={"expected_revision": 1, "document": {"unitId": 50, "changes": {}}, "sync_unit_ids": []},
            headers=CSRF,
        )
        self.assertEqual(restore.status_code, 200, restore.text)
        self.assertIsNone(self.store.get_entry("units", "override", "50"))
        self.assertIsNotNone(self.store.get_entry("units", "override", "52"))
        denied = self.client.put(
            "/api/v1/members/3989/overrides",
            json={"expected_revision": 2, "document": {"unitId": 3989, "changes": {"stat.0": 5}}},
            headers=CSRF,
        )
        self.assertEqual(denied.status_code, 422)

    def test_custom_member_save_reopen_and_framing_revision(self) -> None:
        self.unit_fixtures()
        self.login()
        image = io.BytesIO()
        PIL.Image.new("RGB", (512, 720), "red").save(image, format="PNG")
        encoded = base64.b64encode(image.getvalue()).decode()
        document = {
            "name": "Test",
            "title": "",
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "baseId": 50,
            "growth": {"mode": "original", "curve": 1, "levels": [1, 60], "edits": {}},
            "sid": 1,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "changes": {},
            "art": {"main": encoded},
            "frames": {"main": {"mode": "crop", "zoom": 100, "x": 0.5, "y": 0.5, "rendered": encoded}},
        }
        created = self.client.post(
            "/api/v1/members/custom", json={"expected_revision": 0, "document": document}, headers=CSRF
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["id"], 1000001)
        record = created.json()["document"]
        raw = self.client.get("/api/v1/members/custom/1000001/art/main")
        self.assertEqual(raw.content, image.getvalue())
        self.assertEqual(raw.headers["cache-control"], "private, no-cache")
        self.store.record_applied_snapshot("test-generation", {}, {}, expected_revision=1)
        record["frames"]["main"]["x"] = 0.75
        updated = self.client.put(
            "/api/v1/members/custom/1000001", json={"expected_revision": 1, "document": record}, headers=CSRF
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertFalse(self.store.get_entry("units", "custom", "1000001")["gameplay_affecting"])
        self.assertEqual(updated.json()["revision"], 2)

    def test_member_restore_preserves_metadata_and_art_overrides(self) -> None:
        self.unit_fixtures()
        self.login()
        image = io.BytesIO()
        PIL.Image.new("RGB", (16, 16), "yellow").save(image, format="PNG")
        content = image.getvalue()
        digest = hashlib.sha256(content).hexdigest()
        virtual = "assets/image/units/example.png"
        self.store.apply_mutations(
            0,
            upserts=[
                {
                    "domain": "units",
                    "kind": "override",
                    "entry_key": "50",
                    "payload": {
                        "unitId": 50,
                        "changes": {},
                        "metadata": {"note": "keep"},
                        "asset_overrides": {virtual: digest},
                    },
                    "blob_refs": [digest],
                },
                {
                    "domain": "units",
                    "kind": "override",
                    "entry_key": "52",
                    "payload": {"unitId": 52, "changes": {}, "metadata": {"note": "only"}},
                    "gameplay_affecting": False,
                },
            ],
            blobs={digest: content},
        )
        for expected, identity, changes in ((1, 50, {"stat.0": 5}), (2, 50, {}), (3, 52, {"stat.0": 5}), (4, 52, {})):
            response = self.client.put(
                f"/api/v1/members/{identity}/overrides",
                json={"expected_revision": expected, "document": {"unitId": identity, "changes": changes}},
                headers=CSRF,
            )
            self.assertEqual(response.status_code, 200, response.text)
        first = self.store.get_entry("units", "override", "50")
        self.assertEqual(first["payload"]["metadata"], {"note": "keep"})
        self.assertEqual(first["payload"]["asset_overrides"], {virtual: digest})
        self.assertTrue(first["gameplay_affecting"])
        second = self.store.get_entry("units", "override", "52")
        self.assertEqual(second["payload"]["metadata"], {"note": "only"})
        self.assertFalse(second["gameplay_affecting"])

    def test_item_staging_archive_and_deletion(self) -> None:
        tests.item_bundle_fixtures.create_bundle(self.base / "items")
        self.login()
        self.enterContext(unittest.mock.patch("npps4.admin_api.item_store.scouting_item_ids", return_value=set()))
        self.enterContext(
            unittest.mock.patch(
                "npps4.admin_api.item_store.references",
                side_effect=lambda *args: {"owner_count": 0, "total_amount": 0, "static_references": []},
            )
        )
        image = io.BytesIO()
        PIL.Image.new("RGB", (16, 16), "green").save(image, format="PNG")
        virtual = "assets/image/item/example.png"
        body = {
            "expected_revision": 0,
            "document": {
                "item": {
                    "name": "Overlay candy",
                    "recovery_type": 1,
                    "recovery_value": 50,
                    "small_asset": virtual,
                    "description": "Restore LP",
                },
                "asset_overrides": {virtual: "icon.png"},
            },
            "asset_uploads": {"icon.png": base64.b64encode(image.getvalue()).decode()},
        }
        created = self.client.post("/api/v1/items/recovery", json=body, headers=CSRF)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual((created.json()["revision"], created.json()["item_id"]), (1, 1000001))
        digest = hashlib.sha256(image.getvalue()).hexdigest()
        self.assertEqual(created.json()["document"]["asset_overrides"][virtual], digest)
        self.assertEqual(self.client.get(f"/api/v1/items/assets/{virtual}").content, image.getvalue())
        listing = self.client.get("/api/v1/items", params={"kind": "recovery", "q": "overlay"})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual((listing.json()["total"], listing.json()["revision"]), (1, 1))
        stale = self.client.patch(
            "/api/v1/items/recovery/1000001/archive", json={"expected_revision": 0, "archived": True}, headers=CSRF
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        archived = self.client.patch(
            "/api/v1/items/recovery/1000001/archive", json={"expected_revision": 1, "archived": True}, headers=CSRF
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        self.assertTrue(archived.json()["document"]["archived"])
        npps4.static_assets.compile_items.compile_items(
            self.base, self.root / "compiled-test-items", self.store.list_entries("items"), self.store.get_blob, "test"
        )
        self.assertEqual(
            self.client.patch(
                "/api/v1/items/general/2/archive", json={"expected_revision": 2, "archived": True}, headers=CSRF
            ).status_code,
            422,
        )
        self.store.apply_mutations(
            2,
            upserts=[
                {"domain": "events", "kind": "event", "entry_key": "event", "payload": {"rows": [["recovery:1000001"]]}}
            ],
        )
        blocked = self.client.delete("/api/v1/items/recovery/1000001", params={"expected_revision": 3}, headers=CSRF)
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertTrue(blocked.json()["forceable"])
        self.store.apply_mutations(3, deletes=[("events", "event", "event")])
        deleted = self.client.delete("/api/v1/items/recovery/1000001", params={"expected_revision": 4}, headers=CSRF)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIsNone(self.store.get_blob(digest))

    def test_incoming_item_exchange_is_not_forceable(self) -> None:
        tests.item_bundle_fixtures.create_bundle(self.base / "items")
        self.login()
        self.enterContext(
            unittest.mock.patch(
                "npps4.admin_api.item_store.references",
                side_effect=lambda *args: {"owner_count": 0, "total_amount": 0, "static_references": []},
            )
        )
        first = self.client.post(
            "/api/v1/items/general",
            json={"expected_revision": 0, "document": {"item": {"name": "Target", "item_category_id": 1}}},
            headers=CSRF,
        )
        self.assertEqual(first.status_code, 201, first.text)
        second = self.client.post(
            "/api/v1/items/general",
            json={
                "expected_revision": 1,
                "document": {
                    "item": {"name": "Exchange", "item_category_id": 1},
                    "item_exchange": {"next_item_id": 1000001, "amount": 1, "game_coin_amount": 0},
                },
            },
            headers=CSRF,
        )
        self.assertEqual(second.status_code, 201, second.text)
        blocked = self.client.delete(
            "/api/v1/items/general/1000001", params={"expected_revision": 2, "force": "true"}, headers=CSRF
        )
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertFalse(blocked.json()["forceable"])
        self.assertEqual(self.store.get_meta("staged_revision"), 2)

    def test_item_asset_removal_accepts_uploaded_filename(self) -> None:
        tests.item_bundle_fixtures.create_bundle(self.base / "items")
        self.login()
        image = io.BytesIO()
        PIL.Image.new("RGB", (16, 16), "green").save(image, format="PNG")
        virtual = "assets/image/item/example.png"
        body = {
            "expected_revision": 0,
            "document": {
                "item": {
                    "name": "Candy",
                    "recovery_type": 1,
                    "recovery_value": 10,
                    "small_asset": virtual,
                    "description": "Restore LP",
                },
                "asset_overrides": {virtual: "icon.png"},
            },
            "asset_uploads": {"icon.png": base64.b64encode(image.getvalue()).decode()},
        }
        created = self.client.post("/api/v1/items/recovery", json=body, headers=CSRF)
        self.assertEqual(created.status_code, 201, created.text)
        document = created.json()["document"]
        document["asset_overrides"] = {}
        updated = self.client.put(
            "/api/v1/items/recovery/1000001",
            json={"expected_revision": 1, "document": document, "asset_deletes": ["icon.png"]},
            headers=CSRF,
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertIsNone(self.store.get_blob(hashlib.sha256(image.getvalue()).hexdigest()))

    def test_song_and_rotation_staging(self) -> None:
        release = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources/songs-bundle.zip"
        if not release.is_file():
            self.skipTest("Song baseline bundle is unavailable")
        with zipfile.ZipFile(release) as archive:
            archive.extractall(self.base / "songs")
        self.login()
        track = tests.song_overlay_fixtures.track(10001, 50001, 50001, "special")
        name = track["settings"][0]["notes_setting_asset"]
        body = {"expected_revision": 0, "track": track, "chart_uploads": {name: [tests.song_overlay_fixtures.NOTE]}}
        created = self.client.post("/api/v1/songs", json=body, headers=CSRF)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual((created.json()["live_track_id"], created.json()["revision"]), (10001, 1))
        self.assertEqual(
            self.client.get(f"/api/v1/songs/10001/charts/{name}").json(), [tests.song_overlay_fixtures.NOTE]
        )
        rotation = {"rotation_group_id": 12345, "live_difficulty_id": 50001, "base_date": "2027-01-01 00:00:00"}
        saved = self.client.put(
            "/api/v1/songs/rotations", json={"expected_revision": 1, "rotations": [rotation]}, headers=CSRF
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        entry = self.store.get_entry("songs", "rotation", "schedule")
        self.assertEqual(entry["payload"], {"rotations": [rotation]})
        self.assertEqual(self.client.get("/api/v1/songs/rotations").json()["rotations"], [rotation])

    def test_event_save_pins_art_and_terminate_updates_stop_file(self) -> None:
        release = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources"
        if any(not (release / f"{module}-bundle.zip").is_file() for module in ("units", "items", "songs", "events")):
            self.skipTest("Base resource bundles are unavailable")
        for module in ("units", "items", "songs", "events"):
            with zipfile.ZipFile(release / f"{module}-bundle.zip") as archive:
                archive.extractall(self.base / module)
        stop_path = self.root / "event-stops.json"
        self.enterContext(unittest.mock.patch.object(npps4.config.config, "event_stops", return_value=stop_path))
        self.login()
        now = int(time.time())
        zone = datetime.timezone(datetime.timedelta(hours=8))
        begin = datetime.datetime.fromtimestamp(now, zone).replace(second=0, microsecond=0) + datetime.timedelta(
            minutes=3
        )
        event = {
            "k": 1,
            "team": 1,
            "multi": False,
            "focus": [1004],
            "name": "Overlay event",
            "songs": [["0", "t1"]],
            "song_pool_mode": "merged",
            "times": [
                (begin + datetime.timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M") for offset in (0, 10, 15, 20)
            ],
            "rows": [[0, "100", "0", "u1004", "1"], [1, "1", "100", "general:3", "1"]],
        }
        image = io.BytesIO()
        PIL.Image.new("RGB", (1380, 640), "red").save(image, format="PNG")
        encoded = base64.b64encode(image.getvalue()).decode()
        identity = "a" * 32
        saved = self.client.put(
            "/api/v1/events",
            json={"expected_revision": 0, "id": identity, "event": event, "images": [encoded, encoded]},
            headers=CSRF,
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["revision"], 1)
        self.assertEqual(self.client.get(f"/api/v1/events/{identity}/images").json()["images"], [encoded, encoded])
        publication = self.client.post(
            f"/api/v1/events/{identity}/publish", json={"expected_revision": 1}, headers=CSRF
        )
        self.assertEqual(publication.status_code, 200, publication.text)
        self.assertEqual(publication.json()["publication"]["event_id"], 103)
        replacement = io.BytesIO()
        PIL.Image.new("RGB", (1380, 640), "blue").save(replacement, format="PNG")
        updated = self.client.put(
            "/api/v1/events",
            json={
                "expected_revision": 2,
                "id": identity,
                "event": event,
                "images": [None, base64.b64encode(replacement.getvalue()).decode()],
            },
            headers=CSRF,
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(self.client.get(f"/api/v1/events/{identity}/images").json()["images"][0], encoded)
        pinned = self.store.get_entry("events", "publication", identity)
        self.assertEqual(
            pinned["payload"]["snapshot"]["document"]["art"]["background"], hashlib.sha256(image.getvalue()).hexdigest()
        )
        applied = self.client.post(f"{PREFIX}/apply", json={"expected_revision": 3}, headers=CSRF)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["modules"], ["events"])
        with unittest.mock.patch("npps4.admin_api.events.time.time", return_value=begin.timestamp() + 60):
            terminated = self.client.post(
                f"/api/v1/events/{identity}/terminate", json={"expected_revision": 3}, headers=CSRF
            )
        self.assertEqual(terminated.status_code, 200, terminated.text)
        self.assertEqual(json.loads(stop_path.read_bytes())[identity], int(begin.timestamp()) + 60)

    def test_staged_unit_catalog_preserves_original(self) -> None:
        bundle = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources/units-bundle.zip"
        if not bundle.is_file():
            self.skipTest("Unit baseline bundle is unavailable")
        with zipfile.ZipFile(bundle) as archive:
            archive.extractall(self.base / "units")
        self.login()
        rules = json.loads((self.base / "units/editor-rules.json").read_bytes())["units"]
        identity = next(int(key) for key, value in rules.items() if value[3] == 500 and int(key) != 3989)
        baseline = self.client.get(f"/api/v1/members/{identity}/overrides")
        self.assertEqual(baseline.status_code, 200, baseline.text)
        saved = self.client.put(
            f"/api/v1/members/{identity}/overrides",
            json={
                "expected_revision": 0,
                "document": {
                    "unitId": identity,
                    "changes": {"stat.1": rules[str(identity)][4][1] + 10},
                },
            },
            headers=CSRF,
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        detail = self.client.get(f"/api/v1/members/catalog/{identity}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["override"]["changes"]["stat.1"], rules[str(identity)][4][1] + 10)
        self.assertEqual(detail.json()["original"], baseline.json()["original"])
        listing = self.client.get("/api/v1/members/catalog", params={"q": f"id:{identity}"})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["items"][0]["id"], identity)

    def test_retired_repository_endpoints_and_client_are_absent(self) -> None:
        root = pathlib.Path(__file__).resolve().parents[1]
        retired = (
            "github" + "_repo",
            "sync-" + "status",
            "sync-" + "now",
            "sync_trigger" + "_file",
            "StaticAssets" + "GitHub",
            "get_static_assets_" + "github",
            "../static-resources/" + "songs",
        )
        for directory in (root / "npps4", root / "tests"):
            for path in directory.rglob("*.py"):
                source = path.read_text()
                for marker in retired:
                    self.assertNotIn(marker, source, f"{marker} remains in {path}")
        self.assertFalse((root / "npps4/admin_api" / ("github" + "_repo.py")).exists())


if __name__ == "__main__":
    unittest.main()

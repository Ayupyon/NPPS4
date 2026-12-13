"""Exercise item CRUD through authenticated HTTP and the GitHub transport."""

import base64
import contextlib
import hashlib
import json
import os
import pathlib
import sqlite3
import struct
import tempfile
import unittest
import unittest.mock
import zipfile
import zlib

import fastapi.testclient

from npps4.admin_api import app, auth, github_repo, item_store, item_validation, song_store, songs
from npps4.config import config, data

from tests import item_bundle_fixtures, item_png_fixtures, test_admin_songs_api

API = "/api/v1/items"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII=")
ICON = "assets/image/item/custom.png"


def general(identity: int, origin: str = "official") -> dict:
    item = item_validation.GeneralItem(item_id=identity, name="Item", name_en="English item", item_category_id=identity)
    return {"origin": origin, "archived": False, "item": item.model_dump(by_alias=True), "asset_overrides": {}}


def recovery(identity: int | None = None, origin: str = "custom") -> dict:
    item = item_validation.RecoveryItem(
        recovery_item_id=identity,
        name="Sugar",
        recovery_type=1,
        recovery_value=100,
        description="Restore LP",
        small_asset=ICON,
    )
    return {"origin": origin, "archived": False, "item": item.model_dump(by_alias=True), "asset_overrides": {}}


def create_master(path: pathlib.Path, documents: list[tuple[str, dict]]) -> None:
    with contextlib.closing(sqlite3.connect(path)) as database, database:
        database.executescript(item_bundle_fixtures.SCHEMA.read_text())
        for kind, document in documents:
            row = document["item"]
            database.execute(
                f'INSERT INTO {item_validation.TABLES[kind][0]} ({",".join(row)}) VALUES ({",".join("?" for _ in row)})',
                tuple(row.values()),
            )


def server_data(**changes) -> dict:
    return {
        "badwords": [],
        "achievement_reward": [],
        "live_unit_drop_chance": {"common": 1, "live_specific": 0},
        "common_live_unit_drops": [],
        "live_specific_live_unit_drops": [],
        "live_effort_drops": [],
        "secretbox_data": [],
        "serial_codes": [],
        "sticker_shop": [],
        **changes,
    }


def seal_bundle(directory: pathlib.Path, documents: list[tuple[str, dict]]) -> None:
    metadata = {
        "schema_version": 1,
        "base_client_version": "59.4",
        "revision": "test",
        "built_at": "fixed",
        "documents": {kind: {} for kind in item_validation.TABLES},
    }
    for kind, document in documents:
        metadata["documents"][kind][str(document["item"][item_validation.TABLES[kind][1]])] = document
    (directory / "catalog_meta.json").write_bytes(item_validation.encode(metadata))
    database = (directory / "item.db_").read_bytes()
    package = directory / "client/update" / f"item_db_{hashlib.sha256(database).hexdigest()[:8]}.zip"
    (directory / "assets_manifest.json").write_text('{"assets": {}}')
    package.parent.mkdir(parents=True)
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("db/item/item.db_", database)


class AdminItemTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = auth.hash_password("item-tests")

    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.baseline = self.root / "item.db_"
        self.official = [("general", general(identity)) for identity in (1, 2, 3, 4)] + [
            ("recovery", recovery(1, "official"))
        ]
        create_master(self.baseline, self.official)
        self.enterContext(unittest.mock.patch.object(item_store, "BASELINE", self.baseline))
        self.catalog = self.root / "catalog"
        items = self.catalog / "items"
        items.mkdir(parents=True)
        installed = self.official + [("general", general(1000001, "custom"))]
        create_master(items / "item.db_", installed)
        seal_bundle(items, installed)
        self.enterContext(unittest.mock.patch.object(config, "get_static_assets_directory", return_value=self.catalog))
        self.resources = self.root / "resources"
        self.resources.mkdir()
        (self.resources / "server_data.json").write_text(json.dumps(server_data()))
        self.enterContext(
            unittest.mock.patch.object(
                config, "get_server_data_path", return_value=str(self.resources / "server_data.json")
            )
        )
        self.live = self.root / "live.db_"
        with contextlib.closing(sqlite3.connect(self.live)) as database, database:
            database.execute(
                "CREATE TABLE live_goal_reward_m (live_goal_reward_id INTEGER, add_type INTEGER, item_id INTEGER)"
            )
        self.enterContext(unittest.mock.patch.object(song_store, "live_path", return_value=self.live))
        self.main = self.root / "main.sqlite3"
        with contextlib.closing(sqlite3.connect(self.main)) as database, database:
            for table in ("item", "recovery_item"):
                database.execute(f"CREATE TABLE {table} (user_id INTEGER, item_id INTEGER, amount INTEGER)")
        self.remote = test_admin_songs_api.GitHubMock(
            {
                f"items/{kind}/{document['item'][item_validation.TABLES[kind][1]]}/item.json": document
                for kind, document in self.official
            }
            | {"items/general/1000001/item.json": general(1000001, "custom")}
        )
        self.settings = data.StaticAssetsGitHub(repo="example/assets", token_env="ITEM_TEST_TOKEN")
        self.enterContext(unittest.mock.patch.object(config, "get_static_assets_github", return_value=self.settings))
        self.enterContext(unittest.mock.patch.dict(os.environ, {"ITEM_TEST_TOKEN": "test-token"}))
        repository_class = github_repo.GitHubRepository
        self.enterContext(
            unittest.mock.patch.object(
                github_repo, "GitHubRepository", side_effect=lambda: repository_class(self.remote.transport)
            )
        )
        settings = data._AdminAPI(
            admin_password_hash=self.password_hash, cookie_secure=False, auto_start_collector=False
        )
        self.client = self.enterContext(
            fastapi.testclient.TestClient(app.create_app(settings, database_url=f"sqlite+aiosqlite:///{self.main}"))
        )
        self.client.post("/api/v1/auth/login", json={"password": "item-tests"})

    def edit(self, document: dict, **extra) -> dict:
        return {"document": document, "base_commit_sha": self.remote.head, **extra}

    def put_file(self, path: str, content: bytes) -> None:
        self.remote.files[path] = content
        self.remote.blobs[test_admin_songs_api.blob_sha(content)] = content

    def test_authentication_and_csrf_apply_to_every_route(self):
        self.assertEqual(self.client.post(f"{API}/recovery", json=self.edit(recovery())).status_code, 403)
        self.client.cookies.clear()
        for method, path in (
            ("GET", API),
            ("GET", f"{API}/general/1"),
            ("POST", f"{API}/general"),
            ("PUT", f"{API}/general/1"),
            ("PATCH", f"{API}/general/1/archive"),
            ("DELETE", f"{API}/general/1"),
            ("POST", f"{API}/general/1/restore"),
            ("GET", f"{API}/assets/{ICON}"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.request(method, path, headers=CSRF).status_code, 401)
        self.assertFalse(self.remote.mutations)

    def test_list_filter_pagination_and_detail_contract(self):
        result = self.client.get(API).json()
        self.assertEqual((result["total"], result["page_size"]), (5, 24))
        self.assertTrue(result["subtypes"])
        filtered = self.client.get(
            API, params={"kind": "recovery", "q": "sugar", "subtype": "recovery_percentage"}
        ).json()
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["items"][0]["effect_summary"], "LP +100%")
        self.assertTrue(filtered["items"][0]["in_game_usable"])
        self.assertEqual(
            self.client.get(API, params={"origin": "custom"}).json()["total"], 1
        )  # Unsynced source is not installed metadata.
        detail = self.client.get(f"{API}/general/2")
        self.assertEqual(detail.status_code, 200, detail.text)
        value = detail.json()
        self.assertTrue(value["protected"])
        self.assertTrue(value["can_restore"])
        self.assertEqual(value["base_commit_sha"], "base")
        self.assertEqual(value["usage_stats"], {"owner_count": 0, "total_amount": 0, "static_references": []})
        self.assertFalse(value["overridden"])
        self.assertEqual(self.client.get(API, params={"page_size": 101}).status_code, 422)
        self.assertEqual(self.client.get(API, params={"kind": "bad"}).status_code, 422)
        self.assertEqual(self.client.get(f"{API}/general/999").status_code, 404)

    def test_create_auto_allocates_and_uploads_png_atomically(self):
        document = recovery()
        document["asset_overrides"] = {ICON: "icon.png"}
        response = self.client.post(
            f"{API}/recovery",
            json=self.edit(document, asset_uploads={"icon.png": base64.b64encode(PNG).decode()}),
            headers=CSRF,
        )
        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        self.assertEqual(result["item_id"], 1000001)
        self.assertEqual(result["document"]["origin"], "custom")
        self.assertEqual(self.remote.files["items/recovery/1000001/assets/icon.png"], PNG)
        stored = json.loads(self.remote.files["items/recovery/1000001/item.json"])
        self.assertEqual(stored["item"]["recovery_item_id"], 1000001)
        self.assertIn("_encryption_release_id", stored["item"])
        self.assertEqual(sum(path == "git/refs/heads/main" for path in self.remote.mutations), 1)
        again = self.client.post(f"{API}/recovery", json=self.edit(recovery()), headers=CSRF)
        self.assertEqual(again.json()["item_id"], 1000002)

    def test_rejects_invalid_custom_ids_assets_and_subtable_ownership(self):
        for document, uploads in (
            (recovery(1), {}),
            (recovery(1000002), {"bad.png": "garbage"}),
            (recovery(1000002), {"../bad.png": base64.b64encode(PNG).decode()}),
        ):
            response = self.client.post(
                f"{API}/recovery", json=self.edit(document, asset_uploads=uploads), headers=CSRF
            )
            self.assertIn(response.status_code, (409, 422), response.text)
        invalid = general(1000002, "custom")
        invalid["buff"] = {
            "item_id": 9,
            "buff_type": 1,
            "buff_logic": 1,
            "buff_amount": 1,
            "limit_logic": 1,
            "limit_amount": 1,
        }
        response = self.client.post(f"{API}/general", json=self.edit(invalid), headers=CSRF)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(self.remote.mutations)

    def test_protected_currency_and_origin_identity_rules(self):
        for identity in (2, 3, 4):
            for changes in ({"archived": True}, {"item": general(9)["item"]}, {"origin": "custom"}):
                response = self.client.put(
                    f"{API}/general/{identity}", json=self.edit(general(identity) | changes), headers=CSRF
                )
                self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(
                self.client.patch(
                    f"{API}/general/{identity}/archive",
                    json={"base_commit_sha": self.remote.head, "archived": True},
                    headers=CSRF,
                ).status_code,
                422,
            )
            self.assertEqual(self.client.delete(f"{API}/general/{identity}?force=true", headers=CSRF).status_code, 422)
        self.assertFalse(self.remote.mutations)

    def test_edit_official_restore_and_remove_custom_assets(self):
        document = general(1)
        document["item"]["name_en"] = "Override"
        document["item"]["image_asset"] = ICON
        document["asset_overrides"] = {ICON: "new.png"}
        response = self.client.put(
            f"{API}/general/1",
            json=self.edit(document, asset_uploads={"new.png": base64.b64encode(PNG).decode()}),
            headers=CSRF,
        )
        self.assertEqual(response.status_code, 200, response.text)
        detail = self.client.get(f"{API}/general/1").json()
        self.assertTrue(detail["overridden"])
        self.assertEqual(detail["asset_previews"]["image_asset"], f"{API}/assets/{ICON}")
        response = self.client.post(
            f"{API}/general/1/restore", json={"base_commit_sha": self.remote.head}, headers=CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(json.loads(self.remote.files["items/general/1/item.json"]), general(1))
        self.assertNotIn("items/general/1/assets/new.png", self.remote.files)
        self.assertEqual(
            self.client.post(
                f"{API}/general/1000001/restore", json={"base_commit_sha": self.remote.head}, headers=CSRF
            ).status_code,
            422,
        )

    def test_asset_delete_requires_removing_override_and_preserves_other_files(self):
        document = general(1000001, "custom")
        document["item"]["image_asset"] = ICON
        document["asset_overrides"] = {ICON: "old.png"}
        self.put_file("items/general/1000001/item.json", item_validation.encode(document))
        self.put_file("items/general/1000001/assets/old.png", PNG)
        response = self.client.put(
            f"{API}/general/1000001", json=self.edit(document, asset_deletes=["old.png"]), headers=CSRF
        )
        self.assertEqual(response.status_code, 422)
        document["asset_overrides"] = {}
        response = self.client.put(
            f"{API}/general/1000001", json=self.edit(document, asset_deletes=["old.png"]), headers=CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("items/general/1000001/assets/old.png", self.remote.files)

    def test_archive_unarchive_and_stale_revision(self):
        for archived in (True, False):
            response = self.client.patch(
                f"{API}/general/1/archive",
                json={"base_commit_sha": self.remote.head, "archived": archived},
                headers=CSRF,
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["document"]["archived"], archived)
        self.assertEqual(
            self.client.put(f"{API}/general/1", json={"document": general(1)}, headers=CSRF).status_code, 422
        )
        self.assertEqual(
            self.client.put(
                f"{API}/general/1", json={"document": general(1), "base_commit_sha": "stale"}, headers=CSRF
            ).status_code,
            409,
        )

    def test_hard_delete_requires_force_for_player_and_static_references(self):
        with contextlib.closing(sqlite3.connect(self.main)) as database, database:
            database.executemany("INSERT INTO item VALUES (?, 1000001, ?)", [(1, 5), (2, 10), (3, 0)])
        (self.resources / "server_data.json").write_text(
            json.dumps(
                server_data(
                    achievement_reward=[{"achievement_id": 1, "rewards": [{"add_type": 1000, "item_id": 1000001}]}],
                    sticker_shop=[
                        {"id_string": "exchange", "name": "Exchange", "costs": [], "add_type": 1000, "item_id": 1000001}
                    ],
                )
            )
        )
        with contextlib.closing(sqlite3.connect(self.live)) as database, database:
            database.execute("INSERT INTO live_goal_reward_m VALUES (5, 1000, 1000001)")
        response = self.client.delete(f"{API}/general/1000001", headers=CSRF)
        self.assertEqual(response.status_code, 409, response.text)
        stats = response.json()
        self.assertEqual((stats["owner_count"], stats["total_amount"]), (2, 15))
        self.assertEqual(len(stats["static_references"]), 3)
        self.assertFalse(self.remote.mutations)
        response = self.client.delete(f"{API}/general/1000001?force=true", headers=CSRF)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["deleted"])
        self.assertNotIn("items/general/1000001/item.json", self.remote.files)

    def test_remote_song_template_rewards_block_unsynced_delete(self):
        self.put_file(
            "songs/global/reward_templates.json", item_validation.encode({"a": {"add_type": 1000, "item_id": 1000001}})
        )
        self.put_file(
            "songs/tracks/1/track.json",
            item_validation.encode(
                {"settings": [{"entries": [{"goal_rewards": [{"template": "a", "overrides": {}}]}]}]}
            ),
        )
        response = self.client.delete(f"{API}/general/1000001", headers=CSRF)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertTrue(response.json()["static_references"][0].startswith("songs/tracks/1"))

    def test_usage_verification_failure_blocks_force_delete(self):
        self.main.unlink()
        response = self.client.delete(f"{API}/general/1000001?force=true", headers=CSRF)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(self.remote.mutations)

    def test_preview_serves_custom_then_official_and_rejects_missing_paths(self):
        item_bundle_fixtures.install_asset(self.catalog / "items", PNG, ICON)
        previews = self.catalog / "previews"
        (previews / "images").mkdir(parents=True)
        webp = b"RIFFfixtureWEBP"
        (previews / "images/icon.webp").write_bytes(webp)
        official = {
            "schema_version": 1,
            "items": {
                ICON: {
                    "file": "images/icon.webp",
                    "content_type": "image/webp",
                    "size": len(webp),
                    "sha256": hashlib.sha256(webp).hexdigest(),
                }
            },
        }
        (previews / "manifest.json").write_bytes(item_validation.encode(official))
        response = self.client.get(f"{API}/assets/{ICON}")
        self.assertEqual(response.content, PNG)
        self.assertEqual(response.headers["X-Asset-Source"], "items")
        metadata_path = self.catalog / "items/catalog_meta.json"
        metadata = json.loads(metadata_path.read_bytes())
        metadata["documents"]["recovery"]["1"]["asset_overrides"] = {}
        metadata_path.write_bytes(item_validation.encode(metadata))
        (self.catalog / "items/assets_manifest.json").write_text('{"assets": {}}')
        response = self.client.get(f"{API}/assets/{ICON}")
        self.assertEqual(response.content, webp)
        self.assertEqual(response.headers["X-Asset-Source"], "previews")
        self.assertEqual(self.client.get(f"{API}/assets/missing.png").status_code, 404)
        self.assertEqual(self.client.get(f"{API}/assets/assets/%2E%2E/item.db_").status_code, 400)

    def test_installed_metadata_controls_origins_archive_filters_and_local_detail(self):
        document = general(1000001, "custom") | {"archived": True}
        path = self.catalog / "items/catalog_meta.json"
        metadata = json.loads(path.read_bytes())
        metadata["revision"] = "installed"
        metadata["documents"]["general"]["1000001"] = document
        path.write_bytes(item_validation.encode(metadata))
        result = self.client.get(API, params={"status": "archived", "origin": "custom"}).json()
        self.assertEqual(result["total"], 1)
        self.assertFalse(result["items"][0]["in_game_usable"])
        self.assertEqual(self.client.get(API, params={"status": "active"}).json()["total"], 4)
        self.settings.repo = ""
        detail = self.client.get(f"{API}/general/1000001")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["base_commit_sha"], "installed")
        self.assertFalse(detail.json()["can_restore"])

    def test_recovery_ownership_uses_separate_inventory_and_force_confirmation(self):
        self.put_file("items/recovery/1000001/item.json", item_validation.encode(recovery(1000001)))
        with contextlib.closing(sqlite3.connect(self.main)) as database, database:
            database.execute("INSERT INTO item VALUES (1, 1000001, 99)")
            database.execute("INSERT INTO recovery_item VALUES (2, 1000001, 7)")
        response = self.client.delete(f"{API}/recovery/1000001", headers=CSRF)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["total_amount"], 7)
        self.assertEqual(self.client.delete(f"{API}/recovery/1000001?force=true", headers=CSRF).status_code, 200)

    def test_missing_static_config_blocks_even_forced_delete(self):
        (self.resources / "server_data.json").unlink()
        response = self.client.delete(f"{API}/general/1000001?force=true", headers=CSRF)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertFalse(self.remote.mutations)

    def test_png_pixel_stream_and_sqlite_integer_overflow_are_rejected(self):
        content = bytearray(PNG)
        position = 8
        while content[position + 4 : position + 8] != b"IDAT":
            position += struct.unpack_from(">I", content, position)[0] + 12
        length = struct.unpack_from(">I", content, position)[0]
        content[position + 8 : position + 8 + length] = b"x" * length
        struct.pack_into(
            ">I", content, position + 8 + length, zlib.crc32(content[position + 4 : position + 8 + length])
        )
        response = self.client.post(
            f"{API}/recovery",
            json=self.edit(recovery(), asset_uploads={"icon.png": base64.b64encode(content).decode()}),
            headers=CSRF,
        )
        self.assertEqual(response.status_code, 422)
        document = general(1000002, "custom")
        document["item"]["effect_value"] = 2**63
        self.assertEqual(self.client.post(f"{API}/general", json=self.edit(document), headers=CSRF).status_code, 422)
        self.assertFalse(self.remote.mutations)

    def test_general_creation_assigns_id_to_owned_subtables(self):
        document = general(1000002, "custom")
        document["item"]["item_id"] = None
        document["buff"] = {"buff_type": 1, "buff_logic": 1, "buff_amount": 125, "limit_logic": 2, "limit_amount": 600}
        document["expire"] = {"add_type": 1000, "expire_date": "2027/1/1 00:00:00"}
        response = self.client.post(f"{API}/general", json=self.edit(document), headers=CSRF)
        self.assertEqual(response.status_code, 201, response.text)
        stored = json.loads(self.remote.files["items/general/1000002/item.json"])
        self.assertEqual(stored["buff"]["item_id"], 1000002)
        self.assertIsNone(stored["buff"]["event_id"])
        self.assertEqual(stored["expire"]["item_id"], 1000002)

    def test_configured_server_data_references_and_schema_validation(self):
        configured = self.root / "configured-server-data.json"
        configured.write_text(
            json.dumps(
                server_data(
                    achievement_reward=[{"achievement_id": 1, "rewards": [{"add_type": 1000, "item_id": 1000001}]}]
                )
            )
        )
        # The default fixture remains valid and has no references.
        with unittest.mock.patch.object(config, "get_server_data_path", return_value=str(configured)):
            response = self.client.delete(f"{API}/general/1000001", headers=CSRF)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertTrue(response.json()["static_references"])
            for content in ("{}", '{"secretbox_data": "invalid"}', "not json"):
                configured.write_text(content)
                self.assertEqual(self.client.delete(f"{API}/general/1000001?force=true", headers=CSRF).status_code, 503)
        self.assertFalse(self.remote.mutations)

    def test_incoming_exchanges_block_forced_and_unforced_deletion(self):
        document = general(1)
        document["item_exchange"] = {"item_id": 1, "next_item_id": 1000001, "amount": 1, "game_coin_amount": 0}
        self.put_file("items/general/1/item.json", item_validation.encode(document))
        for force in ("false", "true"):
            response = self.client.delete(f"{API}/general/1000001?force={force}", headers=CSRF)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertFalse(response.json()["forceable"])
            self.assertIn("exchange", response.json()["reason"])
        self.assertIn("items/general/1000001/item.json", self.remote.files)
        self.assertFalse(self.remote.mutations)

    def test_ownership_is_sampled_after_remote_reference_scan(self):
        original = songs.RepositoryTracks.read_documents

        async def acquire_item_during_scan(index, repo, head, tree, paths):
            documents = await original(index, repo, head, tree, paths)
            with contextlib.closing(sqlite3.connect(self.main)) as database, database:
                database.execute("INSERT INTO item VALUES (7, 1000001, 9)")
            return documents

        with unittest.mock.patch.object(songs.RepositoryTracks, "read_documents", acquire_item_during_scan):
            response = self.client.delete(f"{API}/general/1000001", headers=CSRF)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["total_amount"], 9)
        self.assertFalse(self.remote.mutations)

    def test_duplicate_reinforcement_targets_rejected_on_create_and_edit(self):
        for creating in (True, False):
            identity = 1000002 if creating else 1000001
            document = general(identity, "custom")
            document["unit_reinforce"] = {"reinforce_type": 1, "addition_value": 10}
            document["unit_reinforce_target_units"] = [{"unit_id": 1}, {"unit_id": 1}]
            response = self.client.request(
                "POST" if creating else "PUT",
                f"{API}/general" + ("" if creating else f"/{identity}"),
                json=self.edit(document),
                headers=CSRF,
            )
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("Duplicate reinforcement", response.json()["detail"])
        self.assertFalse(self.remote.mutations)

    def test_indexed_png_chunk_regressions(self):
        valid, invalid = item_png_fixtures.indexed_cases()
        for name, content in valid.items():
            with self.subTest(name=name):
                self.assertEqual(item_validation.decode_png(base64.b64encode(content).decode()), content)
        for name, content in invalid.items():
            with self.subTest(name=name), self.assertRaises(fastapi.HTTPException) as raised:
                item_validation.decode_png(base64.b64encode(content).decode())
            self.assertEqual(raised.exception.status_code, 422)

    def test_listing_reuses_immutable_baseline_snapshot(self):
        item_store._baseline_documents.cache_clear()
        original = song_store.read_database
        opened = []

        def read_database(path):
            if path == self.baseline.resolve():
                opened.append(path)
            return original(path)

        with unittest.mock.patch.object(song_store, "read_database", side_effect=read_database):
            for _ in range(2):
                response = self.client.get(API)
                self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(opened), 1)
        document = item_store.baseline("general", 1)
        document["item"]["name"] = "mutated copy"
        self.assertEqual(item_store.baseline("general", 1)["item"]["name"], "Item")

    def test_oversized_decoded_png_is_413_and_malformed_content_is_422(self):
        encoded = base64.b64encode(b"x" * (20 * 1024**2 + 1)).decode()
        self.assertLess(len(encoded), 28 * 1024**2)
        with self.assertRaises(fastapi.HTTPException) as raised:
            item_validation.decode_png(encoded)
        self.assertEqual(raised.exception.status_code, 413)
        response = self.client.post(
            f"{API}/recovery", json=self.edit(recovery(), asset_uploads={"large.png": encoded}), headers=CSRF
        )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertFalse(self.remote.mutations)
        with self.assertRaises(fastapi.HTTPException) as raised:
            item_validation.decode_png(base64.b64encode(b"invalid PNG").decode())
        self.assertEqual(raised.exception.status_code, 422)

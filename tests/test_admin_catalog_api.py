"""Exercise local catalog APIs and multi-size ordinary-image previews."""

import contextlib
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
import unittest.mock

import fastapi.testclient
import PIL.Image

from npps4.admin_api import app, auth, catalog_routes
from npps4.config import config, data
from npps4.system import unit_catalog


class AdminCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = auth.hash_password("catalog-test")

    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(unittest.mock.patch.object(config, "get_static_assets_directory", return_value=self.root))
        settings = data._AdminAPI(admin_password_hash=self.password, cookie_secure=False, auto_start_collector=False)
        self.client = self.enterContext(fastapi.testclient.TestClient(app.create_app(settings)))
        self.client.post("/api/v1/auth/login", json={"password": "catalog-test"})

    def unit_catalog_fixture(self):
        directory = self.root / "units"
        directory.mkdir()
        cards = [
            (49, 28, "R", 3, None, {}),
            (50, 29, "R", 6, None, {}),
            (132, 127, "UR", 3, 3, {"growth": {"mode": "manual"}}),
            (133, 128, "UR", 6, 1, {}),
            (1000001, 1000001, "UR", 6, 4, {"art": {"main": "main.png"}}),
        ]
        curves = {
            str(curve): [[0, index * curve, index * curve * 2, index * curve * 3] for index in range(401)]
            for curve in (1, 3, 4)
        }
        documents = {
            "centers": {
                "zh-CN": {"name": {"1_3": "甜美力量", "1_6": "甜美之心"}},
                "ja": {"name": {"1_3": "スマイルパワー", "1_6": "スマイルハート"}},
                "en": {"name": {"1_3": "Smile Power", "1_6": "Smile Heart"}},
            },
            "growth": {"54": [[0, 0, 0, 0]]},
            "limitGrowth": curves,
            "relationships": {},
        }
        with contextlib.closing(sqlite3.connect(directory / "unit_catalog.sqlite")) as database, database:
            database.executescript("""
                CREATE TABLE units (
                    unit_id INTEGER PRIMARY KEY, unit_number INTEGER, rarity TEXT, color TEXT, kind INTEGER,
                    unit_type_id INTEGER, name TEXT, title TEXT, skill_id INTEGER, leader_type INTEGER,
                    is_custom INTEGER, unit_level_limit_id INTEGER, search_text TEXT, card_json TEXT,
                    override_json TEXT, native_json TEXT
                );
                CREATE TABLE catalog_documents (name TEXT PRIMARY KEY, document_json TEXT);
            """)
            for identity, number, rarity, rate, limit_id, override in cards:
                card = {
                    "id": identity,
                    "no": number,
                    "rarity": rarity,
                    "color": "Smile",
                    "kind": 1,
                    "who": 1,
                    "sid": 4,
                    "lid": 1,
                    "lead": 1,
                    "rate": rate,
                    "pattern": 54,
                }
                database.execute(
                    "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        identity,
                        number,
                        rarity,
                        "Smile",
                        1,
                        1,
                        "Member",
                        "",
                        4,
                        1,
                        identity >= 1000001,
                        limit_id,
                        "member",
                        json.dumps(card),
                        json.dumps(override),
                        json.dumps({"unit_id": identity}),
                    ),
                )
            database.executemany(
                "INSERT INTO catalog_documents VALUES (?, ?)",
                [(name, json.dumps(document)) for name, document in documents.items()],
            )
        return curves

    def test_leader_name_search_uses_effect_and_rate_in_each_language(self):
        self.unit_catalog_fixture()
        with unittest.mock.patch(
            "npps4.admin_api.github_repo.GitHubRepository", side_effect=AssertionError("browse called GitHub")
        ):
            for query, expected in (
                ("Smile Power", [49, 132]),
                ("スマイルパワー", [49, 132]),
                ("甜美力量", [49, 132]),
                ("Smile Heart", [50, 133, 1000001]),
                ("スマイルハート", [50, 133, 1000001]),
                ("甜美之心", [50, 133, 1000001]),
            ):
                with self.subTest(query=query):
                    response = self.client.get("/api/v1/members/catalog", params={"q": query})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual([card["id"] for card in response.json()["items"]], expected)

    def test_unit_details_expose_the_selected_limit_curve(self):
        curves = self.unit_catalog_fixture()
        expected_offsets = {
            132: [[0, 3, 6, 9], [0, 150, 300, 450], [0, 1200, 2400, 3600]],
            133: [[0, 1, 2, 3], [0, 50, 100, 150], [0, 400, 800, 1200]],
            1000001: [[0, 4, 8, 12], [0, 200, 400, 600], [0, 1600, 3200, 4800]],
        }
        for identity, limit_id in ((49, None), (132, 3), (133, 1), (1000001, 4)):
            with self.subTest(identity=identity):
                response = self.client.get(f"/api/v1/members/catalog/{identity}")
                self.assertEqual(response.status_code, 200, response.text)
                detail = response.json()
                self.assertEqual(detail["unit_level_limit_id"], limit_id)
                self.assertEqual(detail["limit_growth"], curves)
                if limit_id is not None:
                    offsets = detail["limit_growth"][str(limit_id)]
                    self.assertEqual([offsets[level - 100] for level in (101, 150, 500)], expected_offsets[identity])

    def preview_fixture(self):
        directory = self.root / "previews"
        (directory / "images").mkdir(parents=True)
        variants = {}
        for name, size in (("thumb", 4), ("medium", 8), ("full", 16)):
            output = io.BytesIO()
            PIL.Image.new("RGB", (size, size), (10, 40, 90)).save(output, "WEBP")
            payload = output.getvalue()
            digest = hashlib.sha256(payload).hexdigest()
            filename = f"images/{digest}.webp"
            (directory / filename).write_bytes(payload)
            variants[name] = {"file": filename, "size": len(payload), "sha256": digest, "content_type": "image/webp"}
        entry = variants["full"] | {"variants": variants}
        keys = (
            "units/official/132/avatar_normal.png",
            "units/official/132/normal.png",
            "frames/ur.png",
            "units/custom/1000001/assets/main.png",
            "events/definitions/" + "a" * 32 + "/assets/banner.png",
            "events/definitions/" + "a" * 32 + "/assets/background.png",
            "assets/image/item/icon.png",
            "assets/image/live/cover.png",
        )
        (directory / "manifest.json").write_text(json.dumps({"schema_version": 1, "items": dict.fromkeys(keys, entry)}))
        return keys, variants

    def test_previews_are_authenticated_and_resolve_variants(self):
        keys, variants = self.preview_fixture()
        for key in keys:
            response = self.client.get("/api/v1/previews/" + key, params={"variant": "thumb"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(hashlib.sha256(response.content).hexdigest(), variants["thumb"]["sha256"])
        self.assertEqual(
            self.client.get("/api/v1/previews/" + keys[0], params={"variant": "card"}).content,
            (self.root / "previews" / variants["medium"]["file"]).read_bytes(),
        )
        self.assertEqual(self.client.get("/api/v1/previews/not-found.png").status_code, 404)
        with self.assertRaisesRegex(Exception, "Unsafe"):
            catalog_routes.resolve_preview("../secret", "full")
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/v1/previews/" + keys[0]).status_code, 401)
        self.assertEqual(self.client.get("/api/v1/members/catalog").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/events").status_code, 401)

    def test_missing_and_corrupt_catalogs_fail_closed(self):
        self.assertEqual(self.client.get("/api/v1/members/catalog").status_code, 503)
        self.assertEqual(self.client.get("/api/v1/events").status_code, 503)
        (self.root / "units").mkdir()
        (self.root / "units/unit_catalog.sqlite").write_bytes(b"broken")
        self.assertEqual(self.client.get("/api/v1/members/catalog").status_code, 503)
        keys, variants = self.preview_fixture()
        (self.root / "previews" / variants["full"]["file"]).write_bytes(b"broken")
        self.assertEqual(self.client.get("/api/v1/previews/" + keys[0]).status_code, 503)
        manifest = self.root / "previews/manifest.json"
        manifest.write_text("not json")
        self.assertEqual(self.client.get("/api/v1/previews/" + keys[0]).status_code, 503)
        manifest.write_text(json.dumps({"items": []}))
        self.assertEqual(self.client.get("/api/v1/previews/" + keys[0]).status_code, 503)

    def test_local_unpublished_event_summary_and_detail(self):
        directory = self.root / "events"
        directory.mkdir()
        identity = "a" * 32
        schedule = {
            name: value
            for name, value in zip(
                ("start_at", "end_at", "settle_until", "close_at"),
                (
                    "2027-01-02T08:00:00+00:00",
                    "2027-01-09T07:00:00+00:00",
                    "2027-01-09T07:10:00+00:00",
                    "2027-01-16T07:00:00+00:00",
                ),
                strict=True,
            )
        }
        event = {"name": "Unpublished", "k": 0, "revision": 1, "schedule": schedule}
        with contextlib.closing(sqlite3.connect(directory / "event_catalog.sqlite")) as database, database:
            database.executescript("""
                CREATE TABLE events (event_id TEXT, summary_json TEXT, state TEXT, published_event_id INTEGER,
                    published_revision INTEGER, published_saved_revision INTEGER, start_at INTEGER);
                CREATE TABLE event_details (event_id TEXT, event_json TEXT, songs_json TEXT, rewards_json TEXT,
                    rules_json TEXT, preset_json TEXT);
                CREATE TABLE templates (template_id TEXT, template_json TEXT);
                CREATE TABLE presets (kind TEXT, preset_json TEXT);
                CREATE TABLE reward_references (reference_id TEXT, reference_json TEXT);
            """)
            database.execute(
                "INSERT INTO events VALUES (?, ?, 'unpublished', NULL, NULL, NULL, 1)", (identity, json.dumps(event))
            )
            database.execute(
                "INSERT INTO event_details VALUES (?, ?, ?, ?, ?, ?)",
                (identity, json.dumps(event), "[1]", '[[0,"1","0","u50","1"]]', "{}", "{}"),
            )
            database.execute("INSERT INTO templates VALUES ('jp-0-0', '{}')")
            database.execute("INSERT INTO presets VALUES ('marathon', '{}')")
            database.execute("INSERT INTO reward_references VALUES ('prizes', '[\"gold\"]')")
        repo = unittest.mock.Mock(configured=False, token=None, repo="", branch="main")
        with unittest.mock.patch("npps4.admin_api.github_repo.GitHubRepository", return_value=repo):
            summary = self.client.get("/api/v1/events").json()
            self.assertEqual(summary["events"][0]["state"], "unpublished")
            self.assertNotIn("songs", summary["events"][0])
            self.assertEqual(summary["prizes"], ["gold"])
            detail = self.client.get("/api/v1/events/" + identity).json()["document"]
            self.assertEqual(detail["songs"], [1])
            self.assertEqual(detail["times"][0], "2027-01-02T16:00")
            self.assertEqual(self.client.get("/api/v1/events/deployment").status_code, 200)
            repo.get_head_commit.assert_not_called()

    @unittest.skipUnless(os.environ.get("SIF_TEST_CATALOG"), "Set SIF_TEST_CATALOG to a built catalog directory")
    def test_actual_builder_catalog_594(self):
        root = pathlib.Path(os.environ["SIF_TEST_CATALOG"])
        with (
            unittest.mock.patch.object(config, "get_static_assets_directory", return_value=root),
            unittest.mock.patch(
                "npps4.admin_api.github_repo.GitHubRepository", side_effect=AssertionError("browse called GitHub")
            ),
        ):
            response = self.client.get("/api/v1/members/catalog")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["total"], 3828)
            for query in ("No.127", "ID:132", "skill:58"):
                result = self.client.get("/api/v1/members/catalog", params={"q": query}).json()
                self.assertTrue(any(card["id"] == 132 for card in result["items"]))
            for query in ("甜美力量", "スマイルパワー", "Smile Power"):
                result = self.client.get("/api/v1/members/catalog", params={"q": query, "page_size": 96}).json()
                self.assertTrue(any(card["id"] == 49 for card in result["items"]), query)
            direct = self.client.get(
                "/api/v1/members/catalog", params={"q": "ID:132", "rarity": "N", "kind": "4"}
            ).json()
            self.assertEqual([card["id"] for card in direct["items"]], [132])
            aliases = self.client.get("/api/v1/members/catalog", params={"q": "果皇", "page_size": 48}).json()
            self.assertGreater(aliases["total"], 0)
            self.assertTrue(all(card["who"] == 1 for card in aliases["items"]))
            pairs = self.client.get("/api/v1/members/catalog", params={"q": "pair", "page_size": 96}).json()
            self.assertGreater(pairs["total"], 0)
            for direction in ("asc", "desc"):
                result = self.client.get(
                    "/api/v1/members/catalog",
                    params={"sort": "stat:1:pure", "direction": direction, "page_size": 96},
                ).json()
                stats = [card["stats"][1][3] for card in result["items"]]
                self.assertEqual(stats, sorted(stats, reverse=direction == "desc"))
            self.assertEqual(
                self.client.get("/api/v1/members/catalog", params={"sort": "stat:" + "9" * 100 + ":pure"}).status_code,
                422,
            )
            detail = self.client.get("/api/v1/members/catalog/132").json()
            self.assertEqual(detail["card"]["no"], 127)
            self.assertTrue(detail["growth"])
            self.assertTrue(detail["skill_levels"])
            self.assertTrue(detail["pairs"])
            self.assertEqual(self.client.get("/api/v1/members/catalog", params={"page_size": 25}).status_code, 422)

    @unittest.skipUnless(os.environ.get("SIF_TEST_CATALOG"), "Set SIF_TEST_CATALOG to a built catalog directory")
    def test_actual_event_and_plain_preview_builders(self):
        root = pathlib.Path(os.environ["SIF_TEST_CATALOG"])
        repo = unittest.mock.Mock(configured=False, token=None, repo="", branch="main")
        with (
            unittest.mock.patch.object(config, "get_static_assets_directory", return_value=root),
            unittest.mock.patch("npps4.admin_api.github_repo.GitHubRepository", return_value=repo),
        ):
            overrides = self.client.get("/api/v1/members/overrides")
            custom = self.client.get("/api/v1/members/custom")
            self.assertEqual(overrides.status_code, 200, overrides.text)
            self.assertEqual(custom.status_code, 200, custom.text)
            self.assertIsNone(overrides.json()["base_commit_sha"])
            editor = self.client.get("/api/v1/members/132/overrides")
            self.assertEqual(editor.status_code, 200, editor.text)
            self.assertEqual(editor.json()["original"]["native"]["unit_id"], 132)
            summary = self.client.get("/api/v1/events")
            self.assertEqual(summary.status_code, 200, summary.text)
            template_id = next(iter(summary.json()["templates"]))
            self.assertEqual(self.client.get("/api/v1/events/templates/" + template_id).status_code, 200)
            event = summary.json()["events"][0]
            self.assertEqual((event["name"], event["state"]), ("Fixture unpublished", "unpublished"))
            detail = self.client.get("/api/v1/events/" + event["id"])
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["document"]["rows"][0][3], "u50")
            for path in (
                event["previews"]["banner"],
                event["previews"]["background"],
                "/api/v1/previews/units/official/132/normal.png",
            ):
                sizes = [self.client.get(path, params={"variant": variant}) for variant in ("thumb", "medium", "full")]
                self.assertTrue(all(response.status_code == 200 for response in sizes), path)
                self.assertTrue(all(response.headers["content-type"] == "image/webp" for response in sizes))

    @unittest.skipUnless(os.environ.get("SIF_TEST_EDITED_CATALOG"), "Set SIF_TEST_EDITED_CATALOG to an edited build")
    def test_actual_edited_catalog_keeps_original_and_custom_art(self):
        root = pathlib.Path(os.environ["SIF_TEST_EDITED_CATALOG"])
        repo = unittest.mock.Mock(configured=False, token=None, repo="", branch="main")
        with (
            unittest.mock.patch.object(config, "get_static_assets_directory", return_value=root),
            unittest.mock.patch("npps4.admin_api.github_repo.GitHubRepository", return_value=repo),
        ):
            detail = self.client.get("/api/v1/members/catalog/132").json()
            self.assertEqual(detail["original"]["card"]["id"], 132)
            self.assertNotEqual(detail["original"]["native"]["pure_max"], detail["native"]["pure_max"])
            editor = self.client.get("/api/v1/members/132/overrides").json()
            self.assertEqual(editor["original"], detail["original"])
            custom = self.client.get("/api/v1/members/catalog/1000001").json()
            self.assertIsNone(custom["original"])
            with contextlib.closing(sqlite3.connect(root / "units/unit_catalog.sqlite")) as database:
                curves = dict(
                    database.execute("SELECT unit_id, unit_level_limit_id FROM units WHERE unit_id IN (132, 1000001)")
                )
            for identity, item in ((132, detail), (1000001, custom)):
                self.assertEqual(item["unit_level_limit_id"], curves[identity])
                if curves[identity] is not None:
                    self.assertIn(str(curves[identity]), item["limit_growth"])
            self.assertEqual(self.client.get(custom["previews"]["main"], params={"variant": "thumb"}).status_code, 200)
            self.assertEqual(custom["previews"]["awakened"], custom["previews"]["main"])
            self.assertEqual(custom["previews"]["awakened_rendered"], custom["previews"]["main_rendered"])

    @unittest.skipUnless(os.environ.get("SIF_TEST_EDITED_CATALOG"), "Set SIF_TEST_EDITED_CATALOG to an edited build")
    def test_actual_edited_native_bundle(self):
        root = pathlib.Path(os.environ["SIF_TEST_EDITED_CATALOG"])
        with unittest.mock.patch.object(config, "get_static_assets_directory", return_value=root):
            self.assertIsNotNone(unit_catalog.get_bundle())

    def test_deployment_status_reports_all_modules(self):
        (self.root / "manifest.json").write_text(
            json.dumps({"commit_sha": "older", "modules": {name: {} for name in ("units", "items", "songs", "events")}})
        )
        from npps4.admin_api import catalog_store

        pending = catalog_store.deployment_status("newer")
        self.assertTrue(all(item["pending_deployment"] for item in pending.values()))
        self.assertTrue(all(item["in_sync"] for item in catalog_store.deployment_status("older").values()))
        (self.root / "manifest.json").unlink()
        self.assertTrue(all(item["pending_deployment"] for item in catalog_store.deployment_status("newer").values()))

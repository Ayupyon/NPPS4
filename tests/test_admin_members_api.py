"""Exercise member overrides against the existing GitHub HTTP fixture."""

import base64
import contextlib
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import fastapi.testclient

from npps4.admin_api import app, auth, catalog_store, custom_members, github_repo, item_validation, members
from npps4.config import config, data

from tests import item_png_fixtures, test_admin_songs_api

API = "/api/v1/members"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
VERSION = {"schema_version": 1, "base_client_version": "59.4"}
RULES = VERSION | {
    "units": {
        "50": [1, "R", 1, 60, [2, 771, 771, 771], 0],
        "52": [1, "R", 2, 60, [2, 771, 771, 771], 0],
        "53": [1, "R", 3, 60, [2, 771, 771, 771], 0],
        "54": [1, "SR", 1, 80, [2, 771, 771, 771], 0],
        "55": [7, "R", 1, 60, [2, 771, 771, 771], 0],
        "132": [58, "UR", 1, 500, [2, 1491, 1491, 1491], 1],
        "202": [0, "N", 1, 40, [1, 1, 1, 1], -1],
        "390": [500, "UR", 4, 1, [1, 1, 1, 1], -1],
        "3989": [0, "N", 1, 1, [1, 1, 1, 1], -1],
        "1336": [763, "UR", 5, 500, [2, 1491, 1491, 1491], 1],
        "2972": [0, "UR", 6, 1, [1, 1, 1, 1], -1],
        "3095": [0, "UR", 7, 1, [1, 1, 1, 1], -1],
    },
    "skills": {
        "1": [11, 1, 9, "012"],
        "7": [9, 1, 9, "012"],
        "58": [5, 3, 16, "013"],
        "763": [2000, 3, 16, "0123"],
        "500": [0, 0, 1, ""],
    },
}
TEMPLATE = {"sid": 7, "effect": 9, "trigger": 1}
GROWTH = {"mode": "manual", "curve": 1, "levels": [1, 40, 60], "edits": {"manual.22.2": "4000"}}
CARD_PNG = base64.b64encode(item_png_fixtures.rgba_png(512, 720)).decode("ascii")


class AdminMembers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = auth.hash_password("member-tests")

    def setUp(self):
        self.initial = VERSION | {
            "overrides": {"52": {"unitId": 52, "changes": {"skill.1.0": 8, "stat.0": 8}, "growth": GROWTH}}
        }
        self.remote = test_admin_songs_api.GitHubMock(
            {
                members.PATH: self.initial,
                members.RULES: RULES,
                custom_members.PATH: VERSION | {"members": {}},
                custom_members.RULES: VERSION
                | {
                    "bases": {
                        "R.Pure": 50,
                        "2.R.Pure": 52,
                        "3.R.Pure": 53,
                        "4.UR.All": 390,
                        "5.UR.Smile": 1336,
                        "6.UR.Smile": 2972,
                        "7.UR.Smile": 3095,
                    },
                    "tags": [4],
                    "leaders": [112],
                },
            }
        )
        settings = data.StaticAssetsGitHub(repo="example/assets", token_env="MEMBER_TEST_TOKEN")
        self.enterContext(unittest.mock.patch.object(config, "get_static_assets_github", return_value=settings))
        self.enterContext(unittest.mock.patch.dict(os.environ, {"MEMBER_TEST_TOKEN": "test-token"}))
        repo_class = github_repo.GitHubRepository
        self.enterContext(
            unittest.mock.patch.object(
                github_repo, "GitHubRepository", side_effect=lambda: repo_class(self.remote.transport)
            )
        )
        admin = data._AdminAPI(admin_password_hash=self.password_hash, cookie_secure=False, auto_start_collector=False)
        self.client = self.enterContext(fastapi.testclient.TestClient(app.create_app(admin)))
        self.client.post("/api/v1/auth/login", json={"password": "member-tests"})

    def put(self, changes: dict, group: list | None = None, identity: int = 50, **extra):
        return self.client.put(
            f"{API}/{identity}/overrides",
            headers=CSRF,
            json={
                "base_commit_sha": self.remote.head,
                "sync_unit_ids": group or [],
                "document": {"unitId": identity, "changes": changes, **extra},
            },
        )

    def installed_peer_catalog(self) -> pathlib.Path:
        """Create a catalog where member 52 still has a deployed skill override."""
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = root / "units"
        directory.mkdir()
        rules = json.loads(json.dumps(RULES))
        rules["units"]["52"][0] = 7
        rules["units"]["1000001"] = rules["units"]["50"][:]
        original = {"id": 52, "sid": 1, "rarity": "R", "kind": 2}
        cards = (
            ({"id": 50, "sid": 1, "rarity": "R", "kind": 1}, {}, False),
            (original | {"sid": 7}, {"skillTemplate": TEMPLATE}, False),
            ({"id": 1000001, "sid": 1, "rarity": "R", "kind": 1}, {"art": {}}, True),
        )
        with contextlib.closing(sqlite3.connect(directory / "unit_catalog.sqlite")) as database, database:
            database.executescript("""
                CREATE TABLE units (
                    unit_id INTEGER PRIMARY KEY, is_custom INTEGER, unit_level_limit_id INTEGER,
                    card_json TEXT, native_json TEXT, override_json TEXT
                );
                CREATE TABLE catalog_documents (name TEXT PRIMARY KEY, document_json TEXT);
            """)
            for card, override, custom in cards:
                database.execute(
                    "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        card["id"],
                        custom,
                        None,
                        json.dumps(card),
                        json.dumps({"unit_id": card["id"]}),
                        json.dumps(override),
                    ),
                )
            documents = {
                "editor-rules": rules,
                "relationships": {},
                "original_unit:52": {"card": original, "native": {"unit_id": 52}},
            }
            database.executemany(
                "INSERT INTO catalog_documents VALUES (?, ?)",
                [(name, json.dumps(document)) for name, document in documents.items()],
            )
        return root

    def test_sync_and_restore(self):
        original = self.client.get(API + "/overrides").json()
        target = {"repo": "example/assets", "branch": "main", "path": "units/overrides.json"}
        self.assertEqual(original, {"base_commit_sha": "base", "target": target, "document": self.initial})
        result = self.put({"stat.0": 7, "skill.1.2": 4}, [50, 52], skillTemplate=TEMPLATE)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["document"], self.client.get(API + "/overrides").json()["document"])
        self.assertEqual(result.json()["target"]["path"], "units/overrides/50/override.json")
        self.assertEqual(result.json()["base_commit_sha"], self.remote.head)
        self.assertEqual(json.loads(self.remote.files[members.PATH])["overrides"], {})
        for identity in (50, 52):
            self.assertEqual(self.client.get(f"{API}/{identity}/overrides").json()["original_peer_ids"], [50, 52])
        records = {key: json.loads(self.remote.files[f"units/overrides/{key}/override.json"]) for key in ("50", "52")}
        self.assertEqual(
            records["52"],
            {"unitId": 52, "changes": {"skill.1.2": 4, "stat.0": 8}, "skillTemplate": TEMPLATE, "growth": GROWTH},
        )
        self.assertEqual(self.put({}).status_code, 200)
        restored = self.client.get(API + "/overrides").json()["document"]["overrides"]
        self.assertEqual(restored, {"52": records["52"]})

    def test_parameters_and_growth(self):
        result = self.put({"skill.1.1": 0}, [50, 52])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(
            result.json()["document"]["overrides"]["52"]["changes"], {"skill.1.0": 8, "stat.0": 8, "skill.1.1": 0}
        )
        growth = {"mode": "custom", "curve": 2, "levels": [1, 100, 500], "edits": {"custom.500.1": "20000"}}
        result = self.put({"extra.0": 10, "rate": 12, "skill.16.3": 9.125}, identity=132, growth=growth)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["document"]["overrides"]["132"]["growth"], growth)

    def test_reject_bad_input_before_commit(self):
        for group in ([50], [52, 52], [50, 52, 53], [50, 54], [50, 55]):
            self.assertEqual(self.put({"skill.1.1": 55}, group).status_code, 422)
        for changes in (
            {"stat.0": 1},
            {"rate": True},
            {"skill.1.1": 101},
            {"skill.10.0": 20},
            {"skill.1.5": 3},
            {"skill.1.1": 33.5},
            {"skill.1.3": 2},
            {"extra.0": 5},
            {"x": 5},
        ):
            self.assertEqual(self.put(changes).status_code, 422, changes)
        self.assertEqual(self.put({}, identity=999).status_code, 422)
        self.assertEqual(self.put({}, skillTemplate=TEMPLATE | {"effect": 11}).status_code, 422)
        self.assertEqual(self.put({}, growth=GROWTH | {"edits": {"custom.2.1": "7"}}).status_code, 422)
        self.assertEqual(self.put({}, growth=GROWTH | {"levels": [1, 61]}).status_code, 422)
        self.assertEqual(self.put({"skill.16.3": 1.2345}, identity=132).status_code, 422)
        self.assertEqual(self.remote.head, "base")
        self.assertFalse(any(call[0] == "POST" for call in self.remote.calls))

    def test_custom_card_kinds(self):
        path = API + "/custom"
        png = CARD_PNG

        def post(record):
            return self.client.post(path, headers=CSRF, json={"base_commit_sha": self.remote.head, "document": record})

        practice = {
            "kind": 4,
            "name": "Test",
            "title": "",
            "rarity": "UR",
            "color": "All",
            "baseId": 390,
            "awakenedOnly": False,
            "art": {"main": png},
            "sid": 500,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "changes": {},
            "growth": {"mode": "original", "curve": 1, "levels": [1], "edits": {}},
        }
        box = practice | {
            "kind": 5,
            "color": "Smile",
            "baseId": 1336,
            "awakenedOnly": True,
            "sid": 763,
            "lead": 112,
            "growth": GROWTH | {"levels": [1, 100, 500]},
        }
        costume = practice | {"kind": 6, "color": "Smile", "baseId": 2972, "awakenedOnly": True, "sid": 0}
        rival = costume | {"kind": 7, "baseId": 3095, "awakenedOnly": False}
        for bad in (
            box | {"awakenedOnly": False},
            box | {"sid": 500},
            box | {"kind": 1},
            box | {"kind": True},
            practice | {"sid": 7},
            practice | {"growth": GROWTH},
            practice | {"lead": 112},
            rival | {"art": {"main": png, "awakened": png}},
            rival | {"awakenedOnly": True},
            costume | {"sid": 500},
            costume | {"awakenedOnly": False},
        ):
            self.assertEqual(post(bad).status_code, 422, bad)
        self.assertEqual(self.remote.head, "base")
        for row in (box, practice, costume, rival):
            result = post(row)
            self.assertEqual(result.status_code, 200, result.text)
            stored = result.json()["document"]["members"][str(result.json()["id"])]
            self.assertEqual((stored["kind"], stored["awakenedOnly"]), (row["kind"], row["awakenedOnly"]))

    def test_free_crop_streaming_validation(self):
        for width, height in ((10000, 11), (11, 10000), (4096, 4096)):
            source = item_png_fixtures.rgba_png(width, height)
            item_validation.validate_png(source, crop_source=True)
            with self.assertRaises(ValueError):
                item_validation.validate_png(source)
        with self.assertRaisesRegex(ValueError, "scanline filter"):
            item_validation.validate_png(item_png_fixtures.rgba_png(9000, 33, last_filter=5), crop_source=True)

    def test_custom_art_framing(self):
        path = API + "/custom"
        small = "iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII="
        card = (
            "iVBORw0KGgoAAAANSUhEUgAAAgAAAALQAQAAAADOPfV4AAAARElEQVR4nO3BMQEAA"
            "ADCoPVPbQsvoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
            "AAAAAAAHgYttAAAdHeXWsAAAAASUVORK5CYII="
        )
        fixed = {"mode": "fixed"}
        crop = {"mode": "crop", "zoom": 140, "x": 0, "y": 0.75, "rendered": card}
        record = {
            "name": "Test",
            "title": "",
            "baseId": 50,
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "growth": GROWTH,
            "changes": {},
            "art": {"main": small},
            "frames": {"main": crop},
        }

        def write(document, new=False):
            body = {"document": document, "base_commit_sha": self.remote.head}
            if new:
                return self.client.post(path, headers=CSRF, json=body)
            return self.client.put(path + "/1000001", headers=CSRF, json=body)

        for frame in (fixed, crop | {"zoom": 501}, crop | {"x": -1}, crop | {"rendered": small}):
            self.assertEqual(write(record | {"frames": {"main": frame}}, True).status_code, 422)
        self.assertEqual(write(record | {"frames": {"awakened": crop}}, True).status_code, 422)
        self.assertEqual(self.remote.head, "base")
        original = item_png_fixtures.rgba_png(9000, 2000)
        record["art"]["main"] = base64.b64encode(original).decode()
        response = write(record, True)
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()["document"]["members"]["1000001"]
        self.assertEqual(self.remote.files["units/custom/1000001/assets/main.png"], original)
        self.assertEqual(write(saved | {"frames": {}}).status_code, 422)
        self.assertEqual(len(saved["frames"]["main"]["rendered"]), 64)
        self.assertEqual(
            self.client.get(f"{path}/1000001/art/main?ref={self.remote.head}&cropped=true").content,
            base64.b64decode(card),
        )
        self.assertEqual(write(saved | {"title": "NEW"}).status_code, 200)
        changed = saved["frames"]["main"] | {"x": 0.1}
        self.assertEqual(write(saved | {"frames": {"main": changed}}).status_code, 422)
        self.assertEqual(write(saved | {"art": {"main": card}}).status_code, 422)
        self.assertEqual(write(saved | {"frames": {"main": fixed}}).status_code, 422)
        self.assertIn("units/custom/1000001/assets/main-crop.png", self.remote.files)
        self.assertEqual(write(saved | {"art": {"main": card}, "frames": {"main": fixed}}).status_code, 200)
        self.assertNotIn("units/custom/1000001/assets/main-crop.png", self.remote.files)

    def test_custom_member_art_and_isolated_skill(self):
        path = API + "/custom"
        png = CARD_PNG
        record = {
            "name": "自定义",
            "title": "",
            "baseId": 50,
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "sid": 1,
            "skillName": "Custom",
            "lead": 112,
            "bonusTag": 4,
            "bonusColor": 1,
            "growth": GROWTH,
            "changes": {"stat.0": 9, "skill.1.1": 66, "rate": 5, "extra.0": 1},
            "art": {"main": png, "awakened": png},
        }
        body = {"document": record, "base_commit_sha": "base"}
        self.assertEqual(self.client.post(path, json=body).status_code, 403)
        for bad in (
            {"art": {}},
            {"art": {"main": "x"}},
            {"awakenedOnly": True},
            {"color": "Cool"},
            {"changes": {"skill.1.1": 101}},
            {"bonusTag": 5},
            {"sid": 999},
            {"name": "  "},
            {"baseId": 52},
        ):
            self.assertEqual(
                self.client.post(path, headers=CSRF, json=body | {"document": record | bad}).status_code, 422
            )
        self.assertEqual(self.remote.head, "base")
        result = self.client.post(path, headers=CSRF, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["id"], 1000001)
        target = {"repo": "example/assets", "branch": "main", "path": "units/custom.json"}
        self.assertEqual(result.json()["target"]["path"], "units/custom/1000001/unit.json")
        self.assertEqual(self.client.get(path).json()["target"], target)
        self.assertEqual(self.client.get(path + "/1000001").json()["target"]["path"], "units/custom/1000001/unit.json")
        self.assertNotIn("target", json.loads(self.remote.files[custom_members.PATH]))
        saved = self.client.get(path).json()["document"]["members"]["1000001"]
        self.assertEqual(saved["kind"], 1)
        self.assertEqual(len(saved["art"]["main"]), 64)
        self.assertEqual(saved["changes"], record["changes"])
        self.assertEqual(
            self.client.get(f"{path}/1000001/art/main?ref={self.remote.head}").content, base64.b64decode(png)
        )
        self.assertEqual(self.client.post(path, headers=CSRF, json=body).status_code, 409)
        saved["awakenedOnly"] = True
        del saved["art"]["awakened"]
        update = {"document": saved, "base_commit_sha": self.remote.head}
        self.assertEqual(self.client.put(path + "/1000002", headers=CSRF, json=update).status_code, 404)
        self.assertEqual(self.client.put(path + "/1000001", headers=CSRF, json=update).status_code, 200)
        self.assertNotIn("units/custom/1000001/assets/awakened.png", self.remote.files)
        self.assertEqual(self.remote.files["units/custom/1000001/assets/main.png"], base64.b64decode(png))
        self.assertEqual(self.client.get(API + "/overrides").json()["document"], self.initial)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path + "/1000001/art/main?ref=base").status_code, 401)

    def test_editor_open_reads_original_from_same_github_revision(self):
        self.remote.files["units/official/50/unit.json"] = json.dumps({"unit": {"unit_id": 50}}).encode()
        response = self.client.get(API + "/50/overrides")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["original"]["unit"]["unit_id"], 50)
        self.assertEqual(response.json()["original"]["native"]["unit_id"], 50)
        self.assertEqual(response.json()["base_commit_sha"], self.remote.head)
        self.assertEqual(self.client.get(API + "/999/overrides").status_code, 404)

    def test_editor_original_peers_follow_save_rules(self):
        rules = json.loads(json.dumps(RULES))
        rules["units"]["56"] = rules["units"]["53"][:]
        rules["units"]["391"] = rules["units"]["390"][:]
        self.remote.files[members.RULES] = json.dumps(rules).encode()
        for identity, expected in (
            (50, [50, 52]),
            (52, [50, 52]),
            (53, [53, 56]),
            (54, []),
            (55, []),
            (132, []),
            (202, []),
            (390, []),
            (3989, []),
        ):
            with self.subTest(identity=identity):
                response = self.client.get(f"{API}/{identity}/overrides")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["original_peer_ids"], expected)
                self.assertEqual(response.json()["base_commit_sha"], "base")
        response = self.put({"skill.1.0": 10}, [56, 53], identity=53)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["document"]["overrides"]["56"]["changes"], {"skill.1.0": 10})

    def test_original_peers_survive_reset_before_deployment(self):
        root = self.installed_peer_catalog()
        self.remote.files[members.PATH] = json.dumps(VERSION | {"overrides": {}}).encode()
        with unittest.mock.patch.object(config, "get_static_assets_directory", return_value=root):
            deployed = self.client.get(API + "/catalog/52")
            self.assertEqual(deployed.status_code, 200, deployed.text)
            self.assertEqual(deployed.json()["card"]["sid"], 7)
            self.assertEqual(deployed.json()["original"]["card"]["sid"], 1)
            response = self.client.get(API + "/52/overrides")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["document"], {})
            self.assertEqual(response.json()["original_peer_ids"], [50, 52])
            result = self.put({"skill.1.0": 14}, response.json()["original_peer_ids"])
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["document"]["overrides"]["52"]["changes"], {"skill.1.0": 14})
            self.assertEqual(self.client.get(API + "/catalog/52").json()["card"]["sid"], 7)

    def test_original_peers_and_document_are_pinned_when_head_moves(self):
        rules = json.loads(json.dumps(RULES))
        rules["units"]["52"][0] = 7
        next_files = dict(self.remote.files)
        next_files[members.RULES] = json.dumps(rules).encode()
        self.remote.snapshots["next"] = next_files
        self.remote.trees["tree-next"] = next_files
        self.remote.commits["next"] = ("tree-next", "updated rules")
        original_get = self.remote.get
        refs = []

        def move_head(path, params):
            if path == "contents/" + members.RULES:
                self.remote.head = "next"
                self.remote.files = next_files
            if path.startswith("contents/"):
                refs.append(params.get("ref"))
            return original_get(path, params)

        with unittest.mock.patch.object(self.remote, "get", side_effect=move_head):
            response = self.client.get(API + "/50/overrides")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["base_commit_sha"], "base")
        self.assertEqual(response.json()["original_peer_ids"], [50, 52])
        self.assertTrue(refs)
        self.assertEqual(set(refs), {"base"})
        self.assertEqual(self.client.get(API + "/50/overrides").json()["original_peer_ids"], [])
        stale = self.client.put(
            API + "/50/overrides",
            headers=CSRF,
            json={
                "base_commit_sha": response.json()["base_commit_sha"],
                "document": {"unitId": 50, "changes": {"skill.1.0": 10}},
                "sync_unit_ids": response.json()["original_peer_ids"],
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)

    def test_original_peers_fail_closed_for_missing_skill_rules(self):
        rules = json.loads(json.dumps(RULES))
        del rules["skills"]["1"]
        self.remote.files[members.RULES] = json.dumps(rules).encode()
        self.remote.files[members.PATH] = json.dumps(VERSION | {"overrides": {}}).encode()
        response = self.client.get(API + "/50/overrides")
        self.assertEqual(response.status_code, 502, response.text)

    def test_original_peer_group_respects_save_limit(self):
        rules = json.loads(json.dumps(RULES))
        for identity in range(1000, 1126):
            rules["units"][str(identity)] = rules["units"]["50"][:]
        self.remote.files[members.RULES] = json.dumps(rules).encode()
        expected = [50, 52, *range(1000, 1126)]
        self.assertEqual(self.client.get(API + "/50/overrides").json()["original_peer_ids"], expected)
        rules["units"]["1126"] = rules["units"]["50"][:]
        self.remote.files[members.RULES] = json.dumps(rules).encode()
        self.assertEqual(self.client.get(API + "/50/overrides").json()["original_peer_ids"], [])
        self.assertEqual(self.put({"skill.1.0": 10}, expected + [1126]).status_code, 422)
        self.assertFalse(self.remote.mutations)

    def test_read_only_original_peers_use_installed_baselines(self):
        root = self.installed_peer_catalog()
        repository = unittest.mock.Mock(configured=False)
        with (
            unittest.mock.patch.object(config, "get_static_assets_directory", return_value=root),
            unittest.mock.patch.object(github_repo, "GitHubRepository", return_value=repository),
        ):
            for identity, expected in ((50, [50, 52]), (52, [50, 52]), (1000001, [])):
                with self.subTest(identity=identity):
                    response = self.client.get(f"{API}/{identity}/overrides")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIsNone(response.json()["base_commit_sha"])
                    self.assertEqual(response.json()["original_peer_ids"], expected)
            self.assertEqual(self.client.get(API + "/999/overrides").status_code, 404)
            with contextlib.closing(sqlite3.connect(root / "units/unit_catalog.sqlite")) as database, database:
                database.execute("DELETE FROM catalog_documents WHERE name = 'original_unit:52'")
            self.assertEqual(self.client.get(API + "/50/overrides").status_code, 503)

    def test_zero_placeholder_is_never_overridden(self):
        result = self.put({"stat.0": 5}, identity=3989)
        self.assertEqual(result.status_code, 422)
        self.assertIn("placeholder", result.json()["detail"])
        self.assertFalse(self.remote.mutations)

    def test_per_id_metadata_and_artwork_survive_gameplay_edits(self):
        path = "units/overrides/50/override.json"
        original = {"metadata": {"note": "keep"}, "asset_overrides": {"assets/image/icon.png": "icon.png"}}
        self.remote.files[path] = json.dumps(original).encode()
        self.remote.files["units/overrides/3989/override.json"] = json.dumps({"metadata": {"note": "catalog"}}).encode()
        opened = self.client.get(API + "/50/overrides")
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["document"]["unitId"], 50)
        self.assertEqual(opened.json()["document"]["metadata"], original["metadata"])
        self.assertEqual(self.put({"stat.0": 7}).status_code, 200)
        stored = json.loads(self.remote.files[path])
        self.assertEqual(stored["metadata"], original["metadata"])
        self.assertEqual(stored["asset_overrides"], original["asset_overrides"])
        self.assertEqual(self.put({}).status_code, 200)
        restored = json.loads(self.remote.files[path])
        self.assertEqual(restored["metadata"], original["metadata"])
        self.assertEqual(restored["asset_overrides"], original["asset_overrides"])
        self.assertEqual(self.put({}, identity=3989).status_code, 422)

    def test_custom_art_is_validated_before_commit_and_reuse(self):
        path = API + "/custom"
        small = base64.b64encode(item_png_fixtures.rgba_png(4, 2)).decode("ascii")
        member = {
            "name": "Card",
            "title": "",
            "baseId": 50,
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "growth": GROWTH,
            "changes": {},
            "art": {"main": small},
        }
        body = {"base_commit_sha": self.remote.head, "document": member}
        self.assertEqual(self.client.post(path, headers=CSRF, json=body).status_code, 422)
        self.assertFalse(self.remote.mutations)
        member["art"]["main"] = CARD_PNG
        created = self.client.post(path, headers=CSRF, json=body)
        self.assertEqual(created.status_code, 200, created.text)
        saved = created.json()["document"]["members"]["1000001"]
        head = self.remote.head
        del self.remote.files["units/custom/1000001/assets/main.png"]
        changed = saved | {"title": "Changed"}
        result = self.client.put(path + "/1000001", headers=CSRF, json={"base_commit_sha": head, "document": changed})
        self.assertEqual(result.status_code, 502, result.text)
        self.assertEqual(self.remote.head, head)

    def test_invalid_per_id_override_blocks_mutation(self):
        self.remote.files["units/overrides/50/override.json"] = json.dumps({"unitId": 52, "changes": {}}).encode()
        result = self.put({"stat.0": 7})
        self.assertEqual(result.status_code, 502, result.text)
        self.assertFalse(self.remote.mutations)

    @unittest.skipUnless(os.environ.get("SIF_TEST_SOURCE_ROOT"), "Set SIF_TEST_SOURCE_ROOT to static-resources")
    def test_real_unit_builder_accepts_member_api_writes(self):
        source = pathlib.Path(os.environ["SIF_TEST_SOURCE_ROOT"])
        temporary = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        units = temporary / "units"
        shutil.copytree(source / "units", units)
        rules = json.loads((units / "editor-rules.json").read_bytes())
        options = json.loads((units / "custom-rules.json").read_bytes())
        self.remote.files[members.RULES] = json.dumps(rules).encode()
        self.remote.files[custom_members.RULES] = json.dumps(options).encode()
        self.remote.files[members.PATH] = json.dumps(VERSION | {"overrides": {}}).encode()
        native = json.loads((units / "official/132/unit.json").read_bytes())["unit"]
        asset = native["normal_icon_asset"].removeprefix("external/")
        override_path = "units/overrides/132/override.json"
        icon_path = "units/overrides/132/assets/icon.png"
        self.remote.files[override_path] = json.dumps(
            {"metadata": {"note": "keep"}, "asset_overrides": {asset: "icon.png"}}
        ).encode()
        self.remote.files[icon_path] = item_png_fixtures.rgba_png(16, 16)
        result = self.put({"stat.2": 5350}, identity=132, skillTemplate={"sid": 763, "effect": 2000, "trigger": 3})
        self.assertEqual(result.status_code, 200, result.text)

        base = options["bases"]["R.Pure"]
        cap = rules["units"][str(base)][3]
        custom = {
            "name": "API custom",
            "title": "",
            "baseId": base,
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "growth": {"mode": "original", "curve": 1, "levels": [1, cap] if cap > 1 else [1], "edits": {}},
            "changes": {},
            "art": {"main": CARD_PNG},
        }
        result = self.client.post(
            API + "/custom", headers=CSRF, json={"base_commit_sha": self.remote.head, "document": custom}
        )
        self.assertEqual(result.status_code, 200, result.text)
        for path in (
            override_path,
            icon_path,
            "units/custom/1000001/unit.json",
            "units/custom/1000001/assets/main.png",
        ):
            destination = temporary / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self.remote.files[path])
        output = temporary / "output"
        result = subprocess.run(
            [
                sys.executable,
                str(source / "scripts/units/build_units.py"),
                "--units-dir",
                str(units),
                "--out-dir",
                str(output),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with contextlib.closing(sqlite3.connect(output / "units/unit_catalog.sqlite")) as database:
            native_json, override_json = database.execute(
                "SELECT native_json, override_json FROM units WHERE unit_id=132"
            ).fetchone()
            self.assertEqual(json.loads(native_json)["pure_max"], 5350)
            self.assertEqual(json.loads(override_json)["metadata"], {"note": "keep"})
            self.assertEqual(database.execute("SELECT count(*) FROM units WHERE unit_id=1000001").fetchone()[0], 1)
            self.assertIsNotNone(
                database.execute("SELECT 1 FROM catalog_documents WHERE name='original_unit:132'").fetchone()
            )
            compiled_rules = json.loads(
                database.execute("SELECT document_json FROM catalog_documents WHERE name='editor-rules'").fetchone()[0]
            )
            self.assertNotEqual(compiled_rules["units"]["132"][0], rules["units"]["132"][0])
        with unittest.mock.patch.object(config, "get_static_assets_directory", return_value=output):
            _, original_rules = catalog_store.member_editor_snapshot(132)
        self.assertEqual(
            {identity: unit[:3] for identity, unit in original_rules["units"].items()},
            {identity: unit[:3] for identity, unit in rules["units"].items()},
        )

    def test_custom_legacy_record_and_art_migrate_together(self):
        png = CARD_PNG
        member = {
            "name": "Legacy",
            "title": "",
            "baseId": 50,
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "growth": GROWTH,
            "changes": {},
            "art": {"main": png},
        }
        response = self.client.post(
            API + "/custom", headers=CSRF, json={"base_commit_sha": self.remote.head, "document": member}
        )
        self.assertEqual(response.status_code, 200, response.text)
        old = response.json()["document"]["members"]["1000001"]
        files = self.remote.files
        files[custom_members.PATH] = json.dumps(VERSION | {"members": {"1000001": old}}).encode()
        del files["units/custom/1000001/unit.json"]
        files["units/custom/1000001/main.png"] = files.pop("units/custom/1000001/assets/main.png")
        response = self.client.put(
            API + "/custom/1000001", headers=CSRF, json={"base_commit_sha": self.remote.head, "document": old}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(json.loads(files[custom_members.PATH])["members"], {"1000001": old})
        current = self.remote.files
        self.assertEqual(json.loads(current[custom_members.PATH])["members"], {})
        self.assertEqual(json.loads(current["units/custom/1000001/unit.json"]), old)
        self.assertEqual(current["units/custom/1000001/assets/main.png"], base64.b64decode(png))
        self.assertNotIn("units/custom/1000001/main.png", current)

    def test_auth_conflicts_and_access(self):
        path = API + "/50/overrides"
        body = {"base_commit_sha": "base", "document": {"unitId": 50, "changes": {"stat.0": 7}}}
        self.assertEqual(
            self.client.put(path, headers=CSRF, json=body | {"target": {"repo": "other/repo"}}).status_code, 422
        )
        self.assertEqual(self.client.put(path, json=body).status_code, 403)
        self.assertEqual(self.client.put(path, headers=CSRF, json=body | {"base_commit_sha": "stale"}).status_code, 409)
        self.assertEqual(self.client.put(path, headers=CSRF, json=body | {"path": "other.json"}).status_code, 422)
        self.remote.reject_patch = True
        self.assertEqual(self.put({"stat.0": 7}).status_code, 409)
        self.assertEqual(self.remote.head, "base")
        with unittest.mock.patch.dict(os.environ, {"MEMBER_TEST_TOKEN": ""}):
            self.assertEqual(self.put({"stat.0": 7}).status_code, 503)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(API + "/overrides").status_code, 401)
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.put(path, json=body, headers=CSRF).status_code, 401)

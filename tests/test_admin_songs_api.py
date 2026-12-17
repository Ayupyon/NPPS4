"""Exercise admin song routes with real SQLite and a mocked GitHub repository."""

import asyncio
import base64
import collections.abc
import contextlib
import hashlib
import io
import json
import os
import pathlib
import socket
import sqlite3
import tempfile
import unittest
import unittest.mock
import zipfile

import fastapi
import fastapi.testclient
import honkypy
import httpx

from npps4.admin_api import app, auth, github_repo, song_store, song_validation, songs
from npps4.config import config, data
from npps4.download import dltype
from npps4.system import song_catalog

from typing import Any

API = "/api/v1"
SONGS = f"{API}/songs"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
CHART = "Example.json"
ASSET = "assets/image/live/example.png"
PNG = b"\x89PNG\r\n\x1a\nimage"
NOTE = {
    "timing_sec": 1.0,
    "notes_attribute": 1,
    "notes_level": 1,
    "effect": 1,
    "effect_value": 0.0,
    "position": 5,
}
PASSWORD = "admin-song-test"


def track(track_id: int | None, setting_id: int | None, difficulty_id: int | None, mode: str = "normal") -> dict:
    document = {
        "live_track_id": track_id,
        "origin": "official" if track_id == 1 else "custom",
        "enabled": True,
        "archived": False,
        "name": f"Song {track_id}",
        "name_en": "English",
        "name_kana": "サンプル",
        "name_kana_en": "Kana Match",
        "member_category": 1 if track_id == 1 else 2,
        "member_tag_id": 1,
        "unit_type_id": None,
        "live_time": 120,
        "title_asset": "assets/image/live/title/example.png",
        "sound_asset": "assets/sound/example.mp3",
        "asset_overrides": {},
        "settings": [
            {
                "live_setting_id": setting_id,
                "live_track_id": track_id,
                "difficulty": 1,
                "stage_level": 1,
                "attribute_icon_id": 1 if track_id == 1 else 2,
                "live_icon_asset": ASSET,
                "asset_background_id": 1,
                "notes_setting_asset": CHART,
                "c_rank_score": 100,
                "b_rank_score": 200,
                "a_rank_score": 300,
                "s_rank_score": 400,
                "c_rank_combo": 0,
                "b_rank_combo": 0,
                "a_rank_combo": 1,
                "s_rank_combo": 1,
                "ac_flag": 0,
                "swing_flag": 0,
                "lane_count": 9,
                "entries": [
                    {
                        "mode": mode,
                        "live_difficulty_id": difficulty_id,
                        "live_setting_id": setting_id,
                        "enabled": True,
                        "capital_type": 1,
                        "capital_value": 5,
                        "c_rank_complete": 1,
                        "b_rank_complete": 5,
                        "a_rank_complete": 15,
                        "s_rank_complete": 30,
                        "goal_rewards": [],
                    }
                ],
            }
        ],
    }
    entry = document["settings"][0]["entries"][0]
    if mode == "normal":
        entry["default_unlocked_flag"] = 1
    else:
        entry.update(exclude_clear_count_flag=0, exclude_effort_point_flag=0, exclude_live_bonus_flag=0)
    return document


def blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()


class GitHubMock:
    """Model Git objects and branch updates through an HTTP mock transport."""

    def __init__(self, files: dict[str, Any]):
        self.head = "base"
        self.files: dict[str, bytes] = {name: song_validation.encode(value) for name, value in files.items()}
        self.blobs = {blob_sha(content): content for content in self.files.values()}
        self.snapshots = {self.head: self.files}
        self.trees = {"tree-base": self.files}
        self.commits = {"base": ("tree-base", "initial catalog")}
        self.calls: list[tuple[str, str, Any]] = []
        self.reject_patch = False
        self.transport = httpx.MockTransport(self.dispatch)

    async def dispatch(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        path = request.url.path.removeprefix("/repos/example/assets/")
        method = request.method
        body = json.loads(request.content) if request.content else None
        self.calls.append((method, path, body))
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.url.host == "api.github.com"
        if method == "GET":
            return self.get(path, request.url.params)
        assert body is not None
        if method == "POST" and path == "git/blobs":
            assert body["encoding"] == "base64"
            content = base64.b64decode(body["content"])
            digest = blob_sha(content)
            self.blobs[digest] = content
            return httpx.Response(201, json={"sha": digest})
        if method == "POST" and path == "git/trees":
            next_tree = dict(self.trees[body["base_tree"]])
            for change in body["tree"]:
                if change["sha"] is None:
                    del next_tree[change["path"]]
                else:
                    assert change["mode"] == "100644" and change["type"] == "blob"
                    next_tree[change["path"]] = self.blobs[change["sha"]]
            sha = f"tree-{len(self.trees)}"
            self.trees[sha] = next_tree
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and path == "git/commits":
            assert body["parents"] == [self.head]
            sha = f"commit-{len(self.commits)}"
            self.commits[sha] = (body["tree"], body["message"])
            self.snapshots[sha] = self.trees[body["tree"]]
            return httpx.Response(201, json={"sha": sha})
        if method == "PATCH" and path == "git/refs/heads/main":
            assert body["force"] is False
            if self.reject_patch:
                return httpx.Response(422, json={"message": "Not a fast forward"})
            self.head = body["sha"]
            self.files = self.snapshots[self.head]
            return httpx.Response(200, json={"object": {"sha": self.head}})
        raise AssertionError((method, path, body))

    def get(self, path: str, params: httpx.QueryParams) -> httpx.Response:
        if path == "commits/main":
            return httpx.Response(200, json={"sha": self.head, "commit": {"message": self.commits[self.head][1]}})
        if path == "git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": self.head}})
        if path.startswith("git/commits/"):
            commit = self.commits.get(path.split("/")[-1])
            return httpx.Response(200, json={"tree": {"sha": commit[0]}}) if commit else httpx.Response(404)
        if path.startswith("git/trees/"):
            files = self.trees[path.split("/")[-1]]
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": name, "sha": blob_sha(content), "type": "blob", "mode": "100644"}
                        for name, content in files.items()
                    ]
                },
            )
        if path.startswith("contents/"):
            revision = params.get("ref", "main")
            files = self.files if revision == "main" else self.snapshots[revision]
            target = path.removeprefix("contents/")
            content = files.get(target)
            if content is not None:
                return httpx.Response(200, content=content)
            paths = [{"path": name, "type": "file"} for name in files if name.startswith(target + "/")]
            return httpx.Response(200, json=paths) if paths else httpx.Response(404)
        if path == "actions/runs":
            assert params["branch"] == "main" and params["per_page"] == "1"
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": self.head,
                            "updated_at": "2026-12-10T08:01:00Z",
                            "html_url": "https://github.example/actions/1",
                        }
                    ]
                },
            )
        raise AssertionError(path)

    @property
    def mutations(self) -> list[str]:
        return [path for method, path, _ in self.calls if method != "GET"]


# The fixture uses actual SQLite columns without requiring a checkout of the assets repository.
LIVE_SCHEMA = """
CREATE TABLE live_track_m (live_track_id INTEGER PRIMARY KEY, name TEXT, name_en TEXT, name_kana TEXT,
    name_kana_en TEXT, title_asset TEXT, title_asset_en TEXT, sound_asset TEXT,
    member_category INTEGER, member_tag_id INTEGER, unit_type_id INTEGER, release_tag TEXT, _encryption_release_id INTEGER);
CREATE TABLE live_time_m (live_track_id INTEGER PRIMARY KEY, live_time REAL);
CREATE TABLE live_setting_m (live_setting_id INTEGER PRIMARY KEY, live_track_id INTEGER, difficulty INTEGER,
    stage_level INTEGER, attribute_icon_id INTEGER, live_icon_asset TEXT, live_icon_asset_en TEXT,
    asset_movie_id INTEGER, asset_background_id INTEGER, notes_setting_asset TEXT, notes_setting_asset_en TEXT,
    c_rank_score INTEGER, b_rank_score INTEGER, a_rank_score INTEGER, s_rank_score INTEGER,
    c_rank_combo INTEGER, b_rank_combo INTEGER, a_rank_combo INTEGER, s_rank_combo INTEGER,
    ac_flag INTEGER, swing_flag INTEGER, lane_count INTEGER, release_tag TEXT, _encryption_release_id INTEGER);
CREATE TABLE normal_live_m (live_difficulty_id INTEGER PRIMARY KEY, live_setting_id INTEGER, capital_type INTEGER,
    capital_value INTEGER, default_unlocked_flag INTEGER, c_rank_complete INTEGER, b_rank_complete INTEGER,
    a_rank_complete INTEGER, s_rank_complete INTEGER);
CREATE TABLE special_live_m (live_difficulty_id INTEGER PRIMARY KEY, live_setting_id INTEGER, capital_type INTEGER,
    capital_value INTEGER, c_rank_complete INTEGER, b_rank_complete INTEGER, a_rank_complete INTEGER,
    s_rank_complete INTEGER, exclude_clear_count_flag INTEGER, exclude_effort_point_flag INTEGER,
    exclude_live_bonus_flag INTEGER);
CREATE TABLE free_live_m (live_difficulty_id INTEGER PRIMARY KEY, live_setting_id INTEGER, random_flag INTEGER);
CREATE TABLE live_goal_reward_m (live_goal_reward_id INTEGER PRIMARY KEY, live_difficulty_id INTEGER,
    live_goal_type INTEGER, rank INTEGER, add_type INTEGER, item_id INTEGER, item_category_id INTEGER,
    amount INTEGER, item_option TEXT);
CREATE TABLE special_live_rotation_m (rotation_group_id INTEGER, live_difficulty_id INTEGER, base_date TEXT,
    PRIMARY KEY (rotation_group_id, base_date));
"""


class AdminSongTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.password_hash = auth.hash_password(PASSWORD)

    def setUp(self) -> None:
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.catalog = root / "catalog"
        self.audio_cache = root / "audio-cache"
        self.enterContext(
            unittest.mock.patch.object(config, "get_preview_audio_cache_directory", return_value=self.audio_cache)
        )
        compiled = self.catalog / "songs"
        compiled.mkdir(parents=True)
        self.resources = root / "resources"
        self.resources.mkdir()
        (self.resources / "events").mkdir()
        (compiled / "assets").mkdir()
        (compiled / "assets/preview.png").write_bytes(PNG)
        (compiled / "beatmaps").mkdir()
        (compiled / "beatmaps" / CHART).write_bytes(song_validation.encode([NOTE]))
        self.main = root / "main.sqlite3"
        self.trigger = root / "sync.trigger"
        self.settings = data.StaticAssetsGitHub(
            repo="example/assets", token_env="SONG_TEST_TOKEN", sync_trigger_file=str(self.trigger)
        )
        self.official = track(1, 1, 1)
        self.custom = track(10001, 50001, 50001, "special")
        self.custom["asset_overrides"] = {ASSET: "preview.png"}
        self.remote_only = track(10002, 50002, 50002)
        self.remote_only["settings"][0]["notes_setting_asset"] = "Remote.json"
        self.rotation = {"rotation_group_id": 1, "live_difficulty_id": 50001, "base_date": "2020-01-01 00:00:00"}
        self.templates = {
            "goal-1-rank-1": {
                "live_goal_type": 1,
                "rank": 1,
                "add_type": 3000,
                "item_id": 1,
                "item_category_id": None,
                "amount": 1,
                "item_option": None,
            }
        }
        self.github = GitHubMock(
            {
                "songs/tracks/00001/track.json": self.official,
                "songs/tracks/00001/charts/Example.json": [NOTE],
                "songs/tracks/10001/track.json": self.custom,
                "songs/tracks/10001/charts/Example.json": [NOTE],
                "songs/tracks/10002/track.json": self.remote_only,
                "songs/global/rotations.json": [self.rotation],
                "songs/global/reward_templates.json": self.templates,
            }
        )
        self.github.files["songs/tracks/10001/assets/preview.png"] = PNG
        self.github.blobs[blob_sha(PNG)] = PNG
        (compiled / "catalog_meta.json").write_text(
            json.dumps(
                {
                    "revision": "base",
                    "built_at": "2026-12-10T08:00:00Z",
                    "track_count": 3,
                    "track_origins": {"1": "official", "10001": "custom", "10003": "custom"},
                    "disabled_track_ids": [10001, 10003],
                    "archived_track_ids": [10003],
                    "disabled_difficulty_ids": [50001],
                }
            )
        )
        (compiled / "assets_manifest.json").write_text(
            json.dumps(
                {
                    "assets": {
                        ASSET: {
                            "path": "assets/preview.png",
                            "size": len(PNG),
                            "md5": hashlib.md5(PNG).hexdigest(),
                            "sha256": hashlib.sha256(PNG).hexdigest(),
                        }
                    }
                }
            )
        )
        with contextlib.closing(sqlite3.connect(self.main)) as database, database:
            database.executescript(
                "CREATE TABLE live_clear (id INTEGER PRIMARY KEY, live_difficulty_id INTEGER);"
                "CREATE TABLE normal_live_unlock (id INTEGER PRIMARY KEY, live_track_id INTEGER);"
                "CREATE TABLE live_replay (id INTEGER PRIMARY KEY, live_difficulty_id INTEGER);"
            )
        self.live = compiled / "live.db_"
        with contextlib.closing(sqlite3.connect(self.live)) as database, database:
            database.executescript(LIVE_SCHEMA)
            for document in (self.official, self.custom, track(10003, 50003, 50003)):
                self.install_track(database, document)
            self.insert(database, "special_live_rotation_m", self.rotation)

        self.enterContext(unittest.mock.patch.dict(os.environ, {"SONG_TEST_TOKEN": "test-token"}))
        self.enterContext(unittest.mock.patch.object(config, "get_static_assets_github", return_value=self.settings))
        self.enterContext(unittest.mock.patch.object(config, "get_static_assets_directory", return_value=self.catalog))
        self.enterContext(unittest.mock.patch.object(song_store, "RESOURCES", self.resources))
        repository_class = github_repo.GitHubRepository
        self.enterContext(
            unittest.mock.patch.object(
                github_repo, "GitHubRepository", side_effect=lambda: repository_class(self.github.transport)
            )
        )
        # The active metadata is behind the test repository's HEAD.
        self.github.head = "head"
        self.github.snapshots["head"] = self.github.files
        self.github.commits["head"] = ("tree-base", "initial catalog")
        self.github.trees["tree-installed"] = {
            name: content for name, content in self.github.files.items() if "/10002/" not in name
        }
        self.github.commits["base"] = ("tree-installed", "installed catalog")

        settings = data._AdminAPI(
            admin_password_hash=self.password_hash, cookie_secure=False, auto_start_collector=False
        )
        self.client = self.enterContext(
            fastapi.testclient.TestClient(app.create_app(settings, database_url=f"sqlite+aiosqlite:///{self.main}"))
        )
        self.assertEqual(self.client.post(f"{API}/auth/login", json={"password": PASSWORD}).status_code, 200)

    @staticmethod
    def insert(database: sqlite3.Connection, table: str, row: dict) -> None:
        columns = ", ".join(row)
        params = ", ".join("?" for _ in row)
        database.execute(f"INSERT INTO {table} ({columns}) VALUES ({params})", tuple(row.values()))

    def install_track(self, database: sqlite3.Connection, document: dict) -> None:
        metadata = {"origin", "enabled", "archived", "settings", "asset_overrides", "live_time"}
        self.insert(database, "live_track_m", {key: value for key, value in document.items() if key not in metadata})
        self.insert(
            database, "live_time_m", {"live_track_id": document["live_track_id"], "live_time": document["live_time"]}
        )
        for setting in document["settings"]:
            self.insert(database, "live_setting_m", {key: value for key, value in setting.items() if key != "entries"})
            for entry in setting["entries"]:
                self.insert(
                    database,
                    f"{entry['mode']}_live_m",
                    {key: value for key, value in entry.items() if key not in ("mode", "enabled", "goal_rewards")},
                )

    def edit(self, document: dict, **extra: Any) -> dict:
        return {"track": document, "commit_message": "edit track", **extra}

    def test_technical_rows_are_hidden_reserved_and_preserved(self) -> None:
        path = "songs/tracks/00001/track.json"
        technical = self.official["settings"][0] | {"difficulty": 5, "live_setting_id": 285, "entries": []}
        self.official["settings"].append(technical)
        self.github.files[path] = json.dumps(self.official).encode()
        document = self.client.get(f"{SONGS}/1").json()["track"]
        self.assertEqual(len(document["settings"]), 1)
        self.assertNotIn("random_chart", document["settings"][0])
        for difficulty, setting_id, code in [(5, 1, 422), (4, 285, 409), (4, 1, 200)]:
            document["settings"][0].update(difficulty=difficulty, live_setting_id=setting_id)
            edit = self.edit(document, base_commit_sha=self.github.head)
            response = self.client.put(f"{SONGS}/1", json=edit, headers=CSRF)
            self.assertEqual(response.status_code, code, response.text)
        self.assertEqual(json.loads(self.github.files[path])["settings"][1], technical)

    def test_hidden_technical_beatmap_cannot_be_replaced(self) -> None:
        path = "songs/tracks/00001/track.json"
        hidden = self.official["settings"][0] | {
            "difficulty": 5,
            "live_setting_id": 285,
            "entries": [],
            "notes_setting_asset": "Hidden.json",
        }
        self.official["settings"].append(hidden)
        self.github.files[path] = json.dumps(self.official).encode()
        self.github.files["songs/tracks/00001/charts/Hidden.json"] = json.dumps([NOTE]).encode()
        self.assertEqual(self.client.get(f"{SONGS}/1/charts/Hidden.json").status_code, 404)
        document = self.client.get(f"{SONGS}/1").json()["track"]
        edit = self.edit(document, base_commit_sha="head", chart_uploads={"Hidden.json": [NOTE]})
        response = self.client.put(f"{SONGS}/1", json=edit, headers=CSRF)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertFalse(self.github.mutations)

    def test_random_chart_configuration_and_compatibility(self) -> None:
        variant = dict(enabled=True, stage_level=11, algorithm="sm-new-random-v2")
        document = self.official
        setting = document["settings"][0]
        setting["random_chart"] = variant
        for invalid in [dict(stage_level=13), dict(stage_level=0), dict(algorithm="sm-new-random-v1")]:
            setting["random_chart"] = variant | invalid
            response = self.client.put(f"{SONGS}/1", json=self.edit(document, base_commit_sha="head"), headers=CSRF)
            self.assertEqual(response.status_code, 422)
        setting["random_chart"] = variant
        for enabled, swing, expected in [(True, 0, 200), (True, 1, 422), (False, 1, 200)]:
            setting["swing_flag"] = swing
            variant["enabled"] = enabled
            edit = self.edit(document, base_commit_sha=self.github.head)
            response = self.client.put(f"{SONGS}/1", json=edit, headers=CSRF)
            self.assertEqual(response.status_code, expected, response.text)
            if expected == 200:
                stored = self.client.get(f"{SONGS}/1").json()["track"]["settings"][0]
                self.assertEqual(stored["random_chart"], variant)
        for notes in [[NOTE] * 3, [NOTE | {"effect": 11}], []]:
            result = self.client.post(f"{SONGS}/validate-beatmap", json={"notes": notes}, headers=CSRF)
            self.assertTrue(result.json()["random_error"])

    def test_random_chart_published_filter_and_inheritance(self) -> None:
        metadata = song_catalog.CatalogMetadata.model_validate(
            {"random_charts": {"1": {"enabled": True, "algorithm": "sm-new-random-v2", "stage_level": 11}}}
        )
        with unittest.mock.patch.object(song_catalog, "get_metadata", return_value=metadata):
            entries = self.client.get(SONGS, params={"random_enabled": 1}).json()["items"]
            self.assertEqual([row["live_track_id"] for row in entries], [1])
            self.assertEqual(entries[0]["difficulties"][0]["random_chart"]["stage_level"], 11)
            self.assertEqual(self.client.get(SONGS, params={"random_enabled": 0}).json()["total"], 2)
        variant = metadata.random_charts["1"]
        source = self.official["settings"][0]
        self.assertIsNone(variant.resolve(source, source_available=False))
        for level, background in [(1, 1), (10, 10), (11, 32), (12, 125)]:
            variant.stage_level = level
            resolved = variant.resolve(source, source_available=True)
            self.assertEqual(
                resolved,
                source
                | dict(
                    stage_level=level,
                    asset_background_id=background,
                    random_flag=1,
                    random_algorithm="sm-new-random-v2",
                ),
            )

    def test_auth_and_csrf(self) -> None:
        self.assertEqual(self.client.post(f"{API}/assets/sync-now").status_code, 403)
        token = self.client.cookies[auth.COOKIE_NAME]
        self.client.cookies.clear()
        self.assertEqual(self.client.get(SONGS).status_code, 401)
        self.assertEqual(self.client.delete(f"{SONGS}/10001", headers=CSRF).status_code, 401)
        bearer = {"Authorization": f"Bearer {token}"}
        self.assertEqual(self.client.get(SONGS, headers=bearer).status_code, 200)
        self.assertEqual(self.client.post(f"{API}/assets/sync-now", headers=bearer).status_code, 403)
        self.assertEqual(self.client.post(f"{API}/assets/sync-now", headers=bearer | CSRF).status_code, 200)

    def test_list_filters_pagination_and_archived(self) -> None:
        response = self.client.get(SONGS, params={"q": "kAnA matCH", "page_size": 1, "page": 2})
        result = response.json()
        self.assertEqual((result["total"], result["page"], result["page_size"]), (3, 2, 1))
        item = result["items"][0]
        self.assertEqual(item["live_track_id"], 10001)
        self.assertTrue(item["in_rotation"])
        self.assertTrue(item["has_custom_assets"])
        self.assertEqual(item["difficulties"][0]["modes"], ["special"])
        response = self.client.get(
            SONGS,
            params={
                "origin": "custom",
                "attribute": 2,
                "member_category": 2,
                "status": "archived",
                "q": "10003",
            },
        )
        self.assertEqual([item["live_track_id"] for item in response.json()["items"]], [10003])
        self.assertEqual(self.client.get(SONGS, params={"status": "disabled"}).json()["total"], 1)
        invalid = self.client.get(SONGS, params={"page_size": 101})
        self.assertEqual(invalid.status_code, 422)
        self.assertIsInstance(invalid.json()["detail"], str)
        self.assertEqual(self.github.calls, [])

    def test_detail_references_and_chart(self) -> None:
        with contextlib.closing(sqlite3.connect(self.main)) as database, database:
            database.execute("INSERT INTO live_clear VALUES (1, 50001), (2, 50001), (3, 999)")
            database.execute("INSERT INTO normal_live_unlock VALUES (1, 10001)")
            database.execute("INSERT INTO live_replay VALUES (1, 50001)")
        (self.resources / "events/example.json").write_text('{"songs":[{"live_setting_id":50001}]}')
        response = self.client.get(f"{SONGS}/10001")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["base_commit_sha"], "head")
        self.assertEqual(result["track"], self.custom)
        self.assertEqual(
            result["references"],
            {
                "live_clear_count": 2,
                "normal_unlock_count": 1,
                "live_replay_count": 1,
                "event_references": ["events/example.json"],
                "can_hard_delete": False,
                "hard_delete_block_reason": "Track has LiveClear references",
            },
        )
        self.assertEqual(self.client.get(f"{SONGS}/10001/charts/{CHART}").json(), [NOTE])
        self.assertEqual(self.client.get(f"{SONGS}/10001/charts/%2E%2E%5Cbad.json").status_code, 400)
        self.settings.repo = ""
        self.assertEqual(
            self.client.get(f"{SONGS}/10001").json()["track"]["settings"][0]["entries"][0]["mode"], "special"
        )
        self.assertEqual(self.client.get(f"{SONGS}/10001/charts/{CHART}").json(), [NOTE])
        self.assertEqual(self.client.get(f"{SONGS}/1/charts/Unrelated.json").status_code, 404)

    def test_create_update_and_conflict(self) -> None:
        document = track(None, None, None)
        document["origin"] = "official"
        document["settings"][0]["notes_setting_asset"] = "New.json"
        document["asset_overrides"] = {ASSET: "picture.png"}
        body = self.edit(
            document,
            chart_uploads={"New.json": [NOTE]},
            asset_uploads={
                "assets/picture.png": {"content_type": "image/png", "content_base64": base64.b64encode(PNG).decode()},
            },
        )
        created = self.client.post(SONGS, json=body, headers=CSRF)
        self.assertEqual(created.status_code, 201, created.text)
        # 10001 exists in both stores, 10002 is remote only, and 10003 is installed only.
        self.assertEqual(created.json()["live_track_id"], 10004)
        self.assertEqual(self.github.mutations, ["git/blobs"] * 3 + ["git/trees", "git/commits", "git/refs/heads/main"])
        stored = json.loads(self.github.files["songs/tracks/10004/track.json"])
        setting = stored["settings"][0]
        self.assertEqual(
            (stored["origin"], setting["live_setting_id"], setting["entries"][0]["live_difficulty_id"]),
            ("custom", 50004, 50004),
        )
        self.assertEqual(self.github.files["songs/tracks/10004/assets/picture.png"], PNG)

        stored["name"] = "New title"
        stored["asset_overrides"] = {}
        edit = self.edit(stored, base_commit_sha=self.github.head, asset_deletes=["assets/picture.png"])
        updated = self.client.put(f"{SONGS}/10004", json=edit, headers=CSRF)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertNotIn("songs/tracks/10004/assets/picture.png", self.github.files)
        self.assertEqual(json.loads(self.github.files["songs/tracks/10004/track.json"])["name"], "New title")
        mutations = self.github.mutations
        self.assertEqual(self.client.put(f"{SONGS}/10004", json=edit, headers=CSRF).status_code, 409)
        self.assertEqual(self.github.mutations, mutations)

    def test_auto_allocated_tracks_have_unique_placeholder_chart_names(self) -> None:
        document = track(None, None, None)
        primary, english = "Live_cnew_ex.json", "Live_cnew_ex_en.json"
        document["settings"][0].update(notes_setting_asset=primary, notes_setting_asset_en=english)
        for position in (4, 5):
            with self.subTest(position=position):
                notes = [NOTE | {"position": position}]
                body = self.edit(document, chart_uploads={primary: notes, english: notes})
                created = self.client.post(SONGS, json=body, headers=CSRF)
                self.assertEqual(created.status_code, 201, created.text)
                track_id = created.json()["live_track_id"]
                folder = f"songs/tracks/{track_id}"
                setting = json.loads(self.github.files[f"{folder}/track.json"])["settings"][0]
                self.assertEqual(setting["notes_setting_asset"], f"Live_c{track_id}_ex.json")
                self.assertEqual(setting["notes_setting_asset_en"], f"Live_c{track_id}_ex_en.json")
                for field in ("notes_setting_asset", "notes_setting_asset_en"):
                    self.assertEqual(json.loads(self.github.files[f"{folder}/charts/{setting[field]}"]), notes)
        self.assertFalse(any("Live_cnew_" in path for path in self.github.files))

    def test_id_and_upload_validation(self) -> None:
        for document, expected in (
            (track(1, None, None), 409),
            (track(10002, None, None), 409),
            (track(None, None, 90000), 422),
            (track(None, 50002, None), 409),
        ):
            with self.subTest(document=document["live_track_id"], expected=expected):
                response = self.client.post(SONGS, json=self.edit(document), headers=CSRF)
                self.assertEqual(response.status_code, expected, response.text)
        document = track(None, None, None)
        for name, content in (("../file.png", "AAAA"), ("assets/file.png", "AAAA"), ("assets/file.png", "*")):
            response = self.client.post(
                SONGS,
                json=self.edit(
                    document,
                    asset_uploads={
                        name: {"content_base64": content, "content_type": "image/png"},
                    },
                ),
                headers=CSRF,
            )
            self.assertEqual(response.status_code, 422, response.text)
        document["settings"][0]["s_rank_combo"] = 5
        response = self.client.post(SONGS, json=self.edit(document, chart_uploads={CHART: [NOTE]}), headers=CSRF)
        self.assertEqual(response.status_code, 422)
        document["settings"][0]["notes_setting_asset"] = "TooShort.json"
        response = self.client.post(
            SONGS, json=self.edit(document, chart_uploads={"TooShort.json": [NOTE]}), headers=CSRF
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("s_rank_combo", response.json()["detail"])
        self.assertEqual(self.github.mutations, [])
        self.settings.repo = ""
        self.assertEqual(self.client.post(SONGS, json=self.edit(document), headers=CSRF).status_code, 503)

    def test_asset_content_and_size_guards(self) -> None:
        document = track(None, None, None)
        document["settings"][0]["notes_setting_asset"] = "New.json"
        document["asset_overrides"] = {ASSET: "other.png"}
        content = base64.b64encode(PNG + b"different").decode()
        response = self.client.post(
            SONGS,
            json=self.edit(
                document,
                chart_uploads={"New.json": [NOTE]},
                asset_uploads={
                    "assets/other.png": {"content_base64": content, "content_type": "image/png"},
                },
            ),
            headers=CSRF,
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.github.mutations, [])

        encoded = base64.b64encode(PNG).decode()
        upload = song_validation.AssetUpload(content_base64=encoded, content_type="image/png")
        with (
            unittest.mock.patch.object(song_validation, "MAX_ASSET_BYTES", len(PNG)),
            unittest.mock.patch.object(song_validation, "MAX_TOTAL_ASSET_BYTES", 2 * len(PNG) - 1),
            self.assertRaises(fastapi.HTTPException) as raised,
        ):
            song_validation.decode_assets({"assets/1.png": upload, "assets/2.png": upload})
        self.assertEqual(raised.exception.status_code, 422)

    def test_status_and_fast_forward_conflict(self) -> None:
        update = {"enabled": False, "archived": True, "base_commit_sha": "head"}
        self.github.reject_patch = True
        response = self.client.patch(f"{SONGS}/10001/status", json=update, headers=CSRF)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.github.head, "head")
        self.github.reject_patch = False
        response = self.client.patch(f"{SONGS}/10001/status", json=update, headers=CSRF)
        self.assertEqual(
            response.json(),
            {
                "live_track_id": 10001,
                "enabled": False,
                "archived": True,
                "commit_sha": self.github.head,
            },
        )
        stored = json.loads(self.github.files["songs/tracks/10001/track.json"])
        self.assertEqual(stored, self.custom | {"enabled": False, "archived": True})

    def test_hard_delete_guards_and_atomic_delete(self) -> None:
        official = self.client.delete(f"{SONGS}/1", headers=CSRF)
        self.assertEqual(official.status_code, 409)
        self.assertIn("Official", official.json()["detail"])
        rotated = self.client.delete(f"{SONGS}/10001", headers=CSRF)
        self.assertEqual(rotated.status_code, 409)
        self.assertIn("rotations", rotated.json()["detail"])
        self.github.files["songs/global/rotations.json"] = b"[]"
        with contextlib.closing(sqlite3.connect(self.main)) as database, database:
            database.execute("INSERT INTO live_clear VALUES (1, 50001)")
        played = self.client.delete(f"{SONGS}/10001", headers=CSRF)
        self.assertEqual(played.status_code, 409)
        self.assertIn("LiveClear", played.json()["detail"])
        with contextlib.closing(sqlite3.connect(self.main)) as database, database:
            database.execute("DELETE FROM live_clear")
        event = self.resources / "events/track.json"
        event.write_text('{"live_track_id":10001}')
        self.assertEqual(self.client.delete(f"{SONGS}/10001", headers=CSRF).status_code, 409)
        event.unlink()

        deleted = self.client.delete(f"{SONGS}/10001", headers=CSRF)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {"deleted": True, "live_track_id": 10001, "commit_sha": self.github.head})
        self.assertFalse(any("/10001/" in name for name in self.github.files))
        self.assertEqual(self.github.mutations, ["git/trees", "git/commits", "git/refs/heads/main"])

    def test_beatmap_validation_and_stats(self) -> None:
        notes = [
            NOTE,
            NOTE | {"timing_sec": 6, "effect": 3, "effect_value": 2},
            NOTE
            | {
                "timing_sec": 11,
                "effect": 11,
                "speed": 0.75,
            },
            NOTE | {"timing_sec": 6, "effect": 4},
        ]
        result = self.client.post(
            f"{SONGS}/validate-beatmap",
            json={"notes": notes, "capital_value": 25, "ac_flag": 1},
            headers=CSRF,
        ).json()
        self.assertTrue(result["valid"])
        self.assertEqual(
            result["stats"],
            {
                "total_notes": 4,
                "tap_notes": 2,
                "hold_notes": 1,
                "swing_notes": 1,
                "star_notes": 1,
                "duration_sec": 11,
                "has_variable_speed": True,
                "recommended_combos": {"c": 1, "b": 2, "a": 3, "s": 4},
                "density_bins": [{"second": 0, "count": 1}, {"second": 5, "count": 2}, {"second": 10, "count": 1}],
            },
        )
        self.assertEqual(len(result["warnings"]), 2)
        result = self.client.post(
            f"{SONGS}/validate-beatmap",
            json={"notes": [NOTE | {"position": 10}], "capital_value": 5},
            headers=CSRF,
        ).json()
        self.assertFalse(result["valid"])
        self.assertIn("position", result["errors"][0])

    def test_preview_override_proxy_and_traversal(self) -> None:
        url = f"{SONGS}/preview-asset"
        local = self.client.get(url, params={"path": ASSET})
        self.assertEqual(
            (local.status_code, local.headers["x-asset-source"], local.content), (200, "static-catalog", PNG)
        )
        for path in ("assets/image/live/../bad.png", "assets/sound/a\x00.mp3", "assets/image/unit/1.png"):
            self.assertEqual(self.client.get(url, params={"path": path}).status_code, 400)
        payload = b"ID3mock audio"

        def download(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "8.8.8.8")
            self.assertEqual(request.headers["Host"], "assets.example")
            self.assertEqual(request.extensions["sni_hostname"], "assets.example")
            if request.url.path == "/sample.mp3":
                return httpx.Response(302, headers={"Location": "final.mp3"})
            self.assertEqual(request.url.path, "/final.mp3")
            return httpx.Response(200, content=payload)

        proxied = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(
            (proxied.status_code, proxied.headers["x-asset-source"], proxied.content), (200, "n4dlapi", payload)
        )

    def install_official_preview(self, virtual_path: str, filename: str, content: bytes) -> None:
        previews = self.catalog / "previews"
        (previews / "images").mkdir(parents=True, exist_ok=True)
        (previews / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "items": {
                        virtual_path: {
                            "file": filename,
                            "content_type": "image/webp",
                            "size": len(content),
                            "sha256": hashlib.sha256(content).hexdigest(),
                        }
                    },
                }
            )
        )

    def test_official_preview_priority_and_containment(self) -> None:
        route = f"{SONGS}/preview-asset"
        content = base64.b64decode("UklGRiQAAABXRUJQVlA4IBgAAAAwAQCdASoEAAIAAUAmJaQAA3AA/v02aAA=")
        filename = "images/cover.webp"
        self.install_official_preview(ASSET, filename, content)
        previews = self.catalog / "previews"
        (previews / filename).write_bytes(content)
        custom = self.client.get(route, params={"path": ASSET})
        self.assertEqual(custom.headers["x-asset-source"], "static-catalog")
        self.assertEqual(custom.content, PNG)

        (self.catalog / "songs/assets_manifest.json").unlink()
        official = self.client.get(route, params={"path": ASSET})
        self.assertEqual(official.status_code, 200)
        self.assertEqual(official.content, content)
        self.assertEqual(official.headers["x-asset-source"], "official-preview")
        self.assertEqual(official.headers["content-type"], "image/webp")
        self.assertEqual(official.headers["cache-control"], "private, max-age=86400")
        self.assertEqual(self.client.get(route, params={"path": "assets/image/live/../cover.webp"}).status_code, 400)

        for unsafe in ("../songs/assets/preview.png", "images/../cover.webp", "/etc/passwd"):
            with self.subTest(unsafe=unsafe):
                self.install_official_preview(ASSET, unsafe, content)
                self.assertIsNone(song_catalog.get_official_preview(ASSET))
        self.install_official_preview(ASSET, "images/link.webp", content)
        (previews / "images/link.webp").symlink_to(previews / filename)
        self.assertIsNone(song_catalog.get_official_preview(ASSET))

    def indexed_zip(self, files: collections.abc.Mapping[str, tuple[bytes, int]]) -> tuple[bytes, dict[str, dict]]:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for virtual, (content, compression) in files.items():
                member = zipfile.ZipInfo("external/" + virtual)
                member.extra = b"\xff\xff\x00\x08" + bytes(2048)
                archive.writestr(member, content, compress_type=compression)
            entries = {
                virtual: {
                    "url": "https://assets.example/songs.zip",
                    "member": info.filename,
                    "local_header_offset": info.header_offset,
                    "compressed_size": info.compress_size,
                    "uncompressed_size": info.file_size,
                    "compress_type": info.compress_type,
                    "crc32": info.CRC,
                }
                for virtual, info in zip(files, archive.infolist(), strict=True)
            }
        return stream.getvalue(), entries

    def install_audio_index(self, entries: dict[str, dict]) -> None:
        (self.catalog / "songs/official_audio_index.json").write_text(
            json.dumps({"schema_version": 1, "base_url": "https://assets.example/", "entries": entries})
        )

    @contextlib.contextmanager
    def mock_audio_upstream(self, archive: bytes, status_code: int = 206):
        requests = []
        original_client = httpx.AsyncClient

        def download(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "8.8.8.8")
            self.assertEqual(request.headers["Host"], "assets.example")
            start, end = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
            requests.append((start, end))
            return httpx.Response(
                status_code,
                content=archive[start : end + 1],
                headers={"Content-Range": f"bytes {start}-{end}/{len(archive)}", "Content-Encoding": "Identity"},
            )

        def resolve(host: str, port: int, **kwargs: Any) -> list[tuple]:
            address = "8.8.8.8" if host == "assets.example" else host
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port))]

        with (
            unittest.mock.patch.object(songs.n4dlapi, "get_raw_files") as raw,
            unittest.mock.patch.object(socket, "getaddrinfo", side_effect=resolve),
            unittest.mock.patch.object(
                songs, "_preview_client", side_effect=lambda: original_client(transport=httpx.MockTransport(download))
            ),
        ):
            yield requests
            raw.assert_not_awaited()

    def test_indexed_audio_cache_and_range_seeking(self) -> None:
        original = b"ID3" + b"fixture audio" * 100
        route = f"{SONGS}/preview-asset"
        files = {
            "assets/sound/stored.mp3": (original, zipfile.ZIP_STORED),
            "assets/sound/deflated.mp3": (original, zipfile.ZIP_DEFLATED),
        }
        archive, entries = self.indexed_zip(files)
        self.install_audio_index(entries)
        with self.mock_audio_upstream(archive) as ranges:
            for path, entry in entries.items():
                with self.subTest(path=path):
                    first = self.client.get(route, params={"path": path})
                    self.assertEqual(first.status_code, 200, first.text)
                    self.assertEqual(first.headers["x-asset-source"], "n4dlapi-range")
                    self.assertEqual(first.content, original)
                    self.assertEqual(first.headers["content-type"], "audio/mpeg")
                    offset = entry["local_header_offset"]
                    end = offset + 30 + len(entry["member"]) + 2052 + entry["compressed_size"] - 1
                    self.assertEqual(ranges[-2:], [(offset, offset + 29), (offset + 30, end)])
                    hit = self.client.get(
                        route, params={"path": path}, headers={"Range": "bytes=3-8", "If-Range": first.headers["etag"]}
                    )
                    self.assertEqual(hit.status_code, 206)
                    self.assertEqual(hit.headers["x-asset-source"], "audio-cache")
                    self.assertEqual(hit.content, original[3:9])
        self.assertEqual(len(ranges), 4)
        self.assertEqual(len(list(self.audio_cache.iterdir())), 2)

    def test_indexed_encrypted_audio_decryption_and_cache_hit(self) -> None:
        original = b"ID3" + b"fixture encrypted audio" * 100
        route = f"{SONGS}/preview-asset"
        path = "assets/sound/encrypted.mp3"
        buffer = io.BytesIO()
        context = honkypy.encrypt_setup_by_gametype("JP", "encrypted.mp3", 3)
        honkypy.StreamIOWrapper(buffer, context, write_header=True).write(original)
        archive, entries = self.indexed_zip({path: (buffer.getvalue(), zipfile.ZIP_STORED)})
        self.install_audio_index(entries)
        with self.mock_audio_upstream(archive) as ranges:
            first = self.client.get(route, params={"path": path})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.headers["x-asset-source"], "n4dlapi-range")
            self.assertEqual(first.content, original)
            hit = self.client.get(
                route, params={"path": path}, headers={"Range": "bytes=0-15", "If-Range": first.headers["etag"]}
            )
            self.assertEqual(hit.status_code, 206)
            self.assertEqual(hit.headers["x-asset-source"], "audio-cache")
            self.assertEqual(hit.content, original[:16])
        self.assertEqual(len(ranges), 2)

    def test_indexed_audio_rejects_invalid_content_and_private_host(self) -> None:
        path = "assets/sound/sample.mp3"
        route = f"{SONGS}/preview-asset"
        archive, entries = self.indexed_zip({path: (b"ID3" + b"x" * (1024**2), zipfile.ZIP_DEFLATED)})
        original = entries[path]
        for field, value, status, request_count in (
            ("crc32", original["crc32"] ^ 1, 502, 2),
            ("member", "external/assets/sound/different.mp3", 502, 2),
            ("local_header_offset", original["local_header_offset"] + 1, 502, 1),
            ("uncompressed_size", 32, 413, 2),
            ("uncompressed_size", songs.MAX_PREVIEW_ASSET_BYTES + 1, 413, 0),
            ("url", "http://127.0.0.1/songs.zip", 502, 0),
        ):
            with self.subTest(field=field, value=value):
                self.install_audio_index({path: original | {field: value}})
                with self.mock_audio_upstream(archive) as ranges:
                    response = self.client.get(route, params={"path": path})
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(len(ranges), request_count)
                self.assertFalse(self.audio_cache.exists())

    def test_indexed_audio_lru_and_disk_disabled(self) -> None:
        route = f"{SONGS}/preview-asset"
        first, second, third, oversized = [f"assets/sound/{name}.mp3" for name in ("one", "two", "three", "large")]
        original = b"ID3" + b"x" * 450000
        files = dict.fromkeys((first, second, third), (original, zipfile.ZIP_DEFLATED))
        files[oversized] = (b"x" * (1024**2 + 1), zipfile.ZIP_DEFLATED)
        archive, entries = self.indexed_zip(files)
        self.install_audio_index(entries)
        with (
            self.mock_audio_upstream(archive) as ranges,
            unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "preview_audio_cache_max_mb", 1),
        ):
            for path in (first, second, first, third, oversized):
                response = self.client.get(route, params={"path": path})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertLessEqual(sum(item.stat().st_size for item in self.audio_cache.iterdir()), 1024**2)
            self.assertEqual(len(ranges), 8)
            expected = {
                hashlib.sha256(
                    f"{path}:{entries[path]['crc32']}:{entries[path]['uncompressed_size']}".encode()
                ).hexdigest()
                + ".mp3"
                for path in (first, third)
            }
            self.assertEqual({file.name for file in self.audio_cache.iterdir()}, expected)
        with (
            self.mock_audio_upstream(archive) as ranges,
            unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "preview_audio_cache_max_mb", 0),
        ):
            for _ in range(2):
                response = self.client.get(route, params={"path": second})
                self.assertEqual(response.headers["x-asset-source"], "n4dlapi-range")
                self.assertEqual(response.content, original)
            self.assertEqual(len(ranges), 4)
            self.assertEqual({file.name for file in self.audio_cache.iterdir()}, expected)

    def test_indexed_audio_rejects_range_ignored_by_provider(self) -> None:
        path = "assets/sound/sample.mp3"
        archive, entries = self.indexed_zip({path: (b"ID3sample", zipfile.ZIP_STORED)})
        self.install_audio_index(entries)
        with self.mock_audio_upstream(archive, status_code=200) as ranges:
            response = self.client.get(f"{SONGS}/preview-asset", params={"path": path})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(ranges, [(0, 29)])
        self.assertFalse(self.audio_cache.exists())

    def test_indexed_audio_reload_isolates_cache_generations(self) -> None:
        path = "assets/sound/sample.mp3"
        route = f"{SONGS}/preview-asset"
        etags = set()
        for content in (b"ID3old", b"ID3new"):
            archive, entries = self.indexed_zip({path: (content, zipfile.ZIP_STORED)})
            self.install_audio_index(entries)
            with self.mock_audio_upstream(archive) as ranges:
                first = self.client.get(route, params={"path": path})
                hit = self.client.get(route, params={"path": path})
            self.assertEqual(
                (first.status_code, first.headers["x-asset-source"], first.content), (200, "n4dlapi-range", content)
            )
            self.assertEqual(
                (hit.status_code, hit.headers["x-asset-source"], hit.content), (200, "audio-cache", content)
            )
            self.assertEqual(len(ranges), 2)
            etags.add(hit.headers["etag"])
        self.assertEqual(len(etags), 2)
        self.assertEqual(len(list(self.audio_cache.iterdir())), 2)

    def test_inflight_audio_requests_share_only_the_same_generation(self) -> None:
        path = "assets/sound/sample.mp3"
        payloads = {1: b"ID3old", 2: b"ID3new"}

        async def check() -> None:
            got_both = asyncio.Event()
            complete = asyncio.Event()
            seen = []

            async def fetch(entry: song_catalog.OfficialAudioIndexEntry) -> bytes:
                seen.append(entry.crc32)
                if len(seen) == 2:
                    got_both.set()
                await complete.wait()
                return payloads[entry.crc32]

            async def request(crc32: int) -> fastapi.Response | None:
                entry = song_catalog.OfficialAudioIndexEntry(
                    url="https://assets.example/songs.zip",
                    member=path,
                    local_header_offset=0,
                    compressed_size=6,
                    uncompressed_size=6,
                    compress_type=0,
                    crc32=crc32,
                )
                return await songs._indexed_audio_response(path, entry, "audio/mpeg", {})

            with (
                unittest.mock.patch.object(songs, "_fetch_indexed_audio", side_effect=fetch),
                unittest.mock.patch.object(config, "get_preview_audio_cache_max_bytes", return_value=0),
            ):
                async with asyncio.TaskGroup() as tasks:
                    responses = [tasks.create_task(request(crc32)) for crc32 in (1, 1, 2)]
                    await asyncio.wait_for(got_both.wait(), 2)
                    complete.set()
                self.assertEqual(seen, [1, 2])
                for response, expected in zip(responses, (payloads[1], payloads[1], payloads[2]), strict=True):
                    result = response.result()
                    self.assertIsNotNone(result)
                    assert result is not None
                    self.assertEqual(result.body, expected)

        asyncio.run(check())

    def test_cached_hit_survives_pinned_entries_over_cap(self) -> None:
        cache = songs.preview_audio.AudioCache()
        pinned, victim, hit, incoming = [
            cache.path(self.audio_cache, f"assets/sound/{name}.mp3", 0, 3)
            for name in ("pinned", "victim", "hit", "incoming")
        ]
        self.assertTrue(cache.store(pinned, b"0123456", 20))
        self.assertTrue(cache.store(victim, b"123", 20))
        cache.release(victim)
        self.assertTrue(cache.store(hit, b"456", 20))
        cache.release(hit)
        try:
            self.assertTrue(cache.hit(hit, 3, 5))
            cache.release(hit)
            self.assertFalse(victim.exists())
            self.assertFalse(cache.store(incoming, b"789", 5))
        finally:
            cache.release(pinned)

    def test_preview_rejects_https_redirect_downgrade(self) -> None:
        download = unittest.mock.Mock(
            return_value=httpx.Response(302, headers={"Location": "http://assets.example/sample.mp3"})
        )
        response = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(response.status_code, 502)
        download.assert_called_once()

    def preview_upstream(
        self, url: str, download: collections.abc.Callable[[httpx.Request], httpx.Response]
    ) -> httpx.Response:
        link = dltype.BaseInfo(url=url, size=16, checksums=dltype.Checksum(md5="", sha256=""))
        original_client = httpx.AsyncClient
        download_transport = httpx.MockTransport(download)

        def resolve(host: str, port: int, **kwargs: Any) -> list[tuple]:
            hosts = {"assets.example": ["8.8.8.8"], "mixed.example": ["8.8.8.8", "192.168.0.2"]}
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port)) for address in hosts.get(host, [host])]

        with (
            unittest.mock.patch.object(songs.n4dlapi, "get_raw_files", return_value=[link]) as raw,
            unittest.mock.patch.object(socket, "getaddrinfo", side_effect=resolve),
            unittest.mock.patch.object(
                httpx,
                "AsyncClient",
                side_effect=lambda **kwargs: original_client(transport=download_transport, **kwargs),
            ),
        ):
            proxied = self.client.get(f"{SONGS}/preview-asset", params={"path": "assets/sound/sample.mp3"})
        assert raw.await_args is not None
        self.assertEqual(raw.await_args.args[-1], ["assets/sound/sample.mp3"])
        return proxied

    def test_preview_rejects_non_public_addresses_and_schemes(self) -> None:
        download = unittest.mock.Mock()
        for url in (
            "http://10.0.0.1/sample.mp3",
            "http://127.0.0.1/sample.mp3",
            "http://169.254.169.254/sample.mp3",
            "http://[::1]/sample.mp3",
            "http://224.0.0.1/sample.mp3",
            "http://0.0.0.0/sample.mp3",
            "https://mixed.example/sample.mp3",
            "file:///sample.mp3",
        ):
            with self.subTest(url=url):
                response = self.preview_upstream(url, download)
                self.assertEqual(response.status_code, 502, response.text)
        download.assert_not_called()

    def test_preview_rejects_redirect_to_private_address(self) -> None:
        download = unittest.mock.Mock(
            return_value=httpx.Response(302, headers={"Location": "http://192.168.0.2/sample.mp3"})
        )
        response = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(response.status_code, 502, response.text)
        download.assert_called_once()

    def test_preview_stops_after_three_redirects(self) -> None:
        download = unittest.mock.Mock(side_effect=lambda request: httpx.Response(302, headers={"Location": "/again"}))
        response = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(download.call_count, 4)

    def test_rotation_accepts_new_special_before_catalog_sync(self) -> None:
        document = track(None, None, None, "special")
        document["settings"][0]["notes_setting_asset"] = "NewSpecial.json"
        document["settings"][0]["entries"][0]["enabled"] = False
        created = self.client.post(
            SONGS, json=self.edit(document, chart_uploads={"NewSpecial.json": [NOTE]}), headers=CSRF
        )
        self.assertEqual(created.status_code, 201, created.text)
        track_id = created.json()["live_track_id"]
        saved = json.loads(self.github.files[f"songs/tracks/{track_id}/track.json"])
        difficulty_id = saved["settings"][0]["entries"][0]["live_difficulty_id"]
        rotation = self.rotation | {"live_difficulty_id": difficulty_id}
        body = {"commit_message": "Rotate new special", "base_commit_sha": self.github.head, "rotations": [rotation]}
        response = self.client.put(f"{SONGS}/rotations", json=body, headers=CSRF)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["warnings"], [f"Rotation target {difficulty_id} is disabled"])
        self.assertEqual(json.loads(self.github.files["songs/global/rotations.json"]), [rotation])

        body["base_commit_sha"] = self.github.head
        with unittest.mock.patch.object(song_store, "live_path", return_value=self.live.with_name("absent.db_")):
            response = self.client.put(f"{SONGS}/rotations", json=body, headers=CSRF)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["warnings"], [f"Rotation target {difficulty_id} is disabled"])

    def test_rotation_special_entries_are_sorted_and_exclude_other_modes(self) -> None:
        def add_setting(database: sqlite3.Connection, document: dict, setting_id: int, difficulty: int) -> None:
            setting = {key: value for key, value in document["settings"][0].items() if key != "entries"} | {
                "live_setting_id": setting_id,
                "difficulty": difficulty,
                "stage_level": difficulty + 4,
            }
            self.insert(database, "live_setting_m", setting)
            entry = {
                key: value
                for key, value in document["settings"][0]["entries"][0].items()
                if key not in ("mode", "enabled", "goal_rewards")
            } | {"live_difficulty_id": setting_id, "live_setting_id": setting_id}
            self.insert(database, f"{document['settings'][0]['entries'][0]['mode']}_live_m", entry)

        with contextlib.closing(sqlite3.connect(self.live)) as database, database:
            # Track 3 has a lower id than track 10001 and track 2 has two settings whose id order differs from
            # their difficulty order; a normal entry must never be offered.
            late = track(3, 60000, 60000, "special")
            self.install_track(database, late)
            early = track(2, 70005, 70005, "special")
            self.install_track(database, early)
            add_setting(database, early, 70001, 6)
            add_setting(database, track(2, 80000, 80000, "normal"), 80000, 2)
        entries = self.client.get(f"{SONGS}/rotations").json()["special_entries"]
        self.assertEqual(
            [(e["live_track_id"], e["difficulty"], e["live_difficulty_id"]) for e in entries],
            [(2, 1, 70005), (2, 6, 70001), (3, 1, 60000), (10001, 1, 50001)],
        )
        self.assertEqual([e["disabled"] for e in entries], [False, False, False, True])
        self.assertEqual(entries[1]["stage_level"], 10)
        self.assertEqual(entries[0]["name"], "Song 2")

    def test_rotations_without_local_live_database(self) -> None:
        missing = self.catalog / "missing-live.db_"
        with unittest.mock.patch.object(song_store, "live_path", return_value=missing):
            response = self.client.get(f"{SONGS}/rotations")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual((result["base_commit_sha"], result["rotations"]), ("head", [self.rotation]))
        self.assertEqual(result["special_entries"], [])
        self.assertIn("game_day_offset_minutes", result)
        self.assertIsInstance(result["current_game_day"], int)
        self.assertIsInstance(result["server_timestamp"], int)

    def test_rotations_templates_and_sync(self) -> None:
        game_day_boundary = 20_000 * 86_400 - 180 * 60
        with (
            unittest.mock.patch.object(songs.util, "time", return_value=game_day_boundary + 0.7) as clock,
            unittest.mock.patch.object(config.CONFIG_DATA.gameplay, "game_day_offset_minutes", 180),
        ):
            rotations = self.client.get(f"{SONGS}/rotations").json()
            clock.return_value = game_day_boundary - 0.1
            previous = self.client.get(f"{SONGS}/rotations").json()
        self.assertEqual(
            {key: rotations[key] for key in ("base_commit_sha", "rotations")},
            {"base_commit_sha": "head", "rotations": [self.rotation]},
        )
        self.assertEqual((rotations["game_day_offset_minutes"], rotations["current_game_day"]), (180, 20000))
        self.assertEqual(rotations["server_timestamp"], game_day_boundary)
        self.assertEqual(previous["current_game_day"], 19_999)
        self.assertEqual(previous["server_timestamp"], game_day_boundary - 1)
        entries = {entry["live_difficulty_id"]: entry for entry in rotations["special_entries"]}
        self.assertEqual(
            entries[50001],
            {
                "live_difficulty_id": 50001,
                "live_track_id": 10001,
                "name": "Song 10001",
                "name_en": "English",
                "difficulty": 1,
                "stage_level": 1,
                "ac_flag": 0,
                "disabled": True,
            },
        )
        self.assertTrue(all(entry["live_difficulty_id"] != 1 for entry in rotations["special_entries"]))
        keys = [(entry["live_track_id"], entry["difficulty"]) for entry in rotations["special_entries"]]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(
            self.client.get(f"{SONGS}/reward-templates").json(),
            {
                "templates": [
                    {"name": "goal-1-rank-1", "reward_count": 1, "rewards": [self.templates["goal-1-rank-1"]]}
                ],
            },
        )
        body = {
            "commit_message": "new rotation",
            "base_commit_sha": "head",
            "rotations": [self.rotation | {"live_difficulty_id": 1}],
        }
        self.assertEqual(self.client.put(f"{SONGS}/rotations", json=body, headers=CSRF).status_code, 422)
        body["rotations"] = [self.rotation]
        response = self.client.put(f"{SONGS}/rotations", json=body, headers=CSRF)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {"commit_sha": self.github.head, "warnings": ["Rotation target 50001 is disabled"]}
        )

        result = self.client.get(f"{API}/assets/sync-status").json()
        self.assertEqual(
            (result["active_revision"], result["active_track_count"], result["github_head_sha"]),
            ("base", 3, self.github.head),
        )
        self.assertFalse(result["in_sync"])
        self.assertEqual(result["latest_workflow"]["head_sha"], self.github.head)
        sync = self.client.post(f"{API}/assets/sync-now", headers=CSRF).json()
        self.assertEqual(sync["trigger_file"], str(self.trigger))
        self.assertTrue(sync["triggered"])
        self.assertTrue(self.trigger.read_text().strip())
        self.settings.repo = ""
        self.assertIsNone(self.client.get(f"{API}/assets/sync-status").json()["latest_workflow"])
        self.assertTrue(self.client.get(f"{SONGS}/reward-templates").json()["templates"])


class GitHubRepositoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_path_safety_and_repository_reads(self) -> None:
        github = GitHubMock({"songs/example.json": {"name": "example"}})
        with (
            unittest.mock.patch.dict(os.environ, {"SONG_TEST_TOKEN": "test-token"}),
            unittest.mock.patch.object(
                config,
                "get_static_assets_github",
                return_value=data.StaticAssetsGitHub(repo="example/assets", token_env="SONG_TEST_TOKEN"),
            ),
        ):
            repo = github_repo.GitHubRepository(github.transport)
            for path in ("../a", "nested/../a", "/absolute", "bad\\name"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    await repo.atomic_commit("base", "bad path", {path: b""}, [])
            self.assertEqual(github.calls, [])
            self.assertEqual(
                await repo.list_directory("songs", "base"), [{"path": "songs/example.json", "type": "file"}]
            )
            self.assertEqual(await repo.get_file_json("songs/example.json", "base"), {"name": "example"})
            self.assertEqual((await repo.get_tree("tree-base"))[0]["path"], "songs/example.json")

            results = await asyncio.gather(
                repo.atomic_commit("base", "first", {"events/one.json": b"{}"}, []),
                repo.atomic_commit("base", "second", {"scouting/two.json": b"{}"}, []),
                return_exceptions=True,
            )
            self.assertEqual(results[0], github.head)
            conflict = results[1]
            self.assertIsInstance(conflict, fastapi.HTTPException)
            assert isinstance(conflict, fastapi.HTTPException)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(github.mutations, ["git/blobs", "git/trees", "git/commits", "git/refs/heads/main"])

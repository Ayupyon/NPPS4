"""Exercise event edits using a temporary song catalog and an in-memory GitHub transport."""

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

import httpx

from npps4.admin_api import custom_members, events, members

from tests import item_png_fixtures, test_admin_members_api, test_admin_songs_api

API = "/api/v1/events"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
IDENTITY = "a" * 32
PNG = base64.b64encode(item_png_fixtures.rgba_png(1380, 640)).decode("ascii")


class AdminEvents(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        test_admin_songs_api.AdminSongTests.setUpClass()

    def setUp(self) -> None:
        fixture = test_admin_songs_api.AdminSongTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.client = fixture.client
        self.catalog = fixture.catalog
        self.remote = fixture.github
        self.enterContext(unittest.mock.patch.object(events, "active_items", return_value={"general:3"}))
        files = {
            events.PATH: {"schema_version": 1, "base_client_version": "59.4", "templates": {}, "events": {}},
            "events/presets/marathon/default.json": {"event_type": "marathon", "rules": {}},
            members.RULES: {"units": {"50": [1, "SR"]}},
            "events/rewards/prizes.json": ["gold", "points", "gem", "ticket", "sticker"],
        }
        for kind in events.KINDS:
            files[f"events/rewards/{kind}.json"] = {
                "schema_version": 1,
                "kind": kind,
                "schedules": [{"scenario": "sr"}],
            }
        self.remote.files.update({key: json.dumps(value).encode() for key, value in files.items()})
        directory = fixture.catalog / "events"
        directory.mkdir()
        with contextlib.closing(sqlite3.connect(directory / "event_catalog.sqlite")) as database, database:
            database.executescript("""
                CREATE TABLE events (event_id TEXT, summary_json TEXT, state TEXT, published_event_id INTEGER,
                    published_revision INTEGER, published_saved_revision INTEGER, start_at INTEGER);
                CREATE TABLE templates (template_id TEXT, template_json TEXT, builtin_json TEXT);
                CREATE TABLE presets (kind TEXT, preset_json TEXT);
                CREATE TABLE reward_references (reference_id TEXT, reference_json TEXT);
            """)
            database.execute(
                "INSERT INTO presets VALUES (?, ?)",
                ("marathon", json.dumps(files["events/presets/marathon/default.json"])),
            )
            for key, value in files.items():
                if key.startswith("events/rewards/"):
                    database.execute(
                        "INSERT INTO reward_references VALUES (?, ?)", (key.rsplit("/", 1)[1][:-5], json.dumps(value))
                    )
        self.event = {
            "k": 0,
            "team": 1,
            "multi": False,
            "focus": [50],
            "name": "Winter",
            "songs": [1],
            "times": ["2027-01-02T16:00", "2027-01-09T15:00", "2027-01-09T15:10", "2027-01-16T15:00"],
            "rows": [[0, "100", "0", "u50", "1"], [1, "1", "100", "general:3", "1"]],
        }
        self.payload = {"id": IDENTITY, "event": self.event, "images": [PNG, PNG], "base_commit_sha": "head"}

    def test_protection(self) -> None:
        self.assertEqual(self.client.put(API, json=self.payload).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(API).status_code, 401)
        self.assertEqual(self.client.put(API, json=self.payload, headers=CSRF).status_code, 401)
        self.assertFalse(self.remote.mutations)

    def test_public_repository_without_write_token(self) -> None:
        self.assertTrue(self.client.get(API).json()["write_configured"])

        def public_read(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertNotIn("Authorization", request.headers)
            return self.remote.get(request.url.path.removeprefix("/repos/example/assets/"), request.url.params)

        self.remote.transport = httpx.MockTransport(public_read)
        with unittest.mock.patch.dict(os.environ, {"SONG_TEST_TOKEN": ""}):
            self.assertFalse(self.client.get(API).json()["write_configured"])
            self.assertEqual(self.client.put(API, json=self.payload, headers=CSRF).status_code, 503)
        self.assertFalse(self.remote.mutations)

    def test_atomic_save_read_and_conflict(self) -> None:
        first = self.client.get(API).json()
        self.assertEqual(first["events"], [])
        self.assertFalse(self.remote.calls)
        self.assertEqual(len(first["jpRewards"]), 6)
        saved = self.client.put(API, json=self.payload, headers=CSRF)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(
            saved.json()["document"]["events"][IDENTITY], self.client.get(f"{API}/{IDENTITY}").json()["document"]
        )
        self.assertEqual(self.client.get(API).json()["events"], [])
        self.assertEqual(len([call for call in self.remote.calls if call[0] == "PATCH"]), 1)
        head = self.remote.head
        images = self.client.get(f"{API}/{IDENTITY}/images", params={"base_commit_sha": head})
        self.assertEqual(images.json()["images"], [PNG, PNG])
        self.assertEqual(self.client.put(API, json=self.payload, headers=CSRF).status_code, 409)
        self.assertEqual(head, self.remote.head)
        self.assertEqual(saved.json()["document"]["events"][IDENTITY]["revision"], 1)
        edited = self.client.put(
            API, json=self.payload | {"base_commit_sha": head, "expected_revision": 1}, headers=CSRF
        )
        self.assertEqual(edited.json()["document"]["events"][IDENTITY]["revision"], 2)

    def test_binding_and_selective_artwork_updates(self) -> None:
        self.event["policy"] = {"id": "jp-0-0", "name": "SR", "v": 1, "variant": 0, "groups": [0, 1], "edited": [1]}
        self.assertEqual(self.client.put(API, json=self.payload, headers=CSRF).status_code, 200)
        paths = events.assets(IDENTITY)
        before = [self.remote.files[path] for path in paths]
        metadata = self.payload | {"base_commit_sha": self.remote.head, "images": [None, None], "expected_revision": 1}
        self.event["name"] = "Renamed"
        result = self.client.put(API, json=metadata, headers=CSRF)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").json()["document"]["policy"], self.event["policy"])
        tree = [data for _, path, data in self.remote.calls if path == "git/trees"][-1]
        self.assertFalse(set(paths).intersection(entry["path"] for entry in tree["tree"]))
        self.assertIn(f"events/definitions/{IDENTITY}/event.json", [entry["path"] for entry in tree["tree"]])
        metadata["base_commit_sha"] = self.remote.head
        self.assertEqual(self.client.put(API, json=metadata, headers=CSRF).status_code, 409)
        changed = item_png_fixtures.rgba_png(1380, 640, last_filter=1)
        update = metadata | {"expected_revision": 2, "images": [base64.b64encode(changed).decode(), None]}
        result = self.client.put(API, json=update, headers=CSRF)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotEqual(changed, before[0])
        self.assertEqual([self.remote.files[p] for p in paths], [changed, before[1]])
        update["base_commit_sha"] = self.remote.head
        update["expected_revision"] = 3
        del self.event["policy"]
        result = self.client.put(API, json=update, headers=CSRF)
        self.assertNotIn("policy", result.json()["document"]["events"][IDENTITY])

    def test_deployment_endpoints_report_pending_per_module(self) -> None:
        modules = {name: {} for name in ("units", "items", "songs", "events")}
        (self.catalog / "manifest.json").write_text(json.dumps({"commit_sha": "old-head", "modules": modules}))
        self.remote.files[events.event_release.SCHEDULE] = json.dumps({"schema_version": 1, "entries": {}}).encode()
        sync = self.client.get("/api/v1/assets/sync-status")
        self.assertEqual(sync.status_code, 200, sync.text)
        self.assertTrue(all(state["pending_deployment"] for state in sync.json()["modules"].values()))
        deployment = self.client.get(API + "/deployment")
        self.assertEqual(deployment.status_code, 200, deployment.text)
        self.assertEqual(deployment.json()["active_revision"], "old-head")
        self.assertTrue(deployment.json()["pending_deployment"])
        (self.catalog / "manifest.json").write_text(json.dumps({"commit_sha": self.remote.head, "modules": modules}))
        self.assertTrue(self.client.get(API + "/deployment").json()["in_sync"])
        synchronized = self.client.get("/api/v1/assets/sync-status").json()
        self.assertTrue(synchronized["in_sync"])
        self.assertFalse(synchronized["pending_deployment"])

    def test_summary_is_local_and_detail_loads_only_one_definition(self) -> None:
        self.assertEqual(self.client.put(API, json=self.payload, headers=CSRF).status_code, 200)
        second = "b" * 32
        body = self.payload | {"id": second, "base_commit_sha": self.remote.head}
        self.assertEqual(self.client.put(API, json=body, headers=CSRF).status_code, 200)
        self.remote.calls.clear()
        self.assertEqual(self.client.get(API).status_code, 200)
        self.assertFalse(self.remote.calls)
        response = self.client.get(f"{API}/{IDENTITY}")
        self.assertEqual(response.status_code, 200, response.text)
        paths = [path for _, path, _ in self.remote.calls]
        self.assertTrue(any(f"definitions/{IDENTITY}/event.json" in path for path in paths))
        self.assertFalse(any(f"definitions/{second}/" in path for path in paths))

    def test_legacy_inline_event_reopens_and_migrates_on_save(self) -> None:
        stored = events.StoredEvent.model_validate(
            self.event | {"revision": 1, "art": events.assets(IDENTITY)}
        ).model_dump(exclude_none=True)
        index = json.loads(self.remote.files[events.PATH])
        index["events"][IDENTITY] = stored
        self.remote.files[events.PATH] = json.dumps(index).encode()
        for path in events.assets(IDENTITY):
            self.remote.files[path] = base64.b64decode(PNG)

        self.remote.calls.clear()
        opened = self.client.get(f"{API}/{IDENTITY}")
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["document"], stored)
        self.assertEqual(opened.json()["base_commit_sha"], self.remote.head)
        self.assertEqual(opened.json()["target"]["path"], events.PATH)
        self.assertFalse(any("events/definitions/" in path for _, path, _ in self.remote.calls))

        body = self.payload | {"base_commit_sha": self.remote.head, "expected_revision": 1, "images": [None, None]}
        saved = self.client.put(API, json=body, headers=CSRF)
        self.assertEqual(saved.status_code, 200, saved.text)
        index = json.loads(self.remote.files[events.PATH])
        self.assertEqual(index["events"], {})
        self.assertIn(IDENTITY, index["definitions"])
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").json()["document"]["revision"], 2)

        index["events"][IDENTITY] = stored
        self.remote.files[events.PATH] = json.dumps(index).encode()
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").json()["document"]["revision"], 2)
        del self.remote.files[f"events/definitions/{IDENTITY}/event.json"]
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").status_code, 503)

    def install_inline_events(self) -> dict[str, dict]:
        other_identity = "b" * 32
        stored = {}
        for identity, name in ((IDENTITY, "Winter"), (other_identity, "Spring")):
            stored[identity] = events.StoredEvent.model_validate(
                self.event | {"name": name, "revision": 1, "art": events.assets(identity), "rules": {"key": name}}
            ).model_dump(exclude_none=True)
            for path in events.assets(identity):
                self.remote.files[path] = base64.b64decode(PNG)
        index = json.loads(self.remote.files[events.PATH])
        index["events"] = stored
        self.remote.files[events.PATH] = json.dumps(index).encode()
        return stored

    def assert_migrated_events(self, expected: dict[str, dict]) -> None:
        index = json.loads(self.remote.files[events.PATH])
        self.assertEqual(index["events"], {})
        self.assertEqual(index["definitions"], sorted(expected))
        for identity, record in expected.items():
            with self.subTest(identity=identity):
                response = self.client.get(f"{API}/{identity}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["document"], record)
                for part in ("event", "songs", "rewards", "rules"):
                    self.assertIn(f"events/definitions/{identity}/{part}.json", self.remote.files)
                self.assertEqual(
                    [self.remote.files[path] for path in events.assets(identity)], [base64.b64decode(PNG)] * 2
                )

    def test_saving_one_event_migrates_all_inline_events_atomically(self) -> None:
        stored = self.install_inline_events()
        changed = self.event | {"name": "Edited winter", "rules": {"key": "edited"}}
        body = self.payload | {"event": changed, "expected_revision": 1, "images": [None, None]}
        response = self.client.put(API, json=body, headers=CSRF)
        self.assertEqual(response.status_code, 200, response.text)
        stored[IDENTITY] = response.json()["document"]["events"][IDENTITY]
        self.assertEqual(stored[IDENTITY]["revision"], 2)
        self.assert_migrated_events(stored)
        self.assertEqual(len([call for call in self.remote.calls if call[0] == "PATCH"]), 1)

    def test_saving_template_migrates_all_inline_events_without_changing_them(self) -> None:
        split_identity = "c" * 32
        split = self.client.put(API, json=self.payload | {"id": split_identity}, headers=CSRF)
        self.assertEqual(split.status_code, 200, split.text)
        split_files = {
            path: content
            for path, content in self.remote.files.items()
            if path.startswith(f"events/definitions/{split_identity}/")
        }
        stored = self.install_inline_events()
        stored[split_identity] = split.json()["document"]["events"][split_identity]
        self.remote.calls.clear()
        template = {
            "id": "custom-winter",
            "name": "Winter rewards",
            "k": 0,
            "v": 1,
            "variant": 0,
            "note": "",
            "rows": [[0, "100", "0", "s1", "1"]],
        }
        response = self.client.put(
            API + "/templates", json={"base_commit_sha": self.remote.head, "template": template}, headers=CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_migrated_events(stored)
        self.assertEqual({path: self.remote.files[path] for path in split_files}, split_files)
        self.assertEqual(len([call for call in self.remote.calls if call[0] == "PATCH"]), 1)

    def test_deleting_inline_event_migrates_survivors(self) -> None:
        stored = self.install_inline_events()
        self.remote.files[events.event_release.SCHEDULE] = json.dumps({"schema_version": 1, "entries": {}}).encode()
        response = self.client.post(
            f"{API}/{IDENTITY}/delete", json={"base_commit_sha": self.remote.head}, headers=CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        del stored[IDENTITY]
        self.assert_migrated_events(stored)
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").status_code, 404)
        self.assertFalse(any(path in self.remote.files for path in events.assets(IDENTITY)))

    def test_publishing_inline_event_migrates_every_definition(self) -> None:
        stored = self.install_inline_events()
        schedule = {"schema_version": 1, "next_event_id": 103, "entries": {}}
        self.remote.files[events.event_release.SCHEDULE] = json.dumps(schedule).encode()
        self.enterContext(unittest.mock.patch.object(events, "time", unittest.mock.Mock(time=lambda: 1798761600)))
        self.enterContext(
            unittest.mock.patch.object(events.event_release, "compile_snapshot", return_value=({"name": "Winter"}, {}))
        )

        preview = self.client.post(
            f"{API}/{IDENTITY}/preview", json={"base_commit_sha": self.remote.head}, headers=CSRF
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(self.remote.head, "head")
        self.assertEqual(json.loads(self.remote.files[events.PATH])["events"], stored)

        published = self.client.post(
            f"{API}/{IDENTITY}/publish", json={"base_commit_sha": self.remote.head}, headers=CSRF
        )
        self.assertEqual(published.status_code, 200, published.text)
        self.assert_migrated_events(stored)
        schedule = json.loads(self.remote.files[events.event_release.SCHEDULE])
        self.assertEqual(schedule["entries"][IDENTITY]["saved_revision"], 1)
        self.assertIn(f"events/published/{IDENTITY}/1/runtime.json", self.remote.files)
        self.assertEqual(len([call for call in self.remote.calls if call[0] == "PATCH"]), 1)

    def test_withdrawing_inline_event_migrates_every_definition(self) -> None:
        stored = self.install_inline_events()
        now = 1798761600
        schedule = {"schema_version": 1, "next_event_id": 103, "entries": {}}
        events.event_release.reserve(schedule, IDENTITY, events.StoredEvent.model_validate(stored[IDENTITY]), now)
        self.remote.files[events.event_release.SCHEDULE] = json.dumps(schedule).encode()
        self.enterContext(unittest.mock.patch.object(events, "time", unittest.mock.Mock(time=lambda: now)))

        response = self.client.post(
            f"{API}/{IDENTITY}/withdraw", json={"base_commit_sha": self.remote.head}, headers=CSRF
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_migrated_events(stored)
        schedule = json.loads(self.remote.files[events.event_release.SCHEDULE])
        self.assertEqual(schedule["entries"][IDENTITY]["state"], "withdrawn")

    def test_inline_migration_rejected_head_keeps_original_index(self) -> None:
        self.install_inline_events()
        original = self.remote.files[events.PATH]
        self.remote.reject_patch = True
        response = self.client.put(
            API, json=self.payload | {"expected_revision": 1, "images": [None, None]}, headers=CSRF
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.remote.head, "head")
        self.assertEqual(self.remote.files[events.PATH], original)
        self.assertFalse(any(path.endswith("/event.json") for path in self.remote.files))

    def test_inline_migration_with_invalid_timeline_rejects_entire_update(self) -> None:
        self.install_inline_events()
        index = json.loads(self.remote.files[events.PATH])
        index["events"]["b" * 32]["times"][0] = "invalid"
        self.remote.files[events.PATH] = json.dumps(index).encode()
        original = self.remote.files[events.PATH]
        response = self.client.put(
            API, json=self.payload | {"expected_revision": 1, "images": [None, None]}, headers=CSRF
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("Cannot migrate event", response.json()["detail"])
        self.assertEqual(self.remote.head, "head")
        self.assertEqual(self.remote.files[events.PATH], original)
        self.assertFalse(self.remote.mutations)

    def test_legacy_inline_event_validation(self) -> None:
        index = json.loads(self.remote.files[events.PATH])
        index["events"][IDENTITY] = self.event
        self.remote.files[events.PATH] = json.dumps(index).encode()

        response = self.client.get(f"{API}/{IDENTITY}")
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(self.client.get(f"{API}/{'b' * 32}").status_code, 404)

        index["events"][IDENTITY] = self.event | {"revision": 1, "art": ["../banner.png", "../background.png"]}
        self.remote.files[events.PATH] = json.dumps(index).encode()
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").status_code, 422)

    def test_template_summaries_defer_rows_to_detail(self) -> None:
        template = {
            "id": "jp-0-0",
            "name": "Built-in rewards",
            "k": 0,
            "v": 1,
            "variant": 0,
            "note": "",
            "people": "",
            "rows": [[0, str(index + 1), "0", "s1", "1"] for index in range(1000)],
        }
        custom_template = template | {"id": "custom-winter", "name": "Winter", "rows": template["rows"][:1]}
        path = self.catalog / "events/event_catalog.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as database, database:
            database.execute(
                "INSERT INTO templates VALUES (?, ?, ?)", (template["id"], json.dumps(template), json.dumps(template))
            )
            database.execute(
                "INSERT INTO templates VALUES (?, ?, ?)", (custom_template["id"], json.dumps(custom_template), None)
            )

        self.remote.calls.clear()
        response = self.client.get(API)
        self.assertEqual(response.status_code, 200, response.text)
        summary = response.json()
        expected = {key: value for key, value in template.items() if key != "rows"}
        self.assertEqual(summary["templates"][template["id"]], expected)
        self.assertEqual(summary["document"]["templates"][template["id"]], expected)
        self.assertNotIn("rows", summary["templates"][custom_template["id"]])
        self.assertNotIn("rows", summary["document"]["templates"][custom_template["id"]])
        self.assertFalse(self.remote.calls)

        opened = self.client.get(f"{API}/templates/{template['id']}")
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["document"], template)
        self.assertEqual(opened.json()["base_commit_sha"], self.remote.head)

        repo = unittest.mock.Mock(configured=False, token=None, repo="", branch="main")
        with unittest.mock.patch.object(events.github_repo, "GitHubRepository", return_value=repo):
            for expected_template in (template, custom_template):
                local = self.client.get(f"{API}/templates/{expected_template['id']}")
                self.assertEqual(local.status_code, 200, local.text)
                self.assertEqual(local.json()["document"], expected_template)
                self.assertIsNone(local.json()["base_commit_sha"])
            self.assertEqual(self.client.get(f"{API}/templates/custom-unknown").status_code, 404)

    def test_template_detail_uses_builtin_after_override_is_removed(self) -> None:
        builtin = {
            "id": "jp-0-0",
            "name": "Built-in rewards",
            "k": 0,
            "v": 1,
            "variant": 0,
            "note": "",
            "people": "",
            "rows": [[0, "100", "0", "s1", "1"]],
        }
        installed = builtin | {"name": "Previous override", "v": 2}
        path = self.catalog / "events/event_catalog.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as database, database:
            database.execute(
                "INSERT INTO templates VALUES (?, ?, ?)", (builtin["id"], json.dumps(installed), json.dumps(builtin))
            )

        response = self.client.get(f"{API}/templates/{builtin['id']}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["document"], builtin)
        self.assertEqual(response.json()["base_commit_sha"], self.remote.head)

        repo = unittest.mock.Mock(configured=False, token=None, repo="", branch="main")
        with unittest.mock.patch.object(events.github_repo, "GitHubRepository", return_value=repo):
            local = self.client.get(f"{API}/templates/{builtin['id']}")
            self.assertEqual(local.status_code, 200, local.text)
            self.assertEqual(local.json()["document"], installed)

    def test_template_editor_opens_latest_github_state(self) -> None:
        template = {
            "id": "custom-winter",
            "name": "Winter rewards",
            "k": 0,
            "v": 1,
            "variant": 0,
            "note": "",
            "rows": [[0, "100", "0", "s1", "1"]],
        }
        saved = self.client.put(
            API + "/templates", json={"base_commit_sha": self.remote.head, "template": template}, headers=CSRF
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn(template["id"], self.client.get(API).json()["templates"])
        self.remote.calls.clear()
        opened = self.client.get(API + "/templates/" + template["id"])
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["document"]["v"], 1)
        self.assertEqual(opened.json()["base_commit_sha"], self.remote.head)
        self.assertFalse(any("events/definitions/" in path for _, path, _ in self.remote.calls))

    def test_prize_mappings_require_selected_real_cards(self) -> None:
        self.remote.files[members.RULES] = json.dumps({"units": {"50": [1, "SR"], "51": [1, "SR"]}}).encode()
        invalid = self.event | {"prize_bindings": {"4": "u51"}}
        result = self.client.put(API, json=self.payload | {"event": invalid}, headers=CSRF)
        self.assertEqual(result.status_code, 422, result.text)
        self.assertFalse(self.remote.mutations)
        valid = self.event | {"prize_bindings": {"4": "u50"}}
        result = self.client.put(API, json=self.payload | {"event": valid}, headers=CSRF)
        self.assertEqual(result.status_code, 200, result.text)

    def test_selected_custom_card_is_resolved_at_github_head(self) -> None:
        self.remote.files[members.RULES] = json.dumps(test_admin_members_api.RULES).encode()
        self.remote.files[custom_members.RULES] = json.dumps(
            test_admin_members_api.VERSION | {"bases": {"R.Pure": 50}, "tags": [], "leaders": []}
        ).encode()
        custom = {
            "unitId": 1000001,
            "name": "Custom",
            "title": "",
            "kind": 1,
            "baseId": 50,
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "growth": test_admin_members_api.GROWTH,
            "changes": {},
            "art": {"main": "a" * 64},
        }
        self.remote.files["units/custom/1000001/unit.json"] = json.dumps(custom).encode()
        event = self.event | {
            "focus": [1000001],
            "rows": [[0, "100", "0", "u1000001", "1"]],
            "prize_bindings": {"4": "u1000001"},
        }
        result = self.client.put(API, json=self.payload | {"event": event}, headers=CSRF)
        self.assertEqual(result.status_code, 200, result.text)
        invalid = event | {"focus": [3989], "rows": [[0, "100", "0", "u3989", "1"]], "prize_bindings": {}}
        result = self.client.put(
            API,
            json=self.payload | {"event": invalid, "base_commit_sha": self.remote.head, "expected_revision": 1},
            headers=CSRF,
        )
        self.assertEqual(result.status_code, 422, result.text)

    @unittest.skipUnless(os.environ.get("SIF_TEST_SOURCE_ROOT"), "Set SIF_TEST_SOURCE_ROOT to static-resources")
    def test_real_event_builder_accepts_selected_card_reward_mapping(self) -> None:
        source = pathlib.Path(os.environ["SIF_TEST_SOURCE_ROOT"])
        for path in (source / "events/rewards").glob("*.json"):
            self.remote.files[f"events/rewards/{path.name}"] = path.read_bytes()
        for relative in ("events/config.json", "events/presets/marathon/default.json", members.RULES):
            self.remote.files[relative] = (source / relative).read_bytes()
        stored = self.install_inline_events()
        event = self.event | {"rows": [[0, "100", "0", 4, "1"]], "prize_bindings": {"4": "u50"}}
        saved = self.client.put(API, json=self.payload | {"event": event, "expected_revision": 1}, headers=CSRF)
        self.assertEqual(saved.status_code, 200, saved.text)
        stored[IDENTITY] = saved.json()["document"]["events"][IDENTITY]
        self.assert_migrated_events(stored)
        detail = self.client.get(f"{API}/{IDENTITY}").json()["document"]
        reward = events.event_release.reward_tables(events.StoredEvent.model_validate(detail))["point_rewards"][0]
        self.assertEqual(reward["items"], [{"type": "UNIT", "id": 50, "amount": 1}])

        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(source / "events", root / "events")
        shutil.copytree(source / "items", root / "items")
        member = root / "units/official/50/unit.json"
        member.parent.mkdir(parents=True)
        shutil.copyfile(source / "units/official/50/unit.json", member)
        for path, content in self.remote.files.items():
            if path == "events/config.json" or path.startswith("events/definitions/"):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        output = root / "built"
        script = (
            "import pathlib, sys; from events import release; "
            "from songs import validate_songs; root=pathlib.Path(sys.argv[1]); "
            "output=pathlib.Path(sys.argv[2]); output.mkdir(); report=validate_songs.Report(); "
            "files=release.validate(root/'events', report); "
            "assert not report.errors, report.errors; release.build(output, files)"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(root), str(output)],
            env=os.environ | {"PYTHONPATH": str(source / "scripts")},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with contextlib.closing(sqlite3.connect(output / "events/event_catalog.sqlite")) as database:
            event_json, rewards_json = database.execute(
                "SELECT event_json, rewards_json FROM event_details WHERE event_id=?", (IDENTITY,)
            ).fetchone()
            self.assertEqual(json.loads(event_json)["prize_bindings"], {"4": "u50"})
            self.assertEqual(json.loads(rewards_json), event["rows"])
            other = database.execute(
                "SELECT event_json, rules_json FROM event_details WHERE event_id=?", ("b" * 32,)
            ).fetchone()
            self.assertEqual(json.loads(other[0])["name"], "Spring")
            self.assertEqual(json.loads(other[1]), {"key": "Spring"})
        repo = unittest.mock.Mock(configured=False, token=None, repo="", branch="main")
        with (
            unittest.mock.patch.object(events.config, "get_static_assets_directory", return_value=output),
            unittest.mock.patch.object(events.github_repo, "GitHubRepository", return_value=repo),
        ):
            summary = self.client.get(API)
            self.assertEqual(summary.status_code, 200, summary.text)
            template_id = next(identity for identity in summary.json()["templates"] if identity.startswith("jp-"))
            self.assertNotIn("rows", summary.json()["templates"][template_id])
            detail = self.client.get(f"{API}/templates/{template_id}")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertTrue(detail.json()["document"]["rows"])

    def test_unknown_template_and_missing_artwork(self) -> None:
        for key in ("custom-unknown", "jp-1-0"):
            policy = {"id": key, "name": "SR", "v": 1, "variant": 0, "groups": [0]}
            body = self.payload | {"event": self.event | {"policy": policy}}
            self.assertEqual(self.client.put(API, json=body, headers=CSRF).status_code, 422)
        for value in (None, "../other.png"):
            body = self.payload | {"images": [value, PNG]}
            self.assertEqual(self.client.put(API, json=body, headers=CSRF).status_code, 422)
        self.assertFalse(self.remote.mutations)

    def test_missing_saved_image_blocks_reuse(self) -> None:
        self.assertEqual(self.client.put(API, json=self.payload, headers=CSRF).status_code, 200)
        head = self.remote.head
        path = events.assets(IDENTITY)[1]
        del self.remote.files[path]
        change = self.payload | {"base_commit_sha": head, "expected_revision": 1, "images": [PNG, None]}
        for result in (
            self.client.get(f"{API}/{IDENTITY}/images", params={"base_commit_sha": head}),
            self.client.put(API, json=change, headers=CSRF),
        ):
            self.assertEqual(result.status_code, 503)
            self.assertIn(path, result.json()["detail"])
        self.assertEqual(self.remote.head, head)

    def test_missing_store_is_not_initialized_on_write(self) -> None:
        del self.remote.files[events.PATH]
        self.assertEqual(self.client.get(API).status_code, 200)
        result = self.client.put(API, json=self.payload, headers=CSRF)
        self.assertEqual(result.status_code, 503)
        self.assertIn(events.PATH, result.json()["detail"])
        self.assertIn("main", result.json()["detail"])
        self.assertFalse(self.remote.mutations)

    def test_race_does_not_publish_partial_artwork(self) -> None:
        self.remote.reject_patch = True
        result = self.client.put(API, json=self.payload, headers=CSRF)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(self.remote.head, "head")
        self.assertNotIn(events.assets(IDENTITY)[0], self.remote.files)

    def test_invalid_references_and_images(self) -> None:
        for change in (
            {"focus": [999]},
            {"songs": [10001]},
            {"times": self.event["times"][::-1]},
            {"rows": [[0, "1", "0", "general:6", "1"]]},
            {"rows": [[0, "1", "0", "u55", "1"]]},
            {"rows": [[1, "1", "3", 4, "1"], [1, "2", "5", 4, "3"]]},
        ):
            with self.subTest(change=change):
                result = self.client.put(API, json=self.payload | {"event": self.event | change}, headers=CSRF)
                self.assertEqual(result.status_code, 422, result.text)
        for image in ("invalid", base64.b64encode(item_png_fixtures.rgba_png(3, 3)).decode()):
            result = self.client.put(API, json=self.payload | {"images": [PNG, image]}, headers=CSRF)
            self.assertEqual(result.status_code, 422)
        self.assertFalse(self.remote.mutations)

    def test_template_is_versioned_and_does_not_change_events(self) -> None:
        saved = self.client.put(API, json=self.payload, headers=CSRF).json()["document"]["events"]
        template = {
            "id": "jp-0-0",
            "name": "SR",
            "note": "",
            "k": 0,
            "variant": 0,
            "v": 2,
            "rows": [[0, "80", "0", "s1", "1"]],
        }

        def put():
            return self.client.put(
                API + "/templates", json={"base_commit_sha": self.remote.head, "template": template}, headers=CSRF
            )

        self.assertEqual(put().status_code, 200)
        self.assertEqual(put().status_code, 422)
        template["v"] = 3
        template["rows"][0][3] = "s2"
        self.assertEqual(put().status_code, 422)
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").json()["document"], saved[IDENTITY])
        doc = json.loads(self.remote.files[events.PATH])
        self.assertEqual(doc["templates"]["jp-0-0"]["v"], 2)

    def test_publication_is_pinned_and_withdrawal_retains_identity(self):
        self.remote.files["events/schedule.json"] = json.dumps(
            dict(schema_version=1, next_event_id=103, entries={})
        ).encode()
        self.enterContext(unittest.mock.patch.object(events, "time", unittest.mock.Mock(time=lambda: 1798761600)))
        self.enterContext(
            unittest.mock.patch.object(events.event_release, "compile_snapshot", return_value=({"name": "Winter"}, {}))
        )

        def action(name):
            return self.client.post(
                f"{API}/{IDENTITY}/{name}", headers=CSRF, json={"base_commit_sha": self.remote.head}
            )

        self.assertEqual(self.client.put(API, json=self.payload, headers=CSRF).status_code, 200)
        head = self.remote.head
        preview = action("preview")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(head, self.remote.head)
        published = action("publish")
        self.assertEqual(published.status_code, 200, published.text)
        path = f"events/published/{IDENTITY}/1/runtime.json"
        self.assertEqual(json.loads(self.remote.files[path])["name"], "Winter")
        self.event["name"] = "Unpublished"
        update = self.payload | dict(base_commit_sha=self.remote.head, expected_revision=1)
        self.assertEqual(self.client.put(API, json=update, headers=CSRF).status_code, 200)
        self.assertEqual(json.loads(self.remote.files[path])["name"], "Winter")
        self.assertEqual(action("withdraw").status_code, 200)
        self.assertEqual(action("delete").status_code, 422)
        self.assertEqual(action("publish").status_code, 200)
        schedule = json.loads(self.remote.files["events/schedule.json"])
        self.assertEqual(schedule["next_event_id"], 104)
        self.assertEqual(schedule["entries"][IDENTITY]["revision"], 2)

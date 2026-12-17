"""Exercise event edits using a temporary song catalog and an in-memory GitHub transport."""

import base64
import json
import os
import unittest
import unittest.mock

import httpx

from npps4.admin_api import events, members

from tests import item_png_fixtures, test_admin_songs_api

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
        self.assertEqual([t["live_track_id"] for t in first["tracks"]], [1])
        self.assertEqual(len(first["jpRewards"]), 6)
        saved = self.client.put(API, json=self.payload, headers=CSRF)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["document"], self.client.get(API).json()["document"])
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
        self.assertEqual(self.client.get(API).json()["document"]["events"][IDENTITY]["policy"], self.event["policy"])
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
        for result in (self.client.get(API), self.client.put(API, json=self.payload, headers=CSRF)):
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
        doc = self.client.get(API).json()["document"]
        self.assertEqual(doc["events"], saved)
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

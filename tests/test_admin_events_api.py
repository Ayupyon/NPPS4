"""Exercise event edits using a temporary song catalog and an in-memory GitHub transport."""

import base64
import json
import unittest
import unittest.mock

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
        edited = self.client.put(API, json=self.payload | {"base_commit_sha": head}, headers=CSRF)
        self.assertEqual(edited.json()["document"]["events"][IDENTITY]["revision"], 2)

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

"""Exercise staged event definitions, rewards, artwork, and local publication."""

import base64
import contextlib
import copy
import datetime
import json
import pathlib
import shutil
import sqlite3
import unittest
import unittest.mock

from npps4.admin_api import events
from npps4.config import config
from tests import admin_overlay_fixtures

API = "/api/v1/events"
IDENTITY = "a" * 32
CSRF = admin_overlay_fixtures.CSRF


class AdminEvents(admin_overlay_fixtures.LocalAdminCase):
    def action(self, identity: str, action: str, revision: int | None = None):
        return self.client.post(
            f"{API}/{identity}/{action}",
            headers=CSRF,
            json={"expected_revision": self.revision() if revision is None else revision},
        )

    def test_protection_and_empty_baseline(self) -> None:
        document = self.event()
        body = {
            "expected_revision": 0,
            "id": IDENTITY,
            "event": document,
            "images": [admin_overlay_fixtures.png(1380, 640)] * 2,
        }
        self.assertEqual(self.client.put(API, json=body).status_code, 403)
        initial = self.client.get(API)
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["events"], [])
        self.client.cookies.clear()
        self.assertEqual(self.client.get(API).status_code, 401)
        self.assertEqual(self.client.put(API, json=body, headers=CSRF).status_code, 401)
        self.assertEqual(self.revision(), 0)

    def test_atomic_save_read_conflict_and_selective_artwork(self) -> None:
        first_image = admin_overlay_fixtures.png(1380, 640, "red")
        second_image = admin_overlay_fixtures.png(1380, 640, "blue")
        saved = self.save_event(images=[first_image, first_image])
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["revision"], 1)
        detail = self.client.get(f"{API}/{IDENTITY}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["document"], saved.json()["document"])
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}/images").json()["images"], [first_image, first_image])
        listing = self.client.get(API).json()
        self.assertEqual(len(listing["events"]), 1)
        self.assertNotIn("songs", listing["events"][0])
        self.assertEqual(listing["revision"], 1)
        stale = self.client.put(
            API,
            headers=CSRF,
            json={"expected_revision": 0, "id": IDENTITY, "event": self.event(), "images": [None, None]},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["current_revision"], 1)
        updated = self.save_event(self.event() | {"name": "Renamed"}, images=[second_image, None])
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["document"]["revision"], 2)
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}/images").json()["images"], [second_image, first_image])
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}").json()["document"]["name"], "Renamed")
        self.assertEqual(self.client.get("/api/v1/overlays/status").json()["dirty_domains"], ["events"])

    def test_missing_base_presets_and_catalog_return_503(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=empty):
            for path in (API, f"{API}/presets/score_match", f"{API}/templates/jp-0-0", f"{API}/{IDENTITY}"):
                self.assertEqual(self.client.get(path).status_code, 503, path)
            result = self.save_event()
            self.assertEqual(result.status_code, 503, result.text)
        self.assertFalse(self.database.exists())

    def test_drafts_ignore_obsolete_inline_index(self) -> None:
        base = self.root / "base"
        shutil.copytree(self.base / "events", base / "events")
        (base / "events/config.json").write_text(json.dumps({"events": {IDENTITY: {"name": "stale inline"}}}))
        with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=base):
            result = self.client.get(API)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["events"], [])
            self.assertEqual(self.client.get(f"{API}/{IDENTITY}").status_code, 404)
        self.assertEqual(self.revision(), 0)

    def test_invalid_cards_prize_bindings_songs_rows_dates_and_images(self) -> None:
        baseline = self.event()
        unselected = next(int(key) for key in self.rules["units"] if int(key) not in (1004, 3989))
        invalids = [
            baseline | {"focus": [3989]},
            baseline | {"focus": [999999999]},
            baseline | {"focus": [1004, 1004], "multi": True},
            baseline | {"songs": [["0", "t999999999"]]},
            baseline | {"rows": [[0, "1", "0", "u3989", "1"]]},
            baseline | {"rows": [[0, "1", "0", "general:999999999", "1"]]},
            baseline | {"prize_bindings": {"4": "u3989"}},
            baseline | {"prize_bindings": {"4": f"u{unselected}"}},
            baseline | {"times": ["2020-01-01T00:00"] * 4},
        ]
        image = admin_overlay_fixtures.png(1380, 640)
        for event in invalids:
            with self.subTest(event=event):
                result = self.save_event(event, images=[image, image])
                self.assertEqual(result.status_code, 422, result.text)
                self.assertEqual(self.revision(), 0)
        for images in (
            [None, None],
            [admin_overlay_fixtures.png(20, 20), image],
            [base64.b64encode(b"invalid PNG").decode(), image],
        ):
            with self.subTest(images=images[0] is None):
                result = self.save_event(images=images)
                self.assertIn(result.status_code, (413, 422), result.text)
                self.assertEqual(self.revision(), 0)

    def test_custom_card_is_selected_from_staged_overlays(self) -> None:
        member = self.create_member()
        self.assertEqual(member.status_code, 200, member.text)
        identity = member.json()["id"]
        event = self.event(focus=identity)
        event["prize_bindings"] = {"4": f"u{identity}"}
        result = self.save_event(event)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["document"]["focus"], [identity])
        self.assertEqual(
            self.client.get(f"{API}/{IDENTITY}").json()["document"]["prize_bindings"], {"4": f"u{identity}"}
        )
        denied = self.client.delete(
            f"/api/v1/members/custom/{identity}", headers=CSRF, params={"expected_revision": self.revision()}
        )
        self.assertEqual(denied.status_code, 409, denied.text)

    def test_template_summary_detail_and_versioned_copy(self) -> None:
        initial = self.client.get(API).json()
        identity = next(key for key in initial["templates"] if key.startswith("jp-1-"))
        self.assertNotIn("rows", initial["templates"][identity])
        template = self.client.get(f"{API}/templates/{identity}").json()["document"]
        self.assertTrue(template["rows"])
        old = copy.deepcopy(template)
        event = self.event()
        event["policy"] = {
            "id": identity,
            "v": template["v"],
            "variant": template["variant"],
            "name": template["name"],
            "groups": [0, 1],
            "edited": [],
        }
        created = self.save_event(event)
        self.assertEqual(created.status_code, 200, created.text)
        template["v"] += 1
        saved = self.client.put(f"{API}/templates", headers=CSRF, json={"expected_revision": 1, "template": template})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.client.get(f"{API}/templates/{identity}").json()["document"], template)
        preserved = self.client.get(f"{API}/{IDENTITY}").json()["document"]
        self.assertEqual(preserved["rows"], event["rows"])
        self.assertEqual(preserved["policy"]["v"], old["v"])
        entry = self.store.get_entry("events", "template", identity)
        self.assertFalse(entry["gameplay_affecting"])
        self.store.apply_mutations(2, deletes=[("events", "template", identity)])
        self.assertEqual(self.client.get(f"{API}/templates/{identity}").json()["document"], old)
        self.assertEqual(self.client.get(f"{API}/templates/custom-missing").status_code, 404)

    def test_publication_is_pinned_preview_read_only_and_withdrawal_keeps_id(self) -> None:
        self.assertEqual(self.save_event().status_code, 200)
        preview = self.action(IDENTITY, "preview")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(self.revision(), 1)
        published = self.action(IDENTITY, "publish")
        self.assertEqual(published.status_code, 200, published.text)
        first = published.json()["publication"]
        self.assertEqual(first["event_id"], 103)
        updated = self.save_event(self.event() | {"name": "Changed draft"}, images=[None, None])
        self.assertEqual(updated.status_code, 200, updated.text)
        pinned = self.store.get_entry("events", "publication", IDENTITY)["payload"]
        self.assertEqual(pinned["snapshot"]["document"]["name"], "Local event")
        withdrawn = self.action(IDENTITY, "withdraw")
        self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
        self.assertEqual(withdrawn.json()["publication"]["event_id"], 103)
        self.assertEqual(withdrawn.json()["publication"]["state"], "withdrawn")
        self.assertEqual(self.action(IDENTITY, "publish", revision=0).status_code, 409)

    def test_terminate_immediately_writes_stop_and_is_queued(self) -> None:
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).replace(second=0, microsecond=0)
        start = now + datetime.timedelta(minutes=3)
        event = self.event()
        event["times"] = [
            (start + datetime.timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M") for offset in (0, 10, 15, 20)
        ]
        self.assertEqual(self.save_event(event).status_code, 200)
        self.assertEqual(self.action(IDENTITY, "publish").status_code, 200)
        with unittest.mock.patch.object(events.time, "time", return_value=start.timestamp() + 60):
            stopped = self.action(IDENTITY, "terminate")
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertTrue(stopped.json()["publication"]["terminated"])
        self.assertEqual(json.loads(self.stop_path.read_bytes())[IDENTITY], int(start.timestamp()) + 60)
        self.assertTrue(self.client.get(f"{API}/deployment").json()["pending_apply"])

    def test_terminate_stop_file_failure_is_recoverable_and_idempotent(self) -> None:
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).replace(second=0, microsecond=0)
        start = now + datetime.timedelta(minutes=3)
        terminated_at = int(start.timestamp()) + 60
        event = self.event()
        event["times"] = [
            (start + datetime.timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M") for offset in (0, 10, 15, 20)
        ]
        self.assertEqual(self.save_event(event).status_code, 200)
        self.assertEqual(self.action(IDENTITY, "publish").status_code, 200)
        stale_revision = self.revision() - 1
        stale = self.action(IDENTITY, "terminate", revision=stale_revision)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertFalse(self.stop_path.exists())
        with (
            unittest.mock.patch.object(events.time, "time", return_value=terminated_at),
            unittest.mock.patch.object(events, "stop_local", side_effect=OSError("disk full")),
        ):
            failed = self.action(IDENTITY, "terminate")
        self.assertEqual(failed.status_code, 503, failed.text)
        self.assertFalse(self.stop_path.exists())
        saved_revision = self.revision()
        saved_entry = self.store.get_entry("events", "publication", IDENTITY)["payload"]
        self.assertTrue(saved_entry["terminated"])
        self.assertEqual(saved_entry["end_at"], terminated_at)
        stale_retry = self.action(IDENTITY, "terminate", revision=saved_revision - 1)
        self.assertEqual(stale_retry.status_code, 409, stale_retry.text)
        self.assertFalse(self.stop_path.exists())
        with unittest.mock.patch.object(events.time, "time", return_value=terminated_at + 120):
            retried = self.action(IDENTITY, "terminate", revision=saved_revision)
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["revision"], saved_revision)
        self.assertEqual(self.revision(), saved_revision)
        self.assertEqual(retried.json()["publication"]["end_at"], terminated_at)
        self.assertEqual(retried.json()["publication"]["revision"], saved_entry["revision"])
        self.assertEqual(json.loads(self.stop_path.read_bytes())[IDENTITY], terminated_at)

    def test_corrupt_stop_file_returns_503_and_write_failure_cleans_temp_file(self) -> None:
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).replace(second=0, microsecond=0)
        start = now + datetime.timedelta(minutes=3)
        terminated_at = int(start.timestamp()) + 60
        event = self.event()
        event["times"] = [
            (start + datetime.timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M") for offset in (0, 10, 15, 20)
        ]
        self.assertEqual(self.save_event(event).status_code, 200)
        self.assertEqual(self.action(IDENTITY, "publish").status_code, 200)
        stop_dir = self.root / "stops"
        stop_dir.mkdir()
        stop_file = stop_dir / "event-stops.json"
        stop_file.write_bytes(b"{not json")
        with (
            unittest.mock.patch.object(config, "event_stops", return_value=stop_file),
            unittest.mock.patch.object(events.time, "time", return_value=terminated_at),
        ):
            failed = self.action(IDENTITY, "terminate")
        self.assertEqual(failed.status_code, 503, failed.text)
        self.assertEqual(stop_file.read_bytes(), b"{not json")
        self.assertEqual(list(stop_dir.iterdir()), [stop_file])
        stop_file.unlink()
        with (
            unittest.mock.patch.object(config, "event_stops", return_value=stop_file),
            unittest.mock.patch.object(pathlib.Path, "replace", side_effect=OSError("replace failed")),
            self.assertRaises(OSError),
        ):
            events.stop_local(IDENTITY, terminated_at)
        self.assertEqual(list(stop_dir.iterdir()), [])

    def test_missing_saved_blob_is_not_silently_reused(self) -> None:
        self.assertEqual(self.save_event().status_code, 200)
        entry = self.store.get_entry("events", "event", IDENTITY)
        with contextlib.closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM blobs WHERE sha256 = ?", (entry["blob_refs"][0],))
        self.assertEqual(self.client.get(f"{API}/{IDENTITY}/images").status_code, 503)
        response = self.save_event(images=[None, None])
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(self.revision(), 1)


if __name__ == "__main__":
    unittest.main()

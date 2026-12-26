"""Exercise local item editing, validation, previews, and deletion guards."""

import base64
import contextlib
import hashlib
import json
import sqlite3
import unittest
import unittest.mock

import fastapi

from npps4.admin_api import item_store, item_validation, song_store
from npps4.config import config
from tests import admin_overlay_fixtures, item_png_fixtures

API = "/api/v1/items"
CSRF = admin_overlay_fixtures.CSRF
ICON = "assets/image/item/test-overlay.png"
READ_SERVER_DATA = item_store.server_data


def general(identity: int | None = None, origin: str = "custom") -> dict:
    item = item_validation.GeneralItem(item_id=identity, name="Overlay item", item_category_id=1)
    return {"origin": origin, "archived": False, "item": item.model_dump(by_alias=True), "asset_overrides": {}}


def recovery(identity: int | None = None) -> dict:
    item = item_validation.RecoveryItem(
        recovery_item_id=identity,
        name="Sugar",
        recovery_type=1,
        recovery_value=100,
        description="Restore LP",
        small_asset=ICON,
    )
    return {"origin": "custom", "archived": False, "item": item.model_dump(by_alias=True), "asset_overrides": {}}


class AdminItemTests(admin_overlay_fixtures.LocalAdminCase):
    def test_listing_reuses_immutable_baseline_snapshot(self) -> None:
        item_store._baseline_documents.cache_clear()
        original = song_store.read_database
        opened = []

        def read_database(path):
            if path == (self.base / "items/item.db_").resolve():
                opened.append(path)
            return original(path)

        with unittest.mock.patch.object(song_store, "read_database", side_effect=read_database):
            first = item_store.local_documents("general")
            second = item_store.local_documents("general")
        self.assertEqual(len(opened), 1)
        identity = first[0]["item"]["item_id"]
        baseline = item_store.baseline("general", identity)
        baseline["item"]["name"] = "mutated copy"
        self.assertEqual(item_store.baseline("general", identity)["item"]["name"], second[0]["item"]["name"])

    def test_configured_server_data_references_and_schema_fail_closed(self) -> None:
        created = self.create("general", general())
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["item_id"]
        path = self.root / "server-data.json"
        payload = {
            "badwords": [],
            "achievement_reward": [{"achievement_id": 1, "rewards": [{"add_type": 1000, "item_id": identity}]}],
            "live_unit_drop_chance": {"common": 1, "live_specific": 0},
            "common_live_unit_drops": [],
            "live_specific_live_unit_drops": [],
            "live_effort_drops": [],
            "secretbox_data": [],
            "serial_codes": [],
            "sticker_shop": [],
        }
        path.write_text(json.dumps(payload))
        with (
            unittest.mock.patch.object(config, "get_server_data_path", return_value=str(path)),
            unittest.mock.patch.object(item_store, "server_data", side_effect=READ_SERVER_DATA),
        ):
            response = self.client.delete(
                f"{API}/general/{identity}", headers=CSRF, params={"expected_revision": self.revision()}
            )
            self.assertEqual(response.status_code, 409, response.text)
            self.assertTrue(response.json()["static_references"])
            for value in ("{}", '{"secretbox_data": "invalid"}', "not json"):
                path.write_text(value)
                response = self.client.delete(
                    f"{API}/general/{identity}",
                    headers=CSRF,
                    params={"expected_revision": self.revision(), "force": True},
                )
                self.assertEqual(response.status_code, 503, response.text)
        self.assertIsNotNone(self.store.get_entry("items", "general", str(identity)))

    def edit(self, document: dict, *, revision: int | None = None, **extra) -> dict:
        return {"expected_revision": self.revision() if revision is None else revision, "document": document, **extra}

    def create(self, kind: str, document: dict, **extra):
        return self.client.post(f"{API}/{kind}", json=self.edit(document, **extra), headers=CSRF)

    def test_authentication_and_csrf_apply_to_every_route(self) -> None:
        self.assertEqual(self.client.post(f"{API}/general", json=self.edit(general())).status_code, 403)
        self.assertEqual(
            self.client.patch(f"{API}/general/2/archive", json={"expected_revision": 0, "archived": True}).status_code,
            403,
        )
        self.client.cookies.clear()
        for path in (API, f"{API}/general/2", f"{API}/assets/{ICON}"):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.post(f"{API}/general", json=self.edit(general()), headers=CSRF).status_code, 401)
        self.assertEqual(self.revision(), 0)

    def test_create_filter_detail_archive_and_stale_revision(self) -> None:
        image = item_png_fixtures.rgba_png(32, 32)
        document = recovery()
        document["asset_overrides"] = {ICON: "icon.png"}
        created = self.create("recovery", document, asset_uploads={"icon.png": base64.b64encode(image).decode()})
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["item_id"]
        self.assertGreaterEqual(identity, 1000001)
        self.assertEqual(created.json()["revision"], 1)
        digest = hashlib.sha256(image).hexdigest()
        self.assertEqual(self.store.get_blob(digest), image)
        self.assertEqual(self.client.get(f"{API}/assets/{ICON}").content, image)
        listing = self.client.get(API, params={"kind": "recovery", "q": "sugar", "origin": "custom", "page_size": 24})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual([item["item_id"] for item in listing.json()["items"]], [identity])
        detail = self.client.get(f"{API}/recovery/{identity}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["revision"], 1)
        self.assertEqual(detail.json()["origin"], "custom")
        stale = self.client.patch(
            f"{API}/recovery/{identity}/archive", headers=CSRF, json={"expected_revision": 0, "archived": True}
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["current_revision"], 1)
        for archived in (True, False):
            response = self.client.patch(
                f"{API}/recovery/{identity}/archive",
                headers=CSRF,
                json={"expected_revision": self.revision(), "archived": archived},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["document"]["archived"], archived)
        self.assertEqual(
            self.client.get(API, params={"kind": "recovery", "q": "sugar", "status": "archived"}).json()["items"], []
        )

    def test_protected_currency_and_immutable_origins(self) -> None:
        for identity in (2, 3, 4):
            with self.subTest(identity=identity):
                body = {"expected_revision": self.revision(), "archived": True}
                self.assertEqual(
                    self.client.patch(f"{API}/general/{identity}/archive", json=body, headers=CSRF).status_code, 422
                )
                self.assertEqual(
                    self.client.delete(
                        f"{API}/general/{identity}", params={"expected_revision": self.revision()}, headers=CSRF
                    ).status_code,
                    422,
                )
        created = self.create("general", general())
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["item_id"]
        modified = created.json()["document"] | {"origin": "official"}
        self.assertEqual(
            self.client.put(f"{API}/general/{identity}", json=self.edit(modified), headers=CSRF).status_code, 422
        )
        self.assertEqual(
            self.client.post(
                f"{API}/general/{identity}/restore", json={"expected_revision": self.revision()}, headers=CSRF
            ).status_code,
            422,
        )

    def test_official_override_restores_baseline_and_collects_blob(self) -> None:
        original = next(
            doc
            for doc in item_store.local_documents("general")
            if doc["item"]["item_id"] not in item_validation.PROTECTED_IDS
        )
        identity = original["item"]["item_id"]
        edited = dict(original)
        edited["item"] = dict(original["item"]) | {"name": "Edited official", "icon_image_asset": ICON}
        edited["asset_overrides"] = {ICON: "icon.png"}
        image = item_png_fixtures.rgba_png(16, 16)
        response = self.client.put(
            f"{API}/general/{identity}",
            headers=CSRF,
            json=self.edit(edited, asset_uploads={"icon.png": base64.b64encode(image).decode()}),
        )
        self.assertEqual(response.status_code, 200, response.text)
        digest = hashlib.sha256(image).hexdigest()
        self.assertIsNotNone(self.store.get_blob(digest))
        restored = self.client.post(
            f"{API}/general/{identity}/restore", headers=CSRF, json={"expected_revision": self.revision()}
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["document"]["item"]["name"], original["item"]["name"])
        self.assertIsNone(self.store.get_entry("items", "general", str(identity)))
        self.assertIsNone(self.store.get_blob(digest))

    def test_invalid_ids_subtables_and_integer_overflow(self) -> None:
        overflowing = general()
        overflowing["item"]["item_id"] = 2**63
        bad = [
            general(100),
            overflowing,
            general() | {"item_exchange": {"next_item_id": 9999999, "amount": 1, "game_coin_amount": 0}},
            general() | {"unit_reinforce_target_units": [{"unit_id": 1}, {"unit_id": 1}]},
        ]
        for document in bad:
            with self.subTest(document=document):
                response = self.create("general", document)
                self.assertIn(response.status_code, (409, 422), response.text)
        wrong = recovery()
        wrong["item"]["recovery_value"] = 2**63
        self.assertEqual(self.create("recovery", wrong).status_code, 422)
        self.assertEqual(self.revision(), 0)

    def test_duplicate_reinforcement_targets_rejected_on_create_and_edit(self) -> None:
        created = self.create("general", general())
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["item_id"]
        for creating in (True, False):
            document = general(None if creating else identity)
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
        self.assertEqual(self.revision(), 1)

    def test_general_creation_assigns_owned_subtable_ids(self) -> None:
        document = general()
        document["buff"] = {"buff_type": 1, "buff_logic": 1, "buff_amount": 125, "limit_logic": 2, "limit_amount": 600}
        document["expire"] = {"add_type": 1000, "expire_date": "2027/1/1 00:00:00"}
        response = self.create("general", document)
        self.assertEqual(response.status_code, 201, response.text)
        identity = response.json()["item_id"]
        self.assertEqual(response.json()["document"]["buff"]["item_id"], identity)
        self.assertEqual(response.json()["document"]["expire"]["item_id"], identity)

    def test_owned_deletion_requires_force_for_both_item_tables(self) -> None:
        for kind, table, document in (("general", "item", general()), ("recovery", "recovery_item", recovery())):
            with self.subTest(kind=kind):
                created = self.create(kind, document)
                self.assertEqual(created.status_code, 201, created.text)
                identity = created.json()["item_id"]
                with contextlib.closing(sqlite3.connect(self.main)) as connection, connection:
                    connection.execute(f"INSERT INTO {table} VALUES (7, ?, 9)", (identity,))
                denied = self.client.delete(
                    f"{API}/{kind}/{identity}", params={"expected_revision": self.revision()}, headers=CSRF
                )
                self.assertEqual(denied.status_code, 409, denied.text)
                self.assertEqual((denied.json()["owner_count"], denied.json()["total_amount"]), (1, 9))
                deleted = self.client.delete(
                    f"{API}/{kind}/{identity}",
                    params={"expected_revision": self.revision(), "force": True},
                    headers=CSRF,
                )
                self.assertEqual(deleted.status_code, 200, deleted.text)

    def test_staged_event_song_and_exchange_references_block_deletion(self) -> None:
        created = self.create("general", general())
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["item_id"]
        for domain, payload in (
            ("events", {"rows": [[0, "1", "0", f"general:{identity}", "1"]]}),
            (
                "songs",
                {
                    "settings": [
                        {
                            "entries": [
                                {
                                    "goal_rewards": [
                                        {
                                            "template": "goal-1-rank-1",
                                            "overrides": {"add_type": 1000, "item_id": identity},
                                        }
                                    ]
                                }
                            ]
                        }
                    ]
                },
            ),
        ):
            self.store.apply_mutations(
                self.revision(),
                upserts=[
                    {
                        "domain": domain,
                        "kind": "event" if domain == "events" else "track",
                        "entry_key": "test",
                        "payload": payload,
                    }
                ],
            )
            response = self.client.delete(
                f"{API}/general/{identity}", params={"expected_revision": self.revision()}, headers=CSRF
            )
            self.assertEqual(response.status_code, 409, response.text)
            self.store.apply_mutations(
                self.revision(), deletes=[(domain, "event" if domain == "events" else "track", "test")]
            )
        other = general()
        other["item_exchange"] = {"next_item_id": identity, "amount": 1, "game_coin_amount": 0}
        self.assertEqual(self.create("general", other).status_code, 201)
        for force in (False, True):
            response = self.client.delete(
                f"{API}/general/{identity}", params={"expected_revision": self.revision(), "force": force}, headers=CSRF
            )
            self.assertEqual(response.status_code, 409, response.text)
            self.assertFalse(response.json()["forceable"])

    def test_png_validation_and_size_guards(self) -> None:
        valid, invalid = item_png_fixtures.indexed_cases()
        for name, content in valid.items():
            with self.subTest(name=name):
                self.assertEqual(item_validation.decode_png(base64.b64encode(content).decode()), content)
        for name, content in invalid.items():
            with self.subTest(name=name), self.assertRaises(fastapi.HTTPException) as error:
                item_validation.decode_png(base64.b64encode(content).decode())
            self.assertEqual(error.exception.status_code, 422)
        oversized = base64.b64encode(b"x" * (20 * 1024**2 + 1)).decode()
        response = self.create("recovery", recovery(), asset_uploads={"icon.png": oversized})
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(self.revision(), 0)

    def test_asset_deletion_and_preview_fallback(self) -> None:
        image = item_png_fixtures.rgba_png(16, 16)
        document = recovery()
        document["asset_overrides"] = {ICON: "icon.png"}
        created = self.create("recovery", document, asset_uploads={"icon.png": base64.b64encode(image).decode()})
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["item_id"]
        changed = created.json()["document"]
        denied = self.client.put(
            f"{API}/recovery/{identity}", json=self.edit(changed, asset_deletes=["icon.png"]), headers=CSRF
        )
        self.assertEqual(denied.status_code, 422, denied.text)
        changed["asset_overrides"] = {}
        updated = self.client.put(
            f"{API}/recovery/{identity}", json=self.edit(changed, asset_deletes=["icon.png"]), headers=CSRF
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertIsNone(self.store.get_blob(hashlib.sha256(image).hexdigest()))
        self.assertEqual(self.client.get(f"{API}/assets/%2E%2E%2Fsecret").status_code, 400)


if __name__ == "__main__":
    unittest.main()

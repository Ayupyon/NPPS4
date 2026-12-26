"""Exercise official and custom member editing against local staged overlays."""

import base64
import contextlib
import copy
import hashlib
import json
import sqlite3
import unittest

from npps4.admin_api import custom_members, item_validation, members
from tests import admin_overlay_fixtures, item_png_fixtures

CSRF = admin_overlay_fixtures.CSRF
API = "/api/v1/members"


class AdminMembers(admin_overlay_fixtures.LocalAdminCase):
    def put(self, identity: int, changes: dict, *, sync: list[int] | None = None, revision: int | None = None, **extra):
        return self.client.put(
            f"{API}/{identity}/overrides",
            headers=CSRF,
            json={
                "expected_revision": self.revision() if revision is None else revision,
                "document": {"unitId": identity, "changes": changes, **extra},
                "sync_unit_ids": sync or [],
            },
        )

    def test_auth_csrf_conflicts_and_placeholder(self) -> None:
        body = {"expected_revision": 0, "document": {"unitId": 3989, "changes": {"stat.0": 5}}}
        self.assertEqual(self.client.put(f"{API}/3989/overrides", json=body).status_code, 403)
        self.assertEqual(self.client.put(f"{API}/3989/overrides", json=body, headers=CSRF).status_code, 422)
        self.assertEqual(self.put(3989, {}, revision=5).status_code, 409)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(f"{API}/overrides").status_code, 401)
        self.assertEqual(self.client.post(f"{API}/custom", headers=CSRF, json={}).status_code, 401)
        self.assertEqual(self.revision(), 0)

    def test_original_peers_sync_atomically_and_restore_independently(self) -> None:
        rules = members.Rules.model_validate_json(json.dumps(self.rules))
        choices = [
            (int(key), members.original_peer_ids(rules, int(key)), value)
            for key, value in rules.units.items()
            if int(key) != 3989 and str(value[0]) in rules.skills
        ]
        identity, peers, unit = next(
            (identity, peers, unit)
            for identity, peers, unit in choices
            if peers and "0" in rules.skills[str(unit[0])][3]
        )
        before = self.client.get(f"{API}/{identity}/overrides").json()
        self.assertEqual(before["original_peer_ids"], peers)
        bad = self.put(identity, {"skill.1.0": 5}, sync=peers[:-1])
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(self.revision(), 0)
        saved = self.put(identity, {"skill.1.0": 5}, sync=peers)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["revision"], 1)
        for peer in peers:
            entry = self.store.get_entry("units", "override", str(peer))
            self.assertEqual(entry["payload"]["changes"]["skill.1.0"], 5)
            self.assertEqual(self.client.get(f"{API}/{peer}/overrides").json()["original_peer_ids"], peers)
        self.assertEqual(self.put(identity, {"skill.1.0": 6}, revision=0).status_code, 409)
        restored = self.put(identity, {})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertIsNone(self.store.get_entry("units", "override", str(identity)))
        self.assertIsNotNone(
            self.store.get_entry("units", "override", str(next(peer for peer in peers if peer != identity)))
        )
        self.assertEqual(self.client.get(f"{API}/{identity}/overrides").json()["original"], before["original"])

    def test_invalid_override_values_growth_and_sync_reject_without_mutation(self) -> None:
        identity = next(int(key) for key, value in self.rules["units"].items() if value[3] == 60 and int(key) != 3989)
        for changes in ({"unknown": 1}, {"stat.0": -1}, {"stat.0": True}, {"skill.999.0": 1}, {"stat.1": 2**40}):
            with self.subTest(changes=changes):
                self.assertEqual(self.put(identity, changes).status_code, 422)
        growth = {"mode": "manual", "curve": 1, "levels": [1, 61], "edits": {"manual.22.2": "4000"}}
        self.assertEqual(self.put(identity, {}, growth=growth).status_code, 422)
        self.assertEqual(self.put(identity, {"stat.0": 5}, sync=[identity, identity]).status_code, 422)
        self.assertEqual(self.revision(), 0)

    def test_peer_rules_are_original_and_fail_closed(self) -> None:
        source = {
            "schema_version": 1,
            "base_client_version": "59.4",
            "units": {
                "50": [1, "R", 1, 60, [2, 1, 1, 1], 0],
                "52": [1, "R", 2, 60, [2, 1, 1, 1], 0],
                "53": [1, "R", 3, 60, [2, 1, 1, 1], 0],
                "54": [1, "SR", 1, 80, [2, 1, 1, 1], 0],
                "3989": [0, "N", 1, 1, [1, 1, 1, 1], -1],
            },
            "skills": {"1": [11, 1, 9, "012"]},
        }
        rules = members.Rules.model_validate_json(json.dumps(source))
        self.assertEqual(members.original_peer_ids(rules, 50), [50, 52])
        self.assertEqual(members.original_peer_ids(rules, 53), [])
        self.assertEqual(members.original_peer_ids(rules, 3989), [])
        rules.skills.clear()
        with self.assertRaisesRegex(Exception, "Invalid original skill"):
            members.original_peer_ids(rules, 50)
        source["units"].update({str(index): source["units"]["50"] for index in range(1000, 1130)})
        rules = members.Rules.model_validate_json(json.dumps(source))
        self.assertEqual(members.original_peer_ids(rules, 50), [])

    def test_custom_art_reopens_crop_and_preview_with_revision_conflicts(self) -> None:
        original, crop = admin_overlay_fixtures.png(700, 900), admin_overlay_fixtures.png(512, 720, "blue")
        document = self.member(artwork=original)
        document["frames"] = {"main": {"mode": "crop", "zoom": 120, "x": 0.3, "y": 0.7, "rendered": crop}}
        created = self.create_member(document)
        self.assertEqual(created.status_code, 200, created.text)
        identity = created.json()["id"]
        self.assertEqual(identity, 1000001)
        self.assertEqual(self.client.get(f"{API}/custom/{identity}/art/main").content, base64.b64decode(original))
        self.assertEqual(
            self.client.get(f"{API}/custom/{identity}/art/main?cropped=true").content, base64.b64decode(crop)
        )
        self.assertEqual(
            self.client.get(f"/api/v1/previews/units/custom/{identity}/assets/main-crop.png").status_code, 200
        )
        reopened = self.client.get(f"{API}/custom/{identity}").json()["document"]
        self.assertEqual(reopened, created.json()["document"])
        self.assertEqual(
            self.client.put(
                f"{API}/custom/{identity}", headers=CSRF, json={"expected_revision": 0, "document": reopened}
            ).status_code,
            409,
        )
        self.assertEqual(self.client.get(f"{API}/custom/{identity}/art/awakened").status_code, 404)

    def test_custom_art_and_field_validation_is_atomic(self) -> None:
        for change in (
            {"name": ""},
            {"baseId": 3989},
            {"bonusColor": 4},
            {"changes": {"not-a-field": 1}},
            {"art": {}},
            {"art": {"main": admin_overlay_fixtures.png(20, 20)}},
            {"art": {"main": base64.b64encode(b"not a PNG").decode()}},
            {"growth": {"mode": "manual", "curve": 2, "levels": [1, 2], "edits": {}}},
        ):
            with self.subTest(change=change):
                record = self.member() | change
                response = self.create_member(record)
                self.assertIn(response.status_code, (413, 422), response.text)
                self.assertEqual(self.revision(), 0)
        self.assertFalse(self.database.exists())

    def test_special_card_kinds_and_growth_validation(self) -> None:
        examples = []
        for kind, color, awakened in ((4, "All", False), (5, "Smile", True), (6, "Smile", True), (7, "Smile", False)):
            identity = self.custom_rules["bases"][f"{kind}.UR.{color}"]
            cap = self.rules["units"][str(identity)][3]
            member = self.member() | {
                "kind": kind,
                "rarity": "UR",
                "color": color,
                "baseId": identity,
                "awakenedOnly": awakened,
                "growth": {"mode": "original", "curve": 1, "levels": [1] if cap == 1 else [1, cap], "edits": {}},
            }
            examples.append(member)
        for index in (1, 2, 3):
            invalid = examples[index] | {"awakenedOnly": not examples[index]["awakenedOnly"]}
            self.assertEqual(self.create_member(invalid).status_code, 422)
        self.assertEqual(self.create_member(examples[0] | {"lead": 1}).status_code, 422)
        for member in examples:
            result = self.create_member(member)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["document"]["kind"], member["kind"])
            self.assertEqual(result.json()["document"]["awakenedOnly"], member["awakenedOnly"])

    def test_crop_streaming_and_frame_bounds(self) -> None:
        for width, height in ((10000, 11), (11, 10000), (4096, 4096)):
            content = item_png_fixtures.rgba_png(width, height)
            item_validation.validate_png(content, crop_source=True)
            with self.assertRaises(ValueError):
                item_validation.validate_png(content)
        with self.assertRaisesRegex(ValueError, "scanline filter"):
            item_validation.validate_png(item_png_fixtures.rgba_png(9000, 33, last_filter=5), crop_source=True)
        record = self.member()
        crop = {"mode": "crop", "zoom": 140, "x": 0.5, "y": 0.75, "rendered": admin_overlay_fixtures.png(512, 720)}
        for frame in (crop | {"zoom": 501}, crop | {"x": -1}, crop | {"rendered": admin_overlay_fixtures.png(4, 2)}):
            with self.subTest(frame=frame["zoom"]):
                self.assertEqual(self.create_member(record | {"frames": {"main": frame}}).status_code, 422)
        self.assertEqual(self.revision(), 0)

    def test_safe_deletion_checks_ownership_event_snapshots_and_blob_gc(self) -> None:
        created = self.create_member()
        self.assertEqual(created.status_code, 200, created.text)
        identity = created.json()["id"]
        digest = created.json()["document"]["art"]["main"]
        with contextlib.closing(sqlite3.connect(self.main)) as connection, connection:
            connection.executemany("INSERT INTO unit VALUES (?, ?)", [(7, identity), (7, identity), (8, identity)])
        blocked = self.client.delete(f"{API}/custom/{identity}", params={"expected_revision": 1}, headers=CSRF)
        self.assertEqual(
            (blocked.status_code, blocked.json()["owner_count"], blocked.json()["unit_count"]), (409, 2, 3)
        )
        with contextlib.closing(sqlite3.connect(self.main)) as connection, connection:
            connection.execute("DELETE FROM unit")
        for field, value in (
            ("focus", [identity]),
            ("additional", {"a1": identity}),
            ("rows", [[0, "1", "0", f"u{identity}", "1"]]),
            ("prize_bindings", {"4": f"u{identity}"}),
        ):
            with self.subTest(field=field):
                self.store.apply_mutations(
                    self.revision(),
                    upserts=[{"domain": "events", "kind": "event", "entry_key": "a" * 32, "payload": {field: value}}],
                )
                response = self.client.delete(
                    f"{API}/custom/{identity}", params={"expected_revision": self.revision()}, headers=CSRF
                )
                self.assertEqual(response.status_code, 409, response.text)
                self.store.apply_mutations(self.revision(), deletes=[("events", "event", "a" * 32)])
        deleted = self.client.delete(
            f"{API}/custom/{identity}", params={"expected_revision": self.revision()}, headers=CSRF
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIsNone(self.store.get_blob(digest))
        self.assertEqual(
            self.client.delete(
                f"{API}/custom/{identity}", params={"expected_revision": self.revision()}, headers=CSRF
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(
                f"{API}/custom/50", params={"expected_revision": self.revision()}, headers=CSRF
            ).status_code,
            404,
        )

    def test_baseline_and_blob_hash_validation(self) -> None:
        created = self.create_member()
        self.assertEqual(created.status_code, 200, created.text)
        identity, record = created.json()["id"], created.json()["document"]
        digest = record["art"]["main"]
        self.assertEqual(hashlib.sha256(self.store.get_blob(digest)).hexdigest(), digest)
        corrupted = copy.deepcopy(record)
        corrupted["art"]["main"] = "a" * 64
        response = self.client.put(
            f"{API}/custom/{identity}", headers=CSRF, json={"expected_revision": self.revision(), "document": corrupted}
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get(f"{API}/custom/{identity}").json()["document"], record)

    def test_applied_event_snapshot_blocks_deletion_after_staged_removal(self) -> None:
        created = self.create_member()
        self.assertEqual(created.status_code, 200, created.text)
        identity = created.json()["id"]
        key = "b" * 32
        self.store.apply_mutations(
            self.revision(),
            upserts=[
                {
                    "domain": "events",
                    "kind": "publication",
                    "entry_key": key,
                    "payload": {"snapshot": {"document": {"focus": [identity]}}},
                }
            ],
        )
        self.store.record_applied_snapshot("test-generation", {}, {}, expected_revision=self.revision())
        self.store.apply_mutations(self.revision(), deletes=[("events", "publication", key)])
        revision = self.revision()
        response = self.client.delete(f"{API}/custom/{identity}", params={"expected_revision": revision}, headers=CSRF)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["event_references"], [key])
        self.assertEqual(self.revision(), revision)
        self.assertIsNotNone(self.store.get_entry("units", "custom", str(identity)))


if __name__ == "__main__":
    unittest.main()

"""Tests for the standalone, revisioned static-asset overlay database."""

import concurrent.futures
import contextlib
import hashlib
import json
import pathlib
import sqlite3
import tempfile
import threading
import unittest
import unittest.mock

import npps4.config.config
import npps4.static_assets.overlay_store

store_module = npps4.static_assets.overlay_store


def entry(domain: str, key: str, digest: str | None = None, *, gameplay: bool = True) -> dict:
    return {
        "domain": domain,
        "kind": "custom",
        "entry_key": key,
        "payload": {"value": key},
        "blob_refs": [digest] if digest else [],
        "gameplay_affecting": gameplay,
    }


class OverlayStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.database = self.root / "nested/overlays.sqlite"
        self.store = store_module.OverlayStore(self.database, base_dir=self.root, max_applied_snapshots=2)

    def test_missing_and_empty_database_are_read_only(self) -> None:
        self.assertEqual(self.store.get_status()["staged_revision"], 0)
        self.assertFalse(self.store.get_status()["pending_apply"])
        self.assertEqual(self.store.get_meta("applied_domains_json"), {})
        self.assertEqual(self.store.list_entries(), [])
        self.assertEqual(self.store.list_snapshots(), [])
        self.assertIsNone(self.store.get_entry("units", "custom", "1"))
        self.assertIsNone(self.store.get_blob("none"))
        self.assertFalse(self.database.exists())
        self.database.parent.mkdir()
        self.database.touch()
        self.assertEqual(self.store.list_entries(), [])
        self.assertEqual(self.database.stat().st_size, 0)
        backup = self.root / "empty-backup.sqlite"
        self.assertEqual(self.store.export_backup(backup), 0)
        self.assertEqual(self.database.stat().st_size, 0)
        with contextlib.closing(sqlite3.connect(backup)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM overlay_entries").fetchone()[0], 0)

    def test_schema_wal_and_next_event_id_ignore_main_database(self) -> None:
        (self.root / "events").mkdir()
        (self.root / "events/installed.json").write_text(json.dumps({"next_event_id": 876}))
        with unittest.mock.patch.object(npps4.config.config.CONFIG_DATA.database, "url", "postgresql://invalid"):
            self.assertEqual(self.store.get_meta("next_event_id"), 876)
            self.assertEqual(self.store.apply_mutations(0, upserts=[entry("units", "1")]), 1)
        with contextlib.closing(sqlite3.connect(self.database)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"meta", "blobs", "overlay_entries", "applied_snapshots"} <= tables)
        self.assertEqual(self.store.get_meta("next_event_id"), 876)

    def test_atomic_batch_validation_and_conflicts(self) -> None:
        content = b"canonical source"
        digest = hashlib.sha256(content).hexdigest()
        self.assertEqual(
            self.store.apply_mutations(
                0,
                upserts=[entry("items", "1", digest), entry("songs", "2", digest)],
                blobs={digest: ("image/png", content)},
            ),
            1,
        )
        with self.assertRaises(store_module.ConflictError) as context:
            self.store.apply_mutations(0, deletes=[("items", "custom", "1")])
        self.assertEqual(context.exception.current_revision, 1)
        with self.assertRaises(ValueError):
            self.store.apply_mutations(1, upserts=[entry("items", "3", "a" * 64)])
        with self.assertRaises(ValueError):
            self.store.apply_mutations(1, upserts=[entry("items", "valid"), entry("invalid", "3")])
        self.assertIsNone(self.store.get_entry("items", "custom", "valid"))
        undeclared = entry("items", "3")
        undeclared["payload"] = {"asset": digest}
        with self.assertRaisesRegex(ValueError, "undeclared"):
            self.store.apply_mutations(1, upserts=[undeclared])
        with self.assertRaises(store_module.ConflictError):
            self.store.record_applied_snapshot("stale", {}, {}, expected_revision=0)
        with self.assertRaises(ValueError):
            self.store.apply_mutations(1, blobs={digest: b"different"})
        with self.assertRaises(ValueError):
            self.store.apply_mutations(1, blobs={hashlib.sha256(b"").hexdigest(): b""})
        self.assertEqual(self.store.get_status()["staged_revision"], 1)
        self.assertEqual(len(self.store.list_entries()), 2)
        self.assertEqual(self.store.get_blob(digest), content)

    def test_publication_hashes_are_not_mistaken_for_source_blobs(self) -> None:
        digest = "a" * 64
        publication = {
            "domain": "events",
            "kind": "publication",
            "entry_key": "b" * 32,
            "payload": {"core": digest, "hashes": {"runtime.json": digest}},
            "blob_refs": [],
        }
        self.assertEqual(self.store.apply_mutations(0, upserts=[publication]), 1)
        undeclared = {
            "domain": "songs",
            "kind": "beatmap",
            "entry_key": "chart.json",
            "payload": {"sha256": digest},
            "blob_refs": [],
        }
        with self.assertRaisesRegex(ValueError, "undeclared"):
            self.store.apply_mutations(1, upserts=[undeclared])

    def test_concurrent_writers_reject_stale_revisions(self) -> None:
        workers = 12
        barrier = threading.Barrier(workers)

        def mutate(index: int) -> object:
            store = store_module.OverlayStore(self.database, base_dir=self.root)
            barrier.wait()
            try:
                return store.apply_mutations(0, upserts=[entry("units", str(index))])
            except store_module.ConflictError as error:
                return error.current_revision

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(mutate, range(workers)))
        self.assertEqual(results, [1] * workers)
        self.assertEqual(len(self.store.list_entries()), 1)
        self.assertEqual(self.store.get_status()["staged_revision"], 1)

    def test_discard_diff_and_gameplay_flags(self) -> None:
        self.store.apply_mutations(0, upserts=[entry("units", "1", gameplay=False)])
        self.store.record_applied_snapshot("one", {"units": "digest"}, {}, expected_revision=1)
        self.store.apply_mutations(
            1, upserts=[entry("events", "2", gameplay=False), entry("units", "1", gameplay=True)]
        )
        status = self.store.get_status()
        self.assertEqual(status["dirty_domains"], ["events", "units"])
        self.assertTrue(status["gameplay_dirty"])
        self.assertTrue(status["diff_summary"]["units"]["updated"][0]["gameplay_affecting"])
        self.assertEqual(self.store.discard_staged(2), 3)
        status = self.store.get_status()
        self.assertFalse(status["pending_apply"])
        self.assertEqual(status["staged_revision"], 3)
        self.assertEqual(status["applied_revision"], 1)
        with self.assertRaises(store_module.ConflictError):
            self.store.apply_mutations(2)
        self.store.apply_mutations(3, upserts=[entry("events", "2", gameplay=False)])
        self.assertFalse(self.store.get_status()["gameplay_dirty"])

    def test_snapshot_pruning_garbage_collection_and_restore(self) -> None:
        contents = [b"first source", b"second source", b"third source"]
        digests = [hashlib.sha256(content).hexdigest() for content in contents]
        for index, (content, digest) in enumerate(zip(contents, digests)):
            self.store.apply_mutations(index, upserts=[entry("units", "1", digest)], blobs={digest: content})
            self.store.record_applied_snapshot(
                f"generation-{index}", {"units": str(index)}, {}, expected_revision=index + 1
            )
        self.assertIsNone(self.store.get_blob(digests[0]))
        self.assertEqual(self.store.get_blob(digests[1]), contents[1])
        self.assertEqual(len(self.store.list_snapshots()), 2)
        restored = self.store.restore_snapshot(3)
        self.assertEqual(restored["generation"], "generation-1")
        self.assertEqual(self.store.get_blob(digests[1]), contents[1])
        self.assertTrue(self.store.get_status()["pending_apply"])
        self.store.discard_staged(4)
        self.assertFalse(self.store.get_status()["pending_apply"])
        self.store.apply_mutations(5, deletes=[("units", "custom", "1")])
        self.assertIsNotNone(self.store.get_blob(digests[2]))
        self.store.record_applied_snapshot("empty", {}, {}, expected_revision=6)
        self.assertIsNone(self.store.get_blob(digests[1]))
        self.assertIsNotNone(self.store.get_blob(digests[2]))
        self.store.record_applied_snapshot("empty-again", {}, {}, expected_revision=6)
        self.assertIsNone(self.store.get_blob(digests[2]))

    def test_discard_cleans_unapplied_blobs(self) -> None:
        content = b"unapplied"
        digest = hashlib.sha256(content).hexdigest()
        self.store.apply_mutations(0, upserts=[entry("units", "1", digest)], blobs={digest: content})
        self.store.discard_staged(1)
        self.assertIsNone(self.store.get_blob(digest))
        self.assertFalse(self.store.get_status()["pending_apply"])

    def test_online_backup_is_independent(self) -> None:
        self.store.apply_mutations(0, upserts=[entry("songs", "1")])
        backup = self.root / "backup.sqlite"
        with unittest.mock.patch.object(store_module.sqlite3, "connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(self.store.export_backup(backup), 1)
            self.assertGreaterEqual(connect.call_count, 2)
        self.store.apply_mutations(1, deletes=[("songs", "custom", "1")])
        with contextlib.closing(sqlite3.connect(backup)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM overlay_entries").fetchone()[0], 1)

    def test_backup_remains_consistent_during_concurrent_edits(self) -> None:
        self.store.apply_mutations(0, upserts=[entry("units", "0")])
        barrier = threading.Barrier(2)

        def write_entries() -> None:
            barrier.wait()
            for index in range(1, 21):
                self.store.apply_mutations(index, upserts=[entry("units", str(index))])

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            writer = executor.submit(write_entries)
            barrier.wait()
            for index in range(10):
                backup = self.root / f"concurrent-{index}.sqlite"
                revision = self.store.export_backup(backup)
                with contextlib.closing(sqlite3.connect(backup)) as connection:
                    stored_revision = json.loads(
                        connection.execute("SELECT value_json FROM meta WHERE key='staged_revision'").fetchone()[0]
                    )
                    count = connection.execute("SELECT COUNT(*) FROM overlay_entries").fetchone()[0]
                    self.assertEqual((stored_revision, count), (revision, revision))
            writer.result()

    def test_symlinked_database_rejected_for_reads_and_writes(self) -> None:
        self.database.parent.mkdir()
        target = self.root / "other.sqlite"
        self.database.symlink_to(target)
        with self.assertRaises(ValueError):
            store_module.OverlayStore(self.database, base_dir=self.root)
        with self.assertRaises(ValueError):
            self.store.get_status()
        with self.assertRaises(ValueError):
            self.store.apply_mutations(0)
        self.assertFalse(target.exists())

    def test_peek_and_commit_rollback_snapshot(self) -> None:
        first_blob = b"first-blob"
        second_blob = b"second-blob"
        first_digest = hashlib.sha256(first_blob).hexdigest()
        second_digest = hashlib.sha256(second_blob).hexdigest()
        first_entry = {
            "domain": "items",
            "kind": "general",
            "entry_key": "1",
            "payload": {"asset_overrides": {"assets/image/item/1.png": first_digest}},
            "blob_refs": [first_digest],
        }
        second_entry = {
            "domain": "items",
            "kind": "general",
            "entry_key": "2",
            "payload": {"asset_overrides": {"assets/image/item/2.png": second_digest}},
            "blob_refs": [second_digest],
        }
        self.store.apply_mutations(0, upserts=[first_entry], blobs={first_digest: first_blob})
        first_snapshot = self.store.record_applied_snapshot(
            "g1", {"items": "a"}, {"gameplay_changed": True}, expected_revision=1
        )
        self.store.apply_mutations(1, upserts=[second_entry], blobs={second_digest: second_blob})
        peeked = self.store.peek_snapshot(first_snapshot)
        self.assertEqual(len(peeked["entries"]), 1)
        self.assertEqual(self.store.get_meta("staged_revision"), 2)
        self.assertEqual(self.store.get_blob(second_digest), second_blob)
        with self.assertRaises(store_module.ConflictError):
            self.store.commit_rollback_snapshot(1, first_snapshot, "g2", {"items": "a"}, {"gameplay_changed": True})
        self.assertEqual(self.store.get_blob(second_digest), second_blob)
        committed = self.store.commit_rollback_snapshot(
            2, first_snapshot, "g2", {"items": "a"}, {"gameplay_changed": True}
        )
        self.assertEqual(committed["staged_revision"], 3)
        self.assertEqual(self.store.get_meta("applied_generation"), "g2")
        self.assertEqual([entry["entry_key"] for entry in self.store.list_entries()], ["1"])
        self.assertIsNone(self.store.get_blob(second_digest))

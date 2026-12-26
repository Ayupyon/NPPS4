"""Standalone, revisioned storage for staged static-asset source overlays."""

import contextlib
import copy
import datetime
import hashlib
import json
import pathlib
import re
import sqlite3
import threading

from ..config import config

from typing import Any

DOMAINS = frozenset(("units", "items", "songs", "events"))
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_LOCKS: dict[pathlib.Path, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_DEFAULT_META: dict[str, Any] = {
    "schema_version": 1,
    "staged_revision": 0,
    "applied_revision": 0,
    "applied_generation": None,
    "applied_domains_json": {},
}
_RESERVED_META = frozenset(_DEFAULT_META)


class ConflictError(ValueError):
    def __init__(self, message: str, *, current_revision: int) -> None:
        super().__init__(message)
        self.current_revision = current_revision


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _timestamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _lock_for(path: pathlib.Path) -> threading.RLock:
    key = path.resolve()
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _check_path(path: pathlib.Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Overlay database must not be a symlink: {path}")


def _schema(connection: sqlite3.Connection) -> None:
    statements = (
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, "
        "media_type TEXT NOT NULL, content BLOB NOT NULL, created_at TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS overlay_entries (domain TEXT NOT NULL "
        "CHECK (domain IN ('units', 'items', 'songs', 'events')), kind TEXT NOT NULL, entry_key TEXT NOT NULL, "
        "payload_json TEXT NOT NULL, blob_refs_json TEXT NOT NULL, gameplay_affecting INTEGER NOT NULL DEFAULT 1, "
        "updated_at TEXT NOT NULL, PRIMARY KEY (domain, kind, entry_key))",
        "CREATE TABLE IF NOT EXISTS applied_snapshots (snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "revision INTEGER NOT NULL, generation TEXT NOT NULL, created_at TEXT NOT NULL, "
        "summary_json TEXT NOT NULL, entries_json TEXT NOT NULL)",
    )
    for statement in statements:
        connection.execute(statement)
    for key, value in _DEFAULT_META.items():
        connection.execute("INSERT OR IGNORE INTO meta VALUES (?, ?)", (key, _json(value)))


def _meta(connection: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = connection.execute("SELECT value_json FROM meta WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _set_meta(connection: sqlite3.Connection, key: str, value: Any) -> None:
    connection.execute(
        "INSERT INTO meta (key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
        (key, _json(value)),
    )


_SOURCE_FIELDS = frozenset(
    (
        "asset",
        "assets",
        "asset_blobs",
        "asset_overrides",
        "art",
        "artwork",
        "banner",
        "background",
        "rendered",
        "charts",
        "beatmaps",
        "blob",
        "blobs",
    )
)


def _payload_digests(value: Any, *, source: bool = False) -> set[str]:
    """Collect source references without treating unrelated publication hashes as blobs."""
    if isinstance(value, str):
        return {value} if source and _DIGEST.fullmatch(value) else set()
    if isinstance(value, dict):
        return {
            digest
            for key, item in value.items()
            for digest in _payload_digests(item, source=source or key in _SOURCE_FIELDS)
        }
    if isinstance(value, list):
        return {digest for item in value for digest in _payload_digests(item, source=source)}
    return set()


def _entry_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "domain": row["domain"],
        "kind": row["kind"],
        "entry_key": row["entry_key"],
        "payload": json.loads(row["payload_json"]),
        "blob_refs": json.loads(row["blob_refs_json"]),
        "gameplay_affecting": bool(row["gameplay_affecting"]),
        "updated_at": row["updated_at"],
    }


def _entries(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        _entry_from_row(row)
        for row in connection.execute("SELECT * FROM overlay_entries ORDER BY domain, kind, entry_key")
    ]


def _key(entry: dict[str, Any]) -> tuple[str, str, str]:
    return entry["domain"], entry["kind"], entry["entry_key"]


def _semantic_entry(entry: dict[str, Any]) -> tuple[Any, ...]:
    return _json(entry["payload"]), tuple(entry["blob_refs"]), bool(entry["gameplay_affecting"])


def _diff(staged: list[dict[str, Any]], applied: list[dict[str, Any]]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    current = {_key(entry): entry for entry in staged}
    previous = {_key(entry): entry for entry in applied}
    result: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for key in sorted(current.keys() | previous.keys()):
        new, old = current.get(key), previous.get(key)
        if new is not None and old is not None and _semantic_entry(new) == _semantic_entry(old):
            continue
        change = "added" if old is None else "deleted" if new is None else "updated"
        details = result.setdefault(key[0], {"added": [], "updated": [], "deleted": []})
        details[change].append(
            {
                "kind": key[1],
                "entry_key": key[2],
                "gameplay_affecting": bool(
                    (new or {}).get("gameplay_affecting") or (old or {}).get("gameplay_affecting")
                ),
            }
        )
    return result


def gc_unreferenced_blobs(connection: sqlite3.Connection) -> int:
    """Remove only sources unreferenced by staged entries and all retained snapshots."""
    referenced: set[str] = set()
    for (refs,) in connection.execute("SELECT blob_refs_json FROM overlay_entries"):
        referenced.update(json.loads(refs))
    for (entries,) in connection.execute("SELECT entries_json FROM applied_snapshots"):
        for entry in json.loads(entries):
            referenced.update(entry["blob_refs"])
    deleted = 0
    for (digest,) in connection.execute("SELECT sha256 FROM blobs").fetchall():
        if digest not in referenced:
            connection.execute("DELETE FROM blobs WHERE sha256 = ?", (digest,))
            deleted += 1
    return deleted


class OverlayStore:
    """Manage a local SQLite file independently of the player database."""

    def __init__(
        self,
        db_path: pathlib.Path | None = None,
        *,
        base_dir: pathlib.Path | None = None,
        max_applied_snapshots: int | None = None,
    ) -> None:
        self.db_path = pathlib.Path(db_path if db_path is not None else config.get_overlay_db_path()).absolute()
        _check_path(self.db_path)
        self.base_dir = pathlib.Path(base_dir) if base_dir is not None else config.get_base_assets_directory()
        self.max_applied_snapshots = max(
            1, max_applied_snapshots if max_applied_snapshots is not None else config.get_max_applied_snapshots()
        )
        self._lock = _lock_for(self.db_path)

    def _next_event_id(self) -> int:
        try:
            value = json.loads((self.base_dir / "events" / "installed.json").read_bytes())["next_event_id"]
            return value if type(value) is int and value > 0 else 103
        except (OSError, ValueError, KeyError, TypeError):
            return 103

    @contextlib.contextmanager
    def _read(self):
        _check_path(self.db_path)
        try:
            if self.db_path.stat().st_size == 0:
                yield None
                return
        except FileNotFoundError:
            yield None
            return
        connection = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN")
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
                yield None
            else:
                yield connection
        finally:
            connection.close()

    @contextlib.contextmanager
    def _write(self):
        with self._lock:
            _check_path(self.db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA busy_timeout=5000")
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("BEGIN IMMEDIATE")
                _schema(connection)
                if _meta(connection, "schema_version") != 1:
                    raise ValueError("Unsupported overlay schema version")
                if _meta(connection, "next_event_id") is None:
                    _set_meta(connection, "next_event_id", self._next_event_id())
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()

    @staticmethod
    def _check_revision(connection: sqlite3.Connection, expected_revision: int) -> int:
        current = _meta(connection, "staged_revision", 0)
        if type(expected_revision) is not int or expected_revision != current:
            raise ConflictError("Staged revision has changed", current_revision=current)
        return current

    def get_meta(self, key: str, default: Any = None) -> Any:
        fallback = self._next_event_id() if key == "next_event_id" else _DEFAULT_META.get(key, default)
        with self._read() as connection:
            return _meta(connection, key, fallback) if connection else copy.deepcopy(fallback)

    def list_entries(self, domain: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        with self._read() as connection:
            entries = _entries(connection) if connection else []
        return [
            entry
            for entry in entries
            if (domain is None or entry["domain"] == domain) and (kind is None or entry["kind"] == kind)
        ]

    def get_entry(self, domain: str, kind: str, entry_key: str) -> dict[str, Any] | None:
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute(
                "SELECT * FROM overlay_entries WHERE domain=? AND kind=? AND entry_key=?",
                (domain, kind, str(entry_key)),
            ).fetchone()
            return _entry_from_row(row) if row else None

    @contextlib.contextmanager
    def preview_sources(self):
        """Hold a read snapshot and fetch only sources used for previews."""
        with self._read() as connection:
            if connection is None:

                def empty_blob(digest: str) -> None:
                    return None

                yield 0, [], empty_blob
                return
            revision = _meta(connection, "staged_revision", 0)
            entries = _entries(connection)

            def read_blob(digest: str) -> bytes | None:
                row = connection.execute("SELECT content FROM blobs WHERE sha256=?", (digest,)).fetchone()
                return bytes(row[0]) if row else None

            yield revision, entries, read_blob

    def get_blob(self, sha256: str) -> bytes | None:
        with self._read() as connection:
            if connection is None:
                return None
            row = connection.execute("SELECT content FROM blobs WHERE sha256=?", (sha256,)).fetchone()
            return bytes(row[0]) if row else None

    def get_applied_entries(self) -> list[dict[str, Any]]:
        """Return the full latest applied source snapshot for compiler comparisons."""
        with self._read() as connection:
            if connection is None:
                return []
            row = connection.execute(
                "SELECT entries_json FROM applied_snapshots ORDER BY snapshot_id DESC LIMIT 1"
            ).fetchone()
            return json.loads(row[0]) if row else []

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._read() as connection:
            return self._snapshots(connection) if connection else []

    @staticmethod
    def _snapshots(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        return [
            {
                "snapshot_id": row["snapshot_id"],
                "revision": row["revision"],
                "generation": row["generation"],
                "created_at": row["created_at"],
                "summary": json.loads(row["summary_json"]),
            }
            for row in connection.execute(
                "SELECT snapshot_id, revision, generation, created_at, summary_json FROM applied_snapshots ORDER BY snapshot_id DESC"
            )
        ]

    def get_status(self) -> dict[str, Any]:
        """Determine dirtiness from entry content, not revision equality after discard."""
        with self._read() as connection:
            if connection is None:
                return {
                    "staged_revision": 0,
                    "applied_revision": 0,
                    "applied_generation": None,
                    "pending_apply": False,
                    "dirty_domains": [],
                    "gameplay_dirty": False,
                    "diff_summary": {},
                    "snapshots": [],
                }
            row = connection.execute(
                "SELECT entries_json FROM applied_snapshots ORDER BY snapshot_id DESC LIMIT 1"
            ).fetchone()
            difference = _diff(_entries(connection), json.loads(row[0]) if row else [])
            return {
                "staged_revision": _meta(connection, "staged_revision", 0),
                "applied_revision": _meta(connection, "applied_revision", 0),
                "applied_generation": _meta(connection, "applied_generation"),
                "pending_apply": bool(difference),
                "dirty_domains": sorted(difference),
                "gameplay_dirty": any(
                    item["gameplay_affecting"]
                    for domain in difference.values()
                    for changes in domain.values()
                    for item in changes
                ),
                "diff_summary": difference,
                "snapshots": self._snapshots(connection),
            }

    def apply_mutations(
        self,
        expected_revision: int,
        *,
        upserts: list[dict[str, Any]] | None = None,
        deletes: list[tuple[str, str, str] | dict[str, str]] | None = None,
        blobs: dict[str, bytes | tuple[str, bytes]] | None = None,
        extra_meta: dict[str, Any] | None = None,
    ) -> int:
        """Apply a batch atomically; blobs map their digest to bytes or (media type, bytes).

        Each upsert has domain, kind, entry_key, payload, blob_refs and an optional
        gameplay_affecting flag. Source digests in asset fields must appear in
        blob_refs so snapshot retention and garbage collection account for them.
        """
        upserts, deletes, blobs, extra_meta = upserts or [], deletes or [], blobs or {}, extra_meta or {}
        if _RESERVED_META & extra_meta.keys():
            raise ValueError("Revision and schema metadata are managed by the store")
        if "next_event_id" in extra_meta and (
            type(extra_meta["next_event_id"]) is not int or extra_meta["next_event_id"] < 1
        ):
            raise ValueError("next_event_id must be a positive integer")
        with self._write() as connection:
            revision = self._check_revision(connection, expected_revision)
            for digest, supplied in blobs.items():
                media_type, content = (
                    supplied if isinstance(supplied, tuple) else ("application/octet-stream", supplied)
                )
                if (
                    not isinstance(content, bytes)
                    or not content
                    or not _DIGEST.fullmatch(digest)
                    or hashlib.sha256(content).hexdigest() != digest
                ):
                    raise ValueError("Blob SHA-256 must match non-empty canonical source bytes")
                if not isinstance(media_type, str) or not media_type:
                    raise ValueError("Blob media type is required")
                connection.execute(
                    "INSERT OR IGNORE INTO blobs VALUES (?, ?, ?, ?, ?)",
                    (digest, len(content), media_type, content, _timestamp()),
                )
            for entry in upserts:
                domain, kind, entry_key = entry["domain"], entry["kind"], str(entry["entry_key"])
                if domain not in DOMAINS or not isinstance(kind, str) or not kind or not entry_key:
                    raise ValueError("Invalid overlay entry key or domain")
                refs = entry.get("blob_refs", [])
                if not isinstance(refs, (list, tuple)) or any(
                    not isinstance(ref, str) or not _DIGEST.fullmatch(ref) for ref in refs
                ):
                    raise ValueError("Invalid blob references")
                refs = sorted(set(refs))
                if _payload_digests(entry["payload"], source=kind == "beatmap") - set(refs):
                    raise ValueError("Payload references an undeclared source blob")
                for digest in refs:
                    if not connection.execute("SELECT 1 FROM blobs WHERE sha256=?", (digest,)).fetchone():
                        raise ValueError(f"Undeclared blob reference: {digest}")
                gameplay = entry.get("gameplay_affecting", True)
                if type(gameplay) not in (bool, int) or gameplay not in (0, 1):
                    raise ValueError("Invalid gameplay_affecting flag")
                connection.execute(
                    "INSERT INTO overlay_entries VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(domain, kind, entry_key) DO UPDATE SET payload_json=excluded.payload_json, blob_refs_json=excluded.blob_refs_json, gameplay_affecting=excluded.gameplay_affecting, updated_at=excluded.updated_at",
                    (domain, kind, entry_key, _json(entry["payload"]), _json(refs), int(gameplay), _timestamp()),
                )
            for entry in deletes:
                domain, kind, entry_key = (
                    (entry["domain"], entry["kind"], entry["entry_key"]) if isinstance(entry, dict) else entry
                )
                if domain not in DOMAINS:
                    raise ValueError("Invalid overlay domain")
                connection.execute(
                    "DELETE FROM overlay_entries WHERE domain=? AND kind=? AND entry_key=?",
                    (domain, kind, str(entry_key)),
                )
            for key, value in extra_meta.items():
                _set_meta(connection, key, value)
            _set_meta(connection, "staged_revision", revision + 1)
            gc_unreferenced_blobs(connection)
            return revision + 1

    def record_applied_snapshot(
        self, generation: str, domain_hashes: dict[str, str], summary: dict[str, Any], *, expected_revision: int
    ) -> int:
        if (
            not isinstance(generation, str)
            or not generation
            or not isinstance(domain_hashes, dict)
            or any(domain not in DOMAINS or not isinstance(digest, str) for domain, digest in domain_hashes.items())
        ):
            raise ValueError("Invalid applied generation or domain hashes")
        with self._write() as connection:
            revision = _meta(connection, "staged_revision", 0)
            self._check_revision(connection, expected_revision)
            cursor = connection.execute(
                "INSERT INTO applied_snapshots (revision, generation, created_at, summary_json, entries_json) VALUES (?, ?, ?, ?, ?)",
                (revision, generation, _timestamp(), _json(summary), _json(_entries(connection))),
            )
            _set_meta(connection, "applied_revision", revision)
            _set_meta(connection, "applied_generation", generation)
            _set_meta(connection, "applied_domains_json", domain_hashes)
            connection.execute(
                "DELETE FROM applied_snapshots WHERE snapshot_id NOT IN (SELECT snapshot_id FROM applied_snapshots ORDER BY snapshot_id DESC LIMIT ?)",
                (self.max_applied_snapshots,),
            )
            gc_unreferenced_blobs(connection)
            return cursor.lastrowid

    @staticmethod
    def _replace_entries(connection: sqlite3.Connection, entries: list[dict[str, Any]]) -> None:
        connection.execute("DELETE FROM overlay_entries")
        for entry in entries:
            connection.execute(
                "INSERT INTO overlay_entries VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    entry["domain"],
                    entry["kind"],
                    entry["entry_key"],
                    _json(entry["payload"]),
                    _json(entry["blob_refs"]),
                    int(entry["gameplay_affecting"]),
                    entry["updated_at"],
                ),
            )

    def discard_staged(self, expected_revision: int) -> int:
        with self._write() as connection:
            revision = self._check_revision(connection, expected_revision)
            snapshot = connection.execute(
                "SELECT entries_json FROM applied_snapshots ORDER BY snapshot_id DESC LIMIT 1"
            ).fetchone()
            self._replace_entries(connection, json.loads(snapshot[0]) if snapshot else [])
            _set_meta(connection, "staged_revision", revision + 1)
            gc_unreferenced_blobs(connection)
            return revision + 1

    @staticmethod
    def _fetch_snapshot(connection: sqlite3.Connection, snapshot_id: int | None) -> sqlite3.Row:
        if snapshot_id is None:
            row = connection.execute(
                "SELECT * FROM applied_snapshots ORDER BY snapshot_id DESC LIMIT 1 OFFSET 1"
            ).fetchone()
        else:
            row = connection.execute("SELECT * FROM applied_snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        if row is None:
            raise ValueError("Requested applied snapshot is not retained")
        return row

    def peek_snapshot(self, snapshot_id: int | None = None) -> dict[str, Any]:
        """Read a retained snapshot without mutating staged entries or running GC."""
        with self._read() as connection:
            if connection is None:
                raise ValueError("Requested applied snapshot is not retained")
            row = self._fetch_snapshot(connection, snapshot_id)
            return {
                "snapshot_id": row["snapshot_id"],
                "revision": row["revision"],
                "generation": row["generation"],
                "created_at": row["created_at"],
                "summary": json.loads(row["summary_json"]),
                "entries": json.loads(row["entries_json"]),
            }

    def commit_rollback_snapshot(
        self,
        expected_revision: int,
        snapshot_id: int | None,
        generation: str,
        domain_hashes: dict[str, str],
        summary: dict[str, Any],
    ) -> dict[str, Any]:
        """Atomically replace staged entries and record the activated rollback snapshot."""
        if (
            not isinstance(generation, str)
            or not generation
            or not isinstance(domain_hashes, dict)
            or any(domain not in DOMAINS or not isinstance(digest, str) for domain, digest in domain_hashes.items())
        ):
            raise ValueError("Invalid applied generation or domain hashes")
        with self._write() as connection:
            revision = self._check_revision(connection, expected_revision)
            row = self._fetch_snapshot(connection, snapshot_id)
            entries = json.loads(row["entries_json"])
            new_revision = revision + 1
            self._replace_entries(connection, entries)
            _set_meta(connection, "staged_revision", new_revision)
            cursor = connection.execute(
                "INSERT INTO applied_snapshots (revision, generation, created_at, summary_json, entries_json) VALUES (?, ?, ?, ?, ?)",
                (new_revision, generation, _timestamp(), _json(summary), _json(entries)),
            )
            _set_meta(connection, "applied_revision", new_revision)
            _set_meta(connection, "applied_generation", generation)
            _set_meta(connection, "applied_domains_json", domain_hashes)
            connection.execute(
                "DELETE FROM applied_snapshots WHERE snapshot_id NOT IN (SELECT snapshot_id FROM applied_snapshots ORDER BY snapshot_id DESC LIMIT ?)",
                (self.max_applied_snapshots,),
            )
            gc_unreferenced_blobs(connection)
            return {"snapshot_id": cursor.lastrowid, "staged_revision": new_revision}

    def restore_snapshot(self, expected_revision: int, snapshot_id: int | None = None) -> dict[str, Any]:
        """Stage a retained snapshot; callers compile and activate it before recording an apply."""
        with self._write() as connection:
            revision = self._check_revision(connection, expected_revision)
            row = self._fetch_snapshot(connection, snapshot_id)
            entries = json.loads(row["entries_json"])
            self._replace_entries(connection, entries)
            _set_meta(connection, "staged_revision", revision + 1)
            gc_unreferenced_blobs(connection)
            return {
                "snapshot_id": row["snapshot_id"],
                "revision": row["revision"],
                "staged_revision": revision + 1,
                "generation": row["generation"],
                "created_at": row["created_at"],
                "summary": json.loads(row["summary_json"]),
                "entries": entries,
            }

    def export_backup(self, dest_path: pathlib.Path) -> int:
        destination = pathlib.Path(dest_path).absolute()
        _check_path(destination)
        if destination.resolve() == self.db_path.resolve():
            raise ValueError("Backup destination must differ from overlay database")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._read() as source:
            if source is None:
                memory = sqlite3.connect(":memory:")
                try:
                    _schema(memory)
                    _set_meta(memory, "next_event_id", self._next_event_id())
                    memory.commit()
                    with contextlib.closing(sqlite3.connect(destination)) as target:
                        memory.backup(target)
                finally:
                    memory.close()
                return 0
            revision = _meta(source, "staged_revision", 0)
            with contextlib.closing(sqlite3.connect(destination)) as target:
                source.backup(target)
            return revision
